#!/usr/bin/env python3
"""Deterministic fake Codex stdio App Server for CI-safe offline & fault-injection Dispatch tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import uuid


def _send(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _checkpoint(phase: str) -> None:
    if gate := os.environ.get("FAKE_TURN_GATE"):
        marker = Path(gate) / phase
        marker.touch()
        deadline = time.monotonic() + 15
        release = marker.with_suffix(".release")
        while not release.exists():
            if time.monotonic() >= deadline:
                os._exit(43)
            time.sleep(0.01)


def main() -> int:
    codex_home = Path(os.environ["CODEX_HOME"])
    sessions_dir = codex_home / "sessions" / "2026" / "12" / "21"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    lock = threading.Lock()
    state = {
        "thread_id": None,
        "turn_id": None,
        "cwd": os.getcwd(),
        "sandbox": "read-only",
        "approval": "never",
        "resumed": False,
        "steers": [],
        "interrupted": False,
        "done": False,
        "rollout": None,
    }
    child_procs: list[subprocess.Popen] = []

    def write_rollout_line(obj: dict) -> None:
        rp = state["rollout"]
        if rp is None:
            return
        with rp.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
            fh.flush()

    def finish_turn(tid: str, turn_id: str, prompt: str) -> None:
        work_s = float(os.environ.get("FAKE_WORK_S", "0.05"))
        # Optional simulated auth symlink replacement (to test safe scrub without touching real auth)
        if os.environ.get("FAKE_REPLACE_AUTH") == "1":
            auth_p = codex_home / "auth.json"
            tmp = codex_home / ".tmp_auth"
            tmp.write_text('{"replaced":true}', encoding="utf-8")
            os.replace(tmp, auth_p)

        # Optional child + setsid grandchild spawn for process-tree cleanup test
        if os.environ.get("FAKE_SPAWN_TREE") == "1":
            pid_file = Path(os.environ["FAKE_PID_FILE"])
            p_direct = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            p_setsid = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                start_new_session=True,
            )
            child_procs.extend([p_direct, p_setsid])
            pid_file.write_text(json.dumps({"direct": p_direct.pid, "setsid": p_setsid.pid}), encoding="utf-8")

        # Optional approval / interactive user-input request mode
        if os.environ.get("FAKE_APPROVAL") == "1" or os.environ.get("FAKE_USER_INPUT_REQ") == "1":
            method = "item/tool/requestUserInput" if os.environ.get("FAKE_USER_INPUT_REQ") == "1" else "item/commandExecution/requestApproval"
            _send({
                "jsonrpc": "2.0",
                "id": 9001,
                "method": method,
                "params": {"threadId": tid, "turnId": turn_id, "command": "rm -rf /tmp/fake"},
            })
            time.sleep(0.5)
            return

        # Optional crash-mid-turn leaving torn rollout line
        if os.environ.get("FAKE_CRASH_TORN") == "1" and not state["resumed"]:
            if marker := os.environ.get("FAKE_STEP1_FILE"):
                Path(marker).write_text("STEP1_OK\n", encoding="utf-8")
            with state["rollout"].open("ab") as fh:
                fh.write(b'{"type":"event_msg","payload":{"truncated":true')
                fh.flush()
            time.sleep(max(work_s, 10.0))
            return

        if os.environ.get("FAKE_CRASH_EOF") == "1":
            os._exit(42)

        # Sleep in small increments so turn/interrupt wakes quickly
        deadline = time.monotonic() + work_s
        while time.monotonic() < deadline:
            with lock:
                if state["interrupted"]:
                    break
            time.sleep(0.02)

        with lock:
            if state["interrupted"]:
                _send({
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {"threadId": tid, "turn": {"id": turn_id, "status": "interrupted"}},
                })
                state["done"] = True
                return
            steers = list(state["steers"])

        _checkpoint("ready")
        if silent := os.environ.get("FAKE_UNREPORTED_WRITE"):
            Path(silent).write_text('{"written_by":"other"}\n', encoding="utf-8")
        # Optional write deliverable file
        if deliv := os.environ.get("FAKE_WRITE_DELIVERABLE"):
            dp = Path(deliv)
            dp.parent.mkdir(parents=True, exist_ok=True)
            if os.environ.get("FAKE_LONG_REPORT") == "1":
                body = "# Long Report\n" + ("evidence-line-0123456789abcdef\n" * 2400)
            else:
                body = json.dumps({
                    "resumed": state["resumed"],
                    "sandbox": state["sandbox"],
                    "steers": steers,
                    "prompt_has_resume": "[RECOVERY / RESUME CONTEXT]" in prompt,
                }, ensure_ascii=False)
            dp.write_text(body, encoding="utf-8")

        _checkpoint("written")
        verdict = os.environ.get("FAKE_VERDICT", "PASS")
        if os.environ.get("FAKE_MALFORMED_OUTPUT") == "1":
            final_text = "NOT VALID JSON AT ALL"
        else:
            summary = f"Fake completed (resumed={state['resumed']}, sandbox={state['sandbox']}, steers={len(steers)})"
            if steers:
                summary += " | steers=" + "; ".join(steers)
            if os.environ.get("FAKE_LONG_SUMMARY") == "1":
                summary = "S" * 4000
            extra_ev = [os.environ["FAKE_EXTRA_EVIDENCE"]] if os.environ.get("FAKE_EXTRA_EVIDENCE") else []
            ev_list = ([os.environ["FAKE_WRITE_DELIVERABLE"]] if os.environ.get("FAKE_WRITE_DELIVERABLE") else []) + extra_ev
            final_text = json.dumps({
                "worker_verdict": verdict,
                "summary": summary,
                "evidence": ev_list,
                "key_findings": [f"verdict={verdict}", f"steers={len(steers)}"],
            }, ensure_ascii=False)

        write_rollout_line({
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": 1200,
                        "cached_input_tokens": 900,
                        "output_tokens": 80,
                        "total_tokens": 1280,
                    }
                },
            },
        })
        _send({
            "jsonrpc": "2.0",
            "method": "item/completed",
            "params": {
                "threadId": tid,
                "turnId": turn_id,
                "item": {"type": "agentMessage", "text": final_text},
            },
        })
        _send({
            "jsonrpc": "2.0",
            "method": "turn/completed",
            "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}},
        })
        with lock:
            state["done"] = True

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        method = msg.get("method")
        rid = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            _send({"jsonrpc": "2.0", "id": rid, "result": {"serverInfo": {"name": "fake-codex", "version": "0.179.0"}}})
        elif method == "initialized":
            continue
        elif method == "thread/start":
            tid = f"fake-tid-{uuid.uuid4().hex[:10]}"
            rp = sessions_dir / f"rollout-{tid}.jsonl"
            with lock:
                state["thread_id"] = tid
                state["cwd"] = params.get("cwd", os.getcwd())
                state["sandbox"] = params.get("sandbox", "read-only")
                state["approval"] = params.get("approvalPolicy", "never")
                state["rollout"] = rp
                state["resumed"] = False
            write_rollout_line({
                "type": "session_meta",
                "payload": {"id": tid, "multi_agent_version": "disabled", "cwd": state["cwd"]},
            })
            _send({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": tid}}})
        elif method == "thread/resume":
            tid = params.get("threadId")
            matches = sorted(codex_home.rglob(f"*{tid}*.jsonl"))
            if not matches:
                _send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "rollout not found"}})
                continue
            # Validate rollout JSONL integrity (every line must be valid JSON)
            try:
                for ln in matches[-1].read_text(encoding="utf-8").splitlines():
                    if ln.strip():
                        json.loads(ln)
            except Exception as exc:
                _send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32001, "message": f"corrupt rollout: {exc}"}})
                continue
            with lock:
                state["thread_id"] = tid
                state["cwd"] = params.get("cwd", os.getcwd())
                state["sandbox"] = params.get("sandbox", "read-only")
                state["approval"] = params.get("approvalPolicy", "never")
                state["rollout"] = matches[-1]
                state["resumed"] = True
            _send({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": tid}}})
        elif method == "turn/start":
            delay = float(os.environ.get("FAKE_DELAY_TURN_START_S", "0"))
            if delay > 0:
                time.sleep(delay)
            tid = params.get("threadId")
            turn_id = f"fake-turn-{uuid.uuid4().hex[:8]}"
            prompt = "\n".join(i.get("text", "") for i in params.get("input", []) if isinstance(i, dict))
            with lock:
                state["turn_id"] = turn_id
                state["steers"] = []
                state["interrupted"] = False
                state["done"] = False
            _send({"jsonrpc": "2.0", "id": rid, "result": {"turn": {"id": turn_id}}})
            threading.Thread(target=finish_turn, args=(tid, turn_id, prompt), daemon=True).start()
        elif method == "turn/steer":
            with lock:
                if state["done"]:
                    _send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32002, "message": "turn already completed"}})
                elif params.get("expectedTurnId") != state["turn_id"] or params.get("threadId") != state["thread_id"]:
                    _send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32003, "message": "turn mismatch"}})
                else:
                    txt = "\n".join(i.get("text", "") for i in params.get("input", []) if isinstance(i, dict))
                    state["steers"].append(txt)
                    _send({"jsonrpc": "2.0", "id": rid, "result": {"accepted": True}})
        elif method == "turn/interrupt":
            with lock:
                state["interrupted"] = True
            _send({"jsonrpc": "2.0", "id": rid, "result": {"ok": True}})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
