"""Binding grants are revocable and narrower than a project-wide cache."""
import json
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import index, scope
from tests import test_bookmarks, test_bridge


class BoundHistoryTests(TestCase):
    def setUp(self):
        self.f = test_bridge.PairTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.profile = self.f.base / "config/sample.local.toml"

    def bind(self, *args):
        for actor in (self.f.a, self.f.c):
            self.f.cli("bind", *args, actor=actor)

    def link(self, *args):
        cmd = ("project", "migrate", *args)
        token = self.f.cli(*cmd)["plan"]
        return self.f.cli(*cmd, "--plan", token, "--apply")

    def find(self, query, *args, actor=None):
        return self.f.cli("search", query, "--peer", *args, actor=actor or self.f.c)

    def worker(self):
        from tests.test_wait_receipts import WaitReceipts
        job = WaitReceipts()
        job.f = self.f
        job.worker = job.add_child()
        return job

    def test_repeated_question_or_answer_keeps_each_exchange_across_pages(self):
        self.bind("--backfill", "0")
        f = self.f
        # Native timestamps tie, even across a physical Codex page boundary.
        for n in range(4):
            if n == 2:
                f.page()
            for q, a in (("核对进度", f"stage {n}"), (f"check {n}", "仍在等待")):
                f.ag("question", q)
                f.ag("reply", a)
                f.turn(q, a)
        before = f.state.read_bytes()
        for actor in (f.c, f.a):
            for text, prefix in (("核对进度", "stage"), ("仍在等待", "check")):
                with self.subTest(actor=actor, text=text):
                    page = self.find(text, actor=actor)
                    self.assertEqual(page.get("next_offset"), 3)
                    last = self.find(text, "--cached", "--offset", "3", actor=actor)
                    self.assertNotIn("next_offset", last)
                    hits = page["results"] + last["results"]
                    self.assertEqual([h["context"][0]["excerpt"] for h in hits],
                                     [f"{prefix} {n}" for n in reversed(range(4))])
                    self.assertEqual(len({(h.get("page"), h["offset"]) for h in hits}), 4)
                    target = f.c if actor == f.a else f.a
                    first = f.cli("search", text, "--session", target)
                    tail = f.cli("search", text, "--session", target, "--offset", str(first["next_offset"]))
                    self.assertEqual(len({h["ref"] for h in first["results"] + tail["results"]}), 4)
        self.assertEqual(before, f.state.read_bytes())

    def test_lookup_never_counts_a_parent_again_when_two_workers_return(self):
        self.bind("--backfill", "0")
        f, job = self.f, self.worker()
        other = job.add_child()
        job.start("status original", other=other)
        job.receipt("status separate")
        job.wake(job.worker, "first report")
        job.receipt("interruption")
        job.wake(other, "second report")
        before = f.state.read_bytes()
        for flags in (("--session", f.a), ("--project", "sample"), ("--all",)):
            with self.subTest(scope=flags[0]):
                page = f.cli("search", "status", *flags, "--limit", "1")
                last = f.cli("search", "status", *flags, "--offset", str(page["next_offset"]))
                hits = page["results"] + last["results"]
                self.assertEqual([h["excerpt"] for h in hits], ["status separate", "status original"])
                self.assertNotIn("next_offset", last)
                self.assertEqual(f.cli("expand", hits[1]["ref"])["text"], "status original")
                reports = f.cli("search", "report", *flags)["results"]
                self.assertEqual([h["excerpt"] for h in reports], ["second report", "first report"])
        self.assertEqual(before, f.state.read_bytes())

    def test_codex_search_groups_steering_across_pages_in_both_directions(self):
        f = self.f
        self.bind()
        f.cx("event_msg", type="task_started", turn_id="active")
        f.message("user", "Original brief AGC611", tid="active")
        f.message("user", "conditions", tid="active")
        f.page()
        f.message("user", "Extra item", tid="active")
        f.message("assistant", "Finding CYT942", "final_answer", tid="active")
        f.cx("event_msg", type="task_complete", turn_id="active")
        f.turn("next item", "unrelated")
        before = f.state.read_bytes()
        first, = self.find("AGC611", actor=f.a)["results"]
        self.assertEqual([x["excerpt"] for x in first["context"]], ["Finding CYT942"])
        hit, = self.find("CYT942", "--cached", actor=f.a)["results"]
        self.assertEqual([x["excerpt"] for x in hit["context"]], ["Original brief AGC611", "Extra item"])
        self.assertTrue(hit["context_truncated"])
        wide, = self.find("CYT942", "--around", "1", actor=f.a)["results"]
        by_turn = {x["excerpt"]: x["relative_turn"] for x in wide["context"]}
        self.assertEqual([by_turn[x] for x in ("Original brief AGC611", "conditions", "Extra item")], [0, 0, 0])
        self.assertEqual(by_turn["next item"], 1)
        self.assertEqual(by_turn["old codex reply"], -1)
        with patch.object(index, "_codex_turn", side_effect=AssertionError):
            self.assertNotIn("context", self.find("CYT942", "--around", "0", actor=f.a)["results"][0])
        self.assertEqual(f.state.read_bytes(), before)

    def test_codex_search_does_not_join_different_or_unidentified_questions(self):
        f = self.f
        self.bind()
        f.message("user", "canceled question", tid="aborted")
        f.cx("event_msg", type="turn_aborted", turn_id="aborted")
        f.message("user", "next question", tid="new")
        f.message("assistant", "correct answer", "final_answer", tid="new")
        f.message("user", "unknown one", tid="")
        f.message("user", "unknown two", tid="")
        f.message("assistant", "legacy answer", "final_answer", tid="")
        for answer, prompt in (("correct answer", "next question"), ("legacy answer", "unknown two")):
            hit, = self.find(answer, actor=f.a)["results"]
            self.assertEqual([x["excerpt"] for x in hit["context"]], [prompt])
        with patch.object(index, "_codex_turn", side_effect=ValueError):
            hit, = self.find("correct answer", actor=f.a)["results"]
            self.assertNotIn("context", hit)

    def test_search_uses_the_parent_request_after_an_interruption_in_both_directions(self):
        self.bind("--backfill", "0")
        f, job = self.f, self.worker()
        job.start("original job")
        job.receipt("another question")
        self.find("another question")  # append the late answer to an existing index
        job.wake(job.worker, "original result")
        before = f.state.read_bytes()
        for flags in ((), ("--cached",), ("--compact",)):
            hit, = self.find("original result", *flags)["results"]
            self.assertEqual([v["excerpt"] for v in hit["context"]], ["original job"])
            hit, = self.find("original job", *flags)["results"]
            self.assertEqual([v["excerpt"] for v in hit["context"]], ["waiting", "original result"])
            self.assertNotIn("original result", str(self.find("another question", *flags)))
        with patch.object(index, "_desktop_owners", wraps=index._desktop_owners) as lookup:
            self.assertNotIn("context", self.find("original result", "--around", "0")["results"][0])
            lookup.assert_not_called()
            hits = self.find("original")["results"]
            lookup.assert_called_once()
            self.assertEqual(len(hits), 2)
            for hit in hits:
                self.assertIn("paired_with", hit)
        ctx = self.find("original result", "--around", "1")["results"][0]["context"]
        self.assertEqual([c["excerpt"] for c in ctx if c["relative_turn"] == 0],
                         ["original job", "waiting"])
        self.assertEqual(f.state.read_bytes(), before)

    def test_receipt_or_unverified_notification_never_becomes_the_paired_question(self):
        self.bind("--backfill", "0")
        f, job = self.f, self.worker()
        job.start("original job")
        job.receipt("【同步】")
        job.wake(job.worker, "delayed result")
        self.assertEqual(self.find("delayed result")["results"][0]["context"][0]["excerpt"], "original job")
        test_bridge.sql(f.adb, "DELETE FROM conversation_summaries WHERE conversation_id=?", (job.worker,))
        hit, = self.find("delayed result", "--cached")["results"]
        self.assertNotIn("context", hit)
        self.assertNotIn("paired_with", hit)
        self.assertNotIn("delayed result", str(self.find("【同步】")))

    def test_late_return_respects_time_and_backfill_boundaries(self):
        job = self.worker()
        job.start("prior job")
        job.receipt("backfill boundary")
        self.bind("--backfill", "1")
        job.wake(job.worker, "later result")
        self.assertNotIn("later result", str(self.find("prior job", "--prior")))
        self.assertEqual(self.find("later result")["results"][0]["context"][0]["excerpt"], "prior job")
        self.f.ag("reply", "another continuation", created_at="2026-09-09T07:00:00Z")
        self.assertNotIn("context", self.find("another continuation", "--since", "2026-09-01")["results"][0])

    def test_default_history_both_directions_is_revocable_and_has_no_persistent_link(self):
        f = self.f
        before = self.profile.read_bytes()
        f.ag("question", "locate")
        f.ag("reply", "searchable " + "字"*1500)
        self.bind()
        self.assertEqual(before, self.profile.read_bytes())
        self.assertFalse(scope.Project.load(self.profile).selected)
        self.assertEqual(f.cli("project", "inventory", "antigravity")["history"], {"binding": 1})
        self.assertEqual(f.cli("project", "plan")["sources"], {"codex": 1, "antigravity": 1})
        self.assertEqual(self.find("old codex reply", actor=f.a)["results"][0]["source"], f.c)
        reply = self.find("searchable")
        self.assertEqual(reply["scope"], "peer")
        hit, = reply["results"]
        self.assertEqual(hit["source"], f.a)
        self.assertEqual(f.cli("expand", hit["expand_ref"])["result"]["source"], f.a)
        self.assertEqual(reply["results"], self.find("searchable", "--cached")["results"])
        f.cli("bind", "--remove", "antigravity", actor=f.c)
        for argv in (("expand", hit["expand_ref"]), ("search", "searchable", "--cached"),
                     ("search", "searchable", "--peer")):
            with self.assertRaises(ValueError):
                f.cli(*argv, actor=f.c)
        self.assertEqual(f.cli("search", "searchable")["results"], [])
        self.assertEqual(f.cli("project", "plan")["sources"], {"codex": 1, "antigravity": 0})
        self.assertEqual(before, self.profile.read_bytes())
        self.assertTrue(f.cli("search", "old codex reply")["results"])

    def test_independent_grant_survives_and_controls_do_not_grant_history(self):
        f = self.f
        self.link("--link", f.a)
        self.bind("--future-only")
        self.assertIn("old ag reply", str(self.find("old ag reply")))
        with self.assertRaisesRegex(ValueError, "整段"):
            self.find("old codex", actor=f.a)
        self.assertEqual(f.cli("recover", "peer", actor=f.c)["turns"], [])
        self.assertTrue(f.cli("bind", "--remove", "antigravity")["history_including_future"])
        self.assertTrue(f.cli("search", "old ag reply")["results"])
        self.link("--unlink", f.a)
        self.assertFalse(f.cli("search", "old ag reply")["results"])

    def test_new_grant_can_be_toggled_without_replacing_the_delivery_position(self):
        f = self.f
        self.bind("--future-only")
        f.ag("question", "after")
        f.ag("reply", "after reply")
        self.assertIn("after reply", str(f.pull()))
        f.cli("bind", "--history", actor=f.a)
        self.assertTrue(self.find("old ag reply")["results"])
        self.assertEqual(f.pull()["status"], "empty")
        f.cli("bind", "--no-history", actor=f.a)
        with self.assertRaisesRegex(ValueError, "整段"):
            self.find("old ag reply", "--cached")
        self.assertFalse(f.cli("search", "old ag reply")["results"])
        self.assertEqual(f.pull()["status"], "empty")

    def test_peer_does_not_refresh_or_return_other_grants(self):
        f = self.f
        other = f.a
        f.ag("question", "other thread")
        f.ag("reply", "other selected content")
        self.link("--link", other)
        f.antigravity()
        f.ag("question", "new thread")
        f.ag("reply", "current selected content")
        self.bind()
        with patch.object(index, "_import_thread", wraps=index._import_thread) as load:
            results = self.find("selected")["results"]
        self.assertEqual({scope.key(call.args[2]) for call in load.call_args_list}, {f.a})
        self.assertEqual([row["source"] for row in results], [f.a])
        self.assertEqual(len(f.cli("search", "selected")["results"]), 2)
        self.assertEqual(self.find("other selected", "--cached")["results"], [])
        self.assertFalse(self.find("other selected")["results"])
        self.assertIn("other selected", str(f.cli("search", "selected", "--cached")))
        for opts in (("--from", "antigravity"), ("--documents",)):
            with self.assertRaises(ValueError):
                self.find("selected", *opts)
        with self.assertRaises(ValueError):
            f.cli("search", "selected", "--peer")

    def test_multi_term_and_neighbor_turns_across_a_page_break(self):
        f = self.f
        for i in range(9):
            if i == 5:
                f.page()
            f.turn("request" + str(i), ("needle" + "X" * 1000 if i == 4 else
                    "邻接" + "Y"*500 if i == 5 else "answer" + str(i)))
        self.bind()
        reply = self.find("no entry", "--or", "needle", "--around", "3", actor=f.a)
        hit, = reply["results"]
        ctx = hit["context"]
        self.assertEqual(sorted(set(x["relative_turn"] for x in ctx)), list(range(-3, 4)))
        self.assertEqual(len(ctx), 13)
        for term in ("request0", "request8", "internal"):
            self.assertNotIn(term, str(ctx))
        self.assertIn("request4", str(ctx))
        neighbor, = [row for row in ctx if row.get("expand_ref")]
        self.assertEqual(neighbor["relative_turn"], 1)
        self.assertIn("YYY", str(f.cli("expand", neighbor["expand_ref"])))
        both = self.find("邻接", "--or", "needle", actor=f.a)
        self.assertEqual(len(both["results"]), 2)
        self.assertIn("needle", str(both))
        self.assertIn("邻接", str(both))
        self.assertFalse(self.find('" OR "request', actor=f.a)["results"])

    def test_time_intervals_are_half_open_and_neighbors_obey_bounds(self):
        f = self.f
        f.ag("question", "tomorrow", created_at="2026-01-03T01:00:00+00:00")
        f.ag("reply", "future result", created_at="2026-01-03T01:01:00Z")
        self.bind()
        result = self.find("result", "--or", "old ag", "--since", "2026-01-03",
                           "--until", "2026-01-03T09:01:01+08:00", "--around", "2")
        self.assertIn("tomorrow", str(result))
        self.assertNotIn("old ag", str(result))
        self.assertFalse(self.find("result", "--until", "2026-01-03T01:01:00Z")["results"])
        self.assertTrue(self.find("result", "--since", "2026-01-03T01:01:00Z")["results"])
        for bad in (("--since", "invalid"), ("--since", "2026-03-01T09:00:00"),
                    ("--since", "2026-03-01", "--until", "2026-03-01"), ("--or", ""),
                    ("--or", "password=example"), ("--or", "word")*8):
            with self.assertRaises(ValueError):
                self.find("result", *bad)

    def test_change_in_native_ownership_invalidates_cached_results_and_expansion(self):
        f = self.f
        f.ag("question", "check")
        f.ag("reply", "changed ownership " + "A"*1200)
        self.bind()
        ref = self.find("changed ownership")["results"][0]["expand_ref"]
        test_bridge.sql(f.adb, "UPDATE conversation_summaries SET parent_conversation_id='child'")
        for cmd in (("search", "ownership", "--peer", "--cached"), ("expand", ref)):
            with self.assertRaises(ValueError):
                f.cli(*cmd, actor=f.c)
        self.assertNotIn("changed ownership", f.state.read_text())

    def test_replacement_revokes_old_chat_and_shields_its_context(self):
        f = self.f
        self.bind()
        self.assertIn("old ag", str(self.find("old ag")))
        f.antigravity()
        f.ag("question", "replacement")
        f.ag("reply", "other data")
        f.cli("bind", "--replace", actor=f.a)
        self.assertNotIn("old ag", str(self.find("old ag", "--or", "other data", "--around", "3")))
        self.assertFalse(f.cli("search", "old ag")["results"])

    def test_message_grant_never_grows_neighbors(self):
        b = test_bookmarks.BookmarkTests()
        self.addCleanup(b.doCleanups)
        b.setUp()
        b.grant(b.refs()[0])
        result = index.search(b.project(), "proof", around=3, refresh=True)
        self.assertTrue(result["results"][0]["bookmark"])
        self.assertNotIn("context", result["results"][0])
        self.assertNotIn("private comment", json.dumps(result))
