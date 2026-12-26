"""Offline gap-closure regression tests for Codex A1-A4, B2/D2 amnesia recovery, and F2 scale."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
FAKE_SERVER = REPO_ROOT / "tests" / "fake_codex_app_server.py"
DISPATCH_CLI = REPO_ROOT / "scripts" / "dispatch.py"


class DispatchGapClosureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ab_gap_")
        self.root = Path(self.tmp.name)
        self.home = self.root / "dispatch_home"
        self.ws = self.root / "ws"
        self.ws.mkdir(parents=True)
        self.auth = self.root / "fake_auth.json"
        self.auth.write_text('{"token":"fake"}', encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _base_env(self, extra: dict[str, str] | None = None, *, fake_bin: Path | None = None) -> dict[str, str]:
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["AI_BRIDGE_DISPATCH_HOME"] = str(self.home)
        env["AI_BRIDGE_CODEX_BIN"] = str(fake_bin or FAKE_SERVER)
        env["AI_BRIDGE_CODEX_AUTH"] = str(self.auth)
        env.pop("AI_BRIDGE_DISPATCH_APP_SERVER_CMD", None)
        if extra:
            env.update(extra)
        return env

    def _run_cli(self, args: list[str], extra: dict[str, str] | None = None, *, fake_bin: Path | None = None):
        return subprocess.run(
            [sys.executable, "-B", str(DISPATCH_CLI), "--home", str(self.home), *args],
            cwd=str(self.ws),
            env=self._base_env(extra, fake_bin=fake_bin),
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    def test_a1_dual_source_usage_reconciliation_matrix(self):
        """Reproduces all 8 Codex verify.py modes + rollout_ahead + stale_turn + counter_reset + camelCase."""
        raw = FAKE_SERVER.read_text(encoding="utf-8")
        a = raw.index('        write_rollout_line({\n            "type": "event_msg",\n            "payload": {\n                "type": "token_count"')
        b = raw.index("        _send({", a)
        patch_block = """
        mode = os.environ["TEST_MODE"]
        if mode == "failed":
            _send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "failed", "error": {"message": "test server failure"}}}})
            return
        if mode == "early_eof":
            os._exit(41)
        current = {"input_tokens": 1200, "cached_input_tokens": 900, "output_tokens": 80, "total_tokens": 1280}
        if mode != "baseline":
            current.update(input_tokens=1450, cached_input_tokens=1000, output_tokens=95, total_tokens=1545)
        if mode == "rollout_ahead":
            roll_hi = {"input_tokens": 1500, "cached_input_tokens": 1000, "output_tokens": 100, "total_tokens": 1600}
            mid_rpc = {"input_tokens": 1300, "cached_input_tokens": 950, "output_tokens": 90, "total_tokens": 1390}
            write_rollout_line({"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": roll_hi}}})
            _send({"jsonrpc": "2.0", "method": "thread/tokenUsage/updated", "params": {"threadId": tid, "turnId": turn_id, "tokenUsage": {"total": mid_rpc}}})
        elif mode == "stale_turn_rpc":
            write_rollout_line({"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": current}}})
            stale = {"input_tokens": 9000, "cached_input_tokens": 0, "output_tokens": 900, "total_tokens": 9900}
            _send({"jsonrpc": "2.0", "method": "thread/tokenUsage/updated", "params": {"threadId": tid, "turnId": "old-turn-999", "tokenUsage": {"total": stale}}})
        elif mode == "counter_reset":
            reset_u = {"input_tokens": 200, "cached_input_tokens": 50, "output_tokens": 65, "total_tokens": 265}
            write_rollout_line({"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": reset_u}}})
            _send({"jsonrpc": "2.0", "method": "thread/tokenUsage/updated", "params": {"threadId": tid, "turnId": turn_id, "tokenUsage": {"total": reset_u}}})
        elif mode == "camel_rpc_only":
            camel = {"inputTokens": 1450, "cachedInputTokens": 1000, "outputTokens": 95, "totalTokens": 1545}
            _send({"jsonrpc": "2.0", "method": "thread/tokenUsage/updated", "params": {"threadId": tid, "turnId": turn_id, "tokenUsage": {"total": camel}}})
        else:
            if mode not in ("rpc_only", "interrupted_rpc", "fresh_rpc", "partial"):
                write_rollout_line({"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": current}}})
            if mode == "partial":
                mid = dict(current, input_tokens=1300, output_tokens=90, total_tokens=1390)
                write_rollout_line({"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": mid}}})
            if mode != "baseline":
                _send({"jsonrpc": "2.0", "method": "thread/tokenUsage/updated", "params": {"threadId": tid, "turnId": turn_id, "tokenUsage": {"total": current}}})
            if mode == "interrupted_rpc":
                _send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "interrupted"}}})
                return
"""
        patched_fake = self.root / "fake_a1.py"
        patched_fake.write_text(raw[:a] + patch_block + raw[b:], encoding="utf-8")

        cases = [
            ("baseline", True, 1280, False),
            ("normal", False, 265, False),
            ("rpc_only", False, 265, False),
            ("interrupted_rpc", False, 265, False),
            ("failed", False, None, True),
            ("early_eof", False, None, True),
            ("partial", False, 265, False),
            ("fresh_rpc", True, 1545, False),
            ("rollout_ahead", False, 320, False),
            ("stale_turn_rpc", False, 265, False),
            ("counter_reset", False, 265, True),
            ("camel_rpc_only", False, 265, False),
        ]
        for idx, (mode, is_fresh, expected_total, expected_incomplete) in enumerate(cases):
            aid = f"a{idx:02d}"
            if is_fresh:
                args = [
                    "run", "--task-id", "mock-audit", "--attempt-id", aid,
                    "--project", "sample", "--owner", "mock", "--goal", "check",
                    "--cwd", str(self.ws), "--reuse-thread", "--timeout-s", "8",
                ]
            else:
                args = ["resume", "--task-id", "mock-audit", "--from-attempt", "a00", "--new-attempt-id", aid]
            proc = self._run_cli(args, {"TEST_MODE": mode}, fake_bin=patched_fake)
            res_path = self.home / "tasks" / "mock-audit" / "attempts" / aid / "result.json"
            self.assertTrue(res_path.is_file(), f"mode={mode} missing result.json: {proc.stdout} {proc.stderr}")
            out = json.loads(res_path.read_text(encoding="utf-8"))
            got_total = out["usage"]["total_tokens"] if isinstance(out.get("usage"), dict) else None
            self.assertEqual(got_total, expected_total, f"mode={mode}: got={got_total} expected={expected_total} out={out}")
            self.assertEqual(out.get("usage_incomplete"), expected_incomplete, f"mode={mode}: usage_incomplete={out.get('usage_incomplete')}")

    def test_a2_all_exits_capped_at_4kib_and_amnesia_discovery_finds_completed_tasks(self):
        """Reproduces Codex check_offline.py: running duplicate has result_exists=False/result_path=None,
        completed duplicate with 4000-char summary stays <= 4096 B, and amnesia status/recover sees PASS & FAIL."""
        sentinel = self.root / "starts.log"
        raw = FAKE_SERVER.read_text(encoding="utf-8")
        mark = "from pathlib import Path"
        instrumented = self.root / "fake_a2.py"
        instrumented.write_text(
            raw.replace(mark, mark + f"\nwith Path({str(sentinel)!r}).open('a') as _f: _f.write('start\\n')", 1),
            encoding="utf-8",
        )

        for idx, (verdict, is_long) in enumerate([("PASS", "0"), ("FAIL", "1")]):
            tid = f"lost{idx}"
            args = [
                "run", "--task-id", tid, "--attempt-id", "a01",
                "--project", "check", "--owner", "lead",
                "--cwd", str(self.ws), "--goal", "offline test", "--timeout-s", "8",
            ]
            env = self._base_env(
                {"FAKE_WORK_S": "0.6", "FAKE_VERDICT": verdict, "FAKE_LONG_SUMMARY": is_long},
                fake_bin=instrumented,
            )
            before = len(sentinel.read_text().splitlines()) if sentinel.exists() else 0
            proc = subprocess.Popen(
                [sys.executable, "-B", str(DISPATCH_CLI), "--home", str(self.home), *args],
                cwd=str(self.ws), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            assert proc.stdout is not None and proc.stderr is not None
            try:
                started = json.loads(proc.stdout.readline())
                self.assertEqual(started["event"], "started")
                # Duplicate while running
                busy_p = self._run_cli(args, {"FAKE_VERDICT": verdict, "FAKE_LONG_SUMMARY": is_long}, fake_bin=instrumented)
                self.assertEqual(busy_p.returncode, 20)
                busy_line = busy_p.stdout.strip().splitlines()[-1]
                self.assertLessEqual(len(busy_line.encode("utf-8")), 4096)
                busy_obj = json.loads(busy_line)
                self.assertFalse(busy_obj["result_exists"])
                self.assertIsNone(busy_obj["result_path"])

                rest_out, err_out = proc.communicate(timeout=15)
                self.assertEqual(proc.returncode, 0, f"{rest_out} {err_out}")
            finally:
                proc.stdout.close()
                proc.stderr.close()

            # Duplicate after completion (even with 4000-char summary!) must stay <= 4096 B
            dup_p = self._run_cli(args, {"FAKE_VERDICT": verdict, "FAKE_LONG_SUMMARY": is_long}, fake_bin=instrumented)
            self.assertEqual(dup_p.returncode, 20)
            dup_line = dup_p.stdout.strip().splitlines()[-1]
            self.assertLessEqual(len(dup_line.encode("utf-8")), 4096, f"duplicate receipt exceeded 4 KiB: {len(dup_line.encode('utf-8'))} B")
            dup_obj = json.loads(dup_line)
            self.assertTrue(dup_obj["duplicate_prevented"])
            self.assertTrue(dup_obj["result_exists"])
            self.assertIsNotNone(dup_obj["result_path"])
            after = len(sentinel.read_text().splitlines())
            self.assertEqual(after - before, 1)

        # Amnesia test: forget ALL task_ids, query unscoped status & recover by project/owner ONLY!
        st_p = self._run_cli(["status", "--project", "check", "--owner", "lead"])
        self.assertEqual(st_p.returncode, 0)
        st_obj = json.loads(st_p.stdout.strip())
        self.assertEqual(st_obj["terminal_count"], 2)
        self.assertFalse(st_obj["terminal_truncated"])
        found = {(item["task_id"], item["worker_verdict"]) for item in st_obj["recent_terminal"]}
        self.assertEqual(found, {("lost0", "PASS"), ("lost1", "FAIL")})
        for item in st_obj["recent_terminal"]:
            self.assertTrue(item["result_exists"])
            self.assertTrue(Path(item["result_path"]).is_file())

        # Verify --recent-limit truncation works cleanly
        st_lim = json.loads(self._run_cli(["status", "--project", "check", "--recent-limit", "1"]).stdout.strip())
        self.assertEqual(len(st_lim["recent_terminal"]), 1)
        self.assertEqual(st_lim["terminal_count"], 2)
        self.assertTrue(st_lim["terminal_truncated"])

        # Verify deliverable_conflict with 100 overlapping paths stays <= 4096 B
        from ai_bridge.dispatch import runner
        huge_conflict = runner._cap_control_payload({
            "event": "conflict",
            "deliverable_conflict": True,
            "task_id": "t-c",
            "attempt_id": "a01",
            "conflicting_paths": [f"/tmp/very/long/path/number_{i:04d}/deliverable.md" for i in range(150)],
            "error": "Concurrent active attempt claims: " + ", ".join(f"/tmp/p/{i}" for i in range(300)),
        })
        self.assertLessEqual(len(json.dumps(huge_conflict, ensure_ascii=False).encode("utf-8")), 4096)
        self.assertEqual(huge_conflict["conflicting_paths_count"], 150)

    def test_a3_server_faults_duplicate_completed_wrong_turn_and_rate_limit(self):
        """A3: duplicate turn/completed produces single terminal write; wrong turnId ignored; rate-limit fails cleanly."""
        raw = FAKE_SERVER.read_text(encoding="utf-8")
        marker = '        _send({\n            "jsonrpc": "2.0",\n            "method": "turn/completed",'
        idx = raw.index(marker)
        extra_block = """
        fault = os.environ.get("FAKE_A3_FAULT", "")
        if fault == "wrong_turn_then_dup_done":
            _send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": tid, "turn": {"id": "wrong-turn-id", "status": "failed", "error": {"message": "ignore me"}}}})
            _send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}})
            _send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}})
            return
        if fault == "rate_limit":
            _send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "failed", "error": {"code": 429, "message": "rate limit exceeded"}}}})
            return
        if fault == "empty_final":
            _send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}})
            return
"""
        fake_a3 = self.root / "fake_a3.py"
        # Insert empty_final before item/completed if needed; simpler: wrap around turn/completed
        patched = raw[:idx] + extra_block + raw[idx:]
        fake_a3.write_text(patched, encoding="utf-8")

        p1 = self._run_cli(
            ["run", "--task-id", "a3-dup", "--attempt-id", "a01", "--project", "p", "--owner", "sl", "--cwd", str(self.ws), "--goal", "dup done", "--timeout-s", "8"],
            {"FAKE_A3_FAULT": "wrong_turn_then_dup_done"},
            fake_bin=fake_a3,
        )
        self.assertEqual(p1.returncode, 0, p1.stderr)
        lines = [json.loads(ln) for ln in p1.stdout.strip().splitlines()]
        finished_events = [x for x in lines if x.get("event") == "finished"]
        self.assertEqual(len(finished_events), 1)
        self.assertEqual(finished_events[0]["status"], "completed")
        self.assertEqual(finished_events[0]["worker_verdict"], "PASS")

        p2 = self._run_cli(
            ["run", "--task-id", "a3-429", "--attempt-id", "a01", "--project", "p", "--owner", "sl", "--cwd", str(self.ws), "--goal", "rate limit", "--timeout-s", "8"],
            {"FAKE_A3_FAULT": "rate_limit"},
            fake_bin=fake_a3,
        )
        self.assertEqual(p2.returncode, 11)
        fin2 = json.loads(p2.stdout.strip().splitlines()[-1])
        self.assertEqual(fin2["status"], "failed")
        self.assertEqual(fin2["worker_verdict"], "INCOMPLETE")
        self.assertIn("429", str(fin2["error"]))

    def test_a4_gc_failure_not_reported_cleaned_and_relocation_failure_blocks_resume(self):
        """A4: rmtree PermissionError reports failed_cleanups (not cleaned); relocation error blocks resume & leaves parent untouched."""
        from ai_bridge.dispatch import protocol, runner, store

        # 1. GC failure honesty
        adir = store.attempt_dir(self.home, "t-gc-fail", "a01")
        (adir / "codex_home").mkdir(parents=True)
        (adir / "codex_home" / "keep.txt").write_text("x", encoding="utf-8")
        store.atomic_write_json(adir / "state.json", {
            "schema_version": protocol.SCHEMA_VERSION,
            "task_id": "t-gc-fail",
            "attempt_id": "a01",
            "project": "p",
            "owner": "sl",
            "status": "completed",
            "reuse_thread": False,
            "resumable": True,
            "last_activity_at": "2020-01-01T00:00:00.000Z",
        })
        with patch.object(store.shutil, "rmtree", side_effect=PermissionError("denied")):
            gc_out = store.gc_codex_homes(self.home, ttl_hours=0.0)
        self.assertEqual(gc_out["cleaned_count"], 0)
        self.assertEqual(gc_out["failed_cleanup_count"], 1)
        self.assertEqual(gc_out["failed_cleanups"][0]["task_id"], "t-gc-fail")
        self.assertTrue((adir / "codex_home").exists())

        # 2. Failed SQLite relocation blocks resume and leaves parent rollout untouched
        p1 = self._run_cli([
            "run", "--task-id", "t-reloc-fail", "--attempt-id", "a01",
            "--project", "p", "--owner", "sl", "--cwd", str(self.ws),
            "--goal", "base", "--reuse-thread", "--timeout-s", "8",
        ])
        self.assertEqual(p1.returncode, 0, p1.stderr)
        a01_dir = store.attempt_dir(self.home, "t-reloc-fail", "a01")
        rollouts = list((a01_dir / "codex_home").rglob("*.jsonl"))
        self.assertTrue(rollouts)
        before_sha = hashlib.sha256(rollouts[0].read_bytes()).hexdigest()
        # Plant a corrupt SQLite file in a01/codex_home so relocation fails
        (a01_dir / "codex_home" / "broken.sqlite").write_bytes(b"NOT_A_SQLITE_DB_HEADER")
        p2 = self._run_cli(["resume", "--task-id", "t-reloc-fail", "--from-attempt", "a01", "--new-attempt-id", "a02"])
        self.assertNotEqual(p2.returncode, 0)
        self.assertFalse(store.attempt_dir(self.home, "t-reloc-fail", "a02").exists())
        self.assertEqual(hashlib.sha256(rollouts[0].read_bytes()).hexdigest(), before_sha)

    def test_f2_scale_100_attempts_latency_and_bounded_output(self):
        """F2: 100 attempts under one dispatch_home keep targeted status, unscoped status, and gc fast and bounded."""
        from ai_bridge.dispatch import control, protocol, store

        for i in range(100):
            tid = f"scale-task-{i:03d}"
            adir = store.attempt_dir(self.home, tid, "a01")
            (adir / "codex_home").mkdir(parents=True)
            (adir / "artifacts").mkdir(parents=True)
            (adir / "artifacts" / "out.md").write_text(f"artifact {i}\n", encoding="utf-8")
            res_obj = {
                "schema_version": protocol.SCHEMA_VERSION,
                "task_id": tid,
                "attempt_id": "a01",
                "project": "scale-proj",
                "owner": "sl",
                "status": "completed",
                "worker_verdict": "PASS",
                "summary": f"done {i}",
                "result_path": str(adir / "result.json"),
            }
            store.atomic_write_json(adir / "result.json", res_obj)
            store.atomic_write_json(adir / "state.json", {
                "schema_version": protocol.SCHEMA_VERSION,
                "task_id": tid,
                "attempt_id": "a01",
                "project": "scale-proj",
                "owner": "sl",
                "status": "completed",
                "worker_verdict": "PASS",
                "reuse_thread": False,
                "resumable": False,
                "finished_at": f"2026-12-20T00:{i // 60:02d}:{i % 60:02d}.000Z",
                "last_activity_at": "2020-01-01T00:00:00.000Z",
                "result_exists": True,
                "result_path": str(adir / "result.json"),
            })

        t0 = time.monotonic()
        st = control.get_status(project="scale-proj", recent_limit=20, home=self.home)
        dt_status = time.monotonic() - t0
        self.assertEqual(st["terminal_count"], 100)
        self.assertEqual(len(st["recent_terminal"]), 20)
        self.assertTrue(st["terminal_truncated"])
        self.assertEqual(st["recent_terminal"][0]["task_id"], "scale-task-099")
        self.assertLess(dt_status, 5.0)

        t1 = time.monotonic()
        gc_res = control.run_gc(ttl_hours=0.0, home=self.home)
        dt_gc = time.monotonic() - t1
        self.assertEqual(gc_res["cleaned_count"], 100)
        self.assertEqual(gc_res["failed_cleanup_count"], 0)
        self.assertLess(dt_gc, 5.0)
        # Artifacts and results remain intact after gc
        self.assertTrue((store.attempt_dir(self.home, "scale-task-050", "a01") / "result.json").is_file())
        self.assertTrue((store.attempt_dir(self.home, "scale-task-050", "a01") / "artifacts" / "out.md").is_file())

    def test_round4_p1_regressions_non_dict_json_symlink_scrub_and_rollout_hardening(self):
        """Regression suite for all 5 Round 4 P1 findings + empirical rollout_audit false positive."""
        from ai_bridge.dispatch import env as disp_env, protocol, runner, store

        # P1-4: read_json rejects non-dict JSON and recover_all marks corrupt result.json as result_exists=False
        bad_adir = store.attempt_dir(self.home, "t-bad-json", "a01")
        bad_adir.mkdir(parents=True)
        (bad_adir / "state.json").write_text("[1, 2, 3]\n", encoding="utf-8")
        self.assertIsNone(store.read_json(bad_adir / "state.json"))
        # recover_all must NOT crash on non-dict state.json in another attempt
        good_adir = store.attempt_dir(self.home, "t-corrupt-res", "a01")
        good_adir.mkdir(parents=True)
        store.atomic_write_json(good_adir / "state.json", {
            "schema_version": protocol.SCHEMA_VERSION,
            "task_id": "t-corrupt-res",
            "attempt_id": "a01",
            "project": "p-r4",
            "owner": "sl",
            "status": "completed",
            "worker_verdict": "PASS",
            "started_at": protocol.utc_now(),
        })
        (good_adir / "result.json").write_text("", encoding="utf-8")  # 0-byte corrupt result.json
        rec_out = store.recover_all(self.home, project="p-r4")
        self.assertEqual(rec_out["terminal_count"], 1)
        self.assertFalse(rec_out["recent_terminal"][0]["result_exists"])
        self.assertIsNone(rec_out["recent_terminal"][0]["result_path"])

        # P1-5: scrub_auth MUST NOT follow symlinked codex_home; gc unlinks symlink without touching target auth.json
        real_target_dir = self.root / "real_codex_dir"
        real_target_dir.mkdir()
        real_auth = real_target_dir / "auth.json"
        real_auth.write_text('{"real":"keep_me"}', encoding="utf-8")
        sym_adir = store.attempt_dir(self.home, "t-sym-ch", "a01")
        sym_adir.mkdir(parents=True)
        (sym_adir / "codex_home").symlink_to(real_target_dir)
        store.atomic_write_json(sym_adir / "state.json", {
            "schema_version": protocol.SCHEMA_VERSION,
            "task_id": "t-sym-ch",
            "attempt_id": "a01",
            "project": "p-r4",
            "owner": "sl",
            "status": "completed",
            "reuse_thread": False,
            "last_activity_at": "2020-01-01T00:00:00.000Z",
        })
        scrub_res = disp_env.scrub_auth(sym_adir / "codex_home")
        self.assertFalse(scrub_res["auth_scrubbed"])
        self.assertTrue(real_auth.is_file())
        gc_res = store.gc_codex_homes(self.home, ttl_hours=0.0)
        self.assertTrue(real_auth.is_file(), "gc deleted real target auth.json through symlinked codex_home!")
        self.assertFalse((sym_adir / "codex_home").is_symlink())
        self.assertGreaterEqual(gc_res["cleaned_count"], 1)

        # P1-2 + Empirical false positive: non-dict JSONL lines, metadata-only token_count, new rollout file, and goal literal tokens
        ch = self.root / "rollout_hardening_ch"
        (ch / "sessions").mkdir(parents=True)
        rl = ch / "sessions" / "rollout-tid-h.jsonl"
        rl.write_text(
            "\n".join([
                "null",
                "[1,2,3]",
                json.dumps({"type": "event_msg", "payload": "not-a-dict"}),
                json.dumps({"type": "session_meta", "payload": {"id": "tid-h", "multi_agent_version": "disabled"}}),
                json.dumps({
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "[MANDATORY SAFETY & RESEARCH INTEGRITY RULES]\n[TASK GOAL]\nInclude literal [AI-BRIDGE-RECALL] and MEMORY.md in report.md."}],
                    },
                }),
                json.dumps({
                    "type": "event_msg",
                    "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 500, "output_tokens": 50, "total_tokens": 550}}},
                }),
                json.dumps({
                    "type": "event_msg",
                    "payload": {"type": "token_count", "info": {"total_token_usage": None, "rate_limits": {}}},
                }),
            ]) + "\n",
            encoding="utf-8",
        )
        aud = disp_env.rollout_audit(ch, "tid-h", since_byte_offset=999999, expected_rollout_file="sessions/old-file.jsonl")
        self.assertTrue(aud["found"])
        self.assertEqual(aud["since_byte_offset"], 0)
        self.assertEqual(aud["last_attempt_token_count"]["total_token_usage"]["total_tokens"], 550)
        self.assertFalse(aud["ai_bridge_hook_recall_injected"])
        self.assertFalse(aud["memories_v2_injected"])

        # P1-3: _cap_control_payload handles partial/corrupt raw_result without KeyError and preserves truncation metadata in single pass
        partial_dup = runner._cap_control_payload(
            {"event": "duplicate", "duplicate_prevented": True, "task_id": "t", "attempt_id": "a01", "result": None},
            raw_result={"broken": "missing_required_keys"},
        )
        self.assertIsNone(partial_dup["result"])
        self.assertLessEqual(len(json.dumps(partial_dup, ensure_ascii=False).encode("utf-8")), 4096)

        big_raw = {
            "task_id": "t-big",
            "attempt_id": "a01",
            "owner": "sl",
            "status": "completed",
            "worker_verdict": "INCOMPLETE",
            "summary": "S" * 3000,
            "result_path": "/tmp/result.json",
            "missing_deliverables": [f"m_{i:03d}.md" for i in range(300)],
            "evidence": [],
            "steers_received": [],
        }
        capped_dup = runner._cap_control_payload(
            {"event": "duplicate", "duplicate_prevented": True, "task_id": "t-big", "attempt_id": "a01", "state_path": "/tmp/s.json", "result_exists": True, "result_path": "/tmp/result.json", "result": None},
            raw_result=big_raw,
        )
        self.assertLessEqual(len(json.dumps(capped_dup, ensure_ascii=False).encode("utf-8")), 4096)
        self.assertIsInstance(capped_dup["result"], dict)
        self.assertEqual(capped_dup["result"].get("missing_deliverables_count"), 300)

        # P1-1: resume baseline pulls from prev result.json when a01 rollout had no token_count (rpc-only a01)
        prev_res_dir = store.attempt_dir(self.home, "t-p1-1", "a01")
        prev_res_dir.mkdir(parents=True)
        store.atomic_write_json(prev_res_dir / "result.json", {
            "schema_version": protocol.SCHEMA_VERSION,
            "task_id": "t-p1-1",
            "attempt_id": "a01",
            "status": "completed",
            "worker_verdict": "PASS",
            "usage": {"input_tokens": 1200, "cached_input_tokens": 900, "output_tokens": 80, "total_tokens": 1280},
            "thread_cumulative_usage": None,
        })
        # Verify _extract_usage + _subtract_usage computes 265 when a02 reports cumulative 1545
        a02_audit = {"found": True, "is_resume": True, "since_byte_offset": 100, "last_attempt_token_count": None, "expected_turn_id": "turn-2", "baseline_total_tokens": 1280}
        a02_notifs = [{"msg": {"method": "thread/tokenUsage/updated", "params": {"threadId": "tid-1", "turnId": "turn-2", "tokenUsage": {"total": {"input_tokens": 1450, "cached_input_tokens": 1000, "output_tokens": 95, "total_tokens": 1545}}}}}]
        cum = runner._extract_usage(a02_audit, a02_notifs, "tid-1")
        self.assertEqual(runner._subtract_usage(cum, {"input_tokens": 1200, "cached_input_tokens": 900, "output_tokens": 80, "total_tokens": 1280})["total_tokens"], 265)

    def test_round5_p1_regressions_socket_unlink_ttl_and_idempotent_reconcile(self):
        """Regression suite for all 5 Round 5 P1 findings."""
        from ai_bridge.dispatch import control, protocol, runner, store

        # P1-1: reconcile_attempt MUST NEVER unlink arbitrary file in state["control_socket"] or crash on non-str control_socket
        victim = self.root / "victim_do_not_delete.txt"
        victim.write_text("KEEP_ME", encoding="utf-8")
        for tid, bad_sock in (("t-sock-victim", str(victim)), ("t-sock-int", 12345)):
            adir = store.attempt_dir(self.home, tid, "a01")
            adir.mkdir(parents=True)
            store.atomic_write_json(adir / "state.json", {
                "schema_version": protocol.SCHEMA_VERSION,
                "task_id": tid,
                "attempt_id": "a01",
                "project": "p-r5",
                "owner": "sl",
                "status": "running",
                "pid": 99999991,
                "pid_starttime": 1,
                "control_socket": bad_sock,
                "started_at": protocol.utc_now(),
            })
            rec = store.reconcile_attempt(self.home, tid, "a01")
            self.assertTrue(rec["reconciled"])
        self.assertTrue(victim.is_file(), "reconcile_attempt unlinked arbitrary file via state['control_socket']!")

        # P1-2: build_receipt & _cap_control_payload tolerate non-string summary without AttributeError
        weird = {
            "task_id": "t-int-sum",
            "attempt_id": "a01",
            "status": "completed",
            "worker_verdict": "PASS",
            "summary": 12345,
            "evidence": "not-a-list",
            "result_path": "/tmp/result.json",
        }
        dup = runner._cap_control_payload(
            {"event": "duplicate", "duplicate_prevented": True, "task_id": "t-int-sum", "attempt_id": "a01", "result": None},
            raw_result=weird,
        )
        self.assertLessEqual(len(json.dumps(dup, ensure_ascii=False).encode("utf-8")), 4096)
        self.assertIsInstance(dup["result"], dict)
        self.assertEqual(dup["result"]["summary"], "")

        # P1-3: gc_codex_homes / run_gc reject negative/NaN/inf/bool ttl_hours at library boundary
        for bad_ttl in (-1.0, float("-inf"), float("inf"), float("nan"), True):
            with self.assertRaises(ValueError):
                store.gc_codex_homes(self.home, ttl_hours=bad_ttl)
            with self.assertRaises(ValueError):
                control.run_gc(ttl_hours=bad_ttl, home=self.home)

        # P1-4: dispatch resume rejects non-dict task.json["spec"] cleanly with rc=2 (no TypeError traceback)
        tdir_bad = store.task_dir(self.home, "t-bad-spec")
        adir_bad = store.attempt_dir(self.home, "t-bad-spec", "a01")
        adir_bad.mkdir(parents=True)
        store.atomic_write_json(tdir_bad / "task.json", {"task_id": "t-bad-spec", "spec": 12345})
        store.atomic_write_json(adir_bad / "state.json", {
            "schema_version": protocol.SCHEMA_VERSION,
            "task_id": "t-bad-spec",
            "attempt_id": "a01",
            "project": "p-r5",
            "owner": "sl",
            "status": "interrupted_unverified",
            "thread_id": "tid-x",
        })
        p_res = self._run_cli(["resume", "--task-id", "t-bad-spec", "--from-attempt", "a01", "--new-attempt-id", "a02"])
        self.assertEqual(p_res.returncode, 2)
        self.assertIn("ok", p_res.stderr)

        # P1-5: reconcile_attempt & recover_all are strictly idempotent on partial {} result.json
        adir_part = store.attempt_dir(self.home, "t-part-res", "a01")
        adir_part.mkdir(parents=True)
        store.atomic_write_json(adir_part / "state.json", {
            "schema_version": protocol.SCHEMA_VERSION,
            "task_id": "t-part-res",
            "attempt_id": "a01",
            "project": "p-r5-idem",
            "owner": "sl",
            "status": "running",
            "pid": 99999992,
            "pid_starttime": 1,
            "started_at": protocol.utc_now(),
        })
        (adir_part / "result.json").write_text("{}", encoding="utf-8")
        r1 = store.recover_all(self.home, project="p-r5-idem")
        r2 = store.recover_all(self.home, project="p-r5-idem")
        self.assertEqual(r1["interrupted_count"], 1)
        self.assertEqual(r2["interrupted_count"], 1)
        self.assertFalse(r1["interrupted_unverified"][0]["result_exists"])
        self.assertIsNone(r1["interrupted_unverified"][0]["result_path"])
        self.assertFalse(r2["interrupted_unverified"][0]["result_exists"])
        self.assertIsNone(r2["interrupted_unverified"][0]["result_path"])
        st_detail = control.get_status(task_id="t-part-res", attempt_id="a01", home=self.home)
        self.assertFalse(st_detail["state"]["result_exists"])
        self.assertIsNone(st_detail["state"]["result_path"])
        self.assertIsNone(st_detail["result"])


if __name__ == "__main__":
    unittest.main()
