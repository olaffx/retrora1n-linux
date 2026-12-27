"""Linux replacements for the macOS tools used by the build."""
import os
from pathlib import Path
import shutil
import tarfile
import tempfile

from firmware import Download

TOOLCHAIN = Download(
    "https://github.com/L1ghtmann/llvm-project/releases/download/test-210562a/iOSToolchain-x86_64.tar.xz",
    86163280, "a72a7a577e2fbe2838b6b5e9c72034fa7d114af96f0e1d4b016f18730ce4056e")
# Headers for the on-device C sources (on macOS these come from Xcode).
SDK = Download(
    "https://github.com/theos/sdks/releases/download/master-146e41f/iPhoneOS10.3.sdk.tar.xz",
    7850352, "bc32f1dd2a7a474bc3c74c225d2b3ad182f56f1cd1c9a432c39e83d0555acc0c")
SHIMS = Path(__file__).resolve().parent / "linux_bin"


def check():
    if os.uname().machine != "x86_64":
        raise ValueError("the Linux port supports x86_64 only")
    for tool in ("curl", "bash"):
        if not shutil.which(tool):
            raise ValueError(f"missing tool: {tool}")
    import lzfse
    lzfse.library()


def _unpack(source, cache, target, marker, offline):
    archive, _ = source.obtain(cache, offline)
    if (target / marker).exists():
        return
    with tempfile.TemporaryDirectory(dir=cache) as scratch:
        with tarfile.open(archive) as tar:
            tar.extractall(Path(scratch) / "tree", filter="tar")
        shutil.rmtree(target, ignore_errors=True)
        os.rename(Path(scratch) / "tree", target)


def ensure_toolchain(cache, offline=False):
    """Install the pinned toolchain and SDK, and put the xcrun/codesign/lipo shims on PATH."""
    cache = Path(cache).resolve()
    _unpack(TOOLCHAIN, cache, cache / "toolchain", "linux/iphone/bin/ld", offline)
    _unpack(SDK, cache, cache / "sdk", "iPhoneOS10.3.sdk/usr/include", offline)
    os.environ["RETRO_TOOLCHAIN"] = str(cache / "toolchain/linux/iphone/bin")
    os.environ["SDKROOT"] = str(cache / "sdk/iPhoneOS10.3.sdk")
    if str(SHIMS) not in os.environ["PATH"].split(os.pathsep):
        os.environ["PATH"] = str(SHIMS) + os.pathsep + os.environ["PATH"]
