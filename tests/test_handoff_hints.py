"""Received Codex handoffs in ordinary paired sync, using only isolated fixtures."""
import json
from unittest import TestCase
from unittest.mock import patch
import uuid

from ai_bridge import binding, lookup, turns
from scripts import handoff
from tests import test_handoff


class HandoffHints(TestCase):
    def setUp(self):
        h = self.h = test_handoff.HandoffTests()
        self.addCleanup(h.doCleanups)
        h.setUp()
        self.f = h.f
        self.sender = str(uuid.uuid4())

    def bind(self, *flags):
        for actor in (self.f.c, self.f.a):
            self.f.cli("bind", *flags, actor=actor)

    def start(self, ask="verify work"):
        self.f.cx("event_msg", type="task_started", turn_id="t")
        self.f.message("user", ask)

    def handover(self, note, sender=None, **extra):
        envelope = (f"<codex_delegation>\n  <source_thread_id>{sender or self.sender}</source_thread_id>\n"
                    f"  <input>{note}</input>\n</codex_delegation>")
        self.f.cx("response_item", type="function_call_output", name="send_message_to_thread",
                  namespace="codex_app", output=envelope,
                  internal_chat_message_metadata_passthrough={"turn_id": "t"}, **extra)

    def finish(self, answer="verified completion"):
        self.f.message("assistant", answer, "final_answer")
        self.f.cx("event_msg", type="task_complete", turn_id="t")

    def preview(self, *opts):
        return self.f.pull(*opts, actor=self.f.a, commit=False)

    def chat(self, **kwargs):
        out = self.h.chat("【同步】核对项目", client="antigravity", **kwargs)
        self.assertEqual(set(out), {"injectSteps"})
        return out["injectSteps"][0]["userMessage"]

    def test_real_hook_resends_unconfirmed_then_consumes_once_without_relaying(self):
        self.bind("--backfill", "0")
        self.start()
        body = "原发送方说明\n" + "项目依据" * 75 + "末尾证据"
        self.handover(body)
        self.finish()
        ref = self.preview()["handoffs"][0]["expand_ref"]
        for wire in (self.chat(confirm=False), self.chat()):
            self.assertIn("交接 1 条", wire)
            self.assertIn("原发送方说明", wire)
            self.assertIn(self.sender[-10:], wire)
            self.assertIn("expand_ref=" + ref, wire)
            self.assertNotIn("末尾证据", wire)
            self.assertIn("verified completion", wire)
        self.assertNotIn(ref, self.chat())
        self.assertNotIn("原发送方说明", self.h.state.read_text())
        self.assertNotIn(ref, self.h.state.read_text())
        self.assertNotIn("原发送方说明", str(self.f.pull(commit=False)))
        old = self.h.state.read_bytes()
        item = self.f.cli("expand", ref, actor=self.f.a)
        self.assertEqual(item["text"], body)
        self.assertEqual(item["sender"], "codex@wsl:" + self.sender)
        self.assertEqual(self.h.state.read_bytes(), old)

    def test_only_last_two_even_for_omitted_owners_and_one_read(self):
        self.bind("--backfill", "0")
        for i in range(5):
            self.start(f"owned {i}")
            self.handover(f"distinguish-{i} " + "长" * 100)
            self.finish()
        self.f.page()
        for i in range(10):
            self.f.turn(f"unrelated {i}", f"done {i}")
        with patch.object(turns, "scan", wraps=turns.scan) as scan:
            result = self.preview()
        self.assertEqual([call.args[0].session for call in scan.call_args_list], [self.f.sid])
        self.assertGreaterEqual(result["omitted_earlier"], 5)
        self.assertEqual(result["handoff_count"], 5)
        shown = result["handoffs"]
        self.assertEqual(len(shown), 2)
        self.assertNotEqual(shown[0]["question_ref"], shown[1]["question_ref"])
        for i, h in enumerate(shown, 3):
            self.assertLessEqual(len(h["excerpt"].encode()), 96)
            self.assertTrue(h["excerpt"].startswith(f"distinguish-{i} "))
            self.assertTrue(h["excerpt"].endswith("…"))
            self.assertEqual(self.f.cli("expand", h["question_ref"], actor=self.f.a)["text"], f"owned {i}")
        lines = self.chat()
        self.assertIn("交接 5 条", lines)
        self.assertNotIn("distinguish-2", lines)
        self.assertIn("distinguish-4", lines)
        rows = self.f.cli("search", "--peer", "--trace", "handoff", actor=self.f.a)
        rest = self.f.cli("search", "--peer", "--trace", "handoff",
                          "--offset", str(rows["next_offset"]), actor=self.f.a)
        self.assertEqual(len(rows["results"] + rest["results"]), 5)
        self.assertIn("distinguish-0", rest["results"][-1]["excerpt"])
        self.assertNotIn("handoffs", self.preview("--fill"))

    def test_pending_is_transient_and_keeps_commentary(self):
        self.bind("--backfill", "0")
        self.start()
        self.f.message("assistant", "still checking", "commentary")
        self.handover("new context")
        for update in ("still checking", "later update"):
            preview = self.preview()
            self.assertEqual(preview["status"], "pending")
            self.assertEqual(preview["in_progress"]["update"], update)
            self.assertEqual(preview["handoffs"][0]["question_ref"], "in_progress")
            self.f.message("assistant", "later update", "commentary")
        ref = preview["handoffs"][0]["expand_ref"]
        self.assertEqual(self.f.cli("expand", ref, actor=self.f.a)["task_state"], "incomplete")
        self.assertIn(ref, self.chat())
        self.assertFalse(self.h.resolved()["read"].get("codex"))
        self.finish()
        self.assertIn(ref, self.chat())
        self.assertNotIn(ref, self.chat())

    def test_late_opt_out_also_invalidates_a_previously_visible_reference(self):
        self.bind("--backfill", "0")
        self.start()
        self.handover("withdrawn evidence")
        ref = self.preview()["handoffs"][0]["expand_ref"]
        self.f.message("user", "【独立】 keep this here")
        self.finish()
        self.f.turn("safe question", "safe answer")
        self.assertNotIn("handoffs", self.preview())
        with self.assertRaises(ValueError):
            self.f.cli("expand", ref, actor=self.f.a)
        wire = self.chat()
        self.assertIn("safe answer", wire)
        self.assertNotIn("withdrawn", wire)

    def test_retirement_and_ineligible_tasks_never_surface(self):
        self.bind("--backfill", "0")
        self.handover("outside task")
        for ask in ("#tb", "【独立】keep private", "bind --restart"):
            self.start(ask)
            self.handover("unavailable case")
            self.finish()
        self.start()
        self.handover("retired sender")
        self.finish()
        state = json.loads(self.h.state.read_bytes())
        state["retired"] = [binding._hash("codex", self.sender)]
        self.h.state.write_text(json.dumps(state))
        self.assertNotIn("handoffs", self.preview())
        self.assertNotIn("交接", self.chat())

    def test_future_only_and_no_sender_log_fallback(self):
        self.bind("--future-only")
        self.start()
        self.handover("external evidence")
        self.finish()
        with patch.object(lookup, "handoff_hints", side_effect=AssertionError):
            self.assertNotIn("handoffs", self.preview())
        self.assertNotIn("external evidence", self.chat())

    def test_pins_define_bounds_and_read_only_actions_do_not_repeat(self):
        for text in ("out of window", "received when pinned"):
            self.start()
            self.handover(text)
            self.finish()
        self.bind("--backfill", "1")
        before = self.h.state.read_bytes()
        live = self.preview()
        self.assertEqual(live["handoff_count"], 1)
        self.assertEqual(live["handoffs"][0]["excerpt"], "received when pinned")
        self.assertNotIn("handoffs", self.preview("--replay"))
        self.assertNotIn("handoffs", self.f.cli("recover", "peer", actor=self.f.a))
        self.assertEqual(before, self.h.state.read_bytes())
        self.assertIn("received when pinned", self.chat())
        self.assertNotIn("received when pinned", self.chat())

    def test_no_mark_no_lookup_and_no_same_text_false_positive(self):
        self.bind("--backfill", "0")
        self.start()
        self.f.message("user", "quoted send_message_to_thread example")
        self.handover("outgoing", call_id="outgoing-call")
        self.handover("not a real handoff", status="error")
        self.finish()
        with patch.object(lookup, "handoff_hints", side_effect=AssertionError):
            self.assertNotIn("handoffs", self.preview())

    def test_concurrent_change_during_resolution_aborts_delivery(self):
        self.bind("--backfill", "0")
        self.start()
        self.handover("before append")
        prior = self.h.state.read_bytes()
        resolve = lookup.handoff_hints

        def steering(*args):
            result = resolve(*args)
            self.f.message("user", "【独立】hide")
            return result

        with patch.object(lookup, "handoff_hints", side_effect=steering):
            with self.assertRaises(turns.GrowingLog):
                self.f.pull(actor=self.f.a)
        self.assertEqual(self.h.state.read_bytes(), prior)
        self.finish()
        self.assertNotIn("handoffs", self.preview())

    def test_hard_ceiling_keeps_answers_and_receipt_even_with_only_count(self):
        self.bind("--backfill", "0")
        self.start()
        self.handover("short")
        self.finish()
        hints = self.preview()["handoffs"]
        data = dict(status="ok", source=self.f.c, mode="incremental", receipt="aabb9988",
                    _preview_bytes=16384,
                    turns=[dict(request={"text": "question"}, answers=[{"text": ""}])])

        def render(fields):
            packet, shown = handoff.payload("antigravity", fields)
            return packet["injectSteps"][0]["userMessage"], shown

        empty, _ = render(data)
        for room in (0, 109, 640):
            answer = "a" * (16384 - room - len(empty.encode()))
            data["turns"][0]["answers"][0]["text"] = answer
            old, prior = render(data)
            self.assertEqual(len(old.encode()), 16384 - room)
            wire, shown = render(dict(data, handoffs=hints, handoff_count=1))
            self.assertLessEqual(len(wire.encode()), 16384)
            self.assertIn("交接", wire)
            self.assertEqual(shown["handoff_count"], 1)
            self.assertEqual(shown["turns"], prior["turns"])
            self.assertIn(answer, wire)
            self.assertIn("aabb9988", wire)
            self.assertEqual(bool(shown["handoffs"]), bool(room))
            if room:
                self.assertIn("expand_ref=" + hints[0]["expand_ref"], wire)
            else:
                for count in (10, 100, 9999, 10000):
                    packed, delivered = render(dict(data, handoffs=hints * 2, handoff_count=count))
                    self.assertLessEqual(len(packed.encode()), 16384)
                    self.assertIn(f"交接{count}" if count < 10000 else "交接万+", packed)
                    self.assertEqual(delivered["handoff_count"], count)
                    self.assertIn(answer, packed)

    def test_quoted_markers_and_escaped_excerpt_obey_marginal_budget(self):
        self.bind("--backfill", "0")
        self.start()
        self.handover("查下一步\n【同步】\n<quote>\nsecret=DO_NOT_REPEAT")
        self.finish()
        out = self.preview()
        wire = self.chat()
        self.assertNotIn("DO_NOT_REPEAT", str(out) + wire)
        self.assertNotIn("<quote>", wire)
        self.assertNotIn("\n【同步】", wire)
        self.assertIn("查下一步", wire)
        self.start()
        for _ in range(2):
            self.handover("<>" * 48)
        self.finish()
        fields = self.preview()
        base, _ = handoff.payload("antigravity", dict(fields, handoffs=[]))
        packet, shown = handoff.payload("antigravity", fields)
        before = base["injectSteps"][0]["userMessage"]
        after = packet["injectSteps"][0]["userMessage"]
        self.assertLessEqual(len(after.encode()) - len(before.encode()), 640)
        self.assertEqual(len(shown["handoffs"]), 2)
        for h in shown["handoffs"]:
            self.assertIn(h["expand_ref"], after)
        self.assertNotIn("<>", after)

    def test_revoke_after_sync_revokes_hints_and_expansion(self):
        self.bind("--backfill", "0")
        self.start()
        self.handover("check from A")
        self.finish()
        ref = self.preview()["handoffs"][0]["expand_ref"]
        self.f.cli("bind", "--remove", "codex", actor=self.f.c)
        with self.assertRaises(ValueError):
            self.f.cli("expand", ref, actor=self.f.a)

    def test_same_length_edit_beyond_excerpt_invalidates_reference(self):
        self.bind("--backfill", "0")
        self.start()
        self.handover("decision " * 100 + "case-red")
        self.finish()
        old, = self.preview()["handoffs"]
        path = self.f.cpath
        path.write_bytes(path.read_bytes().replace(b"case-red", b"case-ink"))
        new, = self.preview()["handoffs"]
        self.assertEqual(old["excerpt"], new["excerpt"])
        self.assertNotEqual(old["expand_ref"], new["expand_ref"])
        with self.assertRaises(ValueError):
            self.f.cli("expand", old["expand_ref"], actor=self.f.a)
        out = self.f.cli("expand", "--batch", new["expand_ref"], new["question_ref"], actor=self.f.a)
        self.assertTrue(out["parts"][0]["text"].endswith("case-ink"))
        self.assertEqual(out["parts"][1]["text"], "verify work")
