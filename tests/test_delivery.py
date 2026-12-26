"""Reconcile staged previews with the native reply, never with the next user's prompt."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import subprocess
import sys
from unittest import TestCase
from unittest.mock import patch

from tests import test_bridge, test_handoff
from tests.test_automatic import decoded, questions


def marker(raw):
    text = (raw["hookSpecificOutput"]["additionalContext"] if "hookSpecificOutput" in raw
            else raw["injectSteps"][0]["userMessage"])
    return re.search(r"\[同步-[0-9a-f]{8}\]: #", text)[0]


class Delivery(TestCase):
    def setUp(self):
        self.h = h = test_handoff.HandoffTests()
        self.addCleanup(h.doCleanups)
        h.setUp()
        self.f = h.f
        self.f.link("--future-only")

    def data(self, receiver, q="first", a="complete"):
        if receiver == "codex":
            self.f.ag("question", q)
            self.f.ag("reply", a)
        else:
            self.f.turn(q, a)

    def state(self):
        return json.loads(self.h.state.read_bytes())

    def submit(self, receiver, prompt="#tb 评审新增意见"):
        event = (self.h.cx_event(prompt, log=True) if receiver == "codex" else self.h.ag_input(prompt))
        out = self.h.invoke(event, receiver)
        self.assertNotIn("read_only", str(out))
        return event, out

    def next(self, receiver, prompt="#tb"):
        return decoded(self.h.chat(prompt, receiver))

    def test_large_first_sync_requires_its_own_receipt_even_after_a_complete_answer(self):
        # A model can use every row and still omit the confirmation. An
        # initial handoff and a retry are both eligible for confirmation.
        table = "\n".join(f"{i:02d} " + "原文" * 26 for i in range(1, 81))
        self.data("codex", "table", table)
        previous = None
        for confirm in (False, True):
            event, packet = self.submit("codex", "【同步】报首、中、末行")
            preview = packet["hookSpecificOutput"]["additionalContext"]
            header = preview.splitlines()[0]
            self.assertIn("首次", header)
            self.assertIn("保留进度", header)
            self.assertTrue(header.endswith(marker(packet)))
            self.assertLessEqual(len(preview.encode()), 16384)
            body = decoded(packet)
            self.assertEqual(body["mode"], "initial")
            self.assertEqual(body["turns"][-1]["answers"][-1]["text"], table)
            if previous:
                self.assertEqual(body["turns"], previous)
            previous = body["turns"]
            self.h.finish(event, packet, logged=True, confirm=confirm, answer="01, 40, 80")
        self.assertEqual(self.next("codex")["status"], "empty")

    def simultaneous(self, prompt):
        h = self.h
        events = {"codex": h.cx_event(prompt, log=True),
                  "antigravity": h.ag_input(prompt) | {"initialNumSteps": self.f.step}}
        with ThreadPoolExecutor(2) as pool:
            submitted = {side: pool.submit(h.invoke, event, side) for side, event in events.items()}
            packets = {side: future.result() for side, future in submitted.items()}
        return events, packets

    def test_simultaneous_plain_sync_has_two_receipts_and_no_echo(self):
        self.data("codex", "A", "from A")
        self.data("antigravity", "C", "from C")
        events, packets = self.simultaneous("【同步】")
        self.assertEqual(set(self.state()["offers"]), set(events))
        self.assertFalse(self.state()["read"])
        for side, question in (("antigravity", "C"), ("codex", "A")):
            self.assertEqual(questions(decoded(packets[side])), [question])
            self.h.finish(events[side], packets[side], logged=True, answer="sync receipt")
        events, packets = self.simultaneous("【同步】")
        for side in events:
            self.assertEqual(decoded(packets[side])["status"], "empty")
            self.assertNotIn("sync receipt", str(packets[side]))
        self.assertEqual(set(self.state()["read"]), set(events))

    def test_option_only_rebind_preserves_both_completed_receipts(self):
        f = self.f
        for actor in (f.a, f.c):
            f.cli("bind", "--history", "--workers", actor=actor)
        for actor, flag in ((f.a, "--no-workers"), (f.c, "--no-history")):
            with self.subTest(flag=flag):
                self.data("codex", "A" + flag)
                self.data("antigravity", "C" + flag)
                events, packets = self.simultaneous("【同步】")
                for side in events:
                    self.h.finish(events[side], packets[side], logged=True)
                offers = self.state()["offers"]
                self.assertEqual(len(offers), 2)
                self.assertFalse(f.cli("bind", flag, actor=actor)["unchanged"])
                other = "codex" if actor == f.a else "antigravity"
                self.assertEqual(self.state()["offers"], {other: offers[other]})
                for side, prefix in (("codex", "A"), ("antigravity", "C")):
                    last = self.next(side, "#tb 重读")
                    self.assertEqual(last["status"], "ok")
                    self.assertEqual(questions(last), [prefix + flag])
                    self.data(side, "new" + flag)
                    self.assertEqual(questions(self.next(side)), ["new" + flag])

    def test_rebind_during_a_reply_keeps_the_turn_and_settles_on_completion(self):
        f = self.f
        self.data("codex")
        e, out = self.submit("codex")
        f.cli("bind", "--history", actor=f.c)
        self.assertFalse(self.state()["read"])
        self.h.finish(e, out, logged=True)
        last = self.next("codex", "#tb 重读")
        self.assertEqual(last["status"], "ok")
        self.assertEqual(questions(last), ["first"])
        self.assertEqual(self.next("codex")["status"], "empty")

    def test_option_change_cannot_confirm_an_interrupted_review(self):
        self.data("codex")
        e, _ = self.submit("codex")
        self.f.cx("event_msg", type="turn_aborted", turn_id=e["turn_id"])
        self.f.cli("bind", "--history", actor=self.f.a)
        self.assertFalse(self.h.resolved()["read"])
        self.assertEqual(questions(self.next("codex")), ["first"])
        self.assertEqual(self.next("codex")["status"], "empty")

    def test_option_switch_never_reseals_a_corrupt_pending_cursor(self):
        f = self.f
        self.data("codex")
        self.next("codex")
        state = self.state()
        state["offers"]["codex"]["cursor"]["answer"] = ["broken"]
        self.h.state.write_text(json.dumps(state))
        f.cli("bind", "--history", actor=f.c)
        self.assertFalse(self.state()["read"])
        self.assertEqual(questions(self.next("codex")), ["first"])

    def test_simultaneous_reviews_forward_both_completed_replies_once(self):
        self.data("codex", "A", "from A")
        self.data("antigravity", "C", "from C")
        events, packets = self.simultaneous("【同步】核对证据")
        for side, other in (("codex", "A"), ("antigravity", "C")):
            self.assertEqual(questions(decoded(packets[side])), [other])
            self.h.finish(events[side], packets[side], logged=True, answer=side + " review")
        events, packets = self.simultaneous("#tb")
        for side, other in (("antigravity", "codex"), ("codex", "antigravity")):
            item = decoded(packets[side])
            self.assertEqual(item["from"], other)
            self.assertEqual(questions(item), ["【同步】核对证据"])
            self.assertEqual(item["turns"][0]["answers"], [{"text": other + " review"}])
            self.h.finish(events[side], packets[side], logged=True)
        for side in events:
            self.assertEqual(self.next(side)["status"], "empty")

    def test_simultaneous_review_only_resends_the_interrupted_direction(self):
        self.data("codex", "A", "from A")
        self.data("antigravity", "C", "from C")
        prompt = "【同步】请复核"
        events, packets = self.simultaneous(prompt)
        self.assertEqual(questions(decoded(packets["codex"])), ["A"])
        self.assertEqual(questions(decoded(packets["antigravity"])), ["C"])
        self.f.cx("event_msg", type="turn_aborted", turn_id=events["codex"]["turn_id"])
        self.h.finish(events["antigravity"], packets["antigravity"], logged=True, answer="checked")
        events, packets = self.simultaneous("【同步】")
        self.assertFalse(decoded(packets["antigravity"]).get("turns"))
        retry = decoded(packets["codex"])
        self.assertEqual(questions(retry), ["A", prompt])
        self.assertEqual(retry["turns"][-1]["answers"], [{"text": "checked"}])
        for side in events:
            self.h.finish(events[side], packets[side], logged=True)
        self.assertFalse(self.next("codex").get("turns"))
        self.assertFalse(self.next("antigravity").get("turns"))

    def test_stop_after_a_final_block_without_task_complete_does_not_skip(self):
        self.data("codex")
        event, out = self.submit("codex")
        self.f.message("assistant", "stage\n" + marker(out), "final_answer", event["turn_id"])
        self.assertFalse(self.h.resolved()["read"])
        self.f.cx("event_msg", type="turn_aborted", turn_id=event["turn_id"])
        self.data("codex", "next")
        self.assertEqual(questions(self.next("codex")), ["first", "next"])
        self.assertEqual(self.next("codex")["status"], "empty")

    def test_wrong_receipt_or_other_user_cannot_advance(self):
        self.data("codex")
        event, out = self.submit("codex")
        old = marker(out)
        self.h.finish(event, {}, logged=True, answer="not received")
        self.f.turn("different question", "wrong turn\n" + old)
        event, new = self.submit("codex")
        self.assertNotEqual(old, marker(new))
        self.h.finish(event, {}, logged=True, answer="wrong receipt\n" + old)
        self.assertEqual(questions(self.next("codex")), ["first"])

    def test_no_answer_or_tool_output_cannot_advance(self):
        self.data("antigravity")
        _, out = self.submit("antigravity")
        self.f.ag("reply", "PLAN\n" + marker(out), tool_calls=[{"name":"read_file"}])
        self.f.ag("GENERIC", "output\n" + marker(out), source="MODEL")
        self.f.ag("ERROR_MESSAGE", status="ERROR")
        self.f.ag("question", "unrelated")
        self.f.ag("reply", "late reply\n" + marker(out))
        self.assertFalse(self.h.resolved()["read"])
        self.assertEqual(questions(self.next("antigravity")), ["first"])

    def test_retry_with_same_native_request_and_new_final_succeeds(self):
        self.data("antigravity")
        ev, out = self.submit("antigravity")
        self.f.ag("ERROR_MESSAGE")
        self.f.ag("reply", "", tool_calls=[{"name":"read_file"}])
        self.h.finish(ev, out)
        self.assertEqual(self.next("antigravity")["status"], "empty")

    def test_read_only_queries_leave_pending_preview_untouched(self):
        self.data("codex")
        e, out = self.submit("codex", "#tb 当时怎么决定的")
        before = self.state()
        self.assertNotIn("当时怎么决定的", str(before))
        self.assertNotIn("first", str(before))
        self.assertNotIn("complete", str(before))
        self.assertFalse(before["read"])
        self.assertEqual(questions(self.f.cli("recover", "peer", actor=self.f.c)), ["first"])
        self.assertEqual(before, self.state())
        self.h.finish(e, out, logged=True, confirm=False)
        self.assertFalse(self.h.resolved()["read"])
        self.assertEqual(questions(self.next("codex")), ["first"])
        self.assertEqual(self.next("codex")["status"], "empty")

    def test_successful_free_text_sync_is_preserved_without_receipt_in_reverse(self):
        self.data("codex")
        c = self.h.chat("#tb 最新意见", "codex", answer="review from C")
        a = self.h.chat("【同步】有何问题", "antigravity", answer="review from A")
        self.assertNotIn(marker(c), str(a))
        self.assertEqual(questions(decoded(a)), ["#tb 最新意见"])
        self.assertEqual(decoded(a)["turns"][0]["answers"][0]["text"], "review from C")
        again = self.next("codex")
        self.assertEqual(questions(again), ["【同步】有何问题"])
        self.assertEqual(again["turns"][0]["answers"][0]["text"], "review from A")
        self.assertNotIn("<!--tb:", str(again))
        self.assertNotIn("[同步-", str(again))
        self.assertEqual(self.next("antigravity")["status"], "empty")
        self.assertEqual(self.next("codex")["status"], "empty")

    def test_corrupt_candidate_holds_instead_of_overwriting_read(self):
        self.data("codex")
        self.h.chat("#tb 查看新增")
        state = self.state()
        state["offers"]["codex"]["cursor"]["answer"] = ["broken"]
        self.h.state.write_text(json.dumps(state))
        self.assertEqual(questions(self.next("codex")), ["first"])
        self.assertEqual(self.next("codex")["status"], "empty")

    def test_cancel_after_same_turn_steering_releases_both_increments(self):
        self.data("codex")
        e, _ = self.submit("codex", "#tb")
        self.data("codex", "second")
        self.f.message("user", "#tb", tid=e["turn_id"])
        self.assertEqual(questions(decoded(self.h.invoke(e))), ["second"])
        self.assertFalse(self.state()["read"])
        self.f.cx("event_msg", type="turn_aborted", turn_id=e["turn_id"])
        self.assertEqual(questions(self.next("codex")), ["first", "second"])

    def test_pending_hook_and_fallback_use_one_delivery(self):
        self.data("antigravity")
        _, out = self.submit("antigravity")
        self.f.ag("reply", "", tool_calls=[dict(name="run_command")])
        with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=self.f.aid):
            self.assertEqual(self.f.cli("resume")["status"], "delivered")
        self.f.ag("reply", "done\n" + marker(out))
        self.assertEqual(self.next("antigravity")["status"], "empty")

    def test_fallback_then_late_hook_and_unconfirmed_retry(self):
        self.data("antigravity")
        e = self.h.ag_input("【同步】看看之前的决策")
        with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=self.f.aid):
            out = self.f.cli("resume")
            self.assertIn("confirmation", out)
            self.assertFalse(self.state()["read"])
            self.assertFalse(self.h.invoke(e, "antigravity"))
            self.assertEqual(self.f.cli("resume")["status"], "delivered")
        self.f.ag("reply", "only checked history")
        self.assertEqual(questions(self.next("antigravity")), ["first"])

    def test_active_unrecognized_input_cannot_advance_on_fallback(self):
        self.data("codex")
        self.h.cx_event("ordinary message", log=True)
        with patch.dict(os.environ, CODEX_THREAD_ID=self.f.sid):
            self.assertTrue(self.f.cli("resume")["read_only"])
        self.assertFalse(self.state()["read"])
        self.assertEqual(questions(self.next("codex")), ["first"])

    def test_codex_cli_without_hook(self):
        self._cli_without_hook("codex")

    def test_antigravity_cli_without_hook(self):
        self._cli_without_hook("antigravity")

    def _cli_without_hook(self, receiver):
        f, h = self.f, self.h
        self.data(receiver, "peer result", "cobalt 17")
        env = {"HOME": str(f.home), "PATH": os.defpath}
        if receiver == "codex":
            env["CODEX_THREAD_ID"] = f.sid
        else:
            env["ANTIGRAVITY_CONVERSATION_ID"] = f.aid

        def resume(prompt):
            if receiver == "codex":
                event = h.cx_event(prompt, log=True)
            else:
                event = h.ag_input(prompt)
                f.ag("reply", "", tool_calls=[dict(name="run_command")])
            cmd = [sys.executable, "-IB", test_bridge.BIN, "-p", "sample", "resume"]
            proc = subprocess.run(cmd, cwd=f.work, env=env, text=True, capture_output=True, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return event, json.loads(proc.stdout)

        task = "Run AI Bridge resume once and add one to the peer result."
        event, plain = resume(task)
        self.assertEqual(plain["turns"][0]["answers"], [{"text": "cobalt 17"}])
        self.assertTrue(plain["read_only"])
        self.assertNotIn("receipt", plain)
        h.finish(event, {}, logged=True, answer="cobalt 18")

        event, synced = resume("#tb " + task)
        self.assertEqual(synced["turns"], plain["turns"])
        ack = "[同步-" + synced["receipt"] + "]: #"
        self.assertTrue(synced["confirmation"].endswith(ack))
        h.finish(event, {}, logged=True, answer="cobalt 18\n\n" + ack)

        event, after = resume("#tb")
        self.assertEqual(after["status"], "empty")
        h.finish(event, {}, logged=True, answer="No changes received yet.")

    def test_no_fresh_answer_after_rebind_or_stale_confirmation(self):
        self.data("codex")
        e, out = self.submit("codex")
        self.f.cli("bind", "--restart", "--future-only", actor=self.f.a)
        self.assertFalse(self.state().get("offers"))
        self.h.finish(e, out, logged=True)
        self.data("codex", "post")
        self.assertEqual(questions(self.next("codex")), ["post"])

    def test_visible_plan_followed_by_a_fallback_is_not_an_idle_shell(self):
        self.data("antigravity")
        self.h.ag_input("#tb 只核对历史")
        self.f.ag("reply", "initial plan")
        self.f.ag("reply", "", tool_calls=[dict(name="run_command")])
        with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=self.f.aid):
            self.assertTrue(self.f.cli("resume")["read_only"])
        self.assertFalse(self.state()["read"])
        self.assertEqual(questions(self.next("antigravity")), ["first"])

    def test_recent_unspecified_range_is_a_task_without_a_number_prompt(self):
        self.data("codex")
        e, packet = self.submit("codex", "【同步】最近几轮")
        self.assertEqual(questions(decoded(packet)), ["first"])
        self.h.finish(e, packet, answer="review only", logged=True, confirm=False)
        self.assertEqual(questions(self.next("codex")), ["first"])

    def test_empty_sync_does_not_replace_last_nonempty_range(self):
        self.data("antigravity")
        self.next("antigravity", "【同步】核对")
        self.assertEqual(self.next("antigravity", "#tb 最近几条")["status"], "empty")
        self.assertEqual(questions(self.next("antigravity", "#tb 重读")), ["first"])

    def test_wrong_code_mixed_with_an_unrelated_user_reply_cannot_count(self):
        self.data("codex")
        e, out = self.submit("codex")
        self.f.message("assistant", "comment\n" + marker(out), "commentary", e["turn_id"])
        self.f.message("user", "another user input", tid=e["turn_id"])
        self.h.finish(e, {}, logged=True, answer="no confirmation")
        self.assertEqual(questions(self.next("codex")), ["first"])

    def test_bare_sync_steered_to_another_task_needs_its_own_reply(self):
        for task in ("先停一下", "#tb 最近1轮"):
            with self.subTest(task=task):
                self.data("codex", task + " sent")
                e, _ = self.submit("codex", "#tb")
                self.f.message("user", task, tid=e["turn_id"])
                self.h.invoke(e | {"prompt": task})
                self.h.finish(e, {}, answer="只回答新问题", logged=True)
                self.assertEqual(questions(self.next("codex")), [task + " sent"])
                self.assertEqual(self.next("codex")["status"], "empty")

    def test_same_turn_bare_resubmission_can_confirm_both_increments(self):
        self.data("codex")
        e, _ = self.submit("codex", "#tb")
        self.data("codex", "second")
        self.f.message("user", "#tb", tid=e["turn_id"])
        self.assertEqual(questions(decoded(self.h.invoke(e))), ["second"])
        self.h.finish(e, {}, answer="两批均已核实", logged=True)
        self.assertEqual(self.next("codex")["status"], "empty")

    def test_earlier_final_block_cannot_acknowledge_a_later_prompt(self):
        self.data("codex")
        e = self.h.cx_event("前一个问题", log=True)
        self.f.message("assistant", "answer before sync", "final_answer", e["turn_id"])
        self.f.message("user", "#tb", tid=e["turn_id"])
        self.assertIn("first", str(self.h.invoke(e | {"prompt": "#tb"})))
        self.f.cx("event_msg", type="task_complete", turn_id=e["turn_id"])
        self.assertEqual(questions(self.next("codex")), ["first"])

    def test_escaped_shortcut_and_native_text_agree_on_request_and_receipt(self):
        for raw, log in ((r"\#tb 看进展", "#tb 看进展"), ("#tb 看进展", r"\#tb 看进展")):
            with self.subTest(raw=raw):
                self.data("codex")
                e = self.h.cx_event(log, log=True) | {"prompt": raw}
                packet = self.h.invoke(e)
                self.assertEqual(questions(decoded(packet)), ["first"])
                with patch.dict(os.environ, CODEX_THREAD_ID=self.f.sid):
                    self.assertEqual(self.f.cli("resume")["status"], "delivered")
                self.assertFalse(self.h.invoke(e | {"prompt": log}))
                self.h.finish(e, packet, logged=True)
                self.assertEqual(self.next("codex")["status"], "empty")

    def test_changed_source_position_reports_stale_for_both_task_and_bare_prompt(self):
        for client in ("codex", "antigravity"):
            with self.subTest(client=client):
                self.data(client)
                self.next(client)
                self.assertEqual(self.next(client)["status"], "empty")
                if client == "codex":
                    self.f.ag("CHECKPOINT", step=self.f.step - 1)
                    self.f.ag("reply", "replacement")
                else:
                    self.f.page(truncate=1)
                before = self.state()
                for prompt in ("#tb 核实最新结果", "【同步】"):
                    raw = self.h.chat(prompt, client)
                    self.assertEqual(decoded(raw).get("status"), "superseded")
                    self.assertNotIn("replacement", str(raw))
                    self.assertEqual(self.state(), before)

    def test_replaced_local_binding_start_explains_failure_without_peer_content(self):
        for client in ("antigravity", "codex"):
            with self.subTest(client=client):
                self.data(client, "not shown")
                if client == "antigravity":
                    e = self.h.ag_input("#tb 对照")
                    e["initialNumSteps"] = self.f.step
                    path = self.f.apath
                    path.write_bytes(path.read_bytes().replace(b"old ag", b"new ag", 1))
                else:
                    e = self.h.cx_event("#tb 对照")
                    self.f.cx("event_msg", type="thread_rolled_back", num_turns=1)
                before = self.state()
                raw = self.h.invoke(e, client)
                self.assertEqual(decoded(raw).get("status"), "expired")
                self.assertNotIn("not shown", str(raw))
                self.assertEqual(self.state(), before)

    def test_fill_hook_does_not_resend_the_same_gap_to_a_fallback(self):
        for client, env in (("codex", {"CODEX_THREAD_ID": self.f.sid}),
                            ("antigravity", {"ANTIGRAVITY_CONVERSATION_ID": self.f.aid})):
            with self.subTest(client=client):
                self.data(client, "Q", "数据" * 3600)
                self.next(client)
                e, packet = self.submit(client, "#tb 补读")
                self.assertEqual(decoded(packet)["status"], "ok")
                with patch.dict(os.environ, env):
                    self.assertEqual(self.f.cli("resume", "--fill")["status"], "delivered")
                self.h.finish(e, packet, logged=True)
                self.assertEqual(self.next(client, "#tb 补读")["status"], "no_gap")

    def test_exact_count_and_small_full_fill_share_the_first_delivery(self):
        for prompt, args in (("#tb 补读3轮", ["--turns", "3"]), ("#tb 补读全部", ["--all"])):
            with self.subTest(prompt=prompt):
                self.data("codex", "Q", "数据" * 3100)
                self.next("codex")
                e, packet = self.submit("codex", prompt)
                self.assertEqual(decoded(packet)["status"], "ok")
                with patch.dict(os.environ, CODEX_THREAD_ID=self.f.sid):
                    self.assertEqual(self.f.cli("resume", "--fill", *args)["status"], "delivered")
                self.h.finish(e, packet, logged=True)
                self.assertEqual(self.next("codex", "#tb 补读")["status"], "no_gap")

    def test_paged_fill_is_available_while_the_original_hook_request_is_active(self):
        self.data("codex", "original", "中间资料" * 3800)
        self.next("codex")
        _, packet = self.submit("codex", "#tb 补读全部")
        info = decoded(packet)
        self.assertEqual(info["status"], "bulk")
        token = re.search(r"--all=([a-f0-9]{24})", info["notice"])[1]
        before = self.state()
        with patch.dict(os.environ, CODEX_THREAD_ID=self.f.sid):
            plain = self.f.cli("resume", "--fill", "--all")
            first = self.f.cli("resume", "--fill", "--all=" + token)
            last = first
            for number in range(2, first["pages"]+1):
                last = self.f.cli("resume", "--fill", "--all=" + last["next_range"])
                self.assertEqual((last["page"], last["page_end"]), (number, number))
                self.assertEqual(len(last["turns"]), last["parts"])
        self.assertTrue(plain["read_only"])
        self.assertEqual(plain, first)
        self.assertTrue(first["turns"] and last["turns"] and last["complete"])
        self.assertEqual((first["page"], last["page"]), (1, first["pages"]))
        self.assertGreater(first["pages"], 2)
        self.assertEqual(before, self.state())

    def test_annotation_before_the_request_does_not_hide_the_preview_from_resume(self):
        from tests.test_handoff_ux import annotated
        self.data("codex")
        e, packet = self.submit("codex", annotated("也看这部分", "#tb 查一下"))
        with patch.dict(os.environ, CODEX_THREAD_ID=self.f.sid):
            self.assertEqual(self.f.cli("resume")["status"], "delivered")
        self.h.finish(e, packet, logged=True)
        self.assertEqual(self.next("codex")["status"], "empty")

    def test_confirmed_sync_during_verified_child_return_keeps_parent_attribution(self):
        from tests.test_wait_receipts import WaitReceipts
        w = WaitReceipts()
        w.f = self.f
        for stage in (False, True):
            with self.subTest(stage=stage):
                self.data("antigravity")
                w.worker = w.add_child()
                w.start("original", announce=stage)
                if stage:
                    self.f.ag("reply", "", tool_calls=[{"name": "read_file"}])
                    self.f.ag("GENERIC", "prior log " * 18000, source="MODEL")
                _, packet = self.submit("antigravity")
                w.wake(w.worker, "parent checked\n" + marker(packet))
                self.assertEqual(self.next("antigravity")["status"], "empty")
                sent = self.f.pull(actor=self.f.c)
                last = sent["turns"][-1]
                self.assertTrue(last["request"]["text"].startswith("original"))
                self.assertEqual(last["answers"][-1]["text"], "parent checked")
                self.assertNotIn("NO_OUTPUT", str(sent))

    def test_acknowledged_steering_before_previous_parents_worker_finishes(self):
        from tests.test_wait_receipts import WaitReceipts
        for case in ("late", "new", "large", "unknown", "missing", "cancel", "unsigned",
                     "wrong", "private", "duplicate", "extra", "second_ack", "siblings",
                     "lag", "lag_large", "lag_gap", "lag_cancel", "same_task_lag"):
            with self.subTest(case=case):
                test = Delivery()
                try:
                    test.setUp()
                    w = WaitReceipts()
                    f = w.f = test.f
                    w.worker = w.add_child()
                    other = w.add_child()
                    for text in ("A", "B"):
                        test.data("antigravity", text)
                    if case != "same_task_lag":
                        w.start("【独立】parent" if case == "private" else "parent",
                                other=other if case == "siblings" else None)
                    if case in ("large", "lag_large"):
                        f.ag("GENERIC", "earlier tool data " * 14000, source="MODEL")
                    _, packet = test.submit("antigravity", "【同步】核对新决定")
                    self.assertEqual(questions(decoded(packet)), ["A", "B"])
                    if case == "same_task_lag":
                        f.ag("reply", "", tool_calls=[dict(name="invoke_subagent")])
                        f.ag("GENERIC", json.dumps({"conversationId": w.worker}), source="MODEL")
                    ack = "\n\n" + marker(packet)
                    wrong = "\n\n[同步-" + ("22222222" if "11111111" in ack else "11111111") + "]: #"
                    f.ag("reply", "sync verified" + (wrong if case == "wrong" else
                                                     "" if case == "unsigned" else ack))
                    if case == "missing":
                        w.missing()
                    if case == "cancel":
                        f.ag("reply", "", status="CANCELED", tool_calls=[dict(name="wait")])
                    w.wake(other if case == "unknown" else w.worker,
                           "late result" + (wrong if case == "second_ack" else ""))
                    if case in ("siblings", "duplicate"):
                        w.wake(other if case == "siblings" else w.worker, "later result")
                    if case == "extra":
                        f.ag("reply", "unattributed")
                    if case == "lag_cancel":
                        f.ag("reply", "", status="CANCELED", tool_calls=[dict(name="wait")])
                    if case == "new":
                        test.data("antigravity", "C")
                    if "lag" in case:
                        from tests.test_bridge import sql
                        event = test.h.ag_input("#tb 核对")
                        lag = 2 if case in ("lag_gap", "lag_cancel") else 1
                        sql(f.adb, f"UPDATE conversation_summaries SET step_count=step_count-{lag}")
                        got = decoded(test.h.invoke(event, "antigravity"))
                        sql(f.adb, f"UPDATE conversation_summaries SET step_count=step_count+{lag}")
                    else:
                        got = test.next("antigravity")
                    ok = case in ("late", "new", "large", "siblings", "lag", "lag_large", "same_task_lag")
                    expected = ["C"] if case == "new" else [] if ok else ["A", "B"]
                    self.assertEqual(questions(got) if got.get("turns") else [], expected)
                    if ok and case != "same_task_lag":
                        result = f.pull(actor=f.c)
                        last = result["turns"][-1]
                        self.assertEqual(last["request"]["text"], "parent")
                        self.assertTrue(last["continuation"])
                        self.assertIn("late result", str(result))
                        self.assertNotIn("late result", str(f.pull(actor=f.c)))
                finally:
                    test.doCleanups()

    def test_busy_sync_and_worker_combined_reply_warns_the_reverse_reader_once(self):
        from tests.test_wait_receipts import WaitReceipts
        w = WaitReceipts()
        f = w.f = self.f
        self.data("antigravity", "plan", "replacement")
        w.worker = w.add_child()
        w.start("parent task", announce=True)
        self.h.ag_input("【同步】确认更正后的选项")
        f.ag("reply", "", tool_calls=[dict(name="run_command")])
        with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=f.aid):
            packet = f.cli("resume")
        self.assertEqual(questions(packet), ["plan"])
        w.wake(w.worker, "replacement and worker outcome\n\n[同步-" + packet["receipt"] + "]: #")
        self.assertEqual(self.next("antigravity")["status"], "empty")
        result = self.h.chat("【同步】")
        last = decoded(result)["turns"][-1]
        self.assertTrue(last.get("continuation") and last.get("interleaved"))
        self.assertEqual(last["request"]["text"], "parent task")
        self.assertEqual(last["answers"][-1]["text"], "replacement and worker outcome")
        self.assertIn("交错", result["hookSpecificOutput"]["additionalContext"].splitlines()[0])
        self.assertEqual(self.next("codex")["status"], "empty")

    def test_ambiguous_or_interrupted_wake_never_confirms_sync(self):
        from tests.test_wait_receipts import WaitReceipts
        w = WaitReceipts()
        w.f = self.f
        for case in ("no_launch", "missing_metadata", "cancel", "new_question", "missing_marker", "bare",
                     "private", "outside_window"):
            with self.subTest(case=case):
                self.data("antigravity", case)
                w.worker = w.add_child()
                w.start("【独立】保留" if case == "private" else "original", announce=True)
                if case == "outside_window":
                    self.f.ag("GENERIC", "X" * 1100000, source="MODEL")
                _, packet = self.submit("antigravity", "#tb" if case == "bare" else "#tb 查看")
                if case == "cancel":
                    self.f.ag("reply", "", status="CANCELED")
                if case == "new_question":
                    self.f.ag("question", "different")
                if case == "missing_metadata":
                    w.missing()
                answer = "unrelated"
                if case not in ("missing_marker", "bare"):
                    answer += "\n" + marker(packet)
                w.wake(w.add_child() if case == "no_launch" else w.worker, answer)
                self.assertEqual(questions(self.next("antigravity")), [case])

    def test_fallback_does_not_search_past_the_bounded_window_for_a_command(self):
        self.data("antigravity")
        self.h.ag_input("#tb 查看")
        self.f.ag("reply", "", tool_calls=[dict(name="read_file")])
        self.f.ag("GENERIC", "X" * 1100000, source="MODEL")
        self.f.ag("reply", "", tool_calls=[dict(name="run_command")])
        with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=self.f.aid):
            data = self.f.cli("resume")
        self.assertTrue(data.get("read_only"))
        self.assertNotIn("receipt", data)
        self.f.ag("reply", "checked")
        self.assertEqual(questions(self.next("antigravity")), ["first"])

    def test_cli_recognizes_confirmed_user_before_large_tool_output_and_its_own_call(self):
        from tests.test_bridge import sql
        for case in ("large", "lag", "both"):
            with self.subTest(case=case):
                self.data("antigravity", case)
                self.h.ag_input("#tb 核实进度")
                if case != "lag":
                    self.f.ag("reply", "", tool_calls=[dict(name="read_file")])
                    self.f.ag("GENERIC", "large output " * 7000, source="MODEL")
                self.f.ag("reply", "", tool_calls=[dict(name="run_command")])
                if case != "large":
                    sql(self.f.adb, "UPDATE conversation_summaries SET step_count=step_count-1")
                with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=self.f.aid):
                    data = self.f.cli("resume")
                self.assertEqual(questions(data), [case])
                self.assertIn("receipt", data)
                self.assertNotIn("large output", str(data))
                self.f.ag("reply", "checked\n<!--tb:" + data["receipt"] + "-->")
                self.assertEqual(self.next("antigravity")["status"], "empty")

    def test_queued_sync_after_parallel_reads_uses_the_original_user_step(self):
        from tests.test_bridge import sql
        f = self.f
        for lag in (2, 3):
            with self.subTest(lag=lag):
                self.data("antigravity", "new work")
                self.h.ag_input("【同步】核对并接手")
                f.ag("SYSTEM_MESSAGE", "[plan review due]")
                f.ag("reply", "", tool_calls=[dict(name="enter_plan_mode")])
                f.ag("GENERIC", "Plan mode is on.", source="MODEL")
                f.ag("reply", "", tool_calls=[dict(name="run_command"), dict(name="read_file")])
                for _ in range(2):
                    f.ag("GENERIC", "private output", source="MODEL")
                f.ag("reply", "", tool_calls=[dict(name="run_command")])
                sql(f.adb, "UPDATE conversation_summaries SET step_count=step_count-?", (lag,))
                with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=f.aid):
                    result = f.cli("resume")
                    self.assertIn("receipt", result)
                    self.assertEqual(questions(result), ["new work"])
                    self.assertNotIn("private output", str(result))
                    self.assertEqual(f.cli("resume")["status"], "delivered")
                f.ag("reply", "confirmed\n\n[同步-" + result["receipt"] + "]: #")
                self.assertEqual(self.next("antigravity")["status"], "empty")

    def test_unrelated_slot_ends_a_confirmed_parallel_dispatch(self):
        from tests.test_bridge import sql
        f = self.f
        self.data("antigravity")
        self.h.ag_input("【同步】核对")
        f.ag("reply", "", tool_calls=[dict(name="run_command"), dict(name="read_file")])
        f.ag("GENERIC", "unmatched", source="SYSTEM")
        f.ag("GENERIC", "out of order", source="MODEL")
        f.ag("reply", "", tool_calls=[dict(name="run_command")])
        sql(f.adb, "UPDATE conversation_summaries SET step_count=step_count-2")
        with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=f.aid):
            self.assertTrue(f.cli("resume").get("read_only"))
        f.ag("reply", "checked")
        self.assertEqual(questions(self.next("antigravity")), ["first"])

    def test_unverified_generic_result_cannot_extend_a_fallback(self):
        from tests.test_bridge import sql
        f = self.f
        self.data("antigravity")
        for call, changes in (("invoke_subagent", {}), ("read_file", {"source": "SYSTEM"}),
                              ("unknown", {}), ("read_file", {"status": "RUNNING"}),
                              ("read_file", {"truncated_fields": ["content"]}),
                              ("read_file", {"type": "USER_INPUT", "source": "USER_EXPLICIT"})):
            with self.subTest(call=call, changes=changes):
                self.h.ag_input("【同步】核对")
                f.ag("reply", "", tool_calls=[dict(name=call)])
                f.ag("GENERIC", "unverified", **({"source": "MODEL"} | changes))
                f.ag("reply", "", tool_calls=[dict(name="run_command")])
                sql(f.adb, "UPDATE conversation_summaries SET step_count=step_count-2")
                with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=f.aid):
                    self.assertTrue(f.cli("resume").get("read_only"))
                f.ag("reply", "finished")
        self.assertEqual(questions(self.next("antigravity")), ["first"])

    def test_fallback_keeps_unconfirmed_prompts_and_unknown_pending_work_read_only(self):
        from tests.test_bridge import sql
        self.data("antigravity")
        for delta, gap, calls in ((2, 0, ["run_command"]), (1, 1, ["run_command"]),
                                  (1, 0, ["run_command", "wait"]), (1, 0, ["unknown"])):
            self.h.ag_input("#tb 核实")
            self.f.ag("reply", "", step=self.f.step + gap, tool_calls=[dict(name=name) for name in calls])
            sql(self.f.adb, "UPDATE conversation_summaries SET step_count=step_count-?", (delta,))
            with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=self.f.aid):
                data = self.f.cli("resume")
            self.assertTrue(data.get("read_only"))
            self.assertNotIn("receipt", data)
            self.f.ag("reply", "checked")
        self.assertEqual(questions(self.next("antigravity")), ["first"])

    def test_only_the_last_final_block_can_confirm_a_codex_response(self):
        self.data("codex")
        e, packet = self.submit("codex")
        self.f.message("assistant", "early block", "final_answer", e["turn_id"])
        self.h.finish(e, packet, answer="final block", logged=True)
        self.assertEqual(self.next("codex")["status"], "empty")
        outgoing = self.f.pull(actor=self.f.a)
        self.assertEqual(outgoing["turns"][0]["answers"][0]["text"], "early block\nfinal block")

    def test_intermediate_antigravity_block_cannot_confirm_a_failed_review(self):
        self.data("antigravity")
        _, out = self.submit("antigravity")
        self.f.ag("reply", "preliminary\n" + marker(out))
        self.f.ag("reply", "", tool_calls=[dict(name="read_file")])
        self.f.ag("reply", "unable to finish")
        self.assertEqual(questions(self.next("antigravity")), ["first"])

    def test_acknowledgement_before_child_return(self):
        from tests.test_restarts import notice
        from tests.test_wait_receipts import WaitReceipts
        # Fresh clients for every scenario. The oracle is the known set of
        # newly authored questions, not the bridge's own provisional cursor.
        for case, retry in (
                ("signed", False), ("late", False), ("signed_twice", False),
                ("ordinary_next", False), ("failed", True), ("no_ack", True),
                ("pure", False), ("redirected", True), ("new_data", False),
                ("unknown", True), ("cancel", True), ("wrong", True),
                ("retry", True), ("two_children", False), ("later_error", True),
                ("no_dispatch", True), ("unrelated_tool", True), ("different_ack", True),
                ("extra_answer", True), ("duplicate_return", True),
                ("late_cancel", True), ("restart", True), ("return_after_ack", False)):
            with self.subTest(case=case):
                test = Delivery()
                try:
                    test.setUp()
                    w = WaitReceipts()
                    f = w.f = test.f
                    w.worker = w.add_child()
                    for q in ("A", "B"):
                        test.data("antigravity", q)
                    _, raw = test.submit("antigravity", "#tb" if case == "pure" else "【同步】核对")
                    self.assertEqual(questions(decoded(raw)), ["A", "B"])
                    ack = "" if case == "pure" else "\n\n" + marker(raw)
                    other = w.add_child()
                    if case not in ("signed", "ordinary_next", "no_dispatch"):
                        jobs = [w.worker, other] if case == "two_children" else [w.worker]
                        f.ag("reply", "", tool_calls=[{"name": "invoke_subagent"} for _ in jobs])
                        for job in jobs:
                            f.ag("GENERIC", json.dumps({"conversationId": job}), source="MODEL")
                    wrong = "\n\n[同步-" + ("22222222" if "11111111" in ack else "11111111") + "]: #"
                    f.ag("reply", "checked" + ("" if case == "no_ack" else wrong if case == "wrong" else ack))
                    if case in ("ordinary_next", "redirected"):
                        f.ag("question", "another user request")
                        if case == "ordinary_next":
                            f.ag("reply", "another answer")
                    if case == "cancel":
                        f.ag("reply", "", status="CANCELED", tool_calls=[dict(name="wait")])
                    if case == "retry":
                        f.ag("ERROR_MESSAGE", "interrupted")
                    if case in ("failed", "unrelated_tool"):
                        f.ag("reply", "", tool_calls=[dict(name="read_file")])
                        f.ag("reply", "unable to finish")
                    if case not in ("signed", "ordinary_next", "failed"):
                        if case == "later_error":
                            f.ag("SYSTEM_MESSAGE", "Client.\n<SYSTEM_MESSAGE>\n[Message] timestamp=now "
                                 f"sender={w.worker} priority=MESSAGE_PRIORITY_HIGH content=NO_OUTPUT\n</SYSTEM_MESSAGE>")
                            f.ag("reply", "", status="ERROR", tool_calls=[dict(name="read_file")])
                            f.ag("reply", "failed")
                        else:
                            w.wake(other if case == "unknown" else w.worker, "late result" +
                                   (ack if case == "signed_twice" else wrong if case == "different_ack" else ""))
                        if case == "two_children":
                            w.wake(other, "second result")
                        if case == "duplicate_return":
                            w.wake(w.worker, "duplicate")
                        if case == "extra_answer":
                            f.ag("reply", "unattributed reply")
                        if case == "late_cancel":
                            f.ag("reply", "", status="CANCELED", tool_calls=[dict(name="wait")])
                        if case == "restart":
                            f.ag("SYSTEM_MESSAGE", notice())
                            f.ag("reply", "new summary")
                        if case == "return_after_ack":
                            f.ag("question", "next question")
                            f.ag("reply", "next reply")
                    if case == "new_data":
                        test.data("antigravity", "C")
                    received = test.next("antigravity")
                    expected = ["A", "B"] if retry else ["C"] if case == "new_data" else []
                    self.assertEqual(questions(received) if received.get("turns") else [], expected)
                    if case in ("late", "new_data", "two_children"):
                        reverse = f.pull(actor=f.c)
                        self.assertIn("late result", str(reverse))
                        self.assertNotIn("late result", str(f.pull(actor=f.c)))
                        self.assertEqual(test.next("antigravity")["status"], "empty")
                finally:
                    test.doCleanups()

    def test_status_distinguishes_staged_and_confirmed_without_mutating(self):
        self.data("codex")
        self.next("codex")
        before = self.state()
        rows = self.f.cli("status")["bindings"]
        self.assertTrue(rows["codex"]["preview_pending"])
        self.assertNotIn("preview_pending", rows["antigravity"])
        self.assertEqual(before, self.state())
        self.assertEqual(self.next("codex")["status"], "empty")
        self.assertNotIn("preview_pending", self.f.cli("status")["bindings"]["codex"])

    def test_explicit_reset_retires_unfinished_preview_only_in_one_direction(self):
        self.data("codex")
        self.data("antigravity")
        self.next("codex", "#tb 核对")
        self.submit("antigravity")
        self.f.pull("--reset", actor=self.f.a)
        self.assertEqual(set(self.state()["offers"]), {"codex"})

    def test_cancelled_fill_repeats_the_same_clipped_piece_without_losing_the_gap(self):
        self.data("codex", "Q", "start-" + "数据\n" * 5500 + "tail")
        self.next("codex")
        event, out = self.submit("codex", "#tb 补读")
        self.assertTrue(decoded(out)["turns"])
        self.f.cx("event_msg", type="turn_aborted", turn_id=event["turn_id"])
        self.assertEqual(self.next("codex", "【同步】补读")["turns"], decoded(out)["turns"])
        self.assertNotEqual(self.next("codex", "#tb 补读")["turns"], decoded(out)["turns"])

    def test_interrupted_restart_notice_remains_available_until_confirmed(self):
        from tests.test_restarts import notice
        self.f.cli("bind", "--history", actor=self.f.a)
        self.data("codex")
        self.next("codex")
        self.f.ag("SYSTEM_MESSAGE", notice())
        self.f.ag("reply", "separate answer")
        e, out = self.submit("codex")
        info = decoded(out)["after_restart"]
        self.f.cx("event_msg", type="turn_aborted", turn_id=e["turn_id"])
        e, out = self.submit("codex")
        self.assertEqual(decoded(out)["after_restart"], info)
        self.h.finish(e, out, logged=True, confirm=False)
        self.assertEqual(self.next("codex")["after_restart"], info)
        self.assertNotIn("after_restart", self.next("codex"))

    def test_empty_hook_cannot_consume_a_later_update_via_resume(self):
        for client, env in (("codex", {"CODEX_THREAD_ID": self.f.sid}),
                            ("antigravity", {"ANTIGRAVITY_CONVERSATION_ID": self.f.aid})):
            with self.subTest(client=client):
                e, out = self.submit(client, "#tb")
                self.assertEqual(decoded(out)["status"], "empty")
                self.data(client, "next request")
                before = self.state()
                with patch.dict(os.environ, env):
                    self.assertEqual(self.f.cli("resume")["status"], "delivered")
                self.assertEqual(self.state(), before)
                self.h.finish(e, out, logged=True)
                self.assertEqual(questions(self.next(client)), ["next request"])

    def test_pending_fallback_blocks_late_preview_but_not_a_fresh_request(self):
        self.f.ag("question", "running")
        e = self.h.cx_event("#tb", log=True)
        with patch.dict(os.environ, CODEX_THREAD_ID=self.f.sid):
            self.assertEqual(self.f.cli("resume")["status"], "pending")
            self.f.ag("reply", "completed while handling the prompt")
            self.assertFalse(self.h.invoke(e))
            self.assertEqual(self.f.cli("resume")["status"], "delivered")
        self.h.finish(e, {}, logged=True)
        self.assertEqual(questions(self.next("codex")), ["running"])

    def test_late_callback_after_large_prompt_or_log_rotation_keeps_the_request(self):
        from tests.test_handoff_ux import annotated
        for kind in ("prompt", "tool", "annotation", "page"):
            with self.subTest(kind=kind):
                self.data("codex", kind)
                text = "#tb 查看结果"
                if kind == "prompt":
                    text += "批次" * 16000
                if kind == "annotation":
                    text = annotated(text, quote="截图批注" * 9000)
                event = self.h.cx_event(text, log=True)
                if kind == "page":
                    self.f.page()
                    event["transcript_path"] = str(self.f.cpath)
                    self.h.codex.update(transcript_path=str(self.f.cpath))
                elif kind == "tool":
                    self.f.cx("response_item", type="function_call_output", output="x" * 73000)
                self.f.cx("event_msg", type="user_message", message="echo")
                packet = self.h.invoke(event)
                self.assertEqual(questions(decoded(packet)), [kind])
                self.h.finish(event, packet, logged=True)
                self.assertEqual(self.next("codex")["status"], "empty")

    def test_split_trailer_cannot_become_an_answer_without_visible_text(self):
        self.data("codex")
        event, packet = self.submit("codex")
        self.f.message("assistant", marker(packet), "final_answer", event["turn_id"])
        self.f.cx("event_msg", type="task_complete", turn_id=event["turn_id"])
        self.assertEqual(questions(self.next("codex")), ["first"])

    def test_split_trailer_matches_one_visible_answer_without_becoming_shared_text(self):
        self.data("codex")
        event, packet = self.submit("codex")
        for part in ("正式评审意见", marker(packet)):
            self.f.message("assistant", part, "final_answer", event["turn_id"])
        self.f.cx("event_msg", type="task_complete", turn_id=event["turn_id"])
        self.assertEqual(self.next("codex")["status"], "empty")
        self.assertEqual(self.f.pull(actor=self.f.a)["turns"][0]["answers"], [{"text": "正式评审意见"}])

    def test_routing_check_continues_after_previous_terminal_on_another_page(self):
        self.data("codex")
        self.next("codex", "#tb 先核对一下")
        before = self.state()
        self.f.page()
        self.f.cx("turn_context", cwd=str(self.f.home / "different-project"))
        self.f.cx("turn_context", cwd=str(self.f.home))
        self.data("codex", "newer")
        self.assertFalse(self.h.invoke(self.h.cx_event("#tb") | dict(transcript_path=str(self.f.cpath))))
        self.assertEqual(self.state(), before)

    def test_receipt_check_stops_at_matching_end_while_routing_scans_all_pages(self):
        from ai_bridge import binding, delivery, scope, turns
        self.data("codex")
        self.next("codex", "#tb 先核对")
        self.f.page()
        self.f.turn("later unrelated", "independent")
        directory = self.f.home / ".ai-shared/config"
        pair = binding.Pair(scope.named(directory, next(directory.glob("*.local.toml"))))
        src = pair.verified("codex", self.f.sid)
        with patch.object(turns, "_row", wraps=turns._row) as rows:
            delivery.settle(pair, src)
        self.assertIn("antigravity", pair.read)
        self.assertTrue(rows.call_args_list)
        self.assertTrue(all(c.args[2] == 0 for c in rows.call_args_list))
