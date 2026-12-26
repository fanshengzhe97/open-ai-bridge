"""Client control helpers: steer, cancel, status (with --in-flight guard), recover, and gc."""
from __future__ import annotations

import json
from pathlib import Path
import socket
import time
from typing import Any

from .protocol import REJECTED_STEER_STATUSES, TERMINAL_STATUSES
from .store import (
    _corrupt_attempt_matches_scope,
    _matches_scope,
    _validate_attempt_state,
    _validate_terminal_result,
    attempt_dir,
    dispatch_home,
    gc_codex_homes,
    inspect_attempt_presence,
    iter_attempts,
    list_in_flight_detailed,
    read_json,
    read_operations,
    reconcile_attempt,
    recover_all,
    socket_path_for,
    task_dir,
)


def _send_control(sock_path: Path, payload: dict[str, Any], *, timeout: float = 20.0) -> dict[str, Any]:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(str(sock_path))
        sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        raw = b""
        while b"\n" not in raw and len(raw) < 131072:
            chunk = sock.recv(4096)
            if not chunk:
                break
            raw += chunk
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            raise ConnectionError("control socket closed before valid JSON reply")
        try:
            obj = json.loads(text)
        except ValueError as exc:
            raise ConnectionError(f"control socket returned invalid JSON reply: {exc}") from exc
        if not isinstance(obj, dict):
            raise ConnectionError("control socket returned non-object JSON reply")
        return obj
    finally:
        sock.close()


def _reconcile_after_disconnect(base: Path, task_id: str, attempt_id: str, *, wait_s: float = 0.5) -> dict[str, Any]:
    deadline = time.monotonic() + wait_s
    rec = reconcile_attempt(base, task_id, attempt_id)
    while (rec.get("state") or {}).get("status") == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
        rec = reconcile_attempt(base, task_id, attempt_id)
    return rec


def _reconcile_recorded_op(
    base: Path,
    task_id: str,
    attempt_id: str,
    kind: str,
    op_id: str,
    expected_payload: dict[str, str],
    *,
    state: dict[str, Any] | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    if not op_id:
        return None, None
    adir = attempt_dir(base, task_id, attempt_id)
    ops = read_operations(adir / "operations.jsonl")
    matching: list[dict[str, Any]] = []
    for entry in ops:
        if (
            entry.get("op_id") == op_id
            and entry.get("kind") in ("steer", "cancel")
            and entry.get("delivery_status") != "not_ready_starting"
        ):
            matching.append(entry)

    first = matching[0] if matching else None
    if first is not None:
        if first.get("kind") != kind:
            return "conflict", first
        if kind == "steer":
            if (
                str(first.get("message") or "") != expected_payload.get("message", "")
                or str(first.get("req_thread_id") or "") != expected_payload.get("req_thread_id", "")
                or str(first.get("req_turn_id") or "") != expected_payload.get("req_turn_id", "")
            ):
                return "conflict", first
        elif kind == "cancel":
            if str(first.get("reason") or "").strip() != expected_payload.get("reason", "").strip():
                return "conflict", first

    # Prefer the most authoritative status from operations.jsonl first; fall back to verified result.json
    # when operations.jsonl write failed (ENOSPC) or lagged behind a late ACK.
    def _rank(entry: dict[str, Any]) -> int:
        if entry.get("ok") or entry.get("delivery_status") == "delivered":
            return 4
        if entry.get("delivery_status") in (*REJECTED_STEER_STATUSES, "cancel_requested"):
            return 3
        if entry.get("delivery_status") == "delivery_uncertain":
            return 2
        if entry.get("delivery_status") == "delivery_pending":
            return 1
        return 0

    best_log: dict[str, Any] | None = None
    best_log_rank = -1
    for entry in matching:
        r = _rank(entry)
        if r >= best_log_rank:
            best_log = entry
            best_log_rank = r

    # Also check verified result.json steers_received & uncertain_steers (recovers ENOSPC operations.jsonl failures or late ACKs,
    # and prevents cross-kind cancel reuse of a steer op_id when operations.jsonl write failed)
    def _result_steer_payload_conflict(srec: dict[str, Any], ver_res: dict[str, Any]) -> bool:
        s_msg = str(srec.get("message") or "").strip()
        if s_msg != expected_payload.get("message", ""):
            return True
        if "req_thread_id" in srec or "req_turn_id" in srec:
            if (
                str(srec.get("req_thread_id") or "") != expected_payload.get("req_thread_id", "")
                or str(srec.get("req_turn_id") or "") != expected_payload.get("req_turn_id", "")
            ):
                return True
        else:
            exp_req_turn = expected_payload.get("req_turn_id", "")
            exp_req_tid = expected_payload.get("req_thread_id", "")
            rec_turn = str(srec.get("turn_id") or "")
            rec_tid = str(ver_res.get("thread_id") or "")
            if (exp_req_turn and rec_turn and exp_req_turn != rec_turn) or (exp_req_tid and rec_tid and exp_req_tid != rec_tid):
                return True
        return False

    result_steer: dict[str, Any] | None = None
    if (kind == "steer" and best_log_rank < 4) or (kind == "cancel" and first is None):
        st_obj = state if isinstance(state, dict) else read_json(adir / "state.json")
        ver_res, _ = _validate_terminal_result(
            adir / "result.json",
            expected_task_id=task_id,
            expected_attempt_id=attempt_id,
            expected_state=st_obj if isinstance(st_obj, dict) else None,
        )
        if isinstance(ver_res, dict):
            for srec in ver_res.get("steers_received") or ():
                if isinstance(srec, dict) and srec.get("op_id") == op_id:
                    if kind == "cancel":
                        return "conflict", {"kind": "steer", **srec}
                    if _result_steer_payload_conflict(srec, ver_res):
                        return "conflict", {"kind": "steer", **srec}
                    result_steer = {
                        "ok": True,
                        "kind": "steer",
                        "op_id": op_id,
                        "delivery_status": "delivered",
                        "message": str(srec.get("message") or "").strip(),
                        "turn_id": srec.get("turn_id"),
                        "reconciled_from_result": True,
                    }
                    break
            if result_steer is None and ((kind == "steer" and best_log_rank < 3) or (kind == "cancel" and first is None)):
                for rrec in ver_res.get("rejected_steers") or ():
                    if isinstance(rrec, dict) and rrec.get("op_id") == op_id:
                        if kind == "cancel":
                            return "conflict", {"kind": "steer", **rrec}
                        if _result_steer_payload_conflict(rrec, ver_res):
                            return "conflict", {"kind": "steer", **rrec}
                        r_dstatus = str(rrec.get("delivery_status") or "rejected_rpc")
                        if r_dstatus not in REJECTED_STEER_STATUSES:
                            r_dstatus = "rejected_rpc"
                        result_steer = {
                            "ok": False,
                            "kind": "steer",
                            "op_id": op_id,
                            "delivery_status": r_dstatus,
                            "message": str(rrec.get("message") or "").strip(),
                            "turn_id": rrec.get("turn_id"),
                            "reconciled_from_result": True,
                        }
                        break
            if result_steer is None and ((kind == "steer" and best_log_rank < 2) or (kind == "cancel" and first is None)):
                for urec in ver_res.get("uncertain_steers") or ():
                    if isinstance(urec, dict) and urec.get("op_id") == op_id:
                        if kind == "cancel":
                            return "conflict", {"kind": "steer", **urec}
                        if _result_steer_payload_conflict(urec, ver_res):
                            return "conflict", {"kind": "steer", **urec}
                        result_steer = {
                            "ok": False,
                            "kind": "steer",
                            "op_id": op_id,
                            "delivery_status": "delivery_uncertain",
                            "message": str(urec.get("message") or "").strip(),
                            "turn_id": urec.get("turn_id"),
                            "reconciled_from_result": True,
                        }
                        break

    if result_steer is not None:
        return "exact", result_steer
    if best_log is None:
        return None, None
    return "exact", best_log


def send_steer(
    *,
    task_id: str,
    attempt_id: str,
    op_id: str,
    message: str,
    thread_id: str | None = None,
    turn_id: str | None = None,
    home: Path | None = None,
    timeout: float = 28.0,
) -> dict[str, Any]:
    if not isinstance(op_id, str) or not op_id.strip() or not isinstance(message, str) or not message.strip():
        return {"ok": False, "delivery_status": "invalid", "reason": "op_id and message are required"}
    base = dispatch_home(home)
    rec = reconcile_attempt(base, task_id, attempt_id)
    if not rec.get("exists"):
        return {"ok": False, "delivery_status": "not_found", "reason": "attempt does not exist"}
    if rec.get("corrupt") or not isinstance(rec.get("state"), dict):
        return {"ok": False, "delivery_status": "corrupt_state", "reason": rec.get("error") or "corrupt attempt state"}
    st = rec["state"]
    if st.get("status") in TERMINAL_STATUSES:
        match_kind, recorded = _reconcile_recorded_op(
            base,
            task_id,
            attempt_id,
            "steer",
            op_id,
            {
                "message": message.strip(),
                "req_thread_id": str(thread_id or ""),
                "req_turn_id": str(turn_id or ""),
            },
            state=st,
        )
        if match_kind == "conflict" and recorded is not None:
            return {
                "ok": False,
                "op_id": op_id,
                "delivery_status": "rejected_conflict",
                "existing_op": recorded.get("kind"),
                "status": st.get("status"),
                "reason": "op_id already used for a different operation or payload",
            }
        if match_kind == "exact" and recorded is not None:
            rec_dstatus = recorded.get("delivery_status", "rejected_completed")
            if rec_dstatus == "delivery_pending":
                rec_dstatus = "delivery_uncertain"
            out_rec: dict[str, Any] = {
                "ok": bool(recorded.get("ok")),
                "op_id": op_id,
                "delivery_status": "duplicate" if recorded.get("ok") else rec_dstatus,
                "status": st.get("status"),
                "reconciled_from_log": not bool(recorded.get("reconciled_from_result")),
            }
            if recorded.get("reconciled_from_result"):
                out_rec["reconciled_from_result"] = True
            return out_rec
        return {
            "ok": False,
            "op_id": op_id,
            "delivery_status": "rejected_completed",
            "status": st.get("status"),
            "reason": f"attempt already in terminal status: {st.get('status')}",
        }
    expected_sock = socket_path_for(base, task_id, attempt_id)
    raw_sock = st.get("control_socket")
    sock_path = Path(raw_sock) if isinstance(raw_sock, str) and raw_sock.strip() and Path(raw_sock) == expected_sock else expected_sock
    req: dict[str, Any] = {
        "op": "steer",
        "attempt_id": attempt_id,
        "op_id": op_id,
        "message": message,
    }
    if thread_id:
        req["thread_id"] = thread_id
    if turn_id:
        req["turn_id"] = turn_id
    try:
        return _send_control(sock_path, req, timeout=timeout)
    except OSError as exc:
        # Attempt may have exited between reconcile and connect or while replying
        rec2 = _reconcile_after_disconnect(base, task_id, attempt_id)
        st2 = rec2.get("state") or {}
        match_kind, recorded = _reconcile_recorded_op(
            base,
            task_id,
            attempt_id,
            "steer",
            op_id,
            {
                "message": message.strip(),
                "req_thread_id": str(thread_id or ""),
                "req_turn_id": str(turn_id or ""),
            },
            state=st2,
        )
        if match_kind == "conflict" and recorded is not None:
            return {
                "ok": False,
                "op_id": op_id,
                "delivery_status": "rejected_conflict",
                "existing_op": recorded.get("kind"),
                "status": st2.get("status"),
                "reconciled_after_disconnect": True,
                "reason": "op_id already used for a different operation or payload",
            }
        if match_kind == "exact" and recorded is not None:
            disc_dstatus = recorded.get("delivery_status", "delivered" if recorded.get("ok") else "rejected_completed")
            if disc_dstatus == "delivery_pending":
                disc_dstatus = "delivery_uncertain"
            out_disc: dict[str, Any] = {
                "ok": bool(recorded.get("ok")),
                "op_id": op_id,
                "delivery_status": disc_dstatus,
                "status": st2.get("status"),
                "reconciled_after_disconnect": True,
            }
            if recorded.get("reconciled_from_result"):
                out_disc["reconciled_from_result"] = True
            return out_disc
        if st2.get("status") in TERMINAL_STATUSES:
            return {
                "ok": False,
                "op_id": op_id,
                "delivery_status": "rejected_completed",
                "status": st2.get("status"),
                "reason": "attempt finished before steer connected",
            }
        return {"ok": False, "op_id": op_id, "delivery_status": "connection_failed", "reason": str(exc)}


def send_cancel(
    *,
    task_id: str,
    attempt_id: str,
    op_id: str,
    reason: str = "cancelled by controller",
    home: Path | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    if not isinstance(op_id, str) or not op_id.strip():
        return {"ok": False, "delivery_status": "invalid", "reason": "op_id is required"}
    norm_reason = (reason.strip() if isinstance(reason, str) else "") or "cancelled by controller"
    base = dispatch_home(home)
    rec = reconcile_attempt(base, task_id, attempt_id)
    if not rec.get("exists"):
        return {"ok": False, "delivery_status": "not_found", "reason": "attempt does not exist"}
    if rec.get("corrupt") or not isinstance(rec.get("state"), dict):
        return {"ok": False, "delivery_status": "corrupt_state", "reason": rec.get("error") or "corrupt attempt state"}
    st = rec["state"]
    if st.get("status") in TERMINAL_STATUSES:
        match_kind, recorded = _reconcile_recorded_op(
            base,
            task_id,
            attempt_id,
            "cancel",
            op_id,
            {"reason": norm_reason},
            state=st,
        )
        if match_kind == "conflict" and recorded is not None:
            return {
                "ok": False,
                "op_id": op_id,
                "delivery_status": "rejected_conflict",
                "existing_op": recorded.get("kind"),
                "status": st.get("status"),
                "reason": "op_id already used for a different operation or payload",
            }
        return {"ok": True, "op_id": op_id, "delivery_status": "already_terminal", "status": st.get("status")}
    expected_sock = socket_path_for(base, task_id, attempt_id)
    raw_sock = st.get("control_socket")
    sock_path = Path(raw_sock) if isinstance(raw_sock, str) and raw_sock.strip() and Path(raw_sock) == expected_sock else expected_sock
    try:
        return _send_control(
            sock_path,
            {"op": "cancel", "attempt_id": attempt_id, "op_id": op_id, "reason": norm_reason},
            timeout=timeout,
        )
    except OSError as exc:
        rec2 = _reconcile_after_disconnect(base, task_id, attempt_id)
        st2 = rec2.get("state") or {}
        status2 = st2.get("status")
        match_kind, recorded = _reconcile_recorded_op(
            base,
            task_id,
            attempt_id,
            "cancel",
            op_id,
            {"reason": norm_reason},
            state=st2,
        )
        if match_kind == "conflict" and recorded is not None:
            return {
                "ok": False,
                "op_id": op_id,
                "delivery_status": "rejected_conflict",
                "existing_op": recorded.get("kind"),
                "status": status2,
                "reconciled_after_disconnect": True,
                "reason": "op_id already used for a different operation or payload",
            }
        if match_kind == "exact" and recorded is not None:
            return {
                "ok": True,
                "op_id": op_id,
                "delivery_status": "cancel_requested",
                "status": status2,
                "reconciled_after_disconnect": True,
            }
        if status2 == "cancelled":
            return {
                "ok": True,
                "op_id": op_id,
                "delivery_status": "already_terminal",
                "status": status2,
                "reconciled_after_disconnect": True,
            }
        if status2 in TERMINAL_STATUSES:
            return {
                "ok": True,
                "op_id": op_id,
                "delivery_status": "already_terminal",
                "status": status2,
            }
        return {
            "ok": False,
            "op_id": op_id,
            "delivery_status": "connection_failed",
            "status": status2,
            "reason": str(exc),
        }


def get_status(
    *,
    task_id: str | None = None,
    attempt_id: str | None = None,
    in_flight_only: bool = False,
    owner: str | None = None,
    project: str | None = None,
    recent_limit: int = 50,
    home: Path | None = None,
) -> dict[str, Any]:
    if attempt_id and not task_id:
        raise ValueError("--attempt-id requires --task-id")
    base = dispatch_home(home)
    if in_flight_only:
        active, unknown = list_in_flight_detailed(base, owner=owner, project=project, task_id=task_id, attempt_id=attempt_id)
        return {
            "in_flight_count": len(active),
            "in_flight": active,
            "unknown_liveness_count": len(unknown),
            "unknown_liveness": unknown,
        }
    if task_id and attempt_id:
        adir_q = attempt_dir(base, task_id, attempt_id)
        st_path = adir_q / "state.json"
        pres_kind, pres_err = inspect_attempt_presence(adir_q)
        if pres_kind == "missing":
            return {"exists": False, "task_id": task_id, "attempt_id": attempt_id}
        if pres_kind in ("state_error", "orphaned_artifacts"):
            if (owner or project) and not _corrupt_attempt_matches_scope(
                base, task_id, attempt_id, None, owner=owner, project=project
            ):
                return {
                    "exists": False,
                    "filtered_out": True,
                    "task_id": task_id,
                    "attempt_id": attempt_id,
                }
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
        st_pre = read_json(st_path)
        if (
            isinstance(st_pre, dict)
            and _validate_attempt_state(adir_q, st_pre, expected_task_id=task_id, expected_attempt_id=attempt_id) is None
            and (owner or project)
            and not _matches_scope(st_pre, owner=owner, project=project)
        ):
            return {
                "exists": False,
                "filtered_out": True,
                "task_id": task_id,
                "attempt_id": attempt_id,
            }
        rec = reconcile_attempt(base, task_id, attempt_id)
        if not rec.get("exists"):
            return {"exists": False, "task_id": task_id, "attempt_id": attempt_id}
        if rec.get("corrupt"):
            if (owner or project) and not _corrupt_attempt_matches_scope(
                base, task_id, attempt_id, st_pre, owner=owner, project=project
            ):
                return {
                    "exists": False,
                    "filtered_out": True,
                    "task_id": task_id,
                    "attempt_id": attempt_id,
                }
            return rec
        st0 = rec.get("state")
        if (owner or project) and not _matches_scope(st0, owner=owner, project=project):
            return {
                "exists": False,
                "filtered_out": True,
                "task_id": task_id,
                "attempt_id": attempt_id,
            }
        return rec
    if task_id:
        tdir = task_dir(base, task_id)
        task_meta = read_json(tdir / "task.json")
        attempts: list[dict[str, Any]] = []
        for tid, aid in iter_attempts(base, task_id=task_id):
            adir_i = attempt_dir(base, tid, aid)
            pres_kind, pres_err = inspect_attempt_presence(adir_i)
            if pres_kind == "missing":
                continue
            if pres_kind in ("state_error", "orphaned_artifacts"):
                if (owner or project) and not _corrupt_attempt_matches_scope(base, tid, aid, None, owner=owner, project=project):
                    continue
                attempts.append({
                    "exists": True,
                    "corrupt": True,
                    "liveness_unknown": True,
                    "reconciled": False,
                    "alive": False,
                    "task_id": tid,
                    "attempt_id": aid,
                    "error": pres_err or "corrupt_state_json",
                    "state": None,
                    "result": None,
                })
                continue
            if owner or project:
                st0 = read_json(adir_i / "state.json")
                st0_err = _validate_attempt_state(adir_i, st0, expected_task_id=tid, expected_attempt_id=aid) if st0 is not None else "corrupt_state_json"
                if st0 is None or st0_err is not None:
                    if not _corrupt_attempt_matches_scope(base, tid, aid, st0, owner=owner, project=project):
                        continue
                elif not _matches_scope(st0, owner=owner, project=project):
                    continue
            rec_item = reconcile_attempt(base, tid, aid)
            if rec_item.get("exists"):
                attempts.append(rec_item)
        existing_attempt_ids = {
            str((item.get("state") or {}).get("attempt_id") or item.get("attempt_id") or "")
            for item in attempts
            if isinstance(item, dict)
        }
        healthy_attempts = [
            item for item in attempts if isinstance(item, dict) and isinstance(item.get("state"), dict)
        ]
        task_meta_stale = (
            task_meta is not None
            and task_meta.get("latest_attempt_id") not in existing_attempt_ids
        )
        task_meta_out_of_scope = (
            bool(owner or project)
            and (task_meta is None or not _matches_scope(task_meta, owner=owner, project=project))
        )
        if task_meta_stale or task_meta_out_of_scope:
            if not healthy_attempts:
                if task_meta_out_of_scope:
                    task_meta = None
            else:
                latest = max(
                    healthy_attempts,
                    key=lambda item: (
                        str((item.get("state") or {}).get("started_at") or ""),
                        str((item.get("state") or {}).get("attempt_id") or ""),
                    ),
                )
                lst = latest.get("state") or {}
                laid = str(lst.get("attempt_id") or "")
                lspec = read_json(attempt_dir(base, task_id, laid) / "spec.json") if laid else None
                task_meta = {
                    "schema_version": lst.get("schema_version"),
                    "task_id": task_id,
                    "project": lst.get("project"),
                    "owner": lst.get("owner"),
                    "latest_attempt_id": laid,
                    "updated_at": lst.get("last_activity_at") or lst.get("finished_at") or lst.get("started_at"),
                    "spec": lspec,
                    "scoped_summary": True,
                }
        return {
            "task_id": task_id,
            "task": task_meta,
            "attempts": attempts,
        }
    return recover_all(base, owner=owner, project=project, recent_limit=recent_limit)


def run_recover(
    *,
    owner: str | None = None,
    project: str | None = None,
    recent_limit: int = 50,
    home: Path | None = None,
) -> dict[str, Any]:
    return recover_all(dispatch_home(home), owner=owner, project=project, recent_limit=recent_limit)


def run_gc(*, ttl_hours: float = 72.0, home: Path | None = None) -> dict[str, Any]:
    return gc_codex_homes(dispatch_home(home), ttl_hours=ttl_hours)
