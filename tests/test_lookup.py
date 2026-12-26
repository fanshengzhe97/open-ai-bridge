"""Cross-project lookup is opt-in and does not register the target."""
import os
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import cli, turns
from tests import test_bridge, test_bookmarks


class LookupTests(TestCase):
    def setUp(self):
        self.f = test_bridge.PairTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()

    def test_unbound_target_includes_visible_pairs_only_and_builds_no_cache(self):
        f = self.f
        f.turn("【独立】private", "hidden answer")
        f.turn("#tb 最近3轮", "hidden control echo")
        f.turn("#tb", "sync receipt")
        f.turn("for later", "unfinished", finish=False)
        profile = f.base / "config/sample.local.toml"
        before = profile.read_bytes()
        for q in ("internal", "hidden", "private", "unfinished", "sync receipt"):
            self.assertEqual([], f.cli("search", q, "--session", f.c)["results"])
        for who, text in ((f.c, "old codex reply"), (f.a, "old ag reply")):
            with patch.object(turns, "scan", wraps=turns.scan) as scans:
                reply = f.cli("search", "reply", "--session", who)
                self.assertEqual([who.partition(":")[2]], [c.args[0].session for c in scans.call_args_list])
                hit, = reply["results"]
            self.assertEqual((reply["scanned"], hit["role"], hit["source"], hit["project"]),
                             (1, "assistant", who, None))
            opened = f.cli("expand", hit["ref"])
            self.assertEqual(reply["kind"], "[AI-BRIDGE-RECALL]")
            self.assertEqual((opened["kind"], opened["text"]), (reply["kind"], text))
        self.assertFalse(f.state.exists())
        self.assertFalse(list(f.base.rglob("*.sqlite*")))
        self.assertEqual(before, profile.read_bytes())

    def test_works_without_registry_and_does_not_create_one(self):
        f = self.f
        new = f.home / "empty"
        with patch.dict(os.environ, AI_BRIDGE_HOME=str(new)):
            hit, = f.cli("search", "ag reply", "--session", f.a)["results"]
            self.assertEqual("old ag reply", f.cli("expand", hit["ref"])["text"])
            self.assertFalse(new.exists())

    def test_multiword_session_search_returns_separate_quotes_without_widening(self):
        f = self.f
        f.turn("alpha", "beta")
        f.turn("q", "beta" + "验" * 720 + "alpha")
        f.turn("【独立】alpha beta", "alpha beta")
        hit, = f.cli("search", "alpha beta", "--session", f.c)["results"]
        self.assertEqual(hit["match"], "all_terms")
        self.assertIn("beta", hit["excerpt"])
        self.assertIn("alpha", hit["also"][0])
        self.assertIn("beta", f.cli("expand", hit["ref"])["text"])
        self.assertFalse(list(f.base.rglob("*.sqlite*")))

    def test_explicit_project_can_cross_binding_but_normal_search_stays_local(self):
        f = self.f
        f.cli("bind", actor=f.a)
        f.cli("bind", "second", actor=f.c)
        state = lambda: {p: p.read_bytes() for p in f.base.rglob("binding.json")}
        before = state()
        self.assertEqual([], f.cli("search", "codex reply", actor=f.a)["results"])
        hit, = f.cli("search", "reply", "--project", "second", actor=f.a)["results"]
        self.assertEqual((hit["project"], hit["source"]), ("second", f.c))
        out = f.cli("expand", hit["ref"], actor=f.a)
        self.assertEqual((out["project"], out["text"]), ("second", "old codex reply"))
        self.assertEqual(state(), before)
        with self.assertRaises(ValueError):
            f.cli("search", "t", "--project", "absent", actor=f.a)

    def test_disabled_replaced_and_removed_never_fall_back_to_unbound(self):
        f = self.f
        f.cli("bind", "--future-only", actor=f.a)
        f.cli("bind", actor=f.c)
        ref = f.cli("search", "old", "--session", f.c)["results"][0]["ref"]
        f.cli("bind", "--no-history", actor=f.c)
        with self.assertRaises(ValueError):
            f.cli("expand", ref)
        f.cli("bind", "--remove", "antigravity")
        old = f.c
        f.codex()
        f.turn("new", "new reply")
        f.cli("bind", "--replace", actor=f.c)
        with patch.object(turns, "scan", wraps=turns.scan) as checked:
            self.assertEqual([], f.cli("search", "old", "--all")["results"])
            self.assertEqual([f.sid], [c.args[0].session for c in checked.call_args_list])
        for who in (f.a, old):
            with self.assertRaises(ValueError):
                f.cli("search", "old", "--session", who)
        f.cli("bind", "--replace", actor=old)
        with self.assertRaises(ValueError):
            f.cli("expand", ref)
        self.assertEqual(2, len(f.cli("search", "old", "--session", old)["results"]))

    def test_recheck_on_expand_and_interleaved_page(self):
        f = self.f
        hit, = f.cli("search", "codex reply", "--session", f.c)["results"]
        f.page()
        f.turn("next", "last")
        self.assertEqual(f.cli("expand", hit["ref"])["text"], "old codex reply")
        test_bridge.sql(f.cdb, "UPDATE threads SET archived=1")
        with self.assertRaises(ValueError):
            f.cli("expand", hit["ref"])
        ref = f.cli("search", "ag reply", "--session", f.a)["results"][0]["ref"]
        f.apath.write_bytes(f.apath.read_bytes().replace(b"old ag reply", b"NEW ag reply"))
        with self.assertRaises(ValueError):
            f.cli("expand", ref)

    def test_no_subtask_or_branch_and_no_archived_fallback(self):
        f = self.f
        for state in ("attached_thread_parent_id='other'", "thread_source='agent_created_thread'",
                      "agent_path='root'", "archived=1"):
            test_bridge.sql(f.cdb, "UPDATE threads SET thread_source='user',archived=0,agent_path=NULL,"
                                   "attached_thread_parent_id=NULL," + state)
            with self.assertRaises(ValueError):
                f.cli("search", "reply", "--session", f.c)
        test_bridge.sql(f.adb, "UPDATE conversation_summaries SET nesting_depth=1")
        with patch.object(turns, "scan", side_effect=AssertionError("must not read")):
            self.assertEqual(f.cli("search", "reply", "--all")["results"], [])

    def test_alternatives_paging_dates_and_compact(self):
        f = self.f
        first = f.cli("search", "ag", "--or", "codex", "--all", "--limit", "2", "--compact")
        self.assertEqual((first["source"], first["next_offset"]), (f.a, 2))
        self.assertNotIn("source", first["results"][0])
        page = f.cli("search", "ag", "--or", "codex", "--all", "--offset", "2")
        self.assertEqual([r["source"] for r in page["results"]], [f.c, f.c])
        self.assertNotIn("next_offset", page)
        self.assertEqual([], f.cli("search", "old", "--all", "--since", "2026-01-03")["results"])
        self.assertEqual([], f.cli("search", "old", "--all", "--until", "2026-01-02")["results"])
        self.assertEqual(1, f.cli("search", "old", "--all", "--from", "antigravity")["scanned"])

    def test_long_match_clipping_and_cross_batch_reuses_per_source(self):
        f = self.f
        f.turn("q", "开" * 2000 + "HERE" + "结" * 3000 + "last")
        long, = f.cli("search", "HERE", "--session", f.c)["results"]
        self.assertIn("HERE", long["excerpt"])
        self.assertTrue(long["truncated"])
        small = f.cli("search", "old codex reply", "--session", f.c)["results"][0]["ref"]
        with patch.object(turns, "scan", wraps=turns.scan) as checked:
            parts = f.cli("expand", small, long["ref"])
            self.assertEqual(1, checked.call_count)
        self.assertEqual((parts["partial_parts"], parts["emitted_parts"]), ([2], 2))
        self.assertTrue(parts["parts"][1]["text"].endswith("last"))
        self.assertTrue(f.cli("expand", parts["parts"][1]["previous_ref"])["text"].startswith("开"))
        self.assertTrue(f.cli("expand", "--tail", long["ref"])["text"].endswith("last"))
        self.assertLessEqual(sum(len(p["text"].encode()) for p in parts["parts"]), 12288)

    def test_mixed_chats_stay_limited_to_bookmark_search(self):
        b = test_bookmarks.BookmarkTests()
        self.addCleanup(b.doCleanups)
        b.setUp()
        b.grant(b.refs()[0])
        with patch.object(turns, "scan", side_effect=AssertionError("mixed body")):
            with self.assertRaises(ValueError):
                cli._run(b.parser.parse_args(["search", "proof", "--session", b.identity]))
            result = cli._run(b.parser.parse_args(["search", "proof", "--all", "--from", "antigravity"]))
        self.assertEqual([], result["results"])

    def test_no_implicit_broadening_or_cached_expand(self):
        f = self.f
        before = f.cpath.read_bytes()
        f.turn("普通技术讨论", "token=private-secret-should-be-masked")
        for args in (("--session", ""), ("--session", f.c, "--from", "antigravity"),
                     ("--session", "codex@wsl:../path"), ("--session", "codex@windows:a"),
                     ("--project", ""), ("--all", "--workers"), ("--all", "--cached"),
                     ("--all", "--prior"), ("--all", "--documents"), ("--all", "--around", "1")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                f.cli("search", "reply", *args)
        self.assertEqual([], f.cli("search", "should-be-masked", "--all")["results"])
        ref = f.cli("search", "old", "--all")["results"][0]["ref"]
        with self.assertRaises(ValueError):
            f.cli("expand", "--cached", ref)
        self.assertEqual(f.cpath.read_bytes()[:len(before)], before)
