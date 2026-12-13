"""No real profiles. Exercise the first relevant copy after a client change."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import cli, compatibility, preflight, scope
from ai_bridge.adapters import snapshot


class NativeChecks(TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), AI_BRIDGE_HOME="", CODEX_THREAD_ID="", ANTIGRAVITY_CONVERSATION_ID=""))
        self.path = self.home / ".gemini/antigravity/conversation_summaries.db"
        self.log = self.path.parent / "brain/test/.system_generated/logs/transcript_full.jsonl"
        self.log.parent.mkdir(parents=True)
        self.log.write_text(json.dumps(dict(
            step_index=0, type="PLANNER_RESPONSE", source="MODEL", status="DONE",
            content="visible-synthetic", created_at="2026-12-01T01:01:01Z")) + "\n")
        self.update("""
            CREATE TABLE conversation_summaries(
                conversation_id, workspace_uris, parent_conversation_id, step_count,
                nesting_depth, project_id, killed, status, not_fully_idle, secret_column);
            CREATE TABLE conversation_parents(conversation_id, parent_id);
            INSERT INTO conversation_summaries VALUES(
                'test', '["/work/lab"]', NULL, 1, 0, 'local', 0, 'idle', 0, 'private');
            PRAGMA user_version=3;
        """)
        self.config = self.home / "fixture.toml"
        self.config.write_text(f"""version=1
project="lab"
state_dir="{self.home}/state"
roots=["/work/lab"]
[homes]
wsl="{self.home}"
""")
        self.project = scope.Project.load(self.config)
        provider = "antigravity"
        base = list(compatibility._LAYOUT[provider])
        base[3] = compatibility.inspect(self.home, provider)["layout"]
        self.enterContext(patch.dict(compatibility._LAYOUT, {provider: tuple(base)}))

    def update(self, statements):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(statements)

    def cli(self, *argv):
        return cli._run(cli._parser().parse_args(["-c", str(self.config), *argv]))

    def test_first_access_only_uses_needed_copy_metadata_and_preserves_normal_result_shape(self):
        original = compatibility.layout

        def audited(db, *args, **kwargs):
            # Automatic checks never look at titles, thread rows or history.
            def guard(op, table, column, *rest):
                if op == sqlite3.SQLITE_READ and table not in ("sqlite_master", "sqlite_schema"):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            db.set_authorizer(guard)
            try:
                return original(db, *args, **kwargs)
            finally:
                db.set_authorizer(None)

        before = self.path.read_bytes()
        with patch.object(compatibility, "layout", side_effect=audited) as check, \
                patch.object(snapshot.shutil, "copyfile", wraps=shutil.copyfile) as copy:
            self.assertFalse(self.cli("search", "--from", "codex", "visible")["results"])
            self.assertEqual((check.call_count, copy.call_count), (0, 0))
            result = self.cli("search", "--from", "antigravity", "visible")
            self.assertEqual(result["results"][0]["excerpt"], "visible-synthetic")
            self.assertNotIn("compatibility_hint", result)
            self.assertEqual((check.call_count, copy.call_count), (1, 1))
            self.assertEqual(self.cli("search", "visible", "--cached"), result)
            self.assertEqual((check.call_count, copy.call_count), (2, 2))
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual({p.name for p in self.path.parent.iterdir()},
                         {"conversation_summaries.db", "brain"})

    def test_optional_column_or_version_refreshes_user_hint_without_data(self):
        self.assertNotIn("compatibility_hint", self.cli("project", "plan"))
        self.update("ALTER TABLE conversation_summaries ADD COLUMN secret_new_field")
        for statement in ("", "PRAGMA user_version=7"):
            self.update(statement)
            result = self.cli("project", "plan")
            hint = result["compatibility_hint"]
            self.assertIn("doctor --probe", hint)
            for private in ("secret", "private", "visible", str(self.home)):
                self.assertNotIn(private, hint)
        self.assertFalse(self.project.directory.exists())

    def test_removing_a_modern_boundary_rolls_back_and_legacy_cannot_be_used_as_fallback(self):
        self.assertEqual(self.cli("project", "sync")["indexed"], 1)
        index = self.project.directory / "index.sqlite3"
        before = index.read_bytes()
        self.update("ALTER TABLE conversation_summaries DROP COLUMN step_count")
        with self.assertRaisesRegex(ValueError, "doctor --probe"):
            self.cli("project", "sync", "--rebuild")
        self.assertEqual(index.read_bytes(), before)
        with patch("ai_bridge.index._import_thread", side_effect=AssertionError("unsafe diagnostic")):
            diagnostic = self.cli("doctor", "--probe")
            self.assertEqual(diagnostic["parser_probe"]["antigravity"]["status"], "failed")
            self.assertEqual(compatibility.probe(self.project, "antigravity")["status"], "failed")
        self.assertEqual(diagnostic["status"], "error")
        self.assertTrue(diagnostic["compatibility"]["antigravity@wsl"]["unsafe_routing"])
        self.update("ALTER TABLE conversation_summaries ADD COLUMN step_count DEFAULT 1;")
        self.assertEqual(self.cli("project", "sync")["indexed"], 1)
        self.update("DROP TABLE conversation_parents")
        with self.assertRaisesRegex(ValueError, "doctor --probe"):
            self.cli("project", "plan")
        self.update("PRAGMA user_version=0")
        self.assertEqual(self.cli("project", "sync")["indexed"], 1)
        self.update("CREATE TABLE conversation_parents(conversation_id, renamed)")
        with self.assertRaisesRegex(ValueError, "doctor --probe"):
            self.cli("project", "plan")

    def test_cached_moved_or_incompatible_match_indistinguishable_from_absent(self):
        self.cli("project", "sync")
        for sql in ("""UPDATE conversation_summaries SET workspace_uris='["/other"]';
                       PRAGMA user_version=4""",
                    "ALTER TABLE conversation_summaries DROP COLUMN parent_conversation_id"):
            self.update(sql)
            result = self.cli("search", "--cached", "visible")
            self.assertFalse(result["results"])
            self.assertEqual(result, self.cli("search", "--cached", "absent"))
            self.assertNotIn("compatibility_hint", result)

    def test_cached_access_cannot_disclose_a_match_when_db_path_becomes_unsafe(self):
        self.cli("project", "sync")
        target = self.path.with_name("old")
        self.path.rename(target)
        self.path.symlink_to(target)
        self.assertEqual(self.cli("search", "--cached", "visible"),
                         self.cli("search", "--cached", "absent"))
        with self.assertRaises(ValueError):
            self.cli("search", "visible")

    def test_cached_keyword_cannot_disclose_a_match_when_page_head_is_unavailable(self):
        from tests.test_pages import PageTests
        pages = PageTests()
        self.addCleanup(pages.doCleanups)
        pages.setUp()
        self.config = pages.project.directory.parents[1] / "project.toml"
        self.assertTrue(self.cli("search", "记录")["results"])
        newer = pages.state.with_name("state_6.sqlite")
        newer.touch()
        for issue in ("newer", "missing"):
            if issue == "missing":
                newer.unlink()
                pages.state.unlink()
            with self.assertRaisesRegex(ValueError, "状态库"):
                self.cli("search", "记录")
            hidden = self.cli("search", "--cached", "记录")
            self.assertFalse(hidden["results"])
            self.assertEqual(hidden, self.cli("search", "--cached", "absent"))


    def test_candidates_and_binding_never_share_weaker_requirements(self):
        path = self.home / ".codex/state_5.sqlite"
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE threads(id,cwd,thread_source,agent_path,title,archived)")

        @preflight.guarded
        def check(args):
            with snapshot.metadata_copy(path):
                return {"ok": True}

        titles = SimpleNamespace(action="project", project_action="candidates")
        binding = SimpleNamespace(action="bind")
        with snapshot.metadata_request():
            self.assertTrue(check(args=titles)["ok"])
            with self.assertRaisesRegex(ValueError, "codex"):
                check(binding)
            self.assertTrue(check(titles)["ok"])

    def test_changed_client_does_not_prevent_revocation_or_enable_new_grants(self):
        repo = self.home / ".ai-shared/config"
        repo.mkdir(parents=True, mode=0o700)
        path = self.home / "private-workspace"
        path.mkdir()
        self.update("UPDATE conversation_summaries SET workspace_uris='[]', project_id='outside-of-project'")
        self.enterContext(patch.object(Path, "cwd", return_value=path))

        def request(action, arg):
            command = cli._parser().parse_args(["project", action, arg, "--apply"])
            return cli._run(args=command)

        sid = "antigravity@wsl:test"
        self.assertTrue(request("add", "lab")["applied"])
        profile = repo / "lab.local.toml"
        before = profile.read_bytes()
        self.assertTrue(request("link", sid)["applied"])
        self.update("DROP TABLE conversation_parents")
        self.assertTrue(request("unlink", sid)["applied"])
        with self.assertRaisesRegex(ValueError, "doctor --probe"):
            request("link", sid)
        self.assertEqual(profile.read_bytes(), before)
        self.assertFalse((repo / ".local").exists())

    def test_nested_diagnostics_and_adapter_errors_do_not_echo_source_text(self):
        @preflight.guarded
        def read(args):
            if args.action == "doctor":
                with snapshot.metadata_copy(self.path):
                    return {"ok": True}
            self.assertTrue(read(SimpleNamespace(action="doctor"))["ok"])
            with snapshot.metadata_copy(self.path):
                self.fail("unknown copy should be withheld")

        with patch.object(compatibility, "layout", side_effect=sqlite3.DatabaseError("private title")):
            with self.assertRaisesRegex(ValueError, "antigravity") as caught:
                read(SimpleNamespace(action="plan"))
        self.assertNotIn("private", str(caught.exception))

    def test_wal_changes_invalidate_preflight_without_persisting_state(self):
        @preflight.guarded
        def read(args):
            with snapshot.metadata_copy(self.path):
                return {"ok": True}

        command = SimpleNamespace(action="plan")
        with closing(sqlite3.connect(self.path)) as db, snapshot.metadata_request(), \
                patch.object(compatibility, "layout", wraps=compatibility.layout) as check:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA wal_autocheckpoint=0")
            self.assertEqual(read(command), read(command))
            self.assertEqual(check.call_count, 1)
            db.execute("PRAGMA user_version=4")
            db.commit()
            before = {p: p.read_bytes() for p in self.path.parent.iterdir() if p.is_file()}
            self.assertIn("compatibility_hint", read(command))
            self.assertEqual(check.call_count, 2)
            self.assertEqual(before, {p: p.read_bytes() for p in before})
            db.execute("DROP TABLE conversation_parents")
            db.commit()
            with self.assertRaisesRegex(ValueError, "doctor --probe"):
                read(command)
            self.assertEqual(check.call_count, 3)
        self.assertFalse(self.project.directory.exists())


    def test_no_metadata_needed_for_doctor_or_offline_archive(self):
        self.path.unlink()
        self.assertEqual(self.cli("doctor")["compatibility"]["antigravity@wsl"]["status"], "missing")
        self.assertEqual(self.cli("project", "plan")["sources"]["antigravity"], 0)
        self.config.write_text(self.config.read_text().replace(
            'roots=["/work/lab"]', 'include=["antigravity@wsl:test"]'))
        with patch.object(compatibility, "layout", side_effect=AssertionError()):
            self.assertEqual(self.cli("project", "plan")["sources"]["antigravity"], 1)
        self.assertFalse(self.project.directory.exists())

    def test_guard_is_local_and_restored_even_on_exceptions(self):
        self.update("DROP TABLE conversation_parents")
        gate = Barrier(2)

        @preflight.guarded
        def guarded_read(args):
            gate.wait(timeout=5)
            with snapshot.metadata_copy(self.path):
                self.fail("incompatible metadata was accepted")

        def worker(protected):
            with snapshot.metadata_request():
                if protected:
                    with self.assertRaisesRegex(ValueError, "doctor --probe"):
                        guarded_read(SimpleNamespace(action="plan"))
                else:
                    gate.wait(timeout=5)
                with snapshot.metadata_copy(self.path) as db:
                    return db.execute("PRAGMA user_version").fetchone()[0]

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(worker, (False, True))), [3, 3])
