"""LZFSE through the system liblzfse (Linux)."""
import ctypes

_LIB = None


def library():
    global _LIB
    if _LIB is None:
        try:
            lib = ctypes.CDLL("liblzfse.so.1")
        except OSError as error:
            raise ValueError(f"liblzfse is missing (install liblzfse1): {error}") from error
        for function in (lib.lzfse_encode_buffer, lib.lzfse_decode_buffer):
            function.restype = ctypes.c_size_t
            function.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
                                 ctypes.c_size_t, ctypes.c_void_p]
        _LIB = lib
    return _LIB


def decompress(data, size):
    buffer = ctypes.create_string_buffer(size + 1)
    written = library().lzfse_decode_buffer(buffer, size + 1, bytes(data), len(data), None)
    return buffer.raw[:written]
