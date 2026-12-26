"""Volume-aware filesystem path identity helpers (macOS APFS case/Unicode aliasing & POSIX)."""
from __future__ import annotations

import ctypes
import fcntl
from functools import lru_cache
import os
from pathlib import Path
import sys
import unicodedata

# Verified against macOS SDK <sys/unistd.h> and <sys/fcntl.h>
_PC_CASE_SENSITIVE = 11
_F_GETPATH = 50


@lru_cache(maxsize=1)
def _darwin_pathconf():
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    lib.pathconf.argtypes = [ctypes.c_char_p, ctypes.c_int]
    lib.pathconf.restype = ctypes.c_long
    return lib.pathconf


def is_case_insensitive_volume(dir_path: Path) -> bool:
    """Return True if dir_path lives on a case-insensitive volume (per-volume on macOS)."""
    if sys.platform != "darwin":
        return False
    try:
        pc = _darwin_pathconf()
        val = pc(os.fsencode(str(dir_path)), _PC_CASE_SENSITIVE)
    except OSError:
        return True  # Conservative on Darwin when volume attributes cannot be queried.
    if val == 1:
        return False  # Explicit case-sensitive volume (e.g. case-sensitive APFS).
    return True  # 0 = case-insensitive, <0 = unknown -> conservative on Darwin.


def same_existing_path(a: Path, b: Path) -> bool:
    """Return True when a and b refer to the same existing filesystem object."""
    if a == b:
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _normalize_component(name: str, *, case_insensitive: bool) -> str:
    if sys.platform == "darwin":
        norm = unicodedata.normalize("NFD", name)
        return norm.casefold() if case_insensitive else norm
    return name


def target_identity(path: Path) -> tuple[int, int, tuple[str, ...]] | None:
    """Return volume-aware identity (dev, ino, normalized_tail) for an existing or future path."""
    try:
        p = path.expanduser()
    except RuntimeError:
        return None
    if not p.is_absolute():
        p = Path.cwd() / p
    # Fast path: existing path resolves directly to kernel (st_dev, st_ino).
    try:
        st = os.stat(p)
        return st.st_dev, st.st_ino, ()
    except OSError:
        pass
    # Non-existent target: walk up to nearest existing ancestor directory and normalize tail
    # using that ancestor volume's naming rules.
    tail: list[str] = []
    cur = p
    while True:
        parent = cur.parent
        if parent == cur:
            return None
        tail.append(cur.name)
        cur = parent
        try:
            st = os.stat(cur)
        except OSError:
            continue
        case_insens = is_case_insensitive_volume(cur)
        norm_tail = tuple(_normalize_component(part, case_insensitive=case_insens) for part in reversed(tail))
        return st.st_dev, st.st_ino, norm_tail


def same_target_path(a: Path, b: Path) -> bool:
    """Return True when two paths (existing or not-yet-created) target the same filesystem entry."""
    if same_existing_path(a, b):
        return True
    id_a = target_identity(a)
    id_b = target_identity(b)
    if id_a is not None and id_b is not None:
        return id_a == id_b
    try:
        return str(a.expanduser().resolve()) == str(b.expanduser().resolve())
    except (OSError, RuntimeError):
        return str(a) == str(b)


def _has_symlink(path: Path) -> bool:
    """Return True when path is non-absolute, has '..', or contains any symlink component."""
    try:
        return not path.is_absolute() or ".." in path.parts or path.resolve() != path
    except (OSError, RuntimeError):
        return True


def same_alias_path(a: Path, b: Path) -> bool:
    """Return True when a and b refer to the same real path (case/Unicode alias, never via symlink)."""
    if a == b:
        return True
    if sys.platform != "darwin":
        return False
    if _has_symlink(a) or _has_symlink(b):
        return False
    return same_target_path(a, b)


def canonical_alias_path(path: Path | str) -> str:
    """Return kernel on-disk canonical path on macOS for non-symlink existing paths (APFS case/NFC-NFD)."""
    if not path:
        return ""
    p = path if isinstance(path, Path) else Path(path)
    if sys.platform != "darwin" or _has_symlink(p):
        return str(p)
    try:
        fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return str(p)
    try:
        buf = fcntl.fcntl(fd, _F_GETPATH, b"\x00" * 1024)
        raw = buf.split(b"\x00", 1)[0]
        return os.fsdecode(raw) if raw else str(p)
    except (OSError, ValueError):
        return str(p)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def same_or_inside_path(path: Path | str, root: Path | str, *, follow_symlinks: bool = True) -> bool:
    """Return True when path equals root or lies inside root (volume-aware on macOS)."""
    if not path or not root:
        return False
    p = path if isinstance(path, Path) else Path(path)
    r = root if isinstance(root, Path) else Path(root)
    p_s = str(p)
    r_s = str(r)
    if ".." not in p.parts and ".." not in r.parts:
        if p_s == r_s or (r_s == "/" and p_s.startswith("/")) or p_s.startswith(r_s.rstrip("/") + "/"):
            return True
    if sys.platform != "darwin":
        return False
    if not follow_symlinks and (_has_symlink(p) or _has_symlink(r)):
        return False
    if same_target_path(p, r):
        return True
    if r.exists():
        for anc in (p, *p.parents):
            if same_existing_path(anc, r):
                return True
    id_r = target_identity(r)
    id_p = target_identity(p)
    if id_r is not None and id_p is not None and id_r[:2] == id_p[:2]:
        tail_r = id_r[2]
        tail_p = id_p[2]
        if len(tail_p) >= len(tail_r) and tail_p[: len(tail_r)] == tail_r:
            return True
    return False


def matched_root_depth(path: Path | str, root: Path | str, *, follow_symlinks: bool = True) -> int:
    """Return positive component depth when path equals or is inside root, else 0."""
    if not path or not root:
        return 0
    if not same_or_inside_path(path, root, follow_symlinks=follow_symlinks):
        return 0
    r = root if isinstance(root, Path) else Path(root)
    return len(r.parts)


def root_matches(path: str, roots, *, follow_symlinks: bool = False) -> bool:
    """Return True when canonical path matches any root (volume-aware on macOS)."""
    if not path or not roots:
        return False
    if path in roots:
        return True
    if sys.platform != "darwin":
        return False
    p = Path(path)
    matcher = same_target_path if follow_symlinks else same_alias_path
    return any(matcher(p, Path(r)) for r in roots if r)
