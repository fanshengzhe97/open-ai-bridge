"""Read archived Codex pages in the byte coordinates of their original JSONL."""
from contextlib import contextmanager
import os


def compressed(path):
    return path.suffix == ".zst" and path.name.endswith(".jsonl.zst")


def logical(path):
    return path.with_suffix("") if compressed(path) else path


def page_id(path):
    return logical(path).stem[-36:]


@contextmanager
def open_log(path):
    """Keep fileno/stat physical, but seek/tell and history_base offsets logical."""
    with path.open("rb") as raw:
        if not compressed(path):
            yield raw
            return
        if os.fstat(raw.fileno()).st_nlink != 1 or path.resolve() != path:
            raise OSError("压缩分页不能是链接")
        try:
            from compression import zstd
        except ImportError:
            from io import BufferedReader
            from .zstd_compat import _Decoder
            with BufferedReader(_Decoder(raw)) as stream:
                yield stream
            return
        try:
            with zstd.ZstdFile(raw, "rb") as stream:
                yield stream
        except (zstd.ZstdError, EOFError) as error:
            raise OSError("Codex 压缩分页损坏或不完整") from error
