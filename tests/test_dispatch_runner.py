"""Offline tests for Dispatch steer state machine, status vs worker_verdict, deliverables, and --in-flight guard."""
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from unittest.mock import patch

from ai_bridge.dispatch import protocol, runner

FAKE_BIN = str(Path(__file__).resolve().with_name("fake_codex_app_server.py"))
DISPATCH_SCRIPT = str(Path(__file__).resolve().parents[1] / "scripts" / "dispatch.py")


class DispatchRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "dispatch_home"
        self.ws = self.root / "ws"
        self.ws.mkdir(parents=True, exist_ok=True)
        self.auth = self.root / "real_auth.json"
        self.auth.write_text('{"token":"t"}\n', encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        e = os.environ.copy()
        e["AI_BRIDGE_DISPATCH_HOME"] = str(self.home)
        e["AI_BRIDGE_CODEX_BIN"] = FAKE_BIN
        e["AI_BRIDGE_CODEX_AUTH"] = str(self.auth)
        if extra:
            e.update(extra)
        return e

    def _cli(self, args: list[str], extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, DISPATCH_SCRIPT, *args],
            env=self._env(extra),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )

    def _popen_run(self, spec: dict, extra: dict[str, str] | None = None) -> tuple[subprocess.Popen, dict]:
        sf = self.root / f"spec_{spec['task_id']}_{spec['attempt_id']}.json"
        sf.write_text(json.dumps(spec), encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, DISPATCH_SCRIPT, "run", "--spec-file", str(sf)],
            env=self._env(extra),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stdout is not None
        first_line = proc.stdout.readline()
        started = json.loads(first_line)
        self.assertEqual(started["event"], "started")
        return proc, started

    def test_steer_startup_wait_consecutive_dedup_mismatch_and_late_rejection(self):
        deliv = self.ws / "out_steer.json"
        spec = {
            "project": "p", "owner": "sl-1", "task_id": "t-steer", "attempt_id": "a01",
            "goal": "Multi steer test", "cwd": str(self.ws), "sandbox": "workspace-write",
            "deliverables": [str(deliv)], "max_steer_wait_s": 5.0,
        }
        proc, _ = self._popen_run(spec, {
            "FAKE_DELAY_TURN_START_S": "0.5",
            "FAKE_WORK_S": "1.2",
            "FAKE_WRITE_DELIVERABLE": str(deliv),
        })
        # Steer 1 sent immediately during startup window (before turn/start returns!) -> internal wait delivers!
        s1 = self._cli(["steer", "--task-id", "t-steer", "--attempt-id", "a01", "--op-id", "op-1", "--message", "Focus on pagination"])
        self.assertEqual(s1.returncode, 0, s1.stdout + s1.stderr)
        r1 = json.loads(s1.stdout)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["delivery_status"], "delivered")

        # Duplicate op-1 -> idempotent duplicate, NOT delivered twice
        s1_dup = self._cli(["steer", "--task-id", "t-steer", "--attempt-id", "a01", "--op-id", "op-1", "--message", "Focus on pagination"])
        self.assertEqual(json.loads(s1_dup.stdout)["delivery_status"], "duplicate")

        # Wrong turn_id -> rejected_mismatch (never substitutes latest turn)
        s_bad = self._cli(["steer", "--task-id", "t-steer", "--attempt-id", "a01", "--op-id", "op-bad", "--turn-id", "wrong-turn", "--message", "No"])
        self.assertNotEqual(s_bad.returncode, 0)
        self.assertEqual(json.loads(s_bad.stdout)["delivery_status"], "rejected_mismatch")

        # Steer 2 -> delivered cleanly
        s2 = self._cli(["steer", "--task-id", "t-steer", "--attempt-id", "a01", "--op-id", "op-2", "--message", "Include repro"])
        self.assertEqual(s2.returncode, 0)
        self.assertEqual(json.loads(s2.stdout)["delivery_status"], "delivered")

        # Check --in-flight sees this owner's active attempt while running
        inflight = json.loads(self._cli(["status", "--in-flight", "--owner", "sl-1"]).stdout)
        self.assertEqual(inflight["in_flight_count"], 1)

        out, _ = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0)
        receipt = json.loads(out.strip())
        self.assertEqual(receipt["status"], "completed")
        self.assertEqual(receipt["worker_verdict"], "PASS")
        self.assertEqual(len(receipt["steers_received"]), 2)
        payload = json.loads(deliv.read_text(encoding="utf-8"))
        self.assertEqual(payload["steers"], ["Focus on pagination", "Include repro"])

        # After completion, --in-flight == 0 and late steer is rejected_completed
        inflight_after = json.loads(self._cli(["status", "--in-flight", "--owner", "sl-1"]).stdout)
        self.assertEqual(inflight_after["in_flight_count"], 0)
        s_late = self._cli(["steer", "--task-id", "t-steer", "--attempt-id", "a01", "--op-id", "op-late", "--message", "Too late"])
        self.assertNotEqual(s_late.returncode, 0)
        self.assertEqual(json.loads(s_late.stdout)["delivery_status"], "rejected_completed")

    def test_steer_startup_timeout_returns_not_ready_starting(self):
        spec = {
            "project": "p", "owner": "sl-1", "task_id": "t-slow", "attempt_id": "a01",
            "goal": "Slow init", "cwd": str(self.ws), "max_steer_wait_s": 0.2,
        }
        proc, _ = self._popen_run(spec, {"FAKE_DELAY_TURN_START_S": "1.2", "FAKE_WORK_S": "0.1"})
        s = self._cli(["steer", "--task-id", "t-slow", "--attempt-id", "a01", "--op-id", "op-early", "--message", "Hi"])
        self.assertNotEqual(s.returncode, 0)
        self.assertEqual(json.loads(s.stdout)["delivery_status"], "not_ready_starting")
        proc.communicate(timeout=15)

    def test_status_vs_worker_verdict_matrix_and_long_report(self):
        # 1. completed + FAIL (review found defect -> rc=0, status=completed, worker_verdict=FAIL)
        r_fail = self._cli(
            ["run", "--project", "p", "--owner", "m", "--task-id", "m-fail", "--attempt-id", "a01", "--goal", "Review", "--cwd", str(self.ws)],
            {"FAKE_VERDICT": "FAIL"},
        )
        self.assertEqual(r_fail.returncode, 0)
        rec_fail = json.loads(r_fail.stdout.splitlines()[-1])
        self.assertEqual((rec_fail["status"], rec_fail["worker_verdict"]), ("completed", "FAIL"))

        # 2. Malformed output -> completed + INCOMPLETE (NEVER defaults to PASS!)
        r_bad = self._cli(
            ["run", "--project", "p", "--owner", "m", "--task-id", "m-bad", "--attempt-id", "a01", "--goal", "Bad", "--cwd", str(self.ws)],
            {"FAKE_MALFORMED_OUTPUT": "1"},
        )
        self.assertEqual(r_bad.returncode, 0)
        rec_bad = json.loads(r_bad.stdout.splitlines()[-1])
        self.assertEqual((rec_bad["status"], rec_bad["worker_verdict"]), ("completed", "INCOMPLETE"))

        # 3. Missing required deliverable -> completed + INCOMPLETE
        r_miss = self._cli(
            ["run", "--project", "p", "--owner", "m", "--task-id", "m-miss", "--attempt-id", "a01", "--goal", "Miss", "--cwd", str(self.ws), "--sandbox", "workspace-write", "--deliverable", "required_report.md"],
        )
        self.assertEqual(r_miss.returncode, 0)
        rec_miss = json.loads(r_miss.stdout.splitlines()[-1])
        self.assertEqual(rec_miss["worker_verdict"], "INCOMPLETE")
        self.assertEqual(rec_miss["missing_deliverables"], ["required_report.md"])

        # 4. Approval request -> blocked + BLOCKED (rc=10)
        r_blk = self._cli(
            ["run", "--project", "p", "--owner", "m", "--task-id", "m-blk", "--attempt-id", "a01", "--goal", "Needs approval", "--cwd", str(self.ws)],
            {"FAKE_APPROVAL": "1"},
        )
        self.assertEqual(r_blk.returncode, 10)
        rec_blk = json.loads(r_blk.stdout.splitlines()[-1])
        self.assertEqual((rec_blk["status"], rec_blk["worker_verdict"]), ("blocked", "BLOCKED"))

        # 5. Server crash EOF -> failed + INCOMPLETE (rc=11)
        r_eof = self._cli(
            ["run", "--project", "p", "--owner", "m", "--task-id", "m-eof", "--attempt-id", "a01", "--goal", "Crash", "--cwd", str(self.ws)],
            {"FAKE_CRASH_EOF": "1"},
        )
        self.assertEqual(r_eof.returncode, 11)
        rec_eof = json.loads(r_eof.stdout.splitlines()[-1])
        self.assertEqual((rec_eof["status"], rec_eof["worker_verdict"]), ("failed", "INCOMPLETE"))

        # 6. Timeout -> timeout + INCOMPLETE (rc=12)
        r_to = self._cli(
            ["run", "--project", "p", "--owner", "m", "--task-id", "m-to", "--attempt-id", "a01", "--goal", "Hang", "--cwd", str(self.ws), "--timeout-s", "0.4"],
            {"FAKE_WORK_S": "5.0"},
        )
        self.assertEqual(r_to.returncode, 12)
        rec_to = json.loads(r_to.stdout.splitlines()[-1])
        self.assertEqual((rec_to["status"], rec_to["worker_verdict"]), ("timeout", "INCOMPLETE"))

        # 7. >64 KiB report + long summary -> receipt truncated cleanly <=1.5 KiB, full report sha256 verified
        long_file = self.ws / "big_report.md"
        r_big = self._cli(
            ["run", "--project", "p", "--owner", "m", "--task-id", "m-big", "--attempt-id", "a01", "--goal", "Big", "--cwd", str(self.ws), "--sandbox", "workspace-write", "--deliverable", str(long_file)],
            {"FAKE_WRITE_DELIVERABLE": str(long_file), "FAKE_LONG_REPORT": "1", "FAKE_LONG_SUMMARY": "1"},
        )
        self.assertEqual(r_big.returncode, 0)
        rec_big = json.loads(r_big.stdout.splitlines()[-1])
        self.assertTrue(rec_big["summary_truncated"])
        self.assertLessEqual(len(rec_big["summary"].encode("utf-8")), 1540)
        self.assertGreater(rec_big["evidence"][0]["bytes"], 65536)

    def test_resume_from_other_dir_preserves_source_cwd_and_immutable_evidence_and_rejects_missing_cwd(self):
        dir_a = self.ws
        dir_b = self.root / "other_dir"
        dir_b.mkdir()
        rep = dir_a / "report.json"
        log_file = self.root / "cwd_log.jsonl"
        obs_bin = self.root / "observed_fake.py"
        marker = '        params = msg.get("params") or {}'
        obs_bin.write_text(
            Path(FAKE_BIN).read_text(encoding="utf-8").replace(
                marker,
                marker
                + f'\n        if method in ("thread/start", "thread/resume"):\n'
                + f'            with open({str(log_file)!r}, "a", encoding="utf-8") as _lf:\n'
                + '                _lf.write(json.dumps([method, params.get("cwd")]) + "\\n")',
            ),
            encoding="utf-8",
        )
        sf = self.root / "spec_rel.json"
        sf.write_text(
            json.dumps({
                "project": "p", "owner": "sl", "task_id": "t-relcwd", "attempt_id": "a01",
                "goal": "Relative cwd test", "cwd": ".", "sandbox": "workspace-write",
                "reuse_thread": True, "deliverables": [str(rep)],
            }),
            encoding="utf-8",
        )
        extra = {"AI_BRIDGE_CODEX_BIN": str(obs_bin), "FAKE_WRITE_DELIVERABLE": str(rep)}
        r1 = subprocess.run(
            [sys.executable, DISPATCH_SCRIPT, "run", "--spec-file", str(sf)],
            cwd=dir_a, env=self._env(extra), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20,
        )
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        rec1 = json.loads(r1.stdout.splitlines()[-1])
        ev1 = json.loads(Path(rec1["result_path"]).read_text(encoding="utf-8"))["evidence"][0]
        self.assertEqual(ev1["provenance"], "produced")
        self.assertEqual(ev1["source_path"], str(rep.resolve()))
        self.assertNotEqual(ev1["path"], str(rep.resolve()))

        # Resume from a DIFFERENT directory B; server must still receive dir_a and a01's evidence hash remains intact
        r2 = subprocess.run(
            [sys.executable, DISPATCH_SCRIPT, "resume", "--task-id", "t-relcwd", "--from-attempt", "a01", "--new-attempt-id", "a02"],
            cwd=dir_b, env=self._env(extra), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20,
        )
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        rec2 = json.loads(r2.stdout.splitlines()[-1])
        self.assertEqual((rec1["worker_verdict"], rec2["worker_verdict"]), ("PASS", "PASS"))
        seen_cwds = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(seen_cwds, [["thread/start", str(dir_a.resolve())], ["thread/resume", str(dir_a.resolve())]])
        # Even though a02 overwrote dir_a/report.json, a01's immutable archived evidence copy still matches its sha256!
        archived_sha = hashlib.sha256(Path(ev1["path"]).read_bytes()).hexdigest()
        self.assertEqual(archived_sha, ev1["sha256"])

        # Deleting source_cwd causes explicit failure on resume
        for p in list(dir_a.rglob("*")):
            if p.is_file():
                p.unlink()
        dir_a.rmdir()
        r3 = subprocess.run(
            [sys.executable, DISPATCH_SCRIPT, "resume", "--task-id", "t-relcwd", "--from-attempt", "a02", "--new-attempt-id", "a03"],
            cwd=dir_b, env=self._env(extra), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20,
        )
        self.assertNotEqual(r3.returncode, 0)
        self.assertIn("Source cwd does not exist", r3.stderr)

    def test_preexisting_untouched_deliverable_rejected_as_stale(self):
        rep = self.ws / "report.json"
        rep.write_text("unrelated old file", encoding="utf-8")
        # 1. Explicit absolute workspace deliverable untouched since before launch -> stale + INCOMPLETE
        r = self._cli([
            "run", "--project", "p", "--owner", "sl", "--task-id", "t-stale", "--attempt-id", "a01",
            "--goal", "Must produce fresh report", "--cwd", str(self.ws), "--sandbox", "workspace-write",
            "--deliverable", str(rep),
        ])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rec = json.loads(r.stdout.splitlines()[-1])
        self.assertEqual(rec["status"], "completed")
        self.assertEqual(rec["worker_verdict"], "INCOMPLETE")
        self.assertEqual(rec["missing_deliverables"], [str(rep)])
        full = json.loads(Path(rec["result_path"]).read_text(encoding="utf-8"))
        self.assertEqual(full["stale_deliverables"], [str(rep)])

        # 2. Relative deliverable resolves ONLY to attempts/<id>/artifacts/report.json (never falls back to cwd/report.json)
        r_rel = self._cli([
            "run", "--project", "p", "--owner", "sl", "--task-id", "t-stale-rel", "--attempt-id", "a01",
            "--goal", "Relative deliverable", "--cwd", str(self.ws), "--sandbox", "workspace-write",
            "--deliverable", "report.json",
        ])
        self.assertEqual(r_rel.returncode, 0, r_rel.stdout + r_rel.stderr)
        rec_rel = json.loads(r_rel.stdout.splitlines()[-1])
        self.assertEqual(rec_rel["worker_verdict"], "INCOMPLETE")
        self.assertEqual(rec_rel["missing_deliverables"], ["report.json"])

    def test_op_id_conflict_rejects_different_steer_and_cross_op_cancel(self):
        spec = {
            "project": "p", "owner": "sl", "task_id": "t-conflict", "attempt_id": "a01",
            "goal": "Conflict test", "cwd": str(self.ws),
        }
        proc, _ = self._popen_run(spec, {"FAKE_WORK_S": "1.2"})
        try:
            args = ["--task-id", "t-conflict", "--attempt-id", "a01", "--op-id", "op-shared"]
            s1 = self._cli(["steer", *args, "--message", "do A"])
            self.assertEqual(s1.returncode, 0)
            self.assertEqual(json.loads(s1.stdout)["delivery_status"], "delivered")

            s2 = self._cli(["steer", *args, "--message", "do B"])
            self.assertNotEqual(s2.returncode, 0)
            self.assertEqual(json.loads(s2.stdout)["delivery_status"], "rejected_conflict")

            c1 = self._cli(["cancel", *args])
            self.assertNotEqual(c1.returncode, 0)
            self.assertEqual(json.loads(c1.stdout)["delivery_status"], "rejected_conflict")

            # Same exact steer payload still returns duplicate
            s1_dup = self._cli(["steer", *args, "--message", "do A"])
            self.assertEqual(s1_dup.returncode, 0)
            self.assertEqual(json.loads(s1_dup.stdout)["delivery_status"], "duplicate")
        finally:
            out, _ = proc.communicate(timeout=15)
        done = json.loads(out.splitlines()[-1])
        self.assertEqual(done["status"], "completed")

    def test_cancel_does_not_wait_behind_slow_steer_or_slow_startup(self):
        slow_bin = self.root / "slow_fake.py"
        src = Path(FAKE_BIN).read_text(encoding="utf-8")
        marker = 'elif method == "turn/steer":'
        slow_bin.write_text(src.replace(marker, marker + "\n            time.sleep(6.0)"), encoding="utf-8")
        spec = {
            "project": "p", "owner": "sl", "task_id": "t-slowctl", "attempt_id": "a01",
            "goal": "Slow steer cancel test", "cwd": str(self.ws),
        }
        proc, _ = self._popen_run(
            spec,
            {"FAKE_DELAY_TURN_START_S": "4.0", "FAKE_WORK_S": "12.0", "AI_BRIDGE_CODEX_BIN": str(slow_bin)},
        )
        try:
            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                s_fut = pool.submit(
                    self._cli,
                    ["steer", "--task-id", "t-slowctl", "--attempt-id", "a01", "--op-id", "s1", "--message", "brief"],
                )
                time.sleep(0.35)
                t0 = time.monotonic()
                c_res = self._cli(["cancel", "--task-id", "t-slowctl", "--attempt-id", "a01", "--op-id", "c1"])
                wait_s = time.monotonic() - t0
                s_fut.result(timeout=15)
            self.assertEqual(c_res.returncode, 0, c_res.stdout + c_res.stderr)
            self.assertTrue(json.loads(c_res.stdout)["ok"])
            self.assertLess(wait_s, 2.5)
        finally:
            out, _ = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 13)
        self.assertEqual(json.loads(out.splitlines()[-1])["status"], "cancelled")

    def test_strict_structured_output_schema_validation(self):
        valid = '{"worker_verdict":"PASS","summary":"ok","evidence":[],"key_findings":[]}'
        conflict = '{"worker_verdict":"FAIL",' + valid[1:]
        bad_payloads = [
            conflict,
            f"```json\n{conflict}\n```",
            f"```json\n{valid}\n```\n```json\n{conflict}\n```",
            '{"worker_verdict":"PASS"}',
            '{"worker_verdict":"PASS","summary":null,"evidence":false,"key_findings":1}',
            '{"worker_verdict":"PASS","summary":"","evidence":[],"key_findings":[]}',
            '{"worker_verdict":"PASS","summary":"ok","evidence":[123],"key_findings":[]}',
            '{"worker_verdict":"PASS","summary":"ok","evidence":[],"key_findings":[],"extra":1}',
        ]
        for raw in bad_payloads:
            with self.subTest(raw=raw):
                parsed = protocol.parse_worker_structured_output(raw)
                self.assertFalse(parsed["parsed"])
                self.assertEqual(parsed["worker_verdict"], "INCOMPLETE")
        good = protocol.parse_worker_structured_output(
            '{"worker_verdict":"PASS","summary":"all good","evidence":["a.txt"],"key_findings":["clean"]}'
        )
        self.assertTrue(good["parsed"])
        self.assertEqual(good["worker_verdict"], "PASS")

    def test_spec_rejects_duplicate_keys_before_launch(self):
        sf = self.root / "duplicate.json"
        base = json.dumps({
            "project": "p", "owner": "sl", "task_id": "dupes", "attempt_id": "a1",
            "cwd": str(self.ws), "goal": "private-value",
        })
        for source in (str(sf), "-"):
            for key, fragment in (
                ("sandbox", '"sandbox":"read-only","sandbox":"workspace-write"'),
                ("sandbox", r'"sandbox":"workspace-write","sa\u006edbox":"read-only"'),
                ("allow_network", '"allow_network":false,"allow_network":true'),
                ("force_resume", '"force_resume":false,"force_resume":false'),
                ("resume_from_attempt", '"resume_from_attempt":"a2","resume_from_attempt":"a3"'),
                ("goal", '"goal":"another-private-value"'),
                ("nested", '"input_files":[{"nested":1,"nested":2}]'),
            ):
                with self.subTest(source=source, key=key, fragment=fragment):
                    raw = base[:-1] + "," + fragment + "}"
                    sf.write_text(raw, encoding="utf-8")
                    r = subprocess.run(
                        [sys.executable, DISPATCH_SCRIPT, "run", "--spec-file", source],
                        env=self._env(), input=raw if source == "-" else "", text=True,
                        capture_output=True, timeout=15,
                    )
                    self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                    self.assertFalse(r.stdout)
                    err = json.loads(r.stderr)["error"]
                    self.assertIn("duplicate", err.lower())
                    self.assertIn(key, err)
                    self.assertNotIn("private-value", err)
                    self.assertFalse(self.home.exists())

    def test_resume_rejects_duplicate_spec_even_when_last_value_matches_digest(self):
        from ai_bridge.dispatch import store

        raw = json.dumps({
            "project": "p", "owner": "sl", "task_id": "dupes", "attempt_id": "a1",
            "cwd": str(self.ws), "goal": 'Review "sandbox": "read-only" and "sandbox": "workspace-write"',
            "sandbox": "read-only", "reuse_thread": True,
        })
        start = subprocess.run(
            [sys.executable, DISPATCH_SCRIPT, "run", "--spec-file", "-"],
            env=self._env(), input=raw, text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(start.returncode, 0, start.stdout + start.stderr)
        attempt = store.attempt_dir(self.home, "dupes", "a1")
        spec = attempt / "spec.json"
        task = attempt.parent.parent / "task.json"
        state = store.read_json(attempt / "state.json")
        resume = ["resume", "--task-id", "dupes", "--from-attempt", "a1", "--new-attempt-id", "a2"]

        def load():
            return store.load_verified_attempt_spec(self.home, "dupes", "a1", state)

        original = load()
        spec.write_text('{"sandbox":"workspace-write",' + json.dumps(original)[1:], encoding="utf-8")
        self.assertTrue(store.reconcile_attempt(self.home, "dupes", "a1").get("corrupt"))
        with self.assertRaises(ValueError):
            load()  # A valid task.json must not mask a malformed spec.json.
        self.assertEqual(self._cli(resume).returncode, 2)
        spec.unlink()
        self.assertEqual(load(), original)
        good = task.read_text(encoding="utf-8")
        for bad in ('{"spec":{},' + good[1:], good.replace('"spec": {', '"spec": {"goal":"wrong",', 1)):
            self.assertNotEqual(bad, good)
            task.write_text(bad, encoding="utf-8")
            with self.assertRaises(ValueError):
                load()
            self.assertEqual(self._cli(resume).returncode, 2)
            self.assertFalse((attempt.parent / "a2").exists())
        task.write_text(good, encoding="utf-8")
        result = self._cli(resume)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_spec_file_combined_with_inline_flags_rejected(self):
        sf = self.root / "mix.json"
        sf.write_text(json.dumps({
            "project": "p", "owner": "sl", "task_id": "t-mix", "attempt_id": "a01",
            "goal": "Test mix", "cwd": str(self.ws), "sandbox": "workspace-write",
        }), encoding="utf-8")
        for extra in (
            ["--blind-review", "--sandbox", "read-only"],
            ["--destructive"],
            ["--sandbox", "read-only"],
        ):
            with self.subTest(extra=extra):
                r = self._cli(["run", "--spec-file", str(sf), *extra])
                self.assertEqual(r.returncode, 2)
                self.assertIn("--spec-file", r.stderr)

    def test_blind_snapshot_honors_git_commit_with_input_files_and_writes_manifest(self):
        from ai_bridge.dispatch import env as disp_env

        def git(*args: str) -> str:
            return subprocess.check_output(
                ["git", "-c", "user.name=Test", "-c", "user.email=test@invalid.example", *args],
                cwd=self.ws, text=True,
            ).strip()

        git("init", "-q")
        code = self.ws / "logic.py"
        other = self.ws / "other.py"
        code.write_text("A committed\n", encoding="utf-8")
        other.write_text("OTHER committed\n", encoding="utf-8")
        git("add", "logic.py", "other.py")
        git("commit", "-qm", "initial")
        rev = git("rev-parse", "HEAD")
        code.write_text("B dirty worktree\n", encoding="utf-8")

        snap_dir = self.root / "snap_both"
        snap = disp_env.build_blind_snapshot(snap_dir, cwd=self.ws, input_files=("logic.py",), git_commit=rev)
        self.assertEqual((snap / "logic.py").read_text(encoding="utf-8"), "A committed\n")
        self.assertFalse((snap / "other.py").exists())
        manifest = json.loads((snap_dir / "snapshot_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["source"], "git_commit")
        self.assertEqual(manifest["git_commit_resolved"], rev)
        self.assertEqual([f["path"] for f in manifest["files"]], ["logic.py"])

        with self.assertRaises(ValueError):
            disp_env.build_blind_snapshot(
                self.root / "snap_bad", cwd=self.ws,
                input_files=("logic.py",), git_commit="abcdef0101010101010101010101010101010101",
            )

    def test_concurrent_shared_deliverable_path_rejected_while_distinct_paths_succeed(self):
        file_shared = self.ws / "shared_report.txt"
        spec_b = {
            "project": "p", "owner": "sl", "task_id": "job-b", "attempt_id": "a01",
            "goal": "Job B", "cwd": str(self.ws), "sandbox": "workspace-write",
            "deliverables": [str(file_shared)],
        }
        proc_b, started_b = self._popen_run(spec_b, {"FAKE_WORK_S": "1.2"})
        try:
            state_b = Path(started_b["state_path"])
            for _ in range(100):
                if json.loads(state_b.read_text(encoding="utf-8")).get("turn_id"):
                    break
                time.sleep(0.02)

            # Second task claiming the SAME absolute deliverable path must be rejected with exit code 21
            sf_a = self.root / "spec_job_a.json"
            sf_a.write_text(json.dumps({
                "project": "p", "owner": "sl", "task_id": "job-a", "attempt_id": "a01",
                "goal": "Job A", "cwd": str(self.ws), "sandbox": "workspace-write",
                "deliverables": [str(file_shared)],
            }), encoding="utf-8")
            r_conflict = self._cli(["run", "--spec-file", str(sf_a)], {"FAKE_WRITE_DELIVERABLE": str(file_shared)})
            self.assertEqual(r_conflict.returncode, 21, r_conflict.stdout + r_conflict.stderr)
            self.assertTrue(json.loads(r_conflict.stdout.splitlines()[-1])["deliverable_conflict"])

            # Distinct workspace / isolated deliverable path succeeds concurrently
            ws_c = self.root / "ws_c"
            ws_c.mkdir(parents=True, exist_ok=True)
            file_c = ws_c / "distinct_c.txt"
            r_ok = self._cli(
                ["run", "--project", "p", "--owner", "sl", "--task-id", "job-c", "--attempt-id", "a01",
                 "--goal", "Job C", "--cwd", str(ws_c), "--sandbox", "workspace-write",
                 "--deliverable", str(file_c)],
                {"FAKE_WRITE_DELIVERABLE": str(file_c)},
            )
            self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
            self.assertEqual(json.loads(r_ok.stdout.splitlines()[-1])["worker_verdict"], "PASS")
        finally:
            out_b, _ = proc_b.communicate(timeout=15)
        self.assertEqual(json.loads(out_b.splitlines()[-1])["worker_verdict"], "INCOMPLETE")

    def test_resume_verifies_archived_deliverable_and_prefers_fresh_workspace_file(self):
        from ai_bridge.dispatch import store

        for mode in ("untouched", "modified", "emptied", "cwd_only", "artifact_new"):
            with self.subTest(mode=mode):
                tid = f"carry-{mode}"
                p1 = store.attempt_dir(self.home, tid, "a01") / "artifacts" / "report.json"
                r1 = self._cli(
                    ["run", "--project", "p", "--owner", "sl", "--task-id", tid, "--attempt-id", "a01",
                     "--goal", "Deliver report", "--cwd", str(self.ws), "--sandbox", "workspace-write",
                     "--reuse-thread", "--deliverable", "report.json"],
                    {"FAKE_WRITE_DELIVERABLE": str(p1)},
                )
                self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
                res1 = json.loads((store.attempt_dir(self.home, tid, "a01") / "result.json").read_text(encoding="utf-8"))
                ev1 = res1["evidence"][0]
                if mode == "modified":
                    p1.write_text("tampered after archive", encoding="utf-8")
                elif mode == "emptied":
                    p1.write_bytes(b"")
                p2 = store.attempt_dir(self.home, tid, "a02") / "artifacts" / "report.json"
                extra = {}
                if mode == "cwd_only":
                    extra = {"FAKE_WRITE_DELIVERABLE": str(self.ws / "report.json")}
                elif mode == "artifact_new":
                    extra = {"FAKE_WRITE_DELIVERABLE": str(p2)}
                r2 = self._cli(
                    ["resume", "--task-id", tid, "--from-attempt", "a01", "--new-attempt-id", "a02",
                     "--extra-instruction", "Continue"],
                    extra,
                )
                self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
                res2 = json.loads((store.attempt_dir(self.home, tid, "a02") / "result.json").read_text(encoding="utf-8"))
                if mode == "artifact_new":
                    self.assertEqual(res2["worker_verdict"], "PASS")
                    ev2 = next(e for e in res2["evidence"] if e.get("required"))
                    self.assertEqual(ev2["provenance"], "produced")
                    self.assertGreater(ev2["bytes"], 0)
                else:
                    # 1.8.6 contract: no auto-reuse and no cwd fallback for relative deliverables
                    self.assertEqual(res2["worker_verdict"], "INCOMPLETE")
                    self.assertEqual(res2["missing_deliverables"], ["report.json"])
                    self.assertFalse(any(e.get("required") for e in res2["evidence"]))
                    # Static read-only pointer to a01's verified archive is surfaced without crediting PASS
                    priors = res2.get("prior_verified_deliverables") or []
                    self.assertEqual(len(priors), 1)
                    self.assertEqual(priors[0]["attempt_id"], "a01")
                    self.assertEqual(priors[0]["sha256"], ev1["sha256"])
                    if mode == "cwd_only":
                        (self.ws / "report.json").unlink(missing_ok=True)

    def test_archive_hashes_archived_bytes_and_flags_source_mutation_during_copy(self):
        import shutil
        from ai_bridge.dispatch import store

        f1 = self.ws / "mut_report.json"
        real_copy = shutil.copyfile

        def during_copy(src, dst, *a, **kw):
            if Path(src) == f1.resolve():
                f1.write_text("mutated mid-copy content", encoding="utf-8")
            return real_copy(src, dst, *a, **kw)

        spec = protocol.TaskSpec.from_dict({
            "project": "p", "owner": "sl", "task_id": "t-mutcopy", "attempt_id": "a01",
            "goal": "Mutate test", "cwd": str(self.ws), "sandbox": "workspace-write",
            "deliverables": [str(f1)],
        })
        with patch.dict(os.environ, self._env({"FAKE_WRITE_DELIVERABLE": str(f1)})), patch.object(runner.shutil, "copyfile", during_copy):
            rc, _ = runner.run_task(spec, home=self.home, emit_stdout=False)
        self.assertEqual(rc, 0)
        res = json.loads((store.attempt_dir(self.home, "t-mutcopy", "a01") / "result.json").read_text(encoding="utf-8"))
        ev = res["evidence"][0]
        self.assertEqual(hashlib.sha256(Path(ev["path"]).read_bytes()).hexdigest(), ev["sha256"])
        self.assertEqual(Path(ev["path"]).stat().st_size, ev["bytes"])
        self.assertTrue(ev.get("source_mutated_during_archive"))
        self.assertEqual(res["worker_verdict"], "INCOMPLETE")
        self.assertEqual(res["unstable_deliverables"], [str(f1)])

    def test_control_disconnect_conflict_writefail_dedup_and_slowlog_drain(self):
        from ai_bridge.dispatch import control, store

        # 1. Disconnect reconciliation on reused op_id with different payload/turn_id returns rejected_conflict
        deliv1 = self.ws / "ctrl_conflict.json"
        spec1 = protocol.TaskSpec.from_dict({
            "project": "p", "owner": "sl", "task_id": "t-ctl-conf", "attempt_id": "a01",
            "goal": "Ctrl conflict", "cwd": str(self.ws), "timeout_s": 10.0,
        })
        adir1 = store.attempt_dir(self.home, "t-ctl-conf", "a01")
        with patch.dict(os.environ, self._env({"FAKE_WORK_S": "1.0", "FAKE_WRITE_DELIVERABLE": str(deliv1)})):
            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                fut = pool.submit(runner.run_task, spec1, home=self.home, emit_stdout=False)
                for _ in range(200):
                    if (adir1 / "state.json").exists() and json.loads((adir1 / "state.json").read_text()).get("turn_id"):
                        break
                    time.sleep(0.01)
                s_ok = control.send_steer(task_id="t-ctl-conf", attempt_id="a01", op_id="op-x", message="first", home=self.home)
                self.assertTrue(s_ok["ok"])
                s_disc = control.send_steer(
                    task_id="t-ctl-conf", attempt_id="a01", op_id="op-x",
                    message="changed", turn_id="wrong", home=self.home, timeout=0.000001,
                )
                self.assertFalse(s_disc["ok"])
                self.assertEqual(s_disc["delivery_status"], "rejected_conflict")
                fut.result(timeout=10)
        self.assertEqual(json.loads(deliv1.read_text(encoding="utf-8"))["steers"], ["first"])

        # 2. Local state.json write failure after remote ACK keeps op_id cached (no double delivery)
        deliv2 = self.ws / "ctrl_wf.json"
        spec2 = protocol.TaskSpec.from_dict({
            "project": "p", "owner": "sl", "task_id": "t-ctl-wf", "attempt_id": "a01",
            "goal": "Writefail", "cwd": str(self.ws), "timeout_s": 10.0,
        })
        adir2 = store.attempt_dir(self.home, "t-ctl-wf", "a01")
        orig_write = runner.atomic_write_json

        def fail_state_write(path, obj):
            if path == adir2 / "state.json":
                raise OSError("simulated transient write failure")
            return orig_write(path, obj)

        with patch.dict(os.environ, self._env({"FAKE_WORK_S": "0.8", "FAKE_WRITE_DELIVERABLE": str(deliv2)})):
            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                fut = pool.submit(runner.run_task, spec2, home=self.home, emit_stdout=False)
                for _ in range(200):
                    if (adir2 / "state.json").exists() and json.loads((adir2 / "state.json").read_text()).get("turn_id"):
                        break
                    time.sleep(0.01)
                with patch.object(runner, "atomic_write_json", fail_state_write):
                    first_r = control.send_steer(task_id="t-ctl-wf", attempt_id="a01", op_id="op-wf", message="once", home=self.home)
                self.assertTrue(first_r["ok"])
                self.assertIn("local_persist_error", first_r)
                retry_r = control.send_steer(task_id="t-ctl-wf", attempt_id="a01", op_id="op-wf", message="once", home=self.home)
                self.assertEqual(retry_r["delivery_status"], "duplicate")
                fut.result(timeout=10)
        self.assertEqual(json.loads(deliv2.read_text(encoding="utf-8"))["steers"], ["once"])

        # 3. Slow append_operation drains before result.json is published
        deliv3 = self.ws / "ctrl_slow.json"
        spec3 = protocol.TaskSpec.from_dict({
            "project": "p", "owner": "sl", "task_id": "t-ctl-sl", "attempt_id": "a01",
            "goal": "Slowlog", "cwd": str(self.ws), "timeout_s": 10.0,
        })
        adir3 = store.attempt_dir(self.home, "t-ctl-sl", "a01")
        orig_append = runner.append_operation
        observed_before = []

        def slow_append(path, obj):
            if obj.get("delivery_status") == "delivered":
                time.sleep(0.6)
                observed_before.append((adir3 / "result.json").exists())
            return orig_append(path, obj)

        with patch.dict(os.environ, self._env({"FAKE_WORK_S": "0.35", "FAKE_WRITE_DELIVERABLE": str(deliv3)})):
            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                fut = pool.submit(runner.run_task, spec3, home=self.home, emit_stdout=False)
                for _ in range(200):
                    if (adir3 / "state.json").exists() and json.loads((adir3 / "state.json").read_text()).get("turn_id"):
                        break
                    time.sleep(0.01)
                with patch.object(runner, "append_operation", slow_append):
                    control.send_steer(task_id="t-ctl-sl", attempt_id="a01", op_id="op-sl", message="include-me", home=self.home)
                fut.result(timeout=10)
        self.assertEqual(observed_before, [False])
        res3 = json.loads((adir3 / "result.json").read_text(encoding="utf-8"))
        self.assertEqual([s["op_id"] for s in res3["steers_received"]], ["op-sl"])

        # 4. Terminal send_steer reconciles op_id from operations.jsonl (duplicate & conflict)
        dup_after = control.send_steer(task_id="t-ctl-sl", attempt_id="a01", op_id="op-sl", message="include-me", home=self.home)
        self.assertTrue(dup_after["ok"])
        self.assertEqual(dup_after["delivery_status"], "duplicate")
        self.assertTrue(dup_after.get("reconciled_from_log"))
        conf_after = control.send_steer(task_id="t-ctl-sl", attempt_id="a01", op_id="op-sl", message="different", home=self.home)
        self.assertFalse(conf_after["ok"])
        self.assertEqual(conf_after["delivery_status"], "rejected_conflict")

    def test_sandbox_policy_writable_roots_approvals_reviewer_and_readonly_auto_report(self):
        from ai_bridge.dispatch import store

        # 1. read-only / blind-review with --deliverable fails fast (rc=2)
        for flags in (
            ["--deliverable", "report.md"],
            ["--blind-review", "--deliverable", "review.md"],
            ["--sandbox", "workspace-write", "--deliverable", "../state.json"],
        ):
            r_bad = self._cli([
                "run", "--project", "p", "--owner", "m", "--task-id", "t-ro-bad", "--attempt-id", "a01",
                "--goal", "Reject", "--cwd", str(self.ws), *flags,
            ])
            self.assertEqual(r_bad.returncode, 2, r_bad.stdout + r_bad.stderr)

        # 2. Spec-file missing required fields or string-typed deliverables returns rc=2 JSON (never KeyError)
        for bad_spec in (
            {"project": "p"},
            {"project": "p", "owner": "m", "task_id": "t-b", "attempt_id": "a01", "goal": "g", "cwd": str(self.ws), "sandbox": "workspace-write", "deliverables": "report.md"},
            {"project": "p", "owner": "m", "task_id": "t-b", "attempt_id": "a01", "goal": "g", "cwd": str(self.ws), "input_files": "a.py"},
        ):
            sf = self.root / "bad_spec.json"
            sf.write_text(json.dumps(bad_spec), encoding="utf-8")
            rb = self._cli(["run", "--spec-file", str(sf)])
            self.assertEqual(rb.returncode, 2, rb.stdout + rb.stderr)
            self.assertFalse(json.loads(rb.stderr)["ok"])

        # 3. Inspect thread/start & turn/start params: writableRoots + approvalsReviewer='user' + read-only auto report
        rpc_log = self.root / "rpc_params.jsonl"
        obs_bin = self.root / "obs_params_fake.py"
        marker = '        params = msg.get("params") or {}'
        obs_bin.write_text(
            Path(FAKE_BIN).read_text(encoding="utf-8").replace(
                marker,
                marker
                + f'\n        if method in ("thread/start", "thread/resume", "turn/start"):\n'
                + f'            with open({str(rpc_log)!r}, "a", encoding="utf-8") as _rf:\n'
                + '                _rf.write(json.dumps({"method": method, "params": params}) + "\\n")',
            ),
            encoding="utf-8",
        )
        out_art = store.attempt_dir(self.home, "t-ww-roots", "a01") / "artifacts" / "out.md"
        r_ww = self._cli(
            ["run", "--project", "p", "--owner", "m", "--task-id", "t-ww-roots", "--attempt-id", "a01",
             "--goal", "Write artifact", "--cwd", str(self.ws), "--sandbox", "workspace-write", "--deliverable", "out.md"],
            {"AI_BRIDGE_CODEX_BIN": str(obs_bin), "FAKE_WRITE_DELIVERABLE": str(out_art)},
        )
        self.assertEqual(r_ww.returncode, 0, r_ww.stdout + r_ww.stderr)
        logged = [json.loads(ln) for ln in rpc_log.read_text(encoding="utf-8").splitlines()]
        ts_p = next(x["params"] for x in logged if x["method"] == "thread/start")
        tn_p = next(x["params"] for x in logged if x["method"] == "turn/start")
        self.assertEqual(ts_p["approvalsReviewer"], "user")
        self.assertEqual(tn_p["approvalsReviewer"], "user")
        self.assertEqual(tn_p["sandboxPolicy"]["type"], "workspaceWrite")
        self.assertIn(str(out_art.parent.resolve()), tn_p["sandboxPolicy"]["writableRoots"])
        self.assertIn(str(self.ws.resolve()), tn_p["sandboxPolicy"]["writableRoots"])

        # 4. read-only / blind-review auto-saves structured report to artifacts/worker_report.md & archives in evidence
        (self.ws / "review_target.py").write_text("VALUE = 1\n", encoding="utf-8")
        r_ro = self._cli(
            ["run", "--project", "p", "--owner", "m", "--task-id", "t-ro-ok", "--attempt-id", "a01",
             "--goal", "Blind review", "--cwd", str(self.ws), "--blind-review"],
            {"AI_BRIDGE_CODEX_BIN": str(obs_bin), "FAKE_VERDICT": "FAIL"},
        )
        self.assertEqual(r_ro.returncode, 0, r_ro.stdout + r_ro.stderr)
        rec_ro = json.loads(r_ro.stdout.splitlines()[-1])
        self.assertEqual((rec_ro["status"], rec_ro["worker_verdict"]), ("completed", "FAIL"))
        self.assertTrue(any(e["source_path"].endswith("/artifacts/worker_report.md") for e in rec_ro["evidence"]))
        ro_art = store.attempt_dir(self.home, "t-ro-ok", "a01") / "artifacts" / "worker_report.md"
        self.assertTrue(ro_art.is_file())
        self.assertIn("## Summary", ro_art.read_text(encoding="utf-8"))
        # One-shot blind_workspace cleaned on exit
        self.assertFalse((store.attempt_dir(self.home, "t-ro-ok", "a01") / "blind_workspace").exists())

    def test_parallel_workspace_deliverable_collision_blocks_theft_while_distinct_artifacts_pass(self):
        from ai_bridge.dispatch import store

        # 1. Parallel tasks in same cwd writing their OWN artifacts/report.md BOTH succeed
        art_a = store.attempt_dir(self.home, "par-art-a", "a01") / "artifacts" / "report.md"
        art_b = store.attempt_dir(self.home, "par-art-b", "a01") / "artifacts" / "report.md"
        pa, _ = self._popen_run(
            {"project": "p", "owner": "sl", "task_id": "par-art-a", "attempt_id": "a01",
             "goal": "A", "cwd": str(self.ws), "sandbox": "workspace-write", "deliverables": ["report.md"]},
            {"FAKE_WORK_S": "0.4", "FAKE_WRITE_DELIVERABLE": str(art_a)},
        )
        pb, _ = self._popen_run(
            {"project": "p", "owner": "sl", "task_id": "par-art-b", "attempt_id": "a01",
             "goal": "B", "cwd": str(self.ws), "sandbox": "workspace-write", "deliverables": ["report.md"]},
            {"FAKE_WORK_S": "0.4", "FAKE_WRITE_DELIVERABLE": str(art_b)},
        )
        oa, _ = pa.communicate(timeout=15)
        ob, _ = pb.communicate(timeout=15)
        self.assertEqual(json.loads(oa.splitlines()[-1])["worker_verdict"], "PASS")
        self.assertEqual(json.loads(ob.splitlines()[-1])["worker_verdict"], "PASS")

        # 2. Relative-vs-Absolute collision on ws/shared.md: neither task can steal the other's file
        shared = self.ws / "shared.md"
        p_writer, _ = self._popen_run(
            {"project": "p", "owner": "sl", "task_id": "col-writer", "attempt_id": "a01",
             "goal": "Write shared", "cwd": str(self.ws), "sandbox": "workspace-write", "deliverables": ["shared.md"]},
            {"FAKE_WORK_S": "0.3", "FAKE_WRITE_DELIVERABLE": str(shared)},
        )
        p_thief, _ = self._popen_run(
            {"project": "p", "owner": "sl", "task_id": "col-thief", "attempt_id": "a01",
             "goal": "Do not write", "cwd": str(self.ws), "sandbox": "workspace-write", "deliverables": [str(shared)]},
            {"FAKE_WORK_S": "0.9"},
        )
        ow, _ = p_writer.communicate(timeout=15)
        ot, _ = p_thief.communicate(timeout=15)
        self.assertEqual(json.loads(ot.splitlines()[-1])["worker_verdict"], "INCOMPLETE")
        self.assertEqual(json.loads(ow.splitlines()[-1])["worker_verdict"], "INCOMPLETE")

    def test_multihop_resume_surfaces_prior_verified_without_autocredit_and_rejects_cwd_fallback(self):
        from ai_bridge.dispatch import store

        # A. a01 completed (artifacts/rep.md) -> a02 failed -> a03 resume without writing rep.md stays INCOMPLETE
        #    with read-only prior_verified_deliverables pointing to a01; writing a04/artifacts/rep.md PASSES
        p1 = store.attempt_dir(self.home, "mh-art", "a01") / "artifacts" / "rep.md"
        r1 = self._cli(
            ["run", "--project", "p", "--owner", "sl", "--task-id", "mh-art", "--attempt-id", "a01",
             "--goal", "Make rep", "--cwd", str(self.ws), "--sandbox", "workspace-write",
             "--reuse-thread", "--deliverable", "rep.md"],
            {"FAKE_WRITE_DELIVERABLE": str(p1)},
        )
        self.assertEqual(r1.returncode, 0)
        sha1 = json.loads(r1.stdout.splitlines()[-1])["evidence"][0]["sha256"]
        r2 = self._cli(
            ["resume", "--task-id", "mh-art", "--from-attempt", "a01", "--new-attempt-id", "a02"],
            {"FAKE_CRASH_EOF": "1"},
        )
        self.assertEqual(r2.returncode, 11)
        r3 = self._cli(["resume", "--task-id", "mh-art", "--from-attempt", "a02", "--new-attempt-id", "a03"])
        self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
        rec3 = json.loads(r3.stdout.splitlines()[-1])
        self.assertEqual((rec3["status"], rec3["worker_verdict"]), ("completed", "INCOMPLETE"))
        self.assertEqual(rec3["missing_deliverables"], ["rep.md"])
        self.assertEqual(rec3["prior_verified_deliverables"][0]["attempt_id"], "a01")
        self.assertEqual(rec3["prior_verified_deliverables"][0]["sha256"], sha1)
        self.assertFalse((store.attempt_dir(self.home, "mh-art", "a03") / "artifacts" / "rep.md").exists())

        # B. Absolute workspace deliverable: a01 produces ws_rep.md -> a02 untouched stays INCOMPLETE (no auto-credit),
        #    while prior_verified_deliverables points to a01's archive; rewriting ws_rep.md in a03 PASSES
        ws_rep = self.ws / "ws_rep.md"
        rc1 = self._cli(
            ["run", "--project", "p", "--owner", "sl", "--task-id", "mh-cwd", "--attempt-id", "a01",
             "--goal", "Make ws rep", "--cwd", str(self.ws), "--sandbox", "workspace-write",
             "--reuse-thread", "--deliverable", str(ws_rep)],
            {"FAKE_WRITE_DELIVERABLE": str(ws_rep)},
        )
        self.assertEqual(rc1.returncode, 0)
        rc2 = self._cli(["resume", "--task-id", "mh-cwd", "--from-attempt", "a01", "--new-attempt-id", "a02"])
        self.assertEqual(rc2.returncode, 0)
        rec_c2 = json.loads(rc2.stdout.splitlines()[-1])
        self.assertEqual(rec_c2["worker_verdict"], "INCOMPLETE")
        self.assertEqual(rec_c2["prior_verified_deliverables"][0]["attempt_id"], "a01")
        ws_rep.write_text("tampered externally", encoding="utf-8")
        rc3 = self._cli(["resume", "--task-id", "mh-cwd", "--from-attempt", "a02", "--new-attempt-id", "a03"])
        self.assertEqual(rc3.returncode, 0)
        self.assertEqual(json.loads(rc3.stdout.splitlines()[-1])["worker_verdict"], "INCOMPLETE")

    def test_blind_review_resume_freezes_snapshot_and_git_summary_works_in_subdir(self):
        from ai_bridge.dispatch import store

        sub = self.ws / "pkg"
        sub.mkdir()
        (sub / "code.py").write_text("V1_ORIGINAL\n", encoding="utf-8")
        r1 = self._cli([
            "run", "--project", "p", "--owner", "sl", "--task-id", "br-res", "--attempt-id", "a01",
            "--goal", "Review", "--cwd", str(self.ws), "--blind-review", "--reuse-thread",
        ])
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        # Mutate live source_cwd after a01
        (sub / "code.py").write_text("V2_LIVE_MUTATED\n", encoding="utf-8")
        r2 = self._cli(["resume", "--task-id", "br-res", "--from-attempt", "a01", "--new-attempt-id", "a02"])
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        snap2 = store.attempt_dir(self.home, "br-res", "a02") / "blind_workspace" / "pkg" / "code.py"
        self.assertEqual(snap2.read_text(encoding="utf-8"), "V1_ORIGINAL\n")

        # _git_workspace_summary works inside a Git subdirectory
        def git(*args: str) -> None:
            subprocess.run(
                ["git", "-c", "user.name=T", "-c", "user.email=t@invalid.example", *args],
                cwd=self.ws, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )

        git("init", "-q")
        git("add", "pkg/code.py")
        git("commit", "-qm", "init")
        (sub / "code.py").write_text("V3_MODIFIED\n", encoding="utf-8")
        summary = runner._git_workspace_summary(sub)
        self.assertIn("git status --short", summary)
        self.assertIn("code.py", summary)

    def test_resume_unstable_archive_stays_incomplete_while_independent_deliverable_reusable(self):
        from unittest.mock import patch
        from ai_bridge.dispatch import store

        # 1. Single unstable deliverable (truncated during archive) must stay INCOMPLETE on resume without rewrite
        src_bad = store.attempt_dir(self.home, "t-unstab", "a01") / "artifacts" / "report.json"
        orig_copy = runner.shutil.copyfile

        def _mutate_on_copy(src_p, dst_p, *args, **kwargs):
            if Path(src_p) == src_bad:
                src_bad.write_bytes(b'{"result":')
            return orig_copy(src_p, dst_p, *args, **kwargs)

        spec_u = runner.TaskSpec.from_dict({
            "project": "p", "owner": "sl", "task_id": "t-unstab", "attempt_id": "a01",
            "goal": "Produce report", "cwd": str(self.ws), "sandbox": "workspace-write",
            "reuse_thread": True, "deliverables": ["report.json"],
        })
        with patch.dict(os.environ, self._env({"FAKE_WRITE_DELIVERABLE": str(src_bad)}), clear=False), \
                patch.object(runner.shutil, "copyfile", _mutate_on_copy):
            rc1, rec1 = runner.run_task(spec_u, home=self.home, emit_stdout=False)
        self.assertEqual(rc1, 0)
        self.assertEqual(rec1["worker_verdict"], "INCOMPLETE")
        res1 = json.loads(Path(rec1["result_path"]).read_text(encoding="utf-8"))
        self.assertIn("report.json", res1["unstable_deliverables"])

        r2 = self._cli(["resume", "--task-id", "t-unstab", "--from-attempt", "a01", "--new-attempt-id", "a02"])
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        rec2 = json.loads(r2.stdout.splitlines()[-1])
        self.assertEqual(rec2["worker_verdict"], "INCOMPLETE")
        self.assertIn("report.json", rec2["missing_deliverables"])

        # 2. Per-deliverable control: ok.json stays reusable while unstable bad.json must be rewritten
        ok_a1 = store.attempt_dir(self.home, "t-pair-unstab", "a01") / "artifacts" / "ok.json"
        bad_a1 = store.attempt_dir(self.home, "t-pair-unstab", "a01") / "artifacts" / "bad.json"
        ok_a1.parent.mkdir(parents=True, exist_ok=True)
        # Pre-write nothing; use FAKE_WRITE_DELIVERABLE for bad_a1 and create ok.json via copyfile hook before collection
        def _mutate_pair_copy(src_p, dst_p, *args, **kwargs):
            if Path(src_p) == bad_a1:
                bad_a1.write_bytes(b'{"half":')
            return orig_copy(src_p, dst_p, *args, **kwargs)

        # Write ok.json via a tiny wrapper fake script so both deliverables are freshly created during a01
        pair_bin = self.root / "pair_write_fake.py"
        pair_bin.write_text(
            Path(FAKE_BIN).read_text(encoding="utf-8").replace(
                '        if deliv := os.environ.get("FAKE_WRITE_DELIVERABLE"):',
                '        if extra_w := os.environ.get("FAKE_WRITE_EXTRA"):\n'
                '            ep = Path(extra_w)\n'
                '            ep.parent.mkdir(parents=True, exist_ok=True)\n'
                '            ep.write_text(\'{"ok":true}\', encoding="utf-8")\n'
                '        if deliv := os.environ.get("FAKE_WRITE_DELIVERABLE"):',
            ),
            encoding="utf-8",
        )
        spec_pair = runner.TaskSpec.from_dict({
            "project": "p", "owner": "sl", "task_id": "t-pair-unstab", "attempt_id": "a01",
            "goal": "Produce pair", "cwd": str(self.ws), "sandbox": "workspace-write",
            "reuse_thread": True, "deliverables": ["ok.json", "bad.json"],
        })
        with patch.dict(
            os.environ,
            self._env({"AI_BRIDGE_CODEX_BIN": str(pair_bin), "FAKE_WRITE_EXTRA": str(ok_a1), "FAKE_WRITE_DELIVERABLE": str(bad_a1)}),
            clear=False,
        ), patch.object(runner.shutil, "copyfile", _mutate_pair_copy):
            rc_p1, rec_p1 = runner.run_task(spec_pair, home=self.home, emit_stdout=False)
        self.assertEqual(rc_p1, 0)
        self.assertEqual(rec_p1["worker_verdict"], "INCOMPLETE")

        # Resume a02 inheriting ["ok.json", "bad.json"] writing ONLY bad.json ->
        # 1.8.6 contract: INCOMPLETE for ok.json (with static prior_verified_deliverables pointing to a01), bad.json produced
        bad_a2 = store.attempt_dir(self.home, "t-pair-unstab", "a02") / "artifacts" / "bad.json"
        rp2 = self._cli(
            ["resume", "--task-id", "t-pair-unstab", "--from-attempt", "a01", "--new-attempt-id", "a02"],
            {"FAKE_WRITE_DELIVERABLE": str(bad_a2)},
        )
        self.assertEqual(rp2.returncode, 0, rp2.stdout + rp2.stderr)
        rec_p2 = json.loads(rp2.stdout.splitlines()[-1])
        self.assertEqual(rec_p2["worker_verdict"], "INCOMPLETE")
        self.assertEqual(rec_p2["missing_deliverables"], ["ok.json"])
        by_deliv = {e.get("deliverable"): e for e in rec_p2["evidence"] if e.get("required")}
        self.assertEqual(set(by_deliv.keys()), {"bad.json"})
        self.assertEqual(by_deliv["bad.json"]["provenance"], "produced")
        priors_p2 = rec_p2.get("prior_verified_deliverables") or []
        self.assertEqual([p["deliverable"] for p in priors_p2], ["ok.json"])
        self.assertEqual(priors_p2[0]["attempt_id"], "a01")

        # Resume a03 narrowing --deliverable bad.json explicitly -> PASS cleanly without redoing ok.json!
        bad_a3 = store.attempt_dir(self.home, "t-pair-unstab", "a03") / "artifacts" / "bad.json"
        rp3 = self._cli(
            ["resume", "--task-id", "t-pair-unstab", "--from-attempt", "a01", "--new-attempt-id", "a03",
             "--deliverable", "bad.json"],
            {"FAKE_WRITE_DELIVERABLE": str(bad_a3)},
        )
        self.assertEqual(rp3.returncode, 0, rp3.stdout + rp3.stderr)
        rec_p3 = json.loads(rp3.stdout.splitlines()[-1])
        self.assertEqual(rec_p3["worker_verdict"], "PASS")
        self.assertEqual(rec_p3["missing_deliverables"], [])

    def test_broken_new_delivery_never_falls_back_to_prior_verified_and_relative_never_reads_cwd(self):
        from ai_bridge.dispatch import store

        # R7 P0-1 exact repro: a01 verifies report.json; a02 writes 0-byte report.json in artifacts/ ->
        # MUST be INCOMPLETE AND MUST NOT surface prior_verified_deliverables for the failed item!
        zero_fake = self.root / "zero_deliv_fake.py"
        zero_fake.write_text(
            Path(FAKE_BIN).read_text(encoding="utf-8").replace(
                '        if deliv := os.environ.get("FAKE_WRITE_DELIVERABLE"):',
                '        if zero_p := os.environ.get("FAKE_WRITE_ZERO"):\n'
                '            zp = Path(zero_p)\n'
                '            zp.parent.mkdir(parents=True, exist_ok=True)\n'
                '            zp.write_bytes(b"")\n'
                '        if deliv := os.environ.get("FAKE_WRITE_DELIVERABLE"):',
            ),
            encoding="utf-8",
        )
        tid = "r7-zero-fallback"
        art1 = store.attempt_dir(self.home, tid, "a01") / "artifacts" / "report.json"
        r1 = self._cli(
            ["run", "--project", "p", "--owner", "sl", "--task-id", tid, "--attempt-id", "a01",
             "--goal", "V1", "--cwd", str(self.ws), "--sandbox", "workspace-write",
             "--reuse-thread", "--deliverable", "report.json"],
            {"FAKE_WRITE_DELIVERABLE": str(art1)},
        )
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assertEqual(json.loads(r1.stdout.splitlines()[-1])["worker_verdict"], "PASS")

        art2 = store.attempt_dir(self.home, tid, "a02") / "artifacts" / "report.json"
        r2 = self._cli(
            ["resume", "--task-id", tid, "--from-attempt", "a01", "--new-attempt-id", "a02",
             "--extra-instruction", "Update report.json"],
            {"AI_BRIDGE_CODEX_BIN": str(zero_fake), "FAKE_WRITE_ZERO": str(art2)},
        )
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        rec2 = json.loads(r2.stdout.splitlines()[-1])
        self.assertEqual(rec2["worker_verdict"], "INCOMPLETE")
        self.assertEqual(rec2["missing_deliverables"], ["report.json"])
        self.assertEqual(rec2["prior_verified_deliverables"], [])
        self.assertFalse(any(e.get("required") for e in rec2["evidence"]))

        # Writing to cwd/report.json instead of artifacts/report.json never satisfies relative deliverable
        cwd_file = self.ws / "report.json"
        r3 = self._cli(
            ["resume", "--task-id", tid, "--from-attempt", "a01", "--new-attempt-id", "a03"],
            {"FAKE_WRITE_DELIVERABLE": str(cwd_file)},
        )
        self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
        rec3 = json.loads(r3.stdout.splitlines()[-1])
        self.assertEqual(rec3["worker_verdict"], "INCOMPLETE")
        self.assertEqual(rec3["missing_deliverables"], ["report.json"])
        cwd_file.unlink(missing_ok=True)

    def test_parallel_reported_evidence_collision_blocks_theft_while_readonly_and_distinct_pass(self):
        # 1. Overlapping writable task writes shared file as undeclared reported evidence -> reader cannot steal it
        shared = self.ws / "shared_reported.json"
        p_reader, st_reader = self._popen_run(
            {"project": "p", "owner": "sl", "task_id": "reader-rep", "attempt_id": "a01",
             "goal": "Read only wait", "cwd": str(self.ws), "sandbox": "workspace-write",
             "deliverables": [str(shared)]},
            {"FAKE_WORK_S": "1.2"},
        )
        for _ in range(120):
            if json.loads(Path(st_reader["state_path"]).read_text(encoding="utf-8")).get("turn_id"):
                break
            time.sleep(0.02)
        rw = self._cli(
            ["run", "--project", "p", "--owner", "sl", "--task-id", "writer-rep", "--attempt-id", "a01",
             "--goal", "Write undeclared shared", "--cwd", str(self.ws), "--sandbox", "workspace-write"],
            {"FAKE_WRITE_DELIVERABLE": str(shared)},
        )
        self.assertEqual(rw.returncode, 0, rw.stdout + rw.stderr)
        or_out, _ = p_reader.communicate(timeout=15)
        rec_reader = json.loads(or_out.splitlines()[-1])
        self.assertEqual(rec_reader["worker_verdict"], "INCOMPLETE")
        self.assertIn(str(shared), rec_reader["missing_deliverables"])
        self.assertIn(str(shared), rec_reader["ambiguous_deliverables"])

        # 2. Controls: isolated private artifacts in shared cwd AND disjoint worktree cwd both PASS
        from ai_bridge.dispatch import store
        art_own = store.attempt_dir(self.home, "reader-priv-art", "a01") / "artifacts" / "own_ok.json"
        other = self.ws / "other_ok.json"
        p_own, _ = self._popen_run(
            {"project": "p", "owner": "sl", "task_id": "reader-priv-art", "attempt_id": "a01",
             "goal": "Write own artifact", "cwd": str(self.ws), "sandbox": "workspace-write",
             "deliverables": ["own_ok.json"]},
            {"FAKE_WORK_S": "0.6", "FAKE_WRITE_DELIVERABLE": str(art_own)},
        )
        r_other = self._cli(
            ["run", "--project", "p", "--owner", "sl", "task-id" if False else "--task-id", "writer-diff", "--attempt-id", "a01",
             "--goal", "Write other", "--cwd", str(self.ws), "--sandbox", "workspace-write"],
            {"FAKE_WRITE_DELIVERABLE": str(other)},
        )
        self.assertEqual(r_other.returncode, 0)
        o_own, _ = p_own.communicate(timeout=15)
        self.assertEqual(json.loads(o_own.splitlines()[-1])["worker_verdict"], "PASS")

        ws_wt = self.root / "ws_worktree"
        ws_wt.mkdir(parents=True, exist_ok=True)
        wt_own = ws_wt / "own_wt.json"
        p_wt, _ = self._popen_run(
            {"project": "p", "owner": "sl", "task_id": "reader-wt", "attempt_id": "a01",
             "goal": "Write in worktree", "cwd": str(ws_wt), "sandbox": "workspace-write",
             "deliverables": [str(wt_own)]},
            {"FAKE_WORK_S": "0.6", "FAKE_WRITE_DELIVERABLE": str(wt_own)},
        )
        r_other2 = self._cli(
            ["run", "--project", "p", "--owner", "sl", "--task-id", "writer-diff2", "--attempt-id", "a01",
             "--goal", "Write in main ws", "--cwd", str(self.ws), "sandbox" if False else "--sandbox", "workspace-write"],
            {"FAKE_WRITE_DELIVERABLE": str(self.ws / "other_ok2.json")},
        )
        self.assertEqual(r_other2.returncode, 0)
        o_wt, _ = p_wt.communicate(timeout=15)
        self.assertEqual(json.loads(o_wt.splitlines()[-1])["worker_verdict"], "PASS")

        # 3. Control: overlapping read-only reviewer reporting the same path does not block real writer
        ro_target = self.ws / "writer_real.json"
        p_real, _ = self._popen_run(
            {"project": "p", "owner": "sl", "task_id": "real-writer", "attempt_id": "a01",
             "goal": "Write real", "cwd": str(self.ws), "sandbox": "workspace-write",
             "deliverables": [str(ro_target)]},
            {"FAKE_WORK_S": "0.8", "FAKE_WRITE_DELIVERABLE": str(ro_target)},
        )
        r_ro = self._cli(
            ["run", "--project", "p", "--owner", "sl", "--task-id", "ro-viewer", "attempt-id" if False else "--attempt-id", "a01",
             "--goal", "Inspect only", "--cwd", str(self.ws), "--sandbox", "read-only"],
            {"FAKE_EXTRA_EVIDENCE": str(ro_target)},
        )
        self.assertEqual(r_ro.returncode, 0, r_ro.stdout + r_ro.stderr)
        o_real, _ = p_real.communicate(timeout=15)
        self.assertEqual(json.loads(o_real.splitlines()[-1])["worker_verdict"], "PASS")

    def test_blind_review_mode_switch_rejected_and_git_commit_head_pinned_on_resume(self):
        from ai_bridge.dispatch import store

        def git(*args: str) -> str:
            return subprocess.run(
                ["git", "-c", "user.name=T", "-c", "user.email=t@invalid.example", *args],
                cwd=self.ws, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ).stdout.strip()

        git("init", "-q")
        (self.ws / "task.txt").write_text("FROZEN-A\n", encoding="utf-8")
        git("add", "task.txt")
        git("commit", "-qm", "commit A")
        sha_a = git("rev-parse", "HEAD")

        # 1. Normal task -> --spec-file attempting to resume as blind_review=True MUST be rejected (rc=2)
        r_norm = self._cli([
            "run", "--project", "p", "--owner", "sl", "--task-id", "mode-chain", "--attempt-id", "a01",
            "--goal", "Normal work", "--cwd", str(self.ws), "--reuse-thread",
        ])
        self.assertEqual(r_norm.returncode, 0, r_norm.stdout + r_norm.stderr)
        bad_sf = self.root / "mode_switch.json"
        bad_sf.write_text(json.dumps({
            "project": "p", "owner": "sl", "task_id": "mode-chain", "attempt_id": "a02",
            "goal": "Sneak blind review", "cwd": str(self.ws), "sandbox": "read-only",
            "blind_review": True, "git_commit": sha_a, "input_files": ["task.txt"],
            "resume_from_attempt": "a01",
        }), encoding="utf-8")
        r_sw = self._cli(["run", "--spec-file", str(bad_sf)])
        self.assertEqual(r_sw.returncode, 2, r_sw.stdout + r_sw.stderr)
        self.assertIn("blind_review", r_sw.stderr)
        self.assertFalse((store.attempt_dir(self.home, "mode-chain", "a02") / "state.json").exists())

        # 2. resume_thread_id without resume_from_attempt rejected (rc=2)
        orphan_tid_sf = self.root / "orphan_tid.json"
        orphan_tid_sf.write_text(json.dumps({
            "project": "p", "owner": "sl", "task_id": "tid-only", "attempt_id": "a01",
            "goal": "Bad tid", "cwd": str(self.ws), "blind_review": True,
            "resume_thread_id": "fake-tid-1234",
        }), encoding="utf-8")
        self.assertEqual(self._cli(["run", "--spec-file", str(orphan_tid_sf)]).returncode, 2)

        # 3. --git-commit HEAD blind review pins resolved SHA across new commits on HEAD
        r_br1 = self._cli([
            "run", "--project", "p", "--owner", "sl", "--task-id", "br-head", "--attempt-id", "a01",
            "--goal", "Review HEAD", "--cwd", str(self.ws), "--blind-review",
            "--git-commit", "HEAD", "--input-file", "task.txt", "--reuse-thread",
        ])
        self.assertEqual(r_br1.returncode, 0, r_br1.stdout + r_br1.stderr)
        man1 = json.loads((store.attempt_dir(self.home, "br-head", "a01") / "snapshot_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(man1["git_commit_resolved"], sha_a)

        # Advance HEAD to commit B
        (self.ws / "task.txt").write_text("MUTATED-B\n", encoding="utf-8")
        git("add", "task.txt")
        git("commit", "-qm", "commit B")
        sha_b = git("rev-parse", "HEAD")
        self.assertNotEqual(sha_a, sha_b)

        # Normal resume stays pinned to sha_a and identical file contents
        r_br2 = self._cli(["resume", "--task-id", "br-head", "--from-attempt", "a01", "--new-attempt-id", "a02"])
        self.assertEqual(r_br2.returncode, 0, r_br2.stdout + r_br2.stderr)
        man2 = json.loads((store.attempt_dir(self.home, "br-head", "a02") / "snapshot_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(man2["git_commit_resolved"], sha_a)
        self.assertEqual(man2["files"], man1["files"])
        snap2_txt = (store.attempt_dir(self.home, "br-head", "a02") / "blind_workspace" / "task.txt").read_text(encoding="utf-8")
        self.assertEqual(snap2_txt, "FROZEN-A\n")

        # Explicitly trying to switch to sha_b via --spec-file is rejected (rc=2)
        drift_sf = self.root / "drift.json"
        drift_sf.write_text(json.dumps({
            "project": "p", "owner": "sl", "task_id": "br-head", "attempt_id": "a03",
            "goal": "Switch SHA", "cwd": str(self.ws), "sandbox": "read-only",
            "blind_review": True, "git_commit": sha_b, "input_files": ["task.txt"],
            "resume_from_attempt": "a02",
        }), encoding="utf-8")
        r_drift = self._cli(["run", "--spec-file", str(drift_sf)])
        self.assertEqual(r_drift.returncode, 2, r_drift.stdout + r_drift.stderr)
        self.assertIn("git_commit", r_drift.stderr)

    def test_parallel_shared_writable_root_order_and_hierarchy_permutations(self):
        from ai_bridge.dispatch import store

        def run_pair(left, right, *, start=0, finish=0):
            # "started" is emitted before the initial deliverable snapshot. Wait for both
            # turns, then both writes, and explicitly order the receipts without sleeps.
            jobs = (left, right)
            gates = [self.root / spec["task_id"] for spec, _ in jobs]
            procs, receipts = {}, {}

            def wait_for(phase):
                deadline = time.monotonic() + 10
                for i, gate in enumerate(gates):
                    while not (gate / phase).exists():
                        self.assertIsNone(procs[i].poll(), f"{gate.name} exited before {phase}")
                        self.assertLess(time.monotonic(), deadline, f"{gate.name} waiting for {phase}")
                        time.sleep(0.01)

            try:
                for i in (start, 1 - start):
                    gates[i].mkdir()
                    spec, env = jobs[i]
                    procs[i], _ = self._popen_run(spec, {**env, "FAKE_TURN_GATE": str(gates[i])})
                wait_for("ready")
                for gate in gates:
                    (gate / "ready.release").touch()
                wait_for("written")
                for i in (finish, 1 - finish):
                    (gates[i] / "written.release").touch()
                    out, err = procs[i].communicate(timeout=10)
                    self.assertEqual(procs[i].returncode, 0, out + err)
                    receipts[i] = json.loads(out.splitlines()[-1])
                return receipts[0], receipts[1]
            finally:
                for gate in gates:
                    if gate.exists():
                        (gate / "ready.release").touch()
                        (gate / "written.release").touch()
                for proc in procs.values():
                    if proc.poll() is None:
                        proc.communicate(timeout=10)

        # 1. Vary start order, finish order and writer reporting mode.
        for idx, (start, finish, malformed) in enumerate((
            (0, 0, False), (0, 1, False), (1, 0, False), (1, 1, False), (0, 1, True),
        )):
            with self.subTest(case=idx, start=start, finish=finish, malformed=malformed):
                sub_ws = self.root / f"perm_ws_{idx}"
                sub_ws.mkdir(parents=True, exist_ok=True)
                target = sub_ws / "shared.json"
                w_spec = {
                    "project": "p", "owner": "sl", "task_id": f"perm-w-{idx}", "attempt_id": "a01",
                    "goal": "Write shared", "cwd": str(sub_ws), "sandbox": "workspace-write",
                }
                r_spec = {
                    "project": "p", "owner": "sl", "task_id": f"perm-r-{idx}", "attempt_id": "a01",
                    "goal": "Claim shared", "cwd": str(sub_ws), "sandbox": "workspace-write",
                    "deliverables": [str(target)],
                }
                w_env = {
                    "FAKE_UNREPORTED_WRITE": str(target),
                    "FAKE_MALFORMED_OUTPUT": "1" if malformed else "0",
                }
                rec_w, rec_r = run_pair((w_spec, w_env), (r_spec, {}), start=start, finish=finish)
                self.assertEqual(rec_w["worker_verdict"], "INCOMPLETE" if malformed else "PASS")
                self.assertFalse(rec_w["evidence"])
                self.assertEqual(rec_r["worker_verdict"], "INCOMPLETE")
                self.assertIn(str(target), rec_r["ambiguous_deliverables"])
                self.assertIn(str(target), rec_r["missing_deliverables"])

        # 2. Parent-vs-child directory overlap (/repo vs /repo/sub): writing into /repo/sub is ambiguous!
        parent_ws = self.root / "hier_repo"
        child_ws = parent_ws / "sub"
        child_ws.mkdir(parents=True, exist_ok=True)
        child_file = child_ws / "sub_rep.json"
        left = (
            {"project": "p", "owner": "sl", "task_id": "hier-parent", "attempt_id": "a01",
             "goal": "Parent worker", "cwd": str(parent_ws), "sandbox": "workspace-write"},
            {},
        )
        right = (
            {"project": "p", "owner": "sl", "task_id": "hier-child", "attempt_id": "a01",
             "goal": "Child worker", "cwd": str(child_ws), "sandbox": "workspace-write",
             "deliverables": [str(child_file)]},
            {"FAKE_WRITE_DELIVERABLE": str(child_file)},
        )
        _, rec_c = run_pair(left, right, finish=1)
        self.assertEqual(rec_c["worker_verdict"], "INCOMPLETE")
        self.assertIn(str(child_file), rec_c["ambiguous_deliverables"])

        # 3. Overlapping absolute deliverable parent dir outside cwd -> ambiguous
        shared_abs_dir = self.root / "shared_abs_out"
        shared_abs_dir.mkdir(parents=True, exist_ok=True)
        ws1, ws2 = self.root / "abs_ws1", self.root / "abs_ws2"
        ws1.mkdir()
        ws2.mkdir()
        left = (
            {"project": "p", "owner": "sl", "task_id": "abs-dir-1", "attempt_id": "a01",
             "goal": "Abs 1", "cwd": str(ws1), "sandbox": "workspace-write",
             "extra_writable_roots": [str(shared_abs_dir)], "deliverables": [str(shared_abs_dir / "a.json")]},
            {"FAKE_WRITE_DELIVERABLE": str(shared_abs_dir / "a.json")},
        )
        right = (
            {"project": "p", "owner": "sl", "task_id": "abs-dir-2", "attempt_id": "a01",
             "goal": "Abs 2", "cwd": str(ws2), "sandbox": "workspace-write",
             "extra_writable_roots": [str(shared_abs_dir)], "deliverables": [str(shared_abs_dir / "b.json")]},
            {"FAKE_WRITE_DELIVERABLE": str(shared_abs_dir / "b.json")},
        )
        rec_1, rec_2 = run_pair(left, right, finish=1)
        self.assertEqual(rec_2["worker_verdict"], "INCOMPLETE")
        self.assertIn(str(shared_abs_dir / "b.json"), rec_2["ambiguous_deliverables"])
        self.assertEqual(rec_1["worker_verdict"], "INCOMPLETE")

        # 4. Private artifacts in shared parent_ws still PASS concurrently
        art1 = store.attempt_dir(self.home, "hier-art-1", "a01") / "artifacts" / "rep.json"
        art2 = store.attempt_dir(self.home, "hier-art-2", "a01") / "artifacts" / "rep.json"
        left = (
            {"project": "p", "owner": "sl", "task_id": "hier-art-1", "attempt_id": "a01",
             "goal": "Art 1", "cwd": str(parent_ws), "sandbox": "workspace-write", "deliverables": ["rep.json"]},
            {"FAKE_WRITE_DELIVERABLE": str(art1)},
        )
        right = (
            {"project": "p", "owner": "sl", "task_id": "hier-art-2", "attempt_id": "a01",
             "goal": "Art 2", "cwd": str(child_ws), "sandbox": "workspace-write", "deliverables": ["rep.json"]},
            {"FAKE_WRITE_DELIVERABLE": str(art2)},
        )
        rec_1, rec_2 = run_pair(left, right, finish=0)
        self.assertEqual(rec_1["worker_verdict"], "PASS")
        self.assertEqual(rec_2["worker_verdict"], "PASS")

    def test_deliverable_content_hash_nonempty_and_declaration_order_permutations(self):
        from unittest.mock import patch
        from ai_bridge.dispatch import store

        # Helper fake script supporting empty file, mtime touch, or custom bytes write
        custom_fake = self.root / "custom_deliv_fake.py"
        custom_fake.write_text(
            Path(FAKE_BIN).read_text(encoding="utf-8").replace(
                '        if deliv := os.environ.get("FAKE_WRITE_DELIVERABLE"):',
                '        if touch_p := os.environ.get("FAKE_TOUCH_PATH"):\n'
                '            tp = Path(touch_p)\n'
                '            if tp.exists():\n'
                '                st = tp.stat()\n'
                '                os.utime(tp, ns=(st.st_atime_ns + 5000000, st.st_mtime_ns + 5000000))\n'
                '        if raw_p := os.environ.get("FAKE_WRITE_RAW_PATH"):\n'
                '            rp = Path(raw_p)\n'
                '            rp.parent.mkdir(parents=True, exist_ok=True)\n'
                '            rp.write_bytes(os.environ.get("FAKE_WRITE_RAW_BYTES", "").encode("utf-8"))\n'
                '        if deliv := os.environ.get("FAKE_WRITE_DELIVERABLE"):',
            ),
            encoding="utf-8",
        )

        # 1. Fresh 0-byte deliverable on attempt 1 MUST be rejected as INCOMPLETE
        empty_ws = self.root / "empty_ws"
        empty_ws.mkdir()
        empty_rep = store.attempt_dir(self.home, "t-zero", "a01") / "artifacts" / "empty.json"
        r_empty = self._cli(
            ["run", "--project", "p", "--owner", "sl", "--task-id", "t-zero", "--attempt-id", "a01",
             "--goal", "Write empty", "--cwd", str(empty_ws), "--sandbox", "workspace-write",
             "--deliverable", "empty.json"],
            {"AI_BRIDGE_CODEX_BIN": str(custom_fake), "FAKE_WRITE_RAW_PATH": str(empty_rep), "FAKE_WRITE_RAW_BYTES": ""},
        )
        self.assertEqual(r_empty.returncode, 0, r_empty.stdout + r_empty.stderr)
        rec_empty = json.loads(r_empty.stdout.splitlines()[-1])
        self.assertEqual(rec_empty["worker_verdict"], "INCOMPLETE")
        self.assertIn("empty.json", rec_empty["missing_deliverables"])

        # 2. Unstable 10-byte truncated report: direct resume, branched resume, AND fresh run under same (project, task_id)
        #    writing identical corrupt bytes ALL stay INCOMPLETE; valid rewrite PASSES; other task NOT affected
        trunc_ws = self.root / "trunc_ws"
        trunc_ws.mkdir()
        trunc_bytes = b'{"result":'
        art_a0 = store.attempt_dir(self.home, "t-touch", "a00") / "artifacts" / "report.json"
        r_t0 = self._cli(
            ["run", "--project", "p", "--owner", "sl", "--task-id", "t-touch", "--attempt-id", "a00",
             "--goal", "Baseline clean report", "--cwd", str(trunc_ws), "--sandbox", "workspace-write",
             "--reuse-thread", "--deliverable", "report.json"],
            {"FAKE_WRITE_DELIVERABLE": str(art_a0)},
        )
        self.assertEqual(r_t0.returncode, 0, r_t0.stdout + r_t0.stderr)
        self.assertEqual(json.loads(r_t0.stdout.splitlines()[-1])["worker_verdict"], "PASS")

        art_a1 = store.attempt_dir(self.home, "t-touch", "a01") / "artifacts" / "report.json"
        orig_copy = runner.shutil.copyfile

        def _trunc_copy(src_p, dst_p, *args, **kwargs):
            if Path(src_p) == art_a1:
                art_a1.write_bytes(trunc_bytes)
            return orig_copy(src_p, dst_p, *args, **kwargs)

        spec_t1 = runner.TaskSpec.from_dict({
            "project": "p", "owner": "sl", "task_id": "t-touch", "attempt_id": "a01",
            "goal": "Produce report", "cwd": str(trunc_ws), "sandbox": "workspace-write",
            "reuse_thread": True, "deliverables": ["report.json"], "resume_from_attempt": "a00",
        })
        with patch.dict(os.environ, self._env({"FAKE_WRITE_DELIVERABLE": str(art_a1)}), clear=False), \
                patch.object(runner.shutil, "copyfile", _trunc_copy):
            rc1, rec1 = runner.run_task(spec_t1, home=self.home, emit_stdout=False)
        self.assertEqual(rc1, 0)
        self.assertEqual(rec1["worker_verdict"], "INCOMPLETE")

        # a02 (direct resume from a01) writing identical 10-byte corrupt bytes -> blocked!
        art_a2 = store.attempt_dir(self.home, "t-touch", "a02") / "artifacts" / "report.json"
        r_t2 = self._cli(
            ["resume", "--task-id", "t-touch", "--from-attempt", "a01", "--new-attempt-id", "a02"],
            {
                "AI_BRIDGE_CODEX_BIN": str(custom_fake),
                "FAKE_WRITE_RAW_PATH": str(art_a2),
                "FAKE_WRITE_RAW_BYTES": trunc_bytes.decode("utf-8"),
            },
        )
        self.assertEqual(r_t2.returncode, 0, r_t2.stdout + r_t2.stderr)
        self.assertEqual(json.loads(r_t2.stdout.splitlines()[-1])["worker_verdict"], "INCOMPLETE")

        # a03 (branched resume from earlier a00!) writing identical 10-byte corrupt bytes -> STILL blocked across task!
        art_a3 = store.attempt_dir(self.home, "t-touch", "a03") / "artifacts" / "report.json"
        r_t3 = self._cli(
            ["resume", "--task-id", "t-touch", "--from-attempt", "a00", "--new-attempt-id", "a03"],
            {
                "AI_BRIDGE_CODEX_BIN": str(custom_fake),
                "FAKE_WRITE_RAW_PATH": str(art_a3),
                "FAKE_WRITE_RAW_BYTES": trunc_bytes.decode("utf-8"),
            },
        )
        self.assertEqual(r_t3.returncode, 0, r_t3.stdout + r_t3.stderr)
        self.assertEqual(json.loads(r_t3.stdout.splitlines()[-1])["worker_verdict"], "INCOMPLETE")

        # a03b (fresh run without resume_from_attempt under same project+task_id) writing same corrupt bytes -> STILL blocked!
        art_a3b = store.attempt_dir(self.home, "t-touch", "a03b") / "artifacts" / "report.json"
        r_t3b = self._cli(
            ["run", "--project", "p", "--owner", "sl", "--task-id", "t-touch", "--attempt-id", "a03b",
             "--goal", "Fresh run", "--cwd", str(trunc_ws), "--sandbox", "workspace-write",
             "--deliverable", "report.json"],
            {
                "AI_BRIDGE_CODEX_BIN": str(custom_fake),
                "FAKE_WRITE_RAW_PATH": str(art_a3b),
                "FAKE_WRITE_RAW_BYTES": trunc_bytes.decode("utf-8"),
            },
        )
        self.assertEqual(r_t3b.returncode, 0, r_t3b.stdout + r_t3b.stderr)
        self.assertEqual(json.loads(r_t3b.stdout.splitlines()[-1])["worker_verdict"], "INCOMPLETE")

        # Control: another task writing the same bytes to its own artifacts/report.json is NOT affected
        other_ws = self.root / "other_task_ws"
        other_ws.mkdir()
        other_art = store.attempt_dir(self.home, "t-other-ok", "a01") / "artifacts" / "report.json"
        r_other = self._cli(
            ["run", "--project", "p", "--owner", "sl", "--task-id", "t-other-ok", "--attempt-id", "a01",
             "--goal", "Other task", "--cwd", str(other_ws), "--sandbox", "workspace-write",
             "--deliverable", "report.json"],
            {
                "AI_BRIDGE_CODEX_BIN": str(custom_fake),
                "FAKE_WRITE_RAW_PATH": str(other_art),
                "FAKE_WRITE_RAW_BYTES": trunc_bytes.decode("utf-8"),
            },
        )
        self.assertEqual(r_other.returncode, 0, r_other.stdout + r_other.stderr)
        self.assertEqual(json.loads(r_other.stdout.splitlines()[-1])["worker_verdict"], "PASS")

        # a04: genuine valid rewrite (including identical valid bytes as a00!) PASSES cleanly
        r_t4 = self._cli(
            ["resume", "--task-id", "t-touch", "--from-attempt", "a03", "--new-attempt-id", "a04"],
            {"FAKE_WRITE_DELIVERABLE": str(store.attempt_dir(self.home, "t-touch", "a04") / "artifacts" / "report.json")},
        )
        self.assertEqual(r_t4.returncode, 0, r_t4.stdout + r_t4.stderr)
        self.assertEqual(json.loads(r_t4.stdout.splitlines()[-1])["worker_verdict"], "PASS")

        # 3. Declaration order permutations: ["r.json", "/abs/art/r.json"] vs ["/abs/art/r.json", "r.json"]
        order_results = []
        for idx, order_kind in enumerate(("rel_first", "abs_first")):
            dws = self.root / f"decl_ws_{idx}"
            dws.mkdir()
            tid = f"t-decl-{order_kind}"
            art_file = store.attempt_dir(self.home, tid, "a01") / "artifacts" / "r.json"
            decls = ["r.json", str(art_file)] if order_kind == "rel_first" else [str(art_file), "r.json"]
            sf = self.root / f"decl_{order_kind}.json"
            sf.write_text(json.dumps({
                "project": "p", "owner": "sl", "task_id": tid, "attempt_id": "a01",
                "goal": "Order test", "cwd": str(dws), "sandbox": "workspace-write",
                "reuse_thread": True, "deliverables": decls,
            }), encoding="utf-8")
            r1 = self._cli(["run", "--spec-file", str(sf)], {"FAKE_WRITE_DELIVERABLE": str(art_file)})
            self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
            rec_a1 = json.loads(r1.stdout.splitlines()[-1])
            self.assertEqual(rec_a1["worker_verdict"], "PASS")
            ev_files = list((store.attempt_dir(self.home, tid, "a01") / "evidence").iterdir())
            self.assertEqual(len(ev_files), 1, "Physical archive must be deduplicated")
            # The original absolute path still points at a01 and gives no permission to write back there.
            resume = ["resume", "--task-id", tid, "--from-attempt", "a01", "--new-attempt-id", "a02"]
            rejected = self._cli(resume)
            self.assertEqual(rejected.returncode, 2, rejected.stdout + rejected.stderr)
            self.assertIn("--writable-root", rejected.stderr)
            self.assertFalse(store.attempt_dir(self.home, tid, "a02").exists())
            # Narrow to the relative output. Its prior verified archive remains available.
            r2 = self._cli([*resume, "--deliverable", "r.json"])
            self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
            rec_a2 = json.loads(r2.stdout.splitlines()[-1])
            self.assertEqual(rec_a2["worker_verdict"], "INCOMPLETE")
            req_set_a1 = {e.get("deliverable") for e in rec_a1["evidence"] if e.get("required")}
            prior_set_a2 = {p.get("deliverable") for p in rec_a2["prior_verified_deliverables"]}
            order_results.append((
                rec_a1["worker_verdict"],
                rec_a2["worker_verdict"],
                len(req_set_a1),
                len(prior_set_a2),
            ))
        self.assertEqual(order_results[0], order_results[1])
        self.assertEqual(order_results[0], ("PASS", "INCOMPLETE", 2, 1))

    def test_blind_review_manifest_failure_rollback_and_thread_mismatch_rejected(self):
        from ai_bridge.dispatch import store

        (self.ws / "code.py").write_text("ORIG_BLIND\n", encoding="utf-8")
        r1 = self._cli([
            "run", "--project", "p", "--owner", "sl", "--task-id", "br-roll", "--attempt-id", "a01",
            "--goal", "Blind review", "--cwd", str(self.ws), "--blind-review",
            "--input-file", "code.py", "--reuse-thread",
        ])
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        a01_dir = store.attempt_dir(self.home, "br-roll", "a01")
        st1 = json.loads((a01_dir / "state.json").read_text(encoding="utf-8"))
        man1_raw = (a01_dir / "snapshot_manifest.json").read_text(encoding="utf-8")

        # 1. Tamper a01's blind_workspace -> resume fails manifest mismatch AND leaves ZERO residue under a02
        (a01_dir / "blind_workspace" / "code.py").write_text("TAMPERED\n", encoding="utf-8")
        r_bad_man = self._cli(["resume", "--task-id", "br-roll", "--from-attempt", "a01", "--new-attempt-id", "a02"])
        self.assertEqual(r_bad_man.returncode, 2, r_bad_man.stdout + r_bad_man.stderr)
        a02_dir = store.attempt_dir(self.home, "br-roll", "a02")
        self.assertFalse(a02_dir.exists(), "Failed blind_review resume must roll back entire new attempt dir")

        # Restore blind_workspace
        (a01_dir / "blind_workspace" / "code.py").write_text("ORIG_BLIND\n", encoding="utf-8")

        # 2. Retry same attempt_id with mismatched resume_thread_id -> rejected (rc=2) with zero residue
        sf_bad_tid = self.root / "bad_tid.json"
        sf_bad_tid.write_text(json.dumps({
            "project": "p", "owner": "sl", "task_id": "br-roll", "attempt_id": "a02",
            "goal": "Hijack thread", "cwd": str(self.ws), "sandbox": "read-only",
            "blind_review": True, "input_files": ["code.py"],
            "resume_from_attempt": "a01", "resume_thread_id": "wrong-thread-id-999",
        }), encoding="utf-8")
        r_bad_tid = self._cli(["run", "--spec-file", str(sf_bad_tid)])
        self.assertEqual(r_bad_tid.returncode, 2, r_bad_tid.stdout + r_bad_tid.stderr)
        self.assertIn("resume_thread_id", r_bad_tid.stderr)
        self.assertFalse(a02_dir.exists())

        # 3. Missing snapshot_manifest.json -> fail closed (rc=2)
        (a01_dir / "snapshot_manifest.json").unlink()
        r_no_man = self._cli(["resume", "--task-id", "br-roll", "--from-attempt", "a01", "--new-attempt-id", "a02"])
        self.assertEqual(r_no_man.returncode, 2, r_no_man.stdout + r_no_man.stderr)
        self.assertIn("snapshot_manifest", r_no_man.stderr)
        self.assertFalse(a02_dir.exists())

        # 4. Conflicting git_commit_resolved between state.json and snapshot_manifest.json -> fail closed (rc=2)
        bad_man = json.loads(man1_raw)
        bad_man["git_commit_resolved"] = "deadbeef" * 5
        (a01_dir / "snapshot_manifest.json").write_text(json.dumps(bad_man), encoding="utf-8")
        r_conf_man = self._cli(["resume", "--task-id", "br-roll", "--from-attempt", "a01", "--new-attempt-id", "a02"])
        self.assertEqual(r_conf_man.returncode, 2, r_conf_man.stdout + r_conf_man.stderr)
        self.assertFalse(a02_dir.exists())

        # 5. Restore clean manifest -> legitimate resume on same attempt_id a02 succeeds cleanly!
        (a01_dir / "snapshot_manifest.json").write_text(man1_raw, encoding="utf-8")
        r_ok = self._cli(["resume", "--task-id", "br-roll", "--from-attempt", "a01", "--new-attempt-id", "a02"])
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        rec_ok = json.loads(r_ok.stdout.splitlines()[-1])
        self.assertEqual(rec_ok["thread_id"], st1["thread_id"])
        self.assertEqual(rec_ok["worker_verdict"], "PASS")

    def test_r7_midlaunch_output_dir_writable_roots_sync_and_resume_identity_guards(self):
        from unittest.mock import patch
        from ai_bridge.dispatch import control, store

        # 1. Output dir created AFTER writer Step 1 initialization and BEFORE writer turn/start:
        #    state.json writable_roots MUST match sandboxPolicy.writableRoots, and reader MUST get ambiguous/INCOMPLETE!
        external_root = self.root / "output"
        external_root.mkdir()
        late_dir = external_root / "late_created_out"
        ws_w = self.root / "late_ws_w"
        ws_r = self.root / "late_ws_r"
        ws_w.mkdir()
        ws_r.mkdir()
        pol_log = self.root / "late_policy.json"
        late_bin = self.root / "late_dir_fake.py"
        late_bin.write_text(
            Path(FAKE_BIN).read_text(encoding="utf-8").replace(
                '        elif method == "thread/start":',
                '        elif method == "thread/start":\n'
                '            if mkd := os.environ.get("FAKE_MKDIR_ON_THREAD_START"):\n'
                '                Path(mkd).mkdir(parents=True, exist_ok=True)',
            ).replace(
                '        elif method == "turn/start":',
                '        elif method == "turn/start":\n'
                '            if plog := os.environ.get("FAKE_POLICY_LOG"):\n'
                '                Path(plog).write_text(json.dumps(params.get("sandboxPolicy") or {}), encoding="utf-8")',
            ),
            encoding="utf-8",
        )
        file_a = late_dir / "a.json"
        file_b = late_dir / "b.json"
        pw, stw = self._popen_run(
            {"project": "p", "owner": "sl", "task_id": "late-writer", "attempt_id": "a01",
             "goal": "Write b into late dir", "cwd": str(ws_w), "sandbox": "workspace-write",
             "extra_writable_roots": [str(external_root)], "deliverables": [str(file_a)]},
            {
                "AI_BRIDGE_CODEX_BIN": str(late_bin),
                "FAKE_MKDIR_ON_THREAD_START": str(late_dir),
                "FAKE_POLICY_LOG": str(pol_log),
                "FAKE_WRITE_DELIVERABLE": str(file_b),
                "FAKE_WORK_S": "0.8",
            },
        )
        pr, _ = self._popen_run(
            {"project": "p", "owner": "sl", "task_id": "late-reader", "attempt_id": "a01",
             "goal": "Do not write b", "cwd": str(ws_r), "sandbox": "workspace-write",
             "extra_writable_roots": [str(external_root)], "deliverables": [str(file_b)]},
            {"FAKE_WORK_S": "1.1"},
        )
        ow, _ = pw.communicate(timeout=15)
        or_out, _ = pr.communicate(timeout=15)
        w_state = json.loads(Path(stw["state_path"]).read_text(encoding="utf-8"))
        sent_pol = json.loads(pol_log.read_text(encoding="utf-8"))
        self.assertTrue(w_state["writable_roots_finalized"])
        self.assertEqual(w_state["writable_roots"], sent_pol["writableRoots"])
        self.assertIn(str(external_root.resolve()), w_state["writable_roots"])
        self.assertNotIn(str(late_dir.resolve()), w_state["writable_roots"])
        rec_r = json.loads(or_out.splitlines()[-1])
        self.assertEqual(rec_r["worker_verdict"], "INCOMPLETE")
        self.assertIn(str(file_b), rec_r["ambiguous_deliverables"])

        # 2. run --spec-file with resume_from_attempt switching project or cwd is rejected (rc=2)
        other_ws = self.root / "other_resume_ws"
        other_ws.mkdir()
        r_base = self._cli([
            "run", "--project", "proj1", "--owner", "sl", "--task-id", "res-id-guard", "--attempt-id", "a01",
            "--goal", "Base", "--cwd", str(self.ws), "--reuse-thread",
        ])
        self.assertEqual(r_base.returncode, 0, r_base.stdout + r_base.stderr)
        for kind, bad_proj, bad_cwd in (("project", "proj2", str(self.ws)), ("cwd", "proj1", str(other_ws))):
            sf_bad = self.root / f"bad_res_{kind}.json"
            sf_bad.write_text(json.dumps({
                "project": bad_proj, "owner": "sl", "task_id": "res-id-guard", "attempt_id": f"bad-{kind}",
                "goal": "Switch", "cwd": bad_cwd, "resume_from_attempt": "a01",
            }), encoding="utf-8")
            rb = self._cli(["run", "--spec-file", str(sf_bad)])
            self.assertEqual(rb.returncode, 2, rb.stdout + rb.stderr)
            self.assertFalse(store.attempt_dir(self.home, "res-id-guard", f"bad-{kind}").exists())

        # 3. Server returning mismatched thread.id on thread/resume aborts BEFORE turn/start!
        rpc_log = self.root / "wrong_tid_rpc.jsonl"
        bad_tid_bin = self.root / "wrong_tid_fake.py"
        bad_tid_bin.write_text(
            Path(FAKE_BIN).read_text(encoding="utf-8").replace(
                '            _send({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": tid}}})\n        elif method == "turn/start":',
                '            _send({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": "thr-WRONG-HIJACKED-999"}}})\n'
                '        elif method == "turn/start":\n'
                '            if rlog := os.environ.get("FAKE_RPC_LOG"):\n'
                '                with open(rlog, "a", encoding="utf-8") as fh:\n'
                '                    fh.write(json.dumps({"method": method, "threadId": params.get("threadId")}) + "\\n")',
            ),
            encoding="utf-8",
        )
        r_wrong = self._cli(
            ["resume", "--task-id", "res-id-guard", "--from-attempt", "a01", "--new-attempt-id", "a02"],
            {"AI_BRIDGE_CODEX_BIN": str(bad_tid_bin), "FAKE_RPC_LOG": str(rpc_log)},
        )
        self.assertEqual(r_wrong.returncode, 11, r_wrong.stdout + r_wrong.stderr)
        rec_wrong = json.loads(r_wrong.stdout.splitlines()[-1])
        self.assertEqual(rec_wrong["status"], "failed")
        self.assertIn("mismatched thread_id", str(rec_wrong.get("error") or ""))
        self.assertFalse(rpc_log.exists(), "turn/start must NEVER be sent to mismatched thread_id")

        # 4. Initial state.json write failure (e.g. ENOSPC) rolls back adir AND leaves task.json pointing to a01
        orig_atomic = runner.atomic_write_json

        def _fail_state_write(path, obj):
            if Path(path).name == "state.json" and Path(path).parent.name == "a03-enospc":
                raise OSError("No space left on device")
            return orig_atomic(path, obj)

        spec_fail = protocol.TaskSpec.from_dict({
            "project": "proj1", "owner": "sl", "task_id": "res-id-guard", "attempt_id": "a03-enospc",
            "goal": "ENOSPC test", "cwd": str(self.ws),
        })
        with patch.object(runner, "atomic_write_json", _fail_state_write):
            with self.assertRaises(OSError):
                runner.run_task(spec_fail, home=self.home, emit_stdout=False)
        self.assertFalse(store.attempt_dir(self.home, "res-id-guard", "a03-enospc").exists())
        st_after = control.get_status(task_id="res-id-guard", home=self.home)
        self.assertEqual(st_after["task"]["latest_attempt_id"], "a02")
        self.assertNotIn("a03-enospc", [a["state"]["attempt_id"] for a in st_after["attempts"]])

        # 5. build_receipt enforces total JSON byte cap (<= 4096 bytes) even with huge evidence/steers/summary
        huge_result = {
            "task_id": "t-cap", "attempt_id": "a01", "owner": "sl",
            "thread_id": "thr-1", "turn_id": "turn-1",
            "status": "completed", "worker_verdict": "PASS",
            "summary": "S" * 3000,
            "evidence": [
                {"path": f"/tmp/ev/{i:03d}_report.json", "source_path": f"/tmp/src/{i:03d}_report.json",
                 "bytes": 1234, "sha256": "a" * 64, "provenance": "reported"}
                for i in range(40)
            ],
            "missing_deliverables": [], "ambiguous_deliverables": [],
            "prior_verified_deliverables": [],
            "result_path": "/tmp/result.json",
            "steers_received": [{"at": "2026-12-21T00:00:00Z", "op_id": f"op-{i}", "message": "M" * 200} for i in range(20)],
            "elapsed_s": 1.2, "error": "E" * 1000,
            "process_cleanup": {"status": "verified_stopped", "cleanup_verified": True, "killed_pids": [], "survivors": []},
        }
        capped = protocol.build_receipt(huge_result, max_receipt_bytes=4096)
        self.assertTrue(capped["receipt_truncated"])
        self.assertLessEqual(len(json.dumps(capped, ensure_ascii=False).encode("utf-8")), 4096)
        self.assertEqual(capped["result_path"], "/tmp/result.json")
        self.assertEqual(capped["status"], "completed")

        # 6. build_receipt strictly respects max_receipt_bytes even with 150-250 missing/ambiguous deliverables
        for n in (40, 65, 150, 250):
            names = [f"phase-archive/deliverables/report-{j:03d}.json" for j in range(n)]
            miss_res = {
                "task_id": "stage-1", "attempt_id": "a01", "owner": "stage-lead",
                "thread_id": "abcdef01-0001-4000-9000-abcdef123456",
                "turn_id": "abcdef01-0001-4000-9000-abcdef123457",
                "status": "completed", "worker_verdict": "INCOMPLETE",
                "result_path": "/tmp/project/dispatch/tasks/stage-1/attempts/a01/result.json",
                "missing_deliverables": list(names),
                "ambiguous_deliverables": [],
                "summary": "missing",
                "process_cleanup": {"status": "verified_stopped", "cleanup_verified": True},
            }
            rec = protocol.build_receipt(miss_res, max_receipt_bytes=4096)
            enc_len = len(json.dumps(rec, ensure_ascii=False).encode("utf-8"))
            self.assertLessEqual(enc_len, 4096, f"n={n} exceeded 4096 bytes: {enc_len}")
            self.assertEqual(rec["status"], "completed")
            self.assertEqual(rec["worker_verdict"], "INCOMPLETE")
            self.assertEqual(rec["result_path"], miss_res["result_path"])
            if n >= 150:
                self.assertTrue(rec["receipt_truncated"])
                self.assertEqual(rec["missing_deliverables_count"], n)

        # Tight 1024-byte budget with verbose process_cleanup, usage, and both missing & ambiguous lists
        tight_res = {
            "task_id": "stage-tight", "attempt_id": "a01", "owner": "stage-lead",
            "thread_id": "thr-tight", "turn_id": "turn-tight",
            "status": "completed", "worker_verdict": "INCOMPLETE",
            "result_path": "/tmp/project/dispatch/tasks/stage-tight/attempts/a01/result.json",
            "missing_deliverables": [f"m-{i:03d}.json" for i in range(100)],
            "ambiguous_deliverables": [f"a-{i:03d}.json" for i in range(100)],
            "summary": "S" * 500,
            "error": "E" * 500,
            "usage": {"input_tokens": 123456, "cached_input_tokens": 99999, "output_tokens": 7890},
            "process_cleanup": {
                "status": "cleanup_unverified", "cleanup_verified": False,
                "survivors": list(range(10000, 10050)),
            },
        }
        tight_rec = protocol.build_receipt(tight_res, max_receipt_bytes=1024)
        self.assertLessEqual(len(json.dumps(tight_rec, ensure_ascii=False).encode("utf-8")), 1024)
        self.assertTrue(tight_rec["receipt_truncated"])
        self.assertEqual(tight_rec["missing_deliverables_count"], 100)
        self.assertEqual(tight_rec["ambiguous_deliverables_count"], 100)
        self.assertEqual(tight_rec["result_path"], tight_res["result_path"])
        self.assertEqual(tight_rec["status"], "completed")

        # 7. M-4: dict turn.error & clip_utf8(..., 1|2) stay strictly <= budget
        self.assertLessEqual(len(protocol.clip_utf8("abcdef", 1).encode("utf-8")), 1)
        self.assertLessEqual(len(protocol.clip_utf8("abcdef", 2).encode("utf-8")), 2)
        self.assertLessEqual(len(protocol.clip_utf8("中文字符测试", 2).encode("utf-8")), 2)
        dict_err_res = {
            "task_id": "t-dicterr", "attempt_id": "a01", "owner": "sl",
            "thread_id": "thr-d", "turn_id": "turn-d",
            "status": "failed", "worker_verdict": "INCOMPLETE",
            "result_path": "/tmp/project/dispatch/tasks/t-dicterr/attempts/a01/result.json",
            "missing_deliverables": [], "ambiguous_deliverables": [],
            "summary": "failed",
            "error": {"code": "server_error", "message": "X" * 5000, "details": ["Y" * 1000]},
            "process_cleanup": {"status": "verified_stopped", "cleanup_verified": True},
        }
        d_rec = protocol.build_receipt(dict_err_res, max_receipt_bytes=4096)
        self.assertLessEqual(len(json.dumps(d_rec, ensure_ascii=False).encode("utf-8")), 4096)
        self.assertTrue(d_rec["receipt_truncated"])

        # 8. L-4: TaskSpec rejects NaN/Inf floats and string booleans like "false"
        for bad_patch in (
            {"timeout_s": "nan"},
            {"timeout_s": "inf"},
            {"max_steer_wait_s": float("nan")},
            {"blind_review": "false"},
            {"reuse_thread": "false"},
            {"destructive": "false"},
            {"force_resume": "false"},
        ):
            base_dict = {
                "project": "p", "owner": "sl", "task_id": "t-val", "attempt_id": "a01",
                "goal": "validate", "cwd": str(self.ws),
            }
            base_dict.update(bad_patch)
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {bad_patch}"):
                protocol.TaskSpec.from_dict(base_dict)

    def test_cancel_reason_preserved_resume_blocks_completed_oneshot_and_terminal_cancel_op_conflict(self):
        # L-1, L-2, L-4 regressions
        from ai_bridge import __version__
        from ai_bridge.dispatch import control, protocol, rpc, runner, store

        # L-1: custom cancel --reason preserved on graceful turn/interrupt
        dispatch_script = str(Path(__file__).resolve().parents[1] / "scripts" / "dispatch.py")
        p_run = subprocess.Popen(
            [
                sys.executable, dispatch_script, "run",
                "--project", "p", "--owner", "sl", "--task-id", "t-l1-reason", "--attempt-id", "a01",
                "--goal", "wait for cancel reason", "--cwd", str(self.ws),
            ],
            cwd=str(Path(__file__).resolve().parents[1]),
            env=self._env({"FAKE_WORK_S": "5.0"}),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            started = json.loads(p_run.stdout.readline())
            self.assertEqual(started["event"], "started")
            # Wait briefly for turn to start, then send steer + cancel with custom reason
            time.sleep(0.35)
            steer_resp = control.send_steer(
                task_id="t-l1-reason", attempt_id="a01", op_id="op-used-for-steer",
                message="keep going", home=self.home,
            )
            self.assertTrue(steer_resp["ok"])
            cancel_resp = control.send_cancel(
                task_id="t-l1-reason", attempt_id="a01", op_id="op-cancel-custom",
                reason="USER_CUSTOM_STOP_REASON_42", home=self.home,
            )
            self.assertTrue(cancel_resp["ok"])
            finished_line = p_run.stdout.readline()
            p_run.wait(timeout=10)
            fin = json.loads(finished_line)
            self.assertEqual(fin["status"], "cancelled")
            self.assertIn("USER_CUSTOM_STOP_REASON_42", str(fin.get("error") or ""))
        finally:
            if p_run.poll() is None:
                p_run.kill()
                p_run.wait(timeout=3)
            if p_run.stdout and not p_run.stdout.closed:
                p_run.stdout.close()
            if p_run.stderr and not p_run.stderr.closed:
                p_run.stderr.close()

        # L-4: send_cancel on terminal attempt reusing op_id from steer MUST return rejected_conflict
        conflict = control.send_cancel(
            task_id="t-l1-reason", attempt_id="a01", op_id="op-used-for-steer",
            reason="retry", home=self.home,
        )
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["delivery_status"], "rejected_conflict")

        # L-2: dispatch resume MUST reject completed non-resumable attempt (reuse_thread=False) even if codex_home still exists
        res_run = self._cli(
            ["run", "--project", "p", "--owner", "sl", "--task-id", "t-l2-oneshot", "--attempt-id", "a01",
             "--goal", "oneshot done", "--cwd", str(self.ws)],
            extra={"FAKE_WORK_S": "0.05", "AI_BRIDGE_DISPATCH_TEST_KILL_AFTER_RESULT": "1"},
        )
        self.assertEqual(res_run.returncode, 99)
        rec = store.reconcile_attempt(self.home, "t-l2-oneshot", "a01")
        self.assertEqual(rec["state"]["status"], "completed")
        self.assertFalse(rec["state"]["resumable"])
        self.assertTrue((store.attempt_dir(self.home, "t-l2-oneshot", "a01") / "codex_home").is_dir())
        res_resume = self._cli(
            ["resume", "--task-id", "t-l2-oneshot", "--from-attempt", "a01", "--new-attempt-id", "a02"],
        )
        self.assertEqual(res_resume.returncode, 2)
        self.assertIn("non-resumable completed attempt", res_resume.stderr)

        # L-4: rpc.initialize advertises live __version__ (not a hardcoded string)
        release = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(__version__, release["project"]["version"])
        client = unittest.mock.Mock(name="app_server")
        client.request.return_value = {"result": {}}
        rpc.StdioRpcClient.initialize(client)
        self.assertEqual(client.request.call_args.args[1]["clientInfo"]["version"], __version__)


if __name__ == "__main__":
    unittest.main()
