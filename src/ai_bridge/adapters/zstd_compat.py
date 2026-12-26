"""Streaming decoder for Python 3.11–3.13 using the system libzstd (Linux & macOS)."""
import ctypes as c
import ctypes.util
import io
from functools import lru_cache
from pathlib import Path
import sys


class _Buffer(c.Structure):
    _fields_ = [("data", c.c_void_p), ("size", c.c_size_t), ("pos", c.c_size_t)]


def _library_candidates() -> tuple[str, ...]:
    if sys.platform == "darwin":
        prefix_lib = Path(sys.prefix) / "lib"
        items = [
            "libzstd.1.dylib",
            "libzstd.dylib",
            "/opt/homebrew/lib/libzstd.1.dylib",
            "/opt/homebrew/lib/libzstd.dylib",
            "/usr/local/lib/libzstd.1.dylib",
            "/usr/local/lib/libzstd.dylib",
            "/opt/local/lib/libzstd.1.dylib",
            "/opt/local/lib/libzstd.dylib",
            str(prefix_lib / "libzstd.1.dylib"),
            str(prefix_lib / "libzstd.dylib"),
        ]
        found = ctypes.util.find_library("zstd")
        if found and found not in items:
            items.append(found)
        return tuple(dict.fromkeys(items))
    return ("libzstd.so.1",)


@lru_cache(maxsize=1)
def _library():
    last_error: Exception | None = None
    for name in _library_candidates():
        try:
            lib = c.CDLL(name)
            for func, result, args in (
                (lib.ZSTD_createDStream, c.c_void_p, []),
                (lib.ZSTD_freeDStream, c.c_size_t, [c.c_void_p]),
                (lib.ZSTD_initDStream, c.c_size_t, [c.c_void_p]),
                (lib.ZSTD_decompressStream, c.c_size_t, [c.c_void_p, c.POINTER(_Buffer), c.POINTER(_Buffer)]),
                (lib.ZSTD_isError, c.c_uint, [c.c_size_t]),
            ):
                func.restype, func.argtypes = result, args
            return lib
        except (OSError, AttributeError) as error:
            last_error = error
    hint = "（macOS 可运行 brew install zstd）" if sys.platform == "darwin" else ""
    raise OSError(f"读取 Codex 压缩分页需要 Python 3.14 的 compression.zstd 或系统 libzstd{hint}") from last_error


class _Decoder(io.RawIOBase):
    def __init__(self, file):
        self.file = file
        self.lib = _library()
        self.stream = self.lib.ZSTD_createDStream()
        if not self.stream:
            raise OSError("无法创建 Zstandard 解压流")
        self.reset()

    def reset(self):
        self.file.seek(0)
        self.position = 0
        self.source = _Buffer()
        self.remaining = self.lib.ZSTD_initDStream(self.stream)
        if self.lib.ZSTD_isError(self.remaining):
            raise OSError("无法初始化 Zstandard 解压流")

    def close(self):
        if getattr(self, "stream", None):
            self.lib.ZSTD_freeDStream(self.stream)
            self.stream = None
        super().close()

    def fileno(self):
        return self.file.fileno()

    def readable(self):
        return True

    def readinto(self, buf):
        if not len(buf):
            return 0
        dest = _Buffer(c.addressof(c.c_char.from_buffer(buf)), len(buf), 0)
        while not dest.pos:
            if self.source.pos == self.source.size:
                self.chunk = self.file.read(65536)
                self.source = _Buffer(c.cast(self.chunk, c.c_void_p), len(self.chunk), 0)
                if not self.chunk and not self.remaining:
                    return 0
            self.remaining = self.lib.ZSTD_decompressStream(self.stream, c.byref(dest), c.byref(self.source))
            if self.lib.ZSTD_isError(self.remaining) or not (dest.pos or self.source.size):
                raise OSError("Codex 压缩分页损坏或不完整")
        self.position += dest.pos
        return dest.pos

    def seekable(self):
        return True

    def seek(self, offset, whence=0):
        if whence == 1:
            offset += self.position
        if whence not in (0, 1) or offset < 0:
            raise ValueError("需要绝对分页位置")
        if offset < self.position:
            self.reset()
        while self.position < offset:
            if not self.readinto(bytearray(min(65536, offset - self.position))):
                break
        return self.position
