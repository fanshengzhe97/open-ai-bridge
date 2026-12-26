"""macOS process inspection helpers via XNU sysctl (no /proc dependency)."""
from __future__ import annotations

import ctypes
import errno
from functools import lru_cache
import struct

_CTL_KERN = 1
_KERN_PROC = 14
_KERN_PROC_ALL = 0
_KERN_PROC_PID = 1
_KERN_PROCARGS2 = 49

# Verified 64-bit macOS struct kinfo_proc ABI (both arm64 and x86_64).
_KINFO_PROC_SIZE = 648
_OFF_START_TVSEC = 0
_OFF_START_TVUSEC = 8
_OFF_P_STAT = 36
_OFF_P_PID = 40
_OFF_E_PPID = 560
_OFF_E_PGID = 564
_SZOMB = 5


@lru_cache(maxsize=1)
def _libc():
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    lib.sysctl.argtypes = [
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_uint,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.c_void_p,
        ctypes.c_size_t,
    ]
    lib.sysctl.restype = ctypes.c_int
    return lib


def _parse_kinfo(buf: bytes, offset: int) -> tuple[int, int, int, str, int]:
    tv_sec = struct.unpack_from("<q", buf, offset + _OFF_START_TVSEC)[0]
    tv_usec = struct.unpack_from("<i", buf, offset + _OFF_START_TVUSEC)[0]
    p_stat = buf[offset + _OFF_P_STAT]
    pid = struct.unpack_from("<i", buf, offset + _OFF_P_PID)[0]
    ppid = struct.unpack_from("<i", buf, offset + _OFF_E_PPID)[0]
    pgid = struct.unpack_from("<i", buf, offset + _OFF_E_PGID)[0]
    state = "Z" if p_stat == _SZOMB else "S"
    starttime = tv_sec * 1_000_000 + tv_usec
    return pid, ppid, pgid, state, starttime


def probe_pid_stat(pid: int) -> tuple[str, tuple[str, int, int] | None]:
    """Probe pid via XNU sysctl, distinguishing ('ok', info), ('missing', None), and ('unknown', None)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return "missing", None
    try:
        lib = _libc()
    except OSError:
        return "unknown", None
    mib = (ctypes.c_int * 4)(_CTL_KERN, _KERN_PROC, _KERN_PROC_PID, pid)
    buf = ctypes.create_string_buffer(_KINFO_PROC_SIZE)
    size = ctypes.c_size_t(_KINFO_PROC_SIZE)
    ctypes.set_errno(0)
    rc = lib.sysctl(mib, 4, buf, ctypes.byref(size), None, 0)
    if rc != 0:
        err = ctypes.get_errno()
        if err == errno.ESRCH:
            return "missing", None
        return "unknown", None
    if size.value == 0:
        return "missing", None
    if size.value < _KINFO_PROC_SIZE:
        return "unknown", None
    rpid, _, pgid, state, starttime = _parse_kinfo(buf.raw, 0)
    if rpid != pid or starttime <= 0:
        return "unknown", None
    return "ok", (state, pgid, starttime)


def pid_stat_info(pid: int) -> tuple[str, int, int] | None:
    """Return (state, pgrp, starttime_us) for pid (preserving zombies 'Z'), or None."""
    status, info = probe_pid_stat(pid)
    return info if status == "ok" else None


def all_procs() -> list[tuple[int, int, int, str, int]]:
    """Return [(pid, ppid, pgid, state, starttime_us), ...] for all processes."""
    try:
        lib = _libc()
    except OSError:
        return []
    mib = (ctypes.c_int * 3)(_CTL_KERN, _KERN_PROC, _KERN_PROC_ALL)
    size = ctypes.c_size_t(0)
    if lib.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value == 0:
        return []
    alloc = size.value + _KINFO_PROC_SIZE * 64
    raw = b""
    for _ in range(3):
        buf = ctypes.create_string_buffer(alloc)
        out_size = ctypes.c_size_t(alloc)
        ctypes.set_errno(0)
        rc = lib.sysctl(mib, 3, buf, ctypes.byref(out_size), None, 0)
        if rc == 0:
            raw = buf.raw[: out_size.value]
            break
        if ctypes.get_errno() == errno.ENOMEM:
            alloc = max(alloc * 2, out_size.value + _KINFO_PROC_SIZE * 64)
            continue
        return []
    count = len(raw) // _KINFO_PROC_SIZE
    procs: list[tuple[int, int, int, str, int]] = []
    for i in range(count):
        pid, ppid, pgid, state, starttime = _parse_kinfo(raw, i * _KINFO_PROC_SIZE)
        if pid > 0 and starttime > 0:
            procs.append((pid, ppid, pgid, state, starttime))
    return procs


def pid_environ_has(pid: int, needle: bytes) -> bool:
    """Check whether process pid carries exact env entry `KEY=VALUE` via KERN_PROCARGS2."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or not needle:
        return False
    try:
        lib = _libc()
    except OSError:
        return False
    mib = (ctypes.c_int * 3)(_CTL_KERN, _KERN_PROCARGS2, pid)
    size = ctypes.c_size_t(0)
    if lib.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value < 4:
        return False
    alloc = size.value
    raw = b""
    for _ in range(3):
        buf = ctypes.create_string_buffer(alloc)
        out_size = ctypes.c_size_t(alloc)
        ctypes.set_errno(0)
        rc = lib.sysctl(mib, 3, buf, ctypes.byref(out_size), None, 0)
        if rc == 0:
            if out_size.value < 4:
                return False
            raw = buf.raw[: out_size.value]
            break
        if ctypes.get_errno() == errno.ENOMEM:
            alloc = max(alloc * 2, out_size.value + 4096)
            continue
        return False
    if len(raw) < 4:
        return False
    argc = struct.unpack_from("<i", raw, 0)[0]
    if argc < 0:
        return False
    pos = raw.find(b"\x00", 4)
    if pos < 0:
        return False
    while pos < len(raw) and raw[pos] == 0:
        pos += 1
    for _ in range(argc):
        nxt = raw.find(b"\x00", pos)
        if nxt < 0:
            return False
        pos = nxt + 1
    return needle in raw[pos:].split(b"\x00")
