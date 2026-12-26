"""Cross-platform and macOS compatibility unit tests (P0/P1 regression suite)."""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from unittest.mock import patch

from ai_bridge import binding, bookmarks, index, media, model, path_identity, profiles, scope, skill_links
from ai_bridge.adapters import zstd_compat
from ai_bridge.dispatch import protocol, rpc, runner, store
from scripts import hooks

ROOT = Path(__file__).resolve().parents[1]
FAKE_BIN = str(ROOT / "tests" / "fake_codex_app_server.py")


class TestMacOSCompatibility(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_macos_home_roots_do_not_block_previous_linux_projects(self):
        for platform in ("linux", "darwin"):
            with self.subTest(platform=platform), patch.object(scope.sys, "platform", platform):
                for path in ("/Users", "/Users/BridgeProject", "/System/Volumes/Data/home", "/System/Volumes/Data/Users"):
                    self.assertEqual(bool(scope._broad(path, set())), platform == "darwin", path)
                for path in ("/", "/home", "/home/qa", "/mnt", "/mnt/c", "/mnt/c/users/qa"):
                    self.assertTrue(scope._broad(path, set()), path)
                for path in ("/Users/qa/project", "/home/qa/project", "/mnt/c/users/qa/project"):
                    self.assertFalse(scope._broad(path, set()), path)
                self.assertTrue(scope._broad("/Users/qa", {"/Users/qa"}))
        with patch.object(scope.sys, "platform", "darwin"):
            for alias in ("/users", "/USERS/alice", "/system/volumes/data/users", "/System/Volumes/Data/Users/alice"):
                self.assertTrue(scope._broad(alias, set()), alias)

    def test_zstd_candidates_by_platform(self):
        with patch.object(zstd_compat.sys, "platform", "linux"):
            self.assertEqual(zstd_compat._library_candidates(), ("libzstd.so.1",))
        with patch.object(zstd_compat.sys, "platform", "darwin"), \
                patch.object(zstd_compat.ctypes.util, "find_library", return_value=None):
            cands = zstd_compat._library_candidates()
            self.assertIn("libzstd.1.dylib", cands)
            self.assertIn("/opt/homebrew/lib/libzstd.1.dylib", cands)
            self.assertIn("/usr/local/lib/libzstd.1.dylib", cands)
            self.assertIn("/opt/local/lib/libzstd.1.dylib", cands)

    def test_codex_bin_resolution_respects_env_path_and_macos_bundle(self):
        with patch.dict(os.environ, {"AI_BRIDGE_CODEX_BIN": "/custom/codex"}, clear=False):
            self.assertEqual(rpc._resolve_codex_bin(), "/custom/codex")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AI_BRIDGE_CODEX_BIN", None)
            with patch.object(rpc.shutil, "which", return_value="/usr/local/bin/codex"):
                self.assertEqual(rpc._resolve_codex_bin(), "codex")
            bundle = rpc._MACOS_CODEX_BUNDLES[0]
            with patch.object(rpc.shutil, "which", return_value=None), \
                    patch.object(rpc.sys, "platform", "darwin"), \
                    patch.object(rpc.os.path, "isfile", side_effect=lambda p: p == bundle), \
                    patch.object(rpc.os, "access", side_effect=lambda p, m: p == bundle):
                self.assertEqual(rpc._resolve_codex_bin(), bundle)
            with patch.object(rpc.shutil, "which", return_value=None), \
                    patch.object(rpc.sys, "platform", "linux"):
                self.assertEqual(rpc._resolve_codex_bin(), "codex")

    def test_resolve_hook_python_respects_override_and_linux_default(self):
        with patch.dict(os.environ, {"AI_BRIDGE_HOOK_PYTHON": "/custom/py312"}, clear=False):
            self.assertEqual(hooks.resolve_hook_python(), "/custom/py312")
        with patch.dict(os.environ, {"AI_BRIDGE_PYTHON": "/custom/ai_py312"}, clear=False):
            os.environ.pop("AI_BRIDGE_HOOK_PYTHON", None)
            self.assertEqual(hooks.resolve_hook_python(), "/custom/ai_py312")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AI_BRIDGE_HOOK_PYTHON", None)
            os.environ.pop("AI_BRIDGE_PYTHON", None)
            with patch.object(hooks.sys, "platform", "linux"):
                self.assertEqual(hooks.resolve_hook_python(), "/usr/bin/python3")

    def test_hooks_interpreter_drift_migrates_and_disables_cleanly(self):
        home = self.root / "hook_home"
        home.mkdir(mode=0o700)
        script = self.root / "scripts/handoff.py"
        script.parent.mkdir(parents=True)
        script.touch()
        old_py = "/opt/old/python3.11"
        cx = home / ".codex/hooks.json"
        ag = home / ".gemini/config/hooks.json"
        cx.parent.mkdir(parents=True)
        ag.parent.mkdir(parents=True)
        cx.write_text(json.dumps({
            "hooks": {
                "UserPromptSubmit": [{
                    "hooks": [{
                        "type": "command",
                        "command": f"{old_py} -IB {shlex.quote(str(script))} codex",
                        "timeout": 5,
                        "additionalContextLimit": 5000,
                    }]
                }],
                "Stop": [],
            }
        }), encoding="utf-8")
        ag.write_text(json.dumps({
            "ai-bridge": {
                "enabled": True,
                "PreInvocation": [{
                    "type": "command",
                    "command": f"{old_py} -IB {shlex.quote(str(script))} antigravity",
                    "timeout": 5,
                }],
            },
            "other": {"enabled": True},
        }), encoding="utf-8")

        st = hooks.manage(home, "status", script=script)
        self.assertEqual(st["codex"], "outdated")
        self.assertEqual(st["antigravity"], "outdated")

        # Enable smoothly migrates interpreter without conflict and preserves unrelated entries
        mig = hooks.manage(home, "enable", script=script)
        self.assertEqual(mig["codex"], "configured")
        self.assertEqual(mig["antigravity"], "configured")
        self.assertEqual(json.loads(cx.read_text(encoding="utf-8"))["hooks"]["Stop"], [])
        self.assertEqual(json.loads(ag.read_text(encoding="utf-8"))["other"], {"enabled": True})

        # Outdated entry can also be cleanly disabled without conflict
        cx.write_text(cx.read_text(encoding="utf-8").replace(hooks.HOOK_PYTHON, old_py), encoding="utf-8")
        ag.write_text(ag.read_text(encoding="utf-8").replace(hooks.HOOK_PYTHON, old_py), encoding="utf-8")
        off = hooks.manage(home, "disable", script=script)
        self.assertEqual(off, {"codex": "absent", "antigravity": "absent"})

    def test_hooks_accepts_python_org_framework_0775_and_rejects_python39(self):
        fake_st = os.stat_result((0o100775, 1, 1, 1, 0, 80, 100, 0, 0, 0))
        fw_path = Path("/Library/Frameworks/Python.framework/Versions/3.12/bin/python3")
        with patch.object(hooks.sys, "platform", "darwin"), \
                patch.object(Path, "resolve", return_value=fw_path), \
                patch.object(Path, "stat", return_value=fake_st), \
                patch.object(hooks.os, "access", return_value=True):
            self.assertTrue(hooks._trusted_executable(str(fw_path)))
        # Non-framework 0775 remains rejected
        other_path = Path("/tmp/other/python3")
        with patch.object(hooks.sys, "platform", "darwin"), \
                patch.object(Path, "resolve", return_value=other_path), \
                patch.object(Path, "stat", return_value=fake_st), \
                patch.object(hooks.os, "access", return_value=True):
            self.assertFalse(hooks._trusted_executable(str(other_path)))

        # Direct hooks.manage(..., action="enable") rejects Python < 3.11 (including /usr/bin/python3 on macOS)
        if sys.platform == "darwin":
            py39 = subprocess.run(
                ["/usr/bin/python3", "-c", "import sys; raise SystemExit(0 if sys.version_info < (3, 11) else 1)"],
                check=False,
            ).returncode == 0
            if py39:
                home = self.root / "py39_home"
                home.mkdir(mode=0o700)
                script = self.root / "scripts/handoff.py"
                script.parent.mkdir(parents=True, exist_ok=True)
                script.touch()
                with self.assertRaisesRegex(ValueError, "3.11"):
                    hooks.manage(home, "enable", script=script, python_bin="/usr/bin/python3")

    def test_liveness_probe_unknown_never_marks_running_attempt_interrupted(self):
        dhome = self.root / "dhome"
        adir = store.attempt_dir(dhome, "t-unk", "a01")
        adir.mkdir(parents=True, mode=0o700)
        ch = adir / "codex_home"
        ch.mkdir(mode=0o700)
        real_auth = self.root / "auth.json"
        real_auth.write_text('{"k":1}\n', encoding="utf-8")
        (ch / "auth.json").symlink_to(real_auth)
        my_pid = os.getpid()
        my_st = store.read_pid_starttime(my_pid)
        self.assertIsNotNone(my_st)
        state_obj = {
            "schema_version": protocol.SCHEMA_VERSION,
            "task_id": "t-unk",
            "attempt_id": "a01",
            "project": "p",
            "owner": "o",
            "status": "running",
            "pid": my_pid,
            "pid_starttime": my_st,
            "attempt_tag": "tag-unk",
            "sandbox": "read-only",
            "started_at": protocol.utc_now(),
        }
        store.atomic_write_json(adir / "state.json", state_obj)

        # Simulate persistent EPERM/unknown probe failure
        with patch.object(store, "probe_pid_liveness", return_value="unknown"), \
                patch.object(store, "kill_process_tree", side_effect=AssertionError("must not kill on unknown")), \
                patch.object(store, "scrub_auth", side_effect=AssertionError("must not scrub on unknown")):
            rec = store.reconcile_attempt(dhome, "t-unk", "a01")
        self.assertTrue(rec["liveness_unknown"])
        self.assertFalse(rec["reconciled"])
        self.assertEqual(store.read_json(adir / "state.json")["status"], "running")
        self.assertTrue((ch / "auth.json").is_symlink())

    def test_case_sensitive_volume_allows_distinct_case_names(self):
        with patch.object(path_identity.sys, "platform", "linux"):
            a = self.root / "Report.txt"
            b = self.root / "report.txt"
            self.assertFalse(path_identity.same_target_path(a, b))

    @unittest.skipUnless(sys.platform == "darwin", "macOS-specific APFS, sysctl, and Python 3.9 tests")
    def test_macos_apfs_deliverable_conflict_project_alias_and_home_root_guard(self):
        # 1. Verify APFS case-insensitive & NFC/NFD deliverable conflicts
        ws = self.root / "ws"
        ws.mkdir()
        if path_identity.is_case_insensitive_volume(ws):
            self.assertTrue(path_identity.same_target_path(ws / "Report.txt", ws / "report.txt"))
            nfc = unicodedata.normalize("NFC", "café.txt")
            nfd = unicodedata.normalize("NFD", "café.txt")
            self.assertNotEqual(nfc, nfd)
            self.assertTrue(path_identity.same_target_path(ws / nfc, ws / nfd))

            # Concurrent active attempt claiming Report.txt must reject report.txt with exit 21
            dhome = self.root / "disp"
            adir = store.attempt_dir(dhome, "t-a", "a01")
            adir.mkdir(parents=True, mode=0o700)
            my_pid = os.getpid()
            my_st = store.read_pid_starttime(my_pid)
            store.atomic_write_json(adir / "state.json", {
                "schema_version": protocol.SCHEMA_VERSION,
                "task_id": "t-a",
                "attempt_id": "a01",
                "project": "p",
                "owner": "o",
                "status": "running",
                "pid": my_pid,
                "pid_starttime": my_st,
                "attempt_tag": "tag-a",
                "sandbox": "workspace-write",
                "claimed_deliverables": [str(ws / "Report.txt"), str(ws / nfc)],
                "started_at": protocol.utc_now(),
            })
            for alias_name in ("report.txt", nfd):
                spec_b = protocol.TaskSpec.from_dict({
                    "project": "p",
                    "owner": "o",
                    "task_id": "t-b",
                    "attempt_id": "a01",
                    "goal": "write alias",
                    "cwd": str(ws),
                    "sandbox": "workspace-write",
                    "deliverables": [str(ws / alias_name)],
                })
                rc, payload = runner.run_task(spec_b, home=dhome, emit_stdout=False)
                self.assertEqual(rc, 21, payload)
                self.assertTrue(payload.get("deliverable_conflict"))

            # 2. Case-varied HOME rejected in extra_writable_roots
            home_str = str(Path.home().resolve())
            alt_home = home_str.upper() if home_str != home_str.upper() else home_str.lower()
            with self.assertRaisesRegex(ValueError, "broad root/home"):
                protocol.TaskSpec.from_dict({
                    "project": "p",
                    "owner": "o",
                    "task_id": "t-home",
                    "attempt_id": "a01",
                    "goal": "g",
                    "cwd": str(ws),
                    "sandbox": "workspace-write",
                    "extra_writable_roots": [alt_home],
                })

            # 3. Same directory under different case rejected across projects
            repo = self.root / "cfg"
            repo.mkdir(mode=0o700)
            wdir = self.root / "Workspace"
            wdir.mkdir()
            alt_wdir = self.root / "workspace"
            import argparse
            parser = argparse.ArgumentParser()
            profiles.configure(parser)
            profiles.run(parser.parse_args(["add", "p1", "--apply"]), repo, wdir)
            with self.assertRaisesRegex(ValueError, "工作区已登记"):
                profiles.run(parser.parse_args(["add", "p2", "--apply"]), repo, alt_wdir)

    @unittest.skipUnless(sys.platform == "darwin", "macOS dispatch clean PASS error check")
    def test_macos_normal_dispatch_pass_has_clean_top_level_error(self):
        ws = self.root / "ws_pass"
        ws.mkdir()
        dhome = self.root / "dhome_pass"
        auth = self.root / "auth_pass.json"
        auth.write_text('{"token":"t"}\n', encoding="utf-8")
        spec = protocol.TaskSpec.from_dict({
            "project": "p",
            "owner": "o",
            "task_id": "t-pass-mac",
            "attempt_id": "a01",
            "goal": "clean pass check",
            "cwd": str(ws),
            "sandbox": "read-only",
        })
        with patch.dict(os.environ, {"AI_BRIDGE_CODEX_BIN": FAKE_BIN, "AI_BRIDGE_CODEX_AUTH": str(auth)}, clear=False):
            rc, rec = runner.run_task(spec, home=dhome, emit_stdout=False)
        self.assertEqual(rc, 0, rec)
        self.assertEqual(rec["status"], "completed")
        self.assertEqual(rec["worker_verdict"], "PASS")
        self.assertIsNone(rec.get("error"))
        full = store.read_json(Path(rec["result_path"])) or {}
        self.assertIsNone(full.get("error"))
        self.assertEqual((full.get("process_cleanup") or {}).get("status"), "cleanup_unverified")
        self.assertIs((full.get("process_cleanup") or {}).get("subreaper_active"), False)

    @unittest.skipUnless(sys.platform == "darwin", "macOS Python 3.9 re-exec isolation test")
    def test_macos_system_python39_reexec_preserves_isolated_flag(self):
        if subprocess.run(
            ["/usr/bin/python3", "-c", "import sys; raise SystemExit(0 if sys.version_info < (3, 11) else 1)"],
            check=False,
        ).returncode != 0:
            self.skipTest("/usr/bin/python3 is already >= 3.11")
        env = {"HOME": str(self.root), "PATH": "/usr/bin:/bin", "PYTHONWARNINGS": "error"}
        for script_cmd in (
            ["/usr/bin/python3", "-IB", str(ROOT / "ai-bridge"), "--version"],
            ["/usr/bin/python3", "-IB", str(ROOT / "scripts/skill.py"), "status"],
            ["/usr/bin/python3", "-IB", str(ROOT / "scripts/dispatch.py"), "--help"],
        ):
            r = subprocess.run(script_cmd, env=env, text=True, capture_output=True)
            self.assertEqual(r.returncode, 0, f"{script_cmd}: {r.stdout}\n{r.stderr}")

    @unittest.skipUnless(sys.platform == "darwin", "macOS XNU sysctl process tests")
    def test_darwin_proc_inspection_live_zombie_tree_and_env_tag(self):
        from ai_bridge.dispatch import _proc_darwin

        # Simulate EPERM in sysctl -> probe_pid_stat must return ('unknown', None), NOT ('missing', None)
        class _EpermLib:
            def sysctl(self, *args):
                import ctypes
                ctypes.set_errno(errno.EPERM)
                return -1

        with patch.object(_proc_darwin, "_libc", return_value=_EpermLib()):
            self.assertEqual(_proc_darwin.probe_pid_stat(os.getpid()), ("unknown", None))

        tag = f"test-darwin-tag-{os.getpid()}-{time.time_ns()}"
        env = {**os.environ, "AI_BRIDGE_DISPATCH_ATTEMPT_TAG": tag}
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            env=env,
            start_new_session=True,
        )
        try:
            time.sleep(0.1)
            status, info = _proc_darwin.probe_pid_stat(proc.pid)
            self.assertEqual(status, "ok")
            self.assertIsNotNone(info)
            assert info is not None
            state, pgid, start_us = info
            self.assertEqual(state, "S")
            self.assertEqual(pgid, proc.pid)
            self.assertGreater(start_us, 0)
            self.assertEqual(store.read_pid_starttime(proc.pid), start_us)
            self.assertEqual(store.probe_pid_liveness(proc.pid, start_us, require_starttime=True), "alive")
            self.assertIn(proc.pid, rpc._proc_children_map().get(os.getpid(), []))
            self.assertIn(proc.pid, rpc._pgid_member_pids(proc.pid))
            self.assertIn(proc.pid, rpc._env_tag_pids(tag))
            # Spoofed argv without env var must NOT match env tag
            spoof = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)", f"AI_BRIDGE_DISPATCH_ATTEMPT_TAG={tag}"],
                env={k: v for k, v in os.environ.items() if k != "AI_BRIDGE_DISPATCH_ATTEMPT_TAG"},
                start_new_session=True,
            )
            try:
                time.sleep(0.1)
                self.assertFalse(_proc_darwin.pid_environ_has(spoof.pid, f"AI_BRIDGE_DISPATCH_ATTEMPT_TAG={tag}".encode()))
            finally:
                spoof.kill()
                spoof.wait(timeout=5)
            # Terminated but unreaped child must be reported as zombie ('Z') by pid_stat_info
            # and as dead by probe_pid_liveness / read_pid_starttime.
            proc.terminate()
            deadline = time.monotonic() + 5.0
            zinfo = None
            while time.monotonic() < deadline:
                zinfo = _proc_darwin.pid_stat_info(proc.pid)
                if zinfo is not None and zinfo[0] == "Z":
                    break
                time.sleep(0.05)
            self.assertIsNotNone(zinfo)
            assert zinfo is not None
            self.assertEqual(zinfo[0], "Z")
            self.assertEqual(zinfo[2], start_us)
            self.assertIsNone(store.read_pid_starttime(proc.pid))
            self.assertEqual(store.probe_pid_liveness(proc.pid, start_us, require_starttime=True), "dead")
            proc.wait(timeout=5)
            self.assertEqual(_proc_darwin.probe_pid_stat(proc.pid), ("missing", None))
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    @unittest.skipUnless(sys.platform == "darwin", "macOS APFS directory alias tests")
    def test_apfs_directory_alias_nested_here_search_media_and_collision(self):
        if not path_identity.is_case_insensitive_volume(self.root):
            self.skipTest("Volume is case-sensitive")
        home = self.root / "home"
        home.mkdir(mode=0o700)
        ws = self.root / "Workspace"
        nested = ws / "nested"
        sub = ws / "Sub"
        nested.mkdir(parents=True)
        sub.mkdir(parents=True)
        ws_lower = self.root / "workspace"
        nested_lower = ws_lower / "Nested"
        sub_lower = ws_lower / "sub"
        sibling = self.root / "workspace_other"
        sibling.mkdir()

        # 1. Core path_identity primitives: existing, non-existent, sibling
        self.assertTrue(path_identity.same_or_inside_path(nested, ws_lower))
        self.assertTrue(path_identity.same_or_inside_path(ws / "future_dir" / "file.txt", ws_lower))
        self.assertTrue(path_identity.same_or_inside_path(ws / "deleted_sub" / "child", ws_lower / "DELETED_SUB"))
        self.assertFalse(path_identity.same_or_inside_path(sibling, ws_lower))
        self.assertGreater(
            path_identity.matched_root_depth(sub / "file.txt", sub_lower),
            path_identity.matched_root_depth(sub / "file.txt", ws),
        )

        # 2. Register project with lowercase alias --root workspace, verify --here in Workspace & Workspace/nested
        repo_home = self.root / "shared"
        config_dir = repo_home / "config"
        config_dir.mkdir(parents=True, mode=0o700)
        env = {**os.environ, "HOME": str(home), "AI_BRIDGE_HOME": str(repo_home)}
        add_r = subprocess.run(
            [sys.executable, "-IB", str(ROOT / "ai-bridge"), "project", "add", "demo", "--apply"],
            cwd=str(ws_lower),
            env=env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(add_r.returncode, 0, add_r.stdout + add_r.stderr)
        for check_dir in (ws, nested, nested_lower):
            st = subprocess.run(
                [sys.executable, "-IB", str(ROOT / "ai-bridge"), "--here", "status"],
                cwd=str(check_dir),
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(st.returncode, 0, f"{check_dir}: {st.stdout}\n{st.stderr}")
            self.assertEqual(json.loads(st.stdout)["project"], "demo")

        # 3. Search & Project.accepts with differently-cased Codex session workspace returns 1 hit
        codex_dir = home / ".codex" / "sessions" / "2026" / "12" / "24"
        codex_dir.mkdir(parents=True, mode=0o700)
        rollout_file = codex_dir / "rollout-2026-12-24T00-00-00-019c0000-0000-7000-8000-000000000001.jsonl"
        sid = "019c0000-0000-7000-8000-000000000001"
        records = [
            {"timestamp": "2026-12-24T00:00:00Z", "type": "session_meta",
             "payload": {"id": sid, "cwd": str(ws)}},
            {"timestamp": "2026-12-24T00:00:01Z", "type": "turn_context",
             "payload": {"cwd": str(nested)}},
            {"timestamp": "2026-12-24T00:00:02Z", "type": "response_item",
             "payload": {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": "find apfs_alias_token_xyz"}]}},
            {"timestamp": "2026-12-24T00:00:03Z", "type": "response_item",
             "payload": {"type": "message", "role": "assistant",
                         "content": [{"type": "output_text", "text": "confirmed apfs_alias_token_xyz"}]}},
        ]
        rollout_file.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        proj = scope.here(config_dir, ws)
        src = model.Source("codex", "wsl", sid, rollout_file, workspace=str(ws))
        self.assertTrue(proj.accepts(src))
        sr = subprocess.run(
            [sys.executable, "-IB", str(ROOT / "ai-bridge"), "--here", "search", "apfs_alias_token_xyz"],
            cwd=str(ws),
            env=env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(sr.returncode, 0, sr.stdout + sr.stderr)
        hits = json.loads(sr.stdout)["results"]
        self.assertEqual(len(hits), 1, sr.stdout)
        self.assertEqual(hits[0]["source"], f"codex@wsl:{sid}")

        # 4. Media allowed_roots & foreign_roots exclusion across case aliases
        img_ok = ws / "fig.png"
        img_sub = sub / "secret.png"
        img_ok.write_bytes(b"png")
        img_sub.write_bytes(b"png")
        mroots = media.allowed_roots(home, "codex", sid, (str(ws_lower),), foreign_roots=(str(sub_lower),))
        self.assertTrue(media._under_roots(img_ok.resolve(), mroots))
        self.assertFalse(media._under_roots(img_sub.resolve(), mroots))

        # 5. Project.conflicts blocks differently-cased foreign root alias
        proj_with_foreign = scope.Project(
            name=proj.name,
            directory=proj.directory,
            homes=proj.homes,
            roots=frozenset({str(ws_lower)}),
            selected=frozenset(),
            docs=(),
            policy=proj.policy,
            foreign_roots=frozenset({str(sub_lower)}),
        )
        self.assertTrue(proj_with_foreign.conflicts(str(sub)))
        self.assertTrue(proj_with_foreign.conflicts(str(sub / "deep")))
        self.assertFalse(proj_with_foreign.conflicts(str(nested)))

        # 6. Dispatch _other_attempt_workspace_collision detects differently-cased writable root
        base = self.root / "dispatch_base"
        other_adir = store.attempt_dir(base, "task-other", "att-1")
        other_adir.mkdir(parents=True, mode=0o700)
        store.atomic_write_json(other_adir / "state.json", {
            "schema_version": protocol.SCHEMA_VERSION,
            "task_id": "task-other",
            "attempt_id": "att-1",
            "project": "demo",
            "status": "running",
            "sandbox": "workspace-write",
            "cwd": str(ws_lower),
            "writable_roots": [str(ws_lower)],
            "writable_roots_finalized": True,
            "started_at": "2026-12-24T00:00:00Z",
        })
        self.assertTrue(
            runner._other_attempt_workspace_collision(
                base, task_id="task-mine", resolved=(ws / "out.txt").resolve(), started_at="2026-12-24T00:00:01Z"
            )
        )

        # 7. Symlinks must NEVER silently widen project root grants or permits_context
        other_dir = self.root / "other_dir"
        other_dir.mkdir()
        ws_link = other_dir / "link_to_ws"
        ws_link.symlink_to(ws, target_is_directory=True)
        self.assertFalse(proj.owns_root(str(ws_link)))
        self.assertFalse(proj.accepts(model.Source("codex", "wsl", sid, rollout_file, workspace=str(ws_link))))
        self.assertFalse(proj.permits_context(str(ws), str(ws_link)))
        self.assertFalse(proj.permits_context(str(other_dir), str(ws_link)))
        self.assertFalse(path_identity.same_alias_path(ws_link, ws))

        # 8. Case-aliased client dirs (.CODEX) and repo dir must be rejected as state_dir / AI_BRIDGE_HOME
        codex_upper = home / ".CODEX" / "state"
        repo_upper = ROOT.parent / ROOT.name.upper() / "state"
        for bad_state in (codex_upper, repo_upper):
            toml = (
                f'version = 1\nproject = "bad"\nstate_dir = {json.dumps(str(bad_state))}\n'
                f'roots = [{json.dumps(str(ws))}]\n[homes]\nwsl = {json.dumps(str(home))}\n'
            )
            with self.assertRaises(ValueError, msg=f"should reject {bad_state}"):
                scope.Project.parse(toml)
        with patch.dict(os.environ, {"AI_BRIDGE_HOME": str(home / ".CODEX" / "bridge")}, clear=False):
            with self.assertRaises(ValueError):
                scope.home()
        with patch.dict(os.environ, {"AI_BRIDGE_HOME": str(ROOT.parent / ROOT.name.upper() / "data")}, clear=False):
            with self.assertRaises(ValueError):
                scope.home()

    @unittest.skipUnless(sys.platform == "darwin", "macOS APFS installer, binding URI, and bookmark alias tests")
    def test_macos_installer_path_aliases_binding_origin_and_bookmark_neighbors(self):
        if not path_identity.is_case_insensitive_volume(self.root):
            self.skipTest("Volume is case-sensitive")

        # 1. P2-04: canonical_alias_path & binding._origin unify Workspace/workspace & NFC/NFD Café, never symlinks
        ws = self.root / "Workspace"
        ws.mkdir()
        ws_low = self.root / "workspace"
        nfc = self.root / unicodedata.normalize("NFC", "Caf\u00e9")
        nfc.mkdir()
        nfd = self.root / unicodedata.normalize("NFD", "Caf\u00e9")
        ws_link = self.root / "link_ws"
        ws_link.symlink_to(ws, target_is_directory=True)

        self.assertEqual(path_identity.canonical_alias_path(ws), path_identity.canonical_alias_path(ws_low))
        self.assertEqual(path_identity.canonical_alias_path(nfc), path_identity.canonical_alias_path(nfd))
        self.assertNotEqual(path_identity.canonical_alias_path(ws_link), path_identity.canonical_alias_path(ws))

        log = self.root / "log.jsonl"
        log.write_text("", encoding="utf-8")
        self.assertEqual(
            binding._origin(model.Source("antigravity", "wsl", "s1", log, workspace=f"file://{ws}")),
            binding._origin(model.Source("antigravity", "wsl", "s1", log, workspace=f"file://{ws_low}")),
        )
        self.assertEqual(
            binding._origin(model.Source("antigravity", "wsl", "s1", log, workspace=f"file://{nfc}")),
            binding._origin(model.Source("antigravity", "wsl", "s1", log, workspace=f"file://{nfd}")),
        )
        self.assertNotEqual(
            binding._origin(model.Source("antigravity", "wsl", "s1", log, workspace=f"file://{ws_link}")),
            binding._origin(model.Source("antigravity", "wsl", "s1", log, workspace=f"file://{ws}")),
        )

        # 2. P2-03: skill_links & hooks recognize same repo under APFS case/NFD aliases (never other repo or symlink)
        repo_dir = self.root / "RepoCase"
        (repo_dir / "skills" / "ai-bridge").mkdir(parents=True)
        (repo_dir / "scripts").mkdir(parents=True)
        skill_src = repo_dir / "skills" / "ai-bridge" / "SKILL.md"
        skill_src.write_text("---\nname: ai-bridge\ndescription: test\n---\nbody\n", encoding="utf-8")
        handoff_src = repo_dir / "scripts" / "handoff.py"
        handoff_src.write_text("#!/usr/bin/env python3\n", encoding="utf-8")

        home = self.root / "inst_alias_home"
        home.mkdir(mode=0o700)
        codex_entry = home / ".codex" / "skills" / "ai-bridge"
        codex_entry.parent.mkdir(parents=True, mode=0o700)
        codex_entry.symlink_to(skill_src.parent, target_is_directory=True)
        alias_src = self.root / "repocase" / "skills" / "ai-bridge" / "SKILL.md"
        self.assertEqual(skill_links.entry_state("codex", codex_entry, alias_src), "enabled")
        other_repo = self.root / "OtherRepo" / "skills" / "ai-bridge" / "SKILL.md"
        other_repo.parent.mkdir(parents=True)
        other_repo.write_text(skill_src.read_text(encoding="utf-8"), encoding="utf-8")
        self.assertEqual(skill_links.entry_state("codex", codex_entry, other_repo), "conflict")

        hooks.manage(home, "enable", script=handoff_src)
        alias_handoff = self.root / "repocase" / "scripts" / "handoff.py"
        st_alias = hooks.manage(home, "status", script=alias_handoff)
        self.assertEqual(st_alias["codex"], "configured")
        self.assertEqual(st_alias["antigravity"], "configured")
        en_alias = hooks.manage(home, "enable", script=alias_handoff)
        self.assertEqual(en_alias["codex"], "configured")
        self.assertEqual(en_alias["antigravity"], "configured")
        dis_alias = hooks.manage(home, "disable", script=alias_handoff)
        self.assertEqual(dis_alias["codex"], "absent")
        self.assertEqual(dis_alias["antigravity"], "absent")

        # 3. Mac P2-02: APFS Café NFC/NFD matches same dir, while Lab① vs Lab1 and Workspace Lab Copy stay rejected
        ws_lab = self.root / "Workspace Lab"
        ws_lab_copy = self.root / "Workspace Lab Copy"
        ws_lab.mkdir()
        ws_lab_copy.mkdir()
        lab_c = self.root / "Lab\u2460"
        lab_1 = self.root / "Lab1"
        lab_c.mkdir()
        lab_1.mkdir()
        p_cafe = scope.Project("cafe", self.root / "st/cafe", {"wsl": home}, frozenset({str(nfc)}), frozenset(), (), "p")
        self.assertTrue(bookmarks.eligible(p_cafe, "wsl", f"proof {nfd}/a.py"))
        p_lab = scope.Project("lab", self.root / "st/lab", {"wsl": home}, frozenset({str(ws_lab)}), frozenset(), (), "p")
        self.assertFalse(bookmarks.eligible(p_lab, "wsl", f'proof "{ws_lab_copy}/a.py"'))
        self.assertFalse(bookmarks.eligible(p_lab, "wsl", f"proof {ws_lab_copy}/a.py"))
        p_c = scope.Project("c", self.root / "st/c", {"wsl": home}, frozenset({str(lab_c)}), frozenset(), (), "p")
        self.assertTrue(bookmarks.eligible(p_c, "wsl", f"proof {lab_c}/a.py"))
        self.assertFalse(bookmarks.eligible(p_c, "wsl", f"proof {lab_1}/a.py"))

        for suffix in ("+next", "@next", "~2", "#2", "[old]"):
            sib = self.root / f"Workspace Lab{suffix}"
            sib.mkdir(exist_ok=True)
            self.assertFalse(bookmarks.eligible(p_lab, "wsl", f"proof {sib}/a.py"))
            self.assertFalse(bookmarks.eligible(p_lab, "wsl", f"proof {sib}"))

    @unittest.skipUnless(sys.platform == "darwin", "macOS APFS legacy origin migration and HOME case lock tests")
    def test_macos_legacy_origin_aliases_and_case_alias_home_lock(self):
        if not path_identity.is_case_insensitive_volume(self.root):
            self.skipTest("Volume is case-sensitive")
        import shlex
        import time
        from tests.test_bridge import PairTests, sql

        # 1. Legacy binding upgraded to macOS survives APFS case & NFD aliases before and after migration
        f = PairTests()
        f.setUp()
        try:
            cafe = f.work / unicodedata.normalize("NFC", "Caf\u00e9")
            cafe.mkdir()
            cafe_nfd = cafe.with_name(unicodedata.normalize("NFD", cafe.name))
            work_upper = f.work.with_name(f.work.name.upper())
            self.assertTrue(os.path.samefile(f.work, work_upper))
            self.assertTrue(os.path.samefile(cafe, cafe_nfd))

            for orig_dir, alias_dir in ((f.work, work_upper), (cafe, cafe_nfd)):
                sql(f.adb, "UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id=?",
                    (json.dumps([orig_dir.as_uri()]), f.aid))
                f.cli("bind", "--restart", "--future-only", actor=f.a) if "antigravity" in (
                    json.loads(f.state.read_text())["ends"] if f.state.exists() else {}
                ) else f.cli("bind", "--future-only", actor=f.a)
                if not f.state.exists() or "codex" not in json.loads(f.state.read_text())["ends"]:
                    f.cli("bind", "--future-only", actor=f.c)
                # Simulate pre-upgrade legacy binding without origin_canonical
                state = json.loads(f.state.read_text(encoding="utf-8"))
                for end in state["ends"].values():
                    end.pop("origin_canonical", None)
                f.state.write_text(json.dumps(state), encoding="utf-8")

                # Switch URI to APFS alias BEFORE any new write -> still verifies cleanly
                sql(f.adb, "UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id=?",
                    (json.dumps([alias_dir.as_uri()]), f.aid))
                self.assertTrue(f.cli("status")["ready"], msg=f"pre-migration alias failed: {alias_dir}")

                # Ordinary repeat bind migrates origin_canonical while preserving legacy origin
                sql(f.adb, "UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id=?",
                    (json.dumps([orig_dir.as_uri()]), f.aid))
                self.assertTrue(f.cli("bind", actor=f.a)["unchanged"])
                migrated = json.loads(f.state.read_text(encoding="utf-8"))
                self.assertIn("origin_canonical", migrated["ends"]["antigravity"])
                sql(f.adb, "UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id=?",
                    (json.dumps([alias_dir.as_uri()]), f.aid))
                self.assertTrue(f.cli("status")["ready"], msg=f"post-migration alias failed: {alias_dir}")

                # Symlink to same directory must stay rejected
                sym = orig_dir.with_name(orig_dir.name + "-symlink")
                if not sym.exists():
                    sym.symlink_to(orig_dir, target_is_directory=True)
                sql(f.adb, "UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id=?",
                    (json.dumps([sym.as_uri()]), f.aid))
                with self.assertRaises(ValueError):
                    binding.Pair(scope.here(f.base / "config", f.work)).verified("antigravity", f.aid)
        finally:
            f.doCleanups()

        # 2. Concurrent install.sh with account vs ACCOUNT HOME serializes via (st_dev, st_ino)
        lock_tmp = self.root / "home_lock_case"
        lock_tmp.mkdir(mode=0o700)
        home_low = lock_tmp / "account"
        home_low.mkdir(mode=0o700)
        home_up = lock_tmp / "ACCOUNT"
        self.assertTrue(os.path.samefile(home_low, home_up))
        shim = lock_tmp / "python3"
        shim.write_text(
            "#!/bin/bash\nset -eu\n"
            "if [[ \"${1:-}\" == -m && \"${2:-}\" == pip ]]; then\n"
            "  if [[ \"${3:-}\" == --version ]]; then exit 0; fi\n"
            "  touch \"$HOME/waiting\"\n"
            "  for ((i=0; i<200; i++)); do [[ -e \"$HOME/ready\" ]] && break; sleep 0.02; done\n"
            "  exit 17\n"
            "fi\n"
            f"exec {shlex.quote(sys.executable)} \"$@\"\n",
            encoding="utf-8",
        )
        shim.chmod(0o700)
        base_env = {
            "HOME": str(home_low),
            "TMPDIR": str(lock_tmp),
            "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
            "AI_BRIDGE_PYTHON": sys.executable,
            "AI_BRIDGE_HOOK_PYTHON": sys.executable,
        }
        a_env = dict(base_env, PATH=f"{lock_tmp}:{base_env['PATH']}", AI_BRIDGE_PYTHON=str(shim))
        b_env = dict(base_env, HOME=str(home_up), AI_BRIDGE_INSTALL_LOCK_TIMEOUT="0.25")
        proc = subprocess.Popen(
            [str(ROOT / "install.sh"), "--client", "codex", "--pip"],
            cwd=lock_tmp,
            env=a_env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 15
            while not (home_low / "waiting").exists():
                self.assertIsNone(proc.poll(), "installer A exited before barrier")
                self.assertLess(time.monotonic(), deadline, "installer A timed out reaching barrier")
                time.sleep(0.02)
            b_busy = subprocess.run(
                [str(ROOT / "install.sh"), "--client", "codex"],
                cwd=lock_tmp,
                env=b_env,
                text=True,
                capture_output=True,
                timeout=15,
            )
            self.assertNotEqual(b_busy.returncode, 0)
            self.assertIn("already in progress", b_busy.stderr)
        finally:
            (home_low / "ready").touch()
            proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 17)
        b_ok = subprocess.run(
            [str(ROOT / "install.sh"), "--client", "codex"],
            cwd=lock_tmp,
            env=b_env,
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(b_ok.returncode, 0, b_ok.stderr)

    @unittest.skipUnless(sys.platform == "darwin", "macOS bookmark owns_root deferral and shared --pip lock tests")
    def test_macos_bookmark_sibling_scan_defers_owns_root_and_serializes_cross_client_pip(self):
        import shlex
        import time

        # 1. With 32 same-prefix siblings, scanning 50 messages must NOT call owns_root per sibling
        work = self.root / "bm_perf"
        work.mkdir()
        home = self.root / "bm_perf_home"
        home.mkdir(mode=0o700)
        proj_dir = work / "Project"
        proj_dir.mkdir()
        for i in range(32):
            (work / f"Project-branch-{i}").mkdir()
        proj = scope.Project("trial", self.root / "st/bm_perf", {"wsl": home}, frozenset({str(proj_dir)}), frozenset(), (), "p")
        orig_owns = scope.Project.owns_root
        calls = 0

        def counted(self_p, path):
            nonlocal calls
            calls += 1
            return orig_owns(self_p, path)

        with patch.object(scope.Project, "owns_root", counted):
            for i in range(50):
                self.assertTrue(bookmarks.eligible(proj, "wsl", f"Review {proj_dir}/readme.md change {i}"))
            # Also check bare reference with trailing prose (enters _existing_longer_sibling, still defers owns_root!)
            self.assertTrue(bookmarks.eligible(proj, "wsl", f"Review {proj_dir} please"))
            self.assertFalse(bookmarks.eligible(proj, "wsl", f"Review {work}/Project-branch-0/readme.md"))
        # At most ~2 owns_root checks per eligible message (never 32+ per message)
        self.assertLessEqual(calls, 110, f"too many owns_root checks: {calls}")

        # 2. Cross-client concurrent --pip installs serialize via the shared 'pip' lock
        pip_tmp = self.root / "pip_lock_cross"
        pip_tmp.mkdir(mode=0o700)
        pip_home = pip_tmp / "account"
        pip_home.mkdir(mode=0o700)
        shim = pip_tmp / "python3"
        shim.write_text(
            "#!/bin/bash\nset -eu\n"
            "if [[ \"${1:-}\" == -m && \"${2:-}\" == pip ]]; then\n"
            "  if [[ \"${3:-}\" == --version ]]; then exit 0; fi\n"
            "  if [[ \"${ROLE:-}\" == A ]]; then\n"
            "    touch \"$HOME/pip_a\"\n"
            "    for ((i=0; i<250; i++)); do [[ -e \"$HOME/pip_done\" ]] && exit 0; sleep 0.02; done\n"
            "    exit 79\n"
            "  fi\n"
            "  [[ -e \"$HOME/pip_a\" && ! -e \"$HOME/pip_done\" ]] && touch \"$HOME/overlap\"\n"
            "  exit 0\n"
            "fi\n"
            f"exec {shlex.quote(sys.executable)} \"$@\"\n",
            encoding="utf-8",
        )
        shim.chmod(0o700)
        base_env = {
            "HOME": str(pip_home),
            "TMPDIR": str(pip_tmp),
            "PATH": f"{pip_tmp}:{Path(sys.executable).parent}:/usr/bin:/bin",
            "AI_BRIDGE_PYTHON": str(shim),
            "AI_BRIDGE_HOOK_PYTHON": sys.executable,
            "AI_BRIDGE_INSTALL_LOCK_TIMEOUT": "0.20",
        }
        proc = subprocess.Popen(
            [str(ROOT / "install.sh"), "--client", "codex", "--pip"],
            cwd=pip_tmp,
            env=dict(base_env, ROLE="A"),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 15
            while not (pip_home / "pip_a").exists():
                self.assertIsNone(proc.poll(), "installer A exited before pip barrier")
                self.assertLess(time.monotonic(), deadline, "installer A timed out reaching pip barrier")
                time.sleep(0.02)
            res_b = subprocess.run(
                [str(ROOT / "install.sh"), "--client", "antigravity", "--pip"],
                cwd=pip_tmp,
                env=dict(base_env, ROLE="B"),
                text=True,
                capture_output=True,
                timeout=15,
            )
            self.assertNotEqual(res_b.returncode, 0)
            self.assertIn("already in progress", res_b.stderr)
        finally:
            (pip_home / "pip_done").touch()
            proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 0)
        self.assertFalse((pip_home / "overlap").exists())


if __name__ == "__main__":
    unittest.main()
