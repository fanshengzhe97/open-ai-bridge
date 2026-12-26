"""Reproduce receiving while children run. No desktop access, no native mutation."""
import json
from concurrent.futures import ThreadPoolExecutor
import uuid
from unittest import TestCase
from unittest.mock import patch

from tests import test_bridge, test_handoff


class Waiting(TestCase):
    def setUp(self):
        self.h = h = test_handoff.HandoffTests()
        self.addCleanup(h.doCleanups)
        h.setUp()
        self.f = f = h.f
        f.link("--future-only")
        f.turn("from main", "EXPECTED")
        f.ag("question", "earlier work")
        f.ag("reply", "spawn", tool_calls=[dict(name="invoke_subagent")])
        f.ag("GENERIC", "launched", source="MODEL")
        self.set_parent("IDLE")
        self.child = str(uuid.uuid4())
        self.child_path = f.apath.parents[3] / self.child / ".system_generated/logs/transcript_full.jsonl"
        self.child_path.parent.mkdir(parents=True)
        steps = [("USER_INPUT", "USER_EXPLICIT", "#tb"), ("PLANNER_RESPONSE", "MODEL", "CHILD_PRIVATE")]
        for i, (kind, source, body) in enumerate(steps):
            test_bridge.append(self.child_path, dict(step_index=i, created_at=test_bridge.STAMP,
                                                    type=kind, source=source, status="DONE", content=body))
        test_bridge.sql(f.adb, "INSERT INTO conversation_summaries VALUES"
                        "(?,2,?,0,1,'outside-of-project','[]','CASCADE_RUN_STATUS_RUNNING',1,'child')",
                        (self.child, f.aid))
        test_bridge.sql(f.adb, "INSERT INTO conversation_parents VALUES(?,?)", (self.child, f.aid))

    def set_parent(self, status):
        test_bridge.sql(self.f.adb, "UPDATE conversation_summaries SET status=?,not_fully_idle=1 "
                        "WHERE conversation_id=?",
                        ("CASCADE_RUN_STATUS_" + status, self.f.aid))

    def call(self, event):
        return self.h.invoke(event, "antigravity")

    def fresh(self):
        self.f.ag("reply", "worker started")
        event = self.h.ag_input("#tb 查看对端")
        return event | dict(initialNumSteps=self.f.step)

    def test_idle_parent_live_child_regular_delivery(self):
        event = self.fresh()
        response = self.call(event)
        out = str(response)
        self.assertIn("EXPECTED", out)
        self.h.finish(event, response)
        self.assertNotIn("CHILD_PRIVATE", out)
        self.assertEqual(self.call(event), {})
        self.assertEqual(self.f.pull(actor=self.f.a)["status"], "empty")

    def test_running_parent_current_invocation_zero(self):
        self.set_parent("RUNNING")
        e = self.h.ag_input("【同步】查看对端")
        self.assertIn("EXPECTED", str(self.call(e)))
        self.assertEqual(self.call(e), {})

    def test_background_worker_contacts_and_repeats_do_not_consume(self):
        e = self.fresh()
        before = self.h.state.read_bytes()
        for diff in (dict(rootConversationId=self.child),
                     dict(lastUserInput="#tb", conversationId=self.child, transcriptPath=str(self.child_path)),
                     dict(lastUserInput="#tb", conversationId=self.child, rootConversationId=self.child,
                          transcriptPath=str(self.child_path)),
                     dict(transcriptPath=str(self.child_path)), dict(lastUserInput="ordinary input"),
                     dict(invocationNum=1, initialNumSteps=self.f.step-1),
                     dict(invocationNum=22), dict(hookEventName="Stop")):
            with self.subTest(keys=tuple(diff)):
                self.assertNotIn("EXPECTED", str(self.call(e | diff)))
                self.assertEqual(self.h.state.read_bytes(), before)
        self.assertIn("EXPECTED", str(self.call(e)))

    def plan(self, tool="exit_plan_mode"):
        self.f.ag("reply", "", tool_calls=[{"name":tool}])
        self.f.ag("GENERIC", "PRIVATE_RESULT", source="MODEL")
        self.f.ag("SYSTEM_MESSAGE", "mode updated")

    def test_busy_parent_can_cross_only_read_only_worker_queries_and_bookkeeping(self):
        f = self.f
        self.set_parent("RUNNING")
        e = self.h.ag_input("【同步】复核")
        tools = [dict(name="list_dir"), dict(name="update_steps", args={"steps":[]}),
                 dict(name="manage_subagents", args={"Action":"list"})]
        f.ag("reply", "", tool_calls=tools)
        for _ in tools:
            f.ag("GENERIC", "PRIVATE_RESULT", source="MODEL")
        f.ag("SYSTEM_MESSAGE", "SDK\n<SYSTEM_MESSAGE>\nContext notice\n"
             "[context-guard] 120k tokens /compact\n</SYSTEM_MESSAGE>", source="SYSTEM_SDK")
        event = e | dict(invocationNum=3, initialNumSteps=f.step)
        data = str(self.call(event))
        self.assertEqual(data.count("EXPECTED"), 1)
        for value in ("CHILD_PRIVATE", "PRIVATE_RESULT", "context-guard"):
            self.assertNotIn(value, data)
        f.turn("newer work", "NEWER")
        self.assertEqual(self.call(event), {})
        self.assertIn("NEWER", str(f.pull(actor=f.a)))

    def test_ambiguous_or_state_changing_intervening_operations_stop_late_preview(self):
        f = self.f
        self.set_parent("RUNNING")
        raw = self.h.state.read_bytes()
        for args in (None, {}, "list", {"Action":"kill"}, {"Action":"send"},
                     {"Action":"list", "other":"kill"}, {"action":"list"}, {"Action":[]},
                     {"Action":"wait"}, {"Action":"unknown"}):
            e = self.h.ag_input("#tb 核实")
            f.ag("reply", "", tool_calls=[dict(name="update_steps"),
                                          dict(name="manage_subagents", args=args)])
            for _ in range(2):
                f.ag("GENERIC", "PRIVATE_RESULT", source="MODEL")
            self.assertEqual(self.call(e | dict(invocationNum=2, initialNumSteps=f.step)), {})
        for header in ("[unknown] tokens /compact", "[context-guard] tokens /compact [Message]",
                       "[context-guard] tokens /compact sender=worker",
                       "[context-guard] tokens /compact [AI-BRIDGE-RECALL]",
                       "[context-guard] tokens /compact\nother instruction"):
            e = self.h.ag_input("#tb")
            f.ag("SYSTEM_MESSAGE", f"<SYSTEM_MESSAGE>\n{header}\n</SYSTEM_MESSAGE>", source="SYSTEM_SDK")
            self.assertEqual(self.call(e | dict(invocationNum=1, initialNumSteps=f.step)), {})
        self.assertEqual(raw, self.h.state.read_bytes())
        self.assertIn("EXPECTED", str(f.pull(actor=f.a)))

    def test_zero_invocation_delayed_input_checks_the_parent_again_before_commit(self):
        from scripts import handoff
        self.set_parent("RUNNING")
        e = self.h.ag_input("#tb 查看")
        self.plan("list_dir")
        e["initialNumSteps"] = self.f.step
        before = self.h.state.read_bytes()
        actual = handoff.payload
        def advance(*args, **kwargs):
            output = actual(*args, **kwargs)
            self.f.ag("question", "another request")
            return output
        sent = []
        with patch.object(handoff, "payload", side_effect=advance) as render:
            handoff.deliver("antigravity", e, e["lastUserInput"], sent.append)
            self.assertEqual(render.call_count, 1)
        self.assertFalse(sent)
        self.assertEqual(before, self.h.state.read_bytes())

    def test_new_tools_still_require_contiguous_bounded_complete_steps(self):
        f = self.f
        self.set_parent("RUNNING")
        before = self.h.state.read_bytes()
        for case in ("unmatched", "running", "failed", "gap", "extra", "shell", "limit"):
            with self.subTest(case=case):
                e = self.h.ag_input("#tb 复核")
                calls = [{"name":"update_steps"}, {"name":"list_dir"}]
                if case == "shell":
                    calls[0] = {"name":"run_command"}
                f.ag("reply", "", tool_calls=calls)
                f.ag("GENERIC", "private", source="MODEL")
                if case != "unmatched":
                    mods = {"running":{"status":"RUNNING"}, "failed":{"error":"failure"},
                            "gap":{"step":f.step+1}}.get(case, {})
                    f.ag("GENERIC", "private", source="MODEL", **mods)
                if case == "extra":
                    f.ag("GENERIC", "extra", source="MODEL")
                if case == "limit":
                    for _ in range(9):
                        f.ag("SYSTEM_MESSAGE", "notice")
                self.assertEqual(self.call(e | dict(invocationNum=1, initialNumSteps=f.step)), {})
                self.assertEqual(before, self.h.state.read_bytes())

    def test_later_invocation_for_current_user_delivers_once_in_a_race(self):
        e = self.fresh()
        self.set_parent("RUNNING")
        self.assertEqual(self.call(e | dict(lastUserInput="older question")), {})
        with ThreadPoolExecutor(3) as pool:
            calls = list(pool.map(self.call, [e | dict(invocationNum=i) for i in (0, 1, 2)]))
        self.assertEqual(calls.count({}), 2)
        self.assertEqual(str(calls).count("EXPECTED"), 1)
        self.f.turn("later", "KEEP_NEXT")
        self.plan()
        retry = e | dict(invocationNum=3, initialNumSteps=self.f.step)
        self.assertEqual(self.call(retry), {})
        self.assertIn("KEEP_NEXT", str(self.f.pull(actor=self.f.a)))

    def test_queued_or_immediate_user_after_native_mode_change(self):
        f = self.f
        self.set_parent("RUNNING")
        for queued in (True, False):
            e = self.h.ag_input("#tb review" if queued else "【同步】核对")
            if queued:
                f.ag("SYSTEM_MESSAGE", "review pending")
                self.plan("enter_plan_mode")
                self.plan("read_file")
            self.plan()
            late = e | dict(invocationNum=4, initialNumSteps=f.step)
            before = self.h.state.read_bytes()
            for diff in (dict(lastUserInput="#tb"), dict(initialNumSteps=f.step+1),
                         dict(initialNumSteps=False), dict(rootConversationId=None),
                         dict(transcriptPath=str(self.child_path))):
                self.assertEqual(self.call(late | diff), {})
                self.assertEqual(self.h.state.read_bytes(), before)
            response = self.call(late)
            output = str(response)
            self.assertEqual(output.count("EXPECTED"), 1)
            self.assertNotIn("PRIVATE_RESULT", output)
            self.assertNotIn("CHILD_PRIVATE", output)
            self.assertEqual(self.call(late), {})
            self.h.finish(late, response, answer="done")
            f.turn("fresh", "EXPECTED")

    def test_busy_read_only_lookback_and_replay_do_not_consume_incremental_work(self):
        f = self.f
        self.set_parent("RUNNING")
        self.assertIn("EXPECTED", str(self.call(self.h.ag_input("#tb"))))
        f.ag("reply", "received")
        f.turn("fresh", "UNREAD")
        before = self.h.resolved()
        for command, expected, absent in (("【同步】最近1轮", "UNREAD", "EXPECTED"),
                                          ("#tb 重读", "EXPECTED", "UNREAD")):
            event = self.h.ag_input(command)
            self.plan("read_file")
            late = event | dict(invocationNum=2, initialNumSteps=f.step)
            self.assertEqual(self.call(late | dict(rootConversationId=self.child)), {})
            self.assertEqual(self.call(late | dict(lastUserInput="#tb")), {})
            out = str(self.call(late))
            self.assertIn(expected, out)
            self.assertNotIn(absent, out)
            self.assertNotIn("PRIVATE_RESULT", out)
            self.assertFalse(self.call(late))
            after = self.h.resolved()
            self.assertEqual(after.get("read"), before.get("read"))
            f.ag("reply", "receipt")
        self.assertIn("UNREAD", str(self.call(self.h.ag_input("#tb"))))
        f.ag("reply", "confirmed")
        self.assertEqual(f.pull(actor=f.a)["status"], "empty")

    def test_sync_interrupts_a_verified_read_only_batch_before_its_results_finish(self):
        f = self.f
        self.set_parent("RUNNING")
        before = self.h.state.read_bytes()
        listing = dict(name="manage_subagents", args={"Action": "list"})
        for case in ("shell", "send", "unknown", "incomplete", "new_request", "new_worker",
                     "pending", "delivery", "extra", "ok"):
            with self.subTest(case=case):
                other = {"shell": dict(name="run_command"),
                         "send": dict(name="manage_subagents", args={"Action": "send"}),
                         "unknown": dict(name="unknown")}.get(case, dict(name="update_focus"))
                f.ag("reply", "", tool_calls=[other, listing])
                if case != "incomplete":
                    f.ag("GENERIC", "PRIOR_RESULT", source="MODEL")
                event = self.h.ag_input("#tb 看下对端")
                if case == "new_request":
                    f.ag("question", "other question")
                if case == "new_worker":
                    f.ag("SYSTEM_MESSAGE", "[Message] sender=child")
                if case == "delivery":
                    f.ag("question", "[AI-BRIDGE-RECALL] another", source="SYSTEM_SDK")
                if case == "extra":
                    f.ag("GENERIC", "extra", source="MODEL")
                f.ag("GENERIC", "OTHER_RESULT", source="MODEL", status="RUNNING" if case == "pending" else "DONE")
                event.update(initialNumSteps=f.step, invocationNum=2)
                out = self.call(event)
                if case != "ok":
                    self.assertFalse(out)
                    self.assertEqual(before, self.h.state.read_bytes())
                    continue
                self.assertIn("EXPECTED", str(out))
                self.assertNotIn("RESULT", str(out))
                f.turn("later", "KEEP")
                self.assertFalse(self.call(event))
                self.assertIn("KEEP", str(f.pull(actor=f.a)))

    def test_later_invocation_does_not_cross_new_activity(self):
        f = self.f
        before = self.h.state.read_bytes()
        for command in ("#tb 补读", "#tb 补读全部", "【恢复】本端", "【独立】private"):
            e = self.h.ag_input(command)
            self.plan()
            self.assertEqual(self.call(e | dict(invocationNum=2, initialNumSteps=f.step)), {})
        for event in (lambda: self.plan("run_command"), lambda: self.plan("other"),
                      lambda: f.ag("reply", "ack"), lambda: f.ag("question", "ordinary"),
                      lambda: f.ag("SYSTEM_MESSAGE", test_bridge.AG_DELIVERY),
                      lambda: f.ag("SYSTEM_MESSAGE", "[Message] sender=child"),
                      lambda: f.ag("question", "#tb", source="SYSTEM_SDK"),
                      lambda: f.ag("CHECKPOINT"), lambda: f.ag("ERROR_MESSAGE"),
                      lambda: f.ag("GENERIC", "no matching tool", source="MODEL"),
                      lambda: f.ag("SYSTEM_MESSAGE", "x" * 66000),
                      lambda: f.ag("SYSTEM_MESSAGE", "gap", step=f.step+1)):
            e = self.h.ag_input("#tb")
            event()
            self.assertEqual(self.call(e | dict(invocationNum=1, initialNumSteps=f.step)), {})
            self.assertEqual(before, self.h.state.read_bytes())
        self.assertIn("EXPECTED", str(f.pull(actor=f.a)))

    def test_parent_advancing_during_late_preview_prevents_output_and_commit(self):
        from scripts import handoff
        f = self.f
        event = self.fresh() | dict(invocationNum=2)
        original = handoff.payload
        def advance(*args, **kwargs):
            result = original(*args, **kwargs)
            f.ag("question", "a different request")
            return result
        before = self.h.state.read_bytes()
        emitted = []
        with patch.object(handoff, "payload", side_effect=advance) as render:
            handoff.deliver("antigravity", event, event["lastUserInput"], emitted.append)
            self.assertEqual(render.call_count, 1)
        self.assertEqual(emitted, [])
        self.assertEqual(self.h.state.read_bytes(), before)
        self.assertIn("EXPECTED", str(f.pull(actor=f.a)))

    def test_replaced_binding_origin_blocks_a_late_callback(self):
        f = self.f
        e = self.fresh() | dict(invocationNum=1)
        before = self.h.state.read_bytes()
        f.apath.write_bytes(f.apath.read_bytes().replace(b"old ag", b"edited"))
        self.assertEqual(self.call(e), {})
        self.assertEqual(self.h.state.read_bytes(), before)

    def test_no_current_pre_fresh_manual_retry_consumes_once(self):
        self.set_parent("RUNNING")
        before = self.h.state.read_bytes()
        e = self.h.ag_input("#tb 新信息")
        for diff in (dict(lastUserInput="earlier work"), dict(invocationNum=2), dict(lastUserInput="#tb 核对"),
                     dict(hookEventName="PostInvocation")):
            self.assertEqual(self.call(e | diff), {})
        self.f.ag("reply", "missed")
        self.assertEqual(self.call(e), {})
        self.assertEqual(before, self.h.state.read_bytes())
        e2 = self.h.ag_input("#tb")
        self.assertIn("EXPECTED", str(self.call(e2)))
        self.assertEqual(self.call(e2), {})

    def test_missed_pre_uses_existing_resume_once_without_consuming_the_next_update(self):
        f = self.f
        self.set_parent("RUNNING")
        before = self.h.state.read_bytes()
        e = self.h.ag_input("【同步】核实进度")
        # Some desktop versions report the previous input during a wait.
        self.assertEqual(self.call(e | dict(lastUserInput="earlier work")), {})
        self.assertEqual(self.call(e | dict(invocationNum=2)), {})
        self.assertEqual(self.h.state.read_bytes(), before)
        f.ag("reply", "", tool_calls=[dict(name="run_command")])
        fallback = f.cli("resume", actor=f.a)
        self.assertEqual(fallback["turns"][0]["answers"], [{"text": "EXPECTED"}])
        f.ag("GENERIC", json.dumps(fallback), source="MODEL")
        self.assertEqual(self.call(e), {})
        f.ag("reply", "peer evidence checked")
        f.turn("follow-up", "AFTER")
        self.assertEqual(self.call(e), {})
        output = str(self.call(self.h.ag_input("#tb")))
        self.assertIn("AFTER", output)
        self.assertNotIn("EXPECTED", output)
        f.ag("reply", "received")
        self.assertEqual(f.pull(actor=f.a)["status"], "empty")

    def test_only_visible_parent_output_reaches_other_end(self):
        f = self.f
        f.ag("reply", "worker started")
        a = f.pull()
        self.assertIn("worker started", str(a))
        self.assertNotIn("CHILD_PRIVATE", str(a))
        self.assertEqual(f.pull()["status"], "empty")
        f.ag("SYSTEM_MESSAGE", "background notification")
        f.ag("reply", "final by parent")
        a = f.pull()
        self.assertIn("final by parent", str(a))
        self.assertTrue(a["turns"][0]["continuation"])
        self.assertNotIn("CHILD_PRIVATE", str(a))
        self.assertNotIn("worker started", str(a))
        self.assertEqual(f.pull()["status"], "empty")

    def test_unknown_optional_fields_and_metadata_do_not_change_delivery(self):
        f = self.f
        e = self.fresh()
        test_bridge.sql(f.adb, "ALTER TABLE conversation_summaries ADD COLUMN new_field")
        test_bridge.sql(f.adb, "UPDATE conversation_summaries SET status='future',not_fully_idle=NULL")
        self.assertIn("EXPECTED", str(self.call(e | dict(newEventProperty={"x": True}))))
        self.assertEqual(self.call(e), {})

    def test_stale_preceding_explicit_command_must_not_consume(self):
        e = self.fresh()
        self.assertIn("EXPECTED", str(self.call(e)))
        f = self.f
        f.ag("reply", "already reviewed")
        f.turn("second update", "NEXT")
        self.h.ag_input("new ordinary work")
        before = self.h.state.read_bytes()
        self.assertEqual(self.call(e), {})
        self.assertEqual(self.h.state.read_bytes(), before)
        self.assertIn("NEXT", str(self.call(self.h.ag_input("#tb"))))

    def test_sdk_notification_and_child_wake_cannot_submit_sync(self):
        f = self.f
        e = self.fresh()
        before = self.h.state.read_bytes()
        for k in ("SYSTEM_SDK", "UNKNOWN_SDK"):
            f.ag("question", e["lastUserInput"], source=k)
            self.assertNotIn("EXPECTED", str(self.call(e)))
        f.ag("SYSTEM_MESSAGE", "notification #tb")
        self.assertNotIn("EXPECTED", str(self.call(e)))
        self.assertEqual(self.h.state.read_bytes(), before)

    def test_only_sealed_standalone_wait_can_receive_a_late_callback(self):
        self.set_parent("RUNNING")
        f = self.f
        for calls, status in (([{"name":"wait", "args":{"Action":"other"}}], "DONE"),
                              ([{"name":"wait"}, {"name":"read_file"}], "DONE"),
                              ([{"name":"wait"}], "RUNNING"),
                              ([{"name":"wait"}], "CANCELED"),
                              ([{"name":"wait", "args":{}}], "DONE")):
            with self.subTest(calls=calls, status=status):
                before = self.h.state.read_bytes()
                e = self.h.ag_input("#tb 进展如何")
                f.ag("reply", "", tool_calls=calls, status=status)
                for _ in calls:
                    f.ag("GENERIC", "PRIVATE_RESULT", source="MODEL")
                e.update(initialNumSteps=f.step, invocationNum=1)
                out = self.call(e)
                if calls != [{"name":"wait", "args":{}}]:
                    self.assertFalse(out)
                    self.assertEqual(before, self.h.state.read_bytes())
                    continue
                self.assertIn("EXPECTED", str(out))
                self.assertNotIn("PRIVATE_RESULT", str(out))
                self.assertFalse(self.call(e))
                self.h.finish(e, out)
                self.assertEqual(f.pull(actor=f.a)["status"], "empty")

    def test_late_after_several_waits_and_one_large_read_never_copies_a_result(self):
        f = self.f
        e = self.h.ag_input("【同步】最新进展")
        for _ in range(7):
            f.ag("reply", "", tool_calls=[dict(name="wait")])
            f.ag("GENERIC", "NO_OUTPUT", source="MODEL")
        f.ag("reply", "", tool_calls=[dict(name="read_file")])
        f.ag("GENERIC", "NO_OUTPUT" * 15000, source="MODEL")
        e.update(initialNumSteps=f.step, invocationNum=9)
        out = self.call(e)
        self.assertIn("EXPECTED", str(out))
        self.assertNotIn("NO_OUTPUT", str(out))
        self.h.finish(e, out)
        self.assertFalse(self.call(e))
        self.assertEqual(f.pull(actor=f.a)["status"], "empty")

    def test_fallback_finds_request_before_large_last_line_in_old_log(self):
        import os
        f = self.f
        self.set_parent("RUNNING")
        f.ag("GENERIC", "OLD_PRIVATE" * 110000, source="MODEL")
        self.h.ag_input("【同步】检查进度")
        f.ag("reply", "", tool_calls=[dict(name="read_file")])
        f.ag("GENERIC", "LARGE_RESULT" * 9300, source="MODEL")
        with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=f.aid):
            result = f.cli("resume")
        self.assertIn("receipt", result)
        self.assertIn("EXPECTED", str(result))
        self.assertNotIn("PRIVATE", str(result))
        self.assertNotIn("LARGE_RESULT", str(result))

    def test_compact_then_separate_sync_during_wait_and_delayed_checkpoint(self):
        from tests.test_lifecycle import CP
        self.set_parent("RUNNING")
        for i, prompt in enumerate(("【同步】", "【同步】看下结论", "#tb")):
            command = self.h.ag_input("/compact 【同步】")
            self.assertFalse(self.call(command))
            self.f.ag("CHECKPOINT", CP)
            event = self.h.ag_input(prompt)
            if i:
                self.f.ag("CHECKPOINT", CP)
                self.f.ag("reply", "", tool_calls=[dict(name="wait")])
                self.f.ag("GENERIC", "PRIVATE_RESULT", source="MODEL")
            event.update(invocationNum=i, initialNumSteps=self.f.step)
            out = self.call(event)
            self.assertIn("EXPECTED", str(out))
            self.assertNotIn("NEVER_SHARE", str(out))
            self.assertFalse(self.call(event))
            self.h.finish(event, out)
            self.assertEqual(self.f.pull(actor=self.f.a)["status"], "empty")
            self.f.turn("next", "EXPECTED")

    def test_waiting_fallback_can_verify_an_interposed_worker_on_parent_only(self):
        import os
        from tests.test_wait_receipts import WaitReceipts
        w = WaitReceipts()
        w.f = self.f
        w.worker = w.add_child()
        w.start("parent")
        e = self.h.ag_input("【同步】核对一下")
        self.f.ag("SYSTEM_MESSAGE", "Client.\n<SYSTEM_MESSAGE>\n[Message] timestamp=now "
                  f"sender={w.worker} priority=MESSAGE_PRIORITY_HIGH content=NO_OUTPUT\n</SYSTEM_MESSAGE>")
        self.f.ag("reply", "", tool_calls=[dict(name="run_command")])
        with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=self.f.aid):
            result = self.f.cli("resume")
        self.assertIn("receipt", result)
        self.assertIn("EXPECTED", str(result))
        self.assertNotIn("NO_OUTPUT", str(result))
        self.assertFalse(self.call(e | dict(invocationNum=2, initialNumSteps=self.f.step)))
        self.f.ag("reply", "done\n\n[同步-" + result["receipt"] + "]: #")
        self.assertEqual(self.f.pull(actor=self.f.a)["status"], "empty")

    def test_late_delivery_around_a_bound_worker_return(self):
        from tests.test_wait_receipts import WaitReceipts
        f = self.f
        w = WaitReceipts()
        w.f = f
        for case in ("wrong", "unlaunched", "private", "interrupted", "normal", "bare"):
            with self.subTest(case=case):
                w.worker = w.add_child()
                w.start("【独立】NO_OUTPUT" if case == "private" else "long parent")
                e = self.h.ag_input("#tb" if case == "bare" else "【同步】看一眼结果")
                sender = w.add_child() if case == "unlaunched" else w.worker
                if case == "wrong":
                    sender = str(uuid.uuid4())
                if case == "interrupted":
                    f.ag("reply", "", status="CANCELED")
                f.ag("SYSTEM_MESSAGE", "Client.\n<SYSTEM_MESSAGE>\n[Message] timestamp=now "
                     f"sender={sender} priority=MESSAGE_PRIORITY_HIGH content=NO_OUTPUT\n</SYSTEM_MESSAGE>")
                e.update(initialNumSteps=f.step, invocationNum=2)
                out = self.call(e)
                if case not in ("normal", "bare"):
                    self.assertFalse(out)
                    f.ag("reply", "unrelated")
                    continue
                self.assertIn("EXPECTED", str(out))
                self.assertNotIn("NO_OUTPUT", str(out))
                self.assertFalse(self.call(e))
                self.h.finish(e, out, answer="final parent")
                self.assertEqual(f.pull(actor=f.a)["status"], "empty")
                f.turn("next", "EXPECTED")

    def test_live_fallback_when_waiting_requires_a_completed_parent_reply(self):
        import os
        self.set_parent("RUNNING")
        f = self.f
        for complete in (False, True):
            e = self.h.ag_input("【同步】核实进度")
            self.assertFalse(self.call(e | dict(lastUserInput="earlier work")))
            f.ag("reply", "", tool_calls=[dict(name="run_command")])
            with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=f.aid):
                result = f.cli("resume")
            self.assertIn("EXPECTED", str(result))
            self.assertNotIn("CHILD_PRIVATE", str(result))
            f.ag("GENERIC", json.dumps(result), source="MODEL")
            self.assertFalse(self.call(e | dict(initialNumSteps=f.step, invocationNum=2)))
            if complete:
                f.ag("reply", "checked\n<!--tb:" + result["receipt"] + "-->")
            else:
                f.ag("reply", "stopped", status="CANCELED")
        f.turn("next", "AFTER")
        out = self.call(self.h.ag_input("#tb"))
        self.assertNotIn("EXPECTED", str(out))
        self.assertIn("AFTER", str(out))
