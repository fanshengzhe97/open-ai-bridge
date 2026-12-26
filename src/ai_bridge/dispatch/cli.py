"""CLI entrypoint for decoupled Codex stdio App Server Dispatch."""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import sys
from typing import Sequence

from .control import get_status, run_gc, run_recover, send_cancel, send_steer
from .protocol import TaskSpec, unique_json_object
from .runner import run_task
from .store import attempt_dir, dispatch_home, load_verified_attempt_spec, read_json, reconcile_attempt


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="dispatch", description="Isolated Codex stdio App Server Dispatch CLI")
    ap.add_argument("--home", help="Override dispatch state directory (default: $AI_BRIDGE_DISPATCH_HOME or ~/.ai-shared/dispatch)")
    sub = ap.add_subparsers(dest="command", required=True)

    r = sub.add_parser("run", help="Launch an isolated Codex Worker attempt")
    r.add_argument("--spec-file", help="Path to JSON TaskSpec file (or '-' for stdin)")
    r.add_argument("--project", default=argparse.SUPPRESS)
    r.add_argument("--owner", default=argparse.SUPPRESS)
    r.add_argument("--task-id", default=argparse.SUPPRESS)
    r.add_argument("--attempt-id", default=argparse.SUPPRESS)
    r.add_argument("--goal", default=argparse.SUPPRESS)
    r.add_argument("--cwd", default=argparse.SUPPRESS)
    r.add_argument("--sandbox", default=argparse.SUPPRESS)
    r.add_argument("--approval", default=argparse.SUPPRESS)
    r.add_argument("--model", default=argparse.SUPPRESS, help="Override AI_BRIDGE_DISPATCH_MODEL or the isolated App Server default")
    r.add_argument("--effort", default=argparse.SUPPRESS)
    r.add_argument("--timeout-s", type=float, default=argparse.SUPPRESS)
    r.add_argument("--acceptance", default=argparse.SUPPRESS)
    r.add_argument("--deliverable", action="append", default=argparse.SUPPRESS)
    r.add_argument("--input-file", action="append", default=argparse.SUPPRESS)
    r.add_argument("--git-commit", default=argparse.SUPPRESS)
    r.add_argument("--blind-review", action="store_true", default=argparse.SUPPRESS)
    r.add_argument("--reuse-thread", action="store_true", default=argparse.SUPPRESS)
    r.add_argument("--max-steer-wait-s", type=float, default=argparse.SUPPRESS)
    r.add_argument("--extra-rules", default=argparse.SUPPRESS)
    r.add_argument("--destructive", action="store_true", default=argparse.SUPPRESS)
    r.add_argument("--summary-max-bytes", type=int, default=argparse.SUPPRESS)
    r.add_argument("--allow-network", action="store_true", default=argparse.SUPPRESS, help="Grant sandbox network access and live web_search (incompatible with --blind-review)")
    r.add_argument("--web-search", choices=("disabled", "cached", "indexed", "live"), default=argparse.SUPPRESS, help="Explicit Codex web_search mode (non-disabled requires --allow-network)")
    r.add_argument("--allow-subagents", action="store_true", default=argparse.SUPPRESS, help="Allow Codex worker to spawn internal subagents (incompatible with --blind-review)")
    r.add_argument("--writable-root", action="append", default=argparse.SUPPRESS, help="Existing writable directory for workspace-write, required for external absolute deliverables (repeatable)")
    r.add_argument("--extra-toml-file", default=argparse.SUPPRESS, help="Optional extra TOML config snippet file (e.g., scoped MCP servers; incompatible with --blind-review)")

    res = sub.add_parser("resume", help="Explicitly resume an interrupted or follow-up attempt via thread/resume")
    res.add_argument("--task-id", required=True)
    res.add_argument("--from-attempt", required=True)
    res.add_argument("--new-attempt-id", required=True)
    res.add_argument("--extra-instruction", default="")
    res.add_argument("--acceptance", default=None, help="Override active acceptance criteria for this resumed attempt")
    res.add_argument("--deliverable", action="append", default=None, help="Override required deliverables for this resumed attempt")
    res.add_argument(
        "--no-deliverables",
        action="store_true",
        help="Clear inherited deliverables for this resumed attempt (e.g., explanation-only follow-up; cannot be combined with --deliverable)",
    )
    res.add_argument("--timeout-s", type=float)
    res.add_argument("--force-resume", action="store_true")

    st = sub.add_parser("steer", help="Send an in-turn steer instruction to a running attempt")
    st.add_argument("--task-id", required=True)
    st.add_argument("--attempt-id", required=True)
    st.add_argument("--op-id", required=True)
    st.add_argument("--message", required=True)
    st.add_argument("--thread-id")
    st.add_argument("--turn-id")
    st.add_argument("--timeout-s", type=float, default=28.0)

    c = sub.add_parser("cancel", help="Interrupt and terminate a running attempt")
    c.add_argument("--task-id", required=True)
    c.add_argument("--attempt-id", required=True)
    c.add_argument("--op-id", required=True)
    c.add_argument("--reason", default="cancelled by controller")

    s = sub.add_parser("status", help="Inspect attempt/task status or check --in-flight before Stage Lead kill")
    s.add_argument("--task-id")
    s.add_argument("--attempt-id")
    s.add_argument("--in-flight", action="store_true")
    s.add_argument("--owner")
    s.add_argument("--project")
    s.add_argument("--recent-limit", type=int, default=50)

    rec = sub.add_parser("recover", help="Reconcile all dead running tasks to interrupted_unverified (zero launches)")
    rec.add_argument("--owner")
    rec.add_argument("--project")
    rec.add_argument("--recent-limit", type=int, default=50)

    g = sub.add_parser("gc", help="Prune expired codex_home dirs while preserving results & artifacts")
    g.add_argument("--ttl-hours", type=float, default=72.0)

    return ap


_INLINE_RUN_KEYS = (
    "project",
    "owner",
    "task_id",
    "attempt_id",
    "goal",
    "cwd",
    "sandbox",
    "approval",
    "model",
    "effort",
    "timeout_s",
    "acceptance",
    "deliverable",
    "input_file",
    "git_commit",
    "blind_review",
    "reuse_thread",
    "max_steer_wait_s",
    "extra_rules",
    "destructive",
    "summary_max_bytes",
    "allow_network",
    "web_search",
    "allow_subagents",
    "writable_root",
    "extra_toml_file",
)


def _load_spec_from_run_args(args: argparse.Namespace) -> TaskSpec:
    provided = [k for k in _INLINE_RUN_KEYS if hasattr(args, k)]
    if args.spec_file is not None:
        if not args.spec_file.strip():
            raise ValueError("--spec-file must be a non-empty file path or '-'")
        if provided:
            flags = ", ".join("--" + k.replace("_", "-") for k in provided)
            raise ValueError(f"--spec-file cannot be combined with inline task options: {flags}")
        try:
            raw = sys.stdin.read() if args.spec_file == "-" else Path(args.spec_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"Failed to read --spec-file: {exc}") from exc
        try:
            data = json.loads(raw, object_pairs_hook=unique_json_object)
        except ValueError as exc:
            raise ValueError(f"Invalid JSON in --spec-file: {exc}") from exc
        return TaskSpec.from_dict(data)
    missing = [k for k in ("project", "owner", "task_id", "attempt_id", "goal", "cwd") if not getattr(args, k, None)]
    if missing:
        raise ValueError(f"Missing required arguments (or provide --spec-file): {', '.join(missing)}")
    return TaskSpec.from_dict({
        "project": args.project,
        "owner": args.owner,
        "task_id": args.task_id,
        "attempt_id": args.attempt_id,
        "goal": args.goal,
        "cwd": args.cwd,
        "sandbox": getattr(args, "sandbox", "read-only"),
        "approval": getattr(args, "approval", "never"),
        "model": getattr(args, "model", None),
        "effort": getattr(args, "effort", "low"),
        "timeout_s": getattr(args, "timeout_s", 600.0),
        "acceptance": getattr(args, "acceptance", ""),
        "deliverables": getattr(args, "deliverable", []),
        "input_files": getattr(args, "input_file", []),
        "git_commit": getattr(args, "git_commit", ""),
        "blind_review": getattr(args, "blind_review", False),
        "reuse_thread": getattr(args, "reuse_thread", False),
        "max_steer_wait_s": getattr(args, "max_steer_wait_s", 8.0),
        "extra_rules": getattr(args, "extra_rules", ""),
        "destructive": getattr(args, "destructive", False),
        "summary_max_bytes": getattr(args, "summary_max_bytes", 1536),
        "allow_network": getattr(args, "allow_network", False),
        "web_search": getattr(args, "web_search", ""),
        "allow_subagents": getattr(args, "allow_subagents", False),
        "extra_writable_roots": getattr(args, "writable_root", []),
        "extra_toml_file": getattr(args, "extra_toml_file", ""),
    })


def main(argv: Sequence[str] | None = None) -> int:
    ap = _build_parser()
    args = ap.parse_args(argv)
    try:
        if args.home is not None:
            if not args.home.strip():
                raise ValueError("--home must be a non-empty directory path")
            home = Path(args.home)
        else:
            home = None
        if args.command == "run":
            spec = _load_spec_from_run_args(args)
            rc, _ = run_task(spec, home=home, emit_stdout=True)
            return rc

        if args.command == "resume":
            if args.no_deliverables and args.deliverable is not None:
                raise ValueError("--no-deliverables cannot be combined with --deliverable")
            base = dispatch_home(home)
            prev_dir = attempt_dir(base, args.task_id, args.from_attempt)
            prev_rec = reconcile_attempt(base, args.task_id, args.from_attempt)
            prev_state = prev_rec.get("state")
            if prev_rec.get("corrupt") or not isinstance(prev_state, dict):
                raise ValueError(f"Cannot resume unknown or corrupt task/attempt: {args.task_id}/{args.from_attempt}")
            prev_spec = load_verified_attempt_spec(base, args.task_id, args.from_attempt, prev_state)
            spec_dict = dict(prev_spec)
            # The runner resolves the effective flag from history. An older saved
            # false value is not a user request to clear a destructive ancestor.
            spec_dict.pop("destructive", None)
            spec_dict["attempt_id"] = args.new_attempt_id
            spec_dict["resume_from_attempt"] = args.from_attempt
            spec_dict["resume_thread_id"] = prev_state.get("thread_id") or ""
            spec_dict["extra_instruction"] = args.extra_instruction
            spec_dict["force_resume"] = bool(args.force_resume)
            if spec_dict.get("blind_review") and spec_dict.get("git_commit"):
                prev_manifest = read_json(prev_dir / "snapshot_manifest.json") or {}
                pinned_sha = prev_manifest.get("git_commit_resolved") or prev_state.get("git_commit_resolved")
                if isinstance(pinned_sha, str) and pinned_sha.strip():
                    spec_dict["git_commit"] = pinned_sha.strip()
            if args.no_deliverables:
                spec_dict["deliverables"] = []
                if args.acceptance is None:
                    spec_dict["acceptance"] = ""
            elif args.deliverable is not None:
                spec_dict["deliverables"] = list(args.deliverable)
            if args.acceptance is not None:
                spec_dict["acceptance"] = args.acceptance
            if args.timeout_s is not None:
                spec_dict["timeout_s"] = args.timeout_s
            spec = TaskSpec.from_dict(spec_dict)
            rc, _ = run_task(spec, home=home, emit_stdout=True)
            return rc

        if args.command == "steer":
            if not math.isfinite(args.timeout_s) or args.timeout_s <= 0:
                raise ValueError("--timeout-s must be a finite positive number")
            out = send_steer(
                task_id=args.task_id,
                attempt_id=args.attempt_id,
                op_id=args.op_id,
                message=args.message,
                thread_id=args.thread_id,
                turn_id=args.turn_id,
                home=home,
                timeout=args.timeout_s,
            )
            print(json.dumps(out, ensure_ascii=False))
            return 0 if out.get("ok") else 1

        if args.command == "cancel":
            out = send_cancel(
                task_id=args.task_id,
                attempt_id=args.attempt_id,
                op_id=args.op_id,
                reason=args.reason,
                home=home,
            )
            print(json.dumps(out, ensure_ascii=False))
            return 0 if out.get("ok") else 1

        if args.command == "status":
            out = get_status(
                task_id=args.task_id,
                attempt_id=args.attempt_id,
                in_flight_only=args.in_flight,
                owner=args.owner,
                project=args.project,
                recent_limit=args.recent_limit,
                home=home,
            )
            print(json.dumps(out, ensure_ascii=False))
            return 0

        if args.command == "recover":
            out = run_recover(owner=args.owner, project=args.project, recent_limit=args.recent_limit, home=home)
            print(json.dumps(out, ensure_ascii=False))
            return 0

        if args.command == "gc":
            if not math.isfinite(args.ttl_hours) or args.ttl_hours < 0:
                raise ValueError("--ttl-hours must be a finite non-negative number")
            out = run_gc(ttl_hours=args.ttl_hours, home=home)
            print(json.dumps(out, ensure_ascii=False))
            return 0
    except KeyboardInterrupt:
        return 13
    except (ValueError, OSError, RuntimeError) as exc:
        try:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        except OSError:
            pass
        return 2
    return 2


def run_cli_main(argv: Sequence[str] | None = None) -> int:
    rc = main(argv)
    try:
        sys.stdout.flush()
    except BrokenPipeError:
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
            os.close(devnull)
        except OSError:
            pass
    return rc


if __name__ == "__main__":
    raise SystemExit(run_cli_main())
