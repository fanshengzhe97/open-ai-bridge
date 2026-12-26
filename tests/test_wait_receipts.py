"""Parent-only recovery across pure control messages during subagent waits."""
import json
import uuid
from unittest import TestCase

from tests import test_bridge


class WaitReceipts(TestCase):
    def setUp(self):
        f = self.f = test_bridge.PairTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.link("--future-only")
        self.worker = self.add_child()

    def add_child(self):
        f = self.f
        cid = str(uuid.uuid4())
        test_bridge.sql(f.adb, "INSERT INTO conversation_summaries VALUES"
                        "(?,8,?,1,1,'outside-of-project','[]','IDLE',0,'test')", (cid, f.aid))
        return cid

    def missing(self):
        test_bridge.sql(self.f.adb, "DELETE FROM conversation_summaries WHERE conversation_id=?", (self.worker,))

    def restore(self):
        test_bridge.sql(self.f.adb, "INSERT INTO conversation_summaries VALUES"
                        "(?,8,?,1,1,'outside-of-project','[]','IDLE',0,'test')", (self.worker, self.f.aid))

    def test_late_worker_metadata_does_not_let_a_newer_answer_skip_the_return(self):
        f = self.f
        self.start("earlier")
        f.ag("question", "unrelated")
        f.ag("reply", "unrelated answer")
        self.wake(self.worker, "parent conclusion")
        self.missing()
        f.ag("question", "newer")
        f.ag("reply", "newer answer")
        first = f.pull()
        self.assertNotIn("parent conclusion", str(first))
        self.assertTrue(first["pending"])
        self.assertIn("子任务", first["notice"])
        self.assertNotIn(self.worker, str(first))
        self.assertEqual(f.cli("recover", "last", actor=f.c)["turns"], first["turns"])
        self.assertIn("newer answer", str(f.cli("recover", "peer", actor=f.c)))
        for _ in range(2):
            again = f.pull()
            self.assertTrue(again["pending"])
            self.assertNotIn("parent conclusion", str(again))
        self.restore()
        self.assertEqual(f.cli("recover", "last", actor=f.c)["turns"], first["turns"])
        later = f.pull()
        self.assertEqual([a["text"] for item in [first, later] for row in item["turns"]
                          for a in row["answers"]], ["waiting", "unrelated answer", "parent conclusion", "newer answer"])
        self.assertEqual(later["turns"][0]["request"]["text"], "earlier")
        self.assertEqual(f.pull()["status"], "empty")

    def test_metadata_gap_before_any_visible_parent_reply_keeps_the_control_private(self):
        f = self.f
        self.start("earlier", announce=False)
        self.receipt("【同步】")
        self.wake(self.worker, "parent conclusion")
        self.missing()
        f.ag("question", "newer")
        f.ag("reply", "newer answer")
        for _ in range(2):
            out = f.pull()
            self.assertTrue(out["pending"])
            self.assertNotIn("sync receipt", str(out))
        self.restore()
        out = f.pull()
        self.assertEqual([t["request"]["text"] for t in out["turns"]], ["earlier", "newer"])
        self.assertNotIn("sync receipt", str(out))
        self.assertEqual(f.pull()["status"], "empty")

    def test_late_worker_after_a_delivered_wait_with_a_newer_question(self):
        f = self.f
        self.start("parent")
        first = f.pull()["turns"][0]
        self.missing()
        self.wake(self.worker, "returned")
        f.ag("question", "new")
        f.ag("reply", "new answer")
        self.assertTrue(f.pull()["pending"])
        self.restore()
        result = f.pull()["turns"]
        self.assertEqual(result[0]["refs"][0], first["refs"][0])
        self.assertEqual(result[0]["answers"], [{"text": "returned"}])
        self.assertTrue(result[0]["continuation"])
        self.assertEqual(result[1]["request"]["text"], "new")

    def test_unrelated_sender_does_not_hold_newer_work(self):
        f = self.f
        self.start()
        self.wake(str(uuid.uuid4()), "unrelated")
        self.missing()
        f.ag("question", "later")
        f.ag("reply", "later reply")
        received = f.pull()
        self.assertIn("later reply", str(received))
        self.assertNotIn("unrelated", str(received))
        self.assertNotIn("pending", received)

    def test_confirmed_conflict_and_parent_cancel_do_not_hold_newer_work(self):
        f = self.f
        self.start("cancelled")
        f.ag("reply", "", status="CANCELED")
        self.missing()
        self.wake(self.worker, "cancelled result")
        self.worker = self.add_child()
        self.start("rejected")
        self.wake(self.worker, "rejected result")
        test_bridge.sql(f.adb, "INSERT INTO conversation_parents VALUES (?,?)",
                        (self.worker, str(uuid.uuid4())))
        f.ag("question", "newer")
        f.ag("reply", "current")
        result = f.pull()
        self.assertIn("current", str(result))
        self.assertNotIn("cancelled result", str(result))
        self.assertNotIn("rejected result", str(result))
        self.assertNotIn("pending", result)

    def test_relationship_can_arrive_during_delivery_and_must_be_checked_again(self):
        from unittest.mock import patch
        from ai_bridge.adapters import current
        f = self.f
        self.start("parent")
        self.wake(self.worker, "returned")
        self.missing()
        f.ag("question", "new")
        f.ag("reply", "new answer")
        check = current.retry_child

        def arrive(*args):
            self.restore()
            return check(*args)

        with patch.object(current, "retry_child", side_effect=arrive):
            first = f.pull()
        self.assertTrue(first["pending"])
        self.assertNotIn("returned", str(first))
        self.assertEqual([t["answers"][0]["text"] for t in f.pull()["turns"]], ["returned", "new answer"])

    def test_binding_gate_is_not_held_by_a_prior_task(self):
        f = self.f
        self.start("outside")
        f.ag("question", "switch")
        f.ag("reply", "new starting point")
        f.cli("bind", "--restart", "--future-only", actor=f.a)
        self.missing()
        self.wake(self.worker, "outside result")
        f.ag("question", "later")
        f.ag("reply", "inside")
        result = f.pull()
        self.assertNotIn("outside", str(result))
        self.assertIn("inside", str(result))
        self.assertNotIn("pending", result)

    def start(self, question="task", other=None, body=None, tool="invoke_subagent", *, announce=True):
        f = self.f
        f.ag("question", question)
        calls = [{"name": "update_focus"}, {"name": tool}]
        if other:
            calls.append({"name": "invoke_subagent"})
        f.ag("reply", "", tool_calls=calls)
        f.ag("GENERIC", "ordinary tool data", source="MODEL")
        raw = json.dumps({"conversationId": self.worker, "newField": 1, "logAbsoluteUri": "NO_OUTPUT"})
        f.ag("GENERIC", body or "different heading\r\n" + raw, source="MODEL")
        if other:
            f.ag("GENERIC", json.dumps({"conversationId": other}, indent=2), source="MODEL")
        if announce:
            f.ag("reply", "waiting")

    def receipt(self, text="#tb"):
        self.f.ag("question", text)
        self.f.ag("question", "[AI-BRIDGE-RECALL] NO_OUTPUT", source="SYSTEM_SDK")
        self.f.ag("reply", "sync receipt")

    def wake(self, cid, answer="final"):
        self.f.ag("SYSTEM_MESSAGE", "Client.\n<SYSTEM_MESSAGE>\r\n[Message] timestamp=now "
                  f"sender={cid} priority=MESSAGE_PRIORITY_HIGH content=NO_OUTPUT\n</SYSTEM_MESSAGE>")
        self.f.ag("reply", "", tool_calls=[{"name": "manage_subagents"}])
        self.f.ag("GENERIC", "NO_OUTPUT", source="MODEL")
        self.f.ag("reply", answer)

    def crossed(self, *, announce=False):
        other = self.add_child()
        self.start("original", other=other, announce=announce)
        self.f.ag("question", "different")
        self.f.ag("reply", "separate")
        self.wake(self.worker, "stage one")
        return other

    def test_interleaved_siblings_preserve_original_reference_and_stage(self):
        f = self.f
        other = self.crossed()
        initial = f.pull()["turns"][-1]
        self.assertTrue(initial["progress"])
        self.assertNotIn("continuation", initial)
        f.ag("question", "third")
        f.ag("reply", "separate again")
        f.pull()
        self.wake(other, "stage two")
        last, = f.pull()["turns"]
        self.assertTrue(last.get("continuation"))
        self.assertEqual(last["refs"][0], initial["refs"][0])
        self.assertNotIn("progress", last)
        self.assertEqual(f.pull()["status"], "empty")
        for side, target in ((f.c, "peer"), (f.a, "local")):
            rows = f.cli("recover", target, "--turns", "10", actor=side)["turns"]
            self.assertEqual([r for r in rows if r["request"]["text"] == "original"], [initial, last])
            self.assertTrue(f.cli("expand", initial["refs"][1], actor=side)["progress"])
        self.assertEqual(f.cli("recover", "last", actor=f.c)["turns"], [last])

    def test_cancel_current_wait_keeps_earlier_stage_and_distinct_pending_sibling(self):
        f = self.f
        other = self.crossed()
        f.ag("reply", "", tool_calls=[{"name":"wait"}], status="CANCELED")
        f.ag("reply", "discard after cancellation")
        self.wake(self.worker, "discard cancelled worker")
        f.ag("question", "third")
        f.ag("reply", "separate again")
        self.wake(other, "stage two")
        received = f.pull()
        self.assertNotIn("discard", str(received))
        self.assertNotIn("NO_OUTPUT", str(received))
        self.assertEqual([r["answers"][0]["text"] for r in received["turns"]],
                         ["separate", "stage one", "separate again", "stage two"])
        earlier, later = received["turns"][1::2]
        self.assertTrue(earlier["progress"] and later["continuation"])
        self.assertEqual(earlier["refs"][0], later["refs"][0])
        self.assertEqual(f.pull()["status"], "empty")
        self.assertEqual(f.cli("recover", "last", actor=f.c)["turns"], received["turns"])

    def test_delivered_stage_survives_wait_cancel_and_newer_sibling_return(self):
        f = self.f
        other = self.crossed(announce=True)
        before = f.pull()["turns"]
        f.ag("reply", "", tool_calls=[{"name":"wait"}], status="CANCELED")
        self.assertEqual(f.cli("recover", "last", actor=f.c)["turns"], before)
        self.wake(other, "stage two")
        last, = f.pull()["turns"]
        self.assertTrue(last.get("continuation"))
        self.assertEqual(last["answers"], [{"text":"stage two"}])
        self.assertEqual(last["refs"][0], before[-1]["refs"][0])
        self.assertEqual(f.pull()["status"], "empty")

    def test_parent_cancel_and_mixed_cancel_do_not_revive_siblings(self):
        f = self.f
        for calls in ([], [{"name":"wait"}, {"name":"run_command"}], [{"name":"unknown"}]):
            other = self.crossed()
            f.ag("reply", "", tool_calls=calls, status="CANCELED")
            f.ag("question", "next")
            f.ag("reply", "ok")
            self.wake(other, "not authorized")
            self.assertNotIn("not authorized", str(f.pull()))
        self.assertNotIn("not authorized", str(f.cli("recover", "peer", "--turns", "20", actor=f.c)))

    def test_wait_then_parent_cancel_also_retires_pending_siblings(self):
        f = self.f
        other = self.crossed()
        f.ag("reply", "", tool_calls=[{"name":"wait"}], status="CANCELED")
        f.ag("reply", "", status="CANCELED")
        f.ag("question", "unrelated")
        f.ag("reply", "safe")
        self.wake(other, "revived")
        self.assertNotIn("revived", str(f.pull()))

    def test_pure_receipt_does_not_erase_a_preexisting_sibling_during_wait_cancel(self):
        f = self.f
        other = self.crossed()
        self.receipt("【同步】")
        f.ag("reply", "", tool_calls=[{"name":"wait"}], status="CANCELED")
        self.wake(self.worker, "stale")
        self.wake(other, "two")
        result = f.pull()
        stages = [t for t in result["turns"] if t["request"]["text"] == "original"]
        self.assertEqual([r["answers"][0]["text"] for r in stages], ["stage one", "two"])
        self.assertTrue(stages[0]["progress"] and stages[1]["continuation"])
        self.assertNotIn("stale", str(result))
        self.assertNotIn("sync receipt", str(result))
        self.assertEqual(f.pull()["status"], "empty")

    def test_unanswered_return_or_unknown_sender_cannot_keep_a_cancelled_wait_alive(self):
        f = self.f
        for intruder in (False, True):
            other = self.add_child()
            self.start(other=other)
            if intruder:
                self.wake(self.worker, "stage")
                self.wake(str(uuid.uuid4()), "unverified")
            else:
                f.ag("SYSTEM_MESSAGE", "<SYSTEM_MESSAGE>\n[Message] timestamp=now "
                     f"sender={self.worker} priority=MESSAGE_PRIORITY_HIGH content=notice\n</SYSTEM_MESSAGE>")
            f.ag("reply", "", tool_calls=[{"name":"wait"}], status="CANCELED")
            self.wake(other, "unexpected")
            self.assertNotIn("unexpected", str(f.pull()))

    def test_cancelled_branch_cannot_grant_a_worker_launched_after_the_return(self):
        f = self.f
        other = self.crossed()
        extra = self.add_child()
        f.ag("reply", "", tool_calls=[{"name":"invoke_subagent"}])
        f.ag("GENERIC", json.dumps({"conversationId":extra}), source="MODEL")
        f.ag("reply", "", tool_calls=[{"name":"wait","args":{}}], status="CANCELED")
        self.wake(extra, "discard")
        self.wake(other, "sibling")
        recent = f.pull()
        self.assertNotIn("discard", str(recent))
        self.assertEqual(recent["turns"][-1]["answers"], [{"text":"sibling"}])

    def test_private_and_external_boundaries_stay_closed_after_a_wait_cancel(self):
        f = self.f
        for external in (True, False):
            other = self.crossed()
            f.ag("reply", "", tool_calls=[{"name":"wait"}], status="CANCELED")
            if external:
                f.ag("SYSTEM_MESSAGE", test_bridge.AG_DELIVERY)
                f.ag("question", "other public question")
                f.ag("reply", "public")
            else:
                f.ag("question", "【独立】different task")
            self.wake(other, "must stay hidden")
            self.assertNotIn("must stay hidden", str(f.pull()))
            self.assertNotIn("must stay hidden", str(f.cli("recover","peer","--turns","10",actor=f.c)))

    def test_multiple_workers_repeated_controls_incremental_and_replay(self):
        f = self.f
        second = self.add_child()
        self.start(other=second)
        self.assertEqual(f.pull()["turns"][0]["answers"], [{"text": "waiting"}])
        self.receipt()
        self.receipt("【同步】最近三轮")
        self.assertEqual(f.pull()["status"], "empty")
        self.wake(second, "stage 1")
        r = f.pull()
        item, = r["turns"]
        self.assertEqual(item["answers"], [{"text": "stage 1"}])
        self.assertEqual(item["request"]["text"], "task")
        self.assertTrue(item["interleaved"] and item["continuation"])
        self.assertEqual(f.pull()["status"], "empty")
        self.receipt("[接续]")
        self.wake(self.worker, "stage 2")
        self.assertEqual(f.pull()["turns"][0]["answers"], [{"text": "stage 2"}])
        self.assertEqual(f.pull()["status"], "empty")
        recent = f.cli("recover", "peer", actor=f.c)
        row, = recent["turns"]
        self.assertEqual([a["text"] for a in row["answers"]], ["waiting", "stage 1", "stage 2"])
        for t in ("sync receipt", self.worker, second, "NO_OUTPUT"):
            self.assertNotIn(t, str(r) + str(recent))

    def test_pending_child_without_a_reply_is_not_a_permanent_busy_warning(self):
        self.start()
        self.f.pull()
        self.receipt()
        self.assertEqual(self.f.pull()["status"], "empty")
        self.assertEqual(self.f.pull()["status"], "empty")

    def test_old_cursor_can_recover_when_a_confirmed_wake_arrives(self):
        f = self.f
        self.start()
        f.pull()
        state = json.loads(f.state.read_bytes())
        state["read"]["antigravity"].pop("revisit", None)
        f.state.write_text(json.dumps(state))
        self.receipt()
        self.wake(self.worker)
        row, = f.pull()["turns"]
        self.assertEqual(row["answers"], [{"text": "final"}])
        self.assertTrue(row["continuation"])

    def test_queued_after_completion_does_not_mix_receipt(self):
        self.start()
        self.wake(self.worker)
        self.receipt()
        row, = self.f.pull()["turns"]
        self.assertEqual([a["text"] for a in row["answers"]], ["waiting", "final"])
        self.assertNotIn("interleaved", row)

    def test_interleaved_question_carries_warning_instead_of_a_verification_claim(self):
        self.start()
        self.f.pull()
        self.receipt("#tb 核实结果")
        self.assertTrue(self.f.pull()["turns"][0]["interleaved"])
        self.wake(self.worker)
        row, = self.f.pull()["turns"]
        self.assertTrue(row["interleaved"] and row["continuation"])
        self.assertEqual(row["answers"], [{"text": "final"}])

    def test_private_worker_answer_cannot_follow_the_control(self):
        f = self.f
        self.start("[独立] private")
        self.receipt()
        self.wake(self.worker, "not public 1")
        self.start("【独立】 private again")
        self.receipt("#tb 还有呢")
        self.wake(self.worker, "not public 2")
        f.ag("question", "public")
        f.ag("reply", "visible")
        for out in (f.pull(), f.cli("recover", "peer", actor=f.c)):
            self.assertEqual([t["request"]["text"] for t in out["turns"]], ["public"])
            self.assertNotIn("not public", str(out))

    def test_mismatched_child_and_unrelated_message_are_not_a_wake(self):
        self.start()
        self.receipt("#tb 补读")
        self.wake(self.add_child(), "wrong child")
        self.wake(str(uuid.uuid4()), "unrelated")
        self.wake(self.worker)
        row, = self.f.pull()["turns"]
        self.assertEqual([x["text"] for x in row["answers"]], ["waiting", "final"])

    def test_standalone_lookalike_receipts_do_not_reopen_control(self):
        self.start(tool="other")
        self.receipt()
        self.wake(self.worker)
        self.assertNotIn("final", str(self.f.pull()))

    def test_conflicting_lineage_cannot_reopen(self):
        self.start()
        self.receipt()
        self.wake(self.worker)
        test_bridge.sql(self.f.adb, "INSERT INTO conversation_parents VALUES (?,?)",
                        (self.worker, str(uuid.uuid4())))
        self.assertNotIn("final", str(self.f.pull()))

    def test_missing_parent_metadata_cannot_relabel_an_old_reply(self):
        f = self.f
        self.start("【独立】private parent")
        self.receipt("public question")
        self.wake(self.worker, "private conclusion")
        test_bridge.sql(f.adb, "DELETE FROM conversation_summaries WHERE conversation_id=?", (self.worker,))
        f.ag("question", "next")
        f.ag("reply", "next result")
        for out in (f.pull(), f.cli("recover", "peer", "--turns", "5", actor=f.c)):
            self.assertNotIn("private", str(out))
            self.assertEqual([t["request"]["text"] for t in out["turns"]], ["public question", "next"])

    def test_unknown_field_does_not_guess_identity(self):
        self.start(body=json.dumps({"renamedId": self.worker}))
        self.receipt()
        self.wake(self.worker)
        self.assertNotIn("final", str(self.f.pull()))

    def test_post_tool_failure_and_conflicting_ids_are_not_receipts(self):
        from ai_bridge.adapters.antigravity import child_event
        child = self.worker
        for extra in (dict(status="CANCELED"), dict(source="SYSTEM_SDK"),
                      dict(error="error"), dict(truncated_fields=["content"]),
                      dict(content=json.dumps({"nested": {"conversationId": child}})),
                      dict(content='{"conversationId":"x","conversationId":"' + child + '"}'),
                      dict(content='{"conversationId":["x"]}')):
            row = {"type": "GENERIC", "source": "MODEL", "content": json.dumps({"conversationId": child}),
                   "status": "DONE"} | extra
            self.assertIsNone(child_event(row, {child}, 7, {7}))

    def test_child_close_in_a_new_task_does_not_invent_a_sync_warning(self):
        self.start()
        self.f.ag("question", "another actual question")
        self.f.ag("reply", "answer")
        self.wake(self.worker)
        rows = self.f.pull()["turns"]
        self.assertFalse(any(t.get("interleaved") for t in rows))

    def test_ordinary_unknown_notify_header_cannot_impersonate_a_return(self):
        self.start()
        self.receipt()
        self.f.ag("SYSTEM_MESSAGE", f"sender={self.worker} priority=MESSAGE_PRIORITY_HIGH content=ignored")
        self.f.ag("reply", "unknown notification")
        self.wake(self.worker)
        out = self.f.pull()
        self.assertNotIn("unknown notification", str(out))
        self.assertIn("final", str(out))

    def test_valid_answer_before_late_sync_receipt_stays_hidden_when_private(self):
        self.start("[独立] background")
        self.wake(self.worker, "not public")
        self.receipt()
        self.f.ag("question", "next")
        self.f.ag("reply", "separate")
        out = self.f.pull()
        self.assertNotIn("not public", str(out))
        self.assertEqual(out["turns"][0]["request"]["text"], "next")

    def test_late_answer_returns_to_original_task_across_an_unrelated_question(self):
        f = self.f
        self.start()
        original = f.pull()["turns"][0]["refs"][0]
        self.receipt("【同步】请评审")
        self.assertIn("sync receipt", str(f.pull()))
        self.receipt("ordinary question")
        f.pull()
        self.wake(self.worker, "actual completion")
        row, = f.pull()["turns"]
        self.assertEqual(row["request"]["text"], "task")
        self.assertEqual(row["refs"][0], original)
        self.assertEqual(row["answers"], [{"text": "actual completion"}])
        self.assertTrue(row["continuation"])
        self.assertEqual(f.pull()["status"], "empty")
        self.assertEqual(f.cli("recover", "last", actor=f.c)["turns"][0]["refs"], row["refs"])
        self.assertEqual(f.cli("expand", row["refs"][1], actor=f.c)["text"], "actual completion")
        self.assertEqual(f.cli("expand", original, actor=f.a)["text"], "task")

    def test_child_can_finish_after_a_followup_before_any_visible_waiting_reply(self):
        f = self.f
        self.start(announce=False)
        self.receipt()
        f.ag("question", "other work")
        f.ag("reply", "separate")
        earlier = f.pull()
        self.assertEqual([r["request"]["text"] for r in earlier["turns"]], ["other work"])
        self.assertNotIn("gaps", earlier)
        self.wake(self.worker, "complete without plan")
        row, = f.pull()["turns"]
        self.assertEqual(row["request"]["text"], "task")
        self.assertEqual(row["answers"], [{"text": "complete without plan"}])
        self.assertNotIn("continuation", row)
        self.assertEqual(f.pull()["status"], "empty")

    def test_abort_while_skipping_a_receipt_invalidates_the_previous_wait(self):
        self.start()
        self.receipt()
        self.f.ag("reply", "", tool_calls=[{"name": "wait"}], status="CANCELED")
        self.wake(self.worker, "cannot be attributed")
        self.assertNotIn("cannot be attributed", str(self.f.pull()))

    def test_successful_retry_keeps_direct_child_attribution_and_unread_followup(self):
        f = self.f
        self.start(announce=False)
        f.ag("reply", "", status="ERROR", error="retry")
        f.ag("ERROR_MESSAGE", "provider error")
        self.assertEqual(f.pull()["status"], "gap")
        f.ag("reply", "parent resumed")
        prior, = f.pull()["turns"]
        self.assertTrue(prior["progress"])
        self.wake(self.worker, "second parent update")
        final, = f.pull()["turns"]
        self.assertTrue(final["continuation"])
        self.assertEqual(final["refs"][0], prior["refs"][0])
        self.assertEqual(final["answers"], [{"text":"second parent update"}])
        self.assertEqual(f.pull()["status"], "empty")
        self.assertEqual(f.cli("recover", "last", actor=f.c)["turns"], [final])

    def test_error_with_no_same_request_retry_cannot_revive_worker(self):
        f = self.f
        self.start(announce=False)
        f.ag("ERROR_MESSAGE", "provider error")
        f.ag("question", "other")
        f.ag("reply", "safe")
        self.wake(self.worker, "must not appear")
        out = f.pull()
        self.assertNotIn("must not appear", str(out))
        self.assertEqual(out["turns"][0]["answers"], [{"text":"safe"}])

    def test_cancelled_wait_cannot_be_reactivated_by_a_later_response(self):
        f = self.f
        self.start(announce=False)
        f.ag("reply", "", tool_calls=[{"name":"wait"}], status="CANCELED")
        f.ag("reply", "standalone parent text")
        self.wake(self.worker, "dropped worker result")
        result = f.pull()
        self.assertNotIn("dropped worker result", str(result))
        self.assertNotIn("standalone parent text", str(result))
        self.assertIn("对端错误或中断", result["gaps"])

    def test_private_late_answer_never_attaches_to_public_followup(self):
        f = self.f
        self.start("【独立】private parent")
        self.receipt("ordinary question")
        self.assertEqual(f.pull()["turns"][0]["request"]["text"], "ordinary question")
        self.wake(self.worker, "private conclusion")
        self.assertEqual(f.pull()["status"], "empty")
        f.ag("question", "later")
        f.ag("reply", "public conclusion")
        for result in (f.pull(), f.cli("recover", "peer", actor=f.c), f.cli("recover", "local", actor=f.a)):
            self.assertNotIn("private", str(result))
            self.assertIn("public conclusion", str(result))

    def test_pre_bind_child_cannot_cross_the_future_only_boundary(self):
        f = self.f
        self.start("before")
        self.receipt("new boundary")
        f.cli("bind", "--restart", "--future-only", actor=f.a)
        self.receipt("ordinary after")
        self.wake(self.worker, "not approved")
        row, = f.pull()["turns"]
        self.assertEqual(row["request"]["text"], "ordinary after")
        self.assertNotIn("not approved", str(row))
        self.assertNotIn("not approved", str(f.cli("recover", "peer", actor=f.c)))

    def test_rebinding_after_delayed_first_answer_uses_latest_question_as_gate(self):
        f = self.f
        self.start("pre-bind", announce=False)
        self.receipt("second before bind")
        self.wake(self.worker, "first visible reply after second question")
        f.cli("bind", "--restart", "--future-only", actor=f.a)
        self.assertEqual(f.pull()["status"], "empty")
        f.ag("question", "after bind")
        f.ag("reply", "only this")
        row, = f.pull()["turns"]
        self.assertEqual(row["answers"], [{"text": "only this"}])

    def test_separate_returns_pin_in_completion_order(self):
        f = self.f
        self.start("older")
        self.receipt("newer")
        self.wake(self.worker, "final older")
        f.cli("bind", "--restart", "--backfill", "3", actor=f.a)
        first = f.pull("--turns", "1")
        self.assertEqual(first["turns"][0]["answers"], [{"text": "final older"}])
        self.assertTrue(first["turns"][0]["backfilled"])
        self.assertEqual(f.pull()["status"], "empty")
        old = f.pull("--fill")["turns"]
        self.assertEqual([r["request"]["text"] for r in old], ["older", "newer"])
        self.assertEqual(old[0]["refs"][0], first["turns"][0]["refs"][0])
        self.wake(self.worker, "outside pin")
        self.assertEqual(f.pull()["status"], "empty")
        self.assertNotIn("outside pin", str(f.cli("recover", "peer", actor=f.c)))

    def test_private_task_wake_cancel_or_error_permutations_never_drop_public_veto(self):
        # R7 P1-1 combinatorial matrix: independent task wake followed by cancel/abort/error
        # with/without interleaved question, extra private sibling, or early pull must never
        # clobber the unrelated public task's veto verdict or leak private content.
        for interrupt_kind in ("cancel_wait", "cancel_reply", "provider_error"):
            for interleaved_q in (False, True):
                for early_pull in (False, True):
                    with self.subTest(kind=interrupt_kind, interleaved_q=interleaved_q, early_pull=early_pull):
                        case = WaitReceipts()
                        case.setUp()
                        self.addCleanup(case.doCleanups)
                        f = case.f
                        priv1 = case.worker
                        priv2 = case.add_child()
                        pub = case.add_child()

                        case.start("【独立】私有试算", other=priv2, announce=False)
                        case.worker = pub
                        case.start("公开复核任务", announce=True)
                        f.ag("reply", "公开任务阶段进展")
                        if early_pull:
                            p0 = f.pull()
                            self.assertIn("公开任务阶段进展", str(p0))
                            self.assertNotIn("私有", str(p0))
                        if interleaved_q:
                            f.ag("question", "中间插问")
                            f.ag("reply", "中间回答")
                            if early_pull:
                                self.assertIn("中间回答", str(f.pull()))

                        # Independent task child wakes and then gets interrupted/errored
                        case.wake(priv1, "私密中间内容")
                        if interrupt_kind == "cancel_wait":
                            f.ag("reply", "", tool_calls=[{"name": "wait"}], status="CANCELED")
                        elif interrupt_kind == "cancel_reply":
                            f.ag("reply", "", status="CANCELED")
                        else:
                            f.ag("ERROR_MESSAGE", "private provider error")
                        # Second private child also wakes & cancels -> still isolated to private task
                        case.wake(priv2, "私密次要内容")
                        f.ag("reply", "", tool_calls=[{"name": "wait"}], status="CANCELED")

                        # Public child now returns with critical veto conclusion
                        case.wake(pub, "公开结论：复核不通过，停止发布")
                        f.ag("question", "后续普通问题")
                        f.ag("reply", "后续普通答复")

                        pulled = f.pull()
                        pulled_str = str(pulled)
                        self.assertIn("公开结论：复核不通过，停止发布", pulled_str)
                        self.assertNotIn("私密", pulled_str)
                        self.assertNotIn("私有试算", pulled_str)
                        # Confirming once must not duplicate
                        self.assertEqual(f.pull()["status"], "empty")
                        # Lookback must retain the public veto and never expose private content
                        rec = f.cli("recover", "peer", "--turns", "5", actor=f.c)
                        self.assertIn("公开结论：复核不通过，停止发布", str(rec))
                        self.assertNotIn("私密", str(rec))
                        self.assertNotIn("私有试算", str(rec))

    def test_sealed_public_answers_survive_late_unknown_restart_private_and_unverified_errors(self):
        # High-1 regressions: all 5 scenarios that previously poisoned completed public answers.
        # 1. Cancelled child wakes late after a completed public turn, followed by retry/cancel.
        c1 = WaitReceipts()
        c1.setUp()
        self.addCleanup(c1.doCleanups)
        c1.start("已取消任务", announce=False)
        c1.f.ag("reply", "", status="CANCELED")
        c1.f.ag("question", "后续公开问题A")
        c1.f.ag("reply", "公开答复A完成")
        c1.wake(c1.worker, "已取消子任务迟到唤醒")
        c1.f.ag("ERROR_MESSAGE", "provider retry after cancelled wake")
        out1 = c1.f.pull()
        self.assertIn("公开答复A完成", str(out1))
        self.assertIn("公开答复A完成", str(c1.f.cli("recover", "peer", "--turns", "5", actor=c1.f.c)))

        # 2. Pre-bind / unknown child wakes after completed public turn, followed by cancel.
        c2 = WaitReceipts()
        c2.setUp()
        self.addCleanup(c2.doCleanups)
        c2.f.ag("question", "公开问题B")
        c2.f.ag("reply", "公开答复B完成")
        c2.wake(str(uuid.uuid4()), "绑定前子任务迟到唤醒")
        c2.f.ag("reply", "", status="CANCELED")
        out2 = c2.f.pull()
        self.assertIn("公开答复B完成", str(out2))

        # 3. Completed public turn + restart notice + stray provider error.
        c3 = WaitReceipts()
        c3.setUp()
        self.addCleanup(c3.doCleanups)
        c3.f.ag("question", "公开问题C")
        c3.f.ag("reply", "公开答复C完成")
        c3.f.ag(
            "SYSTEM_MESSAGE",
            "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-21T00:00:00Z sender=system "
            "priority=MESSAGE_PRIORITY_LOW content=All your subagents and background tasks have been "
            "stopped due to server restart. If you want a subagent to continue working, it needs to "
            "be revived by sending it a new message. If resuming work, please check on status and "
            "restart as needed.\n</SYSTEM_MESSAGE>",
        )
        c3.f.ag("ERROR_MESSAGE", "stray error after restart")
        out3 = c3.f.pull()
        self.assertIn("公开答复C完成", str(out3))
        self.assertIn("公开答复C完成", str(c3.f.cli("recover", "peer", "--turns", "5", actor=c3.f.c)))

        # 4. Public T1 delivers stage-1 reply with pending child -> user enters 【独立】 T2 ->
        #    T1 child wakes during T2 and encounters provider error/cancel -> T1 stage-1 MUST survive!
        for err_kind in ("retry", "cancel"):
            with self.subTest(private_t2_err=err_kind):
                c4 = WaitReceipts()
                c4.setUp()
                self.addCleanup(c4.doCleanups)
                c4.start("公开主任务T1", announce=True)
                c4.f.ag("reply", "公开阶段1结论：禁止放行")
                c4.f.ag("question", "【独立】私有旁路T2")
                c4.f.ag("reply", "私有回复T2")
                c4.wake(c4.worker, "T1子任务在独立轮次唤醒")
                if err_kind == "retry":
                    c4.f.ag("ERROR_MESSAGE", "transient provider error")
                else:
                    c4.f.ag("reply", "", status="CANCELED")
                p4 = c4.f.pull()
                self.assertIn("公开阶段1结论：禁止放行", str(p4))
                self.assertNotIn("私有", str(p4))
                rec4 = c4.f.cli("recover", "peer", "--turns", "5", actor=c4.f.c)
                self.assertIn("公开阶段1结论：禁止放行", str(rec4))
                self.assertNotIn("私有", str(rec4))

        # 5. Public T1 with unverified child candidate delivers stage-1 -> public T2 completes ->
        #    unverified wake encounters immediate error -> BOTH T1 stage-1 and T2 survive in pull & recover!
        c5 = WaitReceipts()
        c5.setUp()
        self.addCleanup(c5.doCleanups)
        unver_id = str(uuid.uuid4())
        c5.f.ag("question", "公开任务UnverT1")
        c5.f.ag("reply", "", tool_calls=[{"name": "invoke_subagent"}])
        c5.f.ag("GENERIC", json.dumps({"conversationId": unver_id}), source="MODEL")
        c5.f.ag("reply", "T1阶段1已交付")
        c5.f.ag("question", "公开任务T2")
        c5.f.ag("reply", "T2完整答复")
        c5.f.ag("SYSTEM_MESSAGE", "<SYSTEM_MESSAGE>\n[Message] timestamp=now "
                f"sender={unver_id} priority=MESSAGE_PRIORITY_HIGH content=done\n</SYSTEM_MESSAGE>")
        c5.f.ag("ERROR_MESSAGE", "error right after unverified wake")
        p5 = c5.f.pull()
        self.assertIn("T1阶段1已交付", str(p5))
        self.assertIn("T2完整答复", str(p5))
        rec5 = c5.f.cli("recover", "peer", "--turns", "5", actor=c5.f.c)
        self.assertIn("T1阶段1已交付", str(rec5))
        self.assertIn("T2完整答复", str(rec5))
