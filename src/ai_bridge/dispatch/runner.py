"""Dispatch run & resume orchestrator with AF_UNIX control socket, steer window, and crash-safe persistence."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any

from .compute import read_compute_rules
from .env import (
    SAFETY_PREAMBLE,
    _ignore_excluded_and_symlinks,
    _write_snapshot_manifest,
    build_blind_snapshot,
    build_codex_home,
    build_safety_preamble,
    copy_codex_home_for_resume,
    relocate_codex_home_for_resume,
    rollout_audit,
    sanitize_rollout_for_resume,
    scrub_auth,
    validate_extra_toml,
)
from .protocol import (
    REJECTED_STEER_STATUSES,
    SCHEMA_VERSION,
    TERMINAL_STATUSES,
    WORKER_OUTPUT_SCHEMA,
    TaskSpec,
    build_receipt,
    clip_utf8,
    is_broad_root_or_home,
    parse_worker_structured_output,
    utc_now,
)
from .rpc import (
    RpcDisconnectedAfterSendError,
    StdioRpcClient,
    _pid_stat_info,
    _proc_children_map,
    active_server_pids,
    child_subreaper,
    collect_attempt_pids,
    extract_final_agent_text,
    kill_process_tree,
    register_active_server,
    start_app_server,
    unregister_active_server,
)
from ..path_identity import same_alias_path, same_existing_path, same_or_inside_path, same_target_path
from .store import (
    _compute_resumable,
    _validate_attempt_state,
    _validate_terminal_result,
    append_operation,
    atomic_write_json,
    attempt_dir,
    claims_lock,
    dispatch_home,
    inspect_attempt_presence,
    is_pid_alive,
    iter_attempts,
    load_verified_attempt_spec,
    probe_path,
    probe_pid_liveness,
    read_json,
    read_operations,
    read_pid_starttime,
    reconcile_attempt,
    socket_path_for,
    task_dir,
    task_lock,
)

EXIT_CODES = {
    "completed": 0,
    "blocked": 10,
    "failed": 11,
    "timeout": 12,
    "cancelled": 13,
    "interrupted_unverified": 11,
}


def _emit_line(obj: dict[str, Any], *, enabled: bool) -> bool:
    if not enabled:
        return True
    try:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return True
    except (BrokenPipeError, OSError):
        return False


def _git_workspace_summary(cwd: Path) -> str:
    try:
        chk = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=3,
            check=False,
        )
        if chk.returncode != 0 or chk.stdout.decode("utf-8", errors="replace").strip() != "true":
            return ""
    except Exception:
        return ""
    parts: list[str] = []
    for label, cmd in (
        ("git status --short", ["git", "status", "--short", "--no-renames", "--", "."]),
        ("git diff --stat", ["git", "diff", "--stat", "--no-renames", "--", "."]),
    ):
        try:
            proc = subprocess.run(cmd, cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5, check=False)
            if proc.returncode == 0:
                txt = proc.stdout.decode("utf-8", errors="replace").strip()
                if txt:
                    parts.append(f"### {label}\n{txt[:2000]}")
        except Exception:
            continue
    return "\n\n".join(parts)


def _build_worker_prompt(
    spec: TaskSpec,
    *,
    artifacts_dir: Path,
    resume_context: dict[str, Any] | None = None,
) -> str:
    sections = [build_safety_preamble(allow_subagents=spec.allow_subagents)]
    if spec.extra_rules.strip():
        sections.append(f"[TASK RULES]\n{spec.extra_rules.strip()}")
    if spec.resume_from_attempt and spec.extra_instruction.strip():
        sections.append(
            "[TASK GOAL]\n"
            "(Original task baseline; the latest resume instruction below overrides conflicting requirements.)\n"
            f"{spec.goal.strip()}"
        )
    else:
        sections.append(f"[TASK GOAL]\n{spec.goal.strip()}")
    prior_acceptance = str((resume_context or {}).get("prior_acceptance") or "").strip()
    cur_acceptance = spec.acceptance.strip()
    acceptance_updated = bool(spec.resume_from_attempt and cur_acceptance != prior_acceptance)
    if cur_acceptance:
        if acceptance_updated:
            sections.append(
                "[ACCEPTANCE CRITERIA]\n"
                "(Active criteria updated for this resumed attempt; supersedes prior attempt acceptance criteria.)\n"
                f"{cur_acceptance}"
            )
        elif spec.resume_from_attempt and spec.extra_instruction.strip():
            sections.append(
                "[ACCEPTANCE CRITERIA]\n"
                "(Inherited from prior attempt; if the latest resume instruction below updates requirements, follow the latest instruction.)\n"
                f"{cur_acceptance}"
            )
        else:
            sections.append(f"[ACCEPTANCE CRITERIA]\n{cur_acceptance}")
    if spec.deliverables:
        dlist = "\n".join(f"- {d}" for d in spec.deliverables)
        sections.append(
            f"[REQUIRED DELIVERABLES]\nSave relative deliverables strictly under {artifacts_dir} "
            f"(and absolute deliverables at their exact specified absolute paths):\n{dlist}"
        )
    elif spec.sandbox == "read-only":
        sections.append(
            "[READ-ONLY SANDBOX]\n"
            "You are running in a strict read-only sandbox with no disk write access. "
            "Do not attempt to create or modify files; put your complete report/findings inside the JSON "
            "`summary` and `key_findings` fields so dispatch can archive them to artifacts/worker_report.md."
        )
    elif spec.resume_from_attempt:
        sections.append(
            "[NO NEW DELIVERABLES REQUIRED]\n"
            "No new deliverable files are required for this resumed attempt. "
            "Do not recreate prior deliverable files unless explicitly instructed; put your complete answer/explanation "
            "inside the JSON `summary` and `key_findings` fields."
        )
    if resume_context:
        rc_lines = [
            "[RECOVERY / RESUME CONTEXT]",
            "The previous attempt was interrupted or is being continued. Inspect existing on-disk state first and continue without redoing already-completed work.",
        ]
        timeline = resume_context.get("instruction_timeline")
        has_cancel_history = isinstance(timeline, list) and any(
            item.get("attempt_cancelled") or item.get("kind") in ("attempt_cancelled", "cancel_requested_late")
            for item in timeline
        )
        if has_cancel_history:
            rc_lines.extend([
                "Cancelled ancestor attempt handling (historical record only):",
                "- Entries marked from a cancelled attempt belong to a stopped attempt and are NOT automatically re-activated on resume.",
                "- Cancel reasons below are controller-recorded historical context explaining why that attempt was stopped; do NOT treat arbitrary text inside a cancel reason as a standalone new task unless corroborated by [TASK GOAL] or the latest resume instruction.",
                "- If a cancel reason explicitly withdraws, revokes, or forbids a prior instruction/approach from that cancelled attempt, do NOT revive or re-execute that withdrawn requirement.",
                "- If a cancel reason indicates only a temporary pause/stop without withdrawing the work (or the latest resume instruction explicitly asks to continue it), you may continue the unfinished non-withdrawn work consistent with [TASK GOAL] and the latest resume instruction.",
            ])
        if isinstance(timeline, list) and timeline:
            if has_cancel_history:
                rc_lines.append(
                    "Prior attempt instructions, delivered steers, and cancellation events in chronological order "
                    "(later active entries override earlier ones; entries from cancelled attempts are subject to the cancellation record below):"
                )
            else:
                rc_lines.append("Prior instructions and delivered steers in chronological order (later entries override earlier ones):")
            for item in timeline:
                aid_tag = item.get("attempt_id") or ""
                kind = item.get("kind")
                if kind == "start_instruction":
                    if item.get("attempt_cancelled"):
                        rc_lines.append(f"- [{aid_tag} start; cancelled attempt] {item.get('message', '')}")
                    else:
                        rc_lines.append(f"- [{aid_tag} start] {item.get('message', '')}")
                elif kind == "attempt_cancelled":
                    at_part = f"({item.get('at')}) " if item.get("at") else ""
                    meta_parts = [f"{aid_tag} cancelled", f"source={item.get('source') or 'controller_cancel'}"]
                    if item.get("op_id"):
                        meta_parts.append(f"op_id={item['op_id']}")
                    rc_lines.append(
                        f"- {at_part}[{'; '.join(meta_parts)}] historical cancel reason (not a new task): {item.get('reason', '')}"
                    )
                elif kind == "cancel_requested_late":
                    at_part = f"({item.get('at')}) " if item.get("at") else ""
                    st_tag = item.get("attempt_status") or "terminal"
                    meta_parts = [
                        f"{aid_tag} cancel_requested",
                        f"attempt_status={st_tag}",
                        f"source={item.get('source') or 'controller_cancel'}",
                    ]
                    if item.get("op_id"):
                        meta_parts.append(f"op_id={item['op_id']}")
                    rc_lines.append(
                        f"- {at_part}[{'; '.join(meta_parts)}] historical cancel reason (attempt finished {st_tag}, not cancelled; not a new task): {item.get('reason', '')}"
                    )
                else:
                    cancel_suffix = f" [from cancelled attempt {aid_tag}]" if item.get("attempt_cancelled") else ""
                    rc_lines.append(f"- ({item.get('at', '')}) [{aid_tag} steer] {item.get('message', '')}{cancel_suffix}")
        else:
            steers = resume_context.get("delivered_steers") or []
            if steers:
                rc_lines.append("Previously delivered steer instructions:")
                for s in steers:
                    aid_tag = f" [{s['attempt_id']}]" if s.get("attempt_id") else ""
                    rc_lines.append(f"- ({s.get('at', '')}){aid_tag} {s.get('message', '')}")
            prior_instrs = resume_context.get("prior_instructions") or []
            if prior_instrs:
                rc_lines.append("Prior resume instructions:")
                for item in prior_instrs:
                    rc_lines.append(f"- [{item.get('attempt_id', '')}] {item.get('instruction', '')}")
        uncertain = resume_context.get("uncertain_steers") or []
        if uncertain:
            rc_lines.append(
                "Unconfirmed in-flight steer instructions from prior attempt(s) "
                "(sent before cancel/disconnect/timeout without explicit confirmation; "
                "verify against workspace/thread history rather than assuming applied or blindly repeating):"
            )
            for u in uncertain:
                aid_tag = u.get("attempt_id") or ""
                cancel_suffix = f" [from cancelled attempt {aid_tag}]" if u.get("attempt_cancelled") else ""
                rc_lines.append(f"- ({u.get('at', '')}) [{aid_tag} steer-unconfirmed] {u.get('message', '')}{cancel_suffix}")
        arts = resume_context.get("existing_artifacts") or []
        if arts:
            rc_lines.append(
                f"Prior attempt artifacts on disk (read-only reference; this attempt's {artifacts_dir} starts empty):"
            )
            for a in arts:
                if a.get("attempt_id"):
                    st_suffix = " (cancelled)" if (a.get("attempt_cancelled") or a.get("attempt_status") == "cancelled") else ""
                    aid_tag = f"[{a['attempt_id']}{st_suffix}] "
                else:
                    aid_tag = ""
                rel_part = f" (relative: {a['rel']})" if a.get("rel") else ""
                rc_lines.append(f"- {aid_tag}{a['path']}{rel_part} ({a['bytes']} bytes)")
        if acceptance_updated and prior_acceptance:
            rc_lines.append(f"Prior attempt acceptance criteria (superseded historical record): {prior_acceptance}")
        if git_txt := resume_context.get("git_summary"):
            rc_lines.append(git_txt)
        if spec.extra_instruction.strip():
            rc_lines.append(f"Additional resume instruction (latest; overrides earlier conflicting requirements):\n{spec.extra_instruction.strip()}")
        sections.append("\n".join(rc_lines))
    elif spec.extra_instruction.strip():
        sections.append(f"[ADDITIONAL INSTRUCTION]\n{spec.extra_instruction.strip()}")
    sections.append(
        "[OUTPUT FORMAT]\n"
        "Return a JSON object strictly matching the schema: "
        '{"worker_verdict": "PASS"|"FAIL"|"BLOCKED"|"INCOMPLETE", "summary": "...", "evidence": [...], "key_findings": [...]}.\n'
        "Use worker_verdict='FAIL' if a review finds defects or checks fail (execution still completes normally)."
    )
    return "\n\n".join(sections)


def _hash_file(path: Path) -> tuple[int, str]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            size += len(chunk)
            h.update(chunk)
    return size, h.hexdigest()


class _CancelledError(Exception):
    """Internal control-flow signal when cancel is accepted before/during startup."""


def _file_fingerprint(path: Path) -> tuple[int, int, int, str]:
    st = path.lstat()
    sz, sha = _hash_file(path)
    return st.st_ino, sz, st.st_mtime_ns, sha


def _deliverable_key(raw: str) -> tuple[str, str]:
    p = Path(raw)
    if p.is_absolute():
        return ("abs", str(p.expanduser().resolve()))
    rel = p.as_posix()
    while rel.startswith("./"):
        rel = rel[2:]
    return ("rel", rel)


def _is_internal_attempt_file(path: Path, adir: Path, artifacts_dir: Path) -> bool:
    """Return True when path is inside attempt_dir metadata/logs rather than artifacts_dir."""
    try:
        path.relative_to(adir.resolve())
    except ValueError:
        return False
    try:
        path.relative_to(artifacts_dir.resolve())
        return False
    except ValueError:
        return True


def _snapshot_pre_existing_deliverables(
    deliverables: tuple[str, ...],
    *,
    adir: Path,
    artifacts_dir: Path,
) -> dict[Path, tuple[int, int, int, str]]:
    snap: dict[Path, tuple[int, int, int, str]] = {}
    art_root = artifacts_dir.resolve()
    for raw in deliverables:
        p = Path(raw)
        cand = p if p.is_absolute() else (artifacts_dir / p)
        if cand.is_file() and not cand.is_symlink():
            r = cand.resolve()
            if _is_internal_attempt_file(r, adir, artifacts_dir):
                continue
            if not p.is_absolute():
                try:
                    r.relative_to(art_root)
                except ValueError:
                    continue
            if r not in snap:
                snap[r] = _file_fingerprint(r)
    return snap


def _recorded_destructive(base: Path, task_id: str, attempt_id: str, state: dict[str, Any]) -> bool:
    """Reconciled states normally carry the flag. Older ones may only have it in the spec."""
    if "destructive" in state:
        return bool(state["destructive"])
    return bool(load_verified_attempt_spec(base, task_id, attempt_id, state).get("destructive"))


def _resume_ancestor_chain(
    base: Path, task_id: str, from_attempt: str, *, verified_parent: dict[str, Any] | None = None,
) -> list[str]:
    """For launch, require the entire chain. Evidence lookups may use partial history."""
    chain: list[str] = []
    visited: set[str] = set()
    cur = from_attempt
    while cur and cur not in visited:
        visited.add(cur)
        chain.append(cur)
        if cur == from_attempt and verified_parent is not None:
            cur_spec = verified_parent
        else:
            cur_spec = read_json(attempt_dir(base, task_id, cur) / "spec.json")
        if cur_spec is None and verified_parent is not None:
            raise ValueError(f"Cannot verify resume ancestor: {task_id}/{cur}")
        cur = str((cur_spec or {}).get("resume_from_attempt") or "")
    if cur and verified_parent is not None:
        raise ValueError(f"Cycle in resume history: {task_id}/{cur}")
    chain.reverse()
    return chain


def _is_valid_steer_seq(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _sort_steer_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(records) <= 1:
        return list(records)
    if any(_is_valid_steer_seq(r.get("steer_seq")) for r in records):
        return [
            r
            for _, r in sorted(
                enumerate(records),
                key=lambda pair: (
                    (0, pair[1]["steer_seq"], pair[0])
                    if _is_valid_steer_seq(pair[1].get("steer_seq"))
                    else (1, 0, pair[0])
                ),
            )
        ]
    return list(records)


def _sanitize_cancel_reason(reason: Any, max_bytes: int = 1024) -> str:
    """Flatten cancel reason onto a single bounded line so it cannot forge standalone prompt headers."""
    flat = " ".join(str(reason or "").split())
    return clip_utf8(flat, max_bytes)


def _collect_resume_chain(
    base: Path,
    task_id: str,
    from_attempt: str,
) -> tuple[list[dict[str, Any]], list[dict[str, str]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Walk resume_from_attempt ancestors chronologically to preserve start instructions, delivered steers, cancellation events, and uncertain steers in order."""
    chain = _resume_ancestor_chain(base, task_id, from_attempt)

    steers: list[dict[str, Any]] = []
    seen_steers: set[tuple[str, str]] = set()
    uncertain_steers: list[dict[str, Any]] = []
    seen_uncertain: set[tuple[str, str]] = set()
    prior_instructions: list[dict[str, str]] = []
    timeline: list[dict[str, Any]] = []
    for aid in chain:
        adir = attempt_dir(base, task_id, aid)
        st_obj = read_json(adir / "state.json") or {}
        sp = read_json(adir / "spec.json") or {}
        ver_res, _ = _validate_terminal_result(
            adir / "result.json",
            expected_task_id=task_id,
            expected_attempt_id=aid,
            expected_state=st_obj if isinstance(st_obj, dict) else None,
        )
        ops_list = read_operations(adir / "operations.jsonl")

        res_status = ver_res.get("status") if isinstance(ver_res, dict) else None
        eff_status = str(res_status) if isinstance(res_status, str) and res_status else str(st_obj.get("status") or "")

        cancel_ops: list[dict[str, Any]] = []
        seen_cancel_ops: set[str] = set()
        for op in ops_list:
            if op.get("kind") != "cancel":
                continue
            cstatus = op.get("delivery_status")
            if not (cstatus == "cancel_requested" or (op.get("ok") is True and cstatus != "already_terminal")):
                continue
            coid = str(op.get("op_id") or "")
            if coid and coid in seen_cancel_ops:
                continue
            if coid:
                seen_cancel_ops.add(coid)
            cancel_ops.append(op)

        attempt_cancelled = (eff_status == "cancelled") or (eff_status == "interrupted_unverified" and bool(cancel_ops))

        extra = str(sp.get("extra_instruction") or "").strip()
        if extra:
            prior_instructions.append({"attempt_id": aid, "instruction": extra})
            timeline.append({
                "kind": "start_instruction",
                "attempt_id": aid,
                "at": str(st_obj.get("started_at") or ""),
                "message": extra,
                "attempt_cancelled": attempt_cancelled,
                "attempt_status": eff_status,
            })

        # Merge result.json steers_received with operations.jsonl; sort by monotonic steer_seq (exact stdin FIFO order)
        # whenever present, falling back to result order / timestamp for legacy records.
        aid_steers_with_seq: list[tuple[str, int, dict[str, Any]]] = []
        seq_counter = 0
        delivered_ops_aid: set[str] = set()
        rejected_ops_aid: set[str] = set()

        if isinstance(ver_res, dict):
            for srec in ver_res.get("steers_received") or ():
                if not isinstance(srec, dict):
                    continue
                oid = str(srec.get("op_id") or "")
                key = (aid, oid)
                if oid and key in seen_steers:
                    continue
                if oid:
                    seen_steers.add(key)
                    delivered_ops_aid.add(oid)
                msg_s = str(srec.get("message") or "").strip()
                if not msg_s:
                    continue
                at_s = str(srec.get("at") or "")
                item_rec: dict[str, Any] = {
                    "kind": "steer",
                    "attempt_id": aid,
                    "op_id": oid,
                    "at": at_s,
                    "turn_id": srec.get("turn_id"),
                    "message": msg_s,
                    "delivery_status": "delivered",
                    "ok": True,
                }
                if _is_valid_steer_seq(srec.get("steer_seq")):
                    item_rec["steer_seq"] = srec["steer_seq"]
                if isinstance(srec.get("sent_at"), str) and srec["sent_at"]:
                    item_rec["sent_at"] = srec["sent_at"]
                aid_steers_with_seq.append((at_s, seq_counter, item_rec))
                seq_counter += 1
            for rrec in ver_res.get("rejected_steers") or ():
                if not isinstance(rrec, dict):
                    continue
                roid = str(rrec.get("op_id") or "")
                if roid and roid not in delivered_ops_aid:
                    rejected_ops_aid.add(roid)

        had_ops_only = False
        for op in ops_list:
            if op.get("kind") != "steer":
                continue
            oid = str(op.get("op_id") or "")
            dstatus = op.get("delivery_status")
            if op.get("ok") is True or dstatus == "delivered":
                if oid:
                    delivered_ops_aid.add(oid)
                key = (aid, oid)
                if oid and key in seen_steers:
                    continue
                if oid:
                    seen_steers.add(key)
                item = dict(op)
                item["attempt_id"] = aid
                aid_steers_with_seq.append((str(item.get("at") or ""), seq_counter, item))
                seq_counter += 1
                had_ops_only = True
            elif dstatus in REJECTED_STEER_STATUSES:
                if oid:
                    rejected_ops_aid.add(oid)

        if len(aid_steers_with_seq) > 1 and any(_is_valid_steer_seq(x[2].get("steer_seq")) for x in aid_steers_with_seq):
            aid_steers_with_seq.sort(
                key=lambda x: (
                    (0, x[2]["steer_seq"], x[1])
                    if _is_valid_steer_seq(x[2].get("steer_seq"))
                    else (1, 0, x[1])
                )
            )
        elif had_ops_only and len(aid_steers_with_seq) > 1 and all(x[0] for x in aid_steers_with_seq):
            aid_steers_with_seq.sort(key=lambda x: (x[0], x[1]))

        for _, _, item in aid_steers_with_seq:
            steers.append(item)
            timeline.append({
                "kind": "steer",
                "attempt_id": aid,
                "at": str(item.get("at") or ""),
                "op_id": str(item.get("op_id") or ""),
                "message": str(item.get("message") or ""),
                "attempt_cancelled": attempt_cancelled,
                "attempt_status": eff_status,
            })

        res_err = ver_res.get("error") if isinstance(ver_res, dict) else None
        if isinstance(res_err, str):
            res_err_str = res_err.strip()
        elif isinstance(res_err, dict):
            msg_err = res_err.get("message")
            res_err_str = msg_err.strip() if isinstance(msg_err, str) and msg_err.strip() else json.dumps(res_err, ensure_ascii=False, separators=(",", ":"))
        else:
            res_err_str = ""
        if attempt_cancelled:
            if cancel_ops:
                for cop in cancel_ops:
                    raw_reason = str(cop.get("reason") or "").strip() or res_err_str or "cancelled by controller"
                    timeline.append({
                        "kind": "attempt_cancelled",
                        "attempt_id": aid,
                        "attempt_status": eff_status,
                        "at": str(cop.get("at") or ""),
                        "op_id": str(cop.get("op_id") or ""),
                        "source": "controller_cancel",
                        "reason": _sanitize_cancel_reason(raw_reason),
                    })
            else:
                if res_err_str:
                    fb_source = "attempt_result"
                    fb_reason = res_err_str
                else:
                    fb_source = "attempt_state"
                    fb_reason = "cancelled (no reason recorded)"
                fb_at = str((ver_res.get("finished_at") if isinstance(ver_res, dict) else "") or st_obj.get("finished_at") or "")
                timeline.append({
                    "kind": "attempt_cancelled",
                    "attempt_id": aid,
                    "attempt_status": eff_status,
                    "at": fb_at,
                    "op_id": "",
                    "source": fb_source,
                    "reason": _sanitize_cancel_reason(fb_reason),
                })
        elif cancel_ops:
            for cop in cancel_ops:
                raw_reason = str(cop.get("reason") or "").strip() or "cancelled by controller"
                timeline.append({
                    "kind": "cancel_requested_late",
                    "attempt_id": aid,
                    "attempt_status": eff_status,
                    "at": str(cop.get("at") or ""),
                    "op_id": str(cop.get("op_id") or ""),
                    "source": "controller_cancel",
                    "reason": _sanitize_cancel_reason(raw_reason),
                })

        # Collect unconfirmed in-flight steers (never resolved to delivered or explicit rejection)
        aid_uncertain: list[tuple[str, int, dict[str, Any]]] = []
        unc_counter = 0
        if isinstance(ver_res, dict):
            for urec in ver_res.get("uncertain_steers") or ():
                if not isinstance(urec, dict):
                    continue
                oid = str(urec.get("op_id") or "")
                if oid and (oid in delivered_ops_aid or oid in rejected_ops_aid):
                    continue
                ukey = (aid, oid)
                if oid and ukey in seen_uncertain:
                    continue
                if oid:
                    seen_uncertain.add(ukey)
                msg_u = str(urec.get("message") or "").strip()
                if not msg_u:
                    continue
                at_u = str(urec.get("at") or "")
                u_item: dict[str, Any] = {
                    "kind": "steer",
                    "attempt_id": aid,
                    "op_id": oid,
                    "at": at_u,
                    "turn_id": urec.get("turn_id"),
                    "message": msg_u,
                    "delivery_status": "delivery_uncertain",
                    "ok": False,
                    "attempt_cancelled": attempt_cancelled,
                    "attempt_status": eff_status,
                }
                if _is_valid_steer_seq(urec.get("steer_seq")):
                    u_item["steer_seq"] = urec["steer_seq"]
                if isinstance(urec.get("sent_at"), str) and urec["sent_at"]:
                    u_item["sent_at"] = urec["sent_at"]
                aid_uncertain.append((at_u, unc_counter, u_item))
                unc_counter += 1
        for target_dstatus in ("delivery_uncertain", "delivery_pending"):
            for op in ops_list:
                if op.get("kind") != "steer" or op.get("delivery_status") != target_dstatus:
                    continue
                oid = str(op.get("op_id") or "")
                if oid and (oid in delivered_ops_aid or oid in rejected_ops_aid):
                    continue
                ukey = (aid, oid)
                if oid and ukey in seen_uncertain:
                    continue
                if oid:
                    seen_uncertain.add(ukey)
                msg_u = str(op.get("message") or "").strip()
                if not msg_u:
                    continue
                u_item = dict(op)
                u_item["attempt_id"] = aid
                u_item["message"] = msg_u
                u_item["attempt_cancelled"] = attempt_cancelled
                u_item["attempt_status"] = eff_status
                if target_dstatus == "delivery_pending":
                    u_item["delivery_status"] = "delivery_uncertain"
                aid_uncertain.append((str(u_item.get("at") or ""), unc_counter, u_item))
                unc_counter += 1
        if len(aid_uncertain) > 1 and any(_is_valid_steer_seq(x[2].get("steer_seq")) for x in aid_uncertain):
            aid_uncertain.sort(
                key=lambda x: (
                    (0, x[2]["steer_seq"], x[1])
                    if _is_valid_steer_seq(x[2].get("steer_seq"))
                    else (1, 0, x[1])
                )
            )
        elif len(aid_uncertain) > 1 and all(x[0] for x in aid_uncertain):
            aid_uncertain.sort(key=lambda x: (x[0], x[1]))
        for _, _, u_item in aid_uncertain:
            uncertain_steers.append(u_item)
    return steers, prior_instructions, timeline, uncertain_steers


def _compute_writable_roots(spec: TaskSpec, *, artifacts_dir: Path, effective_cwd: Path) -> list[str]:
    if spec.sandbox != "workspace-write":
        return []
    writable_roots: list[str] = []
    # Never derive permissions from a claimed filename, even if a missing parent
    # appears during launch. Canonical roots must stay fixed until turn/start.
    spec.validate_write_scope(artifacts_dir=artifacts_dir)
    for path in (artifacts_dir, effective_cwd, *map(Path, spec.extra_writable_roots)):
        root = path.resolve(strict=True)
        if not root.is_dir() or not same_alias_path(path, root):
            raise ValueError(f"Writable directory changed during dispatch: {path}")
        if not any(same_existing_path(root, Path(existing)) for existing in writable_roots):
            writable_roots.append(str(root))
    return writable_roots


def _other_attempt_workspace_collision(
    base: Path,
    *,
    task_id: str,
    resolved: Path,
    started_at: str,
) -> bool:
    """Detect when another overlapping writable attempt could write to resolved."""
    target = str(resolved)
    home_root = Path.home().resolve()
    fs_root = Path("/")
    for other_tid, other_aid in iter_attempts(base):
        if other_tid == task_id:
            continue
        oadir = attempt_dir(base, other_tid, other_aid)
        ost_raw = read_json(oadir / "state.json")
        ost_corrupt = ost_raw is None or _validate_attempt_state(
            oadir, ost_raw, expected_task_id=other_tid, expected_attempt_id=other_aid
        ) is not None
        ost = {} if ost_corrupt else ost_raw
        osp = read_json(oadir / "spec.json") if (ost_corrupt or ost.get("sandbox") is None) else None
        if not isinstance(osp, dict):
            osp = {}
        eff_sandbox: str | None
        if not ost_corrupt:
            eff_sandbox = ost.get("sandbox") or osp.get("sandbox")
        else:
            # Never trust a corrupt state.json claiming read-only; only accept read-only from a verified spec.json
            eff_sandbox = None
            if (
                osp
                and not (oadir / "spec.json").is_symlink()
                and osp.get("task_id") == other_tid
                and osp.get("attempt_id") == other_aid
            ):
                try:
                    eff_sandbox = TaskSpec.from_dict(osp, resolve_cwd=False).sandbox
                except (ValueError, OSError, RuntimeError):
                    eff_sandbox = None
        if eff_sandbox == "read-only":
            continue
        if ost_corrupt or ost.get("status") == "running":
            overlapped = True
        else:
            end_ts = ost.get("finished_at") or ost.get("reconciled_at") or ""
            overlapped = (not end_ts) or (not started_at) or (end_ts >= started_at)
        if not overlapped:
            continue
        other_roots_raw = ost.get("writable_roots") if not ost_corrupt else (
            ost_raw.get("writable_roots") if isinstance(ost_raw, dict) else None
        )
        other_roots: list[Path] = []
        if isinstance(other_roots_raw, (list, tuple)) and other_roots_raw:
            for p in other_roots_raw:
                if isinstance(p, str) and p:
                    try:
                        other_roots.append(Path(p).resolve())
                    except (OSError, RuntimeError, ValueError):
                        continue
        if not other_roots or ost_corrupt:
            other_roots.append((oadir / "artifacts").resolve())
            raw_cwds = [ost.get("cwd"), osp.get("cwd")]
            if ost_corrupt and isinstance(ost_raw, dict):
                raw_cwds.extend([ost_raw.get("cwd"), ost_raw.get("source_cwd")])
            for ocwd in raw_cwds:
                if isinstance(ocwd, str) and ocwd:
                    try:
                        rcwd = Path(ocwd).resolve()
                        if rcwd not in other_roots:
                            other_roots.append(rcwd)
                    except (OSError, RuntimeError, ValueError):
                        pass
        # Legacy attempts may have granted implicit parent access. Keep collision checks conservative.
        other_claims: list[str] = []
        raw_claims = ost.get("claimed_deliverables")
        if isinstance(raw_claims, (list, tuple)):
            other_claims.extend(c for c in raw_claims if isinstance(c, str) and c)
        if ost_corrupt:
            if isinstance(ost_raw, dict) and isinstance(ost_raw.get("claimed_deliverables"), (list, tuple)):
                other_claims.extend(c for c in ost_raw["claimed_deliverables"] if isinstance(c, str) and c)
            if isinstance(osp.get("deliverables"), (list, tuple)):
                for raw_od in osp["deliverables"]:
                    if isinstance(raw_od, str) and raw_od and Path(raw_od).is_absolute():
                        try:
                            other_claims.append(str(Path(raw_od).expanduser().resolve()))
                        except (OSError, RuntimeError, ValueError):
                            other_claims.append(raw_od)
        if ost_corrupt or ost.get("writable_roots_finalized") is not True:
            raw_parents = ost.get("declared_abs_deliverable_parents")
            if isinstance(raw_parents, (list, tuple)):
                for p in raw_parents:
                    if isinstance(p, str) and p:
                        try:
                            rp = Path(p).resolve()
                            if not is_broad_root_or_home(rp, fs_root=fs_root, home_root=home_root) and rp not in other_roots:
                                other_roots.append(rp)
                        except (OSError, RuntimeError, ValueError):
                            continue
            if ost_corrupt and isinstance(ost_raw, dict) and isinstance(ost_raw.get("declared_abs_deliverable_parents"), (list, tuple)):
                for p in ost_raw["declared_abs_deliverable_parents"]:
                    if isinstance(p, str) and p:
                        try:
                            rp = Path(p).resolve()
                            if not is_broad_root_or_home(rp, fs_root=fs_root, home_root=home_root) and rp not in other_roots:
                                other_roots.append(rp)
                        except (OSError, RuntimeError, ValueError):
                            continue
            for claim in other_claims:
                if isinstance(claim, str) and claim:
                    try:
                        rp = Path(claim).resolve().parent
                        if not is_broad_root_or_home(rp, fs_root=fs_root, home_root=home_root) and rp not in other_roots:
                            other_roots.append(rp)
                    except (OSError, RuntimeError, ValueError):
                        continue
            raw_extra_roots = osp.get("extra_writable_roots")
            if isinstance(raw_extra_roots, (list, tuple)):
                for p in raw_extra_roots:
                    if isinstance(p, str) and p:
                        try:
                            rp = Path(p).expanduser().resolve()
                            if not is_broad_root_or_home(rp, fs_root=fs_root, home_root=home_root) and rp not in other_roots:
                                other_roots.append(rp)
                        except (OSError, RuntimeError, ValueError):
                            continue
        for root in other_roots:
            if same_or_inside_path(resolved, root):
                return True
        for claim in other_claims:
            if isinstance(claim, str) and claim:
                try:
                    if same_target_path(Path(claim).resolve(), resolved):
                        return True
                except (OSError, RuntimeError, ValueError):
                    if claim == target:
                        return True
        ores = read_json(oadir / "result.json") or {}
        for ev in ores.get("evidence") or ():
            ev_src = ev.get("source_path")
            if (
                isinstance(ev_src, str)
                and ev_src
                and (ev_src == target or (sys.platform == "darwin" and same_target_path(Path(ev_src), resolved)))
                and ev.get("provenance") in ("produced", "reported", "artifact")
            ):
                return True
    return False


def _collect_invalid_content_digests(
    base: Path,
    *,
    project: str,
    task_id: str,
    exclude_attempt_id: str = "",
) -> dict[tuple[str, str], set[tuple[int, str]]]:
    """Collect digests explicitly flagged source_mutated_during_archive across ALL attempts of (project, task_id)."""
    invalid: dict[tuple[str, str], set[tuple[int, str]]] = {}
    for _, other_aid in iter_attempts(base, task_id=task_id):
        if other_aid == exclude_attempt_id:
            continue
        oadir = attempt_dir(base, task_id, other_aid)
        ost = read_json(oadir / "state.json") or {}
        if ost.get("project") != project:
            continue
        ores = read_json(oadir / "result.json")
        if not ores:
            continue
        oart_resolved = (oadir / "artifacts").resolve()
        for ev in ores.get("evidence") or ():
            if not ev.get("source_mutated_during_archive"):
                continue
            ev_src_raw = ev.get("source_path")
            ev_src_resolved = Path(ev_src_raw).resolve() if isinstance(ev_src_raw, str) and ev_src_raw else None
            deliv_raw = ev.get("deliverable")
            if isinstance(deliv_raw, str) and deliv_raw.strip():
                dkey = _deliverable_key(deliv_raw)
            elif ev_src_resolved is not None:
                try:
                    dkey = ("rel", ev_src_resolved.relative_to(oart_resolved).as_posix())
                except ValueError:
                    dkey = ("abs", str(ev_src_resolved))
            else:
                continue
            ev_bytes = ev.get("bytes")
            ev_sha = ev.get("sha256")
            if isinstance(ev_bytes, int) and isinstance(ev_sha, str) and ev_sha:
                invalid.setdefault(dkey, set()).add((ev_bytes, ev_sha))
                if ev_src_resolved is not None and not same_or_inside_path(ev_src_resolved, oart_resolved):
                    invalid.setdefault(("abs", str(ev_src_resolved)), set()).add((ev_bytes, ev_sha))
            p_bytes = ev.get("post_bytes")
            p_sha = ev.get("post_sha256")
            if isinstance(p_bytes, int) and p_bytes >= 0 and isinstance(p_sha, str) and p_sha:
                invalid.setdefault(dkey, set()).add((p_bytes, p_sha))
                if ev_src_resolved is not None and not same_or_inside_path(ev_src_resolved, oart_resolved):
                    invalid.setdefault(("abs", str(ev_src_resolved)), set()).add((p_bytes, p_sha))
    return invalid


def _collect_prior_verified_refs(
    base: Path,
    *,
    project: str,
    task_id: str,
    current_attempt_id: str,
    missing_deliverables: list[str],
    attempted_bad: set[str],
    invalid_content_digests: dict[tuple[str, str], set[tuple[int, str]]],
    resume_from_attempt: str = "",
) -> list[dict[str, Any]]:
    """Return read-only static pointers to prior verified archives for unattempted missing deliverables (never credits PASS)."""
    needed = [raw for raw in missing_deliverables if raw not in attempted_bad]
    if not needed:
        return []
    needed_keys = {_deliverable_key(raw): raw for raw in needed}
    ordered_candidates: list[tuple[str, dict[str, Any]]] = []
    if resume_from_attempt:
        anc_chain = [aid for aid in reversed(_resume_ancestor_chain(base, task_id, resume_from_attempt)) if aid != current_attempt_id]
        for other_aid in anc_chain:
            oadir = attempt_dir(base, task_id, other_aid)
            ost = read_json(oadir / "state.json") or {}
            if ost.get("project") != project:
                continue
            ores, _ = _validate_terminal_result(
                oadir / "result.json",
                expected_task_id=task_id,
                expected_attempt_id=other_aid,
                expected_state=ost if isinstance(ost, dict) else None,
            )
            if not ores or ores.get("status") != "completed":
                continue
            ordered_candidates.append((other_aid, ores))
    else:
        prior_results: list[tuple[int, str, str, dict[str, Any]]] = []
        for _, other_aid in iter_attempts(base, task_id=task_id):
            if other_aid == current_attempt_id:
                continue
            oadir = attempt_dir(base, task_id, other_aid)
            ost = read_json(oadir / "state.json") or {}
            if ost.get("project") != project:
                continue
            ores, _ = _validate_terminal_result(
                oadir / "result.json",
                expected_task_id=task_id,
                expected_attempt_id=other_aid,
                expected_state=ost if isinstance(ost, dict) else None,
            )
            if not ores or ores.get("status") != "completed":
                continue
            verdict_rank = 1 if ores.get("worker_verdict") == "PASS" else 0
            prior_results.append((verdict_rank, str(ores.get("finished_at") or ""), other_aid, ores))
        prior_results.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        ordered_candidates = [(other_aid, ores) for _, _, other_aid, ores in prior_results]

    found: dict[tuple[str, str], dict[str, Any]] = {}
    for other_aid, ores in ordered_candidates:
        if len(found) == len(needed_keys):
            break
        for ev in ores.get("evidence") or ():
            if ev.get("required") is not True or ev.get("provenance") != "produced":
                continue
            if ev.get("source_mutated_during_archive"):
                continue
            deliv_raw = ev.get("deliverable")
            if not (isinstance(deliv_raw, str) and deliv_raw.strip()):
                continue
            dkey = _deliverable_key(deliv_raw)
            if dkey not in needed_keys or dkey in found:
                continue
            ev_bytes = ev.get("bytes")
            ev_sha = ev.get("sha256")
            ev_path = ev.get("path")
            if not (isinstance(ev_bytes, int) and ev_bytes > 0 and isinstance(ev_sha, str) and ev_sha and isinstance(ev_path, str) and ev_path):
                continue
            if (ev_bytes, ev_sha) in invalid_content_digests.get(dkey, ()):
                continue
            found[dkey] = {
                "deliverable": needed_keys[dkey],
                "attempt_id": other_aid,
                "worker_verdict": ores.get("worker_verdict"),
                "path": ev_path,
                "bytes": ev_bytes,
                "sha256": ev_sha,
            }
    return [found[k] for raw in needed if (k := _deliverable_key(raw)) in found]


_LINE_REF_SUFFIX_RE = re.compile(r"(?:#L\d+(?:-L?\d+)?|:\d+(?:-\d+)?(?::\d+)?)$")


def _collect_deliverables(
    deliverables: tuple[str, ...],
    *,
    base: Path,
    task_id: str,
    started_at: str,
    adir: Path,
    artifacts_dir: Path,
    effective_cwd: Path,
    reported_evidence: list[str],
    pre_existing: dict[Path, tuple[int, int, int, str]],
    invalid_content_digests: dict[tuple[str, str], set[tuple[int, str]]] | None = None,
    auto_report_path: Path | None = None,
    claimed_abs_deliverables: tuple[str, ...] = (),
) -> tuple[list[dict[str, Any]], list[str], list[str], list[str], list[str], set[str], list[str]]:
    evidence_out: list[dict[str, Any]] = []
    missing: list[str] = []
    stale: list[str] = []
    unstable_list: list[str] = []
    ambiguous: list[str] = []
    attempted_bad: set[str] = set()
    unresolved_evidence: list[str] = []
    archived_by_source: dict[str, tuple[Path, int, str, bool, int, str]] = {}
    entry_by_source: dict[str, dict[str, Any]] = {}
    seen_required: set[tuple[tuple[str, str], str]] = set()
    declared_rel_deliverables = {_deliverable_key(d) for d in deliverables if not Path(d).is_absolute()}
    # Re-resolving a declaration after execution could archive a retargeted symlink.
    declared_abs_deliverables = {Path(d) for d in claimed_abs_deliverables}
    produced_rel_deliverables: set[tuple[str, str]] = set()

    art_root = artifacts_dir.resolve()
    cwd_root = effective_cwd.resolve()
    allowed_optional_roots = (art_root, cwd_root)
    auto_report_resolved = auto_report_path.resolve() if auto_report_path is not None else None
    evidence_dir = adir / "evidence"
    evidence_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    def _append_unique(lst: list[str], item: str) -> None:
        if item not in lst:
            lst.append(item)

    def _within_roots(path: Path, roots: tuple[Path, ...]) -> bool:
        for root in roots:
            try:
                path.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    def _archive_and_verify(resolved: Path, idx: int, pre_fp: tuple[int, int, int, str]) -> tuple[Path, int, str, bool, int, str]:
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", resolved.name)[:80] or "evidence.bin"
        dst = evidence_dir / f"{idx:02d}_{safe_name}"
        shutil.copyfile(resolved, dst)
        os.chmod(dst, 0o600)
        arch_sz, arch_sha = _hash_file(dst)
        pre_sz, pre_sha = pre_fp[1], pre_fp[3]
        try:
            post_sz, post_sha = _hash_file(resolved)
        except OSError:
            post_sz, post_sha = -1, ""
        unstable = (
            (arch_sz <= 0)
            or (pre_sz != arch_sz)
            or (pre_sha != arch_sha)
            or (post_sz != arch_sz)
            or (post_sha != arch_sha)
        )
        return dst.resolve(), arch_sz, arch_sha, unstable, post_sz, post_sha

    def _same_content(a: tuple[int, int, int, str], b: tuple[int, int, int, str]) -> bool:
        return a[1] == b[1] and a[3] == b[3]

    def _is_untouched_preexisting(r: Path, fp: tuple[int, int, int, str]) -> bool:
        return r in pre_existing and _same_content(fp, pre_existing[r])

    def _is_invalid_digest(dkey: tuple[str, str], r: Path, fp: tuple[int, int, int, str]) -> bool:
        if not invalid_content_digests:
            return False
        sig = (fp[1], fp[3])
        if sig in invalid_content_digests.get(dkey, ()):
            return True
        return sig in invalid_content_digests.get(("abs", str(r)), ())

    def _record_entry(
        raw: str,
        resolved: Path,
        fp: tuple[int, int, int, str],
        provenance: str,
        *,
        required: bool,
        reported_ref: str | None = None,
        source_ambiguity: bool = False,
    ) -> bool:
        key = str(resolved)
        if not required:
            if key in archived_by_source:
                existing_entry = entry_by_source.get(key)
                if existing_entry is not None:
                    if reported_ref:
                        refs = existing_entry.setdefault("reported_refs", [])
                        if "reported_ref" not in existing_entry and reported_ref != raw:
                            existing_entry["reported_ref"] = reported_ref
                        if reported_ref not in refs:
                            refs.append(reported_ref)
                    if source_ambiguity:
                        existing_entry["source_ambiguity"] = True
                return False
        else:
            req_key = (_deliverable_key(raw), key)
            if req_key in seen_required:
                return False
            seen_required.add(req_key)
        if key in archived_by_source:
            archived, arch_sz, arch_sha, unstable, post_sz, post_sha = archived_by_source[key]
        else:
            archived, arch_sz, arch_sha, unstable, post_sz, post_sha = _archive_and_verify(
                resolved, len(archived_by_source), fp
            )
            archived_by_source[key] = (archived, arch_sz, arch_sha, unstable, post_sz, post_sha)
        entry: dict[str, Any] = {
            "path": str(archived),
            "source_path": key,
            "bytes": arch_sz,
            "sha256": arch_sha,
            "provenance": provenance,
        }
        if reported_ref:
            if reported_ref != raw:
                entry["reported_ref"] = reported_ref
            entry["reported_refs"] = [reported_ref]
        if source_ambiguity:
            entry["source_ambiguity"] = True
        if required:
            entry["deliverable"] = raw
            entry["required"] = True
        if unstable:
            entry["source_mutated_during_archive"] = True
            if post_sz >= 0 and post_sha and (post_sz, post_sha) != (arch_sz, arch_sha):
                entry["post_bytes"] = post_sz
                entry["post_sha256"] = post_sha
            if required:
                _append_unique(unstable_list, raw)
                attempted_bad.add(raw)
        evidence_out.append(entry)
        entry_by_source.setdefault(key, entry)
        return unstable

    def _add_required(raw: str) -> None:
        p = Path(raw)
        cand = p if p.is_absolute() else (artifacts_dir / p)
        if not cand.is_file() or cand.is_symlink():
            _append_unique(missing, raw)
            return
        r = cand.resolve()
        if _is_internal_attempt_file(r, adir, artifacts_dir):
            _append_unique(missing, raw)
            return
        if p.is_absolute() and r not in declared_abs_deliverables:
            _append_unique(missing, raw)
            attempted_bad.add(raw)
            return
        if not p.is_absolute() and not _within_roots(r, (art_root,)):
            _append_unique(missing, raw)
            return
        fp = _file_fingerprint(r)
        dkey = _deliverable_key(raw)
        if fp[1] <= 0:
            _append_unique(missing, raw)
            _append_unique(stale, raw)
            attempted_bad.add(raw)
            return
        if _is_untouched_preexisting(r, fp):
            _append_unique(missing, raw)
            _append_unique(stale, raw)
            return
        if _is_invalid_digest(dkey, r, fp):
            _append_unique(missing, raw)
            _append_unique(stale, raw)
            attempted_bad.add(raw)
            return
        if _other_attempt_workspace_collision(base, task_id=task_id, resolved=r, started_at=started_at):
            _append_unique(missing, raw)
            _append_unique(stale, raw)
            _append_unique(ambiguous, raw)
            attempted_bad.add(raw)
            return
        if not p.is_absolute():
            produced_rel_deliverables.add(dkey)
        _record_entry(raw, r, fp, "produced", required=True)

    def _add_optional(raw: str, *, is_artifact: bool = False) -> None:
        raw_clean = str(raw or "").strip()
        if not raw_clean:
            return
        candidates_to_try = [raw_clean]
        if not is_artifact:
            stripped = _LINE_REF_SUFFIX_RE.sub("", raw_clean)
            if stripped and stripped != raw_clean:
                candidates_to_try.append(stripped)

        per_cand_matches: list[list[tuple[Path, str, bool]]] = []
        for cand_str in candidates_to_try:
            cand_hits: list[tuple[Path, str, bool]] = []
            p = Path(cand_str)
            if p.is_absolute():
                if p.is_file() and not p.is_symlink():
                    r = p.resolve()
                    if _within_roots(r, allowed_optional_roots) or (
                        r in declared_abs_deliverables and not _is_internal_attempt_file(r, adir, artifacts_dir)
                    ):
                        cand_hits.append((r, cand_str, False))
            elif is_artifact:
                for cand in (artifacts_dir / p, effective_cwd / p):
                    if cand.is_file() and not cand.is_symlink():
                        r = cand.resolve()
                        if _within_roots(r, allowed_optional_roots):
                            cand_hits.append((r, cand_str, False))
                            break
            else:
                art_cand = artifacts_dir / p
                cwd_cand = effective_cwd / p
                art_res: Path | None = None
                cwd_res: Path | None = None
                if art_cand.is_file() and not art_cand.is_symlink():
                    ra = art_cand.resolve()
                    if _within_roots(ra, allowed_optional_roots) and (auto_report_resolved is None or ra != auto_report_resolved):
                        art_res = ra
                if cwd_cand.is_file() and not cwd_cand.is_symlink():
                    rc = cwd_cand.resolve()
                    if _within_roots(rc, allowed_optional_roots) and (auto_report_resolved is None or rc != auto_report_resolved):
                        cwd_res = rc
                dkey_cand = _deliverable_key(cand_str)
                if dkey_cand in declared_rel_deliverables:
                    if art_res is not None and dkey_cand in produced_rel_deliverables:
                        # Relative ref matches an explicit produced deliverable -> bind cleanly to this attempt's artifact
                        cand_hits.append((art_res, cand_str, False))
                    elif cwd_res is not None and art_res is not None and cwd_res != art_res:
                        cand_hits.append((cwd_res, cand_str, True))
                        cand_hits.append((art_res, cand_str, True))
                    elif cwd_res is not None:
                        # Declared relative deliverable missing/rejected in artifacts/, stale same-name file in cwd -> flag ambiguity!
                        cand_hits.append((cwd_res, cand_str, True))
                    elif art_res is not None:
                        cand_hits.append((art_res, cand_str, True))
                elif cwd_res is not None and art_res is not None and cwd_res != art_res:
                    # Genuine same-name ambiguity between workspace and artifacts -> preserve BOTH with ambiguity flag!
                    cand_hits.append((cwd_res, cand_str, True))
                    cand_hits.append((art_res, cand_str, True))
                elif cwd_res is not None:
                    cand_hits.append((cwd_res, cand_str, False))
                elif art_res is not None:
                    cand_hits.append((art_res, cand_str, False))
            if cand_hits:
                per_cand_matches.append(cand_hits)

        matched_paths: list[tuple[Path, str, bool]] = []
        if len(per_cand_matches) == 1:
            matched_paths = per_cand_matches[0]
        elif len(per_cand_matches) > 1:
            # Both literal filename (e.g. 'report.md:1') and line-ref target ('report.md') exist -> preserve both and flag ambiguity!
            all_resolved = {r for grp in per_cand_matches for r, _, _ in grp}
            cross_ambig = len(all_resolved) > 1
            seen_res: set[Path] = set()
            for grp in per_cand_matches:
                for r, m_raw, is_amb in grp:
                    if r in seen_res:
                        continue
                    seen_res.add(r)
                    matched_paths.append((r, m_raw, is_amb or cross_ambig))

        if not matched_paths:
            if not is_artifact:
                _append_unique(unresolved_evidence, raw_clean)
            return
        for resolved, matched_raw, is_ambig in matched_paths:
            fp = _file_fingerprint(resolved)
            if is_artifact and auto_report_resolved is not None and resolved == auto_report_resolved:
                prov = "generated_report"
            else:
                prov = "artifact" if is_artifact else "reported"
            _record_entry(
                matched_raw,
                resolved,
                fp,
                prov,
                required=False,
                reported_ref=raw_clean if not is_artifact else None,
                source_ambiguity=is_ambig,
            )

    for d in deliverables:
        _add_required(d)
    for ev in reported_evidence:
        _add_optional(ev, is_artifact=False)
    for art in sorted(artifacts_dir.rglob("*")):
        if art.is_file() and not art.is_symlink():
            _add_optional(str(art), is_artifact=True)
    return evidence_out, missing, stale, unstable_list, ambiguous, attempted_bad, unresolved_evidence


_USAGE_KEY_MAP: dict[str, str] = {
    "input_tokens": "input_tokens",
    "inputTokens": "input_tokens",
    "cached_input_tokens": "cached_input_tokens",
    "cachedInputTokens": "cached_input_tokens",
    "cache_write_input_tokens": "cache_write_input_tokens",
    "cacheWriteInputTokens": "cache_write_input_tokens",
    "output_tokens": "output_tokens",
    "outputTokens": "output_tokens",
    "reasoning_output_tokens": "reasoning_output_tokens",
    "reasoningOutputTokens": "reasoning_output_tokens",
    "total_tokens": "total_tokens",
    "totalTokens": "total_tokens",
}


_USAGE_CANONICAL_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)


def _normalize_usage_dict(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for k, v in raw.items():
        canon = _USAGE_KEY_MAP.get(k, k)
        if isinstance(v, bool):
            continue
        if isinstance(v, int):
            out[canon] = v
        elif isinstance(v, float) and v.is_integer():
            out[canon] = int(v)
    if not out:
        return None
    if "total_tokens" not in out:
        inp = out.get("input_tokens")
        outp = out.get("output_tokens")
        if isinstance(inp, int) and isinstance(outp, int):
            out["total_tokens"] = inp + outp
    return out


def _usage_total(u: dict[str, Any] | None) -> int:
    if not isinstance(u, dict):
        return -1
    tot = u.get("total_tokens")
    if isinstance(tot, int) and not isinstance(tot, bool):
        return tot
    inp = u.get("input_tokens") if isinstance(u.get("input_tokens"), int) and not isinstance(u.get("input_tokens"), bool) else None
    outp = u.get("output_tokens") if isinstance(u.get("output_tokens"), int) and not isinstance(u.get("output_tokens"), bool) else None
    if inp is not None and outp is not None:
        return inp + outp
    return -1


def _usage_field_count(u: dict[str, Any] | None) -> int:
    if not isinstance(u, dict):
        return 0
    return sum(
        1
        for k in _USAGE_CANONICAL_FIELDS
        if isinstance(u.get(k), int) and not isinstance(u.get(k), bool)
    )


def _usage_subfields_consistent(u: dict[str, Any] | None) -> bool:
    if not isinstance(u, dict):
        return False
    tot = u.get("total_tokens")
    if not isinstance(tot, int) or isinstance(tot, bool) or tot < 0:
        return False
    for k in _USAGE_CANONICAL_FIELDS:
        v = u.get(k)
        if v is not None and (isinstance(v, bool) or not isinstance(v, int) or v < 0):
            return False
    inp = u.get("input_tokens")
    outp = u.get("output_tokens")
    cached = u.get("cached_input_tokens")
    reasoning = u.get("reasoning_output_tokens")
    if cached is not None:
        if inp is None or cached > inp:
            return False
    if reasoning is not None:
        if outp is None or reasoning > outp:
            return False
    if inp is not None and inp > tot:
        return False
    if outp is not None and outp > tot:
        return False
    if inp is not None and outp is not None and (inp + outp) != tot:
        return False
    return True


def _pick_better_usage(a: dict[str, Any] | None, b: dict[str, Any] | None) -> dict[str, Any] | None:
    if a is None:
        return b
    if b is None:
        return a
    ta, tb = _usage_total(a), _usage_total(b)
    if tb > ta:
        return b
    if ta > tb:
        return a
    return b if _usage_field_count(b) > _usage_field_count(a) else a


def _extract_usage(audit: dict[str, Any], notifications: list[dict[str, Any]], thread_id: str | None) -> dict[str, Any] | None:
    """Reconcile rollout token_count events and live thread/tokenUsage/updated notifications."""
    audit_obj = audit if isinstance(audit, dict) else {}
    if audit_obj.get("turn_started") is False:
        return None
    is_resume_audit = bool(audit_obj.get("is_resume")) or int(audit_obj.get("since_byte_offset") or 0) > 0
    baseline_tot = audit_obj.get("baseline_total_tokens")
    baseline_int = baseline_tot if isinstance(baseline_tot, int) and not isinstance(baseline_tot, bool) else None

    rollout_cand: dict[str, Any] | None = None
    if is_resume_audit:
        attempt_list = audit_obj.get("attempt_token_counts")
        if isinstance(attempt_list, list) and attempt_list:
            norm_items: list[dict[str, Any]] = []
            for tc in attempt_list:
                if isinstance(tc, dict):
                    nu = _normalize_usage_dict(tc.get("total_token_usage"))
                    if nu is not None:
                        norm_items.append(nu)
            if norm_items:
                if baseline_int is not None and _usage_total(norm_items[-1]) < baseline_int:
                    # Counter reset segment: take best among trailing post-reset entries
                    seg: list[dict[str, Any]] = []
                    for nu in reversed(norm_items):
                        if _usage_total(nu) < baseline_int:
                            seg.append(nu)
                        else:
                            break
                    for nu in seg:
                        rollout_cand = _pick_better_usage(rollout_cand, nu)
                else:
                    for nu in norm_items:
                        rollout_cand = _pick_better_usage(rollout_cand, nu)
        else:
            roll_tc = audit_obj.get("last_attempt_token_count") or {}
            rollout_cand = _normalize_usage_dict(roll_tc.get("total_token_usage")) if isinstance(roll_tc, dict) else None
    else:
        snap_list = audit_obj.get("token_snapshots")
        if isinstance(snap_list, list) and snap_list:
            for tc in snap_list:
                if isinstance(tc, dict):
                    nu = _normalize_usage_dict(tc.get("total_token_usage"))
                    if nu is not None:
                        rollout_cand = _pick_better_usage(rollout_cand, nu)
        else:
            roll_tc = audit_obj.get("last_token_count") or {}
            rollout_cand = _normalize_usage_dict(roll_tc.get("total_token_usage")) if isinstance(roll_tc, dict) else None

    expected_turn_id = audit_obj.get("expected_turn_id")
    rpc_cand: dict[str, Any] | None = None
    for rec in notifications or ():
        msg = rec.get("msg") if isinstance(rec, dict) else None
        if not isinstance(msg, dict) or msg.get("method") != "thread/tokenUsage/updated":
            continue
        params = msg.get("params")
        if not isinstance(params, dict):
            continue
        if thread_id and params.get("threadId") != thread_id:
            continue
        notif_turn = params.get("turnId")
        if expected_turn_id:
            if is_resume_audit:
                if not isinstance(notif_turn, str) or notif_turn != expected_turn_id:
                    continue
            elif notif_turn and notif_turn != expected_turn_id:
                continue
        tu = params.get("tokenUsage")
        if not isinstance(tu, dict):
            continue
        cand = _normalize_usage_dict(tu.get("total"))
        if cand is not None:
            rpc_cand = _pick_better_usage(rpc_cand, cand)

    if rollout_cand is None and rpc_cand is None:
        return None
    if rollout_cand is None:
        return rpc_cand
    if rpc_cand is None:
        return rollout_cand

    r_tot = _usage_total(rollout_cand)
    n_tot = _usage_total(rpc_cand)
    if baseline_int is not None:
        if r_tot < baseline_int <= n_tot:
            return rpc_cand
        if n_tot < baseline_int <= r_tot:
            return rollout_cand
    return _pick_better_usage(rollout_cand, rpc_cand)


def _subtract_usage_checked(cumulative: dict[str, Any], baseline: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Compute per-attempt incremental token usage from thread-cumulative totals with strict subfield integrity."""
    cum_tot = _usage_total(cumulative)
    base_tot = _usage_total(baseline)
    if cum_tot >= 0 and base_tot >= 0 and cum_tot < base_tot:
        return dict(cumulative), True
    out: dict[str, Any] = {}
    incomplete = False
    for k, v in cumulative.items():
        if isinstance(v, bool):
            continue
        if isinstance(v, int):
            bv = baseline.get(k)
            if isinstance(bv, int) and not isinstance(bv, bool):
                if v < bv:
                    out[k] = 0
                    incomplete = True
                else:
                    out[k] = v - bv
            else:
                # Baseline lacks this subfield -> do NOT copy cumulative value as delta!
                incomplete = True
        else:
            out[k] = v
    if not _usage_subfields_consistent(out):
        incomplete = True
    return out, incomplete


def _subtract_usage(cumulative: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    """Compute per-attempt incremental token usage from thread-cumulative totals."""
    delta, _ = _subtract_usage_checked(cumulative, baseline)
    return delta


_USAGE_CORE_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)


def _add_usage_dicts(a: dict[str, Any], b: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Sum two per-attempt usage dicts; returns (summed, incomplete). Never fabricates missing core subfields."""
    out: dict[str, Any] = {}
    incomplete = False
    for k in _USAGE_CORE_FIELDS:
        va = a.get(k)
        vb = b.get(k)
        ok_a = isinstance(va, int) and not isinstance(va, bool) and va >= 0
        ok_b = isinstance(vb, int) and not isinstance(vb, bool) and vb >= 0
        if ok_a and ok_b:
            out[k] = va + vb
        elif ok_a or ok_b:
            incomplete = True
    cwa = a.get("cache_write_input_tokens")
    cwb = b.get("cache_write_input_tokens")
    ok_cwa = isinstance(cwa, int) and not isinstance(cwa, bool) and cwa >= 0
    ok_cwb = isinstance(cwb, int) and not isinstance(cwb, bool) and cwb >= 0
    if ok_cwa and ok_cwb:
        out["cache_write_input_tokens"] = cwa + cwb
    elif ok_cwa and cwa > 0:
        out["cache_write_input_tokens"] = cwa
        incomplete = True
    elif ok_cwb and cwb > 0:
        out["cache_write_input_tokens"] = cwb
        incomplete = True
    if not _usage_subfields_consistent(out):
        incomplete = True
    return out, incomplete


def _cap_control_payload(
    payload: dict[str, Any],
    *,
    raw_result: dict[str, Any] | None = None,
    summary_max_bytes: int = 1536,
    max_bytes: int = 4096,
) -> dict[str, Any]:
    """Enforce hard <= max_bytes UTF-8 JSON ceiling on started/duplicate/conflict stdout payloads (single-pass receipt compaction)."""
    def _blen(obj: dict[str, Any]) -> int:
        return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    capped = dict(payload)
    if isinstance(raw_result, dict):
        # Single-pass compaction from raw_result (never double-compact an already-compacted receipt)
        built_ok = False
        for inner_budget, s_budget in ((3584, summary_max_bytes), (3000, 512), (2200, 256), (1400, 256), (1024, 256)):
            try:
                capped["result"] = build_receipt(raw_result, summary_max_bytes=s_budget, max_receipt_bytes=inner_budget)
                built_ok = True
            except (KeyError, TypeError, ValueError, AttributeError):
                capped["result"] = None
                built_ok = False
                break
            if _blen(capped) <= max_bytes:
                return capped
            capped["receipt_truncated"] = True
        if built_ok and _blen(capped) > max_bytes:
            capped["result"] = None
            capped["receipt_truncated"] = True

    if _blen(capped) <= max_bytes:
        return capped

    capped["receipt_truncated"] = True
    if isinstance(capped.get("conflicting_paths"), list) and capped["conflicting_paths"]:
        total_paths = len(capped["conflicting_paths"])
        capped["conflicting_paths_count"] = total_paths
        paths = list(capped["conflicting_paths"])
        capped["conflicting_paths"] = paths
        while paths and _blen(capped) > max_bytes:
            paths.pop()
        if _blen(capped) <= max_bytes:
            return capped

    for field_name in ("error", "result_path", "state_path", "control_socket"):
        val = capped.get(field_name)
        if isinstance(val, str) and val and _blen(capped) > max_bytes:
            overflow = _blen(capped) - max_bytes
            cur_b = len(val.encode("utf-8"))
            capped[field_name] = clip_utf8(val, max(0, cur_b - overflow))
            while capped[field_name] and _blen(capped) > max_bytes:
                cur_b = len(capped[field_name].encode("utf-8"))
                capped[field_name] = clip_utf8(capped[field_name], max(0, cur_b - (_blen(capped) - max_bytes)))
            if _blen(capped) <= max_bytes:
                return capped
    return capped


def run_task(
    spec: TaskSpec,
    *,
    home: Path | None = None,
    emit_stdout: bool = True,
) -> tuple[int, dict[str, Any]]:
    """Run or resume a single Dispatch attempt with full crash-safe persistence and cleanup."""
    if not spec.resume_from_attempt and spec.model is None:
        default_model = os.environ.get("AI_BRIDGE_DISPATCH_MODEL", "").strip()
        if default_model:
            spec = replace(spec, model=default_model)
    spec.validate()
    base = dispatch_home(home)
    tdir = task_dir(base, spec.task_id)
    adir = attempt_dir(base, spec.task_id, spec.attempt_id)
    artifacts_dir = adir / "artifacts"
    if spec.sandbox == "workspace-write":
        spec.validate_write_scope(artifacts_dir=artifacts_dir)
    codex_home = adir / "codex_home"
    state_path = adir / "state.json"
    result_path = adir / "result.json"
    ops_path = adir / "operations.jsonl"
    sock_path = socket_path_for(base, spec.task_id, spec.attempt_id)

    resume_context: dict[str, Any] | None = None
    resume_tid: str | None = spec.resume_thread_id or None
    source_cwd = Path(spec.cwd).resolve()
    if not source_cwd.is_dir():
        raise ValueError(f"Source cwd does not exist or is not a directory: {source_cwd}")
    effective_cwd = source_cwd
    invalid_content_digests: dict[tuple[str, str], set[tuple[int, str]]] = {}
    prev_dir_for_resume: Path | None = None
    prev_ch_for_resume: Path | None = None
    prev_cwd_for_resume: Path | None = None
    prev_spec_for_resume: dict[str, Any] = {}
    prev_manifest_for_resume: dict[str, Any] | None = None
    prev_used_git_for_resume = False
    pinned_git_sha_for_resume: str | None = None
    pre_resume_usage: dict[str, Any] | None = None
    pre_resume_usage_epoch = 0
    usage_gap_ancestors: list[str] = []
    pre_resume_rollout_bytes = 0
    pre_resume_rollout_file: str | None = None
    resolved_git_sha: str | None = None
    excluded_input_files: list[str] = []
    writable_roots_initial: list[str] = []
    attempt_tag = f"{spec.task_id}:{spec.attempt_id}:{secrets.token_hex(12)}"
    claimed_abs_deliverables = sorted(
        {str(Path(d).expanduser().resolve()) for d in spec.deliverables if Path(d).is_absolute()}
    )

    # Pre-Step-1 (lock-free): reconcile any dead unreconciled foreign writable attempts so their
    # lingering orphans are killed and reconciled_at < started_at before this attempt begins.
    max_reconciled_at = ""
    if spec.sandbox == "workspace-write":
        for other_tid, other_aid in iter_attempts(base):
            if other_tid == spec.task_id:
                continue
            ost = read_json(attempt_dir(base, other_tid, other_aid) / "state.json") or {}
            if ost.get("status") != "running" or ost.get("sandbox") == "read-only":
                continue
            if probe_pid_liveness(
                ost.get("pid"),
                ost.get("pid_starttime"),
                require_starttime=bool(ost.get("attempt_tag")),
            ) == "dead":
                try:
                    rec_dead = reconcile_attempt(base, other_tid, other_aid)
                    rst = rec_dead.get("state") or {}
                    ts_r = str(rst.get("reconciled_at") or rst.get("finished_at") or "")
                    if ts_r > max_reconciled_at:
                        max_reconciled_at = ts_r
                except Exception:
                    pass

    # Step 1: Atomic locks (claims_lock -> task_lock) + dedup/conflict check + initial state persistence
    with claims_lock(base), task_lock(base, spec.task_id):
        pres_kind, pres_err = inspect_attempt_presence(adir)
        if pres_kind == "state_error":
            payload = _cap_control_payload({
                "event": "conflict",
                "corrupt_state": True,
                "liveness_unknown": True,
                "task_id": spec.task_id,
                "attempt_id": spec.attempt_id,
                "error": f"Failed to stat existing attempt state.json: {pres_err}",
            })
            _emit_line(payload, enabled=emit_stdout)
            return 21, payload
        if pres_kind == "orphaned_artifacts":
            payload = _cap_control_payload({
                "event": "conflict",
                "attempt_conflict": True,
                "corrupt_state": True,
                "liveness_unknown": True,
                "task_id": spec.task_id,
                "attempt_id": spec.attempt_id,
                "error": f"Refusing to overwrite existing attempt directory without state.json: {pres_err}",
            })
            _emit_line(payload, enabled=emit_stdout)
            return 21, payload
        if spec.resume_from_attempt:
            prev_dir_for_resume = attempt_dir(base, spec.task_id, spec.resume_from_attempt)
            prev_rec = reconcile_attempt(base, spec.task_id, spec.resume_from_attempt, _locked=True)
            if prev_rec.get("corrupt"):
                raise ValueError(f"Previous attempt state is corrupt: {spec.resume_from_attempt}")
            prev_state = prev_rec.get("state")
            if not prev_state:
                raise ValueError(f"Previous attempt not found: {spec.resume_from_attempt}")
            prev_spec_for_resume = load_verified_attempt_spec(base, spec.task_id, spec.resume_from_attempt, prev_state)
            # A JSON resume may omit model even if its parent explicitly chose one.
            # Resolve it before the digest check so duplicate attempts stay idempotent.
            prior_model = prev_spec_for_resume.get("model")
            if spec.model is not None and spec.model != prior_model:
                raise ValueError("Cannot change model when resuming an attempt; start a new task instead")
            if spec.model is None and prior_model is not None:
                spec = replace(spec, model=prior_model)
        if pres_kind == "state_exists":
            rec = reconcile_attempt(base, spec.task_id, spec.attempt_id, _locked=True)
            if rec.get("corrupt") or not isinstance(rec.get("state"), dict):
                payload = _cap_control_payload({
                    "event": "conflict",
                    "corrupt_state": True,
                    "liveness_unknown": True,
                    "task_id": spec.task_id,
                    "attempt_id": spec.attempt_id,
                    "error": rec.get("error") or "existing attempt state.json is corrupt",
                })
                _emit_line(payload, enabled=emit_stdout)
                return 21, payload
            existing_state = rec["state"]
            # Retries must use the flag at submission, even if a later branch
            # marked the thread destructive. No new turn is started here.
            if spec.destructive is None:
                recorded = _recorded_destructive(base, spec.task_id, spec.attempt_id, existing_state)
                spec = replace(spec, destructive=recorded, _resolve_cwd=False)
            existing_digest = existing_state.get("spec_digest")
            if existing_digest and existing_digest != spec.spec_digest():
                payload = _cap_control_payload({
                    "event": "conflict",
                    "attempt_conflict": True,
                    "task_id": spec.task_id,
                    "attempt_id": spec.attempt_id,
                    "error": "attempt_id already exists with a different TaskSpec digest",
                })
                _emit_line(payload, enabled=emit_stdout)
                return 21, payload
            raw_existing_res = rec.get("result")
            res_exists = isinstance(raw_existing_res, dict)
            res_integrity_err = existing_state.get("result_integrity_error")
            dup_verdict = existing_state.get("worker_verdict")
            if res_integrity_err or (not res_exists and existing_state.get("status") in TERMINAL_STATUSES and dup_verdict == "PASS"):
                dup_verdict = "INCOMPLETE"
            dup_payload: dict[str, Any] = {
                "event": "duplicate",
                "duplicate_prevented": True,
                "task_id": spec.task_id,
                "attempt_id": spec.attempt_id,
                "status": existing_state.get("status"),
                "worker_verdict": dup_verdict,
                "state_path": str(state_path),
                "result_exists": res_exists,
                "result_verified": bool(res_exists),
                "result_path": str(result_path) if res_exists else None,
                "result": None,
            }
            if res_integrity_err:
                dup_payload["result_integrity_error"] = res_integrity_err
            payload = _cap_control_payload(
                dup_payload,
                raw_result=raw_existing_res if res_exists else None,
                summary_max_bytes=spec.summary_max_bytes,
            )
            _emit_line(payload, enabled=emit_stdout)
            return 20, payload

        # Reuse the sibling integrity checks to cover pre-fix attempts that lost
        # the flag, including branches resumed from an earlier point in the thread.
        thread_attempts: set[str] = set()
        inherited_destructive = bool(prev_spec_for_resume.get("destructive"))
        # Prevent two concurrent active attempts on the same task_id (conservatively block when sibling liveness is unknown/corrupt)
        for _, other_aid in iter_attempts(base, task_id=spec.task_id):
            if other_aid == spec.attempt_id:
                continue
            other_rec = reconcile_attempt(base, spec.task_id, other_aid, _locked=True)
            if other_rec.get("alive"):
                payload = _cap_control_payload({
                    "event": "duplicate",
                    "task_already_running": True,
                    "task_id": spec.task_id,
                    "attempt_id": spec.attempt_id,
                    "active_attempt_id": other_aid,
                })
                _emit_line(payload, enabled=emit_stdout)
                return 20, payload
            if other_rec.get("corrupt") or other_rec.get("liveness_unknown"):
                payload = _cap_control_payload({
                    "event": "conflict",
                    "liveness_unknown": True,
                    "task_id": spec.task_id,
                    "attempt_id": spec.attempt_id,
                    "active_attempt_id": other_aid,
                    "error": f"Cannot launch concurrent attempt while sibling {other_aid!r} has corrupt/unknown liveness: {other_rec.get('error')}",
                })
                _emit_line(payload, enabled=emit_stdout)
                return 21, payload
            other_state = other_rec.get("state") or {}
            if spec.resume_from_attempt and other_state.get("thread_id") == prev_state.get("thread_id"):
                thread_attempts.add(other_aid)
                if not inherited_destructive:
                    inherited_destructive = _recorded_destructive(base, spec.task_id, other_aid, other_state)

        # Prevent two concurrent active attempts from claiming the same absolute writable deliverable path
        if claimed_abs_deliverables:
            def _overlapping_claims(ours: list[str], theirs: set[str] | list[str] | tuple[str, ...]) -> list[str]:
                hits: list[str] = []
                for my_p in ours:
                    mp = Path(my_p)
                    if any(same_target_path(mp, Path(other_p)) for other_p in theirs if isinstance(other_p, str) and other_p):
                        hits.append(my_p)
                return sorted(set(hits))

            for other_tid, other_aid in iter_attempts(base):
                if other_tid == spec.task_id and other_aid == spec.attempt_id:
                    continue
                oadir = attempt_dir(base, other_tid, other_aid)
                o_pres, o_perr = inspect_attempt_presence(oadir)
                if o_pres == "missing":
                    continue
                ost = read_json(oadir / "state.json") if o_pres == "state_exists" else None
                if (
                    o_pres in ("state_error", "orphaned_artifacts")
                    or ost is None
                    or _validate_attempt_state(oadir, ost, expected_task_id=other_tid, expected_attempt_id=other_aid) is not None
                ):
                    other_abs: set[str] = set()
                    osp = read_json(oadir / "spec.json")
                    raw_delivs = osp.get("deliverables") if isinstance(osp, dict) else None
                    if isinstance(raw_delivs, (list, tuple)):
                        for d in raw_delivs:
                            if isinstance(d, str) and d and Path(d).is_absolute():
                                try:
                                    other_abs.add(str(Path(d).expanduser().resolve()))
                                except (OSError, RuntimeError, ValueError):
                                    other_abs.add(d)
                    raw_ost_claims = ost.get("claimed_deliverables") if isinstance(ost, dict) else None
                    if isinstance(raw_ost_claims, (list, tuple)):
                        for c in raw_ost_claims:
                            if isinstance(c, str) and c and Path(c).is_absolute():
                                try:
                                    other_abs.add(str(Path(c).expanduser().resolve()))
                                except (OSError, RuntimeError, ValueError):
                                    other_abs.add(c)
                    if other_abs:
                        overlap_unk = _overlapping_claims(claimed_abs_deliverables, other_abs)
                        if overlap_unk:
                            payload = _cap_control_payload({
                                "event": "conflict",
                                "deliverable_conflict": True,
                                "liveness_unknown": True,
                                "task_id": spec.task_id,
                                "attempt_id": spec.attempt_id,
                                "active_task_id": other_tid,
                                "active_attempt_id": other_aid,
                                "conflicting_paths": overlap_unk,
                                "error": (
                                    f"Attempt {other_tid}/{other_aid} has unknown liveness ({o_perr or 'corrupt_state_json'}) "
                                    f"and claims overlapping deliverable path(s): {', '.join(overlap_unk)}"
                                ),
                            })
                            _emit_line(payload, enabled=emit_stdout)
                            return 21, payload
                    continue
                if ost.get("status") != "running":
                    continue
                o_liveness = probe_pid_liveness(
                    ost.get("pid"),
                    ost.get("pid_starttime"),
                    require_starttime=bool(ost.get("attempt_tag")),
                )
                if o_liveness == "dead":
                    continue
                overlap = _overlapping_claims(claimed_abs_deliverables, ost.get("claimed_deliverables") or ())
                if overlap:
                    payload = _cap_control_payload({
                        "event": "conflict",
                        "deliverable_conflict": True,
                        **(dict(liveness_unknown=True) if o_liveness == "unknown" else {}),
                        "task_id": spec.task_id,
                        "attempt_id": spec.attempt_id,
                        "active_task_id": other_tid,
                        "active_attempt_id": other_aid,
                        "conflicting_paths": overlap,
                        "error": (
                            f"Attempt {other_tid}/{other_aid} has unknown liveness and claims overlapping deliverable path(s): {', '.join(overlap)}"
                            if o_liveness == "unknown"
                            else f"Concurrent active attempt already claims deliverable path(s): {', '.join(overlap)}"
                        ),
                    })
                    _emit_line(payload, enabled=emit_stdout)
                    return 21, payload

        # Phase A: Pure read-only validation BEFORE mutating anything under adir
        compute_rules = read_compute_rules()
        compute_hash = hashlib.sha256(compute_rules.encode()).hexdigest() if compute_rules else None
        prior_compute_hashes: set[str] = set()
        extra_toml_text = ""
        extra_toml_sha256: str | None = None
        if spec.extra_writable_roots:
            for raw_er in spec.extra_writable_roots:
                ep = Path(raw_er).expanduser().resolve()
                if not ep.is_dir():
                    raise ValueError(f"extra_writable_roots path must be an existing directory: {raw_er}")
        if spec.extra_toml_file.strip():
            etp = Path(spec.extra_toml_file).expanduser()
            if etp.is_symlink() or not etp.is_file():
                raise ValueError(f"extra_toml_file must be an existing regular file (non-symlink): {spec.extra_toml_file}")
            raw_et_bytes = etp.read_bytes()
            if len(raw_et_bytes) > 65536:
                raise ValueError(f"extra_toml_file exceeds 64 KiB limit: {spec.extra_toml_file}")
            extra_toml_text = validate_extra_toml(raw_et_bytes.decode("utf-8"))
            extra_toml_sha256 = hashlib.sha256(extra_toml_text.encode("utf-8")).hexdigest()

        if spec.resume_from_attempt:
            if prev_rec.get("alive"):
                raise ValueError(f"Previous attempt is still running: {spec.resume_from_attempt}")
            if prev_state.get("project") != spec.project:
                raise ValueError(
                    f"Cannot switch project when resuming attempt {spec.resume_from_attempt!r} "
                    f"({prev_state.get('project')!r} -> {spec.project!r})"
                )
            if prev_state.get("sandbox") and prev_state.get("sandbox") != spec.sandbox:
                raise ValueError(
                    f"Cannot switch sandbox when resuming attempt {spec.resume_from_attempt!r} "
                    f"({prev_state.get('sandbox')!r} -> {spec.sandbox!r}); start a new task instead"
                )
            if prev_state.get("status") == "completed" and not prev_state.get("reuse_thread"):
                raise ValueError(
                    f"Cannot resume non-resumable completed attempt (reuse_thread=False): {spec.resume_from_attempt}"
                )
            if bool(prev_state.get("blind_review")) != bool(spec.blind_review):
                raise ValueError(
                    "Cannot switch blind_review mode when resuming an attempt; start a new clean task instead"
                )
            if prev_spec_for_resume.get("sandbox") and prev_spec_for_resume.get("sandbox") != spec.sandbox:
                raise ValueError(
                    f"Cannot switch sandbox when resuming attempt {spec.resume_from_attempt!r} "
                    f"({prev_spec_for_resume.get('sandbox')!r} -> {spec.sandbox!r}); start a new task instead"
                )
            if prev_state.get("status") == "completed" and not prev_spec_for_resume.get("reuse_thread"):
                raise ValueError(
                    f"Cannot resume non-resumable completed attempt (reuse_thread=False): {spec.resume_from_attempt}"
                )
            if bool(prev_spec_for_resume.get("blind_review")) != bool(spec.blind_review):
                raise ValueError(
                    "Cannot switch blind_review mode when resuming an attempt; start a new clean task instead"
                )
            if bool(prev_spec_for_resume.get("allow_network", False)) != bool(spec.allow_network):
                raise ValueError(
                    "Cannot switch allow_network when resuming an attempt; start a new task instead"
                )
            if str(prev_spec_for_resume.get("web_search") or "") != str(spec.web_search or ""):
                raise ValueError(
                    "Cannot switch web_search when resuming an attempt; start a new task instead"
                )
            if bool(prev_spec_for_resume.get("allow_subagents", False)) != bool(spec.allow_subagents):
                raise ValueError(
                    "Cannot switch allow_subagents when resuming an attempt; start a new task instead"
                )
            prev_extra_roots = tuple(prev_spec_for_resume.get("extra_writable_roots") or ())
            if prev_extra_roots != spec.extra_writable_roots:
                raise ValueError(
                    "Cannot change extra_writable_roots when resuming an attempt; start a new task instead"
                )
            if str(prev_spec_for_resume.get("extra_toml_file") or "") != str(spec.extra_toml_file or ""):
                raise ValueError(
                    "Cannot change extra_toml_file when resuming an attempt; start a new task instead"
                )
            prev_extra_toml_sha = prev_state.get("extra_toml_sha256")
            if (
                extra_toml_sha256
                and isinstance(prev_extra_toml_sha, str)
                and prev_extra_toml_sha
                and prev_extra_toml_sha != extra_toml_sha256
            ):
                raise ValueError(
                    "Cannot change extra_toml_file content when resuming an attempt "
                    f"(sha256 {prev_extra_toml_sha[:12]} -> {extra_toml_sha256[:12]}); start a new task instead"
                )
            prev_source_cwd = prev_state.get("source_cwd") or prev_spec_for_resume.get("cwd")
            if isinstance(prev_source_cwd, str) and prev_source_cwd.strip():
                if not same_alias_path(Path(prev_source_cwd).expanduser(), source_cwd):
                    raise ValueError(
                        f"Cannot switch cwd when resuming attempt {spec.resume_from_attempt!r} "
                        f"({prev_source_cwd!r} -> {str(source_cwd)!r})"
                    )
            prev_tid = prev_state.get("thread_id")
            if not isinstance(prev_tid, str) or not prev_tid.strip():
                raise ValueError(f"Previous attempt has no thread_id to resume: {spec.resume_from_attempt}")
            prev_tid = prev_tid.strip()
            if spec.resume_thread_id and spec.resume_thread_id != prev_tid:
                raise ValueError(
                    f"resume_thread_id ({spec.resume_thread_id!r}) does not match previous attempt "
                    f"{spec.resume_from_attempt!r} thread_id ({prev_tid!r})"
                )
            resume_tid = prev_tid
            ancestors = _resume_ancestor_chain(
                base, spec.task_id, spec.resume_from_attempt, verified_parent=prev_spec_for_resume,
            )
            if not thread_attempts.issuperset(ancestors):
                raise ValueError("Cannot verify every resume ancestor on this thread")
            if inherited_destructive:
                if spec.destructive is False:
                    raise ValueError("Cannot clear destructive on a resumed thread")
                if not spec.force_resume:
                    raise ValueError("Refusing to resume destructive task without force_resume=True")
            spec = replace(spec, destructive=inherited_destructive or bool(spec.destructive), _resolve_cwd=False)
            prev_ch_for_resume = prev_dir_for_resume / "codex_home"
            prev_cwd_raw = prev_state.get("cwd")
            if isinstance(prev_cwd_raw, str) and prev_cwd_raw.strip():
                prev_cwd_for_resume = Path(prev_cwd_raw).expanduser()
            if prev_ch_for_resume.is_symlink() or not prev_ch_for_resume.is_dir():
                raise ValueError(f"Previous attempt codex_home is unavailable (already cleaned): {spec.resume_from_attempt}")
            prev_manifest_for_resume = read_json(prev_dir_for_resume / "snapshot_manifest.json")
            if spec.blind_review:
                if not isinstance(prev_manifest_for_resume, dict) or not isinstance(prev_manifest_for_resume.get("files"), list):
                    raise ValueError(
                        f"Previous blind_review attempt lacks valid snapshot_manifest.json: {spec.resume_from_attempt}"
                    )
                prev_inputs = tuple(prev_spec_for_resume.get("input_files") or ())
                if prev_inputs != spec.input_files:
                    raise ValueError(
                        "Cannot change input_files when resuming a blind_review task; start a new blind_review task instead"
                    )
                man_inputs = tuple(prev_manifest_for_resume.get("input_files") or ())
                if man_inputs != spec.input_files:
                    raise ValueError(
                        "Cannot change input_files when resuming a blind_review task; start a new blind_review task instead"
                    )
                prev_state_used_git = bool(prev_state.get("git_commit"))
                man_git_sha = prev_manifest_for_resume.get("git_commit_resolved")
                man_used_git = bool(isinstance(man_git_sha, str) and man_git_sha.strip())
                if prev_state_used_git != man_used_git:
                    raise ValueError(
                        f"Previous blind_review state and snapshot_manifest git_commit mode conflict: {spec.resume_from_attempt}"
                    )
                prev_used_git_for_resume = prev_state_used_git
                if prev_used_git_for_resume != bool(spec.git_commit):
                    raise ValueError(
                        "Cannot switch git_commit snapshot mode when resuming a blind_review task; start a new blind_review task instead"
                    )
                if prev_used_git_for_resume:
                    state_git_sha = prev_state.get("git_commit_resolved")
                    man_sha = str(man_git_sha).strip()
                    if isinstance(state_git_sha, str) and state_git_sha.strip() and state_git_sha.strip() != man_sha:
                        raise ValueError(
                            f"Previous blind_review state and snapshot_manifest git_commit_resolved conflict: {spec.resume_from_attempt}"
                        )
                    pinned_git_sha_for_resume = man_sha
                    prev_req_commit = str(prev_spec_for_resume.get("git_commit") or "").strip()
                    if spec.git_commit.strip() not in (pinned_git_sha_for_resume, prev_req_commit):
                        rev_chk = subprocess.run(
                            ["git", "rev-parse", "--verify", "--end-of-options", f"{spec.git_commit}^{{commit}}"],
                            cwd=str(source_cwd),
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            check=False,
                        )
                        new_sha = rev_chk.stdout.decode("utf-8", errors="replace").strip() if rev_chk.returncode == 0 else ""
                        if not new_sha or new_sha != pinned_git_sha_for_resume:
                            raise ValueError(
                                f"Cannot switch blind_review git_commit on resume ({pinned_git_sha_for_resume[:12]} -> {spec.git_commit!r}); "
                                "start a new blind_review task instead"
                            )
                else:
                    if (prev_dir_for_resume / "blind_workspace").is_symlink() or not (prev_dir_for_resume / "blind_workspace").is_dir():
                        raise ValueError(
                            f"Previous blind_review snapshot is unavailable (already cleaned): {spec.resume_from_attempt}"
                        )

        # Confirmation authorizes this launch only. Never copy it into a reusable spec.
        if spec.force_resume:
            spec = replace(spec, force_resume=False, _resolve_cwd=False)
        spec_digest = spec.spec_digest()

        # Phase B: Disk setup with full rollback on any failure before state.json & task.json are committed
        adir_existed_before = probe_path(adir)[0] != "missing"
        committed = False
        try:
            adir.mkdir(mode=0o700, parents=True, exist_ok=True)
            artifacts_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

            # Build and verify blind_review snapshot BEFORE copying codex_home so manifest mismatch never leaves a thread copy
            if spec.blind_review:
                if spec.resume_from_attempt:
                    assert prev_dir_for_resume is not None and prev_manifest_for_resume is not None
                    if prev_used_git_for_resume:
                        assert pinned_git_sha_for_resume is not None
                        effective_cwd = build_blind_snapshot(
                            adir,
                            cwd=source_cwd,
                            input_files=spec.input_files,
                            git_commit=pinned_git_sha_for_resume,
                        )
                        resolved_git_sha = pinned_git_sha_for_resume
                        new_manifest = read_json(adir / "snapshot_manifest.json") or {}
                        if new_manifest.get("files") != prev_manifest_for_resume.get("files") or not new_manifest.get("files"):
                            raise ValueError("Resumed blind_review snapshot file manifest mismatch")
                        excluded_input_files = list(new_manifest.get("excluded_input_files") or ())
                    else:
                        prev_snap = prev_dir_for_resume / "blind_workspace"
                        snap = adir / "blind_workspace"
                        if snap.exists():
                            shutil.rmtree(snap)
                        shutil.copytree(
                            prev_snap,
                            snap,
                            symlinks=False,
                            ignore=_ignore_excluded_and_symlinks,
                        )
                        os.chmod(snap, 0o700)
                        prev_excl = list(prev_manifest_for_resume.get("excluded_input_files") or ())
                        new_manifest = _write_snapshot_manifest(
                            adir,
                            snap.resolve(),
                            source="resumed_blind_snapshot",
                            git_commit="",
                            resolved_sha=None,
                            input_files=spec.input_files,
                            excluded_input_files=prev_excl,
                        )
                        if new_manifest.get("files") != prev_manifest_for_resume.get("files") or not new_manifest.get("files"):
                            raise ValueError("Resumed blind_review snapshot file manifest mismatch")
                        excluded_input_files = prev_excl
                        effective_cwd = snap
                else:
                    effective_cwd = build_blind_snapshot(
                        adir,
                        cwd=source_cwd,
                        input_files=spec.input_files,
                        git_commit=spec.git_commit,
                    )
                    snap_manifest = read_json(adir / "snapshot_manifest.json") or {}
                    resolved_git_sha = snap_manifest.get("git_commit_resolved")
                    excluded_input_files = list(snap_manifest.get("excluded_input_files") or ())

            # Scan ALL prior attempts of (project, task_id) for explicitly corrupted archive digests
            invalid_content_digests = _collect_invalid_content_digests(
                base,
                project=spec.project,
                task_id=spec.task_id,
                exclude_attempt_id=spec.attempt_id,
            )

            if spec.resume_from_attempt:
                assert prev_dir_for_resume is not None and prev_ch_for_resume is not None and resume_tid is not None
                if codex_home.exists():
                    scrub_auth(codex_home)
                    shutil.rmtree(codex_home)
                copy_codex_home_for_resume(prev_ch_for_resume, codex_home)
                scrub_auth(codex_home)
                reloc_res = relocate_codex_home_for_resume(
                    codex_home,
                    prev_ch_for_resume,
                    old_cwd=prev_cwd_for_resume,
                    new_cwd=effective_cwd,
                )
                if reloc_res.get("errors"):
                    raise RuntimeError(
                        f"Failed to relocate resumed codex_home SQLite paths: {'; '.join(reloc_res['errors'])}"
                    )
                sanitize_rollout_for_resume(codex_home, resume_tid)
                pre_audit = rollout_audit(codex_home, resume_tid)
                roll_baseline: dict[str, Any] | None = None
                if pre_audit.get("found"):
                    pre_resume_rollout_bytes = int(pre_audit.get("rollout_bytes") or 0)
                    pre_resume_rollout_file = pre_audit.get("rollout_file")
                    snaps = pre_audit.get("token_snapshots")
                    if isinstance(snaps, list) and snaps:
                        for tc in snaps:
                            if isinstance(tc, dict):
                                nu = _normalize_usage_dict(tc.get("total_token_usage"))
                                if nu is not None:
                                    roll_baseline = _pick_better_usage(roll_baseline, nu)
                    else:
                        pre_tc = (pre_audit.get("last_token_count") or {}).get("total_token_usage")
                        roll_baseline = _normalize_usage_dict(pre_tc)

                # Walk ancestor chain nearest-first to locate latest verified cumulative usage & reset epoch
                anc_baseline: dict[str, Any] | None = None
                anc_reset_epoch = 0
                anc_is_post_reset = False
                for anc_aid in reversed(ancestors):
                    anc_dir = attempt_dir(base, spec.task_id, anc_aid)
                    anc_st = read_json(anc_dir / "state.json")
                    anc_res, _ = _validate_terminal_result(
                        anc_dir / "result.json",
                        expected_task_id=spec.task_id,
                        expected_attempt_id=anc_aid,
                        expected_state=anc_st if isinstance(anc_st, dict) else None,
                    )
                    if isinstance(anc_res, dict):
                        cand_u: dict[str, Any] | None = None
                        for uk in ("thread_cumulative_usage", "usage"):
                            norm_pr = _normalize_usage_dict(anc_res.get(uk))
                            if norm_pr is not None:
                                cand_u = norm_pr
                                break
                        if cand_u is not None:
                            anc_baseline = cand_u
                            raw_ep = anc_res.get("usage_epoch")
                            anc_reset_epoch = raw_ep if isinstance(raw_ep, int) and not isinstance(raw_ep, bool) else 0
                            anc_is_post_reset = bool(anc_res.get("usage_reset")) or anc_reset_epoch > 0
                            break
                    usage_gap_ancestors.append(anc_aid)
                usage_gap_ancestors.reverse()
                pre_resume_usage_epoch = anc_reset_epoch
                if anc_is_post_reset and anc_baseline is not None:
                    # Never compare a post-reset ancestor baseline against a larger pre-reset rollout total
                    pre_resume_usage = anc_baseline
                else:
                    pre_resume_usage = _pick_better_usage(roll_baseline, anc_baseline)

                # Reference ancestor attempts' artifacts read-only; this attempt's artifacts/ starts EMPTY
                delivered_steers, prior_instructions, instruction_timeline, uncertain_steers_prev = _collect_resume_chain(
                    base, spec.task_id, spec.resume_from_attempt
                )
                cancelled_ancestors = {
                    str(item.get("attempt_id") or "")
                    for item in instruction_timeline
                    if item.get("kind") == "attempt_cancelled" or item.get("attempt_cancelled")
                }
                existing_arts_list: list[dict[str, Any]] = []
                for anc_aid in ancestors:
                    anc_dir = attempt_dir(base, spec.task_id, anc_aid)
                    anc_st = read_json(anc_dir / "state.json") or {}
                    if isinstance(anc_st.get("compute_rules_sha256"), str):
                        prior_compute_hashes.add(anc_st["compute_rules_sha256"])
                    anc_art = anc_dir / "artifacts"
                    if not anc_art.is_dir():
                        continue
                    anc_status = str(anc_st.get("status") or "")
                    for p_art in sorted(anc_art.rglob("*")):
                        if p_art.is_file() and not p_art.is_symlink():
                            try:
                                existing_arts_list.append({
                                    "attempt_id": anc_aid,
                                    "attempt_status": anc_status,
                                    "attempt_cancelled": anc_aid in cancelled_ancestors or anc_status == "cancelled",
                                    "path": str(p_art.resolve()),
                                    "rel": str(p_art.relative_to(anc_art)),
                                    "bytes": p_art.stat().st_size,
                                })
                            except OSError:
                                continue
                resume_context = {
                    "from_attempt": spec.resume_from_attempt,
                    "prior_acceptance": str(prev_spec_for_resume.get("acceptance") or ""),
                    "delivered_steers": delivered_steers,
                    "uncertain_steers": uncertain_steers_prev,
                    "prior_instructions": prior_instructions,
                    "instruction_timeline": instruction_timeline,
                    "existing_artifacts": existing_arts_list,
                    "git_summary": "" if spec.blind_review else _git_workspace_summary(source_cwd),
                }
            elif codex_home.exists():
                scrub_auth(codex_home)
                shutil.rmtree(codex_home)

            writable_roots_initial = _compute_writable_roots(
                spec, artifacts_dir=artifacts_dir, effective_cwd=effective_cwd
            )

            # Persist per-attempt immutable spec.json and state.json FIRST; only update task.json AFTER state.json succeeds
            atomic_write_json(adir / "spec.json", spec.to_dict())

            now_iso = utc_now()
            if max_reconciled_at and now_iso <= max_reconciled_at:
                time.sleep(0.002)
                now_iso = utc_now()
            my_pid = os.getpid()
            effective_web_search = spec.web_search or ("live" if spec.allow_network else "disabled")
            state_obj: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "task_id": spec.task_id,
                "attempt_id": spec.attempt_id,
                "project": spec.project,
                "owner": spec.owner,
                "spec_digest": spec_digest,
                "status": "running",
                "worker_verdict": None,
                "pid": my_pid,
                "pid_starttime": read_pid_starttime(my_pid),
                "server_pid": None,
                "server_pid_starttime": None,
                "thread_id": resume_tid,
                "turn_id": None,
                "control_socket": str(sock_path),
                "source_cwd": str(source_cwd),
                "cwd": str(effective_cwd),
                "snapshot_cwd": str(effective_cwd) if spec.blind_review else None,
                "sandbox": spec.sandbox,
                "approval": spec.approval,
                **({"model": spec.model} if spec.model is not None else {}),
                "effort": spec.effort,
                "blind_review": spec.blind_review,
                "allow_network": spec.allow_network,
                "web_search": effective_web_search,
                "allow_subagents": spec.allow_subagents,
                "extra_toml_sha256": extra_toml_sha256,
                "compute_rules_sha256": compute_hash,
                "git_commit": bool(spec.blind_review and spec.git_commit),
                "git_commit_resolved": resolved_git_sha,
                "excluded_input_files": excluded_input_files,
                "reuse_thread": spec.reuse_thread,
                "destructive": spec.destructive,
                "attempt_tag": attempt_tag,
                "tracked_pids": [],
                "writable_roots": writable_roots_initial,
                "writable_roots_finalized": spec.sandbox != "workspace-write",
                "claimed_deliverables": claimed_abs_deliverables,
                "started_at": now_iso,
                "turn_started_at": None,
                "last_activity_at": now_iso,
                "finished_at": None,
                "result_path": str(result_path),
            }
            atomic_write_json(state_path, state_obj)
            task_meta = {
                "schema_version": SCHEMA_VERSION,
                "task_id": spec.task_id,
                "project": spec.project,
                "owner": spec.owner,
                "latest_attempt_id": spec.attempt_id,
                "updated_at": now_iso,
                "spec": spec.to_dict(),
            }
            atomic_write_json(tdir / "task.json", task_meta)
            committed = True
        except BaseException:
            if not committed:
                try:
                    scrub_auth(codex_home)
                except Exception:
                    pass
                for leftover in (codex_home, adir / "blind_workspace"):
                    if leftover.exists():
                        shutil.rmtree(leftover, ignore_errors=True)
                for leftover_file in (state_path, adir / "snapshot_manifest.json", adir / "spec.json"):
                    try:
                        leftover_file.unlink()
                    except OSError:
                        pass
                if not adir_existed_before and adir.exists():
                    shutil.rmtree(adir, ignore_errors=True)
            raise

    # Step 2 + Step 3 + Step 4 inside ONE outer try/finally so no Step 2/3/4 error can leave
    # a zombie running state, control socket, or auth.json symlink behind.
    state_lock = threading.Lock()
    lifecycle_lock = threading.Lock()
    teardown_lock = threading.Lock()
    op_lock = threading.Lock()
    ctl_conn_lock = threading.Lock()
    active_ctl_threads: set[threading.Thread] = set()
    turn_ready = threading.Event()
    interrupt_idle = threading.Event()
    interrupt_idle.set()
    active_interrupts = [0]
    stop_ctl = threading.Event()
    approval_blocked = threading.Event()
    cancel_requested = threading.Event()
    explicit_cancel_reason: list[str | None] = [None]
    signal_cancel_reason: list[str | None] = [None]

    def _effective_cancel_reason() -> str:
        return explicit_cancel_reason[0] or signal_cancel_reason[0] or "cancelled by controller"
    seen_ops: dict[str, dict[str, Any]] = {}
    steers_received: list[dict[str, Any]] = []
    steers_uncertain: list[dict[str, Any]] = []
    steers_rejected: list[dict[str, Any]] = []
    late_resolved_steers: set[str] = set()
    client_holder: dict[str, Any] = {"client": None, "server": None, "server_starttime": None}
    tracked_pids: dict[int, int] = {}
    pre_existing_runner_children: set[int] = set()
    cleanup_state: dict[str, Any] = {
        "subreaper_active": False,
        "report": None,
        "server_died_unexpectedly": False,
        "killed_by_us": False,
        "torndown": False,
    }
    t0_mono = time.monotonic()
    ctl_srv: socket.socket | None = None
    ctl_thread: threading.Thread | None = None
    ctl_drained = False
    prev_sig_handlers: dict[int, Any] = {}
    status = "failed"
    worker_verdict = "INCOMPLETE"
    final_text = ""
    parsed_out: dict[str, Any] = {"parsed": False, "worker_verdict": "INCOMPLETE", "summary": "", "evidence": [], "key_findings": []}
    err_detail: Any = None
    tid: str | None = resume_tid
    turn_id: str | None = None
    srv: subprocess.Popen | None = None
    client: StdioRpcClient | None = None
    approval_methods: list[str] = []
    pre_existing_deliv: dict[Path, tuple[int, int, int, str]] = {}
    result_obj: dict[str, Any] | None = None
    terminal_written = False
    stdout_notify_failed = False

    def _sample_tracked_pids() -> None:
        srv_proc = client_holder.get("server")
        srv_start = client_holder.get("server_starttime")
        if srv_proc is None:
            return
        exclude = pre_existing_runner_children | (active_server_pids() - {srv_proc.pid})
        with state_lock:
            tracked_snap = dict(tracked_pids)
        collected = collect_attempt_pids(
            srv_proc.pid,
            pgid_hint=srv_proc.pid,
            min_starttime=srv_start,
            extra_pids=tracked_snap,
            attempt_tag=attempt_tag,
            adopt_children_since=srv_start if cleanup_state["subreaper_active"] else None,
            exclude_pids=exclude,
        )
        added = False
        with state_lock:
            for p, st in collected.items():
                if p != srv_proc.pid and tracked_pids.get(p) != st:
                    tracked_pids[p] = st
                    added = True
            if added:
                state_obj["tracked_pids"] = [{"pid": p, "starttime": s} for p, s in sorted(tracked_pids.items())]
                try:
                    atomic_write_json(state_path, state_obj)
                except Exception:
                    pass

    def _teardown_server(grace_s: float = 1.0, *, reap: bool = False) -> dict[str, Any] | None:
        with teardown_lock:
            if cleanup_state["torndown"]:
                return cleanup_state["report"]
            srv_proc = client_holder.get("server")
            srv_start = client_holder.get("server_starttime")
            if srv_proc is None:
                return cleanup_state["report"]
            _sample_tracked_pids()
            with lifecycle_lock:
                if not cleanup_state["killed_by_us"]:
                    if srv_proc.poll() is not None or not is_pid_alive(srv_proc.pid, srv_start):
                        cleanup_state["server_died_unexpectedly"] = True
                    cleanup_state["killed_by_us"] = True
            with state_lock:
                extra_copy = dict(tracked_pids)
            exclude = pre_existing_runner_children | (active_server_pids() - {srv_proc.pid})
            sub_active = bool(cleanup_state["subreaper_active"])
            res = kill_process_tree(
                srv_proc.pid,
                grace_s=grace_s,
                pgid_hint=srv_proc.pid,
                min_starttime=srv_start,
                extra_pids=extra_copy or None,
                attempt_tag=attempt_tag,
                adopt_children_since=srv_start if sub_active else None,
                exclude_pids=exclude,
                subreaper_active=sub_active,
                reap_exclude_pid=srv_proc.pid,
            )
            prev = cleanup_state["report"]
            merged_killed = sorted(set((prev or {}).get("killed_pids") or ()) | set(res.get("killed_pids") or ()))
            survivors = list(res.get("survivors") or ())
            verified = (len(survivors) == 0) and sub_active
            report = {
                "status": "verified_stopped" if verified else "cleanup_unverified",
                "cleanup_verified": verified,
                "killed_pids": merged_killed,
                "survivors": survivors,
                "subreaper_active": sub_active,
            }
            cleanup_state["report"] = report
            if reap:
                try:
                    srv_proc.wait(timeout=3)
                except Exception:
                    pass
                unregister_active_server(srv_proc.pid)
                client_holder["server"] = None
                cleanup_state["torndown"] = True
            return report

    def _reserve_op(op: str, op_id: str, fp: tuple[Any, ...]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Atomically register op_id or return (None, response) for conflict/duplicate without holding op_lock across I/O."""
        conflict_resp: dict[str, Any] | None = None
        with op_lock:
            existing = seen_ops.get(op_id)
            if existing is None:
                entry = {"op": op, "fingerprint": fp, "done": threading.Event(), "resp": None}
                seen_ops[op_id] = entry
                return entry, None
            if existing["op"] != op or existing["fingerprint"] != fp:
                conflict_resp = {
                    "ok": False,
                    "op_id": op_id,
                    "delivery_status": "rejected_conflict",
                    "existing_op": existing["op"],
                    "reason": "op_id already used for a different operation or payload",
                }
            else:
                wait_entry = existing

        if conflict_resp is not None:
            try:
                append_operation(ops_path, {"at": utc_now(), "kind": f"{op}_conflict", **conflict_resp})
            except Exception:
                pass
            return None, conflict_resp

        # Exact duplicate of in-flight or completed operation: wait outside op_lock
        wait_entry["done"].wait(timeout=20.0)
        with op_lock:
            cur_resp = wait_entry["resp"]
        if cur_resp is None:
            return None, {"ok": False, "op_id": op_id, "delivery_status": "error", "reason": "previous operation interrupted"}
        cached = dict(cur_resp)
        if cached.get("delivery_status") == "delivery_uncertain":
            cached["duplicate_suppressed"] = True
            return None, cached
        if cached.get("ok"):
            cached["delivery_status"] = "duplicate"
        return None, cached

    def _finish_op(op_id: str, entry: dict[str, Any], resp: dict[str, Any], *, cacheable: bool = True) -> dict[str, Any]:
        with op_lock:
            if not cacheable:
                if seen_ops.get(op_id) is entry:
                    seen_ops.pop(op_id, None)
            if (
                entry.get("late_resolved")
                and resp.get("delivery_status") == "delivery_uncertain"
                and isinstance(entry.get("resp"), dict)
            ):
                resolved_resp = dict(entry["resp"])
                entry["done"].set()
                return resolved_resp
            entry["resp"] = resp
            entry["done"].set()
        return resp

    def _record_rejected_steer(
        *,
        at_ts: str,
        op_id_val: str,
        turn_id_val: str | None,
        req_tid_val: Any,
        req_turn_val: Any,
        msg_val: str,
        dstatus_val: str,
        steer_seq_val: int | None = None,
        sent_at_val: str | None = None,
        late_ack: bool = False,
        rpc_error: Any = None,
        reason: str | None = None,
    ) -> None:
        with state_lock:
            if late_ack and op_id_val:
                late_resolved_steers.add(op_id_val)
            if op_id_val:
                steers_uncertain[:] = [s for s in steers_uncertain if s.get("op_id") != op_id_val]
                if any(s.get("op_id") == op_id_val for s in steers_received):
                    return
                if any(s.get("op_id") == op_id_val for s in steers_rejected):
                    return
            rrec: dict[str, Any] = {
                "at": at_ts,
                "op_id": op_id_val,
                "turn_id": turn_id_val,
                "req_thread_id": str(req_tid_val or ""),
                "req_turn_id": str(req_turn_val or ""),
                "message": msg_val,
                "delivery_status": dstatus_val,
            }
            if _is_valid_steer_seq(steer_seq_val):
                rrec["steer_seq"] = steer_seq_val
            if isinstance(sent_at_val, str) and sent_at_val:
                rrec["sent_at"] = sent_at_val
            if late_ack:
                rrec["late_ack"] = True
            if rpc_error is not None:
                rrec["rpc_error"] = rpc_error
            if reason:
                rrec["reason"] = reason
            steers_rejected.append(rrec)

    def _ctl_handle(req: dict[str, Any]) -> dict[str, Any]:
        op = req.get("op")
        if op == "status":
            with state_lock:
                return {"ok": True, "state": dict(state_obj)}

        raw_op_id = req.get("op_id")
        op_id = raw_op_id if isinstance(raw_op_id, str) else ""
        req_attempt = req.get("attempt_id")
        if req_attempt and req_attempt != spec.attempt_id:
            return {"ok": False, "delivery_status": "rejected_mismatch", "reason": "attempt_id mismatch"}

        if op == "steer":
            message = str(req.get("message") or "").strip()
            if not op_id.strip() or not message:
                return {"ok": False, "delivery_status": "invalid", "reason": "op_id and message are required"}
            req_tid = req.get("thread_id")
            req_turn = req.get("turn_id")
            fp = (spec.attempt_id, message, str(req_tid or ""), str(req_turn or ""))
            entry, immediate = _reserve_op("steer", op_id, fp)
            if immediate is not None:
                return immediate
            assert entry is not None
            try:
                # Wait bounded startup window OUTSIDE op_lock so cancel is never blocked
                with state_lock:
                    cur_status = state_obj["status"]
                    cur_tid = state_obj["thread_id"]
                    cur_turn = state_obj["turn_id"]
                if cur_status == "running" and not cur_turn and not cancel_requested.is_set():
                    turn_ready.wait(timeout=spec.max_steer_wait_s)
                    with state_lock:
                        cur_status = state_obj["status"]
                        cur_tid = state_obj["thread_id"]
                        cur_turn = state_obj["turn_id"]

                if cancel_requested.is_set() or cur_status in TERMINAL_STATUSES:
                    eff_status = "cancelled" if cancel_requested.is_set() and cur_status == "running" else cur_status
                    rej_at = utc_now()
                    resp = {
                        "ok": False,
                        "op_id": op_id,
                        "delivery_status": "rejected_completed",
                        "status": eff_status,
                        "reason": f"attempt already in terminal/cancelling status: {eff_status}",
                    }
                    _record_rejected_steer(
                        at_ts=rej_at,
                        op_id_val=op_id,
                        turn_id_val=cur_turn,
                        req_tid_val=req_tid,
                        req_turn_val=req_turn,
                        msg_val=message,
                        dstatus_val="rejected_completed",
                        reason=resp["reason"],
                    )
                    try:
                        append_operation(
                            ops_path,
                            {
                                "at": rej_at,
                                "kind": "steer",
                                "op_id": op_id,
                                "attempt_id": spec.attempt_id,
                                "message": message,
                                "req_thread_id": str(req_tid or ""),
                                "req_turn_id": str(req_turn or ""),
                                **resp,
                            },
                        )
                    except Exception:
                        pass
                    return _finish_op(op_id, entry, resp)

                if not cur_tid or not cur_turn:
                    resp = {
                        "ok": False,
                        "op_id": op_id,
                        "delivery_status": "not_ready_starting",
                        "reason": "turn_id not yet bound within startup window",
                    }
                    try:
                        append_operation(
                            ops_path,
                            {
                                "at": utc_now(),
                                "kind": "steer",
                                "op_id": op_id,
                                "attempt_id": spec.attempt_id,
                                "message": message,
                                "req_thread_id": str(req_tid or ""),
                                "req_turn_id": str(req_turn or ""),
                                **resp,
                            },
                        )
                    except Exception:
                        pass
                    return _finish_op(op_id, entry, resp, cacheable=False)

                if (req_tid and req_tid != cur_tid) or (req_turn and req_turn != cur_turn):
                    rej_at = utc_now()
                    resp = {
                        "ok": False,
                        "op_id": op_id,
                        "delivery_status": "rejected_mismatch",
                        "expected_thread_id": cur_tid,
                        "expected_turn_id": cur_turn,
                        "reason": "thread_id or turn_id mismatch",
                    }
                    _record_rejected_steer(
                        at_ts=rej_at,
                        op_id_val=op_id,
                        turn_id_val=cur_turn,
                        req_tid_val=req_tid,
                        req_turn_val=req_turn,
                        msg_val=message,
                        dstatus_val="rejected_mismatch",
                        reason=resp["reason"],
                    )
                    try:
                        append_operation(
                            ops_path,
                            {
                                "at": rej_at,
                                "kind": "steer",
                                "op_id": op_id,
                                "attempt_id": spec.attempt_id,
                                "message": message,
                                "req_thread_id": str(req_tid or ""),
                                "req_turn_id": str(req_turn or ""),
                                **resp,
                            },
                        )
                    except Exception:
                        pass
                    return _finish_op(op_id, entry, resp)

                client: StdioRpcClient | None = client_holder["client"]
                if client is None or client.closed or client.stdin_closed:
                    rej_at = utc_now()
                    resp = {"ok": False, "op_id": op_id, "delivery_status": "rejected_completed", "reason": "rpc client closed"}
                    _record_rejected_steer(
                        at_ts=rej_at,
                        op_id_val=op_id,
                        turn_id_val=cur_turn,
                        req_tid_val=req_tid,
                        req_turn_val=req_turn,
                        msg_val=message,
                        dstatus_val="rejected_completed",
                        reason=resp["reason"],
                    )
                    try:
                        append_operation(
                            ops_path,
                            {
                                "at": rej_at,
                                "kind": "steer",
                                "op_id": op_id,
                                "attempt_id": spec.attempt_id,
                                "message": message,
                                "req_thread_id": str(req_tid or ""),
                                "req_turn_id": str(req_turn or ""),
                                **resp,
                            },
                        )
                    except Exception:
                        pass
                    return _finish_op(op_id, entry, resp)

                remote_accepted = False
                steer_seq: int | None = None
                sent_at: str | None = None
                delivery_uncertain_flag = False
                persist_errors: list[str] = []

                def _on_late_steer_reply(late_msg: dict[str, Any]) -> None:
                    late_at = utc_now()
                    smeta_late = client.get_sent_meta(late_msg.get("id")) if client is not None else {}
                    late_seq = smeta_late.get("send_seq")
                    late_sent_at = smeta_late.get("sent_at")
                    if "result" in late_msg:
                        with state_lock:
                            late_resolved_steers.add(op_id)
                            steers_uncertain[:] = [s for s in steers_uncertain if s.get("op_id") != op_id]
                            steers_rejected[:] = [s for s in steers_rejected if s.get("op_id") != op_id]
                            if not any(s.get("op_id") == op_id for s in steers_received):
                                late_srec: dict[str, Any] = {
                                    "at": late_at,
                                    "op_id": op_id,
                                    "turn_id": cur_turn,
                                    "req_thread_id": str(req_tid or ""),
                                    "req_turn_id": str(req_turn or ""),
                                    "message": message,
                                    "late_ack": True,
                                }
                                if _is_valid_steer_seq(late_seq):
                                    late_srec["steer_seq"] = late_seq
                                if isinstance(late_sent_at, str) and late_sent_at:
                                    late_srec["sent_at"] = late_sent_at
                                steers_received.append(late_srec)
                            state_obj["last_activity_at"] = late_at
                        late_resp = {
                            "ok": True,
                            "op_id": op_id,
                            "delivery_status": "delivered",
                            "late_ack": True,
                            "thread_id": cur_tid,
                            "turn_id": cur_turn,
                        }
                        with op_lock:
                            entry["resp"] = late_resp
                            entry["late_resolved"] = True
                        try:
                            late_op_entry: dict[str, Any] = {
                                "at": late_at,
                                "kind": "steer",
                                "op_id": op_id,
                                "attempt_id": spec.attempt_id,
                                "message": message,
                                "req_thread_id": str(req_tid or ""),
                                "req_turn_id": str(req_turn or ""),
                                **late_resp,
                            }
                            if _is_valid_steer_seq(late_seq):
                                late_op_entry["steer_seq"] = late_seq
                            if isinstance(late_sent_at, str) and late_sent_at:
                                late_op_entry["sent_at"] = late_sent_at
                            append_operation(ops_path, late_op_entry)
                        except Exception:
                            pass
                        try:
                            with state_lock:
                                atomic_write_json(state_path, state_obj)
                        except Exception:
                            pass
                    else:
                        _record_rejected_steer(
                            at_ts=late_at,
                            op_id_val=op_id,
                            turn_id_val=cur_turn,
                            req_tid_val=req_tid,
                            req_turn_val=req_turn,
                            msg_val=message,
                            dstatus_val="rejected_rpc",
                            steer_seq_val=late_seq if _is_valid_steer_seq(late_seq) else None,
                            sent_at_val=late_sent_at if isinstance(late_sent_at, str) and late_sent_at else None,
                            late_ack=True,
                            rpc_error=late_msg.get("error"),
                        )
                        late_resp = {
                            "ok": False,
                            "op_id": op_id,
                            "delivery_status": "rejected_rpc",
                            "late_ack": True,
                            "thread_id": cur_tid,
                            "turn_id": cur_turn,
                            "rpc_error": late_msg.get("error"),
                        }
                        with op_lock:
                            entry["resp"] = late_resp
                            entry["late_resolved"] = True
                        try:
                            late_op_entry = {
                                "at": late_at,
                                "kind": "steer",
                                "op_id": op_id,
                                "attempt_id": spec.attempt_id,
                                "message": message,
                                "req_thread_id": str(req_tid or ""),
                                "req_turn_id": str(req_turn or ""),
                                **late_resp,
                            }
                            if _is_valid_steer_seq(late_seq):
                                late_op_entry["steer_seq"] = late_seq
                            if isinstance(late_sent_at, str) and late_sent_at:
                                late_op_entry["sent_at"] = late_sent_at
                            append_operation(ops_path, late_op_entry)
                        except Exception:
                            pass

                pending_op_entry: dict[str, Any] = {
                    "at": utc_now(),
                    "kind": "steer",
                    "op_id": op_id,
                    "attempt_id": spec.attempt_id,
                    "message": message,
                    "req_thread_id": str(req_tid or ""),
                    "req_turn_id": str(req_turn or ""),
                    "ok": False,
                    "delivery_status": "delivery_pending",
                    "thread_id": cur_tid,
                    "turn_id": cur_turn,
                }
                try:
                    append_operation(ops_path, pending_op_entry)
                except Exception as io_exc:
                    persist_errors.append(f"operations.jsonl(pending): {io_exc}")

                try:
                    rpc_resp = client.request(
                        "turn/steer",
                        {
                            "threadId": cur_tid,
                            "expectedTurnId": cur_turn,
                            "input": [{"type": "text", "text": message}],
                        },
                        timeout=15.0,
                        on_late_response=_on_late_steer_reply,
                    )
                    smeta_ok = client.get_sent_meta(rpc_resp.get("id"))
                    if _is_valid_steer_seq(smeta_ok.get("send_seq")):
                        steer_seq = smeta_ok["send_seq"]
                    if isinstance(smeta_ok.get("sent_at"), str) and smeta_ok["sent_at"]:
                        sent_at = smeta_ok["sent_at"]
                    ok = "result" in rpc_resp
                    remote_accepted = ok
                    if ok:
                        dstatus = "delivered"
                    else:
                        with state_lock:
                            st_now = state_obj["status"]
                        dstatus = "rejected_completed" if (cancel_requested.is_set() or st_now in TERMINAL_STATUSES) else "rejected_rpc"
                    resp = {
                        "ok": ok,
                        "op_id": op_id,
                        "delivery_status": dstatus,
                        "thread_id": cur_tid,
                        "turn_id": cur_turn,
                        "rpc_error": rpc_resp.get("error"),
                    }
                except (TimeoutError, RpcDisconnectedAfterSendError) as exc:
                    if isinstance(exc, RpcDisconnectedAfterSendError) or getattr(exc, "after_send", False):
                        if _is_valid_steer_seq(getattr(exc, "send_seq", None)):
                            steer_seq = getattr(exc, "send_seq")
                        if isinstance(getattr(exc, "sent_at", None), str) and getattr(exc, "sent_at"):
                            sent_at = getattr(exc, "sent_at")
                        delivery_uncertain_flag = True
                        resp = {
                            "ok": False,
                            "op_id": op_id,
                            "delivery_status": "delivery_uncertain",
                            "thread_id": cur_tid,
                            "turn_id": cur_turn,
                            "reason": f"steer confirmation uncertain: {exc}",
                        }
                    else:
                        delivery_uncertain_flag = False
                        resp = {
                            "ok": False,
                            "op_id": op_id,
                            "delivery_status": "rejected_write_timeout",
                            "thread_id": cur_tid,
                            "turn_id": cur_turn,
                            "reason": f"steer not sent before stdin write timeout: {exc}",
                        }
                except Exception as exc:
                    if getattr(exc, "after_send", False):
                        if _is_valid_steer_seq(getattr(exc, "send_seq", None)):
                            steer_seq = getattr(exc, "send_seq")
                        if isinstance(getattr(exc, "sent_at", None), str) and getattr(exc, "sent_at"):
                            sent_at = getattr(exc, "sent_at")
                        dstatus = "delivery_uncertain"
                        delivery_uncertain_flag = True
                    else:
                        with state_lock:
                            st_now = state_obj["status"]
                        closed_or_stopping = cancel_requested.is_set() or client.closed or client.stdin_closed or st_now in TERMINAL_STATUSES
                        if getattr(exc, "after_send", None) is False:
                            dstatus = "rejected_completed" if closed_or_stopping else "rejected_rpc"
                        else:
                            dstatus = "rejected_completed" if closed_or_stopping else "delivery_uncertain"
                        delivery_uncertain_flag = (dstatus == "delivery_uncertain")
                    resp = {
                        "ok": False,
                        "op_id": op_id,
                        "delivery_status": dstatus,
                        "reason": f"rpc exception: {exc}",
                    }

                at_iso = utc_now()
                # Lock accepted/uncertain delivery in memory IMMEDIATELY before disk I/O so local write errors never cause double delivery
                if remote_accepted:
                    with state_lock:
                        srec_in: dict[str, Any] = {
                            "at": at_iso,
                            "op_id": op_id,
                            "turn_id": cur_turn,
                            "req_thread_id": str(req_tid or ""),
                            "req_turn_id": str(req_turn or ""),
                            "message": message,
                        }
                        if _is_valid_steer_seq(steer_seq):
                            srec_in["steer_seq"] = steer_seq
                        if isinstance(sent_at, str) and sent_at:
                            srec_in["sent_at"] = sent_at
                        steers_received.append(srec_in)
                        state_obj["last_activity_at"] = at_iso
                elif delivery_uncertain_flag:
                    with state_lock:
                        if (
                            op_id not in late_resolved_steers
                            and not any(s.get("op_id") == op_id for s in steers_received)
                            and not any(s.get("op_id") == op_id for s in steers_uncertain)
                        ):
                            urec_in: dict[str, Any] = {
                                "at": at_iso,
                                "op_id": op_id,
                                "turn_id": cur_turn,
                                "req_thread_id": str(req_tid or ""),
                                "req_turn_id": str(req_turn or ""),
                                "message": message,
                            }
                            if _is_valid_steer_seq(steer_seq):
                                urec_in["steer_seq"] = steer_seq
                            if isinstance(sent_at, str) and sent_at:
                                urec_in["sent_at"] = sent_at
                            steers_uncertain.append(urec_in)
                elif resp.get("delivery_status") in REJECTED_STEER_STATUSES:
                    _record_rejected_steer(
                        at_ts=at_iso,
                        op_id_val=op_id,
                        turn_id_val=cur_turn,
                        req_tid_val=req_tid,
                        req_turn_val=req_turn,
                        msg_val=message,
                        dstatus_val=str(resp["delivery_status"]),
                        steer_seq_val=steer_seq,
                        sent_at_val=sent_at,
                        rpc_error=resp.get("rpc_error"),
                        reason=resp.get("reason"),
                    )
                op_entry = {
                    "at": at_iso,
                    "kind": "steer",
                    "op_id": op_id,
                    "attempt_id": spec.attempt_id,
                    "message": message,
                    "req_thread_id": str(req_tid or ""),
                    "req_turn_id": str(req_turn or ""),
                    **resp,
                }
                if _is_valid_steer_seq(steer_seq):
                    op_entry["steer_seq"] = steer_seq
                if isinstance(sent_at, str) and sent_at:
                    op_entry["sent_at"] = sent_at
                try:
                    append_operation(ops_path, op_entry)
                except Exception as io_exc:
                    persist_errors.append(f"operations.jsonl: {io_exc}")
                if remote_accepted:
                    try:
                        with state_lock:
                            atomic_write_json(state_path, state_obj)
                    except Exception as io_exc:
                        persist_errors.append(f"state.json: {io_exc}")
                if persist_errors:
                    resp["local_persist_error"] = "; ".join(persist_errors)
                return _finish_op(op_id, entry, resp, cacheable=True)
            except Exception as exc:
                err_resp = {"ok": False, "op_id": op_id, "delivery_status": "error", "reason": str(exc)}
                return _finish_op(op_id, entry, err_resp, cacheable=False)

        if op == "cancel":
            if not op_id.strip():
                return {"ok": False, "delivery_status": "invalid", "reason": "op_id is required"}
            raw_reason = req.get("reason")
            reason = (raw_reason.strip() if isinstance(raw_reason, str) else "") or "cancelled by controller"
            entry, immediate = _reserve_op("cancel", op_id, (spec.attempt_id, reason))
            if immediate is not None:
                return immediate
            assert entry is not None
            will_interrupt = False
            try:
                with lifecycle_lock:
                    with state_lock:
                        cur_status = state_obj["status"]
                        cur_tid = state_obj["thread_id"]
                        cur_turn = state_obj["turn_id"]
                    if cur_status in TERMINAL_STATUSES:
                        resp = {"ok": True, "op_id": op_id, "delivery_status": "already_terminal", "status": cur_status}
                        return _finish_op(op_id, entry, resp)
                    if explicit_cancel_reason[0] is None:
                        explicit_cancel_reason[0] = reason
                    cancel_requested.set()
                    turn_ready.set()
                    client = client_holder["client"]
                    srv_proc = client_holder["server"]
                    will_interrupt = (
                        client is not None
                        and not client.closed
                        and not client.stdin_closed
                        and bool(cur_tid)
                        and bool(cur_turn)
                    )
                    if will_interrupt:
                        active_interrupts[0] += 1
                        interrupt_idle.clear()

                try:
                    resp = {"ok": True, "op_id": op_id, "delivery_status": "cancel_requested", "reason": reason}
                    try:
                        append_operation(
                            ops_path,
                            {
                                "at": utc_now(),
                                "kind": "cancel",
                                "op_id": op_id,
                                "attempt_id": spec.attempt_id,
                                "reason": reason,
                                **resp,
                            },
                        )
                    except Exception as io_exc:
                        resp["local_persist_error"] = f"operations.jsonl: {io_exc}"
                    _finish_op(op_id, entry, resp)

                    # Best-effort short interrupt + bounded turn/completed drain on responsive server so rollout flushes cleanly
                    interrupt_acked = False
                    if will_interrupt and client is not None and not client.closed and not client.stdin_closed and cur_tid and cur_turn:
                        try:
                            ir = client.request(
                                "turn/interrupt",
                                {"threadId": cur_tid, "turnId": cur_turn},
                                timeout=0.5,
                                respect_cancel=False,
                            )
                            interrupt_acked = isinstance(ir, dict) and "error" not in ir
                        except Exception:
                            interrupt_acked = False
                    if interrupt_acked and client is not None and not client.closed and cur_tid and cur_turn:
                        try:
                            interrupted_rec = client.wait_for_notification(
                                lambda m: (
                                    m.get("method") == "turn/completed"
                                    and (m.get("params") or {}).get("threadId") == cur_tid
                                    and (
                                        not ((m.get("params") or {}).get("turn") or {}).get("id")
                                        or ((m.get("params") or {}).get("turn") or {}).get("id") == cur_turn
                                    )
                                ),
                                timeout=1.5,
                                stop_if=lambda: bool(srv_proc is not None and srv_proc.poll() is not None),
                            )
                            if interrupted_rec is not None:
                                time.sleep(0.15)
                        except Exception:
                            pass
                finally:
                    if will_interrupt:
                        with lifecycle_lock:
                            active_interrupts[0] = max(0, active_interrupts[0] - 1)
                            if active_interrupts[0] == 0:
                                interrupt_idle.set()
                if client is not None and not client.closed:
                    try:
                        client.close_stdin()
                    except Exception:
                        pass
                if srv_proc is not None:
                    try:
                        srv_proc.wait(timeout=0.4)
                    except (subprocess.TimeoutExpired, OSError):
                        pass
                    _teardown_server(grace_s=0.5)
                return resp
            except Exception as exc:
                err_resp = {"ok": False, "op_id": op_id, "delivery_status": "error", "reason": str(exc)}
                return _finish_op(op_id, entry, err_resp, cacheable=False)

        return {"ok": False, "delivery_status": "invalid", "reason": f"unknown op: {op}"}

    def _serve_conn(conn: socket.socket) -> None:
        try:
            try:
                conn.settimeout(20.0)
                raw = b""
                while b"\n" not in raw and len(raw) < 131072:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    raw += chunk
                req = json.loads(raw.decode("utf-8", errors="replace").strip())
                resp = _ctl_handle(req if isinstance(req, dict) else {})
            except Exception as exc:
                resp = {"ok": False, "delivery_status": "error", "reason": str(exc)}
            try:
                conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                try:
                    conn.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass
        finally:
            with ctl_conn_lock:
                active_ctl_threads.discard(threading.current_thread())

    def _ctl_loop() -> None:
        while not stop_ctl.is_set():
            if ctl_srv is None:
                break
            try:
                conn, _ = ctl_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=_serve_conn, args=(conn,), daemon=True)
            with ctl_conn_lock:
                active_ctl_threads.add(t)
            t.start()

    def _drain_control_server() -> None:
        nonlocal ctl_drained
        if ctl_drained:
            return
        ctl_drained = True
        stop_ctl.set()
        if ctl_srv is not None:
            try:
                ctl_srv.close()
            except OSError:
                pass
        try:
            sock_path.unlink()
        except OSError:
            pass
        if ctl_thread is not None:
            ctl_thread.join(timeout=1.0)
        drain_deadline = time.monotonic() + 5.0
        while True:
            with ctl_conn_lock:
                pending_threads = [t for t in active_ctl_threads if t is not threading.current_thread()]
            if not pending_threads:
                break
            rem = drain_deadline - time.monotonic()
            if rem <= 0:
                break
            for t in pending_threads:
                rem = drain_deadline - time.monotonic()
                if rem <= 0:
                    break
                t.join(timeout=min(0.5, rem))

    def _check_not_cancelled() -> None:
        with lifecycle_lock:
            if cancel_requested.is_set():
                raise _CancelledError(_effective_cancel_reason())

    def _reconcile_attempt_steers() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        """Reconcile steers_received, rejected_steers & uncertain_steers with operations.jsonl (deduped by op_id, sorted by steer_seq)."""
        with state_lock:
            merged_steers = list(steers_received)
            merged_uncertain = list(steers_uncertain)
            merged_rejected = list(steers_rejected)
            resolved_ids_snap = set(late_resolved_steers)
        seen_steer_ids = {s.get("op_id") for s in merged_steers if s.get("op_id")}
        merged_rejected = [r for r in merged_rejected if not r.get("op_id") or r.get("op_id") not in seen_steer_ids]
        rejected_steer_ids: set[str] = {r.get("op_id") for r in merged_rejected if r.get("op_id")}
        ops_final_list = read_operations(ops_path)
        for op_rec in ops_final_list:
            if op_rec.get("kind") != "steer":
                continue
            oid = op_rec.get("op_id")
            if op_rec.get("ok") or op_rec.get("delivery_status") == "delivered":
                if oid not in seen_steer_ids:
                    if oid:
                        seen_steer_ids.add(oid)
                    s_add: dict[str, Any] = {
                        "at": op_rec.get("at", ""),
                        "op_id": oid or "",
                        "turn_id": op_rec.get("turn_id"),
                        "req_thread_id": str(op_rec.get("req_thread_id") or ""),
                        "req_turn_id": str(op_rec.get("req_turn_id") or ""),
                        "message": op_rec.get("message", ""),
                    }
                    if _is_valid_steer_seq(op_rec.get("steer_seq")):
                        s_add["steer_seq"] = op_rec["steer_seq"]
                    if isinstance(op_rec.get("sent_at"), str) and op_rec["sent_at"]:
                        s_add["sent_at"] = op_rec["sent_at"]
                    merged_steers.append(s_add)
            elif op_rec.get("delivery_status") in REJECTED_STEER_STATUSES:
                if oid and oid not in seen_steer_ids and oid not in rejected_steer_ids:
                    rejected_steer_ids.add(oid)
                    r_add: dict[str, Any] = {
                        "at": op_rec.get("at", ""),
                        "op_id": oid,
                        "turn_id": op_rec.get("turn_id"),
                        "req_thread_id": str(op_rec.get("req_thread_id") or ""),
                        "req_turn_id": str(op_rec.get("req_turn_id") or ""),
                        "message": op_rec.get("message", ""),
                        "delivery_status": str(op_rec.get("delivery_status")),
                    }
                    if _is_valid_steer_seq(op_rec.get("steer_seq")):
                        r_add["steer_seq"] = op_rec["steer_seq"]
                    if isinstance(op_rec.get("sent_at"), str) and op_rec["sent_at"]:
                        r_add["sent_at"] = op_rec["sent_at"]
                    if op_rec.get("late_ack"):
                        r_add["late_ack"] = True
                    if op_rec.get("rpc_error") is not None:
                        r_add["rpc_error"] = op_rec["rpc_error"]
                    if op_rec.get("reason"):
                        r_add["reason"] = op_rec["reason"]
                    merged_rejected.append(r_add)
        merged_rejected = [r for r in merged_rejected if not r.get("op_id") or r.get("op_id") not in seen_steer_ids]
        resolved_all = seen_steer_ids | resolved_ids_snap | rejected_steer_ids
        merged_uncertain = [u for u in merged_uncertain if not u.get("op_id") or u.get("op_id") not in resolved_all]
        seen_unc_ids = {u.get("op_id") for u in merged_uncertain if u.get("op_id")}
        for target_dstatus in ("delivery_uncertain", "delivery_pending"):
            for op_rec in ops_final_list:
                if op_rec.get("kind") == "steer" and op_rec.get("delivery_status") == target_dstatus:
                    oid = op_rec.get("op_id")
                    if oid and (oid in resolved_all or oid in seen_unc_ids):
                        continue
                    if oid:
                        seen_unc_ids.add(oid)
                    u_add: dict[str, Any] = {
                        "at": op_rec.get("at", ""),
                        "op_id": oid or "",
                        "turn_id": op_rec.get("turn_id"),
                        "req_thread_id": str(op_rec.get("req_thread_id") or ""),
                        "req_turn_id": str(op_rec.get("req_turn_id") or ""),
                        "message": op_rec.get("message", ""),
                    }
                    if _is_valid_steer_seq(op_rec.get("steer_seq")):
                        u_add["steer_seq"] = op_rec["steer_seq"]
                    if isinstance(op_rec.get("sent_at"), str) and op_rec["sent_at"]:
                        u_add["sent_at"] = op_rec["sent_at"]
                    merged_uncertain.append(u_add)
        return (
            _sort_steer_records(merged_steers),
            _sort_steer_records(merged_rejected),
            _sort_steer_records(merged_uncertain),
        )

    try:
        # Step 2: Open AF_UNIX control socket, flush immediate "started" line, install signal handlers
        try:
            sock_path.unlink()
        except OSError:
            pass
        ctl_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        ctl_srv.bind(str(sock_path))
        os.chmod(sock_path, 0o600)
        ctl_srv.listen(16)
        ctl_srv.settimeout(0.2)

        ctl_thread = threading.Thread(target=_ctl_loop, daemon=True)
        ctl_thread.start()

        if not _emit_line(
            _cap_control_payload({
                "event": "started",
                "schema_version": SCHEMA_VERSION,
                "task_id": spec.task_id,
                "attempt_id": spec.attempt_id,
                "pid": state_obj["pid"],
                "control_socket": str(sock_path),
                "state_path": str(state_path),
                "result_path": str(result_path),
            }),
            enabled=emit_stdout,
        ):
            stdout_notify_failed = True
            with state_lock:
                state_obj["stdout_notify_failed"] = True
                try:
                    atomic_write_json(state_path, state_obj)
                except Exception:
                    pass

        # Install SIGTERM/SIGINT handlers on main thread so process termination runs full cleanup & auth scrub
        if threading.current_thread() is threading.main_thread():
            def _on_term_signal(signum: int, _frame: Any) -> None:
                try:
                    sig_name = signal.Signals(signum).name
                except ValueError:
                    sig_name = str(signum)
                if signal_cancel_reason[0] is None:
                    signal_cancel_reason[0] = f"terminated by signal {sig_name}"
                cancel_requested.set()
                turn_ready.set()

            for sig in (signal.SIGTERM, signal.SIGINT):
                try:
                    prev_sig_handlers[sig] = signal.getsignal(sig)
                    signal.signal(sig, _on_term_signal)
                except (OSError, ValueError):
                    pass

        with child_subreaper() as subreaper_active:
            cleanup_state["subreaper_active"] = subreaper_active
            try:
                pre_existing_deliv = _snapshot_pre_existing_deliverables(
                    spec.deliverables,
                    adir=adir,
                    artifacts_dir=artifacts_dir,
                )
                _check_not_cancelled()
                build_codex_home(
                    codex_home,
                    model=spec.model,
                    effort=spec.effort,
                    web_search=effective_web_search,
                    extra_toml=extra_toml_text,
                    compute_rules=compute_rules,
                )
                _check_not_cancelled()

                pre_existing_runner_children.update(_proc_children_map().get(os.getpid(), ()))
                started_srv = start_app_server(
                    codex_home,
                    stderr_log=adir / "app_server.stderr.log",
                    isolated_home=(codex_home / "_home") if spec.blind_review else None,
                    attempt_tag=attempt_tag,
                    allow_subagents=spec.allow_subagents,
                )
                started_srv_st = read_pid_starttime(started_srv.pid)
                if started_srv_st is None:
                    st_info = _pid_stat_info(started_srv.pid)
                    if st_info is not None:
                        started_srv_st = st_info[2]
                register_active_server(started_srv.pid)
                with lifecycle_lock:
                    if cancel_requested.is_set():
                        early_res = kill_process_tree(
                            started_srv.pid,
                            grace_s=0.5,
                            pgid_hint=started_srv.pid,
                            min_starttime=started_srv_st,
                            attempt_tag=attempt_tag,
                            adopt_children_since=started_srv_st if subreaper_active else None,
                            exclude_pids=pre_existing_runner_children | (active_server_pids() - {started_srv.pid}),
                            subreaper_active=subreaper_active,
                            reap_exclude_pid=started_srv.pid,
                        )
                        early_survivors = list(early_res.get("survivors") or ())
                        early_verified = (len(early_survivors) == 0) and subreaper_active
                        cleanup_state["report"] = {
                            "status": "verified_stopped" if early_verified else "cleanup_unverified",
                            "cleanup_verified": early_verified,
                            "killed_pids": sorted(set(early_res.get("killed_pids") or ())),
                            "survivors": early_survivors,
                            "subreaper_active": subreaper_active,
                        }
                        cleanup_state["torndown"] = True
                        try:
                            started_srv.wait(timeout=2)
                        except Exception:
                            pass
                        unregister_active_server(started_srv.pid)
                        if started_srv.stdout and not started_srv.stdout.closed:
                            try:
                                started_srv.stdout.close()
                            except OSError:
                                pass
                        if started_srv.stdin and not started_srv.stdin.closed:
                            try:
                                started_srv.stdin.close()
                            except OSError:
                                pass
                        raise _CancelledError(_effective_cancel_reason())
                    srv = started_srv
                    client_holder["server"] = srv
                    client_holder["server_starttime"] = started_srv_st
                with state_lock:
                    state_obj["server_pid"] = srv.pid
                    state_obj["server_pid_starttime"] = started_srv_st
                    atomic_write_json(state_path, state_obj)

                def _on_srv_req(msg: dict[str, Any]) -> None:
                    method = str(msg.get("method") or "")
                    req_id = msg.get("id")
                    approval_methods.append(method)
                    try:
                        if client is not None:
                            if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
                                client.reply_to_server(req_id, result={"decision": "decline"})
                            elif method in ("applyPatchApproval", "execCommandApproval"):
                                client.reply_to_server(req_id, result={"decision": "abort"})
                            elif method == "item/permissions/requestApproval":
                                client.reply_to_server(req_id, result={"permissions": {}})
                            elif method == "mcpServer/elicitation/request":
                                client.reply_to_server(req_id, result={"action": "decline"})
                            else:
                                client.reply_to_server(
                                    req_id,
                                    error={"code": -32000, "message": f"server request declined in headless dispatch: {method}"},
                                )
                    except Exception:
                        pass
                    approval_blocked.set()

                client = StdioRpcClient(
                    srv,
                    f"dispatch-{spec.attempt_id}",
                    on_server_request=_on_srv_req,
                    cancel_event=cancel_requested,
                )
                with lifecycle_lock:
                    if cancel_requested.is_set():
                        raise _CancelledError(_effective_cancel_reason())
                    client_holder["client"] = client

                client.initialize(timeout=min(30.0, spec.timeout_s))
                _check_not_cancelled()

                thread_params = {
                    "cwd": str(effective_cwd),
                    "approvalPolicy": spec.approval,
                    "approvalsReviewer": "user",
                    "sandbox": spec.sandbox,
                }
                if spec.model is not None:
                    thread_params["model"] = spec.model
                if resume_tid:
                    tr = client.request(
                        "thread/resume",
                        {"threadId": resume_tid, **thread_params},
                        timeout=30.0,
                    )
                    if "error" in tr:
                        raise RuntimeError(f"thread/resume error: {tr['error']}")
                    returned_tid = ((tr.get("result") or {}).get("thread") or {}).get("id")
                    if not isinstance(returned_tid, str) or returned_tid.strip() != resume_tid:
                        raise RuntimeError(
                            f"thread/resume returned mismatched thread_id: expected {resume_tid!r}, got {returned_tid!r}"
                        )
                    tid = returned_tid.strip()
                else:
                    ts = client.request(
                        "thread/start",
                        thread_params,
                        timeout=30.0,
                    )
                    if "error" in ts:
                        raise RuntimeError(f"thread/start error: {ts['error']}")
                    started_tid = ((ts.get("result") or {}).get("thread") or {}).get("id")
                    if not isinstance(started_tid, str) or not started_tid.strip():
                        raise RuntimeError(f"thread/start returned invalid thread_id: {started_tid!r}")
                    tid = started_tid.strip()

                # Persist thread_id immediately BEFORE turn/start so crashes after turn ACK remain resumable
                with state_lock:
                    state_obj["thread_id"] = tid
                    state_obj["last_activity_at"] = utc_now()
                    atomic_write_json(state_path, state_obj)

                prompt_text = _build_worker_prompt(spec, artifacts_dir=artifacts_dir, resume_context=resume_context)
                _check_not_cancelled()

                if spec.sandbox == "workspace-write":
                    writable_roots = _compute_writable_roots(
                        spec, artifacts_dir=artifacts_dir, effective_cwd=effective_cwd
                    )
                    sandbox_policy: dict[str, Any] = {
                        "type": "workspaceWrite",
                        "writableRoots": list(writable_roots),
                        "networkAccess": bool(spec.allow_network),
                    }
                else:
                    writable_roots = []
                    sandbox_policy = {
                        "type": "readOnly",
                        "networkAccess": bool(spec.allow_network),
                    }

                # Atomically persist finalized writable_roots BEFORE turn/start and send the exact same list
                with state_lock:
                    state_obj["writable_roots"] = list(writable_roots)
                    state_obj["writable_roots_finalized"] = True
                    state_obj["turn_submit_started_at"] = utc_now()
                    state_obj["last_activity_at"] = utc_now()
                    atomic_write_json(state_path, state_obj)

                turn_resp = client.request(
                    "turn/start",
                    {
                        "threadId": tid,
                        "effort": spec.effort,
                        "approvalsReviewer": "user",
                        "sandboxPolicy": sandbox_policy,
                        "outputSchema": WORKER_OUTPUT_SCHEMA,
                        "input": [{"type": "text", "text": prompt_text}],
                    },
                    timeout=min(30.0, spec.timeout_s),
                )
                if "error" in turn_resp:
                    raise RuntimeError(f"turn/start error: {turn_resp['error']}")
                started_turn_id = ((turn_resp.get("result") or {}).get("turn") or {}).get("id")
                if not isinstance(started_turn_id, str) or not started_turn_id.strip():
                    raise RuntimeError(f"turn/start returned invalid turn_id: {started_turn_id!r}")
                turn_id = started_turn_id.strip()

                with state_lock:
                    state_obj["thread_id"] = tid
                    state_obj["turn_id"] = turn_id
                    state_obj["turn_started_at"] = utc_now()
                    state_obj["last_activity_at"] = utc_now()
                    atomic_write_json(state_path, state_obj)
                turn_ready.set()
                _sample_tracked_pids()

                done_rec = client.wait_for_notification(
                    lambda m: (
                        m.get("method") == "turn/completed"
                        and (m.get("params") or {}).get("threadId") == tid
                        and (
                            not ((m.get("params") or {}).get("turn") or {}).get("id")
                            or ((m.get("params") or {}).get("turn") or {}).get("id") == turn_id
                        )
                    ),
                    timeout=spec.timeout_s,
                    stop_if=lambda: approval_blocked.is_set() or cancel_requested.is_set(),
                    on_poll=_sample_tracked_pids,
                )
                if done_rec is not None:
                    time.sleep(0.25)

                if approval_blocked.is_set():
                    status = "blocked"
                    worker_verdict = "BLOCKED"
                    err_detail = f"approval required: {approval_methods}"
                    _teardown_server(grace_s=1.0)
                elif done_rec is not None:
                    # Natural completion arrived before/during cancel: honor true turn status!
                    turn_obj = (done_rec["msg"].get("params") or {}).get("turn") or {}
                    t_status = turn_obj.get("status")
                    final_text = extract_final_agent_text(client.notifications, tid or "", turn_id)
                    if t_status == "completed":
                        status = "completed"
                        parsed_out = parse_worker_structured_output(final_text)
                        worker_verdict = parsed_out["worker_verdict"]
                    elif t_status in ("interrupted", "cancelled"):
                        status = "cancelled"
                        worker_verdict = "INCOMPLETE"
                        err_detail = (_effective_cancel_reason() if cancel_requested.is_set() else None) or turn_obj.get("error") or "turn interrupted"
                    elif t_status == "failed":
                        status = "failed"
                        worker_verdict = "INCOMPLETE"
                        err_detail = turn_obj.get("error") or f"turn status: {t_status}"
                    elif cancel_requested.is_set():
                        status = "cancelled"
                        worker_verdict = "INCOMPLETE"
                        err_detail = _effective_cancel_reason()
                    else:
                        status = "failed"
                        worker_verdict = "INCOMPLETE"
                        err_detail = turn_obj.get("error") or f"turn status: {t_status}"
                elif cancel_requested.is_set():
                    status = "cancelled"
                    worker_verdict = "INCOMPLETE"
                    err_detail = _effective_cancel_reason()
                elif client.closed:
                    status = "failed"
                    worker_verdict = "INCOMPLETE"
                    err_detail = f"app-server closed unexpectedly: {client.close_reason}"
                else:
                    status = "timeout"
                    worker_verdict = "INCOMPLETE"
                    err_detail = f"exceeded timeout_s={spec.timeout_s}"
                    _teardown_server(grace_s=1.0)
            except (_CancelledError, KeyboardInterrupt) as exc:
                cancel_requested.set()
                status = "cancelled"
                worker_verdict = "INCOMPLETE"
                err_detail = str(exc) or _effective_cancel_reason()
            except TimeoutError as exc:
                if cancel_requested.is_set():
                    status = "cancelled"
                    worker_verdict = "INCOMPLETE"
                    err_detail = _effective_cancel_reason()
                else:
                    status = "timeout"
                    worker_verdict = "INCOMPLETE"
                    err_detail = str(exc)
            except Exception as exc:
                if cancel_requested.is_set():
                    status = "cancelled"
                    worker_verdict = "INCOMPLETE"
                    err_detail = _effective_cancel_reason()
                else:
                    status = "failed"
                    worker_verdict = "INCOMPLETE"
                    err_detail = str(exc)
            finally:
                turn_ready.set()
                if cancel_requested.is_set():
                    interrupt_idle.wait(timeout=2.5)
                if client is not None:
                    client.close_stdin()
                if srv is not None:
                    _teardown_server(grace_s=1.0, reap=True)
                    srv = None
                if client is not None:
                    client.join_reader(timeout=1.0)
                    client.close()

        # Step 4: Drain control threads first so every accepted steer is flushed before result.json is published
        _drain_control_server()

        merged_steers, merged_rejected, merged_uncertain = _reconcile_attempt_steers()

        # Audit rollout & usage (strictly isolated so usage parsing errors NEVER corrupt verdict or evidence archiving)
        audit: dict[str, Any] = {}
        usage: dict[str, Any] | None = None
        root_usage: dict[str, Any] | None = None
        subagent_usage: dict[str, Any] | None = None
        total_usage: dict[str, Any] | None = None
        thread_cumulative_usage: dict[str, Any] | None = None
        usage_incomplete = False
        subagent_usage_not_included = False
        usage_reset = False
        usage_epoch = pre_resume_usage_epoch
        usage_error: str | None = None
        try:
            audit = rollout_audit(
                codex_home,
                tid,
                since_byte_offset=pre_resume_rollout_bytes,
                expected_rollout_file=pre_resume_rollout_file,
                expected_turn_id=turn_id,
                compute_rules=compute_rules,
                prior_compute_hashes=frozenset(prior_compute_hashes),
            )
            audit["is_resume"] = bool(spec.resume_from_attempt)
            audit["expected_turn_id"] = turn_id
            audit["turn_started"] = bool(turn_id)
            pre_usage_norm = _normalize_usage_dict(pre_resume_usage) if isinstance(pre_resume_usage, dict) else None
            if pre_usage_norm is not None:
                audit["baseline_total_tokens"] = _usage_total(pre_usage_norm)
            cumulative_usage = _extract_usage(audit, client.notifications if client else [], tid)
            if cumulative_usage is None:
                rec_root = _normalize_usage_dict(audit.get("root_attempt_record_usage"))
                if rec_root is not None:
                    root_usage = rec_root
                    usage_incomplete = (not _usage_subfields_consistent(rec_root)) or bool(usage_gap_ancestors)
                else:
                    root_usage = None
                    usage_incomplete = True
            elif spec.resume_from_attempt and pre_usage_norm is not None:
                cum_tot = _usage_total(cumulative_usage)
                base_tot = _usage_total(pre_usage_norm)
                if cum_tot >= 0 and base_tot >= 0 and cum_tot >= base_tot:
                    thread_cumulative_usage = cumulative_usage
                    root_usage, sub_inc = _subtract_usage_checked(cumulative_usage, pre_usage_norm)
                    usage_incomplete = sub_inc or bool(usage_gap_ancestors) or (not _usage_subfields_consistent(cumulative_usage))
                elif cum_tot >= 0 and base_tot >= 0 and cum_tot < base_tot:
                    # Genuine counter reset on a new attempt event: start new epoch
                    usage_reset = True
                    usage_epoch = pre_resume_usage_epoch + 1
                    thread_cumulative_usage = cumulative_usage
                    root_usage = dict(cumulative_usage)
                    usage_incomplete = True
                else:
                    root_usage = dict(cumulative_usage)
                    usage_incomplete = True
            else:
                thread_cumulative_usage = cumulative_usage
                root_usage = cumulative_usage
                usage_incomplete = (not _usage_subfields_consistent(cumulative_usage)) or bool(usage_gap_ancestors)

            subagent_usage = _normalize_usage_dict(audit.get("subagent_usage"))
            spawned_subagent_count = int(audit.get("spawned_subagent_count") or 0)
            attempt_spawn_calls = int(audit.get("attempt_spawn_agent_calls") or 0)
            subagent_incomplete = bool(audit.get("subagent_usage_incomplete"))
            attempt_sub_calls = audit.get("attempt_subagent_tool_calls") or []
            if spawned_subagent_count > 0 or attempt_spawn_calls > 0:
                if root_usage is not None and subagent_usage is not None:
                    total_usage, add_inc = _add_usage_dicts(root_usage, subagent_usage)
                    if add_inc:
                        usage_incomplete = True
                elif root_usage is not None:
                    total_usage = dict(root_usage)
                    subagent_incomplete = True
                else:
                    total_usage = None
                    usage_incomplete = True
                usage = total_usage
                if subagent_incomplete:
                    usage_incomplete = True
                    subagent_usage_not_included = True
            elif spec.allow_subagents and attempt_sub_calls:
                total_usage = root_usage
                usage = root_usage
                usage_incomplete = True
                subagent_usage_not_included = True
            else:
                total_usage = root_usage
                usage = root_usage
        except Exception as usage_exc:
            usage = None
            root_usage = None
            subagent_usage = None
            total_usage = None
            thread_cumulative_usage = None
            usage_incomplete = True
            usage_error = f"usage_accounting_error: {usage_exc}"

        evidence_list: list[dict[str, Any]] = []
        missing_deliverables: list[str] = list(spec.deliverables)
        stale_deliverables: list[str] = []
        unstable_deliverables: list[str] = []
        ambiguous_deliverables: list[str] = []
        unresolved_evidence: list[str] = []
        prior_verified_deliverables: list[dict[str, Any]] = []
        auto_report_path: Path | None = None
        try:
            # Option A for read-only / blind-review: auto-archive structured worker report into artifacts/
            if status == "completed" and spec.sandbox == "read-only" and parsed_out.get("parsed"):
                report_lines = [
                    f"# Dispatch Report ({spec.task_id}/{spec.attempt_id})",
                    "",
                    f"- **worker_verdict**: `{worker_verdict}`",
                    f"- **sandbox**: `{spec.sandbox}`",
                    f"- **blind_review**: `{spec.blind_review}`",
                    "",
                    "## Summary",
                    "",
                    parsed_out.get("summary", ""),
                ]
                kf = parsed_out.get("key_findings") or []
                if kf:
                    report_lines.extend(["", "## Key Findings", ""])
                    report_lines.extend(f"- {item}" for item in kf)
                ref_ev = parsed_out.get("evidence") or []
                if ref_ev:
                    report_lines.extend(["", "## Referenced Evidence", ""])
                    report_lines.extend(f"- {item}" for item in ref_ev)
                report_file = artifacts_dir / "worker_report.md"
                report_file.write_text("\n".join(report_lines) + "\n", encoding="utf-8")
                os.chmod(report_file, 0o600)
                auto_report_path = report_file
            (
                evidence_list,
                missing_deliverables,
                stale_deliverables,
                unstable_deliverables,
                ambiguous_deliverables,
                attempted_bad,
                unresolved_evidence,
            ) = _collect_deliverables(
                spec.deliverables,
                base=base,
                task_id=spec.task_id,
                started_at=state_obj["started_at"],
                adir=adir,
                artifacts_dir=artifacts_dir,
                effective_cwd=effective_cwd,
                reported_evidence=parsed_out.get("evidence", []),
                pre_existing=pre_existing_deliv,
                invalid_content_digests=invalid_content_digests,
                auto_report_path=auto_report_path,
                claimed_abs_deliverables=tuple(claimed_abs_deliverables),
            )
            prior_verified_deliverables = _collect_prior_verified_refs(
                base,
                project=spec.project,
                task_id=spec.task_id,
                current_attempt_id=spec.attempt_id,
                missing_deliverables=missing_deliverables,
                attempted_bad=attempted_bad,
                invalid_content_digests=invalid_content_digests,
                resume_from_attempt=spec.resume_from_attempt,
            )
            if status == "completed" and (missing_deliverables or unstable_deliverables or ambiguous_deliverables) and worker_verdict == "PASS":
                worker_verdict = "INCOMPLETE"
        except Exception as post_exc:
            status = "failed"
            worker_verdict = "INCOMPLETE"
            err_detail = f"post-processing error: {post_exc}" if not err_detail else f"{err_detail}; post-processing error: {post_exc}"

        process_cleanup = cleanup_state["report"] or {
            "status": "verified_stopped",
            "cleanup_verified": True,
            "killed_pids": [],
            "survivors": [],
            "subreaper_active": bool(cleanup_state["subreaper_active"]),
        }
        if not process_cleanup.get("cleanup_verified", True):
            # Keep process_cleanup strictly fail-closed on every platform, but only surface
            # it in top-level `error` when survivors remain or when Linux subreaper was expected.
            if process_cleanup.get("survivors") or sys.platform.startswith("linux"):
                note = f"process cleanup unverified (survivors={process_cleanup.get('survivors') or []})"
                err_detail = note if not err_detail else f"{err_detail}; {note}"

        # Always scrub auth.json BEFORE finalizing result so audit reflects real scrub state
        try:
            auth_scrub = scrub_auth(codex_home)
        except Exception as scrub_exc:
            auth_scrub = {"auth_scrubbed": False, "error": str(scrub_exc)}
        if (
            sys.platform == "darwin"
            and status == "failed"
            and not auth_scrub.get("auth_existed")
            and isinstance(err_detail, str)
            and any(k in err_detail.lower() for k in ("auth", "login", "unauthorized", "401"))
        ):
            err_detail = (
                f"{err_detail} (macOS hint: ~/.codex/auth.json not found; if Codex uses Keychain/keyring auth, "
                "enable file auth or set AI_BRIDGE_CODEX_AUTH)"
            )
        elapsed_s = round(time.monotonic() - t0_mono, 3)
        finished_at = utc_now()

        spawned_count_final = int(audit.get("spawned_subagent_count") or 0)
        model_info = {
            **({"requested_model": spec.model} if spec.model is not None else {}),
            "requested_effort": spec.effort,
            "observed_model": audit.get("observed_model") or "unknown",
            "observed_models": list(audit.get("observed_models") or []),
            "observed_effort": audit.get("observed_effort") or "unknown",
            "resolved_effort": audit.get("resolved_effort") or "unknown",
            "resolved_efforts": list(audit.get("resolved_efforts") or []),
            "allow_subagents": bool(spec.allow_subagents),
            "spawned_subagent_count": spawned_count_final,
            "parallel_delegated": bool(spec.allow_subagents and spawned_count_final > 0),
        }

        result_obj = {
            "schema_version": SCHEMA_VERSION,
            "task_id": spec.task_id,
            "attempt_id": spec.attempt_id,
            "project": spec.project,
            "owner": spec.owner,
            "spec_digest": spec_digest,
            "thread_id": tid,
            "turn_id": turn_id,
            "status": status,
            "worker_verdict": worker_verdict,
            "summary": parsed_out.get("summary") or final_text or (str(err_detail) if err_detail else ""),
            "key_findings": parsed_out.get("key_findings", []),
            "structured_output_parsed": parsed_out.get("parsed", False),
            "evidence": evidence_list,
            "unresolved_evidence": unresolved_evidence,
            "excluded_input_files": excluded_input_files,
            "missing_deliverables": missing_deliverables,
            "stale_deliverables": stale_deliverables,
            "unstable_deliverables": unstable_deliverables,
            "ambiguous_deliverables": ambiguous_deliverables,
            "prior_verified_deliverables": prior_verified_deliverables,
            "result_path": str(result_path),
            "steers_received": merged_steers,
            "rejected_steers": merged_rejected,
            "uncertain_steers": merged_uncertain,
            "usage": usage,
            "root_usage": root_usage,
            "subagent_usage": subagent_usage,
            "total_usage": total_usage,
            "subagent_threads": list(audit.get("subagent_threads") or []),
            "model_info": model_info,
            "usage_incomplete": usage_incomplete,
            "usage_epoch": usage_epoch,
            "usage_reset": usage_reset,
            "thread_cumulative_usage": thread_cumulative_usage,
            "stdout_notify_failed": stdout_notify_failed,
            "elapsed_s": elapsed_s,
            "started_at": state_obj["started_at"],
            "finished_at": finished_at,
            "error": err_detail,
            "auth_scrub": auth_scrub,
            "process_cleanup": process_cleanup,
            "permissions": {
                "sandbox": spec.sandbox,
                "blind_review": spec.blind_review,
                "allow_network": spec.allow_network,
                "web_search": effective_web_search,
                "allow_subagents": spec.allow_subagents,
                "extra_writable_roots": list(spec.extra_writable_roots),
                "extra_toml_file": spec.extra_toml_file or None,
                "extra_toml_sha256": extra_toml_sha256,
            },
            "rollout_audit": {
                "found": audit.get("found", False),
                "multi_agent_version": audit.get("multi_agent_version"),
                "subagent_tool_calls": audit.get("subagent_tool_calls", []),
                "attempt_spawn_agent_calls": int(audit.get("attempt_spawn_agent_calls") or 0),
                "spawned_subagent_count": spawned_count_final,
                "memories_v2_injected": audit.get("memories_v2_injected", False),
                "ai_bridge_hook_recall_injected": audit.get("ai_bridge_hook_recall_injected", False),
                "agents_md_injected": audit.get("agents_md_injected", False),
                "compute_rules_sha256": compute_hash,
                "compute_rules_seen_in": audit.get("compute_rules_seen_in"),
                "subagents_with_compute_rules": audit.get("subagents_with_compute_rules", 0),
                "token_count_events": audit.get("token_count_events", 0),
                "attempt_token_count_events": audit.get("attempt_token_count_events", audit.get("token_count_events", 0)),
            },
        }
        if subagent_usage_not_included:
            result_obj["subagent_usage_not_included"] = True
        if audit.get("incomplete_subagent_threads"):
            result_obj["incomplete_subagent_threads"] = list(audit["incomplete_subagent_threads"])
        if audit.get("missing_subagent_count"):
            result_obj["missing_subagent_count"] = int(audit["missing_subagent_count"])
        if usage_gap_ancestors:
            result_obj["usage_gap_ancestors"] = list(usage_gap_ancestors)
        if usage_error:
            result_obj["usage_error"] = usage_error

        # Test fault-injection hook (only when explicitly requested by unit test env)
        if os.environ.get("AI_BRIDGE_DISPATCH_TEST_KILL_AFTER_RESULT") == "1":
            atomic_write_json(result_path, result_obj)
            os._exit(99)

        # 1. Atomically write result.json FIRST
        atomic_write_json(result_path, result_obj)
        # 2. Atomically update state.json to terminal status
        with state_lock:
            state_obj["status"] = status
            state_obj["worker_verdict"] = worker_verdict
            state_obj["finished_at"] = finished_at
            state_obj["last_activity_at"] = finished_at
            state_obj["auth_scrub"] = auth_scrub
            state_obj["process_cleanup"] = process_cleanup
            state_obj["result_exists"] = result_path.is_file()
            state_obj["result_verified"] = result_path.is_file()
            state_obj["stdout_notify_failed"] = stdout_notify_failed
            state_obj["completion_notified"] = not emit_stdout
            state_obj["resumable"] = _compute_resumable(adir, state_obj)
            atomic_write_json(state_path, state_obj)
            terminal_written = True
    except Exception as outer_exc:
        if not err_detail:
            err_detail = str(outer_exc)
        raise
    finally:
        turn_ready.set()
        for sig, prev_h in prev_sig_handlers.items():
            try:
                signal.signal(sig, prev_h)
            except (OSError, ValueError):
                pass
        if client is not None and not client.closed:
            try:
                if cancel_requested.is_set():
                    interrupt_idle.wait(timeout=2.5)
                client.close_stdin()
            except Exception:
                pass
        if client_holder.get("server") is not None:
            try:
                _teardown_server(grace_s=0.5, reap=True)
            except Exception:
                pass
            srv = None
        if client is not None:
            try:
                client.join_reader(timeout=1.0)
                client.close()
            except Exception:
                pass
        # Guaranteed auth scrub in outer finally
        final_scrub = {"auth_scrubbed": False}
        try:
            final_scrub = scrub_auth(codex_home)
        except Exception:
            pass
        # Stop accepting new control connections, then drain in-flight replies before exiting
        _drain_control_server()
        # Immediate cleanup of codex_home and blind_workspace ONLY after terminal state is durably written
        blind_ws = adir / "blind_workspace"
        if terminal_written and status == "completed" and not spec.reuse_thread:
            try:
                with task_lock(base, spec.task_id):
                    for clean_target in (codex_home, blind_ws):
                        try:
                            if clean_target.is_symlink():
                                clean_target.unlink()
                            elif clean_target.exists():
                                shutil.rmtree(clean_target)
                        except FileNotFoundError:
                            pass
                        except OSError:
                            pass
            except OSError:
                pass
        if not terminal_written:
            try:
                now_f = utc_now()
                fb_status = "cancelled" if cancel_requested.is_set() else "failed"
                fb_cleanup = cleanup_state["report"] or {
                    "status": "verified_stopped",
                    "cleanup_verified": True,
                    "killed_pids": [],
                    "survivors": [],
                    "subreaper_active": bool(cleanup_state["subreaper_active"]),
                }
                fb_steers, fb_rejected, fb_uncertain = _reconcile_attempt_steers()
                fallback_res = result_obj or {
                    "schema_version": SCHEMA_VERSION,
                    "task_id": spec.task_id,
                    "attempt_id": spec.attempt_id,
                    "project": spec.project,
                    "owner": spec.owner,
                    "spec_digest": spec_digest,
                    "thread_id": tid,
                    "turn_id": turn_id,
                    "status": fb_status,
                    "worker_verdict": "INCOMPLETE",
                    "summary": str(err_detail or (_effective_cancel_reason() if cancel_requested.is_set() else "runner terminated unexpectedly")),
                    "key_findings": [],
                    "structured_output_parsed": False,
                    "evidence": [],
                    "missing_deliverables": list(spec.deliverables),
                    "ambiguous_deliverables": [],
                    "result_path": str(result_path),
                    "steers_received": fb_steers,
                    "rejected_steers": fb_rejected,
                    "uncertain_steers": fb_uncertain,
                    "usage": None,
                    "root_usage": None,
                    "subagent_usage": None,
                    "total_usage": None,
                    "subagent_threads": [],
                    "usage_incomplete": True,
                    "model_info": {
                        **({"requested_model": spec.model} if spec.model is not None else {}),
                        "requested_effort": spec.effort,
                        "observed_model": "unknown",
                        "observed_models": [],
                        "observed_effort": "unknown",
                        "resolved_effort": "unknown",
                        "resolved_efforts": [],
                        "allow_subagents": bool(spec.allow_subagents),
                        "spawned_subagent_count": 0,
                        "parallel_delegated": False,
                    },
                    "elapsed_s": round(time.monotonic() - t0_mono, 3),
                    "started_at": state_obj["started_at"],
                    "finished_at": now_f,
                    "error": err_detail or (_effective_cancel_reason() if cancel_requested.is_set() else "unexpected error during finalization"),
                    "auth_scrub": final_scrub,
                    "process_cleanup": fb_cleanup,
                }
                atomic_write_json(result_path, fallback_res)
                with state_lock:
                    state_obj["status"] = fallback_res["status"]
                    state_obj["worker_verdict"] = fallback_res["worker_verdict"]
                    state_obj["finished_at"] = now_f
                    state_obj["last_activity_at"] = now_f
                    state_obj["auth_scrub"] = final_scrub
                    state_obj["process_cleanup"] = fb_cleanup
                    state_obj["completion_notified"] = not emit_stdout
                    state_obj["resumable"] = _compute_resumable(adir, state_obj)
                    atomic_write_json(state_path, state_obj)
            except Exception:
                pass

    assert result_obj is not None
    receipt = build_receipt(result_obj, summary_max_bytes=spec.summary_max_bytes)
    emitted_ok = _emit_line(receipt, enabled=emit_stdout)
    if emit_stdout:
        if emitted_ok:
            try:
                with task_lock(base, spec.task_id):
                    latest_st = read_json(state_path)
                    if isinstance(latest_st, dict):
                        latest_st["completion_notified"] = True
                        atomic_write_json(state_path, latest_st)
                    else:
                        with state_lock:
                            state_obj["completion_notified"] = True
                            atomic_write_json(state_path, state_obj)
            except Exception:
                pass
        else:
            stdout_notify_failed = True
            result_obj["stdout_notify_failed"] = True
            try:
                atomic_write_json(result_path, result_obj)
            except Exception:
                pass
            try:
                with task_lock(base, spec.task_id):
                    latest_st = read_json(state_path)
                    if isinstance(latest_st, dict):
                        latest_st["stdout_notify_failed"] = True
                        latest_st["completion_notified"] = False
                        atomic_write_json(state_path, latest_st)
                    else:
                        with state_lock:
                            state_obj["stdout_notify_failed"] = True
                            state_obj["completion_notified"] = False
                            atomic_write_json(state_path, state_obj)
            except Exception:
                pass
    return EXIT_CODES.get(status, 11), receipt
