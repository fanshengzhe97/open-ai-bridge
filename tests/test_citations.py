"""Message evidence survives review, never grants access or guesses authorship."""
import json
import os
import re
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import turns
from tests import test_handoff


class Citations(TestCase):
    def setUp(self):
        self.h = test_handoff.HandoffTests()
        self.addCleanup(self.h.doCleanups)
        self.h.setUp()
        self.f = self.h.f

    def expand(self, actor, *refs):
        before = self.h.state.read_bytes()
        try:
            return self.f.cli("expand", *refs, actor=actor)
        finally:
            self.assertEqual(self.h.state.read_bytes(), before)

    def test_ten_exchanges_with_forwarded_claim_are_independently_addressable(self):
        f = self.f
        f.link("--future-only")
        f.turn("question only", "first proposal")
        _, original = f.pull(actor=f.a)["turns"][0]["refs"]
        self.assertRegex(original, r"^bca\.[a-f0-9]{16}$")
        seen = {original}
        for n in range(10):
            # Deliberately preserve the original citation in a *new* reply.
            text = "I agree with " + original
            if n % 2 == 0:
                f.ag("question", "【同步】独立核实")
                f.ag("reply", text)
                reader, side = f.c, "antigravity"
            else:
                f.turn("#tb 复核", text)
                reader, side = f.a, "codex"
            row, = f.pull(actor=reader)["turns"]
            question, answer = row["refs"]
            self.assertFalse(seen.intersection(row["refs"]))
            seen.update(row["refs"])
            for actor in (reader, f.a if reader == f.c else f.c):
                q, a, old = self.expand(actor, question, answer, original)["parts"]
                self.assertEqual((q["role"], q["source"]), ("user", side))
                self.assertEqual((a["role"], a["source"], a["text"]), ("assistant", side, text))
                self.assertEqual((old["source"], old["text"]), ("codex", "first proposal"))
            self.assertEqual(f.pull(actor=reader)["status"], "empty")
        state = self.h.state.read_text()
        self.assertNotIn(original, state)
        self.assertNotIn("first proposal", state)
        self.assertFalse((self.h.data / "index.sqlite3").exists())

    def test_citing_a_pasted_opinion_does_not_recognize_its_claimed_author(self):
        f = self.f
        f.link()
        fake = "bca.0123456789abcdef"
        f.ag("question", "Forwarded from Codex " + fake)
        f.ag("reply", "Counterexample")
        row, = f.pull()["turns"]
        request, answer = row["refs"]
        self.assertTrue(request.startswith("baq."))
        self.assertTrue(answer.startswith("baa."))
        self.assertEqual(self.expand(f.c, request)["role"], "user")
        for invalid in (fake, request.replace("baq", "baa"), answer.replace("baa", "bca")):
            with self.assertRaises(ValueError):
                self.expand(f.c, answer, invalid)

    def test_hooks_share_the_same_reference_across_paging_and_compaction(self):
        h, f = self.h, self.f
        f.link()
        f.turn("native request", "source text")
        event = h.ag_input("【同步】")
        shown = h.invoke(event, "antigravity")["injectSteps"][0]["userMessage"]
        f.ag("question", "<USER_REQUEST>" + shown + "</USER_REQUEST>", source="SYSTEM_SDK")
        f.ag("reply", "sync receipt")
        refs = re.findall(r"bc[qa]\.[0-9a-f]{16}", shown)
        self.assertEqual(len(refs), 2)
        self.assertEqual(f.cli("recover", "last", actor=f.a)["turns"][0]["refs"], refs)
        f.cx("compacted", message="hidden summary")
        f.page()
        f.turn("new input", "later work")
        f.ag("CHECKPOINT", "hidden checkpoint")
        f.ag("question", "peer review")
        f.ag("reply", "See " + refs[1])
        stale = h.cx_event("#tb")
        self.assertEqual(h.invoke(stale), {})
        event = dict(stale, transcript_path=str(f.cpath))
        answer = h.invoke(event)["hookSpecificOutput"]["additionalContext"]
        item, = json.loads(answer.splitlines()[-1])["turns"]
        self.assertEqual(item["answers"][0]["text"], "See " + refs[1])
        self.assertTrue(item["refs"][1].startswith("baa."))
        for hidden in ("hidden summary", "hidden checkpoint", "sync receipt", "source text"):
            self.assertNotIn(hidden, answer)
        self.assertEqual(f.cli("recover", "local", "--before-compact", actor=f.c)["turns"][0]["refs"], refs)
        for actor in (f.c, f.a):
            self.assertEqual(self.expand(actor, refs[1])["text"], "source text")
        self.assertEqual(f.pull(actor=f.a)["turns"][0]["answers"][0]["text"], "later work")

    def test_long_message_recovery_fill_tail_and_continuation(self):
        f = self.f
        f.link()
        f.ag("question", "review")
        f.ag("reply", "brief answer")
        f.ag("reply", "long" * 6000 + "-END")
        row, = f.pull()["turns"]
        q, short, long = row["refs"]
        self.assertIn("expand_ref", row["answers"][-1])
        suffix, = f.pull("--fill")["turns"]
        self.assertEqual(suffix["refs"], [q, long])
        self.assertEqual(suffix["answers"][0]["part"], 2)
        self.assertNotIn(short, str(suffix))
        self.assertEqual(f.cli("expand", "--tail", long, actor=f.a)["text"][-4:], "-END")
        for actor in (f.c, f.a):
            part = self.expand(actor, long)
            self.assertEqual(part["text"], "long"*768)
            self.assertTrue(self.expand(actor, part["next_ref"])["text"].startswith("long"))
        f.ag("reply", "postscript")
        new, = f.pull()["turns"]
        self.assertEqual(new["refs"][0], q)
        self.assertNotIn(new["refs"][1], row["refs"])
        self.assertEqual(self.expand(f.c, long)["text"], "long"*768)

    def test_older_grant_revocation_and_rebind(self):
        f = self.f
        for actor in (f.c, f.a):
            f.cli("bind", "--history", "--backfill", "0", actor=actor)
        old = f.cli("recover", "peer", actor=f.c)["turns"][-1]["refs"][1]
        self.assertTrue(old.startswith("baah."))
        self.assertEqual(self.expand(f.c, old)["text"], "old ag reply")
        self.assertEqual(self.expand(f.a, old)["text"], "old ag reply")
        with self.assertRaises(ValueError):
            self.expand(f.c, old.replace("baah.", "baa."))
        f.cli("bind", "--no-history", actor=f.a)
        with self.assertRaises(ValueError):
            self.expand(f.c, old)
        f.cli("bind", "--history", actor=f.a)
        with self.assertRaises(ValueError):
            self.expand(f.c, old)
        f.ag("question", "new")
        f.ag("reply", "proposed solution")
        ref = f.pull()["turns"][0]["refs"][1]
        self.assertEqual(self.expand(f.c, ref)["text"], "proposed solution")
        f.cli("bind", "--remove", "codex", actor=f.a)
        with self.assertRaises(ValueError):
            self.expand(f.a, ref)
        f.cli("bind", actor=f.c)
        for actor in (f.a, f.c):
            with self.assertRaises(ValueError):
                self.expand(actor, ref)

    def test_history_grant_does_not_force_full_scan_for_pinned_or_recent_evidence(self):
        f = self.f
        for actor in (f.c, f.a):
            f.cli("bind", "--history", "--backfill", "1", actor=actor)
        f.turn("new", "new answer")
        f.ag("question", "also new")
        f.ag("reply", "also new answer")
        for reader, writer in ((f.a, f.c), (f.c, f.a)):
            rows = f.pull(actor=reader)["turns"]
            self.assertEqual(len(rows), 2)
            self.assertTrue(rows[0]["backfilled"])
            refs = [ref for row in rows for ref in row["refs"]]
            for actor, mode in ((reader, "peer"), (writer, "local")):
                recent = f.cli("recover", mode, "--turns", "2", actor=actor)
                self.assertEqual([ref for row in recent["turns"] for ref in row["refs"]], refs)
                with patch.object(turns, "read", wraps=turns.read) as read:
                    parts = self.expand(actor, *refs)["parts"]
                    self.assertEqual(len(parts), 4)
                    read.assert_called_once()
                    self.assertFalse(read.call_args.kwargs.get("history"))

    def test_modified_question_invalidates_an_unchanged_answer(self):
        f = self.f
        f.link()
        f.ag("question", "option A")
        f.ag("reply", "yes")
        answer = f.pull()["turns"][0]["refs"][1]
        f.apath.write_bytes(f.apath.read_bytes().replace(b"option A", b"option B"))
        with self.assertRaises(ValueError):
            self.expand(f.c, answer)

    def test_no_source_substitution_or_crossing_future_only(self):
        f = self.f
        f.link("--future-only")
        f.ag("question", "[独立] private")
        f.ag("reply", "same reply")
        f.ag("question", "ordinary")
        f.ag("reply", "same reply")
        r, = f.pull()["turns"]
        ref = r["refs"][1]
        f.ag("question", "ordinary")
        f.ag("reply", "same reply")
        self.assertNotEqual(f.pull()["turns"][0]["refs"][1], ref)
        with self.assertRaises(ValueError):
            f.cli("expand", ref)
        f.apath.write_bytes(f.apath.read_bytes().replace(b"same reply", b"other text"))
        for actor in (f.a, f.c):
            with self.assertRaises(ValueError):
                self.expand(actor, ref)

    def test_desktop_delegation_is_not_a_user_statement(self):
        f = self.f
        f.desktop_root()
        f.cli("bind", actor=f.a)
        with patch.dict(os.environ, CODEX_THREAD_ID=f.sid):
            f.cli("bind", "--include-current")
        f.message("assistant", "desktop result", "final_answer")
        f.cx("event_msg", type="task_complete", turn_id="t")
        ref = f.pull(actor=f.a)["turns"][0]["refs"][0]
        self.assertTrue(ref.startswith("bcd."))
        item = self.expand(f.a, ref)
        self.assertEqual(item["role"], "delegated")
        self.assertNotIn("private payload", str(item))
