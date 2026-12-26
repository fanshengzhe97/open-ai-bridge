"""On-demand image attachment validation and lazy caching for AI Bridge."""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
from pathlib import Path
import re
from stat import S_ISREG
import tempfile
import time
from urllib.parse import unquote, urlparse

from . import scope
from .path_identity import matched_root_depth

MAX_BYTES = 20 * 1024 * 1024  # 20 MiB decoded cap
MAX_B64_LEN = 28 * 1024 * 1024  # ~21 MiB decoded upper bound before decoding
CACHE_TTL_S = 72 * 3600
CACHE_MAX_BYTES = 200 * 1024 * 1024

_MIME_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
_EXT_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_DATA_URL_HEAD = re.compile(r"^data:(image/[a-zA-Z0-9.+-]+);base64,", re.I)
_WIN_DRIVE = re.compile(r"^/?([A-Za-z]):[\\/](.*)$")


def normalize_mime(mime: str | None) -> str:
    if not isinstance(mime, str):
        return ""
    value = mime.split(";", 1)[0].strip().lower()
    if value == "image/jpg":
        value = "image/jpeg"
    return value if value in _MIME_EXT else ""


def mime_from_path(uri: str | None) -> str:
    if not isinstance(uri, str) or not uri.strip():
        return ""
    ext = Path(uri.split("?", 1)[0].split("#", 1)[0]).suffix.lower()
    return _EXT_MIME.get(ext, "")


def attachment_fingerprint(item: dict) -> str:
    """Stable digest of an attachment's kind, normalized MIME, and source URI/data payload."""
    kind = str(item.get("kind") or "")
    mime = normalize_mime(item.get("mime")) or str(item.get("mime") or "")
    uri = str(item.get("uri") or "")
    raw = json.dumps((kind, mime, uri), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def file_stat_token(item: dict, *, roots: list[Path]) -> str:
    """Metadata-only stat token for a file-backed image (reads 0 file bytes)."""
    if item.get("kind") != "file":
        return "nonfile"
    mime = normalize_mime(item.get("mime"))
    uri = item.get("uri") or ""
    if not mime:
        return "badmime"
    path = _local_path(uri)
    if path is None:
        return "badpath"
    try:
        lst = path.lstat()
    except FileNotFoundError:
        return "missing"
    except (OSError, ValueError):
        return "err"
    if not S_ISREG(lst.st_mode):
        return "nonreg"
    try:
        resolved = path.resolve(strict=True)
    except (OSError, ValueError):
        return "missing"
    if not _under_roots(resolved, roots):
        return "outside"
    ver = getattr(lst, "st_ctime_ns", lst.st_mtime_ns)
    return f"reg:{lst.st_dev}:{lst.st_ino}:{lst.st_size}:{lst.st_mtime_ns}:{ver}"


def safe_file_sha256(item: dict, *, roots: list[Path]) -> str | None:
    """Return verified file content SHA-256 if a regular valid image exists under roots; else None."""
    if item.get("kind") != "file":
        return None
    mime = normalize_mime(item.get("mime"))
    uri = item.get("uri") or ""
    if not mime:
        return None
    path = _local_path(uri)
    if path is None:
        return None
    try:
        lst = path.lstat()
        if not S_ISREG(lst.st_mode) or lst.st_size <= 0 or lst.st_size > MAX_BYTES:
            return None
        resolved = path.resolve(strict=True)
        if not _under_roots(resolved, roots):
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(resolved), flags)
    except (OSError, ValueError):
        return None
    try:
        with os.fdopen(fd, "rb") as fh:
            fst = os.fstat(fh.fileno())
            if not S_ISREG(fst.st_mode) or fst.st_size <= 0 or fst.st_size > MAX_BYTES:
                return None
            h = hashlib.sha256()
            head = b""
            total = 0
            while True:
                chunk = fh.read(min(65536, MAX_BYTES + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_BYTES:
                    return None
                if len(head) < 16:
                    head += chunk[:16 - len(head)]
                h.update(chunk)
            if not verify_magic(head, mime):
                return None
            return h.hexdigest()
    except OSError:
        return None


def parse_data_url_header(url: str) -> tuple[str, int, int] | None:
    """Inspect data:image/...;base64,... without decoding the payload."""
    if not isinstance(url, str):
        return None
    match = _DATA_URL_HEAD.match(url)
    if not match:
        return None
    mime = normalize_mime(match[1])
    if not mime:
        return None
    payload_offset = match.end()
    b64_len = len(url) - payload_offset
    if b64_len <= 0 or b64_len > MAX_B64_LEN:
        return None
    return mime, payload_offset, (b64_len * 3) // 4


def verify_magic(raw: bytes, mime: str) -> bool:
    if mime == "image/png":
        return raw.startswith(b"\x89PNG\r\n\x1a\n")
    if mime == "image/jpeg":
        return raw.startswith(b"\xff\xd8\xff")
    if mime == "image/gif":
        return raw.startswith((b"GIF87a", b"GIF89a"))
    if mime == "image/webp":
        return len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    return False


def _local_path(uri: str) -> Path | None:
    if not isinstance(uri, str) or not uri.strip() or "\x00" in uri:
        return None
    raw = uri.strip()
    if raw.startswith("file://"):
        parsed = urlparse(raw)
        if parsed.netloc not in ("", "localhost"):
            return None
        raw = unquote(parsed.path)
    if "\x00" in raw:
        return None
    m = _WIN_DRIVE.match(raw)
    if m:
        drive = m[1].lower()
        rest = m[2].replace("\\", "/")
        raw = f"/mnt/{drive}/{rest}"
    if "\x00" in raw:
        return None
    try:
        p = Path(raw)
    except ValueError:
        return None
    return p if p.is_absolute() else None


class MediaRoots(list):
    """list[Path] subclass carrying excluded foreign_roots for nearest-ancestor checks."""

    def __init__(self, items: list[Path] = (), *, excluded: tuple[Path, ...] = ()):
        super().__init__(items)
        self.excluded: tuple[Path, ...] = tuple(excluded)


def roots_cache_key(roots: list[Path]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    return (
        tuple(str(r) for r in roots),
        tuple(str(e) for e in getattr(roots, "excluded", ())),
    )


def _best_root_len(resolved: Path, candidates: list[Path] | tuple[Path, ...]) -> int:
    best = 0
    for root in candidates:
        try:
            r = root.resolve(strict=False)
            n = matched_root_depth(resolved, r)
            if n > best:
                best = n
        except (ValueError, OSError):
            continue
    return best


def _under_roots(resolved: Path, roots: list[Path]) -> bool:
    best_allow = _best_root_len(resolved, roots)
    if best_allow == 0:
        return False
    excluded = getattr(roots, "excluded", ())
    if not excluded:
        return True
    best_deny = _best_root_len(resolved, excluded)
    return best_allow > best_deny


def allowed_roots(
    home: Path,
    provider: str,
    session: str,
    project_roots: tuple[str, ...] | frozenset[str] = (),
    *,
    foreign_roots: tuple[str, ...] | frozenset[str] | set[str] = (),
) -> MediaRoots:
    roots: list[Path] = []
    if provider == "antigravity" and session:
        roots.append(home / ".gemini" / "antigravity" / "brain" / session)
    elif provider == "codex":
        roots.append(home / ".codex")
    for r in project_roots:
        if isinstance(r, str) and r:
            roots.append(Path(r))
    excluded = tuple(Path(r) for r in sorted(foreign_roots) if isinstance(r, str) and r)
    return MediaRoots(roots, excluded=excluded)


def _gc_cache(cache_dir: Path, keep_name: str = "") -> None:
    now = time.time()
    entries: list[tuple[float, int, Path]] = []
    try:
        for p in cache_dir.iterdir():
            if p.name == keep_name or p.name.startswith(".tmp_"):
                continue
            try:
                st = p.lstat()
            except OSError:
                continue
            if not S_ISREG(st.st_mode):
                continue
            if now - st.st_mtime > CACHE_TTL_S:
                try:
                    p.unlink()
                except OSError:
                    pass
                continue
            entries.append((st.st_mtime, st.st_size, p))
    except OSError:
        return
    total = sum(sz for _, sz, _ in entries)
    if total <= CACHE_MAX_BYTES:
        return
    entries.sort(key=lambda item: item[0])
    for _, sz, p in entries:
        if total <= CACHE_MAX_BYTES:
            break
        try:
            p.unlink()
            total -= sz
        except OSError:
            pass


def resolve_attachment(
    item: dict,
    *,
    roots: list[Path],
    cache_dir: Path | None = None,
) -> dict:
    """Resolve one extracted attachment dict ({kind, mime, uri}) to a verified local path."""
    kind = item.get("kind")
    mime = normalize_mime(item.get("mime"))
    uri = item.get("uri") or ""
    if not mime:
        raise ValueError("不支持的图片格式")

    if kind == "file":
        path = _local_path(uri)
        if path is None:
            raise ValueError("图片路径无效")
        try:
            lst = path.lstat()
        except FileNotFoundError:
            return {"status": "missing", "mime": mime, "notice": "原图文件已不存在"}
        except ValueError:
            raise ValueError("图片路径无效") from None
        except OSError:
            raise ValueError("无法访问图片文件") from None
        if not S_ISREG(lst.st_mode):
            raise ValueError("拒绝访问符号链接或非普通文件")
        try:
            resolved = path.resolve(strict=True)
        except ValueError:
            raise ValueError("图片路径无效") from None
        except OSError:
            return {"status": "missing", "mime": mime, "notice": "原图文件已不存在"}
        if not _under_roots(resolved, roots):
            raise ValueError("图片路径超出授权目录范围")
        if lst.st_size <= 0 or lst.st_size > MAX_BYTES:
            raise ValueError("图片体积超出允许上限")
        h = hashlib.sha256()
        head = b""
        total_read = 0
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(resolved), flags)
        except FileNotFoundError:
            return {"status": "missing", "mime": mime, "notice": "原图文件已不存在"}
        except OSError:
            raise ValueError("拒绝访问符号链接或非普通文件") from None
        with os.fdopen(fd, "rb") as fh:
            fst = os.fstat(fh.fileno())
            if not S_ISREG(fst.st_mode) or fst.st_size <= 0 or fst.st_size > MAX_BYTES:
                raise ValueError("图片文件类型或体积不合法")
            while True:
                chunk = fh.read(min(65536, MAX_BYTES + 1 - total_read))
                if not chunk:
                    break
                total_read += len(chunk)
                if total_read > MAX_BYTES:
                    raise ValueError("图片体积超出允许上限")
                if len(head) < 16:
                    head += chunk[:16 - len(head)]
                h.update(chunk)
        if not verify_magic(head, mime):
            raise ValueError("图片文件头与声明类型不匹配")
        return {
            "status": "ok",
            "mime": mime,
            "path": str(resolved),
            "bytes": total_read,
            "sha256": h.hexdigest(),
            "cached": False,
        }

    if kind == "data_url":
        parsed = parse_data_url_header(uri)
        if not parsed:
            raise ValueError("内联图片编码无效或超出上限")
        header_mime, offset, _ = parsed
        if header_mime != mime:
            raise ValueError("内联图片类型不一致")
        b64_part = uri[offset:]
        try:
            raw = base64.b64decode(b64_part, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("内联图片 Base64 解码失败") from None
        if not raw or len(raw) > MAX_BYTES:
            raise ValueError("解码后图片体积超出上限")
        if not verify_magic(raw[:16], mime):
            raise ValueError("内联图片文件头与声明类型不匹配")
        sha = hashlib.sha256(raw).hexdigest()
        ext = _MIME_EXT[mime]
        target_dir = cache_dir if cache_dir is not None else (scope.home() / "media_cache")
        scope.private_dir(target_dir)
        target = target_dir / f"{sha[:32]}{ext}"
        need_write = True
        if target.exists():
            try:
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(str(target), flags)
                try:
                    with os.fdopen(fd, "rb") as fh:
                        fst = os.fstat(fh.fileno())
                        if S_ISREG(fst.st_mode) and fst.st_size == len(raw):
                            existing = fh.read(len(raw) + 1)
                            if existing == raw:
                                os.utime(target, None)
                                need_write = False
                except OSError:
                    pass
            except OSError:
                pass
        if need_write:
            fd, tmp_name = tempfile.mkstemp(dir=str(target_dir), prefix=".tmp_", suffix=ext)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(raw)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_name, target)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        _gc_cache(target_dir, keep_name=target.name)
        return {
            "status": "ok",
            "mime": mime,
            "path": str(target),
            "bytes": len(raw),
            "sha256": sha,
            "cached": True,
        }

    raise ValueError("未知图片附件类型")
