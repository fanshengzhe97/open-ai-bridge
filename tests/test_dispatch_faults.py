"""Offline fault-injection tests: crash points, SIGKILL+resume, process-tree cancel, and auth scrub."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from ai_bridge.dispatch import runner, store
from ai_bridge.dispatch.protocol import TaskSpec

FAKE_BIN = str(Path(__file__).resolve().with_name("fake_codex_app_server.py"))
DISPATCH_SCRIPT = str(Path(__file__).resolve().parents[1] / "scripts" / "dispatch.py")


class DispatchFaultInjectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "dispatch_home"
        self.ws = self.root / "ws"
        self.ws.mkdir(parents=True, exist_ok=True)
        self.auth = self.root / "real_auth.json"
        self.auth.write_text('{"token":"real-auth-intact"}\n', encoding="utf-8")
        self.auth_ino = self.auth.lstat().st_ino
        self.auth_size = self.auth.lstat().st_size

    def tearDown(self):
        st = self.auth.lstat()
        self.assertEqual(st.st_ino, self.auth_ino)
        self.assertEqual(st.st_size, self.auth_size)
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

    def test_sigkill_mid_turn_reconcile_and_resume_preserves_sandbox_and_repairs_torn_rollout(self):
        step1 = self.ws / "step1.txt"
        out_deliv = self.ws / "resumed_deliv.json"
        spec = {
            "project": "p", "owner": "main", "task_id": "t-crash", "attempt_id": "a01",
            "goal": "Two step job", "cwd": str(self.ws), "sandbox": "workspace-write",
            "deliverables": [str(out_deliv)],
        }
        sf = self.root / "s_crash.json"
        sf.write_text(json.dumps(spec), encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, DISPATCH_SCRIPT, "run", "--spec-file", str(sf)],
            env=self._env({"FAKE_CRASH_TORN": "1", "FAKE_STEP1_FILE": str(step1), "FAKE_WORK_S": "10.0"}),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )
        assert proc.stdout is not None
        started = json.loads(proc.stdout.readline())
        self.assertEqual(started["event"], "started")

        # Wait until step1 written & thread_id persisted, then SIGKILL entire process group
        state_path = Path(started["state_path"])
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            st = json.loads(state_path.read_text(encoding="utf-8"))
            if step1.exists() and st.get("thread_id"):
                break
            time.sleep(0.05)
        self.assertTrue(step1.exists())
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)
        proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()

        # Recover reconciles dead PID -> interrupted_unverified & scrubs auth.json without launching Codex
        rec = json.loads(self._cli(["recover"]).stdout)
        self.assertEqual(rec["interrupted_count"], 1)
        self.assertEqual(rec["running_count"], 0)
        self.assertTrue(rec["interrupted_unverified"][0]["resumable"])
        ch = state_path.parent / "codex_home"
        self.assertFalse((ch / "auth.json").exists())
        self.assertFalse((ch / "auth.json").is_symlink())

        # Explicit resume repairs torn JSONL line, restores workspace-write sandbox, and completes cleanly
        res = self._cli(
            ["resume", "--task-id", "t-crash", "--from-attempt", "a01", "--new-attempt-id", "a02", "--extra-instruction", "Finish step 2"],
            {"FAKE_WRITE_DELIVERABLE": str(out_deliv)},
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        receipt = json.loads(res.stdout.splitlines()[-1])
        self.assertEqual((receipt["status"], receipt["worker_verdict"]), ("completed", "PASS"))
        info = json.loads(out_deliv.read_text(encoding="utf-8"))
        self.assertTrue(info["resumed"])
        self.assertEqual(info["sandbox"], "workspace-write")
        self.assertTrue(info["prompt_has_resume"])

    def test_destructive_task_refuses_resume_without_force_flag(self):
        spec = {
            "project": "p", "owner": "main", "task_id": "t-destr", "attempt_id": "a01",
            "goal": "Destructive op", "cwd": str(self.ws), "destructive": True, "reuse_thread": True,
        }
        sf = self.root / "s_destr.json"
        sf.write_text(json.dumps(spec), encoding="utf-8")
        r = self._cli(["run", "--spec-file", str(sf)])
        self.assertEqual(r.returncode, 0)
        denied = self._cli(["resume", "--task-id", "t-destr", "--from-attempt", "a01", "--new-attempt-id", "a02"])
        self.assertEqual(denied.returncode, 2)
        self.assertIn("destructive", denied.stderr.lower())

    def test_crash_after_result_written_reconstructs_completed_without_rerun(self):
        r = self._cli(
            ["run", "--project", "p", "--owner", "m", "--task-id", "t-postres", "--attempt-id", "a01", "--goal", "Post result crash", "--cwd", str(self.ws)],
            {"AI_BRIDGE_DISPATCH_TEST_KILL_AFTER_RESULT": "1"},
        )
        self.assertEqual(r.returncode, 99)
        rec = json.loads(self._cli(["recover"]).stdout)
        self.assertEqual(rec["reconstructed_count"], 1)
        self.assertEqual(rec["interrupted_count"], 0)
        st = json.loads(self._cli(["status", "--task-id", "t-postres", "--attempt-id", "a01"]).stdout)
        self.assertEqual(st["state"]["status"], "completed")
        self.assertEqual(st["result"]["worker_verdict"], "PASS")

    def test_cancel_kills_direct_and_setsid_descendants_while_sibling_survives(self):
        pid_file = self.root / "tree_pids.json"
        s_kill = {
            "project": "p", "owner": "sl", "task_id": "t-kill", "attempt_id": "a01",
            "goal": "Spawn tree", "cwd": str(self.ws),
        }
        s_ok = {
            "project": "p", "owner": "sl", "task_id": "t-sib", "attempt_id": "a01",
            "goal": "Healthy sibling", "cwd": str(self.ws),
        }
        fk = self.root / "sk.json"; fk.write_text(json.dumps(s_kill), encoding="utf-8")
        fo = self.root / "so.json"; fo.write_text(json.dumps(s_ok), encoding="utf-8")

        p_kill = subprocess.Popen(
            [sys.executable, DISPATCH_SCRIPT, "run", "--spec-file", str(fk)],
            env=self._env({"FAKE_SPAWN_TREE": "1", "FAKE_PID_FILE": str(pid_file), "FAKE_WORK_S": "15.0"}),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        p_sib = subprocess.Popen(
            [sys.executable, DISPATCH_SCRIPT, "run", "--spec-file", str(fo)],
            env=self._env({"FAKE_WORK_S": "1.2"}),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            assert p_kill.stdout and p_sib.stdout
            p_kill.stdout.readline()
            p_sib.stdout.readline()

            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and not pid_file.exists():
                time.sleep(0.05)
            self.assertTrue(pid_file.exists())
            pids = json.loads(pid_file.read_text(encoding="utf-8"))

            c_out = self._cli(["cancel", "--task-id", "t-kill", "--attempt-id", "a01", "--op-id", "cancel-1"])
            self.assertEqual(c_out.returncode, 0, c_out.stdout + c_out.stderr)
            c_json = json.loads(c_out.stdout)
            self.assertTrue(c_json["ok"])

            out_k, _ = p_kill.communicate(timeout=15)
            out_s, _ = p_sib.communicate(timeout=15)
            self.assertEqual(p_kill.returncode, 13)
            self.assertEqual(json.loads(out_k.strip())["status"], "cancelled")
            # Both direct child AND setsid grandchild must be dead!
            time.sleep(0.2)
            self.assertIsNone(store.read_pid_starttime(pids["direct"]))
            self.assertIsNone(store.read_pid_starttime(pids["setsid"]))
            # Healthy sibling completed cleanly!
            self.assertEqual(p_sib.returncode, 0)
            self.assertEqual(json.loads(out_s.strip())["worker_verdict"], "PASS")
        finally:
            for p in (p_kill, p_sib):
                if p.poll() is None:
                    p.kill()
                    p.wait(timeout=5)
                if p.stdout:
                    p.stdout.close()
                if p.stderr:
                    p.stderr.close()

    def test_auth_scrub_handles_simulated_regular_file_replacement_safely(self):
        r = self._cli(
            ["run", "--project", "p", "--owner", "m", "--task-id", "t-authrep", "--attempt-id", "a01", "--goal", "Auth replace", "--cwd", str(self.ws), "--reuse-thread"],
            {"FAKE_REPLACE_AUTH": "1"},
        )
        self.assertEqual(r.returncode, 0)
        rec = json.loads(r.stdout.splitlines()[-1])
        full = json.loads(Path(rec["result_path"]).read_text(encoding="utf-8"))
        self.assertTrue(full["auth_scrub"]["auth_symlink_replaced"])
        self.assertTrue(full["auth_scrub"]["auth_scrubbed"])
        # Isolated codex_home/auth.json is gone, real auth file is completely untouched (also checked in tearDown)
        ch = Path(rec["result_path"]).parent / "codex_home"
        self.assertFalse((ch / "auth.json").exists())

    def test_direct_resume_after_sigkill_without_recover_does_not_deadlock_and_carries_artifacts(self):
        """Regression test for P0-1 (re-entrant task_lock), P1-3 (orphan server kill), P1-5 (artifacts & spec.json)."""
        from ai_bridge.dispatch import store

        step1 = self.ws / "step1_direct.txt"
        spec = {
            "project": "p", "owner": "main", "task_id": "t-direct-res", "attempt_id": "a01",
            "goal": "Direct resume without prior recover", "cwd": str(self.ws), "sandbox": "workspace-write",
            "deliverables": ["carried.txt"],
        }
        sf = self.root / "s_direct.json"
        sf.write_text(json.dumps(spec), encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, DISPATCH_SCRIPT, "run", "--spec-file", str(sf)],
            env=self._env({"FAKE_CRASH_TORN": "1", "FAKE_STEP1_FILE": str(step1), "FAKE_WORK_S": "10.0"}),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )
        assert proc.stdout is not None
        started = json.loads(proc.stdout.readline())
        state_p = Path(started["state_path"])
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            st = json.loads(state_p.read_text(encoding="utf-8"))
            if step1.exists() and st.get("thread_id") and st.get("server_pid"):
                break
            time.sleep(0.05)
        # Write a prior artifact in a01/artifacts to verify P1-5 carry-forward
        (state_p.parent / "artifacts" / "carried.txt").write_text("DONE_IN_A01\n", encoding="utf-8")
        srv_pid = json.loads(state_p.read_text(encoding="utf-8"))["server_pid"]
        # Kill ONLY the runner process (leaving fake app-server alive as an orphan to test P1-3!)
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)
        proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()

        # Call `resume` DIRECTLY without calling `recover` first -> must NOT deadlock on task_lock!
        # 1.8.6 contract: a02/artifacts starts EMPTY (no WIP copy), while a01/artifacts/carried.txt stays preserved on disk
        res = self._cli(
            ["resume", "--task-id", "t-direct-res", "--from-attempt", "a01", "--new-attempt-id", "a02"],
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        receipt = json.loads(res.stdout.splitlines()[-1])
        self.assertEqual((receipt["status"], receipt["worker_verdict"]), ("completed", "INCOMPLETE"))
        self.assertEqual(receipt["missing_deliverables"], ["carried.txt"])
        carried_copy = Path(receipt["result_path"]).parent / "artifacts" / "carried.txt"
        self.assertFalse(carried_copy.exists())
        self.assertTrue((state_p.parent / "artifacts" / "carried.txt").is_file())
        self.assertEqual((state_p.parent / "artifacts" / "carried.txt").read_text(encoding="utf-8"), "DONE_IN_A01\n")
        # When a resumed attempt actually produces the relative deliverable under a03/artifacts/, it passes cleanly
        a03_out = store.attempt_dir(self.home, "t-direct-res", "a03") / "artifacts" / "carried.txt"
        res3 = self._cli(
            ["resume", "--task-id", "t-direct-res", "--from-attempt", "a01", "--new-attempt-id", "a03"],
            {"FAKE_WRITE_DELIVERABLE": str(a03_out)},
        )
        self.assertEqual(res3.returncode, 0, res3.stdout + res3.stderr)
        rec3 = json.loads(res3.stdout.splitlines()[-1])
        self.assertEqual((rec3["status"], rec3["worker_verdict"]), ("completed", "PASS"))
        self.assertEqual(rec3["missing_deliverables"], [])
        # Orphan server from a01 must have been terminated during reconciliation
        time.sleep(0.1)
        self.assertIsNone(store.read_pid_starttime(srv_pid))

    def test_interactive_user_input_request_blocks_and_outside_evidence_ignored(self):
        # P1-7: non-approval interactive server request transitions immediately to blocked (rc=10)
        r_inp = self._cli(
            ["run", "--project", "p", "--owner", "m", "--task-id", "t-uinput", "--attempt-id", "a01", "--goal", "Prompt", "--cwd", str(self.ws)],
            {"FAKE_USER_INPUT_REQ": "1"},
        )
        self.assertEqual(r_inp.returncode, 10)
        rec = json.loads(r_inp.stdout.splitlines()[-1])
        self.assertEqual((rec["status"], rec["worker_verdict"]), ("blocked", "BLOCKED"))

        # P1-6: worker reporting an arbitrary host file outside workspace/artifacts is ignored
        outside = self.root / "host_secret.txt"
        outside.write_text("SECRET_HOST_BYTES", encoding="utf-8")
        r_ev = self._cli(
            ["run", "--project", "p", "--owner", "m", "--task-id", "t-oracle", "--attempt-id", "a01", "--goal", "Oracle", "--cwd", str(self.ws)],
            {"FAKE_EXTRA_EVIDENCE": str(outside)},
        )
        self.assertEqual(r_ev.returncode, 0)
        rec_ev = json.loads(r_ev.stdout.splitlines()[-1])
        self.assertFalse(any(str(outside) in e.get("path", "") or str(outside) in e.get("source_path", "") for e in rec_ev.get("evidence", [])))

    def test_cancel_during_startup_never_issues_initialize_or_turn_start(self):
        real_build = runner.build_codex_home
        real_req = runner.StdioRpcClient.request
        events: list = []

        def during_init(*a, **kw):
            c = self._cli(["cancel", "--task-id", "t-early-cancel", "--attempt-id", "a01", "--op-id", "early-1"])
            events.append((c.returncode, json.loads(c.stdout)["delivery_status"]))
            return real_build(*a, **kw)

        def observe(self_rpc, method, *a, **kw):
            events.append(method)
            return real_req(self_rpc, method, *a, **kw)

        spec = TaskSpec.from_dict({
            "project": "p", "owner": "sl", "task_id": "t-early-cancel", "attempt_id": "a01",
            "goal": "Cancel before app server", "cwd": str(self.ws),
        })
        with patch.dict(os.environ, self._env()), patch.object(runner, "build_codex_home", during_init), patch.object(runner.StdioRpcClient, "request", observe):
            rc, done = runner.run_task(spec, home=self.home, emit_stdout=False)
        self.assertEqual(rc, 13)
        self.assertEqual(done["status"], "cancelled")
        self.assertEqual(events, [(0, "cancel_requested")])

    def test_io_error_during_close_records_failed_state_and_scrubs_auth(self):
        rep = self.ws / "report.json"
        spec = TaskSpec.from_dict({
            "project": "p", "owner": "sl", "task_id": "t-ioerr", "attempt_id": "a01",
            "goal": "I/O error at close", "cwd": str(self.ws), "sandbox": "workspace-write", "deliverables": [str(rep)],
        })
        with patch.dict(os.environ, self._env({"FAKE_WRITE_DELIVERABLE": str(rep)})), patch.object(runner, "_hash_file", side_effect=OSError("simulated read error")):
            rc, done = runner.run_task(spec, home=self.home, emit_stdout=False)
        self.assertEqual(rc, 11)
        self.assertEqual(done["status"], "failed")
        self.assertEqual(done["worker_verdict"], "INCOMPLETE")
        adir = Path(done["result_path"]).parent
        self.assertTrue((adir / "result.json").exists())
        st = json.loads((adir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(st["status"], "failed")
        self.assertFalse((adir / "codex_home" / "auth.json").exists())
        self.assertFalse((adir / "codex_home" / "auth.json").is_symlink())
        rec = json.loads(self._cli(["recover"]).stdout)
        self.assertEqual(rec["running_count"], 0)

    def test_other_owner_status_query_never_consumes_recovery_list(self):
        r = self._cli(
            ["run", "--project", "p", "--owner", "A", "--task-id", "t-owner-a", "--attempt-id", "a01",
             "--goal", "Owner A crash after result", "--cwd", str(self.ws), "--reuse-thread"],
            {"AI_BRIDGE_DISPATCH_TEST_KILL_AFTER_RESULT": "1"},
        )
        self.assertEqual(r.returncode, 99)

        # Owner B checking --in-flight must NOT reconcile or hide Owner A's task
        b_inflight = json.loads(self._cli(["status", "--in-flight", "--owner", "B"]).stdout)
        self.assertEqual(b_inflight["in_flight_count"], 0)
        a_rec1 = json.loads(self._cli(["recover", "--owner", "A"]).stdout)
        a_rec2 = json.loads(self._cli(["recover", "--owner", "A"]).stdout)
        self.assertEqual(a_rec1["reconstructed_count"], 1)
        self.assertEqual(a_rec2["reconstructed_count"], 1)
        self.assertTrue(a_rec1["reconstructed_completed"][0]["resumable"])

        # After GC removes codex_home, both recover and status truthfully report resumable=False
        gc_out = json.loads(self._cli(["gc", "--ttl-hours", "0"]).stdout)
        self.assertGreaterEqual(gc_out["cleaned_count"], 1)
        a_rec3 = json.loads(self._cli(["recover", "--owner", "A"]).stdout)
        self.assertFalse(a_rec3["reconstructed_completed"][0]["resumable"])
        a_st = json.loads(self._cli(["status", "--task-id", "t-owner-a", "--attempt-id", "a01"]).stdout)
        self.assertFalse(a_st["state"]["resumable"])

    def test_crash_after_turn_start_ack_retains_durable_thread_id_for_resume(self):
        from ai_bridge.dispatch import store

        # Subprocess crashes immediately after turn/start returns (before turn_id write)
        script = (
            "import os, sys\n"
            "from ai_bridge.dispatch import cli, runner\n"
            "orig = runner.StdioRpcClient.request\n"
            "def hook(self, method, *a, **kw):\n"
            "    resp = orig(self, method, *a, **kw)\n"
            "    if method == 'turn/start':\n"
            "        os._exit(96)\n"
            "    return resp\n"
            "runner.StdioRpcClient.request = hook\n"
            "raise SystemExit(cli.main(sys.argv[1:]))\n"
        )
        crashed = subprocess.run(
            [sys.executable, "-c", script, "run", "--project", "p", "--owner", "m",
             "--task-id", "t-ackwin", "--attempt-id", "a01", "--goal", "Window", "--cwd", str(self.ws)],
            env=self._env({"PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20,
        )
        self.assertEqual(crashed.returncode, 96)
        st_before = json.loads((store.attempt_dir(self.home, "t-ackwin", "a01") / "state.json").read_text(encoding="utf-8"))
        self.assertTrue(st_before.get("thread_id"))

        rec = json.loads(self._cli(["recover"]).stdout)
        self.assertEqual(rec["interrupted_count"], 1)
        self.assertTrue(rec["interrupted_unverified"][0]["resumable"])

        res = self._cli(["resume", "--task-id", "t-ackwin", "--from-attempt", "a01", "--new-attempt-id", "a02"])
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(json.loads(res.stdout.splitlines()[-1])["status"], "completed")

    def test_multihop_resume_chain_preserves_cumulative_steers_instructions_and_valid_nonl_rollout(self):
        from ai_bridge.dispatch import store

        prompts_log = self.root / "prompts.jsonl"
        obs_bin = self.root / "obs_fake_chain.py"
        marker = '        params = msg.get("params") or {}'
        obs_bin.write_text(
            Path(FAKE_BIN).read_text(encoding="utf-8").replace(
                marker,
                marker
                + f'\n        if method == "turn/start":\n'
                + f'            with open({str(prompts_log)!r}, "a", encoding="utf-8") as _pf:\n'
                + '                _pf.write(json.dumps(params.get("input", [{}])[0].get("text", "")) + "\\n")',
            ),
            encoding="utf-8",
        )
        extra = {"AI_BRIDGE_CODEX_BIN": str(obs_bin)}

        def run_with_steer(aid: str, args: list[str], steer_msg: str):
            proc = subprocess.Popen(
                [sys.executable, DISPATCH_SCRIPT, *args],
                env=self._env({**extra, "FAKE_WORK_S": "0.6"}),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            assert proc.stdout is not None
            started = json.loads(proc.stdout.readline())
            self.assertEqual(started["event"], "started")
            st_r = self._cli(["steer", "--task-id", "t-chain", "--attempt-id", aid, "--op-id", f"op-{aid}", "--message", steer_msg], extra)
            self.assertEqual(json.loads(st_r.stdout)["delivery_status"], "delivered")
            (store.attempt_dir(self.home, "t-chain", aid) / "artifacts" / f"progress-{aid}.txt").write_text(f"stage-{aid}", encoding="utf-8")
            out, err = proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 0, out + err)

        run_with_steer("a", [
            "run", "--project", "p", "--owner", "m", "--task-id", "t-chain", "--attempt-id", "a",
            "--goal", "GOAL000", "--acceptance", "CHECK000", "--extra-rules", "RULE000",
            "--cwd", str(self.ws), "--reuse-thread",
        ], "STEER_A")
        run_with_steer("b", [
            "resume", "--task-id", "t-chain", "--from-attempt", "a", "--new-attempt-id", "b",
            "--extra-instruction", "KEEP_B",
        ], "STEER_B")

        # Also test P2-05B: valid JSON final line without trailing LF is preserved on resume
        rollout_b = next((store.attempt_dir(self.home, "t-chain", "b") / "codex_home").rglob("rollout-*.jsonl"))
        extra_rec = {"type": "event_msg", "payload": {"type": "user_message", "message": "UNIQUE_NO_LF_LINE"}}
        rollout_b.write_bytes(rollout_b.read_bytes() + json.dumps(extra_rec).encode("utf-8"))

        r_c = self._cli([
            "resume", "--task-id", "t-chain", "--from-attempt", "b", "--new-attempt-id", "c",
            "--extra-instruction", "KEEP_C",
        ], extra)
        self.assertEqual(r_c.returncode, 0, r_c.stdout + r_c.stderr)

        prompts = [json.loads(ln) for ln in prompts_log.read_text(encoding="utf-8").splitlines()]
        prompt_c = prompts[-1]
        for token in ("GOAL000", "CHECK000", "RULE000", "STEER_A", "STEER_B", "KEEP_B", "KEEP_C", "progress-a.txt", "progress-b.txt"):
            self.assertIn(token, prompt_c)
        # Strict chronological order: STEER_A (a) < KEEP_B (b start) < STEER_B (b steer) < KEEP_C (c start)
        self.assertLess(prompt_c.index("STEER_A"), prompt_c.index("KEEP_B"))
        self.assertLess(prompt_c.index("KEEP_B"), prompt_c.index("STEER_B"))
        self.assertLess(prompt_c.index("STEER_B"), prompt_c.index("KEEP_C"))
        # Read-only ancestor artifact paths printed in prompt C exist at their original ancestor attempt dirs (c/artifacts starts empty)
        adir_a = store.attempt_dir(self.home, "t-chain", "a") / "artifacts"
        adir_b = store.attempt_dir(self.home, "t-chain", "b") / "artifacts"
        adir_c = store.attempt_dir(self.home, "t-chain", "c") / "artifacts"
        self.assertIn(str((adir_a / "progress-a.txt").resolve()), prompt_c)
        self.assertIn(str((adir_b / "progress-b.txt").resolve()), prompt_c)
        self.assertFalse((adir_c / "progress-a.txt").exists())
        self.assertFalse((adir_c / "progress-b.txt").exists())
        # Valid non-LF last JSON line preserved in c's rollout copy
        rollout_c = next((store.attempt_dir(self.home, "t-chain", "c") / "codex_home").rglob("rollout-*.jsonl"))
        records_c = [json.loads(ln) for ln in rollout_c.read_text(encoding="utf-8").splitlines()]
        self.assertIn(extra_rec, records_c)

    def test_sigterm_and_sigint_cleanly_cancel_scrub_auth_unlink_socket_and_kill_tree(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(sig=sig.name):
                pid_file = self.root / f"pids_{sig.name}.json"
                sf = self.root / f"spec_{sig.name}.json"
                tid = f"t-sig-{sig.name.lower()}"
                sf.write_text(json.dumps({
                    "project": "p", "owner": "sl", "task_id": tid, "attempt_id": "a01",
                    "goal": "Signal test", "cwd": str(self.ws),
                }), encoding="utf-8")
                proc = subprocess.Popen(
                    [sys.executable, DISPATCH_SCRIPT, "run", "--spec-file", str(sf)],
                    env=self._env({"FAKE_SPAWN_TREE": "1", "FAKE_PID_FILE": str(pid_file), "FAKE_WORK_S": "15.0"}),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                try:
                    assert proc.stdout is not None
                    started = json.loads(proc.stdout.readline())
                    self.assertEqual(started["event"], "started")
                    deadline = time.monotonic() + 8.0
                    while time.monotonic() < deadline and not pid_file.exists():
                        time.sleep(0.05)
                    self.assertTrue(pid_file.exists())
                    pids = json.loads(pid_file.read_text(encoding="utf-8"))

                    proc.send_signal(sig)
                    out, err = proc.communicate(timeout=15)
                    self.assertEqual(proc.returncode, 13, out + err)
                    self.assertNotIn("Traceback", err)
                    done = json.loads(out.splitlines()[-1])
                    self.assertEqual(done["status"], "cancelled")
                    adir = Path(started["state_path"]).parent
                    self.assertFalse((adir / "codex_home" / "auth.json").exists())
                    self.assertFalse((adir / "codex_home" / "auth.json").is_symlink())
                    self.assertFalse(Path(started["control_socket"]).exists())
                    time.sleep(0.2)
                    self.assertIsNone(store.read_pid_starttime(pids["direct"]))
                    self.assertIsNone(store.read_pid_starttime(pids["setsid"]))
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                    if proc.stdout:
                        proc.stdout.close()
                    if proc.stderr:
                        proc.stderr.close()

    def test_server_request_decline_responses_cover_all_codex_methods(self):
        reply_log = self.root / "srv_replies.jsonl"
        obs_bin = self.root / "obs_srvreq_fake.py"
        src = Path(FAKE_BIN).read_text(encoding="utf-8")
        # Support custom FAKE_SRV_METHOD and log client replies to server requests
        src = src.replace(
            'method = "item/tool/requestUserInput" if os.environ.get("FAKE_USER_INPUT_REQ") == "1" else "item/commandExecution/requestApproval"',
            'method = os.environ.get("FAKE_SRV_METHOD") or ("item/tool/requestUserInput" if os.environ.get("FAKE_USER_INPUT_REQ") == "1" else "item/commandExecution/requestApproval")',
        )
        src = src.replace(
            '        method = msg.get("method")',
            f'        if "id" in msg and ("result" in msg or "error" in msg):\n'
            f'            with open({str(reply_log)!r}, "a", encoding="utf-8") as _rl:\n'
            f'                _rl.write(json.dumps(msg) + "\\n")\n'
            f'            continue\n'
            f'        method = msg.get("method")',
        )
        obs_bin.write_text(src, encoding="utf-8")

        expected_cases = [
            ("item/permissions/requestApproval", "result", {"permissions": {}}),
            ("applyPatchApproval", "result", {"decision": "abort"}),
            ("execCommandApproval", "result", {"decision": "abort"}),
            ("mcpServer/elicitation/request", "result", {"action": "decline"}),
            ("item/tool/call", "error", None),
        ]
        for idx, (m_name, field, expected_val) in enumerate(expected_cases):
            with self.subTest(method=m_name):
                reply_log.unlink(missing_ok=True)
                r = self._cli(
                    ["run", "--project", "p", "--owner", "m", "--task-id", f"t-sr-{idx}", "--attempt-id", "a01",
                     "--goal", "Req", "--cwd", str(self.ws)],
                    {"AI_BRIDGE_CODEX_BIN": str(obs_bin), "FAKE_APPROVAL": "1", "FAKE_SRV_METHOD": m_name},
                )
                self.assertEqual(r.returncode, 10, r.stdout + r.stderr)
                replies = [json.loads(ln) for ln in reply_log.read_text(encoding="utf-8").splitlines()]
                self.assertTrue(replies)
                self.assertIn(field, replies[0])
                if expected_val is not None:
                    self.assertEqual(replies[0][field], expected_val)

    def test_orphaned_setsid_grandchild_after_server_exit_killed_across_cancel_timeout_sigterm_and_env_i(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        from ai_bridge.dispatch import runner, store

        # Custom fake server that spawns BOTH a normal setsid child AND an env -i setsid child
        # inheriting stdout (so client stays open) and then exits immediately (orphaning both).
        orphan_srv = self.root / "orphan_srv.py"
        orphan_srv.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, subprocess, sys, time, uuid\n"
            "def send(o): sys.stdout.write(json.dumps(o)+'\\n'); sys.stdout.flush()\n"
            "for raw in sys.stdin:\n"
            "    raw = raw.strip()\n"
            "    if not raw: continue\n"
            "    m = json.loads(raw)\n"
            "    meth, rid = m.get('method'), m.get('id')\n"
            "    if meth == 'initialize': send({'jsonrpc':'2.0','id':rid,'result':{}})\n"
            "    elif meth == 'thread/start': send({'jsonrpc':'2.0','id':rid,'result':{'thread':{'id':'t-orph'}}})\n"
            "    elif meth == 'turn/start':\n"
            "        send({'jsonrpc':'2.0','id':rid,'result':{'turn':{'id':'turn-orph'}}})\n"
            "        p1 = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True, stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=subprocess.DEVNULL)\n"
            "        p2 = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], env={'PATH': '/usr/bin:/bin'}, start_new_session=True, stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=subprocess.DEVNULL)\n"
            "        open(os.environ['ORPHAN_PID_FILE'], 'w').write(json.dumps({'tagged': p1.pid, 'clean_env': p2.pid}))\n"
            "        os._exit(0)\n",
            encoding="utf-8",
        )

        for mode in ("cancel", "timeout", "sigterm"):
            with self.subTest(mode=mode):
                pid_file = self.root / f"orph_{mode}.json"
                sf = self.root / f"orph_{mode}_spec.json"
                tid = f"t-orph-{mode}"
                sf.write_text(json.dumps({
                    "project": "p", "owner": "sl", "task_id": tid, "attempt_id": "a01",
                    "goal": "Orphan test", "cwd": str(self.ws),
                    "timeout_s": 1.0 if mode == "timeout" else 20.0,
                }), encoding="utf-8")
                proc = subprocess.Popen(
                    [sys.executable, DISPATCH_SCRIPT, "run", "--spec-file", str(sf)],
                    env=self._env({"AI_BRIDGE_CODEX_BIN": str(orphan_srv), "ORPHAN_PID_FILE": str(pid_file)}),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                pids = {}
                try:
                    assert proc.stdout is not None
                    started = json.loads(proc.stdout.readline())
                    self.assertEqual(started["event"], "started")
                    deadline = time.monotonic() + 8.0
                    while time.monotonic() < deadline and not pid_file.exists():
                        time.sleep(0.05)
                    self.assertTrue(pid_file.exists())
                    pids = json.loads(pid_file.read_text(encoding="utf-8"))
                    # Give the fake server a brief moment to complete os._exit(0) so children truly become orphans
                    time.sleep(0.25)
                    if mode == "cancel":
                        rc_c = self._cli(["cancel", "--task-id", tid, "--attempt-id", "a01", "--op-id", "c-orph"])
                        self.assertEqual(rc_c.returncode, 0, rc_c.stdout + rc_c.stderr)
                    elif mode == "sigterm":
                        proc.send_signal(signal.SIGTERM)
                    out, err = proc.communicate(timeout=15)
                    expected_rc = 12 if mode == "timeout" else 13
                    self.assertEqual(proc.returncode, expected_rc, out + err)
                    done = json.loads(out.splitlines()[-1])
                    if sys.platform.startswith("linux"):
                        self.assertEqual(done["process_cleanup"]["status"], "verified_stopped")
                        self.assertEqual(done["process_cleanup"]["survivors"], [])
                        time.sleep(0.15)
                        for label, pid in pids.items():
                            self.assertIsNone(store.read_pid_starttime(pid), f"{mode} leaked {label} pid={pid}")
                    else:
                        # Non-Linux platforms lack PR_SET_CHILD_SUBREAPER: strictly verify degraded
                        # cleanup_unverified reporting while still terminating tagged setsid orphans.
                        self.assertEqual(done["process_cleanup"]["status"], "cleanup_unverified")
                        self.assertFalse(done["process_cleanup"]["cleanup_verified"])
                        self.assertFalse(done["process_cleanup"]["subreaper_active"])
                        time.sleep(0.15)
                        self.assertIsNone(store.read_pid_starttime(pids["tagged"]), f"{mode} leaked tagged pid={pids['tagged']}")
                finally:
                    for pid in pids.values():
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except OSError:
                            pass
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                    if proc.stdout:
                        proc.stdout.close()
                    if proc.stderr:
                        proc.stderr.close()

        # Fallback verification: when subreaper is unavailable and server dies first, report cleanup_unverified
        @contextmanager
        def _no_subreaper():
            yield False

        pid_fb = self.root / "orph_fb.json"
        spec_fb = runner.TaskSpec.from_dict({
            "project": "p", "owner": "sl", "task_id": "t-orph-unver", "attempt_id": "a01",
            "goal": "Fallback unverified", "cwd": str(self.ws), "timeout_s": 0.6,
        })
        with patch.dict(
            os.environ,
            self._env({"AI_BRIDGE_CODEX_BIN": str(orphan_srv), "ORPHAN_PID_FILE": str(pid_fb)}),
            clear=False,
        ), patch.object(runner, "child_subreaper", _no_subreaper):
            rc_fb, rec_fb = runner.run_task(spec_fb, home=self.home, emit_stdout=False)
        self.assertEqual(rc_fb, 12)
        self.assertEqual(rec_fb["process_cleanup"]["status"], "cleanup_unverified")
        self.assertFalse(rec_fb["process_cleanup"]["cleanup_verified"])
        if pid_fb.exists():
            for pid in json.loads(pid_fb.read_text(encoding="utf-8")).values():
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass

    def test_blocked_stdin_pipe_aborts_promptly_on_sigterm_sigint_and_timeout_without_delivering_turn(self):
        # Fake server replies to initialize + thread/start, then stops reading stdin so >256 KiB turn/start fills pipe
        stall_srv = self.root / "stall_stdin_srv.py"
        stall_srv.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys, time\n"
            "def send(o): sys.stdout.write(json.dumps(o)+'\\n'); sys.stdout.flush()\n"
            "seen = 0\n"
            "for raw in sys.stdin:\n"
            "    raw = raw.strip()\n"
            "    if not raw: continue\n"
            "    m = json.loads(raw)\n"
            "    meth, rid = m.get('method'), m.get('id')\n"
            "    if meth == 'initialize': send({'jsonrpc':'2.0','id':rid,'result':{}})\n"
            "    elif meth == 'thread/start':\n"
            "        send({'jsonrpc':'2.0','id':rid,'result':{'thread':{'id':'t-stall'}}})\n"
            "        open(os.environ['STALL_READY'], 'w').write('ready')\n"
            "        time.sleep(float(os.environ.get('STALL_PAUSE_S', '2.5')))\n"
            "    elif meth == 'turn/start':\n"
            "        open(os.environ['STALL_GOT_TURN'], 'w').write('got')\n"
            "        send({'jsonrpc':'2.0','id':rid,'result':{'turn':{'id':'turn-bad'}}})\n",
            encoding="utf-8",
        )
        big_goal = "X" * 300000
        for mode in ("SIGTERM", "SIGINT", "timeout"):
            with self.subTest(mode=mode):
                ready_p = self.root / f"ready_{mode}"
                got_turn_p = self.root / f"got_turn_{mode}"
                sf = self.root / f"stall_{mode}.json"
                sf.write_text(json.dumps({
                    "project": "p", "owner": "sl", "task_id": f"t-stall-{mode.lower()}", "attempt_id": "a01",
                    "goal": big_goal, "cwd": str(self.ws),
                    "timeout_s": 0.6 if mode == "timeout" else 15.0,
                }), encoding="utf-8")
                proc = subprocess.Popen(
                    [sys.executable, DISPATCH_SCRIPT, "run", "--spec-file", str(sf)],
                    env=self._env({
                        "AI_BRIDGE_CODEX_BIN": str(stall_srv),
                        "STALL_READY": str(ready_p),
                        "STALL_GOT_TURN": str(got_turn_p),
                        "STALL_PAUSE_S": "3.0",
                    }),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                try:
                    assert proc.stdout is not None
                    started = json.loads(proc.stdout.readline())
                    self.assertEqual(started["event"], "started")
                    deadline = time.monotonic() + 8.0
                    while time.monotonic() < deadline and not ready_p.exists():
                        time.sleep(0.02)
                    self.assertTrue(ready_p.exists())
                    time.sleep(0.15)  # Let runner block inside turn/start pipe write
                    t_sig = time.monotonic()
                    if mode == "SIGTERM":
                        proc.send_signal(signal.SIGTERM)
                    elif mode == "SIGINT":
                        proc.send_signal(signal.SIGINT)
                    out, err = proc.communicate(timeout=10)
                    elapsed = time.monotonic() - t_sig
                    self.assertLess(elapsed, 2.5, f"{mode} stalled too long: {elapsed:.2f}s")
                    expected_rc = 12 if mode == "timeout" else 13
                    self.assertEqual(proc.returncode, expected_rc, out + err)
                    self.assertNotIn("Traceback", err)
                    self.assertFalse(got_turn_p.exists(), f"{mode}: server should never receive full turn/start")
                    adir = Path(started["state_path"]).parent
                    self.assertFalse((adir / "codex_home" / "auth.json").exists())
                    self.assertFalse(Path(started["control_socket"]).exists())
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                    if proc.stdout:
                        proc.stdout.close()
                    if proc.stderr:
                        proc.stderr.close()

    def test_targeted_status_respects_owner_and_project_scope_without_mutating_out_of_scope_state(self):
        from ai_bridge.dispatch import store

        # Create a dead running attempt with a valid completed result.json so reconciliation would mutate running -> completed
        r = self._cli([
            "run", "--project", "projA", "--owner", "alice", "--task-id", "scoped-t", "--attempt-id", "a01",
            "--goal", "Scoped task", "--cwd", str(self.ws),
        ])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        adir = store.attempt_dir(self.home, "scoped-t", "a01")
        st_path = adir / "state.json"
        st = json.loads(st_path.read_text(encoding="utf-8"))
        st["status"] = "running"
        st["pid"] = 999999
        st["pid_starttime"] = 1
        store.atomic_write_json(st_path, st)

        # Out-of-scope queries by attempt AND by task must return empty/filtered and NOT reconcile state.json
        for args in (
            ["status", "--task-id", "scoped-t", "--attempt-id", "a01", "--owner", "bob"],
            ["status", "--task-id", "scoped-t", "--attempt-id", "a01", "--project", "projB"],
            ["status", "--task-id", "scoped-t", "--owner", "bob"],
            ["status", "--task-id", "scoped-t", "--project", "projB"],
        ):
            res = self._cli(args)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            payload = json.loads(res.stdout)
            if "--attempt-id" in args:
                self.assertFalse(payload["exists"])
                self.assertTrue(payload.get("filtered_out"))
            else:
                self.assertEqual(payload["attempts"], [])
                self.assertIsNone(payload["task"])
            # state.json MUST remain untouched as running!
            self.assertEqual(json.loads(st_path.read_text(encoding="utf-8"))["status"], "running")

        # Matching owner + project DOES reconcile running -> completed
        ok_res = self._cli(["status", "--task-id", "scoped-t", "--attempt-id", "a01", "--owner", "alice", "--project", "projA"])
        self.assertEqual(ok_res.returncode, 0, ok_res.stdout + ok_res.stderr)
        ok_payload = json.loads(ok_res.stdout)
        self.assertTrue(ok_payload["exists"])
        self.assertEqual(ok_payload["state"]["status"], "completed")
        self.assertEqual(json.loads(st_path.read_text(encoding="utf-8"))["status"], "completed")

    def test_cross_process_recover_reports_cleanup_unverified_when_runner_sigkilled_early(self):
        from ai_bridge.dispatch import store

        # Fake server that stalls before turn/start ACK and spawns an env -i setsid child
        early_srv = self.root / "early_stall_srv.py"
        early_srv.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, subprocess, sys, time\n"
            "def send(o): sys.stdout.write(json.dumps(o)+'\\n'); sys.stdout.flush()\n"
            "for raw in sys.stdin:\n"
            "    raw = raw.strip()\n"
            "    if not raw: continue\n"
            "    m = json.loads(raw)\n"
            "    meth, rid = m.get('method'), m.get('id')\n"
            "    if meth == 'initialize': send({'jsonrpc':'2.0','id':rid,'result':{}})\n"
            "    elif meth == 'thread/start': send({'jsonrpc':'2.0','id':rid,'result':{'thread':{'id':'t-early'}}})\n"
            "    elif meth == 'turn/start':\n"
            "        p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], env={'PATH': '/usr/bin:/bin'}, start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "        open(os.environ['EARLY_PID_FILE'], 'w').write(json.dumps({'srv': os.getpid(), 'child': p.pid}))\n"
            "        time.sleep(60)\n",
            encoding="utf-8",
        )
        pid_file = self.root / "early_pids.json"
        sf = self.root / "early_spec.json"
        sf.write_text(json.dumps({
            "project": "p", "owner": "sl", "task_id": "t-cross-rec", "attempt_id": "a01",
            "goal": "Early kill", "cwd": str(self.ws), "timeout_s": 30.0,
        }), encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, DISPATCH_SCRIPT, "run", "--spec-file", str(sf)],
            env=self._env({"AI_BRIDGE_CODEX_BIN": str(early_srv), "EARLY_PID_FILE": str(pid_file)}),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        pids: dict[str, int] = {}
        try:
            assert proc.stdout is not None
            started = json.loads(proc.stdout.readline())
            self.assertEqual(started["event"], "started")
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and not pid_file.exists():
                time.sleep(0.05)
            self.assertTrue(pid_file.exists())
            pids = json.loads(pid_file.read_text(encoding="utf-8"))
            # SIGKILL the runner while srv is alive and turn/start ACK never arrived
            proc.kill()
            proc.wait(timeout=5)

            rec_out = self._cli(["recover"])
            self.assertEqual(rec_out.returncode, 0, rec_out.stdout + rec_out.stderr)
            rec_json = json.loads(rec_out.stdout)
            self.assertEqual(rec_json["interrupted_count"], 1)
            item = rec_json["interrupted_unverified"][0]
            self.assertEqual(item["process_cleanup"]["status"], "cleanup_unverified")
            self.assertFalse(item["process_cleanup"]["cleanup_verified"])

            st = json.loads((store.attempt_dir(self.home, "t-cross-rec", "a01") / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(st["status"], "interrupted_unverified")
            self.assertEqual(st["process_cleanup"]["status"], "cleanup_unverified")
            self.assertFalse(st["process_cleanup"]["cleanup_verified"])
            # Server itself was killed
            time.sleep(0.15)
            self.assertIsNone(store.read_pid_starttime(pids["srv"]))
        finally:
            for pid in pids.values():
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    def test_cross_scope_same_task_id_status_order_permutations(self):
        orders = (
            ("ab", [("alice", "projA", "a01", "Goal Alice 1"), ("bob", "projB", "b01", "Goal Bob 1")]),
            ("ba", [("bob", "projB", "b01", "Goal Bob 1"), ("alice", "projA", "a01", "Goal Alice 1")]),
            ("aba", [
                ("alice", "projA", "a01", "Goal Alice 1"),
                ("bob", "projB", "b01", "Goal Bob 1"),
                ("alice", "projA", "a02", "Goal Alice 2"),
            ]),
        )
        for label, seq in orders:
            with self.subTest(order=label):
                tid = f"shared-tid-{label}"
                for owner, proj, aid, goal in seq:
                    r = self._cli([
                        "run", "--project", proj, "--owner", owner, "--task-id", tid,
                        "--attempt-id", aid, "--goal", goal, "--cwd", str(self.ws),
                    ])
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

                for owner, proj, expected_aids, expected_latest, expected_goal in (
                    (
                        "alice",
                        "projA",
                        [a for o, _, a, _ in seq if o == "alice"],
                        [a for o, _, a, _ in seq if o == "alice"][-1],
                        [g for o, _, _, g in seq if o == "alice"][-1],
                    ),
                    (
                        "bob",
                        "projB",
                        [a for o, _, a, _ in seq if o == "bob"],
                        [a for o, _, a, _ in seq if o == "bob"][-1],
                        [g for o, _, _, g in seq if o == "bob"][-1],
                    ),
                ):
                    for extra_flags in (["--owner", owner], ["--project", proj], ["--owner", owner, "--project", proj]):
                        res = self._cli(["status", "--task-id", tid, *extra_flags])
                        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                        pay = json.loads(res.stdout)
                        got_aids = [a["state"]["attempt_id"] for a in pay["attempts"]]
                        self.assertEqual(got_aids, expected_aids)
                        self.assertIsNotNone(pay["task"])
                        self.assertEqual(pay["task"]["owner"], owner)
                        self.assertEqual(pay["task"]["project"], proj)
                        self.assertEqual(pay["task"]["latest_attempt_id"], expected_latest)
                        self.assertEqual(pay["task"]["spec"]["goal"], expected_goal)

                # Unrelated third owner sees neither task nor attempts
                res_none = self._cli(["status", "--task-id", tid, "--owner", "charlie"])
                pay_none = json.loads(res_none.stdout)
                self.assertEqual(pay_none["attempts"], [])
                self.assertIsNone(pay_none["task"])

    def test_degraded_non_subreaper_alive_server_cancel_reports_cleanup_unverified(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        from ai_bridge.dispatch import protocol, runner

        @contextmanager
        def _no_subreaper():
            yield False

        spec = protocol.TaskSpec.from_dict({
            "project": "p", "owner": "sl", "task_id": "t-nosub", "attempt_id": "a01",
            "goal": "Degraded subreaper honesty", "cwd": str(self.ws),
        })
        with patch.dict(os.environ, self._env({"FAKE_WORK_S": "0.1"}), clear=False), \
                patch.object(runner, "child_subreaper", _no_subreaper):
            rc, receipt = runner.run_task(spec, home=self.home, emit_stdout=False)
        self.assertEqual(rc, 0)
        pc = receipt["process_cleanup"]
        self.assertFalse(pc["subreaper_active"])
        self.assertFalse(pc["cleanup_verified"])
        self.assertEqual(pc["status"], "cleanup_unverified")

    def test_pid_reuse_never_kills_unrelated_pgid_and_normal_exit_tears_down_once(self):
        # High-2 regressions:
        # 1. Reused root_pid (both min_starttime < actual_st AND min_starttime > actual_st where targets={})
        #    MUST NEVER receive SIGTERM/SIGKILL via killpg or kill.
        from unittest.mock import patch
        from ai_bridge.dispatch import protocol, rpc, runner

        unrelated = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True,
        )
        try:
            actual_st = rpc._pid_starttime(unrelated.pid)
            self.assertIsNotNone(actual_st)
            for bogus_st in (actual_st - 10, actual_st + 10):
                kres = rpc.kill_process_tree(
                    unrelated.pid,
                    grace_s=0.15,
                    pgid_hint=unrelated.pid,
                    min_starttime=bogus_st,
                    cross_process=True,
                )
                self.assertEqual(kres["killed_pids"], [])
                self.assertIsNone(unrelated.poll(), f"Unrelated process killed for min_starttime={bogus_st}!")
        finally:
            unrelated.kill()
            unrelated.wait(timeout=3)

        # 2. Normal runner exit calls kill_process_tree AT MOST ONCE (never double-teardown after srv.wait())
        spec = protocol.TaskSpec.from_dict({
            "project": "p", "owner": "sl", "task_id": "t-teardown-once", "attempt_id": "a01",
            "goal": "Normal exit single teardown", "cwd": str(self.ws),
        })
        calls: list[int] = []
        real_kill = runner.kill_process_tree

        def _counting_kill(*args, **kwargs):
            calls.append(args[0] if args else kwargs.get("root_pid", 0))
            return real_kill(*args, **kwargs)

        with patch.dict(os.environ, self._env({"FAKE_WORK_S": "0.05"}), clear=False), \
                patch.object(runner, "kill_process_tree", side_effect=_counting_kill):
            rc, _ = runner.run_task(spec, home=self.home, emit_stdout=False)
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1, f"Expected single teardown call on normal exit, got {calls}")

    def test_reconcile_kills_attempt_tag_orphan_even_when_server_pid_is_none(self):
        # M-1 regression: runner killed between start_app_server and state.json server_pid write
        from ai_bridge.dispatch import protocol, store

        tag = "t-m1:a01:deadbeef00112233"
        env = dict(os.environ)
        env["AI_BRIDGE_DISPATCH_ATTEMPT_TAG"] = tag
        orphan = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            env=env,
            start_new_session=True,
        )
        try:
            adir = store.attempt_dir(self.home, "t-m1", "a01")
            adir.mkdir(parents=True, exist_ok=True)
            store.atomic_write_json(adir / "state.json", {
                "schema_version": protocol.SCHEMA_VERSION,
                "task_id": "t-m1",
                "attempt_id": "a01",
                "project": "p",
                "owner": "sl",
                "status": "running",
                "pid": 99999999,
                "pid_starttime": 1,
                "server_pid": None,
                "server_pid_starttime": None,
                "attempt_tag": tag,
                "started_at": protocol.utc_now(),
            })
            rec = store.reconcile_attempt(self.home, "t-m1", "a01")
            self.assertTrue(rec["reconciled"])
            pc = rec["state"].get("process_cleanup")
            self.assertIsNotNone(pc)
            self.assertIn(orphan.pid, pc["killed_pids"])
            orphan.wait(timeout=3)
            self.assertIsNotNone(orphan.poll())
        finally:
            if orphan.poll() is None:
                orphan.kill()
                orphan.wait(timeout=3)

    def test_early_cancel_preserves_cleanup_report_and_result_write_failure_keeps_codex_home(self):
        # M-3 regressions
        from unittest.mock import patch
        from ai_bridge.dispatch import protocol, runner, store

        # 1. Early cancel preserves cleanup_unverified report when kill_process_tree reports a survivor
        spec1 = protocol.TaskSpec.from_dict({
            "project": "p", "owner": "sl", "task_id": "t-m3-early", "attempt_id": "a01",
            "goal": "Early cancel cleanup honesty", "cwd": str(self.ws),
        })
        real_start = runner.start_app_server
        real_kill = runner.kill_process_tree

        def _start_and_cancel(*args, **kwargs):
            proc = real_start(*args, **kwargs)
            os.kill(os.getpid(), signal.SIGTERM)
            return proc

        def _fake_survivor_kill(*args, **kwargs):
            res = real_kill(*args, **kwargs)
            res["survivors"] = [999999]
            res["cleanup_verified"] = False
            res["status"] = "cleanup_unverified"
            return res

        with patch.dict(os.environ, self._env({"FAKE_WORK_S": "2.0"}), clear=False), \
                patch.object(runner, "start_app_server", side_effect=_start_and_cancel), \
                patch.object(runner, "kill_process_tree", side_effect=_fake_survivor_kill):
            rc1, rec1 = runner.run_task(spec1, home=self.home, emit_stdout=False)
        self.assertEqual(rc1, 13)
        self.assertEqual(rec1["process_cleanup"]["status"], "cleanup_unverified")
        self.assertFalse(rec1["process_cleanup"]["cleanup_verified"])
        self.assertEqual(rec1["process_cleanup"]["survivors"], [999999])

        # 2. If result.json write fails (ENOSPC), outer finally MUST preserve codex_home rather than deleting it!
        spec2 = protocol.TaskSpec.from_dict({
            "project": "p", "owner": "sl", "task_id": "t-m3-enospc", "attempt_id": "a01",
            "goal": "Preserve codex_home on result write failure", "cwd": str(self.ws),
            "reuse_thread": False,
        })
        real_awj = runner.atomic_write_json

        def _fail_result_json(path, data):
            if Path(path).name == "result.json":
                raise OSError(28, "No space left on device")
            return real_awj(path, data)

        with patch.dict(os.environ, self._env({"FAKE_WORK_S": "0.05"}), clear=False), \
                patch.object(runner, "atomic_write_json", side_effect=_fail_result_json):
            with self.assertRaises(OSError):
                runner.run_task(spec2, home=self.home, emit_stdout=False)
        adir2 = store.attempt_dir(self.home, "t-m3-enospc", "a01")
        self.assertTrue((adir2 / "codex_home").is_dir(), "codex_home was deleted despite result.json write failure!")

    def test_rpc_close_unblocks_pending_request_immediately_and_step2_failure_writes_terminal_state(self):
        # M-5 & M-6 regressions
        import threading
        from unittest.mock import patch
        from ai_bridge.dispatch import protocol, rpc, runner, store

        # M-5: StdioRpcClient.close() wakes blocked request() immediately (<< timeout)
        proc = subprocess.Popen(
            [sys.executable, "-c", "import sys, time; time.sleep(10)"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        client = rpc.StdioRpcClient(proc, name="m5-test")
        try:
            err_box: list[Exception] = []
            t_start = time.monotonic()

            def _req():
                try:
                    client.request("slow/method", timeout=5.0)
                except Exception as exc:
                    err_box.append(exc)

            th = threading.Thread(target=_req)
            th.start()
            time.sleep(0.08)
            client.close()
            th.join(timeout=1.0)
            elapsed = time.monotonic() - t_start
            self.assertFalse(th.is_alive())
            self.assertLess(elapsed, 0.8, f"close() did not wake pending request promptly: {elapsed:.2f}s")
            self.assertTrue(err_box and isinstance(err_box[0], RuntimeError))
        finally:
            client.close()
            proc.kill()
            proc.wait(timeout=3)
            client.join_reader(timeout=1.0)
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
            if proc.stdout and not proc.stdout.closed:
                proc.stdout.close()

        # M-6: Step 2 _emit_line("started") BrokenPipeError must NOT leave zombie status='running'
        spec = protocol.TaskSpec.from_dict({
            "project": "p", "owner": "sl", "task_id": "t-m6-step2", "attempt_id": "a01",
            "goal": "Step 2 failure terminal cleanup", "cwd": str(self.ws),
        })
        with patch.object(runner, "_emit_line", side_effect=BrokenPipeError("stdout closed")):
            with self.assertRaises(BrokenPipeError):
                runner.run_task(spec, home=self.home, emit_stdout=True)
        adir = store.attempt_dir(self.home, "t-m6-step2", "a01")
        st = store.read_json(adir / "state.json")
        res = store.read_json(adir / "result.json")
        self.assertIsNotNone(st)
        self.assertEqual(st["status"], "failed")
        self.assertIsNotNone(res)
        self.assertEqual(res["status"], "failed")
        self.assertIn("stdout closed", str(res.get("error") or ""))

    def test_dead_unreconciled_writer_does_not_poison_subsequent_attempt_deliverables(self):
        # M-7 regression: an old crashed workspace-write task (status='running', dead PID, never recovered)
        # must be reconciled before the new task starts and MUST NOT mark the new task's deliverables ambiguous.
        from unittest.mock import patch
        from ai_bridge.dispatch import protocol, runner, store

        old_adir = store.attempt_dir(self.home, "t-old-dead", "a01")
        old_adir.mkdir(parents=True, exist_ok=True)
        store.atomic_write_json(old_adir / "state.json", {
            "schema_version": protocol.SCHEMA_VERSION,
            "task_id": "t-old-dead",
            "attempt_id": "a01",
            "project": "p",
            "owner": "sl",
            "status": "running",
            "sandbox": "workspace-write",
            "cwd": str(self.ws),
            "writable_roots": [str(self.ws)],
            "writable_roots_finalized": True,
            "pid": 99999998,
            "pid_starttime": 1,
            "started_at": "2026-12-19T00:00:00.000Z",
        })

        abs_out = self.ws / "fresh_output.md"
        spec = protocol.TaskSpec.from_dict({
            "project": "p", "owner": "sl", "task_id": "t-new-writer", "attempt_id": "a01",
            "goal": "Write fresh output cleanly", "cwd": str(self.ws),
            "sandbox": "workspace-write",
            "deliverables": [str(abs_out)],
        })
        with patch.dict(os.environ, self._env({
            "FAKE_WORK_S": "0.05",
            "FAKE_WRITE_DELIVERABLE": str(abs_out),
        }), clear=False):
            rc, receipt = runner.run_task(spec, home=self.home, emit_stdout=False)
        self.assertEqual(rc, 0)
        self.assertEqual(receipt["worker_verdict"], "PASS")
        self.assertEqual(receipt["ambiguous_deliverables"], [])
        self.assertEqual(receipt["missing_deliverables"], [])
        old_after = store.read_json(old_adir / "state.json")
        self.assertEqual(old_after["status"], "interrupted_unverified")

    def test_resume_relocates_sqlite_rollout_path_ignores_auth_and_computes_usage_delta(self):
        import shutil
        import sqlite3
        from ai_bridge.dispatch import env as disp_env, runner

        old_ch = self.home / "tasks" / "t-reloc" / "attempts" / "a01" / "codex_home"
        new_ch = self.home / "tasks" / "t-reloc" / "attempts" / "a02" / "codex_home"
        old_cwd = self.home / "tasks" / "t-reloc" / "attempts" / "a01" / "blind_workspace"
        new_cwd = self.home / "tasks" / "t-reloc" / "attempts" / "a02" / "blind_workspace"
        (old_ch / "sessions" / "2026").mkdir(parents=True, exist_ok=True)
        old_rollout = old_ch / "sessions" / "2026" / "rollout-tid-reloc.jsonl"
        line1 = json.dumps({"type": "session_meta", "payload": {"id": "tid-reloc", "multi_agent_version": "disabled"}}) + "\n"
        line2 = json.dumps({
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {"total_token_usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 10, "total_tokens": 110}},
            },
        }) + "\n"
        old_rollout.write_text(line1 + line2, encoding="utf-8")

        # Create realistic state_5.sqlite (WAL mode) and turn_metadata_1.sqlite
        st_db = old_ch / "state_5.sqlite"
        con = sqlite3.connect(str(st_db))
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, cwd TEXT NOT NULL)")
            con.execute("CREATE TABLE rollout_migration_skipped_rollouts (migration_id TEXT NOT NULL, rollout_path TEXT NOT NULL)")
            con.execute("INSERT INTO threads VALUES (?, ?, ?)", ("tid-reloc", str(old_rollout.resolve()), str(old_cwd.resolve())))
            con.execute("INSERT INTO rollout_migration_skipped_rollouts VALUES (?, ?)", ("m1", str(old_rollout.resolve())))
            con.commit()
        finally:
            con.close()

        tm_db = old_ch / "turn_metadata_1.sqlite"
        con2 = sqlite3.connect(str(tm_db))
        try:
            con2.execute("CREATE TABLE turns (id INTEGER PRIMARY KEY, rollout TEXT NOT NULL, turn_id TEXT NOT NULL)")
            con2.execute("INSERT INTO turns (rollout, turn_id) VALUES (?, ?)", (str(old_rollout.resolve()), "turn-1"))
            con2.commit()
        finally:
            con2.close()

        # Simulate copytree ignoring auth.json
        (old_ch / "auth.json").write_text('{"token":"secret"}', encoding="utf-8")
        shutil.copytree(old_ch, new_ch, symlinks=False, ignore=shutil.ignore_patterns("auth.json", "auth.json.*"))
        self.assertFalse((new_ch / "auth.json").exists())

        reloc = disp_env.relocate_codex_home_for_resume(new_ch, old_ch, old_cwd=old_cwd, new_cwd=new_cwd)
        self.assertEqual(reloc["errors"], [])
        self.assertEqual(reloc["dbs_scanned"], 2)
        self.assertGreaterEqual(reloc["rows_updated"], 4)

        expected_new_rollout = str((new_ch / "sessions" / "2026" / "rollout-tid-reloc.jsonl").resolve())
        con_chk = sqlite3.connect(str(new_ch / "state_5.sqlite"))
        try:
            r_path, r_cwd = con_chk.execute("SELECT rollout_path, cwd FROM threads WHERE id='tid-reloc'").fetchone()
            skip_path = con_chk.execute("SELECT rollout_path FROM rollout_migration_skipped_rollouts").fetchone()[0]
        finally:
            con_chk.close()
        self.assertEqual(r_path, expected_new_rollout)
        self.assertEqual(r_cwd, str(new_cwd.resolve()))
        self.assertEqual(skip_path, expected_new_rollout)

        con_tm = sqlite3.connect(str(new_ch / "turn_metadata_1.sqlite"))
        try:
            tm_roll = con_tm.execute("SELECT rollout FROM turns").fetchone()[0]
        finally:
            con_tm.close()
        self.assertEqual(tm_roll, expected_new_rollout)

        # Verify since_byte_offset + _subtract_usage incremental accounting
        pre_audit = disp_env.rollout_audit(new_ch, "tid-reloc")
        pre_bytes = pre_audit["rollout_bytes"]
        pre_usage = pre_audit["last_token_count"]["total_token_usage"]
        # Case 1: no new events -> 0 delta & 0 attempt_token_count_events
        same_audit = disp_env.rollout_audit(new_ch, "tid-reloc", since_byte_offset=pre_bytes)
        self.assertEqual(same_audit["attempt_token_count_events"], 0)
        self.assertEqual(runner._subtract_usage(same_audit["last_token_count"]["total_token_usage"], pre_usage)["total_tokens"], 0)
        # Case 2: new event appended to a02 rollout -> exact delta while a01 rollout untouched
        line3 = json.dumps({
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {"total_token_usage": {"input_tokens": 180, "cached_input_tokens": 110, "output_tokens": 35, "total_tokens": 215}},
            },
        }) + "\n"
        with (new_ch / "sessions" / "2026" / "rollout-tid-reloc.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(line3)
        post_audit = disp_env.rollout_audit(new_ch, "tid-reloc", since_byte_offset=pre_bytes)
        self.assertEqual(post_audit["token_count_events"], 2)
        self.assertEqual(post_audit["attempt_token_count_events"], 1)
        delta = runner._subtract_usage(post_audit["last_token_count"]["total_token_usage"], pre_usage)
        self.assertEqual(delta, {"input_tokens": 80, "cached_input_tokens": 70, "output_tokens": 25, "total_tokens": 105})

    def test_reconcile_missing_server_starttime_and_pidfd_signal_safety(self):
        from unittest.mock import patch
        from ai_bridge.dispatch import protocol, rpc, store

        tag = "t-null-st:a01:cafe1234567890ab"
        orphan_env = dict(os.environ)
        orphan_env["AI_BRIDGE_DISPATCH_ATTEMPT_TAG"] = tag
        unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        orphan = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=orphan_env, start_new_session=True)
        try:
            unrel_st = rpc._pid_starttime(unrelated.pid)
            self.assertIsNotNone(unrel_st)
            # Live pidfd verification rejects mismatched starttime without touching unrelated process
            self.assertFalse(rpc._send_verified_signal(unrelated.pid, unrel_st + 99999, signal.SIGTERM, cross_process=True))
            self.assertFalse(rpc._send_verified_signal(unrelated.pid, None, signal.SIGTERM, cross_process=True))
            self.assertIsNone(unrelated.poll())

            # reconcile_attempt with server_pid_starttime=None must NOT signal unrelated, MUST kill tagged orphan
            adir = store.attempt_dir(self.home, "t-null-st", "a01")
            adir.mkdir(parents=True, exist_ok=True)
            store.atomic_write_json(adir / "state.json", {
                "schema_version": protocol.SCHEMA_VERSION,
                "task_id": "t-null-st",
                "attempt_id": "a01",
                "project": "p",
                "owner": "sl",
                "status": "running",
                "pid": unrelated.pid,  # even if holder pid_starttime is missing with attempt_tag, do not trust unverified holder
                "pid_starttime": None,
                "server_pid": unrelated.pid,
                "server_pid_starttime": None,
                "attempt_tag": tag,
                "started_at": protocol.utc_now(),
            })
            rec = store.reconcile_attempt(self.home, "t-null-st", "a01")
            self.assertTrue(rec["reconciled"])
            self.assertIsNone(unrelated.poll(), "Unrelated live process was signaled despite missing server_pid_starttime!")
            orphan.wait(timeout=3)
            self.assertIsNotNone(orphan.poll())

            # kill_process_tree with exclude_pids must never invoke os.killpg
            killpg_calls = []
            with patch.object(rpc.os, "killpg", side_effect=lambda pg, sig: killpg_calls.append((pg, sig))):
                rpc.kill_process_tree(
                    unrelated.pid,
                    grace_s=0.1,
                    pgid_hint=unrelated.pid,
                    min_starttime=unrel_st,
                    exclude_pids={unrelated.pid},
                    cross_process=False,
                )
            self.assertEqual(killpg_calls, [])
            self.assertIsNone(unrelated.poll())
        finally:
            for p in (unrelated, orphan):
                if p.poll() is None:
                    p.kill()
                    p.wait(timeout=3)

    def test_build_receipt_caps_pathological_result_path_and_ids(self):
        from ai_bridge.dispatch import protocol

        for rpath in ("/" + "a" * 5000 + "/result.json", "/" + "中文路径" * 1500 + "/result.json"):
            rec = protocol.build_receipt({
                "task_id": "t-longpath",
                "attempt_id": "a01",
                "owner": "o" * 500,
                "status": "failed",
                "worker_verdict": "INCOMPLETE",
                "summary": "x" * 2000,
                "result_path": rpath,
                "missing_deliverables": [f"m_{i}.md" for i in range(100)],
                "error": {"detail": "e" * 1000},
            })
            raw = json.dumps(rec, ensure_ascii=False).encode("utf-8")
            self.assertLessEqual(len(raw), 4096)
            self.assertTrue(rec.get("receipt_truncated"))
            self.assertTrue(rec.get("result_path_truncated"))
            self.assertEqual(rec["status"], "failed")
            self.assertEqual(rec["worker_verdict"], "INCOMPLETE")

    def test_blind_snapshot_excludes_dotenv_secrets_and_recover_omits_missing_result_path(self):
        from ai_bridge.dispatch import env as disp_env, protocol, store

        ws = Path(self.tmp.name) / "env_secret_ws"
        (ws / "sub").mkdir(parents=True)
        (ws / "target.py").write_text("x = 1\n", encoding="utf-8")
        (ws / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (ws / ".env.local").write_text("SECRET=2\n", encoding="utf-8")
        (ws / "sub" / ".env.production").write_text("SECRET=3\n", encoding="utf-8")
        (ws / ".env.example").write_text("SECRET=placeholder\n", encoding="utf-8")

        adir = self.home / "tasks" / "t-dotenv" / "attempts" / "a01"
        adir.mkdir(parents=True)
        snap = disp_env.build_blind_snapshot(adir, cwd=ws)
        manifest = json.loads((adir / "snapshot_manifest.json").read_text(encoding="utf-8"))
        paths = sorted(f["path"] for f in manifest["files"])
        self.assertEqual(paths, [".env.example", "target.py"])
        self.assertFalse((snap / ".env").exists())
        self.assertFalse((snap / ".env.local").exists())
        self.assertFalse((snap / "sub" / ".env.production").exists())

        # Also verify git_commit blind snapshot excludes .env / .env.local while allowing .env.example
        subprocess.run(["git", "init", "-q"], cwd=str(ws), check=True)
        subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=str(ws), check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=str(ws), check=True)
        subprocess.run(["git", "add", "."], cwd=str(ws), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(ws), check=True)
        adir2 = self.home / "tasks" / "t-dotenv" / "attempts" / "a02"
        adir2.mkdir(parents=True)
        disp_env.build_blind_snapshot(adir2, cwd=ws, git_commit="HEAD")
        manifest2 = json.loads((adir2 / "snapshot_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(f["path"] for f in manifest2["files"]), [".env.example", "target.py"])

        # Verify recover_all returns result_exists=False and result_path=None for interrupted_unverified without result.json
        dead_adir = store.attempt_dir(self.home, "t-dead-nores", "a01")
        dead_adir.mkdir(parents=True)
        store.atomic_write_json(dead_adir / "state.json", {
            "schema_version": protocol.SCHEMA_VERSION,
            "task_id": "t-dead-nores",
            "attempt_id": "a01",
            "project": "p-rec",
            "owner": "sl",
            "status": "running",
            "pid": 99999997,
            "pid_starttime": 1,
            "result_path": str(dead_adir / "result.json"),
            "started_at": protocol.utc_now(),
        })
        rec_out = store.recover_all(self.home, project="p-rec")
        self.assertEqual(rec_out["interrupted_count"], 1)
        entry = rec_out["interrupted_unverified"][0]
        self.assertFalse(entry["result_exists"])
        self.assertIsNone(entry["result_path"])
        st_after = store.read_json(dead_adir / "state.json")
        self.assertFalse(st_after["result_exists"])
        self.assertIsNone(st_after["result_path"])

    def test_round2_audit_p1_regressions_env_relocate_and_pidfd_fallback(self):
        import errno
        import sqlite3
        from unittest.mock import patch
        from ai_bridge.dispatch import env as disp_env, rpc

        # P1-1 & P1-2: absolute --input-file under ancestor '.gemini' dir + case-insensitive & .env* exclusions
        proj = Path(self.tmp.name) / ".gemini" / "scratch" / "demo_proj"
        proj.mkdir(parents=True)
        (proj / "keep.py").write_text("OK = 1\n", encoding="utf-8")
        (proj / "Agents.md").write_text("SECRET\n", encoding="utf-8")
        (proj / "lab_log.md").write_text("SECRET\n", encoding="utf-8")
        (proj / ".envrc").write_text("SECRET\n", encoding="utf-8")
        (proj / ".env_local").write_text("SECRET\n", encoding="utf-8")
        (proj / ".env-prod").write_text("SECRET\n", encoding="utf-8")
        (proj / ".env.example").write_text("SAFE=1\n", encoding="utf-8")

        adir_wt = self.home / "tasks" / "t-r2-wt" / "attempts" / "a01"
        adir_wt.mkdir(parents=True)
        disp_env.build_blind_snapshot(adir_wt, cwd=proj, input_files=(str(proj / "keep.py"), str(proj / "Agents.md")))
        man_wt = json.loads((adir_wt / "snapshot_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual([f["path"] for f in man_wt["files"]], ["keep.py"])

        adir_all = self.home / "tasks" / "t-r2-all" / "attempts" / "a01"
        adir_all.mkdir(parents=True)
        disp_env.build_blind_snapshot(adir_all, cwd=proj)
        man_all = json.loads((adir_all / "snapshot_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(f["path"] for f in man_all["files"]), [".env.example", "keep.py"])

        # P1-3 & P1-4: WITHOUT ROWID table + nested .sqlite3 + copy_codex_home_for_resume skipping dangling/live symlinks
        old_ch = self.home / "tasks" / "t-r2-reloc" / "attempts" / "a01" / "codex_home"
        new_ch = self.home / "tasks" / "t-r2-reloc" / "attempts" / "a02" / "codex_home"
        (old_ch / "nested").mkdir(parents=True)
        (old_ch / "dangling.lnk").symlink_to("/nonexistent/target/file")
        secret_outside = Path(self.tmp.name) / "outside_secret.txt"
        secret_outside.write_text("TOP_SECRET", encoding="utf-8")
        (old_ch / "leak.lnk").symlink_to(secret_outside)
        (old_ch / "auth.json").write_text('{"k":"v"}', encoding="utf-8")

        db_wr = old_ch / "nested" / "meta.sqlite3"
        con = sqlite3.connect(str(db_wr))
        try:
            con.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, rollout_path STRING NOT NULL) WITHOUT ROWID")
            con.execute("INSERT INTO kv VALUES (?, ?)", ("t1", str((old_ch / "sessions" / "r.jsonl").resolve())))
            con.commit()
        finally:
            con.close()

        disp_env.copy_codex_home_for_resume(old_ch, new_ch)
        self.assertFalse((new_ch / "auth.json").exists())
        self.assertFalse((new_ch / "dangling.lnk").exists())
        self.assertFalse((new_ch / "leak.lnk").exists())
        reloc = disp_env.relocate_codex_home_for_resume(new_ch, old_ch)
        self.assertEqual(reloc["errors"], [])
        self.assertEqual(reloc["rows_updated"], 1)
        con_chk = sqlite3.connect(str(new_ch / "nested" / "meta.sqlite3"))
        try:
            got = con_chk.execute("SELECT rollout_path FROM kv WHERE k='t1'").fetchone()[0]
        finally:
            con_chk.close()
        self.assertEqual(got, str((new_ch / "sessions" / "r.jsonl").resolve()))

        # P1-5: _send_verified_signal self-PID guard + fallback to os.kill on ENOSYS/EPERM from pidfd_open
        self.assertFalse(rpc._send_verified_signal(os.getpid(), rpc._pid_starttime(os.getpid()), signal.SIGTERM))
        victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        try:
            vst = rpc._pid_starttime(victim.pid)
            self.assertIsNotNone(vst)
            if hasattr(rpc.os, "pidfd_open"):
                with patch.object(rpc.os, "pidfd_open", side_effect=OSError(errno.ENOSYS, "no pidfd")):
                    ok = rpc._send_verified_signal(victim.pid, vst, signal.SIGTERM, cross_process=True)
            else:
                ok = rpc._send_verified_signal(victim.pid, vst, signal.SIGTERM, cross_process=True)
            self.assertTrue(ok)
            victim.wait(timeout=3)
            self.assertIsNotNone(victim.poll())
        finally:
            if victim.poll() is None:
                victim.kill()
                victim.wait(timeout=3)


if __name__ == "__main__":
    unittest.main()
