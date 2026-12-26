"""Stdlib stdio:// JSON-RPC 2.0 client and scoped process-tree lifecycle manager for Codex App Server."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import errno
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterator

from .. import __version__
from .protocol import utc_now

_PR_SET_CHILD_SUBREAPER = 36
_PR_GET_CHILD_SUBREAPER = 37
_SUBREAPER_LOCK = threading.Lock()
_SUBREAPER_REFCOUNT = 0
_SUBREAPER_WAS_SET = False
_SUBREAPER_ACTIVE = False

_ACTIVE_SERVER_LOCK = threading.Lock()
_ACTIVE_SERVER_PIDS: set[int] = set()


def register_active_server(pid: int) -> None:
    if isinstance(pid, int) and pid > 0:
        with _ACTIVE_SERVER_LOCK:
            _ACTIVE_SERVER_PIDS.add(pid)


def unregister_active_server(pid: int) -> None:
    if isinstance(pid, int) and pid > 0:
        with _ACTIVE_SERVER_LOCK:
            _ACTIVE_SERVER_PIDS.discard(pid)


def active_server_pids() -> set[int]:
    with _ACTIVE_SERVER_LOCK:
        return set(_ACTIVE_SERVER_PIDS)


def _load_libc_prctl() -> Any | None:
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL("libc.so.6")
        prctl = libc.prctl
        prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
        prctl.restype = ctypes.c_int
        return prctl
    except OSError:
        return None


@contextmanager
def child_subreaper() -> Iterator[bool]:
    """Enable Linux PR_SET_CHILD_SUBREAPER for the current process (refcounted) so orphaned grandchildren reparent here."""
    global _SUBREAPER_REFCOUNT, _SUBREAPER_WAS_SET, _SUBREAPER_ACTIVE
    prctl = _load_libc_prctl()
    with _SUBREAPER_LOCK:
        if _SUBREAPER_REFCOUNT == 0:
            _SUBREAPER_ACTIVE = False
            _SUBREAPER_WAS_SET = False
            if prctl is not None:
                val = ctypes.c_int(0)
                if prctl(_PR_GET_CHILD_SUBREAPER, ctypes.addressof(val), 0, 0, 0) == 0:
                    if val.value != 0:
                        _SUBREAPER_ACTIVE = True
                    elif prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0:
                        _SUBREAPER_WAS_SET = True
                        _SUBREAPER_ACTIVE = True
        _SUBREAPER_REFCOUNT += 1
        active = _SUBREAPER_ACTIVE
    try:
        yield active
    finally:
        with _SUBREAPER_LOCK:
            _SUBREAPER_REFCOUNT = max(0, _SUBREAPER_REFCOUNT - 1)
            if _SUBREAPER_REFCOUNT == 0:
                if _SUBREAPER_WAS_SET and prctl is not None:
                    try:
                        prctl(_PR_SET_CHILD_SUBREAPER, 0, 0, 0, 0)
                    except OSError:
                        pass
                _SUBREAPER_WAS_SET = False
                _SUBREAPER_ACTIVE = False

BASE_CODEX_CORE_FLAGS: tuple[str, ...] = (
    "-c",
    "project_doc_max_bytes=0",
)
DISABLE_SUBAGENTS_FLAGS: tuple[str, ...] = (
    "-c",
    "agents.enabled=false",
    "--disable",
    "multi_agent",
    "--disable",
    "multi_agent_v2",
)
BASE_CODEX_FLAGS: tuple[str, ...] = DISABLE_SUBAGENTS_FLAGS + BASE_CODEX_CORE_FLAGS


_MACOS_CODEX_BUNDLES: tuple[str, ...] = (
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
    "/Applications/Codex.app/Contents/Resources/codex",
    "/Applications/Codex.app/Contents/MacOS/codex",
    "/opt/homebrew/bin/codex",
    "/usr/local/bin/codex",
)


def _resolve_codex_bin() -> str:
    env_bin = os.environ.get("AI_BRIDGE_CODEX_BIN")
    if env_bin:
        return env_bin
    if shutil.which("codex"):
        return "codex"
    if sys.platform == "darwin":
        candidates = list(_MACOS_CODEX_BUNDLES)
        home = Path.home()
        candidates.extend([
            str(home / "Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
            str(home / "Applications/Codex.app/Contents/Resources/codex"),
            str(home / "Applications/Codex.app/Contents/MacOS/codex"),
            str(home / ".local/bin/codex"),
        ])
        for cand in candidates:
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
    return "codex"


def codex_command(extra_flags: tuple[str, ...] = (), *, allow_subagents: bool = False) -> list[str]:
    bin_path = _resolve_codex_bin()
    if bin_path.endswith(".py"):
        base = [sys.executable, bin_path]
    else:
        base = [bin_path]
    core_flags = BASE_CODEX_CORE_FLAGS if allow_subagents else BASE_CODEX_FLAGS
    return [*base, "app-server", "--listen", "stdio://", *core_flags, *extra_flags]


def start_app_server(
    codex_home: Path,
    *,
    extra_flags: tuple[str, ...] = (),
    stderr_log: Path | None = None,
    isolated_home: Path | None = None,
    attempt_tag: str | None = None,
    allow_subagents: bool = False,
) -> subprocess.Popen:
    env = os.environ.copy()
    env["CODEX_HOME"] = str(codex_home)
    if attempt_tag:
        env["AI_BRIDGE_DISPATCH_ATTEMPT_TAG"] = attempt_tag
    if isolated_home is not None:
        isolated_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(isolated_home, 0o700)
        xdg_cfg = isolated_home / ".config"
        xdg_cfg.mkdir(mode=0o700, parents=True, exist_ok=True)
        env["HOME"] = str(isolated_home)
        env["XDG_CONFIG_HOME"] = str(xdg_cfg)
    env.pop("CODEX_THREAD_ID", None)
    env.pop("ANTIGRAVITY_CONVERSATION_ID", None)
    stderr_fd: int | None = None
    stderr_target: Any = subprocess.DEVNULL
    if stderr_log is not None:
        stderr_log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        stderr_fd = os.open(str(stderr_log), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        stderr_target = stderr_fd
    try:
        return subprocess.Popen(
            codex_command(extra_flags, allow_subagents=allow_subagents),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_target,
            env=env,
            start_new_session=True,
        )
    finally:
        if stderr_fd is not None:
            os.close(stderr_fd)


def _proc_children_map() -> dict[int, list[int]]:
    children: dict[int, list[int]] = {}
    if sys.platform == "darwin":
        from . import _proc_darwin
        for pid, ppid, _, _, _ in _proc_darwin.all_procs():
            children.setdefault(ppid, []).append(pid)
        return children
    proc_root = Path("/proc")
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return children
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            txt = (entry / "stat").read_text(encoding="utf-8")
        except OSError:
            continue
        rparen = txt.rfind(")")
        if rparen < 0:
            continue
        parts = txt[rparen + 2 :].split()
        if len(parts) < 2:
            continue
        try:
            ppid = int(parts[1])
        except ValueError:
            continue
        children.setdefault(ppid, []).append(pid)
    return children


def _descendant_pids(root_pid: int) -> set[int]:
    tree = _proc_children_map()
    found: set[int] = set()
    stack = [root_pid]
    while stack:
        cur = stack.pop()
        for child in tree.get(cur, ()):
            if child not in found and child != root_pid:
                found.add(child)
                stack.append(child)
    return found


def _pid_stat_info(pid: int) -> tuple[str, int, int] | None:
    """Return (state, pgrp, starttime) for a process (keeping unreaped zombies 'Z', excluding 'X')."""
    if sys.platform == "darwin":
        from . import _proc_darwin
        return _proc_darwin.pid_stat_info(pid)
    try:
        txt = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    rparen = txt.rfind(")")
    if rparen < 0:
        return None
    parts = txt[rparen + 2 :].split()
    if len(parts) <= 19 or parts[0] == "X":
        return None
    try:
        return parts[0], int(parts[2]), int(parts[19])
    except ValueError:
        return None


_REAL_PID_STAT_INFO = _pid_stat_info


def _pid_starttime(pid: int) -> int | None:
    """Return starttime (field 22) for live non-zombie process, else None."""
    info = _pid_stat_info(pid)
    if info is None or info[0] == "Z":
        return None
    return info[2]


def _resolve_verified_pgid(
    root_pid: int,
    *,
    pgid_hint: int | None,
    min_starttime: int | None,
    cross_process: bool = False,
) -> int | None:
    """Return safe_pgid ONLY when root_pid is provably our process (alive or unreaped in-process zombie with matching starttime)."""
    my_pid = os.getpid()
    if not isinstance(root_pid, int) or root_pid <= 0 or root_pid == my_pid:
        return None
    if cross_process and min_starttime is None:
        return None
    info = _pid_stat_info(root_pid)
    if info is None:
        return None
    state, pgrp, actual_st = info
    if min_starttime is not None and actual_st != min_starttime:
        return None
    if state == "Z" and cross_process:
        return None
    if pgrp == root_pid and pgrp != os.getpgrp():
        return pgrp
    if state == "Z" and pgid_hint is not None and pgid_hint == root_pid and pgid_hint != os.getpgrp():
        return pgid_hint
    return None


def _alive_with_starttime(pid: int, expected_start: int | None, *, require_starttime: bool = False) -> bool:
    if require_starttime and expected_start is None:
        return False
    actual = _pid_starttime(pid)
    if actual is None:
        return False
    return expected_start is None or actual == expected_start


def _send_verified_signal(pid: int, expected_start: int | None, sig: int, *, cross_process: bool = False) -> bool:
    """Send sig to pid only after verifying starttime; uses kernel pidfd_open+pidfd_send_signal with safe fallback."""
    if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return False
    if cross_process and expected_start is None:
        return False
    _fallback_errnos = (errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP)
    if _pid_stat_info is _REAL_PID_STAT_INFO and hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
        fd: int | None = None
        fallback = False
        try:
            fd = os.pidfd_open(pid, 0)
        except OSError as exc:
            if exc.errno in (*_fallback_errnos, errno.EPERM):
                fallback = True
            else:
                return False
        if not fallback and fd is not None:
            try:
                if not _alive_with_starttime(pid, expected_start, require_starttime=cross_process):
                    return False
                try:
                    fdinfo = Path(f"/proc/self/fdinfo/{fd}").read_text(encoding="utf-8")
                    if f"\nPid:\t{pid}\n" not in f"\n{fdinfo}\n":
                        return False
                except OSError:
                    return False
                try:
                    signal.pidfd_send_signal(fd, sig)
                    return True
                except OSError as exc:
                    if exc.errno in _fallback_errnos:
                        fallback = True
                    else:
                        return False
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if not fallback:
            return False
    if _alive_with_starttime(pid, expected_start, require_starttime=cross_process):
        try:
            os.kill(pid, sig)
            return True
        except OSError:
            return False
    return False


def _pgid_member_pids(pgid: int, *, min_starttime: int | None = None) -> dict[int, int]:
    """Return {pid: starttime} for live non-zombie processes in pgid (optionally >= min_starttime)."""
    members: dict[int, int] = {}
    my_pid = os.getpid()
    if sys.platform == "darwin":
        from . import _proc_darwin
        for pid, _, pgrp, state, st in _proc_darwin.all_procs():
            if pid == my_pid or state == "Z":
                continue
            if pgrp == pgid and (min_starttime is None or st >= min_starttime):
                members[pid] = st
        return members
    proc_root = Path("/proc")
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return members
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == my_pid:
            continue
        try:
            txt = (entry / "stat").read_text(encoding="utf-8")
        except OSError:
            continue
        rparen = txt.rfind(")")
        if rparen < 0:
            continue
        parts = txt[rparen + 2 :].split()
        if len(parts) <= 19 or parts[0] in ("Z", "X"):
            continue
        try:
            pgrp = int(parts[2])
            st = int(parts[19])
        except ValueError:
            continue
        if pgrp == pgid and (min_starttime is None or st >= min_starttime):
            members[pid] = st
    return members


def _env_tag_pids(tag: str, *, min_starttime: int | None = None) -> dict[int, int]:
    """Return {pid: starttime} for live non-zombie processes carrying AI_BRIDGE_DISPATCH_ATTEMPT_TAG=tag."""
    members: dict[int, int] = {}
    if not tag:
        return members
    my_pid = os.getpid()
    needle = b"AI_BRIDGE_DISPATCH_ATTEMPT_TAG=" + tag.encode("utf-8")
    if sys.platform == "darwin":
        from . import _proc_darwin
        for pid, _, _, state, st in _proc_darwin.all_procs():
            if pid == my_pid or state == "Z":
                continue
            if min_starttime is not None and st < min_starttime:
                continue
            if _proc_darwin.pid_environ_has(pid, needle):
                cur_st = _pid_starttime(pid)
                if cur_st is not None and (min_starttime is None or cur_st >= min_starttime):
                    members[pid] = cur_st
        return members
    proc_root = Path("/proc")
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return members
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == my_pid:
            continue
        try:
            raw = (entry / "environ").read_bytes()
        except OSError:
            continue
        if needle not in raw.split(b"\x00"):
            continue
        st = _pid_starttime(pid)
        if st is not None and (min_starttime is None or st >= min_starttime):
            members[pid] = st
    return members


def _adopted_child_pids(
    *,
    min_starttime: int | None = None,
    exclude_pids: set[int] | frozenset[int] = frozenset(),
) -> dict[int, int]:
    """Return direct children of current process (e.g. reparented via PR_SET_CHILD_SUBREAPER) since min_starttime."""
    members: dict[int, int] = {}
    my_pid = os.getpid()
    skip = set(exclude_pids) | active_server_pids()
    skip.add(my_pid)
    tree = _proc_children_map()
    for pid in tree.get(my_pid, ()):
        if pid in skip:
            continue
        st = _pid_starttime(pid)
        if st is not None and (min_starttime is None or st >= min_starttime):
            members[pid] = st
    return members


def collect_attempt_pids(
    root_pid: int,
    *,
    pgid_hint: int | None = None,
    min_starttime: int | None = None,
    extra_pids: dict[int, int] | None = None,
    attempt_tag: str | None = None,
    adopt_children_since: int | None = None,
    exclude_pids: set[int] | frozenset[int] = frozenset(),
    cross_process: bool = False,
) -> dict[int, int]:
    """Collect {pid: starttime} across root tree, verified PGID members, tracked PIDs, attempt env tag, and adopted children."""
    my_pid = os.getpid()
    skip = set(exclude_pids)
    skip.add(my_pid)
    found: dict[int, int] = {}

    def _add_with_descendants(pid: int, st: int | None) -> None:
        if pid in skip or st is None:
            return
        if pid not in found:
            found[pid] = st
        for child in _descendant_pids(pid):
            if child in skip or child in found:
                continue
            cst = _pid_starttime(child)
            if cst is not None:
                found[child] = cst

    if isinstance(root_pid, int) and root_pid > 0:
        root_st = _pid_starttime(root_pid)
        if root_st is not None and (
            (min_starttime is not None and root_st == min_starttime)
            or (min_starttime is None and not cross_process)
        ):
            _add_with_descendants(root_pid, root_st)

    safe_pgid = _resolve_verified_pgid(
        root_pid,
        pgid_hint=pgid_hint,
        min_starttime=min_starttime,
        cross_process=cross_process,
    )
    if safe_pgid is not None:
        for pid, st in _pgid_member_pids(safe_pgid, min_starttime=min_starttime).items():
            _add_with_descendants(pid, st)

    if extra_pids:
        for pid, expected_st in list(extra_pids.items()):
            if pid in skip:
                continue
            if _alive_with_starttime(pid, expected_st):
                _add_with_descendants(pid, expected_st)

    if attempt_tag:
        for pid, st in _env_tag_pids(attempt_tag, min_starttime=min_starttime).items():
            _add_with_descendants(pid, st)

    if adopt_children_since is not None:
        for pid, st in _adopted_child_pids(min_starttime=adopt_children_since, exclude_pids=skip).items():
            _add_with_descendants(pid, st)

    return found


def kill_process_tree(
    root_pid: int,
    *,
    grace_s: float = 2.0,
    pgid_hint: int | None = None,
    min_starttime: int | None = None,
    extra_pids: dict[int, int] | None = None,
    attempt_tag: str | None = None,
    adopt_children_since: int | None = None,
    exclude_pids: set[int] | frozenset[int] = frozenset(),
    subreaper_active: bool = False,
    reap_exclude_pid: int | None = None,
    cross_process: bool = False,
) -> dict[str, Any]:
    """Terminate an App Server process group AND any setsid/orphaned descendants attributed to this attempt."""
    my_pid = os.getpid()
    has_valid_root = isinstance(root_pid, int) and root_pid > 0 and root_pid != my_pid
    if not has_valid_root and not extra_pids and not attempt_tag and adopt_children_since is None:
        return {"killed_pids": [], "survivors": [], "cleanup_verified": True, "status": "verified_stopped"}
    targets: dict[int, int] = {}
    pgid_targets: dict[int, int] = {}

    def _current_safe_pgid() -> int | None:
        if not has_valid_root:
            return None
        return _resolve_verified_pgid(
            root_pid,
            pgid_hint=pgid_hint,
            min_starttime=min_starttime,
            cross_process=cross_process,
        )

    def _collect() -> int | None:
        safe_pgid = _current_safe_pgid()
        collected = collect_attempt_pids(
            root_pid if has_valid_root else 0,
            pgid_hint=safe_pgid,
            min_starttime=min_starttime,
            extra_pids=extra_pids,
            attempt_tag=attempt_tag,
            adopt_children_since=adopt_children_since,
            exclude_pids=exclude_pids,
            cross_process=cross_process,
        )
        for pid, st in collected.items():
            if pid not in targets or (
                targets[pid] != st and not _alive_with_starttime(pid, targets[pid], require_starttime=cross_process)
            ):
                targets[pid] = st
        if safe_pgid is not None:
            for pid, st in _pgid_member_pids(safe_pgid, min_starttime=min_starttime).items():
                if pid not in exclude_pids and pid != my_pid:
                    pgid_targets[pid] = st
                    if pid not in targets or (
                        targets[pid] != st and not _alive_with_starttime(pid, targets[pid], require_starttime=cross_process)
                    ):
                        targets[pid] = st
        return safe_pgid

    safe_pgid = _collect()

    root_expected = targets.get(root_pid) if has_valid_root else None
    allow_pgid_signal = (not cross_process) and (not exclude_pids) and (min_starttime is not None)
    if (
        allow_pgid_signal
        and safe_pgid is not None
        and _current_safe_pgid() == safe_pgid
        and (
            (root_expected is not None and _alive_with_starttime(root_pid, root_expected))
            or any(_alive_with_starttime(p, s) for p, s in pgid_targets.items())
        )
    ):
        try:
            os.killpg(safe_pgid, signal.SIGTERM)
        except OSError:
            pass
    for pid, expected in list(targets.items()):
        _send_verified_signal(pid, expected, signal.SIGTERM, cross_process=cross_process)

    deadline = time.monotonic() + max(0.1, grace_s)
    while time.monotonic() < deadline:
        _collect()
        if not any(_alive_with_starttime(p, s, require_starttime=cross_process) for p, s in targets.items()):
            break
        time.sleep(0.05)

    safe_pgid = _collect()
    root_expected = targets.get(root_pid) if has_valid_root else None
    if (
        allow_pgid_signal
        and safe_pgid is not None
        and _current_safe_pgid() == safe_pgid
        and (
            (root_expected is not None and _alive_with_starttime(root_pid, root_expected))
            or any(_alive_with_starttime(p, s) for p, s in pgid_targets.items())
        )
    ):
        try:
            os.killpg(safe_pgid, signal.SIGKILL)
        except OSError:
            pass
    for pid, expected in list(targets.items()):
        _send_verified_signal(pid, expected, signal.SIGKILL, cross_process=cross_process)

    time.sleep(0.05)
    # Reap only killed direct children we specifically targeted (never waitpid(-1) and never steal root_pid from Popen.wait())
    direct_children = set(_proc_children_map().get(my_pid, ()))
    skip_reap = {root_pid}
    if reap_exclude_pid is not None:
        skip_reap.add(reap_exclude_pid)
    for pid in sorted(targets):
        if pid in direct_children and pid not in skip_reap:
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass

    before_final = set(targets.keys())
    _collect()
    late_pids = set(targets.keys()) - before_final
    if late_pids:
        for pid in sorted(late_pids):
            _send_verified_signal(pid, targets[pid], signal.SIGKILL, cross_process=cross_process)
        time.sleep(0.05)
    survivors = [p for p, s in sorted(targets.items()) if _alive_with_starttime(p, s, require_starttime=cross_process)]
    cleanup_verified = (len(survivors) == 0) and (not cross_process) and subreaper_active
    return {
        "killed_pids": sorted(targets),
        "survivors": survivors,
        "cleanup_verified": cleanup_verified,
        "status": "verified_stopped" if cleanup_verified else "cleanup_unverified",
    }


class RpcDisconnectedAfterSendError(RuntimeError):
    """Raised when the RPC connection closes AFTER request bytes were sent, making server execution uncertain."""


class RpcCancelledAfterSendError(RpcDisconnectedAfterSendError):
    """Raised when cancel_event fires AFTER the JSON-RPC request frame was already written to stdin."""


class StdioRpcClient:
    """Thread-safe newline-delimited JSON-RPC 2.0 client over subprocess stdin/stdout."""

    def __init__(
        self,
        proc: subprocess.Popen,
        name: str = "dispatch-stdio",
        *,
        on_server_request: Callable[[dict[str, Any]], None] | None = None,
        cancel_event: threading.Event | None = None,
    ):
        self.proc = proc
        self.name = name
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._next_id = 1
        self._send_seq = 0
        self._sent_meta: dict[int, dict[str, Any]] = {}
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self._late_callbacks: dict[int, Callable[[dict[str, Any]], None]] = {}
        self.notifications: list[dict[str, Any]] = []
        self.server_requests: list[dict[str, Any]] = []
        self._closed = False
        self._stdin_closing = False
        self._close_reason: str | None = None
        self._on_server_request = on_server_request
        self._cancel_event = cancel_event
        self._stdin_fd: int | None = None
        if proc.stdin is not None:
            try:
                fd = proc.stdin.fileno()
                os.set_blocking(fd, False)
                self._stdin_fd = fd
            except (OSError, ValueError, AttributeError):
                self._stdin_fd = None
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def stdin_closed(self) -> bool:
        return bool(getattr(self, "_stdin_closing", False)) or self._closed

    @property
    def close_reason(self) -> str | None:
        return self._close_reason

    def get_sent_meta(self, rid: Any) -> dict[str, Any]:
        if not isinstance(rid, int) or isinstance(rid, bool):
            return {}
        meta = getattr(self, "_sent_meta", None)
        if not isinstance(meta, dict):
            return {}
        with self._lock:
            item = meta.get(rid)
            return dict(item) if isinstance(item, dict) else {}

    def _abort_stdin_on_partial_write(self, reason: str) -> None:
        self._fail_all_pending(reason)
        self._stdin_fd = None
        try:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
        except OSError:
            pass

    def _send_obj(self, obj: dict[str, Any], *, timeout: float = 30.0, respect_cancel: bool = True) -> None:
        def _pre_send_err(msg: str, *, bytes_written: int = 0) -> RuntimeError:
            err = RuntimeError(msg)
            setattr(err, "after_send", False)
            setattr(err, "bytes_written", bytes_written)
            return err

        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        deadline = time.monotonic() + max(0.05, timeout)
        acquired = False
        while True:
            if self._closed:
                raise _pre_send_err(f"{self.name}: closed ({self._close_reason})")
            if getattr(self, "_stdin_closing", False):
                raise _pre_send_err(f"{self.name}: stdin closing")
            if respect_cancel and self._cancel_event is not None and self._cancel_event.is_set():
                raise _pre_send_err(f"{self.name}: cancelled before write")
            rem = deadline - time.monotonic()
            if rem <= 0:
                exc = TimeoutError(f"{self.name}: timeout waiting for stdin write lock")
                setattr(exc, "after_send", False)
                setattr(exc, "bytes_written", 0)
                raise exc
            if self._write_lock.acquire(timeout=min(0.05, rem)):
                acquired = True
                break
        try:
            if self._closed:
                raise _pre_send_err(f"{self.name}: closed ({self._close_reason})")
            if getattr(self, "_stdin_closing", False):
                raise _pre_send_err(f"{self.name}: stdin closing")
            if self.proc.stdin is None or self.proc.stdin.closed:
                raise _pre_send_err("app-server stdin unavailable")
            def _record_sent() -> None:
                rid_val = obj.get("id")
                if "method" in obj and isinstance(rid_val, int) and not isinstance(rid_val, bool):
                    with self._lock:
                        seq = getattr(self, "_send_seq", 0) + 1
                        self._send_seq = seq
                        meta_map = getattr(self, "_sent_meta", None)
                        if isinstance(meta_map, dict):
                            meta_map[rid_val] = {"send_seq": seq, "sent_at": utc_now()}

            if self._stdin_fd is None:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
                _record_sent()
                return
            view = memoryview(data)
            sent = 0
            total = len(view)
            fd = self._stdin_fd
            while sent < total:
                if self._closed or self.proc.stdin.closed:
                    raise _pre_send_err(f"{self.name}: closed during write", bytes_written=sent)
                if getattr(self, "_stdin_closing", False):
                    if sent > 0:
                        self._stdin_fd = None
                        try:
                            if self.proc.stdin and not self.proc.stdin.closed:
                                self.proc.stdin.close()
                        except OSError:
                            pass
                    raise _pre_send_err(f"{self.name}: stdin closing during write", bytes_written=sent)
                if respect_cancel and self._cancel_event is not None and self._cancel_event.is_set():
                    if sent > 0:
                        self._abort_stdin_on_partial_write("cancelled during write")
                    raise _pre_send_err(f"{self.name}: cancelled during write", bytes_written=sent)
                rem = deadline - time.monotonic()
                if rem <= 0:
                    if sent > 0:
                        self._abort_stdin_on_partial_write("write timeout")
                    exc = TimeoutError(f"{self.name}: timeout writing to app-server stdin")
                    setattr(exc, "after_send", False)
                    setattr(exc, "bytes_written", sent)
                    raise exc
                try:
                    _, wready, _ = select.select([], [fd], [], min(0.05, rem))
                except InterruptedError:
                    continue
                except (OSError, ValueError) as exc:
                    self._abort_stdin_on_partial_write(f"stdin select error: {exc}")
                    raise _pre_send_err(f"{self.name}: stdin error: {exc}", bytes_written=sent) from exc
                if not wready:
                    continue
                try:
                    n = os.write(fd, view[sent:])
                    if n <= 0:
                        raise BrokenPipeError("stdin write returned 0 bytes")
                    sent += n
                except BlockingIOError:
                    rem_b = deadline - time.monotonic()
                    if rem_b > 0:
                        time.sleep(min(0.01, rem_b))
                    continue
                except InterruptedError:
                    continue
                except OSError as exc:
                    self._abort_stdin_on_partial_write(f"stdin write error: {exc}")
                    raise _pre_send_err(f"{self.name}: stdin write error: {exc}", bytes_written=sent) from exc
            _record_sent()
        finally:
            if acquired:
                self._write_lock.release()

    def _fail_all_pending(self, reason: str) -> None:
        self._closed = True
        self._close_reason = reason
        with self._lock:
            for ev, box in self._pending.values():
                box["error"] = reason
                ev.set()
            self._pending.clear()
            self._late_callbacks.clear()

    def _read_loop(self) -> None:
        try:
            assert self.proc.stdout is not None
            while not self._closed:
                line = self.proc.stdout.readline()
                if not line:
                    self._fail_all_pending("stdio EOF")
                    return
                try:
                    msg = json.loads(line.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                self._dispatch_incoming(msg)
        except Exception as exc:
            self._fail_all_pending(f"stdio error: {exc}")
        finally:
            try:
                if self.proc.stdout and not self.proc.stdout.closed:
                    self.proc.stdout.close()
            except OSError:
                pass

    def _dispatch_incoming(self, msg: dict[str, Any]) -> None:
        if "id" in msg and ("result" in msg or "error" in msg):
            rid = msg["id"]
            with self._lock:
                waiter = self._pending.pop(rid, None)
                if waiter is not None:
                    ev, box = waiter
                    box["msg"] = msg
                    ev.set()
                    late_cb = None
                else:
                    late_cb = self._late_callbacks.pop(rid, None)
            if late_cb is not None:
                try:
                    late_cb(msg)
                except Exception:
                    pass
        elif "method" in msg and "id" in msg:
            self.server_requests.append({"at_utc": utc_now(), "at_mono": time.monotonic(), "msg": msg})
            if self._on_server_request:
                try:
                    self._on_server_request(msg)
                except Exception:
                    pass
        elif "method" in msg:
            self.notifications.append({"at_utc": utc_now(), "at_mono": time.monotonic(), "msg": msg})

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
        respect_cancel: bool = True,
        on_late_response: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        ev = threading.Event()
        box: dict[str, Any] = {}
        deadline = time.monotonic() + max(0.05, timeout)
        with self._lock:
            if self._closed or getattr(self, "_stdin_closing", False):
                err = RuntimeError(f"{self.name}: closed ({self._close_reason or 'stdin closing'})")
                setattr(err, "after_send", False)
                raise err
            rid = self._next_id
            self._next_id += 1
            self._pending[rid] = (ev, box)
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            payload["params"] = params
        try:
            self._send_obj(payload, timeout=max(0.05, deadline - time.monotonic()), respect_cancel=respect_cancel)
        except Exception:
            with self._lock:
                self._pending.pop(rid, None)
            raise
        def _attach_sent_meta(exc: BaseException) -> BaseException:
            smeta = self.get_sent_meta(rid)
            setattr(exc, "request_id", rid)
            setattr(exc, "send_seq", smeta.get("send_seq"))
            setattr(exc, "sent_at", smeta.get("sent_at"))
            setattr(exc, "after_send", True)
            return exc

        while True:
            if respect_cancel and self._cancel_event is not None and self._cancel_event.is_set():
                with self._lock:
                    removed = self._pending.pop(rid, None)
                    if removed is not None and on_late_response is not None and not self._closed:
                        self._late_callbacks[rid] = on_late_response
                if removed is None:
                    # Incoming response or connection close already won the race
                    ev.wait(timeout=1.0)
                    break
                raise _attach_sent_meta(
                    RpcCancelledAfterSendError(f"{self.name}: cancelled after send while awaiting {method}")
                )
            rem = deadline - time.monotonic()
            if rem <= 0:
                with self._lock:
                    removed = self._pending.pop(rid, None)
                    if removed is not None and on_late_response is not None and not self._closed:
                        self._late_callbacks[rid] = on_late_response
                if removed is None:
                    # Incoming response or connection close won the race right as deadline expired
                    ev.wait(timeout=1.0)
                    break
                raise _attach_sent_meta(TimeoutError(f"{self.name}: timeout waiting for {method}"))
            if ev.wait(min(0.05, rem)):
                break
        if "error" in box:
            raise _attach_sent_meta(
                RpcDisconnectedAfterSendError(f"{self.name}: connection closed during {method}: {box['error']}")
            )
        return box["msg"]

    def notify(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 10.0) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._send_obj(payload, timeout=timeout)

    def reply_to_server(self, req_id: Any, *, result: Any = None, error: Any = None, timeout: float = 5.0) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
        if error is not None:
            payload["error"] = error
        else:
            payload["result"] = result
        self._send_obj(payload, timeout=timeout, respect_cancel=False)

    def initialize(self, *, timeout: float = 20.0) -> dict[str, Any]:
        resp = self.request("initialize", {"clientInfo": {"name": self.name, "version": __version__}}, timeout=timeout)
        if "error" in resp:
            raise RuntimeError(f"initialize error: {resp['error']}")
        self.notify("initialized", timeout=min(10.0, timeout))
        return resp

    def wait_for_notification(
        self,
        predicate: Callable[[dict[str, Any]], bool],
        *,
        timeout: float = 120.0,
        stop_if: Callable[[], bool] | None = None,
        on_poll: Callable[[], None] | None = None,
    ) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout
        idx = 0
        last_poll = 0.0
        while time.monotonic() < deadline:
            cur = self.notifications[idx:]
            idx += len(cur)
            for rec in cur:
                if predicate(rec["msg"]):
                    return rec
            if stop_if and stop_if():
                return None
            if on_poll is not None:
                now_m = time.monotonic()
                if now_m - last_poll >= 0.1:
                    last_poll = now_m
                    try:
                        on_poll()
                    except Exception:
                        pass
            if self._closed:
                for rec in self.notifications[idx:]:
                    if predicate(rec["msg"]):
                        return rec
                return None
            rem = deadline - time.monotonic()
            if rem > 0:
                time.sleep(min(0.05, rem))
        # Final drain scan for notifications that arrived at or just before deadline
        for rec in self.notifications[idx:]:
            if predicate(rec["msg"]):
                at_m = rec.get("at_mono")
                if at_m is None or at_m <= deadline:
                    return rec
        return None

    def join_reader(self, *, timeout: float = 1.0) -> None:
        if self._reader.is_alive() and threading.current_thread() is not self._reader:
            self._reader.join(timeout=timeout)
        if not self._reader.is_alive():
            try:
                if self.proc.stdout and not self.proc.stdout.closed:
                    self.proc.stdout.close()
            except OSError:
                pass

    def close_stdin(self, *, lock_timeout: float = 0.5) -> None:
        """Half-close app-server stdin while keeping stdout reader and late callbacks alive until EOF."""
        self._stdin_closing = True
        if self._write_lock.acquire(timeout=max(0.05, lock_timeout)):
            try:
                self._stdin_fd = None
                try:
                    if self.proc.stdin and not self.proc.stdin.closed:
                        self.proc.stdin.close()
                except OSError:
                    pass
            finally:
                self._write_lock.release()

    def close(self) -> None:
        self._stdin_closing = True
        self._fail_all_pending(self._close_reason or "client closed")
        with self._write_lock:
            self._stdin_fd = None
            try:
                if self.proc.stdin and not self.proc.stdin.closed:
                    self.proc.stdin.close()
            except OSError:
                pass
        if not self._reader.is_alive():
            try:
                if self.proc.stdout and not self.proc.stdout.closed:
                    self.proc.stdout.close()
            except OSError:
                pass


def extract_final_agent_text(notifications: list[dict[str, Any]], thread_id: str, turn_id: str | None = None) -> str:
    final_items: list[Any] = []
    unphased_items: list[Any] = []
    for rec in notifications:
        if not isinstance(rec, dict):
            continue
        msg = rec.get("msg")
        if not isinstance(msg, dict) or msg.get("method") != "item/completed":
            continue
        params = msg.get("params")
        if not isinstance(params, dict):
            continue
        if params.get("threadId") != thread_id:
            continue
        if turn_id:
            notif_turn = params.get("turnId")
            if not isinstance(notif_turn, str) or notif_turn != turn_id:
                continue
        item = params.get("item")
        if not isinstance(item, dict) or item.get("type") != "agentMessage":
            continue
        phase = item.get("phase")
        if phase == "final_answer":
            final_items.append(item.get("text"))
        elif phase is None or phase == "":
            unphased_items.append(item.get("text"))
    if final_items:
        last = final_items[-1]
        return last if isinstance(last, str) else ""
    if unphased_items:
        last = unphased_items[-1]
        return last if isinstance(last, str) else ""
    return ""
