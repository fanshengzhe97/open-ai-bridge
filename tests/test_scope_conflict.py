"""Cross-project authorization checks against synthetic, isolated client homes."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import cli, index, scope
from ai_bridge.adapters import antigravity, codex
from tests.test_pages import uid
from tests.test_source_guard import ag_user, row, user


class ScopeConflictTests(TestCase):
    pin = "antigravity@wsl:alpha"

    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), AI_BRIDGE_HOME="", CODEX_THREAD_ID="", ANTIGRAVITY_CONVERSATION_ID=""))
        self.repo = self.home / ".ai-shared/config"
        self.first = self.home / "first"
        self.second = self.home / "second lab"
        self.ag = self.home / ".gemini/antigravity"
        for path in (self.repo, self.first, self.second, self.ag):
            path.mkdir(mode=0o700, parents=True)
        self.db = self.ag / "conversation_summaries.db"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("""CREATE TABLE conversation_summaries(
                conversation_id,title,workspace_uris,parent_conversation_id,last_user_input_time)""")
            for sid in ("alpha", "beta"):
                db.execute("INSERT INTO conversation_summaries VALUES (?,?, '[]', NULL, 1)", (sid, sid))
                log = self.ag / "brain" / sid / ".system_generated/logs/transcript.jsonl"
                log.parent.mkdir(parents=True)
                log.write_bytes(row(ag_user(sid + " sample " + "长" * 500)))
        self.command("project", "add", "first", "--apply")
        self.profile = self.repo / "first.local.toml"

    def command(self, *args, cwd=None):
        with patch.object(Path, "cwd", return_value=cwd or self.first):
            return cli._run(cli._parser().parse_args(args))

    def move(self, *uris):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id='alpha'",
                       (json.dumps(uris),))

    def register_second(self):
        self.command("project", "add", "second", "--apply", cwd=self.second)

    def test_two_ag_paths_cannot_identify_the_same_physical_transcript(self):
        self.register_second()
        self.move(self.first.as_uri())
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id='beta'",
                       (json.dumps([self.second.as_uri()]),))
        one, two = [self.ag / "brain" / sid / ".system_generated/logs/transcript.jsonl"
                    for sid in ("alpha", "beta")]
        hit, = self.command("--here", "search", "alpha")["results"]
        one.unlink()
        one.hardlink_to(two)
        for cwd in (self.first, self.second):
            for flags in (("--cached",), ()):
                if cwd == self.second and flags:
                    continue
                self.assertFalse(self.command("--here", "search", "sample", *flags, cwd=cwd)["results"])
            self.assertFalse(self.command("--here", "search", "sample", cwd=cwd)["results"])
        with self.assertRaises(ValueError):
            self.command("--here", "expand", hit["expand_ref"])
        one.unlink()
        self.assertTrue(self.command("--here", "search", "beta", cwd=self.second)["results"])

    def test_codex_turn_move_withholds_the_whole_thread_not_its_neighbors(self):
        self.register_second()
        logs = self.home / ".codex/sessions"
        logs.mkdir(parents=True)
        def start(name):
            return row(dict(type="session_meta", payload=dict(id=name, cwd=str(self.first))))

        def turn(cwd, text):
            return row(dict(type="turn_context", payload=dict(cwd=cwd))) + row(user(text))

        path = logs / "rollout-first.jsonl"
        clean = start("first") + turn(self.first.as_uri(), "before " + "好" * 400)
        path.write_bytes(clean)
        (logs / "rollout-other.jsonl").write_bytes(start("other") + row(user("allowed neighbor")))
        hit, = self.command("--here", "search", "before")["results"]
        # Some clients write an input before the corresponding context metadata.
        with path.open("ab") as stream:
            stream.write(row(user("pending input")))
            stream.write(turn(str(self.second), "private turn"))
            stream.write(turn(str(self.first), "back again"))
        self.assertFalse(self.command("--here", "search", "before", "--cached")["results"])
        synced = self.command("--here", "project", "sync")
        self.assertEqual((synced["workspace_conflicts"], synced["indexed"]), (1, 1))
        for token in ("before", "pending input", "private turn", "back again"):
            for flags in (("--cached",), ()):
                result = self.command("--here", "search", token, *flags)
                self.assertEqual(result["results"], [])
                self.assertEqual(result["workspace_conflicts"], 1)
        self.assertFalse(self.command("--here", "search", "private turn", cwd=self.second)["results"])
        self.assertEqual(self.command("--here", "project", "sync")["bytes_considered"], 0)
        hit2, = self.command("--here", "search", "neighbor")["results"]
        self.assertEqual(hit2["excerpt"], "allowed neighbor")
        with self.assertRaises(ValueError):
            self.command("--here", "expand", hit["expand_ref"])
        path.write_bytes(clean)
        self.assertEqual(self.command("--here", "project", "sync")["workspace_conflicts"], 0)
        self.assertTrue(self.command("--here", "search", "before")["results"])

    def test_foreign_subdirectory_is_blocked_in_both_registration_orders(self):
        self.move((self.second / "experiments").as_uri())
        self.command("project", "link", self.pin, "--apply")
        with self.assertRaisesRegex(ValueError, "工作区冲突"):
            self.register_second()
        self.assertFalse((self.repo / "second.local.toml").exists())
        self.command("project", "unlink", self.pin, "--apply")
        self.register_second()
        for args in (("link", self.pin), ("link", self.pin, "--apply")):
            with self.assertRaisesRegex(ValueError, "其他项目"):
                self.command("project", *args)
        self.assertFalse(self.command("project", "find", "antigravity", "--title", "alpha")["candidates"])
        self.assertFalse(scope.here(self.repo, self.first).selected)

    def test_nested_roots_keep_exact_match_and_pin_only_within_own_boundary(self):
        self.second = self.first / "nested"
        self.second.mkdir()
        self.register_second()
        self.move(self.second.as_uri())
        self.assertEqual(self.command("--here", "project", "plan", cwd=self.second)["sources"]["antigravity"], 1)
        self.move((self.second / "exp").as_uri())
        self.assertEqual(self.command("--here", "project", "plan", cwd=self.second)["sources"]["antigravity"], 0)
        result = self.command("project", "candidates", "antigravity", "--title", "alpha", cwd=self.second)
        self.assertEqual(result["candidates"][0]["id"], self.pin)
        self.command("project", "link", self.pin, "--apply", cwd=self.second)
        hit, = self.command("--here", "search", "alpha", cwd=self.second)["results"]
        self.assertEqual(hit["source"], self.pin)
        self.move((self.first / "nested-elsewhere").as_uri())
        self.assertFalse(self.command("--here", "search", "alpha", "--cached", cwd=self.second)["results"])
        with self.assertRaises(ValueError):
            self.command("--here", "expand", hit["expand_ref"], cwd=self.second)

    def test_codex_cached_pin_moved_to_foreign_subdirectory(self):
        self.register_second()
        logs = self.home / ".codex/sessions"
        logs.mkdir(parents=True)
        path = logs / "rollout-local.jsonl"

        def write(cwd):
            header = dict(type="session_meta", payload=dict(id="local", cwd=str(cwd)))
            path.write_bytes(row(header) + row(user("alpha " + "长" * 500)))

        write(self.home / "second lab extras")
        self.command("project", "link", "codex@wsl:local", "--apply")
        hit, = self.command("--here", "search", "alpha")["results"]
        write(self.second / "src")
        self.assertEqual(self.command("--here", "search", "alpha", "--cached"),
                         self.command("--here", "search", "unmatched", "--cached"))
        with self.assertRaises(ValueError):
            self.command("--here", "expand", hit["expand_ref"])
        with self.assertRaises(ValueError):
            self.command("--here", "project", "sync")

    def test_move_hides_cached_hits_and_references_until_unlink(self):
        self.register_second()
        self.command("project", "link", self.pin, "--apply")
        ref = self.command("--here", "search", "alpha")["results"][0]["expand_ref"]
        self.move(self.second.as_uri())
        for prefix in (("--here",), ("-c", str(self.profile))):
            self.assertEqual(self.command(*prefix, "project", "plan")["missing_ids"], 1)
            # A keyword probe must not reveal even a count for the foreign log.
            self.assertEqual(self.command(*prefix, "search", "alpha", "--cached"),
                             self.command(*prefix, "search", "absent", "--cached"))
            for args in (("expand", ref), ("search", "alpha"), ("resume",)):
                with self.assertRaises(ValueError):
                    self.command(*prefix, *args)
        self.assertFalse(index.search(scope.here(self.repo, self.first), "alpha", "antigravity")["results"])
        self.assertFalse(self.command("--here", "search", "alpha", cwd=self.second)["results"])
        self.command("project", "unlink", self.pin, "--apply")
        self.assertTrue(self.command("--here", "search", "alpha", cwd=self.second)["results"])
        self.assertFalse(self.command("--here", "search", "alpha")["results"])

    def test_multiple_workspaces_do_not_hide_a_conflict(self):
        self.move(self.first.as_uri(), self.second.as_uri())
        self.register_second()
        self.assertFalse(self.command("project", "find", "antigravity", "--title", "alpha",
                                      "--show-titles")["candidates"])
        with self.assertRaisesRegex(ValueError, "其他项目"):
            self.command("project", "link", self.pin, "--apply")
        third = self.home / "third"
        third.mkdir()
        with self.assertRaisesRegex(ValueError, "工作区冲突"):
            self.command("project", "add", "third", "--include", self.pin, "--apply", cwd=third)

    def test_id_only_rechecks_without_listing_siblings(self):
        self.register_second()
        self.command("project", "link", self.pin, "--apply")
        self.profile.write_text(self.profile.read_text().replace(json.dumps([str(self.first)]), "[]"))
        project = scope.named(self.repo, self.profile)
        self.assertFalse(project.roots)
        with patch.object(Path, "iterdir", side_effect=AssertionError("unexpected sibling scan")):
            index.sync(project)
            self.assertTrue(index.search(project, "alpha")["results"])
            self.move(self.first.as_uri(), self.second.as_uri())
            self.assertFalse(index.search(project, "alpha")["results"])
            self.db.rename(self.db.with_suffix(".offline"))
            self.assertFalse(index.search(project, "alpha")["results"])
            with self.assertRaises(ValueError):
                index.sync(project)

    def test_one_snapshot_per_host_for_all_manual_hits(self):
        self.register_second()
        for sid in (self.pin, "antigravity@wsl:beta"):
            self.command("project", "link", sid, "--apply")
        self.command("--here", "project", "sync")
        with patch.object(antigravity, "_metadata", wraps=antigravity._metadata) as read:
            result = self.command("--here", "search", "sample", "--cached")
            self.assertEqual(len(result["results"]), 2)
            self.assertEqual(read.call_count, 1)

    def test_pin_with_unverifiable_or_inherited_workspace_is_withheld(self):
        self.register_second()
        self.command("project", "link", self.pin, "--apply")
        self.command("--here", "project", "sync")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE conversation_summaries SET workspace_uris='?' WHERE conversation_id='alpha'")
        self.assertFalse(self.command("--here", "search", "alpha", "--cached")["results"])
        self.move("invalid-workspace")
        self.assertFalse(self.command("--here", "search", "alpha", "--cached")["results"])
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE conversation_summaries SET workspace_uris='[]',parent_conversation_id='beta' "
                       "WHERE conversation_id='alpha'")
            db.execute("UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id='beta'",
                       (json.dumps([self.home.as_uri(), self.second.as_uri()]),))
        self.assertFalse(self.command("--here", "search", "alpha", "--cached")["results"])
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DELETE FROM conversation_summaries WHERE conversation_id='beta'")
        self.assertFalse(self.command("--here", "search", "alpha", "--cached")["results"])

    def test_codex_workspace_move_and_title_filter(self):
        self.register_second()
        path = self.home / ".codex/sessions/rollout-example.jsonl"
        path.parent.mkdir(parents=True)

        def rollout(cwd):
            path.write_bytes(row(dict(type="session_meta", payload=dict(id="example", cwd=str(cwd))))
                             + row(user("example " + "长" * 500)))

        rollout(self.home)
        self.command("project", "link", "codex@wsl:example", "--apply")
        ref = self.command("--here", "search", "example")["results"][0]["expand_ref"]
        rollout(self.second)
        self.assertFalse(self.command("--here", "search", "example", "--cached")["results"])
        with self.assertRaises(ValueError):
            self.command("--here", "expand", ref)
        with self.assertRaises(ValueError):
            self.command("--here", "search", "sample")
        with closing(sqlite3.connect(self.home / ".codex/state_5.sqlite")) as db, db:
            db.execute("CREATE TABLE threads(id,title,cwd,thread_source,agent_path,archived,updated_at)")
            db.execute("INSERT INTO threads VALUES('example','example',?,'user',NULL,0,2)",
                       (str(self.second),))
            db.execute("INSERT INTO threads VALUES('local','local',?,'user',NULL,0,1)",
                       (str(self.first),))
        titles = self.command("project", "find", "codex", "--recent", "--show-titles")
        self.assertEqual([item["title"] for item in titles["candidates"]], ["local"])

    def test_single_project_cached_root_rejects_duplicate_ids_even_in_same_folder(self):
        logs = self.home / ".codex/sessions"
        logs.mkdir(parents=True)
        original = logs / "rollout-first.jsonl"
        second = logs / "rollout-duplicate.jsonl"
        def data(cwd, msg):
            meta = dict(type="session_meta", payload=dict(id="same", cwd=str(cwd)))
            return row(meta) + row(user(msg + " sample " + "甲" * 200))
        original.write_bytes(data(self.first, "original"))
        for workspace in (self.first, self.second):
            with self.subTest(same_workspace=workspace == self.first):
                hit, = self.command("--here", "search", "sample")["results"]
                second.write_bytes(data(workspace, "ambiguous"))
                self.assertFalse(self.command("--here", "search", "sample", "--cached")["results"])
                with self.assertRaises(ValueError):
                    self.command("--here", "expand", hit["expand_ref"])
                self.assertFalse(self.command("--here", "search", "sample")["results"])
                self.assertFalse(self.command("--here", "search", "sample")["results"])
                second.unlink()
                self.assertEqual(self.command("--here", "search", "sample")["results"][0]["excerpt"],
                                 hit["excerpt"])

    def test_competing_rollout_invalidates_untouched_file_and_old_ref(self):
        self.register_second()
        logs = self.home / ".codex/sessions"
        logs.mkdir(parents=True)

        def rollout(name, sid, workspace):
            header = dict(type="session_meta", payload=dict(id=sid, cwd=str(workspace)))
            (logs / f"rollout-{name}.jsonl").write_bytes(row(header) + row(user(sid + " sample " + "长" * 500)))

        rollout("alpha", "alpha", self.first)
        rollout("beta", "beta", self.first)
        ref = self.command("--here", "search", "alpha")["results"][0]["expand_ref"]
        rollout("extra", "alpha", self.second)
        with patch.object(codex, "discover", wraps=codex.discover) as read:
            result = self.command("--here", "search", "sample", "--cached")
            self.assertEqual(read.call_count, 1)
            self.assertEqual([r["source"] for r in result["results"]], ["codex@wsl:beta"])
            self.assertEqual(result["stale_matches"], 0)
        with self.assertRaises(ValueError):
            self.command("--here", "expand", ref)

    def test_paginated_head_switch_rechecks_the_cutoff(self):
        self.register_second()
        logs = self.home / ".codex/sessions"
        logs.mkdir(parents=True)
        sid = uid(1)
        meta = dict(id=sid, session_id=sid, cwd=str(self.first), thread_source="user",
                    history_mode="paginated", creator_user_id="owner", creator_account_id="owner")
        path = logs / f"rollout-{sid}.jsonl"
        header = row(dict(type="session_meta", payload=meta))
        path.write_bytes(header + row(user("withdrawn " + "长" * 500)))
        state = self.home / ".codex/state_5.sqlite"
        with closing(sqlite3.connect(state)) as db, db:
            db.execute("""CREATE TABLE threads(id,rollout_path,cwd,thread_source,agent_path,
                        history_mode,creator_user_id,creator_account_id)""")
            db.execute("INSERT INTO threads VALUES(?,?,?,'user',NULL,'paginated','owner','owner')",
                       (sid, str(path), str(self.first)))
        ref = self.command("--here", "search", "withdrawn")["results"][0]["expand_ref"]
        meta["history_base"] = dict(thread_id=sid, end_byte_offset=len(header), end_ordinal_exclusive=1)
        tip = logs / f"rollout-{uid(2)}.jsonl"
        tip.write_bytes(row(dict(type="session_meta", payload=meta)) + row(user("active")))
        with closing(sqlite3.connect(state)) as db, db:
            db.execute("UPDATE threads SET rollout_path=?", (str(tip),))
        cached = self.command("--here", "search", "withdrawn", "--cached")
        self.assertEqual((cached["results"], cached["stale_matches"]), ([], 0))
        with self.assertRaises(ValueError):
            self.command("--here", "expand", ref)
        self.assertTrue(self.command("--here", "search", "active")["results"])
