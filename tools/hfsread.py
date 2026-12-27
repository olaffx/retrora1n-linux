"""Userspace HFS+/HFSX extractor, used on Linux in place of hdiutil.

Handles Apple's transparent (decmpfs) compression, which the kernel driver
does not. Original ownership and modes go to a JSON sidecar, so no root is needed.
"""
import json
import os
from pathlib import Path
import stat
import struct
import zlib

import dmgio
import lzfse

ROOT_CNID = 2
ATTRIBUTES_CNID = 8


class Volume:
    def __init__(self, dmg):
        self.dmg = dmg
        self.base = dmg.hfs_offset()
        header = dmg.read(self.base + 1024, 512)
        if header[:2] not in (b"H+", b"HX"):
            raise ValueError("not an HFS+ volume")
        self.block = struct.unpack_from(">I", header, 40)[0]
        self.overflow = {}
        for key, data in self._leaves(self._fork(header[192:272], None, 0)):
            if len(key) >= 10:
                fork_type, _, cnid, start = struct.unpack_from(">BBII", key)
                self.overflow[(fork_type, cnid, start)] = [
                    struct.unpack_from(">II", data, 8 * i) for i in range(8)]
        self.catalog = self._fork(header[272:352], 4, 0)
        self.attributes = {}
        if struct.unpack_from(">Q", header, 352)[0]:
            for key, data in self._leaves(self._fork(header[352:432], ATTRIBUTES_CNID, 0)):
                cnid = struct.unpack_from(">I", key, 2)[0]
                length = struct.unpack_from(">H", key, 10)[0]
                name = key[12:12 + 2 * length].decode("utf-16-be")
                if name == "com.apple.decmpfs":
                    if struct.unpack_from(">I", data)[0] != 0x10:
                        raise ValueError("decmpfs attribute is not inline")
                    size = struct.unpack_from(">I", data, 12)[0]
                    self.attributes[cnid] = data[16:16 + size]

    def _fork(self, raw, cnid, fork_type):
        size, _, total = struct.unpack_from(">QII", raw)
        extents = [struct.unpack_from(">II", raw, 16 + 8 * i) for i in range(8)]
        done = sum(count for _, count in extents)
        while done < total:
            more = self.overflow.get((fork_type, cnid, done))
            if not more or not sum(c for _, c in more):
                raise ValueError(f"missing overflow extents for file {cnid}")
            extents += more
            done += sum(c for _, c in more)
        out = []
        remaining = size
        for start, count in extents:
            if remaining <= 0:
                break
            take = min(remaining, count * self.block)
            out.append(self.dmg.read(self.base + start * self.block, take))
            remaining -= take
        return b"".join(out)

    @staticmethod
    def _leaves(tree):
        if not tree:
            return
        node = struct.unpack_from(">I", tree, 24)[0]
        size = struct.unpack_from(">H", tree, 32)[0]
        while node:
            base = node * size
            count = struct.unpack_from(">H", tree, base + 10)[0]
            offsets = [struct.unpack_from(">H", tree, base + size - 2 * (i + 1))[0]
                       for i in range(count + 1)]
            for start, end in zip(offsets, offsets[1:]):
                key_length = struct.unpack_from(">H", tree, base + start)[0]
                key = tree[base + start + 2:base + start + 2 + key_length]
                data = start + 2 + key_length
                data += data & 1
                yield key, tree[base + data:base + end]
            node = struct.unpack_from(">I", tree, base)[0]

    def entries(self):
        children = {}
        for key, data in self._leaves(self.catalog):
            kind = struct.unpack_from(">h", data)[0]
            if kind not in (1, 2):
                continue
            parent, length = struct.unpack_from(">IH", key)
            name = key[6:6 + 2 * length].decode("utf-16-be").replace("/", ":")
            children.setdefault(parent, []).append((name, kind, data))
        return children

    def contents(self, record):
        cnid = struct.unpack_from(">I", record, 8)[0]
        compressed = self.attributes.get(cnid)
        if compressed is not None and record[41] & 0x20:
            return self._decompress(compressed, record)
        return self._fork(record[88:168], cnid, 0)

    def _decompress(self, header, record):
        magic, kind, size = struct.unpack_from("<4sIQ", header)
        if magic != b"fpmc":
            raise ValueError("bad decmpfs header")
        payload = header[16:]
        if kind == 1:
            return payload[:size]
        if kind in (3, 7, 9, 11):
            return self._chunk(kind, payload, size)
        resource = self._fork(record[168:248], struct.unpack_from(">I", record, 8)[0], 0xFF)
        out = bytearray()
        if kind == 4:
            base = struct.unpack_from(">I", resource)[0] + 4
            count = struct.unpack_from("<I", resource, base)[0]
            for i in range(count):
                offset, length = struct.unpack_from("<II", resource, base + 4 + 8 * i)
                chunk = resource[base + offset:base + offset + length]
                out += self._chunk(kind, chunk, min(65536, size - len(out)))
        elif kind in (8, 10, 12):
            first = struct.unpack_from("<I", resource)[0]
            table = struct.unpack_from(f"<{first // 4}I", resource)
            for start, end in zip(table, table[1:]):
                out += self._chunk(kind, resource[start:end], min(65536, size - len(out)))
        else:
            raise ValueError(f"unsupported decmpfs type {kind}")
        if len(out) != size:
            raise ValueError("decmpfs size mismatch")
        return bytes(out)

    @staticmethod
    def _chunk(kind, data, size):
        if kind in (3, 4):
            out = data[1:] if data[0] & 0x0F == 0x0F else zlib.decompress(data)
        elif kind in (7, 8):
            if data[0] == 0x06:
                out = data[1:]
            else:
                block = struct.pack("<4sII", b"bvxn", size, len(data)) + data + b"bvx$"
                out = lzfse.decompress(block, size)
        elif kind in (9, 10):
            out = data[1:]
        elif data[:3] == b"bvx":
            out = lzfse.decompress(data, size)
        else:
            out = data[1:]
        if len(out) != size:
            raise ValueError("decmpfs chunk size mismatch")
        return out


def sidecar(destination):
    return Path(str(destination) + ".owners.json")


def extract(image, destination):
    destination = Path(destination)
    dmg = dmgio.Dmg(image)
    try:
        volume = Volume(dmg)
        children = volume.entries()
        owners, inodes, directories, links = {}, {}, [], []

        private = next((r for name, kind, r in children.get(ROOT_CNID, ())
                        if kind == 1 and name.startswith("\0")), None)
        if private is not None:
            for name, kind, record in children.get(struct.unpack_from(">I", private, 8)[0], ()):
                if kind == 2 and name.startswith("iNode"):
                    inodes[int(name[5:])] = record

        def note(rel, record):
            uid, gid = struct.unpack_from(">II", record, 32)
            mode = struct.unpack_from(">H", record, 42)[0]
            owners[rel] = [uid, gid, stat.S_IMODE(mode), stat.S_IFMT(mode)]
            return mode

        def stamp(path, record):
            when = max(0, struct.unpack_from(">I", record, 16)[0] - 2082844800)
            os.utime(path, (when, when), follow_symlinks=False)

        def walk(cnid, folder, prefix):
            for name, kind, record in sorted(children.get(cnid, ()), key=lambda e: e[0]):
                if name.startswith("\0") or name.startswith(".HFS+ Private") or name in (".", ".."):
                    continue
                rel = prefix + name
                path = folder / name
                if kind == 1:
                    path.mkdir()
                    directories.append((path, note(rel, record), record))
                    walk(struct.unpack_from(">I", record, 8)[0], path, rel + "/")
                    continue
                if record[48:56] == b"hlnkhfs+":
                    number = struct.unpack_from(">I", record, 44)[0]
                    target = inodes[number]
                    note(rel, target)
                    links.append((number, path))
                    continue
                write(path, note(rel, record), record)

        def write(path, mode, record):
            if stat.S_ISLNK(mode):
                os.symlink(volume.contents(record).decode("utf-8"), path)
            elif stat.S_ISREG(mode):
                path.write_bytes(volume.contents(record))
                path.chmod(stat.S_IMODE(mode) | 0o600)
            else:
                return
            stamp(path, record)

        destination.mkdir(parents=True, exist_ok=True)
        root = next((r for _, kind, r in children.get(1, ()) if kind == 1), None)
        if root is None:
            raise ValueError("missing HFS+ root folder")
        note("", root)
        walk(ROOT_CNID, destination, "")
        first = {}
        for number, path in links:
            if number in first:
                os.link(first[number], path, follow_symlinks=False)
            else:
                write(path, struct.unpack_from(">H", inodes[number], 42)[0], inodes[number])
                first[number] = path
        for path, mode, record in reversed(directories):
            path.chmod(stat.S_IMODE(mode) | 0o700)
            stamp(path, record)
        sidecar(destination).write_text(json.dumps(owners))
    finally:
        dmg.close()
