"""User-facing release checks. All input is invented and all clients are local fixtures."""
import copy
from collections import Counter
from dataclasses import replace
from itertools import product
import json
import os
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import binding, delivery, scope, turns
from tests import test_bridge, test_handoff, test_wait_receipts
from tests.test_automatic import decoded, questions
from tests.test_delivery import marker


class DeliveryContract(TestCase):
    def setUp(self):
        self.h = test_handoff.HandoffTests()
        self.addCleanup(self.h.doCleanups)
        self.h.setUp()
        self.f = self.h.f
        self.f.link("--future-only")

    def pair(self):
        directory = self.f.home / ".ai-shared/config"
        return binding.Pair(scope.named(directory, directory / "sample.local.toml"))

    def test_real_replay_requires_native_proof_and_the_following_answer_for_interruptions(self):
        from tests import replay_local
        f = self.f
        f.cx("event_msg", type="task_started", turn_id="a")
        f.message("user", "interrupted", tid="a")
        f.message("assistant", "progress", "commentary", tid="a")
        f.page()
        f.turn("next task", "verified final")
        pair = self.pair()
        src = pair.verified("codex")
        groups, _ = turns.read(src, pair.project, pair.ends["codex"])
        result = pair.resume(("antigravity", f.aid))
        stats = Counter()
        check = replay_local.verify_interruption
        check(pair, "codex", groups, result, stats)
        self.assertEqual(stats["verified_interruptions"], 1)
        with self.assertRaises(AssertionError):
            check(pair, "codex", groups, dict(result, turns=[]), stats)
        with self.assertRaises(AssertionError):
            check(pair, "codex", groups, dict(result, gaps=["unexpected"]), stats)
        page = src.pages[0].path
        before = page.read_bytes()
        # Keep the byte offset of the page boundary fixed while replacing
        # a progress message with a true final.
        prefix, _, tail = before.rpartition(b'"commentary"')
        modified = prefix + b'"final_answer"' + tail.replace(b'"progress"', b'"report"')
        self.assertEqual(len(modified), len(before))
        page.write_bytes(modified)
        with self.assertRaises(AssertionError):
            check(pair, "codex", groups, result, stats)

    def test_sync_after_peer_compaction_keeps_only_unseen_answers_in_both_directions(self):
        from tests.test_lifecycle import CP

        f = self.f
        for recipient in ("codex", "antigravity"):
            with self.subTest(recipient=recipient):
                def answer(topic):
                    if recipient == "codex":
                        f.ag("question", topic)
                        f.ag("reply", topic + " result")
                    else:
                        f.turn(topic, topic + " result")

                def sync(expected):
                    out = decoded(self.h.chat("【同步】", recipient))
                    self.assertNotIn("NEVER_SHARE", str(out))
                    if expected:
                        self.assertEqual(questions(out), [expected])
                        self.assertEqual(out["turns"][0]["answers"][-1]["text"], expected + " result")
                    else:
                        self.assertEqual(out["status"], "empty")

                answer("confirmed")
                sync("confirmed")
                answer("unread before compact")
                if recipient == "codex":
                    f.ag("question", "/compact NEVER_SHARE_FOCUS")
                    f.ag("CHECKPOINT", CP)
                else:
                    f.cx("compacted", message="NEVER_SHARE_SUMMARY" * 600)
                    f.cx("event_msg", type="context_compacted")
                    f.page()
                sync("unread before compact")
                sync(None)
                answer("after compact")
                sync("after compact")
                sync(None)

    def test_codex_peer_compaction_inside_an_open_turn_never_commits_the_preview(self):
        f = self.f
        f.cx("event_msg", type="task_started", turn_id="one")
        f.message("user", "question still open", tid="one")
        f.cx("compacted", message="NEVER_SHARE_SUMMARY")
        f.cx("event_msg", type="context_compacted")
        packet = self.h.chat("【同步】", "antigravity")
        self.assertNotIn("NEVER_SHARE", str(packet))
        self.assertFalse(decoded(packet).get("turns"))
        self.assertNotIn("codex", self.h.resolved()["read"])
        f.message("assistant", "answer after compression", "final_answer", tid="one")
        f.cx("event_msg", type="task_complete", turn_id="one")
        received = decoded(self.h.chat("【同步】", "antigravity"))
        self.assertEqual(questions(received), ["question still open"])
        self.assertEqual(received["turns"][0]["answers"][-1]["text"], "answer after compression")
        self.assertEqual(decoded(self.h.chat("#tb", "antigravity"))["status"], "empty")

    def test_local_release_check_uses_both_directions_without_writes(self):
        from tests import replay_local

        self.f.ag("question", "check")
        self.f.ag("reply", "stage" * 140)
        self.f.ag("reply", "the final")
        self.f.turn("reply", "long answer\n" * 2700)
        before = self.h.state.read_bytes()
        with patch.object(binding.Pair, "save", side_effect=AssertionError):
            totals = replay_local.replay()
        self.assertEqual(totals["directions"], 2)
        self.assertGreater(totals["fill_pages"], 1)
        self.assertGreater(totals["variants"], 0)
        self.assertEqual(before, self.h.state.read_bytes())

    def test_exact_fit_one_byte_either_side(self):
        from tests import replay_local

        # Use the actual reference lengths and actual escaped wire text.
        # Vary the source, prior batches, same-turn stages and final length.
        pair = self.pair()
        for client, stages in (("codex", 0), ("codex", 1), ("codex", 4), ("antigravity", 0)):
            ag = client == "codex"
            source = "antigravity" if ag else "codex"
            def event(i, kind, text):
                return turns.Event([0, 100000+i, i if ag else -1, "a"*32], kind, text,
                                   at="2026-01-01T00:00:00Z")
            series = []
            for n in range(4):
                answer = event(n*10+1, "assistant", "a")
                series.append(turns.Turn([event(n*10, "user", "verify <evidence>")], [answer], answer))
            last = series[-1]
            last.answers = [event(31+i, "assistant", "a" if stages == 1 else "阶段" * 24)
                            for i in range(stages)]
            final = event(39, "assistant", "核对 & 确认\n")
            last.answers.append(final)
            last.end = final
            for count in (1, 2, 4):
                selected = series[-count:]
                fields = dict(source=source, mode="incremental" if count <= 3 else "catch_up",
                              status="ok", receipt="abcd1234")
                baseline = replay_local.minimum(pair, selected, client, fields)
                for cap, delta in product((8192, 12288, 16384), (-1, 0, 1)):
                    with self.subTest(client=client, stages=stages, count=count, cap=cap, delta=delta):
                        spare = cap - baseline
                        changed = replace(final, text=final.text + "a"*(spare + delta))
                        g = replace(last, answers=[*last.answers[:-1], changed], end=changed)
                        window = [*selected[:-1], g]
                        self.assertEqual(replay_local.minimum(pair, window, client, fields), cap + delta)
                        stats = Counter()
                        replay_local.check_window(pair, window, client, stats)
                        self.assertEqual(stats["full_question_final"], cap + delta <= 16384)
                        tier = 8192 if cap + delta <= 8192 else 12288 if cap + delta <= 12288 else 16384
                        self.assertEqual(stats[f"tier_{tier + 4096 * stats['completed_delta']}"], 1)

    def test_whole_delta_price_uses_the_rendered_preview(self):
        from tests import replay_local
        from scripts import handoff

        def batch(answer):
            return dict(at="2026-01-01T00:00:00Z", request={"text": "核对 <&>"},
                        answers=[{"text": answer}], refs=["q", "a"])

        for client, source in (("codex", "antigravity"), ("antigravity", "codex")):
            original = dict(status="ok", source=source, mode="incremental", turns=[batch("末行")],
                            omitted_earlier=1, earlier_ref="range", gap_hint=binding.GAP_HINT)
            receipt = "abcd1234"
            old, _ = replay_local.context(client, dict(original, receipt=receipt))
            candidate = dict(status="ok", source=source, mode="incremental",
                             turns=[batch("🍵\n<&>"), batch("末行")])
            new, _ = replay_local.context(client, dict(candidate, receipt=receipt))
            fits = handoff._budget(client=client, receipt=receipt)
            for delta in (-1, 0, 1):
                with self.subTest(client=client, delta=delta):
                    row = batch("🍵\n<&>" + "x" * (old + 1536 + delta - new))
                    actual = dict(candidate, turns=[row, batch("末行")])
                    size, _ = replay_local.context(client, dict(actual, receipt=receipt))
                    self.assertEqual(size - old, 1536 + delta)
                    self.assertEqual(fits(actual, 0, limit=12288, instead_of=original), delta <= 0)
                    self.assertFalse(fits(actual, 0, limit=size - 1, instead_of=original))

    def test_latest_needs_twelve_and_whole_needs_sixteen(self):
        for client in ("codex", "antigravity"):
            for q, size in (("first", 2800), ("last", 9700)):
                if client == "codex":
                    self.f.ag("question", q)
                    self.f.ag("reply", "x"*size)
                else:
                    self.f.turn(q, "x"*size)
            raw = self.h.chat("#tb", client)
            text = (raw["hookSpecificOutput"]["additionalContext"] if client == "codex"
                    else raw["injectSteps"][0]["userMessage"])
            self.assertGreater(len(text.encode()), 12288)
            self.assertLessEqual(len(text.encode()), 12288 + 1536)
            result = decoded(raw)
            self.assertEqual(questions(result), ["first", "last"])
            self.assertEqual([r["answers"][0]["text"] for r in result["turns"]], ["x"*2800, "x"*9700])
            self.assertNotIn("systemMessage", raw)

    def test_outline_never_trades_complete_final_for_clipped_stage(self):
        from tests import replay_local

        pair = self.pair()
        def event(i, kind, text):
            return turns.Event([0, 100000+i, i, "a"*32], kind, text, at="2026-01-01T00:00:00Z")

        # An earlier stage already has a gap before directory packing. The
        # question and final still fit, even with a reference to that stage.
        series = []
        for i in range(19):
            q = event(2*i, "user", f"Review evidence for result {i}")
            a = event(2*i+1, "assistant", f"Run {i} concluded " + "指标" * 50)
            series.append(turns.Turn([q], [a], a))
        q = event(38, "user", "核对最近一次的结果")
        stage = event(39, "assistant", "阶段" * 484)
        final = event(40, "assistant", "结论" * 961)
        series.append(turns.Turn([q], [stage, final], final))
        stats = Counter()
        replay_local.check_window(pair, series, "codex", stats)
        self.assertEqual(stats["full_question_final"], 1)

    def test_same_report_split_into_stages_preserves_the_final(self):
        # Only the boundaries between stage updates vary. The question, all
        # characters in the answers and the mandatory wire fields stay fixed.
        for count in (1, 2, 4, 6, 7, 8, 10, 15):
            with self.subTest(count=count):
                fixture = DeliveryContract()
                try:
                    fixture.setUp()
                    fixture.check_stages(count)
                finally:
                    fixture.doCleanups()

    def check_stages(self, count):
        f = self.f
        q = "核对下列结论"
        f.ag("question", q)
        text = "".join(f"阶段更新{i:04}" for i in range(171))
        stages = [text[i*len(text)//count:(i+1)*len(text)//count] for i in range(count)]
        final = "结论" + "依据" * 1130 + "例外情况。"
        for a in [*stages, final]:
            f.ag("reply", a)
        out = self.h.chat("【同步】核对进展")
        wire = out["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(wire.encode()), 8192)
        body = decoded(out)
        row = body["turns"][-1]
        self.assertEqual(row["request"]["text"], q)
        self.assertEqual(row["answers"][-1]["text"], final)
        self.assertNotIn("expand_ref", row["answers"][-1])
        self.assertEqual(body["from"], "antigravity")
        # Rebuild the original stage bytes, in order, including the
        # older batch past the eight-answer boundary. No repeated final.
        earlier = row.get("earlier_answer_refs", [])
        self.assertEqual(len(earlier), row.get("earlier_answers", 0))
        self.assertEqual(len(row["refs"]), len(row["answers"]) + 1)
        self.assertIn("gap_hint", body)
        peer = self.pair()
        who = ("codex", f.sid)
        self.assertNotEqual(peer.read, self.h.resolved()["read"])
        delivery.settle(peer, peer.verified(*who))
        saved = copy.deepcopy(peer.read["antigravity"])
        self.assertFalse(copy.deepcopy(peer).resume(who).get("turns"))
        for ref, original in zip(earlier, stages[len(stages) - len(earlier):], strict=True):
            self.assertEqual(peer.expand(who, ref)["text"], original)
        self.assertEqual(peer.read["antigravity"], saved)
        fill = peer.fill(who, bulk=True)
        missing = {ref: a["text"] for r in fill["turns"]
                   for ref, a in zip(r["refs"][1:], r["answers"], strict=True)}
        parts = []
        for r in body["turns"]:
            for ref in r.get("earlier_answer_refs", []):
                parts.append(missing.pop(ref))
            for ref, a in zip(r["refs"][1:], r["answers"], strict=True):
                parts.append(a["text"] + missing.pop(ref, "") + a.get("tail", ""))
        self.assertEqual(parts.pop(), final)
        parts = [*missing.values(), *parts]
        self.assertEqual(parts, stages)
        self.assertEqual(peer.read["antigravity"]["answer"], saved["answer"])
        self.assertEqual(peer.fill(who)["status"], "no_gap")
        self.assertEqual(decoded(self.h.chat("#tb"))["status"], "empty")

    def test_worker_wait_only_shows_new_content_and_holds_the_cursor(self):
        self.waiting()
        before = self.pair().read.copy()
        _, again = self.sync()
        self.assertNotIn("first report", str(again))
        self.assertIn("等待", str(again))
        self.assertEqual(before, self.pair().read)
        self.f.turn("second", "second report")
        _, fresh = self.sync()
        self.assertEqual(questions(decoded(fresh)), ["second"])
        self.assertNotIn("first report", str(fresh))
        self.assertEqual(before, self.pair().read)
        self.f.ag("reply", "checked both\n\n" + marker(fresh))
        self.assertEqual(decoded(self.h.chat("#tb", "antigravity"))["status"], "empty")
        self.assertIn("codex", self.pair().read)

    def sync(self, prompt="【同步】查看进展"):
        event = self.h.ag_input(prompt)
        raw = self.h.invoke(event, "antigravity")
        self.assertTrue(raw)
        return event, raw

    def record(self, packet, *, authentic=True):
        text = packet["injectSteps"][0]["userMessage"]
        if not authentic:
            text = text.replace(marker(packet), "[同步-xxxxxxxx]: #")
        self.f.ag("question", "<USER_REQUEST>" + text + "</USER_REQUEST>", source="SYSTEM_SDK")

    def waiting(self, *, authentic=True, peer_reply=True):
        if peer_reply:
            self.f.turn("first", "first report")
        _, packet = self.sync()
        if peer_reply:
            self.assertEqual(questions(decoded(packet)), ["first"])
        self.record(packet, authentic=authentic)
        self.f.ag("reply", "initial review")
        self.w = test_wait_receipts.WaitReceipts()
        self.w.f = self.f
        self.w.worker = self.w.add_child()
        test_bridge.sql(self.f.adb, "UPDATE conversation_summaries SET status='CASCADE_RUN_STATUS_RUNNING',"
                        " not_fully_idle=1, killed=0 WHERE conversation_id=?", (self.w.worker,))
        self.f.ag("reply", "", tool_calls=[{"name": "invoke_subagent"}])
        self.f.ag("GENERIC", json.dumps({"conversationId": self.w.worker}), source="MODEL")
        self.f.ag("reply", "waiting for review")
        return packet

    def test_several_refreshes_and_cancel_preserve_the_full_range(self):
        self.waiting()
        for i in range(3):
            self.f.turn(f"update-{i}", "new")
            event, data = self.sync("【同步】")
            self.assertEqual(questions(decoded(data)), [f"update-{i}"])
            self.assertFalse(self.h.invoke(event, "antigravity"))
            self.record(data)
            self.f.ag("reply", "still waiting")
            self.assertFalse(self.pair().read)
        self.f.ag("reply", "", status="CANCELED")
        self.assertEqual(questions(decoded(self.sync()[1])), ["first", "update-0", "update-1", "update-2"])

    def test_refresh_without_native_delivery_must_retry(self):
        self.waiting(authentic=False)
        self.assertEqual(questions(decoded(self.sync()[1])), ["first"])

    def test_unrelated_request_cannot_acknowledge_or_extend_the_wait(self):
        original = self.waiting()
        self.f.ag("question", "another task")
        self.f.ag("reply", "other reply\n\n" + marker(original))
        self.assertEqual(questions(decoded(self.sync()[1])), ["first"])
        self.assertFalse(self.pair().read)

    def test_active_worker_with_uncertain_parent_must_not_suppress_the_retry(self):
        self.waiting()
        self.w.missing()
        self.assertEqual(questions(decoded(self.sync()[1])), ["first"])
        self.assertFalse(self.pair().read)

    def test_idle_child_is_not_a_wait(self):
        self.waiting()
        test_bridge.sql(self.f.adb, "UPDATE conversation_summaries SET status='CASCADE_RUN_STATUS_IDLE',"
                        " not_fully_idle=0 WHERE conversation_id=?", (self.w.worker,))
        self.assertEqual(questions(decoded(self.sync()[1])), ["first"])

    def test_stage_leader_can_itself_be_waiting(self):
        self.waiting()
        test_bridge.sql(self.f.adb, "UPDATE conversation_summaries SET status='CASCADE_RUN_STATUS_IDLE',"
                        " not_fully_idle=1 WHERE conversation_id IN (?,?)", (self.f.aid, self.w.worker))
        self.assertIn("等待", str(self.sync()[1]))
        self.f.turn("new", "new details")
        _, fresh = self.sync()
        self.assertEqual(questions(decoded(fresh)), ["new"])
        self.record(fresh)
        self.assertFalse(self.pair().read)
        test_bridge.sql(self.f.adb, "UPDATE conversation_summaries SET not_fully_idle=0 "
                        " WHERE conversation_id=?", (self.w.worker,))
        self.assertEqual(questions(decoded(self.sync()[1])), ["first", "new"])

    def background(self):
        self.waiting()
        f = self.f
        self.w.wake(self.w.worker, "worker reported")
        f.ag("reply", "", tool_calls=[{"name": "run_command"}])
        job = f"{f.aid}/task-{f.step}"
        f.ag("GENERIC", f"Tool is running as a background task with task id: {job}",
             status="RUNNING", source="MODEL")
        f.ag("reply", "waiting for verification")
        test_bridge.sql(f.adb, "UPDATE conversation_summaries SET status='CASCADE_RUN_STATUS_IDLE', "
                        "not_fully_idle=(nesting_depth=0)")
        return job

    def test_inactive_parent_must_not_hold_a_stale_background_task(self):
        self.background()
        test_bridge.sql(self.f.adb, "UPDATE conversation_summaries SET not_fully_idle=0")
        self.assertEqual(questions(decoded(self.sync()[1])), ["first"])
        self.assertFalse(self.pair().read)

    def check_background(self, prompt):
        job = self.background()
        self.assertIn("等待", str(self.sync(prompt)[1]))
        self.f.turn("new", "new details")
        _, fresh = self.sync(prompt)
        self.assertEqual(questions(decoded(fresh)), ["new"])
        self.assertFalse(self.pair().read)
        self.record(fresh)
        self.f.ag("SYSTEM_MESSAGE", f"<SYSTEM_MESSAGE>\n[Message] timestamp=now sender={job} "
                  "priority=MESSAGE_PRIORITY_HIGH content=Task id finished")
        self.f.ag("reply", "confirmed\n\n" + marker(fresh))
        self.assertEqual(decoded(self.sync()[1])["status"], "empty")
        self.assertIn("codex", self.pair().read)

    def test_parent_continues_with_its_own_background_task_after_the_worker(self):
        self.check_background("【同步】查看进展")

    def test_bare_refresh_can_be_confirmed_after_a_background_wake(self):
        self.check_background("#tb")

    def test_interrupted_background_refresh_cannot_confirm_after_unrelated_input(self):
        job = self.background()
        self.f.turn("second", "more")
        _, packet = self.sync()
        self.record(packet)
        self.assertEqual(questions(decoded(packet)), ["second"])
        self.f.ag("question", "something unrelated")
        self.f.ag("SYSTEM_MESSAGE", f"<SYSTEM_MESSAGE>\n[Message] timestamp=now sender={job} "
                  "priority=MESSAGE_PRIORITY_HIGH content=Task id finished")
        self.f.ag("reply", "other work\n\n" + marker(packet))
        self.assertEqual(questions(decoded(self.sync()[1])), ["first", "second"])
        self.assertFalse(self.pair().read)

    def test_busy_flag_alone_never_suppresses_unconfirmed_work(self):
        self.f.turn("first", "old")
        _, packet = self.sync()
        self.record(packet)
        test_bridge.sql(self.f.adb, "UPDATE conversation_summaries SET status='CASCADE_RUN_STATUS_RUNNING', "
                        "not_fully_idle=1")
        self.f.ag("GENERIC", "task id: different/task-1", status="RUNNING", source="MODEL")
        self.assertEqual(questions(decoded(self.sync()[1])), ["first"])
        self.assertFalse(self.pair().read)

    def test_killed_or_unknown_worker_cannot_hold_a_delivery(self):
        for killed, status in ((1, "CASCADE_RUN_STATUS_RUNNING"), (0, "UNKNOWN")):
            with self.subTest(status=status):
                fixture = DeliveryContract()
                try:
                    fixture.setUp()
                    fixture.waiting()
                    test_bridge.sql(fixture.f.adb, "UPDATE conversation_summaries SET status=?, "
                                    "killed=?, not_fully_idle=1 WHERE conversation_id=?",
                                    (status, killed, fixture.w.worker))
                    self.assertEqual(questions(decoded(fixture.sync()[1])), ["first"])
                    self.assertFalse(fixture.pair().read)
                finally:
                    fixture.doCleanups()

    def test_fallback_uses_the_same_wait_and_cancel_policy(self):
        self.waiting()
        self.h.ag_input("【同步】进度")
        with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=self.f.aid):
            self.assertEqual(self.f.cli("resume")["status"], "pending")
            self.assertEqual(self.f.cli("resume")["status"], "delivered")
        self.assertFalse(self.pair().read)
        self.f.ag("reply", "", status="CANCELED")
        self.assertEqual(questions(decoded(self.sync()[1])), ["first"])

    def test_empty_refresh_then_parent_return_can_confirm_the_original(self):
        original = self.waiting()
        self.assertIn("等待", str(self.sync()[1]))
        self.w.wake(self.w.worker, "done\n\n" + marker(original))
        self.assertEqual(decoded(self.h.chat("#tb", "antigravity"))["status"], "empty")
        self.assertIn("codex", self.pair().read)

    def test_worker_return_after_new_updates_confirms_only_the_latest_offer(self):
        self.waiting()
        self.f.turn("second", "second report")
        _, fresh = self.sync()
        self.record(fresh)
        self.assertEqual(questions(decoded(fresh)), ["second"])
        self.f.turn("third", "third report")
        self.w.wake(self.w.worker, "checked both\n\n" + marker(fresh))
        self.assertFalse(self.pair().read)
        self.assertEqual(questions(decoded(self.sync()[1])), ["third"])
        self.assertIn("codex", self.pair().read)

    def test_older_receipt_cannot_commit_a_newer_refresh(self):
        original = self.waiting()
        self.f.turn("new", "updated")
        _, fresh = self.sync()
        self.record(fresh)
        self.w.wake(self.w.worker, "only saw first\n\n" + marker(original))
        test_bridge.sql(self.f.adb, "UPDATE conversation_summaries SET status='CASCADE_RUN_STATUS_IDLE'")
        self.assertEqual(questions(decoded(self.sync()[1])), ["first", "new"])
        self.assertFalse(self.pair().read)

    def test_workspace_switch_on_retry_withholds_the_result(self):
        f = self.f
        f.ag("question", "q")
        f.ag("reply", "protected")
        before = self.h.state.read_bytes()
        scan = turns.scan
        attempts = 0

        def growing(*args, **kwargs):
            nonlocal attempts
            if kwargs.get("routing_only"):
                attempts += 1
                if attempts < 3:
                    if attempts == 2:
                        f.cx("turn_context", cwd=str(f.home / "elsewhere"))
                    raise turns.GrowingLog("append")
            return scan(*args, **kwargs)

        with patch.object(turns, "scan", side_effect=growing), self.assertRaisesRegex(ValueError, "工作区"):
            f.pull()
        self.assertEqual(attempts, 3)
        self.assertEqual(before, self.h.state.read_bytes())

    def test_cancel_after_refresh_restores_every_unconfirmed_batch(self):
        self.waiting()
        self.f.turn("second", "second report")
        self.assertEqual(questions(decoded(self.sync()[1])), ["second"])
        self.f.ag("reply", "", status="CANCELED")
        self.assertFalse(self.pair().read)
        self.assertEqual(questions(decoded(self.sync()[1])), ["first", "second"])

    def test_routing_survives_two_appends_then_rechecks_the_workspace(self):
        self.f.ag("question", "q")
        self.f.ag("reply", "verified")
        original = turns.scan
        calls = []

        def racing(*args, **kw):
            result = original(*args, **kw)
            if kw.get("routing_only"):
                calls.append(1)
                if len(calls) <= 2:
                    self.f.cx("turn_context", cwd=str(self.f.work))
            return result

        with patch.object(turns, "scan", side_effect=racing):
            self.assertIn("verified", str(self.f.pull()))
        self.assertLessEqual(len(calls), 3)

    def test_continuous_appends_remain_retryable_without_cursor_movement(self):
        self.f.ag("question", "q")
        self.f.ag("reply", "available after retry")
        before = self.h.state.read_bytes()
        scan = turns.scan
        attempts = []

        def moving(*args, **kwargs):
            if kwargs.get("routing_only"):
                attempts.append(1)
                raise turns.GrowingLog("growing")
            return scan(*args, **kwargs)

        with patch.object(turns, "scan", side_effect=moving), self.assertRaisesRegex(
                ValueError, binding._RECIPIENT_BUSY):
            self.f.pull()
        self.assertEqual(len(attempts), 3)
        self.assertEqual(before, self.h.state.read_bytes())
        self.assertIn("available after retry", str(self.f.pull()))

    def test_growing_peer_during_paged_fill_crosses_two_appends_but_not_three(self):
        self.f.turn("report", "long " * 7200)
        self.h.chat("【同步】", "antigravity")
        pair = self.pair()
        who = "antigravity", self.f.aid
        delivery.settle(pair, pair.verified(*who))
        first = pair.fill(who, bulk=True)
        token = first["next_range"]
        before = copy.deepcopy(pair.read)
        expected = pair.fill(who, bulk=token)
        row = turns._row
        for limit in (2, 3):
            ends = set()

            def appended(fd, page, number, end, desktop):
                item = row(fd, page, number, end, desktop)
                if page.path == self.f.cpath and fd.tell() == end and len(ends) < limit:
                    ends.add(end)
                    self.f.cx("event_msg", type="token_count")
                return item

            with self.subTest(appends=limit), patch.object(turns, "_row", appended):
                if limit == 2:
                    self.assertEqual(pair.fill(who, bulk=token), expected)
                else:
                    with self.assertRaises(turns.GrowingLog):
                        pair.fill(who, bulk=token)
                self.assertEqual(len(ends), limit)
                self.assertEqual(pair.read, before)
        self.assertEqual(pair.fill(who, bulk=token), expected)
