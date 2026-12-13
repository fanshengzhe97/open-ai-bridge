"""Exercise local registration, metadata lookup and revocation without real clients."""
from contextlib import closing, redirect_stderr
import io
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import cli, scope


class LinkTests(TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), AI_BRIDGE_HOME="", CODEX_THREAD_ID="", ANTIGRAVITY_CONVERSATION_ID=""))
        self.repo = self.home / ".ai-shared/config"
        self.cwd = self.home / "workspace"
        self.repo.mkdir(parents=True, mode=0o700)
        self.cwd.mkdir()
        self.enterContext(patch.object(Path, "cwd", return_value=self.cwd))
        self.ag = self.home / ".gemini/antigravity"
        self.ag.mkdir(parents=True)
        self.config = self.repo / "trial.local.toml"
        self.identity = "antigravity@wsl:abc"
        self.command("project", "add", "trial", "--apply")
        self.log = self.ag / "brain/abc/.system_generated/logs/transcript_full.jsonl"
        self.log.parent.mkdir(parents=True)
        self.log.write_text(json.dumps(dict(type="USER_INPUT", source="USER_EXPLICIT",
            status="DONE", created_at="2026-09-04T10:00:00Z", content="only approved history"))+"\n")
        self.database = self.ag / "conversation_summaries.db"
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""CREATE TABLE conversation_summaries(conversation_id,title,workspace_uris,
                       parent_conversation_id,last_user_input_time,preview)""")
            db.executemany("INSERT INTO conversation_summaries VALUES(?,?,?,?,?,?)", [
                ("abc", "验证 Sample", json.dumps([str(self.home)]), None, "2026-04-10", "hidden"),
                ("child", "验证子任务", "[]", "abc", "2026-04-12", "hidden"),
                ("private", "验证 password=example", "[]", None, "2026-04-11", "hidden")])

    def command(self, *args):
        return cli._run(cli._parser().parse_args(args))

    def test_find_only_queries_metadata(self):
        with patch("ai_bridge.adapters.antigravity.discover", side_effect=AssertionError()):
            result = self.command("project", "find", "antigravity", "--title", "验证")
            self.assertEqual([r["id"] for r in result["candidates"]], ["antigravity@wsl:private", self.identity])
            result = self.command("project", "find", "antigravity", "--recent", "--show-titles")
            self.assertEqual([c["title"] for c in result["candidates"]], ["验证 password=[REDACTED]", "验证 Sample"])
            self.assertNotIn("hidden", str(result))
            self.assertFalse((self.repo / ".local").exists())
            for route in (("--limit", "21", "--recent"), ("--title", "password=x"),
                          ("--host", "windows", "--recent")):
                with self.assertRaises(ValueError):
                    self.command("project", "find", "antigravity", *route)

    def test_attach_verify_and_revoke(self):
        self.config.write_text(self.config.read_text().replace("include = []", "include = [] # 留下"))
        previous = self.config.read_bytes()
        self.assertFalse(self.command("project", "link", self.identity)["applied"])
        self.assertEqual(self.config.read_bytes(), previous)
        self.assertFalse((self.repo / ".local").exists())
        self.assertIn("没有", self.command("--here", "search", "approved")["empty_reason"])
        self.assertTrue(self.command("project", "link", self.identity, "--apply")["applied"])
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertIn("# 留下", self.config.read_text())
        self.assertEqual(self.command("--here", "search", "approved")["results"][0]["excerpt"],
                         "only approved history")
        self.command("project", "unlink", self.identity, "--apply")
        self.assertEqual(previous, self.config.read_bytes())
        with self.assertRaises(ValueError):
            self.command("--here", "search", "approved", "--cached")
        self.assertEqual(self.command("--here", "search", "approved")["results"], [])

    def test_summary_change_between_discovery_link_and_cached_read(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("ALTER TABLE conversation_summaries ADD COLUMN killed DEFAULT 0")
            db.execute("ALTER TABLE conversation_summaries ADD COLUMN nesting_depth DEFAULT 0")
        original = self.config.read_bytes()
        for field, bad, good in (("killed", 1, 0), ("nesting_depth", 1, 0),
                                 ("workspace_uris", '["/one","/two"]', "[]"),
                                 ("workspace_uris", '["relative"]', "[]")):
            with self.subTest(field=field, value=bad):
                self.command("project", "link", self.identity, "--apply")
                self.assertTrue(self.command("--here", "search", "approved")["results"])
                with closing(sqlite3.connect(self.database)) as db, db:
                    db.execute(f"UPDATE conversation_summaries SET {field}=? WHERE conversation_id='abc'", (bad,))
                self.assertFalse(self.command("--here", "search", "approved", "--cached")["results"])
                with self.assertRaises(ValueError):
                    self.command("--here", "project", "sync")
                self.command("project", "unlink", self.identity, "--apply")
                with self.assertRaises(ValueError):
                    self.command("project", "link", self.identity, "--apply")
                self.assertEqual(original, self.config.read_bytes())
                with closing(sqlite3.connect(self.database)) as db, db:
                    db.execute(f"UPDATE conversation_summaries SET {field}=? WHERE conversation_id='abc'", (good,))

    def test_manual_codex_link_requires_verifiable_root(self):
        path = self.home / ".codex/sessions/rollout-fork.jsonl"
        path.parent.mkdir(parents=True)
        for meta in (dict(agent_path="orphan"), dict(forked_from_id=""), dict(thread_source="subagent")):
            header = dict(type="session_meta", payload=dict(id="fork", cwd=str(self.home), **meta))
            path.write_text(json.dumps(header) + "\n")
            with self.assertRaises(ValueError):
                self.command("project", "link", "codex@wsl:fork", "--apply")

    def test_missing_summary_cannot_convert_verified_history_to_offline_archive(self):
        before = self.config.read_bytes().replace(b"\n", b"\r\n")
        self.config.write_bytes(before)
        self.command("project", "link", self.identity, "--apply")
        self.assertIn(self.identity, scope.here(self.repo, self.cwd).verified_sessions)
        self.assertTrue(self.command("--here", "search", "approved")["results"])
        self.database.rename(self.database.with_suffix(".offline"))
        self.assertEqual(self.command("--here", "project", "plan")["missing_ids"], 1)
        self.assertFalse(self.command("--here", "search", "approved", "--cached")["results"])
        with self.assertRaises(ValueError):
            self.command("--here", "search", "approved")
        self.command("project", "unlink", self.identity, "--apply")
        self.assertEqual(self.config.read_bytes(), before)
        # Legacy explicit archives remain usable, including offline unlink.
        self.config.write_bytes(before.replace(b"include = []", b'include = ["antigravity@wsl:abc"]'))
        self.assertTrue(self.command("--here", "search", "approved")["results"])
        self.command("project", "unlink", self.identity, "--apply")
        self.assertEqual(self.config.read_bytes(), before)

    def test_verified_sessions_and_legacy_grants_cannot_collide(self):
        before = self.config.read_text()
        for prefix in ('verified_sessions = false', 'verified_sessions = ["unknown@wsl:a"]',
                       'verified_sessions = ["codex@wsl:x", "codex@wsl:x"]',
                       'verified_sessions = ["antigravity@wsl:abc"]'):
            with self.assertRaises(ValueError):
                scope.Project.parse(prefix + "\n" + before.replace("include = []",
                                                               'include = ["antigravity@wsl:abc"]'))
        self.command("project", "link", self.identity, "--apply")
        original = self.config.read_text().replace("\n", " # 备注\n", 1)
        self.config.write_text(original)
        self.command("project", "unlink", self.identity, "--apply")
        self.assertIn("# 备注", self.config.read_text())
        self.assertEqual(scope.Project.load(self.config), scope.Project.parse(before))

    def test_single_project_codex_cached_pin_rechecks_duplicate_and_replacement(self):
        logs = self.home / ".codex/sessions"
        logs.mkdir(parents=True)
        log = logs / "rollout-test.jsonl"
        def write(path, cwd):
            payload = dict(type="session_meta", payload=dict(id="example", cwd=str(cwd)))
            msg = dict(type="response_item", payload=dict(type="message", role="user",
                       content=[dict(type="input_text", text="example sample")]))
            path.write_text(json.dumps(payload) + "\n" + json.dumps(msg) + "\n")
        write(log, self.home)
        self.command("project", "link", "codex@wsl:example", "--apply")
        self.assertTrue(self.command("--here", "search", "sample")["results"])
        write(log.with_name("rollout-other.jsonl"), self.home / "other")
        self.assertFalse(self.command("--here", "search", "sample", "--cached")["results"])
        with self.assertRaises(ValueError):
            self.command("--here", "project", "sync")

    def test_refuse_bad_cross_project_and_duplicate(self):
        previous = self.config.read_bytes()
        for identity in ("antigravity@wsl:none", "../abc", "antigravity@wsl:..", "codex@wsl:no"):
            with self.assertRaises(ValueError):
                self.command("project", "link", identity, "--apply")
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.command("project", "link", self.identity, "--app")
        other = self.home / "different"
        other.mkdir()
        with patch.object(Path, "cwd", return_value=other):
            self.command("project", "add", "other", "--include", self.identity, "--apply")
        with self.assertRaisesRegex(ValueError, "其他项目"):
            self.command("project", "link", self.identity, "--apply")
        self.assertEqual(previous, self.config.read_bytes())

    def test_offline_unlink_and_failed_publication(self):
        previous = self.config.read_bytes()
        with patch("ai_bridge.store.os.replace", side_effect=OSError()), self.assertRaises(OSError):
            self.command("project", "link", self.identity, "--apply")
        self.assertEqual(list(self.repo.iterdir()), [self.config])
        self.assertEqual(self.config.read_bytes(), previous)
        self.command("project", "link", self.identity, "--apply")
        self.log.unlink()
        self.command("project", "unlink", self.identity, "--apply")
        self.assertEqual(self.config.read_bytes(), previous)

    def test_state_collision_rejected(self):
        other = self.repo / "other.local.toml"
        other.write_text(self.config.read_text().replace(str(self.cwd), "/another-valid-root"))
        with self.assertRaisesRegex(ValueError, "重名项目"):
            scope.here(self.repo, self.cwd)


    def set_workspace(self, directory):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id='abc'",
                       (json.dumps([str(directory)]),))

    def test_add_id_already_in_another_workspace(self):
        self.set_workspace(self.cwd)
        other = self.home / "second"
        other.mkdir()
        with patch.object(Path, "cwd", return_value=other):
            with self.assertRaisesRegex(ValueError, "工作区冲突"):
                self.command("project", "add", "second", "--include", self.identity, "--apply")
        self.assertFalse((self.repo / "second.local.toml").exists())

    def test_add_workspace_after_id(self):
        other = self.home / "second"
        other.mkdir()
        self.set_workspace(other)
        self.command("project", "link", self.identity, "--apply")
        with patch.object(Path, "cwd", return_value=other):
            with self.assertRaisesRegex(ValueError, "工作区冲突"):
                self.command("project", "add", "second", "--apply")

    def test_metadata_changed_after_registration(self):
        other = self.home / "second"
        other.mkdir()
        self.command("project", "link", self.identity, "--apply")
        with patch.object(Path, "cwd", return_value=other):
            self.command("project", "add", "second", "--apply")
            self.set_workspace(other)
            self.assertEqual(self.command("--here", "project", "plan")["sources"]["antigravity"], 0)
            profile = self.repo / "second.local.toml"
            self.assertEqual(self.command("-c", str(profile), "project", "plan")["sources"]["antigravity"], 0)
        # The pin keeps the new workspace from auto-importing the session,
        # but cannot authorize the old workspace to read a conflicting log.
        self.assertEqual(self.command("--here", "project", "plan")["sources"]["antigravity"], 0)

    def test_cycle_is_not_a_root(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE conversation_parents(conversation_id, parent_id)")
            db.execute("INSERT INTO conversation_parents VALUES('abc', 'abc')")
        self.assertNotIn(self.identity, str(self.command("project", "find", "antigravity", "--recent")["candidates"]))
        with self.assertRaises(ValueError):
            self.command("project", "link", self.identity, "--apply")

    def test_reads_hold_shared_registry_lock(self):
        import fcntl
        original = cli._history
        def probe(*args):
            fd = os.open(self.repo, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
            return original(*args)
        with patch.object(cli, "_history", side_effect=probe):
            self.command("--here", "project", "plan")
            self.command("-c", str(self.config), "project", "plan")
        with scope.registry_lock(self.repo, write=True):
            pass
