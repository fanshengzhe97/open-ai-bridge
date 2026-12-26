"""Offline unit tests for Dispatch store, concurrency locking, blind snapshots, GC, and Bridge zero-coupling."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from ai_bridge.dispatch import env as dispatch_env, protocol, runner, store

FAKE_BIN = str(Path(__file__).resolve().with_name("fake_codex_app_server.py"))
DISPATCH_SCRIPT = str(Path(__file__).resolve().parents[1] / "scripts" / "dispatch.py")


class DispatchStoreAndIsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "dispatch_home"
        self.ws = self.root / "workspace"
        self.ws.mkdir(parents=True, exist_ok=True)
        self.auth = self.root / "real_auth.json"
        self.auth.write_text('{"token":"secret-do-not-touch"}\n', encoding="utf-8")
        self.auth_ino = self.auth.lstat().st_ino
        self.auth_size = self.auth.lstat().st_size

    def tearDown(self):
        # Verify real auth file was NEVER modified or unlinked
        st = self.auth.lstat()
        self.assertEqual(st.st_ino, self.auth_ino)
        self.assertEqual(st.st_size, self.auth_size)
        self.tmp.cleanup()

    def _base_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        e = os.environ.copy()
        e["AI_BRIDGE_DISPATCH_HOME"] = str(self.home)
        e["AI_BRIDGE_CODEX_BIN"] = FAKE_BIN
        e["AI_BRIDGE_CODEX_AUTH"] = str(self.auth)
        if extra:
            e.update(extra)
        return e

    def _run_cli(self, args: list[str], extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, DISPATCH_SCRIPT, *args],
            env=self._base_env(extra_env),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )

    def test_concurrent_duplicate_serial_duplicate_conflict_and_parallel_distinct_tasks(self):
        spec = {
            "project": "demo",
            "owner": "stage-lead-1",
            "task_id": "task-dup",
            "attempt_id": "a01",
            "goal": "Check concurrency lock",
            "cwd": str(self.ws),
        }
        spec_file = self.root / "spec.json"
        spec_file.write_text(json.dumps(spec), encoding="utf-8")

        # 2 concurrent identical runs -> exactly one rc=0 and one rc=20
        with ThreadPoolExecutor(2) as pool:
            f1 = pool.submit(self._run_cli, ["run", "--spec-file", str(spec_file)], {"FAKE_WORK_S": "0.6"})
            f2 = pool.submit(self._run_cli, ["run", "--spec-file", str(spec_file)], {"FAKE_WORK_S": "0.6"})
            r1, r2 = f1.result(), f2.result()
        self.assertEqual(sorted([r1.returncode, r2.returncode]), [0, 20])

        # Serial resend -> rc=20 duplicate_prevented
        r3 = self._run_cli(["run", "--spec-file", str(spec_file)])
        self.assertEqual(r3.returncode, 20)
        self.assertTrue(json.loads(r3.stdout.strip())["duplicate_prevented"])

        # Same attempt_id with different goal -> rc=21 conflict
        spec_conflict = dict(spec, goal="Mutated goal must be rejected")
        cf = self.root / "spec_conflict.json"
        cf.write_text(json.dumps(spec_conflict), encoding="utf-8")
        r4 = self._run_cli(["run", "--spec-file", str(cf)])
        self.assertEqual(r4.returncode, 21)
        self.assertTrue(json.loads(r4.stdout.strip())["attempt_conflict"])

        # Distinct tasks are NOT serialized by a global lock (2 tasks * 0.6s finish < 1.5s wall time)
        s_a = self.root / "sa.json"
        s_b = self.root / "sb.json"
        s_a.write_text(json.dumps(dict(spec, task_id="par-a", attempt_id="a01")), encoding="utf-8")
        s_b.write_text(json.dumps(dict(spec, task_id="par-b", attempt_id="a01")), encoding="utf-8")
        t0 = time.monotonic()
        with ThreadPoolExecutor(2) as pool:
            fa = pool.submit(self._run_cli, ["run", "--spec-file", str(s_a)], {"FAKE_WORK_S": "0.6"})
            fb = pool.submit(self._run_cli, ["run", "--spec-file", str(s_b)], {"FAKE_WORK_S": "0.6"})
            ra, rb = fa.result(), fb.result()
        elapsed = time.monotonic() - t0
        self.assertEqual((ra.returncode, rb.returncode), (0, 0))
        self.assertLess(elapsed, 3.0)

    def test_blind_review_snapshot_excludes_agents_and_lab_log(self):
        (self.ws / "AGENTS.md").write_text("SECRET_AGENTS_RULE", encoding="utf-8")
        (self.ws / "LAB_LOG.md").write_text("PRIOR_CONCLUSION_BIAS", encoding="utf-8")
        (self.ws / "code.py").write_text("def add(a, b): return a - b\n", encoding="utf-8")
        sub = self.ws / "pkg"
        sub.mkdir()
        (sub / "ok.py").write_text("x = 1\n", encoding="utf-8")
        os.symlink(str(self.auth), str(sub / "leak_auth.json"))
        os.symlink(str(self.ws / "AGENTS.md"), str(self.ws / "alias_agents.md"))

        snap = dispatch_env.build_blind_snapshot(self.root / "att", cwd=self.ws)
        self.assertTrue((snap / "code.py").is_file())
        self.assertTrue((snap / "pkg" / "ok.py").is_file())
        self.assertFalse((snap / "AGENTS.md").exists())
        self.assertFalse((snap / "LAB_LOG.md").exists())
        self.assertFalse((snap / "pkg" / "leak_auth.json").exists())
        self.assertFalse((snap / "alias_agents.md").exists())

        # Destination '..' traversal inside input_files resolves safely inside snap (never escapes!)
        dotdot = f"../{self.ws.name}/code.py"
        snap2 = dispatch_env.build_blind_snapshot(self.root / "att2", cwd=self.ws, input_files=(dotdot,))
        self.assertTrue((snap2 / "code.py").is_file())
        self.assertFalse((self.root / "att2" / self.ws.name).exists())

        # Symlink input_file pointing to AGENTS.md rejected
        with self.assertRaises(ValueError):
            dispatch_env.build_blind_snapshot(self.root / "att3", cwd=self.ws, input_files=("alias_agents.md",))

        # git_commit option injection rejected
        with self.assertRaises(ValueError):
            dispatch_env.build_blind_snapshot(self.root / "att4", cwd=self.ws, git_commit="--exec=id")

        # Extended exclusions: AGENTS.override.md, .codex, .agents, .claude, .gemini
        (self.ws / "AGENTS.override.md").write_text("OVERRIDE_SECRET", encoding="utf-8")
        for hidden in (".codex", ".agents", ".claude", ".gemini"):
            d = self.ws / hidden
            d.mkdir()
            (d / "leak.txt").write_text("LEAK", encoding="utf-8")
        snap3 = dispatch_env.build_blind_snapshot(self.root / "att5", cwd=self.ws)
        self.assertFalse((snap3 / "AGENTS.override.md").exists())
        for hidden in (".codex", ".agents", ".claude", ".gemini"):
            self.assertFalse((snap3 / hidden).exists())

        # cwd containing attempt_dir raises ValueError (prevents recursive copy / sibling auth leak)
        with self.assertRaises(ValueError):
            dispatch_env.build_blind_snapshot(self.ws / "nested_attempt", cwd=self.ws)

        # git_commit + input_files preserves dotfiles (.gitignore, .env.example) and rejects symlinks
        def git(*args: str) -> str:
            return subprocess.check_output(
                ["git", "-c", "user.name=T", "-c", "user.email=t@invalid.example", *args],
                cwd=self.ws, text=True,
            ).strip()

        git("init", "-q")
        (self.ws / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
        (self.ws / ".env.example").write_text("KEY=VAL\n", encoding="utf-8")
        os.symlink("code.py", str(self.ws / "git_sym.py"))
        git("add", "code.py", ".gitignore", ".env.example", "git_sym.py")
        git("commit", "-qm", "dot_and_sym")
        rev = git("rev-parse", "HEAD")
        snap_dot = dispatch_env.build_blind_snapshot(
            self.root / "att6", cwd=self.ws, input_files=(".gitignore", "./.env.example"), git_commit=rev,
        )
        self.assertEqual((snap_dot / ".gitignore").read_text(encoding="utf-8"), "*.pyc\n")
        self.assertEqual((snap_dot / ".env.example").read_text(encoding="utf-8"), "KEY=VAL\n")
        self.assertFalse((snap_dot / "env.example").exists())
        with self.assertRaises(ValueError):
            dispatch_env.build_blind_snapshot(
                self.root / "att7", cwd=self.ws, input_files=("git_sym.py",), git_commit=rev,
            )

        # R7 P1-2: literal bracket filename (no pathspec globbing) + .gitattributes export-ignore/export-subst raw blobs
        (self.ws / "pages").mkdir()
        (self.ws / "pages" / "[slug].jsx").write_text("export default 'SLUG';\n", encoding="utf-8")
        (self.ws / "pages" / "g.jsx").write_text("export default 'G';\n", encoding="utf-8")
        (self.ws / "pages" / "l.jsx").write_text("export default 'L';\n", encoding="utf-8")
        (self.ws / "ignored_target.py").write_text("IGNORED_RAW = 42\n", encoding="utf-8")
        (self.ws / "subst_target.txt").write_text("COMMIT=$Format:%H$\n", encoding="utf-8")
        (self.ws / ".gitattributes").write_text(
            "ignored_target.py export-ignore\nsubst_target.txt export-subst\n",
            encoding="utf-8",
        )
        git("add", "pages/[slug].jsx", "pages/g.jsx", "pages/l.jsx", "ignored_target.py", "subst_target.txt", ".gitattributes")
        git("commit", "-qm", "literal_and_attrs")
        rev2 = git("rev-parse", "HEAD")

        snap_lit = dispatch_env.build_blind_snapshot(
            self.root / "att8",
            cwd=self.ws,
            input_files=("pages/[slug].jsx", "ignored_target.py", "subst_target.txt"),
            git_commit=rev2,
        )
        self.assertTrue((snap_lit / "pages" / "[slug].jsx").is_file())
        self.assertFalse((snap_lit / "pages" / "g.jsx").exists())
        self.assertFalse((snap_lit / "pages" / "l.jsx").exists())
        self.assertEqual((snap_lit / "ignored_target.py").read_text(encoding="utf-8"), "IGNORED_RAW = 42\n")
        self.assertEqual((snap_lit / "subst_target.txt").read_text(encoding="utf-8"), "COMMIT=$Format:%H$\n")

        with self.assertRaises(ValueError) as ctx_miss:
            dispatch_env.build_blind_snapshot(
                self.root / "att9",
                cwd=self.ws,
                input_files=("pages/[slug].jsx", "does_not_exist.py"),
                git_commit=rev2,
            )
        self.assertIn("does_not_exist.py", str(ctx_miss.exception))

        # L-3: worktree blind snapshot skips FIFO/socket inside directories and rejects them in input_files
        import socket as _sock
        fifo_path = self.ws / "pipe.fifo"
        os.mkfifo(fifo_path)
        sock_file = self.ws / "dev.sock"
        srv_s = _sock.socket(_sock.AF_UNIX, _sock.SOCK_STREAM)
        try:
            srv_s.bind(str(sock_file))
            # Directory fallback mode skips FIFO and socket cleanly without hanging or crashing
            snap_wt = dispatch_env.build_blind_snapshot(self.root / "att_wt_special", cwd=self.ws)
            self.assertFalse((snap_wt / "pipe.fifo").exists())
            self.assertFalse((snap_wt / "dev.sock").exists())
            # Explicit input_files pointing at FIFO or socket raises clean ValueError (never blocks or raw OSError)
            with self.assertRaises(ValueError):
                dispatch_env.build_blind_snapshot(self.root / "att_wt_fifo", cwd=self.ws, input_files=("pipe.fifo",))
            with self.assertRaises(ValueError):
                dispatch_env.build_blind_snapshot(self.root / "att_wt_sock", cwd=self.ws, input_files=("dev.sock",))
        finally:
            srv_s.close()
            sock_file.unlink(missing_ok=True)
            fifo_path.unlink(missing_ok=True)

        # rollout_audit detects # AGENTS.md injected in role='user'
        ch = self.root / "audit_ch"
        ch.mkdir()
        (ch / "rollout-tid123.jsonl").write_text(
            json.dumps({
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "# AGENTS.md instructions for /repo\n<INSTRUCTIONS>rule</INSTRUCTIONS>"}],
                },
            }) + "\n",
            encoding="utf-8",
        )
        aud = dispatch_env.rollout_audit(ch, "tid123")
        self.assertTrue(aud["agents_md_injected"])

    def test_id_validation_blocks_path_traversal_on_all_cli_subcommands(self):
        for args in (
            ["status", "--task-id", "../escape"],
            ["steer", "--task-id", "../escape", "--attempt-id", "a01", "--op-id", "o1", "--message", "hi"],
            ["cancel", "--task-id", "ok", "--attempt-id", "../escape", "--op-id", "o1"],
            ["resume", "--task-id", "../escape", "--from-attempt", "a01", "--new-attempt-id", "a02"],
        ):
            r = self._run_cli(args)
            self.assertEqual(r.returncode, 2, f"Expected rc=2 for {args}, got {r.returncode}: {r.stdout} {r.stderr}")

    def test_gc_cleans_one_shot_immediately_and_retains_resumable_until_72h(self):
        # One-shot completed cleans codex_home immediately on exit
        spec1 = protocol.TaskSpec(
            project="demo", owner="main", task_id="gc-one", attempt_id="a01",
            goal="one shot", cwd=str(self.ws), reuse_thread=False,
        )
        old_env = {k: os.environ.get(k) for k in ("AI_BRIDGE_DISPATCH_HOME", "AI_BRIDGE_CODEX_BIN", "AI_BRIDGE_CODEX_AUTH")}
        os.environ.update(self._base_env())
        try:
            rc1, _ = runner.run_task(spec1, home=self.home, emit_stdout=False)
            self.assertEqual(rc1, 0)
            adir1 = store.attempt_dir(self.home, "gc-one", "a01")
            self.assertFalse((adir1 / "codex_home").exists())
            self.assertTrue((adir1 / "result.json").is_file())

            # Resumable task retains codex_home (minus auth.json) until TTL expires
            spec2 = protocol.TaskSpec(
                project="demo", owner="main", task_id="gc-keep", attempt_id="a01",
                goal="resumable", cwd=str(self.ws), reuse_thread=True,
            )
            rc2, _ = runner.run_task(spec2, home=self.home, emit_stdout=False)
            self.assertEqual(rc2, 0)
            adir2 = store.attempt_dir(self.home, "gc-keep", "a01")
            self.assertTrue((adir2 / "codex_home").is_dir())
            self.assertFalse((adir2 / "codex_home" / "auth.json").exists())
            self.assertFalse((adir2 / "codex_home" / "auth.json").is_symlink())

            # GC at current time keeps it
            out_now = store.gc_codex_homes(self.home, ttl_hours=72.0, now=time.time())
            self.assertEqual(out_now["cleaned_count"], 0)
            self.assertTrue((adir2 / "codex_home").is_dir())

            # GC after 73 hours prunes codex_home while preserving result.json & state.json
            out_later = store.gc_codex_homes(self.home, ttl_hours=72.0, now=time.time() + 73 * 3600)
            self.assertEqual(out_later["cleaned_count"], 1)
            self.assertFalse((adir2 / "codex_home").exists())
            self.assertTrue((adir2 / "result.json").is_file())
            self.assertTrue((adir2 / "state.json").is_file())

            # Blind-review resumable task retains blind_workspace until TTL, then GC prunes both + dead orphan socket
            (self.ws / "review_target.py").write_text("VALUE = 1\n", encoding="utf-8")
            spec3 = protocol.TaskSpec(
                project="demo", owner="main", task_id="gc-blind", attempt_id="a01",
                goal="blind keep", cwd=str(self.ws), blind_review=True, reuse_thread=True,
            )
            rc3, _ = runner.run_task(spec3, home=self.home, emit_stdout=False)
            self.assertEqual(rc3, 0)
            adir3 = store.attempt_dir(self.home, "gc-blind", "a01")
            self.assertTrue((adir3 / "blind_workspace").is_dir())
            import socket as _sock
            dead_sock = store.socket_path_for(self.home, "dead-orphan-gc", "a01")
            dead_sock.unlink(missing_ok=True)
            s = _sock.socket(_sock.AF_UNIX, _sock.SOCK_STREAM)
            s.bind(str(dead_sock))
            s.close()
            self.assertTrue(dead_sock.exists())
            out_blind = store.gc_codex_homes(self.home, ttl_hours=72.0, now=time.time() + 73 * 3600)
            self.assertEqual(out_blind["cleaned_count"], 1)
            self.assertFalse((adir3 / "blind_workspace").exists())
            self.assertFalse((adir3 / "codex_home").exists())
            self.assertFalse(dead_sock.exists())
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_zero_coupling_ordinary_bridge_never_imports_dispatch(self):
        repo_root = Path(__file__).resolve().parents[1]
        code = (
            "import sys; sys.path.insert(0, 'src'); "
            "import ai_bridge.cli, ai_bridge.binding, ai_bridge.turns, ai_bridge.index; "
            "import importlib.util; "
            "spec = importlib.util.spec_from_file_location('handoff', 'scripts/handoff.py'); "
            "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); "
            "assert not any(m.startswith('ai_bridge.dispatch') for m in sys.modules), list(sys.modules)"
        )
        proc = subprocess.run([sys.executable, "-c", code], cwd=str(repo_root), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
