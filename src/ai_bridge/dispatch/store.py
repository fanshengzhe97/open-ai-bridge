"""Per-task atomic storage, locking, PID-starttime reconciliation, and 72h GC."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import fcntl
import glob
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
from typing import Any

from .env import scrub_auth
from .protocol import (
    TERMINAL_STATUSES,
    VALID_STATUSES,
    VALID_VERDICTS,
    TaskSpec,
    _SAFE_ID,
    unique_json_object,
    utc_now,
    validate_id,
)
from .rpc import kill_process_tree

DEFAULT_GC_TTL_HOURS = 72.0
_LOCK_TLS = threading.local()


def dispatch_home(override: str | Path | None = None) -> Path:
    raw = override if override is not None else os.environ.get("AI_BRIDGE_DISPATCH_HOME")
    base = (Path(raw).expanduser() if raw else (Path.home() / ".ai-shared" / "dispatch")).resolve()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    return base


def task_dir(home: Path, task_id: str) -> Path:
    validate_id(task_id, "task_id")
    return home / "tasks" / task_id


def attempt_dir(home: Path, task_id: str, attempt_id: str) -> Path:
    validate_id(attempt_id, "attempt_id")
    return task_dir(home, task_id) / "attempts" / attempt_id


def socket_path_for(home: Path, task_id: str, attempt_id: str) -> Path:
    """Short AF_UNIX path under /tmp/ab-disp-<uid>/ (strictly < 108-byte sun_path limit)."""
    validate_id(task_id, "task_id")
    validate_id(attempt_id, "attempt_id")
    uid = os.getuid()
    sock_dir = Path(f"/tmp/ab-disp-{uid}")
    if sock_dir.exists() or sock_dir.is_symlink():
        st = sock_dir.lstat()
        if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode) or st.st_uid != uid:
            raise ValueError(f"Unsafe control socket directory: {sock_dir}")
    else:
        sock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(sock_dir, 0o700)
    except OSError:
        pass
    tag = hashlib.sha256(f"{home.resolve()}:{task_id}:{attempt_id}".encode("utf-8")).hexdigest()[:16]
    return sock_dir / f"{tag}.sock"


@contextmanager
def claims_lock(home: Path):
    """Short global lock for atomic cross-task deliverable claim checks at launch (always acquired before task_lock)."""
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = (home / ".claims.lock").resolve()
    key = str(lock_path)
    held: dict[str, int] = getattr(_LOCK_TLS, "held", None)
    if held is None:
        held = {}
        _LOCK_TLS.held = held
    if held.get(key, 0) > 0:
        held[key] += 1
        try:
            yield lock_path
        finally:
            held[key] -= 1
        return
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        held[key] = 1
        yield lock_path
    finally:
        held.pop(key, None)
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


@contextmanager
def task_lock(home: Path, task_id: str):
    """Per-task re-entrant (within same thread) exclusive fcntl file lock (never global across tasks)."""
    tdir = task_dir(home, task_id)
    tdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = (tdir / ".lock").resolve()
    key = str(lock_path)
    held: dict[str, int] = getattr(_LOCK_TLS, "held", None)
    if held is None:
        held = {}
        _LOCK_TLS.held = held
    if held.get(key, 0) > 0:
        held[key] += 1
        try:
            yield lock_path
        finally:
            held[key] -= 1
        return
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        held[key] = 1
        yield lock_path
    finally:
        held.pop(key, None)
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def atomic_write_json(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_", suffix=".json")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_json_object)
        return data if isinstance(data, dict) else None
    except (FileNotFoundError, OSError, ValueError):
        return None


_ATTEMPT_RECORD_MARKERS = (
    "spec.json",
    "result.json",
    "operations.jsonl",
    "snapshot_manifest.json",
    "codex_home",
    "blind_workspace",
)
_ATTEMPT_PRESENCE_NAMES = frozenset(("state.json",) + _ATTEMPT_RECORD_MARKERS)


def probe_path(path: Path) -> tuple[str, str | None]:
    """Fail-closed path probe: ('exists', None) | ('missing', None) | ('error', detail).

    Uses os.stat first (falling back to os.lstat on ENOENT to detect dangling symlinks)
    so transient metadata errors such as EIO/EACCES are never folded into 'missing'.
    """
    try:
        os.stat(path)
        return "exists", None
    except FileNotFoundError:
        try:
            os.lstat(path)
            return "exists", None
        except (FileNotFoundError, NotADirectoryError):
            return "missing", None
        except OSError as exc:
            return "error", f"lstat failed ({exc.errno}): {exc}"
    except NotADirectoryError:
        return "missing", None
    except OSError as exc:
        return "error", f"stat failed ({exc.errno}): {exc}"


def _dir_has_any_entry(path: Path) -> tuple[bool, str | None]:
    """Return (has_entry, error_msg). Fails closed on OSError."""
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        return True, None
                    sub_has, sub_err = _dir_has_any_entry(Path(entry.path))
                    if sub_err is not None or sub_has:
                        return True, sub_err
                except OSError as exc:
                    return True, f"scandir entry error in {path.name}: {exc}"
        return False, None
    except FileNotFoundError:
        return False, None
    except NotADirectoryError:
        return True, f"{path.name} is not a directory"
    except OSError as exc:
        return True, f"scandir failed for {path.name} ({exc.errno}): {exc}"


def inspect_attempt_presence(adir: Path) -> tuple[str, str | None]:
    """Fail-closed presence check for an attempt directory.

    Returns:
    - ('state_exists', None): state.json exists (or is a symlink).
    - ('state_error', err): stat/lstat on state.json or attempt records raised non-ENOENT OSError.
    - ('orphaned_artifacts', detail): state.json is genuinely absent, but adir already holds
      spec.json/result.json/operations.jsonl/snapshot_manifest.json/codex_home/blind_workspace/artifacts.
    - ('missing', None): attempt directory does not exist or contains no state/records/deliverables.
    """
    st_kind, st_err = probe_path(adir / "state.json")
    if st_kind == "exists":
        return "state_exists", None
    if st_kind == "error":
        return "state_error", st_err
    dir_kind, dir_err = probe_path(adir)
    if dir_kind == "missing":
        return "missing", None
    if dir_kind == "error":
        return "state_error", dir_err
    for marker in _ATTEMPT_RECORD_MARKERS:
        mk, merr = probe_path(adir / marker)
        if mk == "exists":
            return "orphaned_artifacts", f"attempt directory missing state.json but contains {marker}"
        if mk == "error":
            return "state_error", merr
    art_has, art_err = _dir_has_any_entry(adir / "artifacts")
    if art_err is not None:
        return "state_error", art_err
    if art_has:
        return "orphaned_artifacts", "attempt directory missing state.json but contains artifacts/"
    return "missing", None


def append_operation(ops_path: Path, entry: dict[str, Any]) -> None:
    ops_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    line = (json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    fd = os.open(str(ops_path), os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)


def read_operations(ops_path: Path) -> list[dict[str, Any]]:
    """Torn-line-tolerant reader for operations.jsonl."""
    if not ops_path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        raw = ops_path.read_bytes()
    except OSError:
        return []
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line.decode("utf-8"))
            if isinstance(obj, dict):
                out.append(obj)
        except (UnicodeDecodeError, ValueError):
            continue
    return out


def read_pid_starttime(pid: int) -> int | None:
    """Read process starttime (Linux /proc/<pid>/stat field 22, or macOS XNU sysctl) to prevent PID reuse bugs."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    if sys.platform == "darwin":
        from . import _proc_darwin
        info = _proc_darwin.pid_stat_info(pid)
        if info is None or info[0] == "Z":
            return None
        return info[2]
    try:
        txt = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    rparen = txt.rfind(")")
    if rparen < 0:
        return None
    rest = txt[rparen + 2 :].split()
    # Field 3 (state) is index 0; field 22 (starttime) is index 19. Zombies/dead are not alive.
    if len(rest) <= 19 or rest[0] in ("Z", "X"):
        return None
    try:
        return int(rest[19])
    except ValueError:
        return None


def probe_pid_liveness(
    pid: int | None,
    expected_starttime: int | None = None,
    *,
    require_starttime: bool = False,
) -> str:
    """Return 'alive', 'dead', or 'unknown' (probe error such as EPERM must not be treated as dead)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return "dead"
    if require_starttime and expected_starttime is None:
        return "dead"
    if sys.platform == "darwin":
        from . import _proc_darwin
        status, info = _proc_darwin.probe_pid_stat(pid)
        if status == "missing":
            return "dead"
        if status != "ok" or info is None:
            return "unknown"
        state, _, actual = info
        if state == "Z":
            return "dead"
        if expected_starttime is not None and actual != expected_starttime:
            return "dead"
        return "alive"
    try:
        txt = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError):
        return "dead"
    except OSError:
        return "unknown" if Path("/proc").is_dir() else "dead"
    rparen = txt.rfind(")")
    if rparen < 0:
        return "unknown"
    rest = txt[rparen + 2 :].split()
    if len(rest) <= 19:
        return "unknown"
    if rest[0] in ("Z", "X"):
        return "dead"
    try:
        actual = int(rest[19])
    except ValueError:
        return "unknown"
    if expected_starttime is not None and actual != expected_starttime:
        return "dead"
    return "alive"


def is_pid_alive(
    pid: int | None,
    expected_starttime: int | None = None,
    *,
    require_starttime: bool = False,
) -> bool:
    return probe_pid_liveness(pid, expected_starttime, require_starttime=require_starttime) == "alive"


def _unlink_verified_socket(sock_str: Any, expected_sock: Path) -> None:
    """Unlink control socket ONLY when it matches expected_sock and is an actual AF_UNIX socket."""
    target = expected_sock
    if isinstance(sock_str, str) and sock_str.strip():
        cand = Path(sock_str)
        if cand != expected_sock:
            return
        target = cand
    try:
        st = target.lstat()
        if stat.S_ISSOCK(st.st_mode):
            target.unlink()
    except OSError:
        pass


def _validate_state_schema(
    state: Any,
    *,
    expected_task_id: str | None = None,
    expected_attempt_id: str | None = None,
) -> str | None:
    if not isinstance(state, dict):
        return "state.json is not a JSON object"
    st = state.get("status")
    if not isinstance(st, str) or st not in VALID_STATUSES:
        return f"invalid state.status: {type(st).__name__}"
    if expected_task_id is not None and state.get("task_id") != expected_task_id:
        return f"state_task_id_mismatch ({state.get('task_id')!r} != {expected_task_id!r})"
    if expected_attempt_id is not None and state.get("attempt_id") != expected_attempt_id:
        return f"state_attempt_id_mismatch ({state.get('attempt_id')!r} != {expected_attempt_id!r})"
    pid = state.get("pid")
    if pid is not None and (isinstance(pid, bool) or not isinstance(pid, int)):
        return f"invalid state.pid: {type(pid).__name__}"
    verdict = state.get("worker_verdict")
    if verdict is not None and not isinstance(verdict, str):
        return f"invalid state.worker_verdict: {type(verdict).__name__}"
    owner = state.get("owner")
    if owner is not None and (not isinstance(owner, str) or not owner.strip()):
        return f"invalid state.owner: {type(owner).__name__}"
    project = state.get("project")
    if project is not None and (not isinstance(project, str) or not project.strip()):
        return f"invalid state.project: {type(project).__name__}"
    return None


def _validate_attempt_state(
    adir: Path,
    state: Any,
    *,
    expected_task_id: str | None = None,
    expected_attempt_id: str | None = None,
) -> str | None:
    """Validate state.json schema and cross-check owner/project/spec_digest against spec.json when present."""
    schema_err = _validate_state_schema(
        state,
        expected_task_id=expected_task_id,
        expected_attempt_id=expected_attempt_id,
    )
    if schema_err is not None:
        return schema_err
    assert isinstance(state, dict)
    spec_path = adir / "spec.json"
    sp_kind, sp_err = probe_path(spec_path)
    if sp_kind == "missing":
        return None
    if sp_kind == "error":
        return f"unreadable_spec_stat: {sp_err}"
    try:
        if spec_path.is_symlink():
            return "symlink_spec_json"
    except OSError as exc:
        return f"unreadable_spec_stat: {exc}"
    sp = read_json(spec_path)
    if not isinstance(sp, dict):
        return "corrupt_spec_json"
    if expected_task_id is not None and sp.get("task_id") != expected_task_id:
        return f"spec_task_id_mismatch ({sp.get('task_id')!r} != {expected_task_id!r})"
    if expected_attempt_id is not None and sp.get("attempt_id") != expected_attempt_id:
        return f"spec_attempt_id_mismatch ({sp.get('attempt_id')!r} != {expected_attempt_id!r})"
    try:
        parsed_spec = TaskSpec.from_dict(sp, resolve_cwd=False)
    except (ValueError, OSError, RuntimeError) as exc:
        return f"invalid_spec_json: {exc}"
    if state.get("owner") != parsed_spec.owner:
        return f"state_owner_mismatch ({state.get('owner')!r} != {parsed_spec.owner!r})"
    if state.get("project") != parsed_spec.project:
        return f"state_project_mismatch ({state.get('project')!r} != {parsed_spec.project!r})"
    expected_digest = parsed_spec.spec_digest()
    if state.get("spec_digest") != expected_digest:
        return "state_spec_digest_mismatch"
    if "sandbox" in state and state.get("sandbox") != parsed_spec.sandbox:
        return f"state_sandbox_mismatch ({state.get('sandbox')!r} != {parsed_spec.sandbox!r})"
    for bool_field, exp_bool in (
        ("blind_review", parsed_spec.blind_review),
        ("reuse_thread", parsed_spec.reuse_thread),
        ("destructive", bool(parsed_spec.destructive)),
        ("allow_network", parsed_spec.allow_network),
        ("allow_subagents", parsed_spec.allow_subagents),
    ):
        if bool_field in state:
            got_b = state.get(bool_field)
            if not isinstance(got_b, bool) or got_b != exp_bool:
                return f"state_{bool_field}_mismatch ({got_b!r} != {exp_bool!r})"
    if "source_cwd" in state and state.get("source_cwd") is not None and state.get("source_cwd") != parsed_spec.cwd:
        return "state_source_cwd_mismatch"
    if not parsed_spec.blind_review and "cwd" in state and state.get("cwd") is not None and state.get("cwd") != parsed_spec.cwd:
        return "state_cwd_mismatch"
    return None


def _validate_terminal_result(
    result_path: Path,
    *,
    expected_task_id: str | None = None,
    expected_attempt_id: str | None = None,
    expected_state: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    rp_kind, rp_err = probe_path(result_path)
    if rp_kind == "missing":
        return None, None
    if rp_kind == "error":
        return None, f"unreadable_result_stat: {rp_err}"
    res = read_json(result_path)
    if not isinstance(res, dict):
        return None, "unreadable_or_non_dict_result"
    status = res.get("status")
    if not isinstance(status, str) or status not in TERMINAL_STATUSES:
        return None, "invalid_or_non_terminal_status"
    verdict = res.get("worker_verdict")
    if verdict is not None and (not isinstance(verdict, str) or verdict not in VALID_VERDICTS):
        return None, "invalid_worker_verdict"
    if expected_task_id is not None and res.get("task_id") != expected_task_id:
        return None, f"result_task_id_mismatch ({res.get('task_id')!r} != {expected_task_id!r})"
    if expected_attempt_id is not None and res.get("attempt_id") != expected_attempt_id:
        return None, f"result_attempt_id_mismatch ({res.get('attempt_id')!r} != {expected_attempt_id!r})"
    if isinstance(expected_state, dict):
        for field_name in ("project", "owner", "spec_digest"):
            exp_val = expected_state.get(field_name)
            if isinstance(exp_val, str) and exp_val:
                if res.get(field_name) != exp_val:
                    return None, f"result_{field_name}_mismatch"
        for field_name in ("thread_id", "turn_id"):
            exp_val = expected_state.get(field_name)
            if isinstance(exp_val, str) and exp_val:
                got_val = res.get(field_name)
                if not isinstance(got_val, str) or got_val != exp_val:
                    return None, f"result_{field_name}_mismatch"
        # When state.json already recorded a runner-finalized terminal outcome
        # (not running or reconciliation placeholder interrupted_unverified),
        # terminal status and worker_verdict must agree with result.json.
        exp_status = expected_state.get("status")
        if isinstance(exp_status, str) and exp_status not in ("running", "interrupted_unverified"):
            if status != exp_status:
                return None, f"result_status_mismatch ({status!r} != {exp_status!r})"
            exp_verdict = expected_state.get("worker_verdict")
            if isinstance(exp_verdict, str) and verdict != exp_verdict:
                return None, f"result_worker_verdict_mismatch ({verdict!r} != {exp_verdict!r})"
    return res, None


def _valid_terminal_result(
    result_path: Path,
    *,
    expected_task_id: str | None = None,
    expected_attempt_id: str | None = None,
    expected_state: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    res, _ = _validate_terminal_result(
        result_path,
        expected_task_id=expected_task_id,
        expected_attempt_id=expected_attempt_id,
        expected_state=expected_state,
    )
    return res


def load_verified_attempt_spec(
    base: Path,
    task_id: str,
    from_attempt: str,
    prev_state: dict[str, Any],
) -> dict[str, Any]:
    """Load prev attempt's spec.json and verify identity/digest; only fall back to task.json if strictly verified."""
    prev_dir = attempt_dir(base, task_id, from_attempt)
    expected_digest = prev_state.get("spec_digest")
    spec_path = prev_dir / "spec.json"
    if spec_path.is_symlink():
        raise ValueError(f"Cannot resume {task_id}/{from_attempt}: spec.json is a symlink")
    # A bad attempt record must never be hidden by the redundant copy in task.json.
    kind, detail = probe_path(spec_path)
    if kind == "error":
        raise ValueError(f"Cannot resume {task_id}/{from_attempt}: unreadable spec.json: {detail}")
    if kind != "missing":
        prev_spec = read_json(spec_path)
        if prev_spec is None:
            raise ValueError(f"Cannot resume {task_id}/{from_attempt}: invalid spec.json")
        if prev_spec.get("task_id") != task_id or prev_spec.get("attempt_id") != from_attempt:
            raise ValueError(f"Cannot resume {task_id}/{from_attempt}: spec.json identity mismatch")
        try:
            parsed_prev = TaskSpec.from_dict(prev_spec, resolve_cwd=False)
        except (ValueError, OSError, RuntimeError) as exc:
            raise ValueError(f"Cannot resume {task_id}/{from_attempt}: invalid spec.json: {exc}") from exc
        if isinstance(expected_digest, str) and expected_digest:
            if parsed_prev.spec_digest() != expected_digest:
                raise ValueError(f"Cannot resume {task_id}/{from_attempt}: spec.json digest mismatch")
        return prev_spec

    task_meta = read_json(task_dir(base, task_id) / "task.json")
    if (
        isinstance(task_meta, dict)
        and task_meta.get("latest_attempt_id") == from_attempt
        and isinstance(task_meta.get("spec"), dict)
        and task_meta["spec"].get("task_id") == task_id
        and task_meta["spec"].get("attempt_id") == from_attempt
        and isinstance(expected_digest, str)
        and expected_digest
    ):
        cand_spec = task_meta["spec"]
        try:
            if TaskSpec.from_dict(cand_spec, resolve_cwd=False).spec_digest() == expected_digest:
                return cand_spec
        except (ValueError, OSError, RuntimeError):
            pass
    raise ValueError(f"Cannot resume {task_id}/{from_attempt}: missing or unverifiable spec.json")


def list_artifacts(adir: Path) -> list[dict[str, Any]]:
    art_dir = adir / "artifacts"
    if not art_dir.is_dir():
        return []
    items = []
    for p in sorted(art_dir.rglob("*")):
        if p.is_file() and not p.is_symlink():
            try:
                st = p.stat()
                items.append({"path": str(p.relative_to(adir)), "bytes": st.st_size})
            except OSError:
                continue
    return items


def _compute_resumable(adir: Path, state: dict[str, Any]) -> bool:
    tid = state.get("thread_id")
    if not tid or not isinstance(tid, str):
        return False
    if state.get("status") == "completed" and not state.get("reuse_thread"):
        return False
    codex_home = adir / "codex_home"
    if codex_home.is_symlink() or not codex_home.is_dir():
        return False
    if state.get("blind_review"):
        if (adir / "snapshot_manifest.json").is_symlink() or not (adir / "snapshot_manifest.json").is_file():
            return False
        if state.get("git_commit"):
            if not state.get("git_commit_resolved"):
                return False
        elif (adir / "blind_workspace").is_symlink() or not (adir / "blind_workspace").is_dir():
            return False
    return any(p.is_file() and not p.is_symlink() for p in codex_home.rglob(f"*{glob.escape(tid)}*.jsonl"))


def _recover_thread_id_from_rollout(codex_home: Path) -> str | None:
    if codex_home.is_symlink() or not codex_home.is_dir():
        return None
    found: set[str] = set()
    for p in sorted(codex_home.rglob("*.jsonl")):
        if p.is_symlink() or not p.is_file():
            continue
        try:
            with p.open("r", encoding="utf-8", errors="replace") as fh:
                for _ in range(16):
                    line = fh.readline()
                    if not line:
                        break
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(obj, dict) and obj.get("type") == "session_meta":
                        pay = obj.get("payload") or {}
                        if isinstance(pay, dict):
                            tid = pay.get("id") or pay.get("session_id")
                            if isinstance(tid, str) and tid.strip():
                                found.add(tid.strip())
                        break
        except OSError:
            continue
    return next(iter(found)) if len(found) == 1 else None


def _matches_scope(state: dict[str, Any] | None, *, owner: str | None, project: str | None) -> bool:
    if not state:
        return False
    if owner and state.get("owner") != owner:
        return False
    if project and state.get("project") != project:
        return False
    return True


def _corrupt_attempt_matches_scope(
    home: Path,
    tid: str,
    aid: str,
    st0: Any,
    *,
    owner: str | None,
    project: str | None,
) -> bool:
    """Resolve ownership for a corrupt/misplaced state.json from trusted spec.json / task.json first."""
    if not owner and not project:
        return True
    sp = read_json(attempt_dir(home, tid, aid) / "spec.json")
    if (
        isinstance(sp, dict)
        and sp.get("task_id") == tid
        and sp.get("attempt_id") == aid
        and (sp.get("owner") is not None or sp.get("project") is not None)
    ):
        return _matches_scope(sp, owner=owner, project=project)
    tm = read_json(task_dir(home, tid) / "task.json")
    if (
        isinstance(tm, dict)
        and tm.get("task_id") == tid
        and (tm.get("owner") is not None or tm.get("project") is not None)
    ):
        return _matches_scope(tm, owner=owner, project=project)
    if (
        isinstance(st0, dict)
        and st0.get("task_id") in (None, tid)
        and st0.get("attempt_id") in (None, aid)
        and (st0.get("owner") is not None or st0.get("project") is not None)
    ):
        return _matches_scope(st0, owner=owner, project=project)
    return False


def _apply_reconstructed_result(
    adir: Path,
    state_path: Path,
    result_path: Path,
    state: dict[str, Any],
    result: dict[str, Any],
    *,
    auth_scrub: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now_rec = utc_now()
    state["status"] = result["status"]
    state["worker_verdict"] = result.get("worker_verdict")
    if not state.get("thread_id") and isinstance(result.get("thread_id"), str) and result.get("thread_id"):
        state["thread_id"] = result["thread_id"]
    if not state.get("turn_id") and isinstance(result.get("turn_id"), str) and result.get("turn_id"):
        state["turn_id"] = result["turn_id"]
    if isinstance(result.get("finished_at"), str) and result.get("finished_at"):
        state["finished_at"] = result["finished_at"]
    elif not state.get("finished_at"):
        state["finished_at"] = now_rec
    state["reconciled_at"] = now_rec
    state["reconciled_from_result"] = True
    state["result_exists"] = True
    state["result_verified"] = True
    state["result_path"] = str(result_path)
    state["last_activity_at"] = now_rec
    if auth_scrub is not None:
        state["auth_scrub"] = auth_scrub
    state.pop("result_integrity_error", None)
    state.pop("verdict_unverified", None)
    state.pop("recorded_worker_verdict", None)
    state["resumable"] = _compute_resumable(adir, state)
    atomic_write_json(state_path, state)
    return {
        "exists": True,
        "reconciled": True,
        "reconstructed_from_result": True,
        "alive": False,
        "state": state,
        "result": result,
    }


def reconcile_attempt(home: Path, task_id: str, attempt_id: str, *, _locked: bool = False) -> dict[str, Any]:
    """Reconcile a single attempt: preserve live PIDs; reconstruct from verified result.json or mark interrupted_unverified."""
    adir = attempt_dir(home, task_id, attempt_id)
    state_path = adir / "state.json"
    result_path = adir / "result.json"
    pres_kind, pres_err = inspect_attempt_presence(adir)
    if pres_kind == "missing":
        return {"exists": False, "task_id": task_id, "attempt_id": attempt_id}
    if pres_kind in ("state_error", "orphaned_artifacts"):
        return {
            "exists": True,
            "corrupt": True,
            "liveness_unknown": True,
            "reconciled": False,
            "alive": False,
            "task_id": task_id,
            "attempt_id": attempt_id,
            "error": pres_err or "corrupt_state_json",
            "state": None,
            "result": None,
        }
    state = read_json(state_path)
    schema_err = _validate_attempt_state(adir, state, expected_task_id=task_id, expected_attempt_id=attempt_id)
    if state is None or schema_err is not None:
        return {
            "exists": True,
            "corrupt": True,
            "liveness_unknown": True,
            "reconciled": False,
            "alive": False,
            "task_id": task_id,
            "attempt_id": attempt_id,
            "error": schema_err or "corrupt_state_json",
            "state": None,
            "result": None,
        }

    if state.get("status") != "running":
        if state.get("status") == "interrupted_unverified" and probe_path(result_path)[0] != "missing":
            cand_res, _ = _validate_terminal_result(
                result_path,
                expected_task_id=task_id,
                expected_attempt_id=attempt_id,
                expected_state=state,
            )
            if cand_res is not None:
                lock_ctx = nullcontext() if _locked else task_lock(home, task_id)
                with lock_ctx:
                    re_st = read_json(state_path)
                    re_e = _validate_attempt_state(adir, re_st, expected_task_id=task_id, expected_attempt_id=attempt_id)
                    if re_st is None or re_e is not None:
                        return {
                            "exists": True,
                            "corrupt": True,
                            "liveness_unknown": True,
                            "reconciled": False,
                            "alive": False,
                            "task_id": task_id,
                            "attempt_id": attempt_id,
                            "error": re_e or "corrupt_state_json",
                            "state": None,
                            "result": None,
                        }
                    state = re_st
                    if state.get("status") == "interrupted_unverified":
                        ver_res, _ = _validate_terminal_result(
                            result_path,
                            expected_task_id=task_id,
                            expected_attempt_id=attempt_id,
                            expected_state=state,
                        )
                        if ver_res is not None:
                            return _apply_reconstructed_result(adir, state_path, result_path, state, ver_res)
        state["resumable"] = _compute_resumable(adir, state)
        result, res_err = _validate_terminal_result(
            result_path,
            expected_task_id=task_id,
            expected_attempt_id=attempt_id,
            expected_state=state,
        )
        state["result_exists"] = result is not None
        state["result_path"] = str(result_path) if result is not None else None
        state["result_verified"] = result is not None
        if res_err:
            state["result_integrity_error"] = res_err
            state["recorded_worker_verdict"] = state.get("worker_verdict")
            state["worker_verdict"] = "INCOMPLETE"
            state["verdict_unverified"] = True
        elif result is None and state.get("worker_verdict") == "PASS":
            state["recorded_worker_verdict"] = "PASS"
            state["verdict_unverified"] = True
        return {
            "exists": True,
            "reconciled": False,
            "alive": False,
            "state": state,
            "result": result,
        }

    pid = state.get("pid")
    starttime = state.get("pid_starttime")
    req_holder_st = bool(state.get("attempt_tag"))
    liveness = probe_pid_liveness(pid, starttime, require_starttime=req_holder_st)
    if liveness == "alive":
        return {
            "exists": True,
            "reconciled": False,
            "alive": True,
            "state": state,
            "result": None,
        }
    if liveness == "unknown":
        return {
            "exists": True,
            "corrupt": False,
            "liveness_unknown": True,
            "reconciled": False,
            "alive": False,
            "task_id": task_id,
            "attempt_id": attempt_id,
            "error": "process_liveness_probe_failed",
            "state": state,
            "result": None,
        }

    # Holder process is dead while state still says running -> reconcile under task lock!
    lock_ctx = nullcontext() if _locked else task_lock(home, task_id)
    with lock_ctx:
        re_state = read_json(state_path)
        re_err = _validate_attempt_state(adir, re_state, expected_task_id=task_id, expected_attempt_id=attempt_id)
        if re_state is None or re_err is not None:
            return {
                "exists": True,
                "corrupt": True,
                "liveness_unknown": True,
                "reconciled": False,
                "alive": False,
                "task_id": task_id,
                "attempt_id": attempt_id,
                "error": re_err or "corrupt_state_json",
                "state": None,
                "result": None,
            }
        state = re_state
        if state.get("status") != "running":
            if state.get("status") == "interrupted_unverified" and probe_path(result_path)[0] != "missing":
                ver_res, _ = _validate_terminal_result(
                    result_path,
                    expected_task_id=task_id,
                    expected_attempt_id=attempt_id,
                    expected_state=state,
                )
                if ver_res is not None:
                    return _apply_reconstructed_result(adir, state_path, result_path, state, ver_res)
            state["resumable"] = _compute_resumable(adir, state)
            result, res_err = _validate_terminal_result(
                result_path,
                expected_task_id=task_id,
                expected_attempt_id=attempt_id,
                expected_state=state,
            )
            state["result_exists"] = result is not None
            state["result_path"] = str(result_path) if result is not None else None
            state["result_verified"] = result is not None
            if res_err:
                state["result_integrity_error"] = res_err
                state["recorded_worker_verdict"] = state.get("worker_verdict")
                state["worker_verdict"] = "INCOMPLETE"
                state["verdict_unverified"] = True
            elif result is None and state.get("worker_verdict") == "PASS":
                state["recorded_worker_verdict"] = "PASS"
                state["verdict_unverified"] = True
            return {
                "exists": True,
                "reconciled": False,
                "alive": False,
                "state": state,
                "result": result,
            }
        re_liveness = probe_pid_liveness(
            state.get("pid"), state.get("pid_starttime"), require_starttime=bool(state.get("attempt_tag"))
        )
        if re_liveness == "alive":
            return {"exists": True, "reconciled": False, "alive": True, "state": state, "result": None}
        if re_liveness == "unknown":
            return {
                "exists": True,
                "corrupt": False,
                "liveness_unknown": True,
                "reconciled": False,
                "alive": False,
                "task_id": task_id,
                "attempt_id": attempt_id,
                "error": "process_liveness_probe_failed",
                "state": state,
                "result": None,
            }

        # Terminate any orphaned App Server process tree (strictly verified starttime, tracked PIDs, or attempt_tag)
        srv_pid = state.get("server_pid")
        srv_start = state.get("server_pid_starttime")
        extra_pids = {
            item["pid"]: item["starttime"]
            for item in (state.get("tracked_pids") or ())
            if isinstance(item, dict)
            and isinstance(item.get("pid"), int) and not isinstance(item.get("pid"), bool)
            and isinstance(item.get("starttime"), int) and not isinstance(item.get("starttime"), bool)
        }
        attempt_tag = state.get("attempt_tag") if isinstance(state.get("attempt_tag"), str) else None
        has_verified_srv = (
            isinstance(srv_pid, int) and not isinstance(srv_pid, bool) and srv_pid > 0
            and isinstance(srv_start, int) and not isinstance(srv_start, bool)
        )
        if has_verified_srv or extra_pids or attempt_tag:
            kill_res = kill_process_tree(
                srv_pid if has_verified_srv else 0,
                grace_s=1.0,
                pgid_hint=srv_pid if has_verified_srv else None,
                min_starttime=srv_start if has_verified_srv else None,
                extra_pids=extra_pids or None,
                attempt_tag=attempt_tag,
                cross_process=True,
            )
            state["process_cleanup"] = kill_res

        _unlink_verified_socket(state.get("control_socket"), socket_path_for(home, task_id, attempt_id))
        auth_scrub = scrub_auth(adir / "codex_home")

        result, res_err = _validate_terminal_result(
            result_path,
            expected_task_id=task_id,
            expected_attempt_id=attempt_id,
            expected_state=state,
        )
        if result is not None:
            # Crash happened after verified result.json was atomically written but before state.json updated.
            return _apply_reconstructed_result(adir, state_path, result_path, state, result, auth_scrub=auth_scrub)

        # Dead without verified result.json -> interrupted_unverified (preserve any mismatched result.json untouched)
        ops = read_operations(adir / "operations.jsonl")
        arts = list_artifacts(adir)
        codex_home = adir / "codex_home"
        if not state.get("thread_id"):
            recovered_tid = _recover_thread_id_from_rollout(codex_home)
            if recovered_tid:
                state["thread_id"] = recovered_tid
                state["thread_id_recovered_from_rollout"] = True
        if state.get("turn_submit_started_at") and not state.get("turn_id"):
            state["turn_dispatch_uncertain"] = True
        state["status"] = "interrupted_unverified"
        state["worker_verdict"] = "INCOMPLETE"
        state["result_exists"] = False
        state["result_verified"] = False
        state["result_path"] = None
        if res_err:
            state["result_integrity_error"] = res_err
        state["reconciled_at"] = utc_now()
        state["last_activity_at"] = utc_now()
        state["auth_scrub"] = auth_scrub
        state["resumable"] = _compute_resumable(adir, state)
        state["artifacts_found"] = arts
        state["operations_count"] = len(ops)
        atomic_write_json(state_path, state)
        return {
            "exists": True,
            "reconciled": True,
            "reconstructed_from_result": False,
            "alive": False,
            "state": state,
            "result": None,
        }


def iter_attempts(home: Path, *, task_id: str | None = None) -> list[tuple[str, str]]:
    if task_id is not None:
        tdirs = [task_dir(home, task_id)]
    else:
        tasks_root = home / "tasks"
        tr_kind, tr_err = probe_path(tasks_root)
        if tr_kind == "missing":
            return []
        if tr_kind == "error":
            raise OSError(f"Failed to stat tasks root {tasks_root}: {tr_err}")
        tdirs = sorted(tasks_root.iterdir())
    pairs: list[tuple[str, str]] = []
    for td in tdirs:
        if task_id is None and not _SAFE_ID.fullmatch(td.name):
            continue
        try:
            st_td = os.stat(td)
        except (FileNotFoundError, NotADirectoryError):
            continue
        if not stat.S_ISDIR(st_td.st_mode):
            continue
        adirs = td / "attempts"
        try:
            st_adirs = os.stat(adirs)
        except (FileNotFoundError, NotADirectoryError):
            continue
        if not stat.S_ISDIR(st_adirs.st_mode):
            continue
        for ad in sorted(adirs.iterdir()):
            if not _SAFE_ID.fullmatch(ad.name):
                continue
            try:
                st_ad = os.lstat(ad)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                pairs.append((td.name, ad.name))
                continue
            if not stat.S_ISDIR(st_ad.st_mode):
                continue
            include = False
            try:
                with os.scandir(ad) as it:
                    for entry in it:
                        if entry.name in _ATTEMPT_PRESENCE_NAMES:
                            include = True
                            break
                        if entry.name == "artifacts":
                            art_has, art_err = _dir_has_any_entry(Path(entry.path))
                            if art_has or art_err is not None:
                                include = True
                                break
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                include = True
            if include:
                pairs.append((td.name, ad.name))
    return pairs


def list_in_flight_detailed(
    home: Path,
    *,
    owner: str | None = None,
    project: str | None = None,
    task_id: str | None = None,
    attempt_id: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    active: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []
    for tid, aid in iter_attempts(home, task_id=task_id):
        if attempt_id is not None and aid != attempt_id:
            continue
        adir = attempt_dir(home, tid, aid)
        try:
            pres_kind, pres_err = inspect_attempt_presence(adir)
            if pres_kind == "missing":
                continue
            if pres_kind in ("state_error", "orphaned_artifacts"):
                if _corrupt_attempt_matches_scope(home, tid, aid, None, owner=owner, project=project):
                    unknown.append({
                        "task_id": tid,
                        "attempt_id": aid,
                        "error": pres_err or "corrupt_state_json",
                        "liveness_unknown": True,
                        "state_path": str(adir / "state.json"),
                    })
                continue
            st0 = read_json(adir / "state.json")
            st0_err = _validate_attempt_state(adir, st0, expected_task_id=tid, expected_attempt_id=aid) if st0 is not None else "corrupt_state_json"
            if st0 is None or st0_err is not None:
                if _corrupt_attempt_matches_scope(home, tid, aid, st0, owner=owner, project=project):
                    unknown.append({
                        "task_id": tid,
                        "attempt_id": aid,
                        "error": st0_err,
                        "liveness_unknown": True,
                        "state_path": str(adir / "state.json"),
                    })
                continue
            if not _matches_scope(st0, owner=owner, project=project):
                continue
            info = reconcile_attempt(home, tid, aid)
            if info.get("corrupt") or info.get("liveness_unknown"):
                unknown.append({
                    "task_id": tid,
                    "attempt_id": aid,
                    "error": info.get("error") or "liveness_unknown",
                    "liveness_unknown": True,
                    "state_path": str(adir / "state.json"),
                })
                continue
            if not info.get("alive"):
                continue
            st = info["state"]
            if not _matches_scope(st, owner=owner, project=project):
                continue
            active.append(st)
        except Exception as exc:
            unknown.append({
                "task_id": tid,
                "attempt_id": aid,
                "error": f"in_flight_check_error: {exc}",
                "liveness_unknown": True,
                "state_path": str(adir / "state.json"),
            })
            continue
    return active, unknown


def list_in_flight(
    home: Path,
    *,
    owner: str | None = None,
    project: str | None = None,
    task_id: str | None = None,
    attempt_id: str | None = None,
) -> list[dict[str, Any]]:
    active, _ = list_in_flight_detailed(
        home,
        owner=owner,
        project=project,
        task_id=task_id,
        attempt_id=attempt_id,
    )
    return active


def recover_all(
    home: Path,
    *,
    owner: str | None = None,
    project: str | None = None,
    recent_limit: int = 50,
) -> dict[str, Any]:
    """Reconcile matching attempts without launching any Codex process or mutating out-of-scope owners."""
    running: list[dict[str, Any]] = []
    interrupted: list[dict[str, Any]] = []
    reconstructed: list[dict[str, Any]] = []
    corrupt_attempts: list[dict[str, Any]] = []
    terminal_all: list[tuple[str, str, str, dict[str, Any]]] = []
    unnotified_all: list[tuple[str, str, str, dict[str, Any]]] = []
    seen_keys: set[tuple[str, str]] = set()
    for tid, aid in iter_attempts(home):
        if (tid, aid) in seen_keys:
            continue
        adir = attempt_dir(home, tid, aid)
        try:
            pres_kind, pres_err = inspect_attempt_presence(adir)
            if pres_kind == "missing":
                continue
            if pres_kind in ("state_error", "orphaned_artifacts"):
                if _corrupt_attempt_matches_scope(home, tid, aid, None, owner=owner, project=project):
                    corrupt_attempts.append({
                        "task_id": tid,
                        "attempt_id": aid,
                        "error": pres_err or "corrupt_state_json",
                        "state_path": str(adir / "state.json"),
                    })
                continue
            st0 = read_json(adir / "state.json")
            st0_schema_err = _validate_attempt_state(adir, st0, expected_task_id=tid, expected_attempt_id=aid) if st0 is not None else "corrupt_state_json"
            if st0 is None or st0_schema_err is not None:
                if _corrupt_attempt_matches_scope(home, tid, aid, st0, owner=owner, project=project):
                    corrupt_attempts.append({
                        "task_id": tid,
                        "attempt_id": aid,
                        "error": st0_schema_err,
                        "state_path": str(adir / "state.json"),
                    })
                continue
            if not _matches_scope(st0, owner=owner, project=project):
                continue
            info = reconcile_attempt(home, tid, aid)
            if info.get("corrupt"):
                corrupt_attempts.append({
                    "task_id": tid,
                    "attempt_id": aid,
                    "error": info.get("error") or "corrupt_state_json",
                    "state_path": str(adir / "state.json"),
                })
                continue
            st = info.get("state")
            if not _matches_scope(st, owner=owner, project=project):
                continue
            seen_keys.add((tid, aid))
            rp = adir / "result.json"
            if info.get("alive"):
                result_exists = False
            else:
                result_exists = isinstance(info.get("result"), dict)
            summary = {
                "task_id": tid,
                "attempt_id": aid,
                "project": st.get("project"),
                "owner": st.get("owner"),
                "status": st.get("status"),
                "worker_verdict": st.get("worker_verdict"),
                "thread_id": st.get("thread_id"),
                "finished_at": st.get("finished_at"),
                "resumable": _compute_resumable(adir, st),
                "reconciled": info.get("reconciled", False),
                "result_exists": result_exists,
                "result_verified": bool(st.get("result_verified", result_exists)),
                "result_path": str(rp) if result_exists else None,
                "artifacts_found": st.get("artifacts_found", []),
                "process_cleanup": st.get("process_cleanup"),
            }
            if st.get("result_integrity_error"):
                summary["result_integrity_error"] = st["result_integrity_error"]
            if st.get("verdict_unverified"):
                summary["verdict_unverified"] = True
            if st.get("stdout_notify_failed"):
                summary["stdout_notify_failed"] = True
            if st.get("completion_notified") is False:
                summary["completion_notified"] = False

            if info.get("alive"):
                running.append(summary)
            elif info.get("reconstructed_from_result") or st.get("reconciled_from_result"):
                reconstructed.append(summary)
            elif st.get("status") == "interrupted_unverified":
                interrupted.append(summary)
            else:
                sort_ts = str(st.get("finished_at") or st.get("last_activity_at") or st.get("started_at") or "")
                compact_term = {
                    "task_id": tid,
                    "attempt_id": aid,
                    "project": st.get("project"),
                    "owner": st.get("owner"),
                    "status": st.get("status"),
                    "worker_verdict": st.get("worker_verdict"),
                    "thread_id": st.get("thread_id"),
                    "finished_at": st.get("finished_at"),
                    "resumable": summary["resumable"],
                    "result_exists": result_exists,
                    "result_verified": summary["result_verified"],
                    "result_path": summary["result_path"],
                }
                if st.get("result_integrity_error"):
                    compact_term["result_integrity_error"] = st["result_integrity_error"]
                if st.get("verdict_unverified"):
                    compact_term["verdict_unverified"] = True
                if st.get("stdout_notify_failed") or st.get("completion_notified") is False:
                    if st.get("stdout_notify_failed"):
                        compact_term["stdout_notify_failed"] = True
                    if st.get("completion_notified") is False:
                        compact_term["completion_notified"] = False
                    unnotified_all.append((sort_ts, tid, aid, compact_term))
                terminal_all.append((sort_ts, tid, aid, compact_term))
        except Exception as exc:
            corrupt_attempts.append({
                "task_id": tid,
                "attempt_id": aid,
                "error": f"reconcile_error: {exc}",
                "state_path": str(adir / "state.json"),
            })
            continue
    terminal_all.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    unnotified_all.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    lim = max(0, int(recent_limit))
    unnotified_limit = max(200, lim)
    recent_terminal = [item[3] for item in terminal_all[:lim]]
    unnotified_terminal = [item[3] for item in unnotified_all[:unnotified_limit]]
    return {
        "running": running,
        "interrupted_unverified": interrupted,
        "reconstructed_completed": reconstructed,
        "recent_terminal": recent_terminal,
        "unnotified_terminal": unnotified_terminal,
        "corrupt_attempts": corrupt_attempts,
        "running_count": len(running),
        "interrupted_count": len(interrupted),
        "reconstructed_count": len(reconstructed),
        "terminal_count": len(terminal_all),
        "terminal_truncated": len(terminal_all) > lim,
        "unnotified_count": len(unnotified_all),
        "unnotified_truncated": len(unnotified_all) > len(unnotified_terminal),
        "corrupt_count": len(corrupt_attempts),
    }


def _parse_iso_ts(ts: Any) -> float | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        from datetime import datetime
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.timestamp()
    except ValueError:
        return None


def gc_codex_homes(home: Path, *, ttl_hours: float = DEFAULT_GC_TTL_HOURS, now: float | None = None) -> dict[str, Any]:
    """Prune expired codex_home & blind_workspace dirs and dead orphan sockets while preserving results & artifacts."""
    if isinstance(ttl_hours, bool) or not isinstance(ttl_hours, (int, float)) or not math.isfinite(ttl_hours) or ttl_hours < 0:
        raise ValueError("ttl_hours must be a finite non-negative number")
    now_ts = time.time() if now is None else now
    cutoff = now_ts - (ttl_hours * 3600.0)
    cleaned: list[dict[str, str]] = []
    failed_cleanups: list[dict[str, str]] = []
    kept: list[dict[str, str]] = []
    alive_sockets: set[str] = set()
    for tid, aid in iter_attempts(home):
        try:
            info = reconcile_attempt(home, tid, aid)
            if info.get("corrupt") or info.get("liveness_unknown") or not info.get("exists") or not isinstance(info.get("state"), dict):
                failed_cleanups.append({
                    "task_id": tid,
                    "attempt_id": aid,
                    "error": info.get("error") or "liveness_unknown_state_corrupt",
                })
                continue
            st = info["state"]
            if info.get("alive"):
                cs = st.get("control_socket")
                if isinstance(cs, str) and cs:
                    alive_sockets.add(cs)
                continue
            adir = attempt_dir(home, tid, aid)
            ch = adir / "codex_home"
            bw = adir / "blind_workspace"
            ch_exists = ch.exists() or ch.is_symlink()
            bw_exists = bw.exists() or bw.is_symlink()
            if not ch_exists and not bw_exists:
                continue
            # Scrub auth.json ONLY when liveness is confirmed dead and codex_home is a real directory
            if ch_exists and not ch.is_symlink():
                scrub_auth(ch)
            last_ts = _parse_iso_ts(st.get("last_activity_at") or st.get("finished_at") or st.get("started_at"))
            if last_ts is None:
                for cand in (ch, bw):
                    try:
                        last_ts = cand.lstat().st_mtime
                        break
                    except OSError:
                        continue
                if last_ts is None:
                    last_ts = 0.0
            one_shot_done = (st.get("status") == "completed" and not st.get("reuse_thread"))
            if one_shot_done or last_ts <= cutoff:
                rm_errors: list[str] = []
                skipped_live = False
                with task_lock(home, tid):
                    st_cur_pre = read_json(adir / "state.json")
                    if _validate_attempt_state(adir, st_cur_pre, expected_task_id=tid, expected_attempt_id=aid) is not None:
                        rm_errors.append("state became corrupt before cleanup")
                    elif st_cur_pre.get("status") == "running" and is_pid_alive(
                        st_cur_pre.get("pid"),
                        st_cur_pre.get("pid_starttime"),
                        require_starttime=bool(st_cur_pre.get("attempt_tag")),
                    ):
                        skipped_live = True
                    else:
                        for target_dir in (ch, bw):
                            try:
                                if target_dir.is_symlink():
                                    target_dir.unlink()
                                elif target_dir.exists():
                                    shutil.rmtree(target_dir)
                            except FileNotFoundError:
                                pass
                            except OSError as exc:
                                rm_errors.append(f"{target_dir.name}: {exc}")
                        removed_all = (not ch.exists() and not ch.is_symlink()) and (not bw.exists() and not bw.is_symlink())
                        if removed_all and not rm_errors:
                            st_path = adir / "state.json"
                            st_cur = read_json(st_path)
                            if st_cur is not None and st_cur.get("resumable") is not False:
                                st_cur["resumable"] = False
                                atomic_write_json(st_path, st_cur)
                if skipped_live:
                    continue
                removed_all = (not ch.exists() and not ch.is_symlink()) and (not bw.exists() and not bw.is_symlink())
                if removed_all and not rm_errors:
                    cleaned.append({"task_id": tid, "attempt_id": aid, "reason": "one_shot_completed" if one_shot_done else "ttl_expired"})
                else:
                    failed_cleanups.append({
                        "task_id": tid,
                        "attempt_id": aid,
                        "error": "; ".join(rm_errors) if rm_errors else "directory still exists after rmtree",
                    })
            else:
                kept.append({"task_id": tid, "attempt_id": aid})
        except Exception as exc:
            failed_cleanups.append({"task_id": tid, "attempt_id": aid, "error": str(exc)})

    cleaned_sockets: list[str] = []
    uid = os.getuid()
    sock_dir = Path(f"/tmp/ab-disp-{uid}")
    try:
        sd_st = sock_dir.lstat()
        if stat.S_ISDIR(sd_st.st_mode) and not stat.S_ISLNK(sd_st.st_mode) and sd_st.st_uid == uid:
            for sp in sorted(sock_dir.glob("*.sock")):
                if str(sp) in alive_sockets:
                    continue
                try:
                    lst = sp.lstat()
                except OSError:
                    continue
                if not stat.S_ISSOCK(lst.st_mode) or lst.st_uid != uid:
                    continue
                if now is None and ttl_hours > 0 and (now_ts - lst.st_mtime) < 5.0:
                    continue
                probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                probe.setblocking(False)
                try:
                    probe.connect(str(sp))
                except ConnectionRefusedError:
                    try:
                        sp.unlink()
                        cleaned_sockets.append(str(sp))
                    except OSError:
                        pass
                except OSError:
                    pass
                finally:
                    probe.close()
    except OSError:
        pass

    return {
        "cleaned": cleaned,
        "failed_cleanups": failed_cleanups,
        "kept": kept,
        "cleaned_count": len(cleaned),
        "failed_cleanup_count": len(failed_cleanups),
        "kept_count": len(kept),
        "cleaned_sockets": cleaned_sockets,
        "cleaned_sockets_count": len(cleaned_sockets),
    }
