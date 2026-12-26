"""A mixed desktop conversation stays out of every project except for exact approved messages."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import bookmarks, cli, doctor, index, scope


def step(i, text, **kwargs):
    return dict(dict(type="PLANNER_RESPONSE", source="MODEL", status="DONE", step_index=i,
                     created_at=f"2026-12-01T10:10:{i:02}Z", content=text), **kwargs)


class BookmarkTests(TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), AI_BRIDGE_HOME="", CODEX_THREAD_ID="", ANTIGRAVITY_CONVERSATION_ID=""))
        self.repo = self.home / ".ai-shared/config"
        self.repo.mkdir(mode=0o700, parents=True)
        self.alpha = self.home / "work/lab-alpha"
        self.beta = self.home / "work/lab-beta"
        self.parser = cli._parser()
        self.location = self.alpha
        self.enterContext(patch.object(Path, "cwd", side_effect=lambda: self.location))
        self.originals = {}
        for folder in (self.alpha, self.beta):
            folder.mkdir(parents=True)
            self.command("add", folder.name, "--apply", folder=folder)
            self.originals[folder] = self.profile(folder).read_bytes()
        self.identity = "antigravity@wsl:mix"
        root = self.home / ".gemini/antigravity"
        self.log = root / "brain/mix/.system_generated/logs/transcript_full.jsonl"
        self.log.parent.mkdir(parents=True)
        self.rows = [
            step(0, "other private comment"),
            step(1, f"first proof {self.alpha}/train.py " + "试" * 520),
            step(2, f"other proof {self.beta.as_uri()}/report.md"),
            step(3, "second proof ~/work/lab-alpha/log.md", type="USER_INPUT", source="USER_EXPLICIT"),
            step(4, "future proof $HOME/work/lab-alpha/next.md"),
            step(5, f"compared {self.alpha} and {self.beta}"),
            step(6, f"login {self.alpha} password=password"),
            step(7, f"not a final response {self.alpha}", tool_calls=[{"name": "example"}]),
            step(8, f"omitted {self.alpha}", status="RUNNING"),
            step(9, f"not a match {self.alpha}-copy"),
            step(10, f"{self.alpha}/../lab-beta"),
        ]
        self.write()
        self.state = root / "conversation_summaries.db"
        self.update("""CREATE TABLE conversation_summaries(
            conversation_id, project_id, workspace_uris, step_count, status, not_fully_idle,
            killed, nesting_depth, parent_conversation_id)""")
        self.update("""INSERT INTO conversation_summaries VALUES
            ('mix','outside-of-project','[]',11,'CASCADE_RUN_STATUS_IDLE',0,0,0,NULL)""")

    def profile(self, folder):
        return self.repo / f"{folder.name}.local.toml"

    def command(self, *args, folder=None):
        self.location = folder or self.alpha
        return cli._run(self.parser.parse_args(["project", *args]))

    def write(self):
        self.log.write_text("".join(json.dumps(row, ensure_ascii=False)+"\n" for row in self.rows))

    def update(self, sql, params=()):
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute(sql, params)

    def project(self, folder=None):
        return scope.here(self.repo, folder or self.alpha)

    def refs(self, folder=None):
        result = self.command("messages", self.identity, folder=folder)
        self.assertNotIn("proof", str(result))
        return [item["ref"] for item in result["candidates"]]

    def grant(self, *refs, folder=None):
        self.command("bookmark", *refs, "--apply", folder=folder)
        return self.project(folder)

    def test_external_receipts_are_not_bookmark_candidates(self):
        from tests.test_bridge import AG_DELIVERY
        self.rows = [step(0, AG_DELIVERY, type="SYSTEM_MESSAGE", source="SYSTEM"),
                     step(1, f"agent receipt {self.alpha}"),
                     step(2, "next", type="USER_INPUT", source="USER_EXPLICIT"),
                     step(3, f"actual answer {self.alpha}")]
        self.write()
        self.assertEqual(len(self.refs()), 1)
        self.rows.extend([step(2, "rewind", type="CHECKPOINT", source="SYSTEM"),
                          step(4, f"another receipt {self.alpha}")])
        self.write()
        self.assertFalse(self.refs())

    def test_approved_standalone_message_keeps_its_exact_grant_after_source_filter_upgrade(self):
        from tests.test_bridge import AG_DELIVERY
        self.rows = [step(0, AG_DELIVERY, type="SYSTEM_MESSAGE", source="SYSTEM"),
                     step(1, f"chosen result {self.alpha}"),
                     step(2, f"not selected {self.alpha}")]
        self.write()
        # Simulate a grant created before system deliveries were recognized.
        with patch.object(bookmarks.antigravity, "request_origin", return_value=None):
            selected, other = self.refs()
            profile = self.grant(selected)
        self.assertEqual(self.refs(), [selected])
        self.assertEqual(len(index.search(profile, "chosen", refresh=True)["results"]), 1)
        self.assertFalse(index.search(profile, "not selected")["results"])
        with self.assertRaises(ValueError):
            self.grant(other)
        self.rows[1]["content"] = f"changed result {self.alpha}"
        self.write()
        self.assertFalse(self.refs())
        self.assertFalse(index.search(profile, "chosen", refresh=True)["results"])

    def test_selected_messages_only_in_search_no_status_or_resume(self):
        original = self.log.read_bytes()
        first, second, other = self.refs()
        b, = self.refs(self.beta)
        initial = self.project()
        before = self.profile(self.alpha).read_bytes()
        self.assertFalse(self.command("bookmark", first, second)["applied"])
        self.assertEqual(before, self.profile(self.alpha).read_bytes())
        self.grant(first, second)
        beta = self.grant(b, folder=self.beta)
        p = self.project()
        self.assertEqual(initial.policy, p.policy)
        self.assertNotEqual(initial.index_policy, p.index_policy)
        self.assertFalse(list(p.sources("antigravity")))
        self.assertFalse(list(beta.sources("antigravity")))
        self.assertEqual(self.command("bookmarks")["refs"], sorted([first, second]))
        for owner, approved in ((p, ["first", "second"]), (beta, ["other"])):
            stats = index.sync(owner)
            self.assertEqual(stats["indexed"], len(approved))
            self.assertEqual(stats["bookmarks"], len(approved))
            hits = index.search(owner, "proof", provider="antigravity")["results"]
            self.assertCountEqual([item["excerpt"].split()[0] for item in hits], approved)
            self.assertTrue(all(item["bookmark"] and item["source"] == self.identity for item in hits))
            self.assertLessEqual(sum(len(item["excerpt"].encode()) for item in hits), 900)
            with patch.object(bookmarks, "records", side_effect=AssertionError("read unchanged log")):
                self.assertEqual(index.sync(owner)["bytes_considered"], 0)
                self.assertEqual(index.search(owner, "proof", refresh=True)["results"], hits)
            with patch.object(bookmarks, "resolve", side_effect=AssertionError("touched bookmarks")):
                self.assertFalse(index.search(owner, "proof", documents=True, refresh=True)["results"])
            self.assertFalse(index.search(owner, "future")["results"])
            self.assertFalse(index.search(owner, "private comment")["results"])
            self.assertFalse(index.search(owner, "proof", provider="codex")["results"])
        self.assertEqual(self.log.read_bytes(), original)
        self.assertEqual(len(index.search(p, "proof")["results"]), 2)
        self.location = self.alpha
        brief = cli._run(self.parser.parse_args(
            ["--here", "search", "--from", "antigravity", "--compact", "--", "proof"]))
        self.assertEqual(brief["source"], self.identity)
        self.assertEqual(len(brief["results"]), 2)
        self.assertTrue(all(v["bookmark"] and "source" not in v for v in brief["results"]))
        marked = index.search(p, "first")["results"][0]["expand_ref"]
        self.assertTrue(index.expand(p, marked)["result"]["bookmark"])
        with self.assertRaises(ValueError):
            index.expand(beta, marked)
        with self.assertRaises(ValueError):
            self.command("bookmark", b, "--apply")
        with self.assertRaises(ValueError):
            self.command("link", self.identity, "--apply", folder=self.beta)
        self.assertEqual(doctor.check(p, self.repo, self.home, probe=True)["bookmarks"]["verified"], 2)

    def test_probe_distinguishes_temporarily_busy_offline_and_invalid(self):
        p = self.grant(*self.refs()[:2])
        def check():
            return doctor.check(p, self.repo, self.home, probe=True)
        self.assertEqual(check()["bookmarks"], dict(granted=2, verified=2))
        self.assertEqual(index.sync(p)["bookmarks"], 2)
        for status, idle in (("CASCADE_RUN_STATUS_RUNNING", 0), ("CASCADE_RUN_STATUS_IDLE", 1)):
            self.update("UPDATE conversation_summaries SET status=?,not_fully_idle=?", (status, idle))
            with patch.object(bookmarks, "records", side_effect=AssertionError):
                out = check()
                self.assertEqual(out["bookmarks"], dict(granted=2, verified=0, busy=2))
                self.assertNotIn("inactive_bookmarks", out["errors"])
                self.assertFalse(index.search(p, "proof")["results"])
                self.assertEqual(index.sync(p)["busy_bookmarks"], 2)
                self.assertEqual(index.search(p, "proof", refresh=True)["busy_bookmarks"], 2)
                self.assertEqual(index.search(p, "proof")["unindexed_bookmarks"], 2)
        self.update("UPDATE conversation_summaries SET status='UNKNOWN',not_fully_idle=0")
        self.assertEqual(check()["bookmarks"], dict(granted=2, verified=0, unavailable=2))
        self.assertIn("2 条历史引用暂不可用，涉及 1 个来源", check()["bookmark_notice"])
        self.update("UPDATE conversation_summaries SET status='CASCADE_RUN_STATUS_IDLE'")
        self.assertEqual(check()["bookmarks"]["verified"], 2)
        self.update("UPDATE conversation_summaries SET killed=1")
        self.assertEqual(check()["bookmarks"], dict(granted=2, verified=0, inactive=2))
        self.update("UPDATE conversation_summaries SET killed=0")
        self.log.unlink()
        self.assertEqual(check()["bookmarks"], dict(granted=2, verified=0, unavailable=2))
        self.state.unlink()
        self.assertEqual(check()["bookmarks"]["unavailable"], 2)

    def test_missing_chat_is_distinct_from_an_offline_catalog_and_recovers_only_after_verification(self):
        p = self.grant(*self.refs()[:2])
        def check():
            return doctor.check(p, self.repo, self.home, probe=True)
        original = self.profile(self.alpha).read_bytes()
        old = index.search(p, "first", refresh=True)["results"][0]["expand_ref"]
        self.update("UPDATE conversation_summaries SET conversation_id='other'")
        self.assertEqual(check()["bookmarks"]["unavailable"], 2)
        folder = self.log.parents[2]
        moved = folder.rename(folder.with_name("detached"))
        out = check()
        self.assertEqual(out["status"], "review")
        self.assertEqual(out["bookmarks"], dict(granted=2, verified=0, missing=2))
        self.assertIn("2 条历史引用缺少原会话", out["bookmark_notice"])
        self.assertFalse(index.search(p, "first")["results"])
        with self.assertRaises(ValueError):
            index.expand(p, old)
        self.assertEqual(index.sync(p)["missing_bookmarks"], 2)
        off = self.state.rename(self.state.with_suffix(".offline"))
        self.assertIn("unavailable_bookmarks", check()["errors"])
        off.rename(self.state)
        moved.rename(folder)
        self.update("UPDATE conversation_summaries SET conversation_id='mix'")
        self.assertEqual(check()["bookmarks"], dict(granted=2, verified=2))
        self.assertTrue(index.search(p, "first", refresh=True)["results"])
        self.assertEqual(original, self.profile(self.alpha).read_bytes())

    def test_edits_revoke_cached_and_expanded_content_even_with_equal_size(self):
        p = self.grant(self.refs()[0])
        hit = index.search(p, "first", refresh=True)["results"][0]
        self.rows[1]["content"] = self.rows[1]["content"].replace("first", "third")
        self.write()
        self.assertFalse(index.search(p, "first")["results"])
        with self.assertRaises(ValueError):
            index.expand(p, hit["expand_ref"])
        self.assertEqual(index.sync(p)["inactive_bookmarks"], 1)
        self.assertFalse(index.search(p, "proof")["results"])
        self.assertEqual(doctor.check(p, self.repo, self.home, probe=True)["bookmarks"]["verified"], 0)

    def test_bookmark_changes_keep_ordinary_expansions_and_rowids(self):
        native = self.log.parents[3] / "normal/.system_generated/logs/transcript_full.jsonl"
        native.parent.mkdir(parents=True)
        native.write_text(json.dumps(step(0, "baseline " + "正文" * 400)) + "\n")
        self.update("""INSERT INTO conversation_summaries VALUES
            ('normal','lab',?,1,'CASCADE_RUN_STATUS_IDLE',0,0,0,NULL)""",
                    (json.dumps([self.alpha.as_uri()]),))
        old = index.search(self.project(), "baseline", "antigravity", refresh=True)
        ref = old["results"][0]["expand_ref"]
        content = index.expand(self.project(), ref)
        saved = self.refs()[0]
        p = self.grant(saved)
        self.assertEqual(index.search(p, "baseline", "antigravity", refresh=True), old)
        self.assertEqual(index.expand(p, ref), content)
        self.assertEqual(index.sync(p)["bookmarks"], 1)
        self.assertEqual(index.search(p, "baseline", "antigravity", refresh=True), old)
        self.command("unbookmark", saved, "--apply")
        stats = index.sync(self.project())
        self.assertEqual((stats["added"], stats["bytes_considered"], stats["indexed"]), (0, 0, 1))
        self.assertEqual(index.expand(self.project(), ref), content)

    def test_no_inheritance_on_append_duplicate_step_or_metadata_reassignment(self):
        ref = self.refs()[0]
        p = self.grant(ref)
        index.sync(p)
        self.rows.append(step(11, f"late proof {self.alpha}"))
        self.write()
        self.update("UPDATE conversation_summaries SET step_count=12")
        self.assertFalse(index.search(p, "first")["results"])
        self.assertEqual(len(index.search(p, "proof", refresh=True)["results"]), 1)
        self.assertFalse(index.search(p, "late")["results"])
        self.rows.append(step(1, f"rewritten proof {self.alpha}"))
        self.write()
        self.assertEqual(index.sync(p)["bookmarks"], 0)
        self.rows.pop()
        self.write()
        self.assertEqual(index.sync(p)["bookmarks"], 1)
        self.update("UPDATE conversation_summaries SET step_count=1")
        self.assertFalse(index.search(p, "first")["results"])
        self.assertEqual(index.sync(p)["bookmarks"], 0)
        self.update("UPDATE conversation_summaries SET step_count=12,workspace_uris=?",
                    (json.dumps([self.alpha.as_uri()]),))
        self.assertFalse(index.search(p, "proof", refresh=True)["results"])
        self.assertFalse(list(p.sources()))
        self.update("UPDATE conversation_summaries SET workspace_uris=?", (json.dumps([self.beta.as_uri()]),))
        self.assertFalse(index.search(self.project(self.beta), "proof", refresh=True)["results"])

    def test_skipping_over_a_previous_bookmark_on_a_new_branch(self):
        p = self.grant(self.refs()[1])
        self.assertEqual(index.sync(p)["bookmarks"], 1)
        self.rows.extend([step(2, "restart"), step(8, "jump forward")])
        self.write()
        self.assertFalse(index.search(p, "second", refresh=True)["results"])
        self.assertEqual(index.sync(p)["bookmarks"], 0)
        self.assertEqual(len(self.refs()), 1)

    def test_revoke_when_offline_and_preserve_unrelated_configuration(self):
        refs = self.refs()[:2]
        p = self.grant(*refs)
        old = index.search(p, "first", refresh=True)["results"][0]["expand_ref"]
        self.command("unbookmark", refs[0], "--apply")
        with self.assertRaises(ValueError):
            index.expand(self.project(), old)
        self.assertEqual(index.sync(self.project())["bookmarks"], 1)
        self.state.unlink()
        self.assertFalse(index.search(self.project(), "second")["results"])
        self.command("unbookmark", refs[1], "--apply")
        self.assertEqual(self.profile(self.alpha).read_bytes(), self.originals[self.alpha])
        with self.assertRaises(ValueError):
            index.search(self.project(), "second")
        self.assertEqual(index.sync(self.project())["indexed"], 0)

    def test_no_unverified_fallback_or_replacement(self):
        first = self.refs()[0]
        self.update("UPDATE conversation_summaries SET killed=1")
        with self.assertRaises(ValueError):
            self.grant(first)
        self.update("UPDATE conversation_summaries SET killed=0, parent_conversation_id='parent'")
        with self.assertRaises(ValueError):
            self.grant(first)
        self.update("UPDATE conversation_summaries SET parent_conversation_id=NULL, not_fully_idle=1")
        with self.assertRaises(ValueError):
            self.grant(first)
        self.update("UPDATE conversation_summaries SET not_fully_idle=0")
        self.log.with_name("duplicate").hardlink_to(self.log)
        with self.assertRaises(ValueError):
            self.grant(first)
        self.log.with_name("duplicate").unlink()
        self.log.rename(self.log.with_name("transcript.jsonl"))
        with self.assertRaises(ValueError):
            self.grant(first)

    def test_project_bound_refs_and_explicit_full_grants_do_not_overlap(self):
        original = self.refs()[0]
        with self.assertRaises(ValueError):
            self.grant(original, folder=self.beta)
        for ref in ("../", "codex@wsl:bad/0."+"a"*32, original[:-2]+"xx", "invalid"):
            with self.assertRaises(ValueError):
                self.grant(ref)
        with self.assertRaises(ValueError):
            self.grant(original, original)
        self.command("link", self.identity, "--apply", folder=self.beta)
        with self.assertRaises(ValueError):
            self.grant(original)
        self.assertEqual(self.profile(self.alpha).read_bytes(), self.originals[self.alpha])

    def test_personal_home_alias_idle_and_content_checks(self):
        self.update("UPDATE conversation_summaries SET project_id='home',workspace_uris=?",
                    (json.dumps([self.home.as_uri()]),))
        preview = self.command("messages", self.identity, "--show-excerpts", "--limit", "1")
        self.assertEqual(preview["total"], 3)
        self.assertLessEqual(len(preview["candidates"][0]["excerpt"].encode()), 300)
        self.assertEqual(len(self.command("messages", self.identity, "--offset", "2")["candidates"]), 1)
        p = self.grant(self.refs()[0])
        self.assertEqual(index.sync(p)["indexed"], 1)
        self.update("UPDATE conversation_summaries SET project_id='changed'")
        self.assertFalse(index.search(p, "first")["results"])
        self.assertEqual(index.sync(p)["indexed"], 0)
        self.assertFalse(index.search(p, "proof")["results"])

    def test_multiple_bookmarks_share_only_the_original_offsets_across_projects(self):
        one = self.refs()[0]
        beta = self.refs(self.beta)[0]
        self.grant(one)
        self.grant(beta, folder=self.beta)
        fake = one.rpartition(".")[0] + "." + "0" * 32
        path = self.profile(self.beta)
        path.write_text(path.read_text().replace(beta, fake))
        with self.assertRaises(ValueError):
            self.project()
        with self.assertRaises(ValueError):
            self.project(self.beta)
