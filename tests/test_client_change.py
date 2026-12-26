"""Exercise observable layout changes using only disposable desktop stores."""
import json
from unittest import TestCase

from tests import test_bridge, test_handoff


class ClientChanges(TestCase):
    def setUp(self):
        h = self.h = test_handoff.HandoffTests()
        self.addCleanup(h.doCleanups)
        h.setUp()
        f = self.f = h.f
        f.cli("bind", "--history", "--backfill", "0", actor=f.a)
        f.cli("bind", "--history", "--backfill", "0", actor=f.c)
        f.turn("cx-new", "cx-output")
        f.ag("question", "ag-new")
        f.ag("reply", "ag-output")

    def check_notice(self, event=None):
        before = self.h.state.read_bytes()
        out = self.h.invoke(event or self.h.codex, "antigravity" if event else "codex")
        self.assertIn("unverified", str(out))
        self.assertIn("doctor --probe", str(out))
        for private in ("cx-output", "ag-output", "unassigned", self.f.aid, self.f.sid):
            self.assertNotIn(private, str(out))
        self.assertEqual(self.h.state.read_bytes(), before)

    def test_missing_native_db_keeps_increment(self):
        db = self.f.cdb
        moved = db.rename(db.with_name("moved.sqlite"))
        e = self.h.ag_event()
        self.check_notice(e)
        moved.rename(db)
        self.assertIn("cx-output", str(self.h.invoke(e, "antigravity")))

    def test_missing_identity_column_keeps_increment(self):
        db = self.f.adb
        test_bridge.sql(db, "ALTER TABLE conversation_summaries RENAME COLUMN workspace_uris TO alternate")
        self.check_notice()
        test_bridge.sql(db, "ALTER TABLE conversation_summaries RENAME COLUMN alternate TO workspace_uris")
        self.assertIn("ag-output", str(self.h.invoke(self.h.codex)))

    def test_unknown_author_stops_sync_and_cuts_search_until_next_user(self):
        f = self.f
        f.ag("question", "unknown-origin", source="NEW_CLIENT_USER")
        f.ag("reply", "unassigned")
        self.check_notice()
        with self.assertRaisesRegex(ValueError, "格式不明"):
            f.cli("recover", "peer", actor=f.c)
        self.assertFalse(f.cli("search", "--peer", "unassigned", actor=f.c)["results"])
        f.ag("question", "recognized again")
        f.ag("reply", "known-author-result")
        self.assertTrue(f.cli("search", "--peer", "known-author-result", actor=f.c)["results"])
        self.assertFalse(f.cli("search", "--peer", "unassigned", actor=f.c)["results"])
        self.assertNotIn("unassigned", str(f.cli("export", "--peer", actor=f.c)))

    def test_missing_author_is_not_a_user_or_an_sdk_step(self):
        f = self.f
        f.ag("question", "unknown", source=None)
        f.ag("reply", "unassigned")
        self.check_notice()

    def test_answer_source_change_does_not_skip_to_a_later_desktop_request(self):
        f = self.f
        f.ag("question", "missing response")
        f.ag("reply", "unassigned", source="MODEL_V2")
        f.ag("question", "later")
        f.ag("reply", "newer answer")
        self.check_notice()
        probe = f.cli("doctor", "--probe")["parser_probe"]["antigravity"]
        self.assertEqual((probe["unknown_answers"], probe["status"]), (1, "review"))
        f.apath.write_bytes(f.apath.read_bytes().replace(b'MODEL_V2', b'MODEL'))
        packet = self.h.invoke(self.h.codex)
        self.assertIn("unassigned", str(packet))
        self.assertIn("newer answer", str(packet))

    def test_changed_final_phase_does_not_consume_partial_or_following_turns(self):
        f = self.f
        f.turn("real request", "first block", finish=False)
        f.message("assistant", "unassigned", "answer_v2")
        f.cx("event_msg", type="task_complete", turn_id="t")
        f.turn("later", "newer answer")
        e = self.h.ag_event()
        self.check_notice(e)
        probe = f.cli("doctor", "--probe")["parser_probe"]["codex"]
        self.assertEqual((probe["unknown_answers"], probe["status"]), (1, "review"))
        f.cpath.write_bytes(f.cpath.read_bytes().replace(b'answer_v2', b'final_answer'))
        packet = self.h.invoke(e, "antigravity")
        for piece in ("first block", "unassigned", "newer answer"):
            self.assertIn(piece, str(packet))

    def test_mixed_reply_layout_cannot_turn_a_partial_answer_into_a_final(self):
        f = self.f
        f.cx("event_msg", type="task_started", turn_id="t")
        f.message("user", "check the correction")
        f.cx("response_item", type="message", role="assistant", phase="final_answer",
             content=[dict(type="output_text", text="first suggestion"), dict(type="output_v2", text="retracted")])
        f.cx("event_msg", type="task_complete", turn_id="t")
        f.turn("later request", "later answer")
        self.check_notice(self.h.ag_event())
        probe = f.cli("doctor", "--probe")["parser_probe"]["codex"]
        self.assertEqual(probe["unknown_answers"], 1)
        self.assertFalse(f.cli("search", "first suggestion", "--peer", actor=f.a)["results"])
        f.cpath.write_bytes(f.cpath.read_bytes().replace(b'output_v2', b'output_text'))
        out = self.h.invoke(self.h.ag_event(), "antigravity")
        for part in ("first suggestion", "retracted", "later answer"):
            self.assertIn(part, str(out))

    def test_unrecognized_codex_author_does_not_generate_a_user_reference(self):
        f = self.f
        f.cx("event_msg", type="task_started", turn_id="unknown")
        f.cx("response_item", type="message", role="user", content=[dict(type="input_text", text="unassigned")],
             internal_chat_message_metadata_passthrough=dict(turn_id="unknown", content_item_kinds=["user.text"],
                 content_item_metadata=[dict(provenance=dict(type="future-client"))]))
        f.message("assistant", "unassigned", "final_answer", tid="unknown")
        f.cx("event_msg", type="task_complete", turn_id="unknown")
        self.check_notice(self.h.ag_event())
        with self.assertRaisesRegex(ValueError, "格式不明"):
            f.cli("recover", "peer", actor=f.a)

    def test_sdk_context_is_still_ignored_and_reply_is_attributed(self):
        f = self.f
        f.ag("question", "new task")
        f.ag("question", "not the request", source="SYSTEM_SDK")
        f.ag("reply", "still the task reply")
        out = self.h.invoke(self.h.codex)["hookSpecificOutput"]["additionalContext"]
        latest = json.loads(out.split("\n", 1)[1])["turns"][-1]
        self.assertEqual(latest["request"]["text"], "new task")
        self.assertEqual(latest["answers"], [{"text": "still the task reply"}])
        self.assertNotIn("not the request", out)
