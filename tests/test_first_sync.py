"""Initial scope, recall cost and source boundaries. All chats are disposable fixtures."""
import json
import os
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import binding, cli, scope, store, turns
from tests import test_bridge, test_handoff
from tests.test_automatic import decoded, questions


class FirstSyncTests(TestCase):
    def setUp(self):
        self.h = test_handoff.HandoffTests()
        self.addCleanup(self.h.doCleanups)
        self.h.setUp()
        self.f = self.h.f

    def ag(self, q, a):
        self.f.ag("question", q)
        self.f.ag("reply", a)

    def sync(self):
        return decoded(self.h.chat("[同步]"))

    def test_old_chats_latest_five_once_in_each_direction(self):
        f, h = self.f, self.h
        for i in range(9):
            if i == 4:
                f.page()
            f.turn(f"C{i}", "复核🙂")
            self.ag(f"A{i}", "实验")
        f.turn("[独立] local", "private")
        self.ag("【独立】 local", "private")
        self.ag("[接续]", "receipt")
        self.ag("未完成", "临时")
        f.ag("question", "pending")
        f.cli("bind", actor=f.c)
        grant = f.cli("bind", actor=f.a)
        self.assertEqual(grant["backfilled"], 5)
        self.assertEqual(grant["at_bind"], dict(turns=11, pinned=5,
            bytes=len(("old agold ag reply" + "A0实验"*9 + "未完成临时").encode())))
        before = h.state.read_bytes()
        self.assertFalse(h.invoke(h.cx_event("普通消息")))
        self.assertEqual(h.state.read_bytes(), before)
        incoming = self.sync()
        self.assertEqual(incoming["at_bind"], grant["at_bind"])
        self.assertEqual(questions(incoming), ["A5", "A6", "A7", "A8", "未完成"])
        self.assertTrue(all(t["backfilled"] for t in incoming["turns"]))
        self.assertNotIn("private", str(incoming))
        self.assertNotIn("turns", self.sync())
        other = decoded(h.invoke(h.ag_input("[同步]"), "antigravity"))
        self.assertEqual(questions(other), [f"C{i}" for i in range(4, 9)])
        self.assertEqual(other["at_bind"]["turns"], 10)
        self.ag("next", "new")
        incoming = self.sync()
        self.assertEqual(questions(incoming), ["next"])
        self.assertNotIn("at_bind", incoming)
        self.assertNotIn("实验", h.state.read_text())

    def test_live_binding_ignores_the_in_progress_request_and_preserves_the_snapshot(self):
        f = self.f
        self.ag("live bind now", "intermediate response")
        with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=f.aid):
            grant = f.cli("bind")
        self.assertEqual(grant["at_bind"]["turns"], 1)
        f.ag("reply", "late binding response")
        f.cli("bind", actor=f.c)
        self.ag("work", "real")
        result = f.pull()
        self.assertEqual(questions(result), ["old ag", "work"])
        self.assertNotIn("binding response", str(result))
        self.assertEqual(result["at_bind"]["turns"], 1)
        self.assertTrue(f.cli("bind", actor=f.a)["unchanged"])
        self.assertEqual(f.pull()["status"], "empty")

    def test_more_restrictive_modes_and_restarts_never_infer_consent_from_defaults(self):
        f = self.f
        f.cli("bind", actor=f.c)
        for flags in (("--backfill", "0"), ("--no-history",), ("--future-only",), ("--include-current",)):
            with self.subTest(flags=flags):
                out = f.cli("bind", *flags, actor=f.a)
                self.assertEqual(out["backfilled"], 0)
                self.assertNotIn("at_bind", out)
                self.assertTrue(f.cli("bind", actor=f.a)["unchanged"])
                self.assertNotIn("at_bind", f.pull())
                f.cli("bind", "--remove", "antigravity")
        self.assertEqual(f.cli("bind", actor=f.a)["backfilled"], 1)
        self.assertEqual(f.cli("bind", "--restart", actor=f.a)["backfilled"], 0)
        self.assertEqual(f.pull()["status"], "empty")

    def test_restricted_explicit_backfill_has_no_size_disclosure(self):
        f = self.f
        for i in range(10):
            self.ag(str(i), "old")
        f.cli("bind", "--no-history", "--backfill", "2", actor=f.a)
        f.cli("bind", "--future-only", actor=f.c)
        result = self.sync()
        self.assertEqual(questions(result), ["8", "9"])
        self.assertNotIn("at_bind", result)
        self.assertNotIn("at_bind", self.h.state.read_text())
        with self.assertRaises(ValueError):
            f.cli("search", "--peer", "old", actor=f.c)

    def test_initial_measurement_is_revoked_or_rejected_on_corrupt_metadata(self):
        f = self.f
        for actor in (f.a, f.c):
            f.cli("bind", actor=actor)
        f.cli("bind", "--no-history", actor=f.a)
        self.assertNotIn("at_bind", f.pull())
        state = json.loads(self.h.state.read_bytes())
        state["ends"]["codex"]["at_bind"]["bytes"] = "untrusted"
        self.h.state.write_text(json.dumps(state))
        with self.assertRaises(ValueError):
            f.pull(actor=f.a)

    def test_escaped_content_and_first_snapshot_fit_the_hook(self):
        f = self.f
        for i in range(7):
            self.ag(f"A{i}", "<字>`"*2000)
        for actor in (f.c, f.a):
            f.cli("bind", actor=actor)
        out = self.h.chat("[同步]")
        self.assertLessEqual(len(out["hookSpecificOutput"]["additionalContext"].encode()), 16384)
        result = decoded(out)
        self.assertEqual(result["at_bind"]["turns"], 8)
        self.assertEqual(result["omitted_earlier"], 4)
        self.assertIn("expand_ref", result["turns"][0]["answers"][0])
        self.assertEqual(f.pull()["status"], "empty")


class RecallTests(TestCase):
    def setUp(self):
        self.f = test_bridge.PairTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()

    def bind(self, *args):
        for actor in (self.f.c, self.f.a):
            self.f.cli("bind", *args, actor=actor)

    def ag(self, q, a):
        self.f.ag("question", q)
        self.f.ag("reply", a)

    def expand(self, *args):
        return self.f.cli("expand", *args, actor=self.f.c)

    def find(self, *args):
        return self.f.cli("search", "--peer", *args, actor=self.f.c)["results"]

    def test_asymmetric_batch_shares_unused_budget_without_losing_a_middle(self):
        self.bind("--future-only")
        short, long = "前" * 453, "证" * 2953
        self.ag("first", short)
        self.ag("last", long)
        f = self.f
        rows = f.cli("recover", "peer", actor=f.c)["turns"]
        ids = [row["refs"][1] for row in rows]
        saved = f.state.read_bytes()
        for order in (ids, ids[::-1]):
            result = self.expand("--batch", *order)
            self.assertEqual(result["emitted_parts"], 2)
            self.assertNotIn("partial_parts", result)
            self.assertEqual({r["text"] for r in result["parts"]}, {short, long})
            self.assertEqual(sum(len(r["text"].encode()) for r in result["parts"]), 10218)
        self.assertEqual(saved, f.state.read_bytes())

    def test_batch_deduplicates_skips_seen_text_and_reads_once_even_with_range(self):
        self.bind("--future-only")
        self.ag("early", "context")
        request, answer = "细节🙂"*360, "决策🌏"*1450
        self.ag(request, answer)
        out = self.f.pull()
        row, = out["turns"]
        q, a = row["request"], row["answers"][0]
        qref, aref = q["expand_ref"], a["expand_ref"]
        before = self.f.state.read_bytes()
        self.ag("later", "must stay unread")
        with patch.object(turns, "read", wraps=turns.read) as read:
            batch = self.expand(qref, qref, aref, out["earlier_ref"])
            self.assertEqual(read.call_count, 1)
        r1, r2, r3 = batch["parts"]
        self.assertEqual(q["text"] + r1["text"], request)
        self.assertTrue(r2["middle"])
        self.assertEqual(a["text"] + r2["text"] + a["tail"], answer)
        self.assertEqual(questions(r3), ["early"])
        self.assertNotIn("later", str(batch))
        self.assertEqual(self.f.state.read_bytes(), before)
        self.assertEqual(questions(self.f.pull()), ["later"])
        self.assertEqual(self.expand("--batch", aref)["parts"][0]["text"], r2["text"])
        self.assertTrue(self.expand(aref)["text"].startswith(answer[:100]))
        with self.assertRaises(ValueError):
            self.expand("--tail", out["earlier_ref"])

    def test_mixed_search_and_handoff_uses_separate_grants_and_one_total_budget(self):
        f = self.f
        self.ag("early", "appendix " + "长"*14000 + "末尾修正")
        self.bind()
        row = f.pull()["turns"][-1]
        hand = row["answers"][0]["expand_ref"]
        hit = self.find("appendix")[0]
        ref = hit["expand_ref"]
        state = f.state.read_bytes()
        a, b = self.expand(hand, ref)["parts"]
        self.assertEqual(a["source"], "antigravity")
        self.assertEqual(b["source"], f.a)
        self.assertLessEqual(len((a["text"] + b["excerpt"]).encode()), 12288)
        self.assertTrue(a["next_ref"] and b["next_ref"])
        self.assertNotIn("appendix", b["excerpt"])
        self.assertEqual(state, f.state.read_bytes())
        self.assertTrue(self.expand(hand, "--tail")["text"].endswith("末尾修正"))
        self.assertTrue(self.expand(ref, "--tail")["result"]["excerpt"].endswith("末尾修正"))
        f.cli("bind", "--no-history", actor=f.a)
        with self.assertRaises(ValueError):
            self.expand(hand, ref, "--cached")
        self.assertEqual(self.expand(hand, "--batch")["parts"][0]["source"], "antigravity")
        f.cli("bind", "--remove", "antigravity")
        with self.assertRaises(ValueError):
            self.expand(hand, "--tail")

    def test_batch_pages_preserve_utf8_and_signal_an_omitted_middle(self):
        self.bind("--future-only")
        message = "🌱中英A"*6500 + "最后更正"
        self.ag("query", message)
        part = self.f.pull()["turns"][0]["answers"][0]
        found, ref = part["text"], part["expand_ref"]
        tail, = self.expand(ref, "--tail", "--batch")["parts"]
        self.assertTrue(tail["tail"])
        self.assertTrue(tail["text"].endswith("最后更正"))
        self.assertEqual(len(found)+len(tail["text"])+tail["skipped_chars"], len(message))
        while ref:
            page, = self.expand(ref, "--batch")["parts"]
            self.assertLessEqual(len(page["text"].encode()), 12288)
            found += page["text"]
            ref = page.get("next_ref")
        self.assertEqual(found + part["tail"], message)

    def test_escaped_batch_keeps_last_part_and_all_continuations(self):
        self.bind("--future-only")
        originals = ['Q"\\\n' * 8200 + "尾甲", '\\"换行\n' * 6000 + "尾乙"]
        for n, raw in enumerate(originals):
            self.ag(str(n), raw)
        rows = self.f.cli("recover", "peer", actor=self.f.c)["turns"]
        saved = self.f.state.read_bytes()
        found = []
        for row, expected in zip(rows, originals):
            ref = row["refs"][1]
            body = ""
            while ref:
                page = self.expand("--batch", ref)
                self.assertLessEqual(len(store.json_line(page).encode()) + 1, 16384)
                self.assertEqual(page["emitted_parts"], 1)
                part, = page["parts"]
                self.assertTrue(part["text"])
                body += part["text"]
                ref = part.get("next_ref")
            self.assertEqual(body, expected)
            found.append(row["refs"][1])
        self.assertEqual(len(found), 2)
        both = self.expand("--batch", *found)
        self.assertEqual(both["emitted_parts"], 2)
        self.assertEqual(both["partial_parts"], [1, 2])
        self.assertLessEqual(len(store.json_line(both).encode()) + 1, 16384)
        self.assertEqual(saved, self.f.state.read_bytes())

    def test_reject_bad_batches_before_any_delivery(self):
        f = self.f
        self.bind()
        self.ag("long", "a"*20000)
        ref = f.pull()["turns"][-1]["answers"][0]["expand_ref"]
        before = f.state.read_bytes()
        for invalid in ((ref, "bad"), (ref, ref.replace("bv", "b")), (ref,)*9):
            emitted = []
            with self.assertRaises(ValueError):
                cli._run(f.parser.parse_args(["--as", f.c, "expand", *invalid]), emitted.append)
            self.assertFalse(emitted)
            self.assertEqual(before, f.state.read_bytes())
        f.antigravity()
        self.ag("replacement", "answer")
        f.cli("bind", "--replace", actor=f.a)
        with self.assertRaises(ValueError):
            self.expand("--batch", ref)

    def test_short_unread_suffix_is_not_padded_with_previewed_text(self):
        self.bind("--backfill", "0")
        text = "🌱"*3110 + "更正"
        self.ag("handoff", text)
        with test_bridge.prefix_preview():
            shown = self.f.pull()["turns"][0]["answers"][0]
        self.assertNotIn("tail", shown)
        tail = self.expand(shown["expand_ref"], "--tail")
        self.assertEqual(shown["text"] + tail["text"], text)
        self.assertEqual(tail["skipped_chars"], 0)
        reply = "lookup " + "🌱"*190 + "终稿"
        self.ag("index", reply)
        hit, = self.find("lookup")
        end = self.expand(hit["expand_ref"], "--tail")["result"]
        self.assertEqual(hit["excerpt"] + end["excerpt"], reply)
        self.assertEqual(end["skipped_chars"], 0)

    def test_legacy_offsets_remain_usable(self):
        f = self.f
        self.bind()
        self.ag("old ref", "abc"*6000)
        project = binding.Pair(scope.Project.load(f.base/"config/sample.local.toml"))
        who = ("codex", f.sid)
        g = project._load(who, True)[1][-1]
        old = project._reference(g, g.answers[0])
        self.assertEqual(self.expand(old)["text"], "abc"*1024)
        self.assertTrue(self.expand("--batch", old)["parts"][0]["text"].startswith("abc"))

    def test_primary_phrase_wins_even_against_more_recent_short_fallback(self):
        self.ag("precise branch", "old " + "填充"*300 + "release decision 27")
        for i in range(6):
            self.ag("different", f"old {i}")
        self.bind()
        for term in ("ol", "old"):
            hit, = self.find("release decision", "--limit", "1", "--or", term)
            self.assertIn("release decision 27", hit["excerpt"])
            related, = hit["context"]
            self.assertEqual(related["excerpt"], "precise branch")
            self.assertEqual(related["relative_turn"], 0)
        self.assertEqual(self.find("never here", "--or", "old", "--limit", "1")[0]["role"], "assistant")

    def test_peer_pairs_answers_with_questions_and_respects_bounds_and_opt_out(self):
        f = self.f
        f.ag("question", "ticket ABC-4981", created_at="2026-06-01T01:00:00Z")
        f.ag("reply", "first " + "长"*800, created_at="2026-06-01T01:01:00Z")
        f.ag("reply", "middle", created_at="2026-06-01T01:02:00Z")
        f.ag("reply", "final verdict", created_at="2026-06-01T01:03:00Z")
        self.ag("other", "irrelevant")
        self.bind()
        hit, = self.find("ABC-4981")
        self.assertTrue(hit["context_truncated"])
        a, b = hit["context"]
        self.assertEqual((a["role"], b["excerpt"]), ("assistant", "final verdict"))
        self.assertNotIn("irrelevant", str(hit))
        self.assertNotIn("context", self.find("ABC-4981", "--around", "0")[0])
        scoped, = self.find("ABC-4981", "--until", "2026-06-01T01:02:00Z")
        self.assertEqual(scoped["context"], [a])
        self.assertNotIn("context", f.cli("search", "ABC-4981")["results"][0])
        self.assertEqual(self.expand(a["expand_ref"])["result"]["source"], f.a)

    def test_pairing_uses_result_positions_instead_of_repeating_hits(self):
        self.ag("Check change AC-25", "AC-25 review complete")
        self.bind()
        hits = self.find("AC-25")
        self.assertEqual(len(hits), 2)
        for number, row in enumerate(hits, 1):
            related, = row["paired_with"]
            self.assertNotEqual(related, number)
            self.assertNotEqual(row["role"], hits[related-1]["role"])
            self.assertNotIn("context", row)
