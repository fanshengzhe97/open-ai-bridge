"""Regression tests for substantive replies to bare sync commands."""
import unittest

from tests import test_bridge, test_handoff
from tests.test_automatic import decoded, questions


_SUBSTANTIVE_ZH = (
    "已核对对端全部意见，核心架构采用临时 stdio App Server 冻结不变。"
    "但实施前必须补两条底线：第一，任务退出或失败时立即清理隔离目录中的 auth.json；"
    "第二，取消 --ephemeral 并在 P0-0 实测 SIGKILL 后 thread/resume 的可恢复性。"
)

_SUBSTANTIVE_LINES = (
    "1. Agree on temporary stdio App Server.\n"
    "2. Scrub codex_home/auth.json on every exit.\n"
    "3. Keep persistent isolated rollout for thread/resume."
)


class BareSyncSubstantiveTests(unittest.TestCase):
    def setUp(self):
        self.h = h = test_handoff.HandoffTests()
        self.addCleanup(h.doCleanups)
        h.setUp()
        self.f = h.f
        self.f.link("--future-only")

    def test_substantive_bare_sync_forwards_both_directions_and_search(self):
        # Codex -> Antigravity
        self.f.turn("【同步】", _SUBSTANTIVE_ZH)
        pulled_ag = decoded(self.h.chat("#tb", "antigravity"))
        self.assertEqual(pulled_ag["status"], "ok")
        self.assertEqual(questions(pulled_ag), ["[同步]"])
        self.assertEqual(pulled_ag["turns"][0]["answers"][0]["text"], _SUBSTANTIVE_ZH)
        self.assertNotIn("[AI-BRIDGE-RECALL]", str(pulled_ag))

        # Recover peer also surfaces it
        rec = self.f.cli("recover", "peer", "--turns", "3", actor=self.f.a)
        self.assertIn("[同步]", questions(rec))
        self.assertIn(_SUBSTANTIVE_ZH, str(rec))

        # Antigravity -> Codex (multi-line substantive threshold)
        self.f.ag("question", "#tb")
        self.f.ag("reply", _SUBSTANTIVE_LINES)
        pulled_cx = decoded(self.h.chat("【同步】", "codex"))
        self.assertEqual(pulled_cx["status"], "ok")
        self.assertEqual(questions(pulled_cx), ["[同步]"])
        self.assertEqual(pulled_cx["turns"][0]["answers"][0]["text"], _SUBSTANTIVE_LINES)

        # Live session lookup with history enabled also surfaces substantive bare-sync reply
        self.f.cli("bind", "--history", actor=self.f.c)
        hit = self.f.cli("search", "thread/resume", "--session", self.f.c)
        self.assertTrue(hit["results"])
        self.assertIn("thread/resume", hit["results"][0]["excerpt"])

    def test_short_ack_bare_sync_remains_control_no_echo(self):
        for ack in ("receipt", "已同步，收到。", "暂无新增，按当前方案继续。"):
            self.f.turn("【同步】", ack)
            self.f.ag("question", "#tb")
            self.f.ag("reply", ack)
        self.assertEqual(decoded(self.h.chat("#tb", "antigravity"))["status"], "empty")
        self.assertEqual(decoded(self.h.chat("#tb", "codex"))["status"], "empty")

    def test_english_receipts_do_not_echo_or_appear_in_review_in_either_direction(self):
        f = self.f
        for ack in ("No changes received yet.", "No changes received", "No new changes have been received yet.",
                    "No changes received from the peer so far.",
                    "NO UPDATES RECEIVED!", "No new messages yet.", "Synced.\nNothing new received yet."):
            f.turn("#tb", ack)
            f.ag("question", "#tb")
            f.ag("reply", ack)
        for side, actor in (("codex", f.c), ("antigravity", f.a)):
            with self.subTest(side=side):
                self.assertEqual(decoded(self.h.chat("#tb", side))["status"], "empty")
                self.assertFalse(f.cli("recover", "peer", actor=actor)["turns"])

    def test_similar_decisions_and_receipts_for_real_tasks_remain_visible(self):
        f = self.f
        rows = (("#tb", "No changes received yet. Block release."),
                ("#tb", "No changes received yet.\nUse plan B."),
                ("#tb", "No changes."),
                ("#tb", "No changes required."),
                ("#tb Check the inbox.", "No changes received yet."))
        for prompt, answer in rows:
            f.turn(prompt, answer)
            f.ag("question", prompt)
            f.ag("reply", answer)
        for actor in (f.c, f.a):
            with self.subTest(actor=actor):
                for result in (f.pull("--turns", "5", actor=actor), f.cli("recover", "peer", actor=actor)):
                    self.assertEqual(questions(result), ["[同步]"] * (len(rows) - 1) + [rows[-1][0]])
                    self.assertEqual([t["answers"][0]["text"] for t in result["turns"]], [a for _, a in rows])
                self.assertEqual(f.pull(actor=actor)["status"], "empty")

    def test_non_sync_pure_controls_stay_excluded_even_with_long_reply(self):
        long_reply = _SUBSTANTIVE_ZH + "\n" + _SUBSTANTIVE_LINES + "\n" + ("详细说明" * 60)
        for cmd in ("#tb 最近5轮", "#tb 重读", "#tb 补读", "【独立】private"):
            self.f.turn(cmd, long_reply)
            self.f.ag("question", cmd)
            self.f.ag("reply", long_reply)
        self.f.ag("question", "/compact")
        self.f.ag("reply", long_reply)
        self.assertEqual(decoded(self.h.chat("#tb", "antigravity"))["status"], "empty")
        self.assertEqual(decoded(self.h.chat("#tb", "codex"))["status"], "empty")

    def test_wait_interleaving_bare_sync_preserves_parent_question_and_receipt(self):
        f = self.f
        f.ag("question", "main analysis task")
        f.ag("reply", "waiting", tool_calls=[dict(name="run_command")])
        f.ag("GENERIC", "Tool is running as a background task with task id: job-bare-1", source="MODEL")
        # Interleaved bare sync while background task is in flight
        f.ag("question", "#tb")
        f.ag("reply", _SUBSTANTIVE_ZH)
        # Background task wakes and completes parent turn
        f.ag("SYSTEM_MESSAGE", "[Message] sender=job-bare-1 content=Task finished", source="SYSTEM")
        f.ag("reply", "parent final analysis result")

        pulled = f.pull()
        self.assertEqual(len(pulled["turns"]), 1)
        self.assertEqual(pulled["turns"][0]["request"]["text"], "main analysis task")
        self.assertIn("parent final analysis result", pulled["turns"][0]["answers"][-1]["text"])

    def test_late_short_corrections_after_substantive_bare_sync_deliver_once(self):
        f = self.f
        f.ag("question", "#tb", step=208)
        f.ag("reply", _SUBSTANTIVE_ZH)
        first = f.pull()
        self.assertEqual(first["status"], "ok")
        self.assertEqual(questions(first), ["[同步]"])

        # Direct short continuation (no new question, no wake notice) must be forwarded once
        f.ag("reply", "撤销上一步")
        second = f.pull()
        self.assertEqual(second["status"], "ok")
        self.assertEqual(questions(second), ["[同步]"])
        self.assertEqual(second["turns"][0]["answers"][-1]["text"], "撤销上一步")
        self.assertEqual(f.pull()["status"], "empty")

        # Second chained short correction also delivers once
        f.ag("reply", "改为方案B")
        third = f.pull()
        self.assertEqual(third["status"], "ok")
        self.assertEqual(third["turns"][0]["answers"][-1]["text"], "改为方案B")
        self.assertEqual(f.pull()["status"], "empty")

    def test_single_short_substantive_verdict_on_bare_sync_is_forwarded(self):
        f = self.f
        f.ag("question", "#tb")
        f.ag("reply", "审核不通过，停止部署")
        pulled_cx = f.pull()
        self.assertEqual(pulled_cx["status"], "ok")
        self.assertEqual(questions(pulled_cx), ["[同步]"])
        self.assertEqual(pulled_cx["turns"][0]["answers"][0]["text"], "审核不通过，停止部署")

        f.turn("【同步】", "审核不通过，停止部署")
        pulled_ag = decoded(self.h.chat("#tb", "antigravity"))
        self.assertEqual(pulled_ag["status"], "ok")
        self.assertEqual(pulled_ag["turns"][0]["answers"][0]["text"], "审核不通过，停止部署")

    def test_peer_search_on_ag_bare_sync_preserves_sync_context_across_modes(self):
        from tests import test_bound_history as bound
        bh = bound.BoundHistoryTests()
        self.addCleanup(bh.doCleanups)
        bh.setUp()
        bh.bind("--backfill", "0")
        bf = bh.f
        for q, a in (
            ("ordinary question", "answerA"),
            ("#tb", "long-keyword " + _SUBSTANTIVE_ZH),
            ("after question", "answerB"),
        ):
            bf.ag("question", q)
            bf.ag("reply", a)
        for opts in ((), ("--cached",), ("--compact",)):
            with self.subTest(opts=opts):
                rows = bh.find("long-keyword", *opts)["results"]
                self.assertEqual(len(rows), 1)
                self.assertTrue(rows[0].get("bare_sync"))
                self.assertEqual([c["excerpt"] for c in rows[0].get("context", [])], ["#tb"])

    def test_range_mismatch_error_guides_recover_peer_relocation(self):
        self.f.ag("question", "first turn")
        self.f.ag("reply", "first reply")
        with self.assertRaisesRegex(ValueError, "补读范围已失效.*recover peer"):
            self.f.cli("expand", "br0-0-0-0.000000000000000000000000", actor=self.f.c)

    def test_bare_sync_subagent_missing_metadata_holds_instead_of_skipping_verdict(self):
        from tests import test_wait_receipts
        for announce in (False, True):
            with self.subTest(announce=announce):
                wr = test_wait_receipts.WaitReceipts()
                self.addCleanup(wr.doCleanups)
                wr.setUp()
                wf = wr.f
                wr.start("#tb", announce=announce)
                wr.wake(wr.worker, "复核失败，停止发布。")
                wr.missing()
                wf.ag("question", "后续问题")
                wf.ag("reply", "后续答案")

                first = wf.pull()
                self.assertTrue(first.get("pending"), first)
                self.assertIn("子任务归属待核实", first.get("notice", ""))
                self.assertNotIn("后续答案", str(first))

                wr.restore()
                after = wf.pull()
                self.assertEqual(after["status"], "ok")
                texts = [a["text"] for t in after["turns"] for a in t["answers"]]
                self.assertIn("复核失败，停止发布。", texts)
                self.assertIn("后续答案", texts)
                self.assertEqual(wf.pull()["status"], "empty")

        # Independent turn launching subagent with missing metadata still stays private
        wr2 = test_wait_receipts.WaitReceipts()
        self.addCleanup(wr2.doCleanups)
        wr2.setUp()
        wr2.start("【独立】不分享", announce=False)
        wr2.wake(wr2.worker, "私密子任务结果")
        wr2.missing()
        wr2.f.ag("question", "公开问题")
        wr2.f.ag("reply", "公开答案")
        out2 = wr2.f.pull()
        self.assertEqual(out2["status"], "ok")
        self.assertNotIn("pending", out2)
        self.assertNotIn("私密子任务结果", str(out2))
        self.assertIn("公开答案", str(out2))

    def test_multiline_pure_ack_no_echo_while_mixed_substantive_forwards(self):
        for ack in ("已同步。\n暂无新增。", "已同步，暂无新消息。", "已同步。\n对端无新进展。"):
            self.f.turn("【同步】", ack)
            self.f.ag("question", "#tb")
            self.f.ag("reply", ack)
        self.assertEqual(decoded(self.h.chat("#tb", "antigravity"))["status"], "empty")
        self.assertEqual(decoded(self.h.chat("#tb", "codex"))["status"], "empty")

        self.f.ag("question", "#tb")
        self.f.ag("reply", "已同步。\n审核不通过，停止部署。")
        pulled = decoded(self.h.chat("#tb", "codex"))
        self.assertEqual(pulled["status"], "ok")
        self.assertIn("审核不通过，停止部署。", pulled["turns"][0]["answers"][0]["text"])

    def test_delivered_bare_sync_citation_survives_later_tool_call_and_new_turn(self):
        f = self.f
        f.ag("question", "#tb")
        f.ag("reply", "阶段一结论，发现严重问题，请停止发布。")
        first = f.pull()
        self.assertEqual(first["status"], "ok")
        ref = first["turns"][0]["refs"][-1]
        self.assertIn("严重问题", f.cli("expand", ref, actor=f.c)["text"])

        f.ag("reply", "internal tool call", tool_calls=[{"name": "run_command"}])
        after_tool = f.cli("expand", ref, actor=f.c)
        self.assertIn("严重问题", after_tool["text"])
        self.assertTrue(after_tool.get("progress"))

        f.ag("question", "后来任务")
        f.ag("reply", "后来答案")
        after_later = f.cli("expand", ref, actor=f.c)
        self.assertIn("严重问题", after_later["text"])
        self.assertTrue(after_later.get("progress"))
        later = f.pull()
        self.assertEqual(questions(later), ["后来任务"])
        self.assertEqual(f.pull()["status"], "empty")

    def test_peer_search_bare_sync_label_only_on_actual_bare_sync_turns(self):
        from tests import test_bound_history as bound
        bh = bound.BoundHistoryTests()
        self.addCleanup(bh.doCleanups)
        bh.setUp()
        bh.bind("--backfill", "0")
        bf = bh.f
        bf.ag("question", "普通问题Alpha")
        bf.ag("reply", "normal-unique-alpha 分析依据与实际结论")
        bf.ag("question", "#tb")
        bf.ag("reply", "bare-unique-beta 审核结论与依据")
        norm_hit = bh.find("normal-unique-alpha")["results"][0]
        bare_hit = bh.find("bare-unique-beta")["results"][0]
        self.assertNotIn("bare_sync", norm_hit)
        self.assertTrue(bare_hit.get("bare_sync"))

    def test_bare_sync_answer_followed_by_tool_and_next_question_stays_recoverable_and_backfills(self):
        f = self.f
        f.ag("question", "#tb")
        f.ag("reply", "复核发现严重回归，阻断发布。")
        f.ag("reply", "cleanup tool", tool_calls=[{"name": "manage_subagents"}])
        f.ag("question", "后续新任务")
        f.ag("reply", "已收到新任务。")

        pulled = f.pull()
        self.assertEqual(pulled["status"], "ok")
        all_answers = [a["text"] for t in pulled["turns"] for a in t["answers"]]
        self.assertIn("复核发现严重回归，阻断发布。", all_answers)
        self.assertIn("已收到新任务。", all_answers)

        for side, target in ((f.c, "peer"), (f.a, "local")):
            rec = f.cli("recover", target, "--turns", "5", actor=side)
            rec_answers = [a["text"] for t in rec["turns"] for a in t["answers"]]
            self.assertIn("复核发现严重回归，阻断发布。", rec_answers)

        # Ordinary Q1 -> A1 -> tool -> Q2 is backfilled by bind --backfill instead of skipped
        f.ag("question", "普通问题回填测试")
        f.ag("reply", "普通答案回填正文")
        f.ag("reply", "post tool", tool_calls=[{"name": "update_focus"}])
        f.ag("question", "触发绑定轮")
        f.cli("bind", "--replace", "--backfill", "2", actor=f.a)
        pulled_bf = f.pull("--turns", "5")
        bf_answers = [a["text"] for t in pulled_bf.get("turns", []) for a in t["answers"]]
        self.assertIn("普通答案回填正文", bf_answers)

    def test_multi_subagent_and_background_interleaved_return_preserves_first_verdict(self):
        from tests import test_wait_receipts

        # 1. Exact Codex R5 matrix: bare #tb / 【同步】 spawns two verified subagents,
        # child 1 returns -> negative verdict -> wait tool -> user asks new question -> child 2 returns
        for cmd in ("#tb", "【同步】"):
            with self.subTest(cmd=cmd):
                wr = test_wait_receipts.WaitReceipts()
                self.addCleanup(wr.doCleanups)
                wr.setUp()
                wf = wr.f
                other = wr.add_child()
                wr.start(cmd, other=other, announce=False)
                wr.wake(wr.worker, "第一项复核不通过，停止发布。")
                wf.ag("reply", "waiting for second child", tool_calls=[{"name": "wait"}])
                wf.ag("question", "后续问题")
                wf.ag("reply", "后续答案")
                wr.wake(other, "第二项通过。")

                pulled = wf.pull()
                self.assertEqual(pulled["status"], "ok")
                texts = [a["text"] for t in pulled["turns"] for a in t["answers"]]
                self.assertIn("第一项复核不通过，停止发布。", texts)
                self.assertIn("后续答案", texts)
                self.assertIn("第二项通过。", texts)
                self.assertEqual(wf.pull()["status"], "empty")

                rec_peer = wf.cli("recover", "peer", "--turns", "5", actor=wf.c)
                rec_texts = [a["text"] for t in rec_peer["turns"] for a in t["answers"]]
                self.assertIn("第一项复核不通过，停止发布。", rec_texts)
                self.assertIn("第二项通过。", rec_texts)

        # 2. Reading right after new question BEFORE child 2 returns delivers first verdict once, then child 2 once
        wr2 = test_wait_receipts.WaitReceipts()
        self.addCleanup(wr2.doCleanups)
        wr2.setUp()
        wf2 = wr2.f
        other2 = wr2.add_child()
        wr2.start("#tb", other=other2, announce=False)
        wr2.wake(wr2.worker, "第一项复核不通过，停止发布。")
        wf2.ag("reply", "waiting", tool_calls=[{"name": "wait"}])
        wf2.ag("question", "插问")
        wf2.ag("reply", "插问回复")
        first = wf2.pull()
        t1 = [a["text"] for t in first["turns"] for a in t["answers"]]
        self.assertIn("第一项复核不通过，停止发布。", t1)
        self.assertIn("插问回复", t1)
        wr2.wake(other2, "第二项通过。")
        second = wf2.pull()
        t2 = [a["text"] for t in second["turns"] for a in t["answers"]]
        self.assertEqual(t2, ["第二项通过。"])
        self.assertEqual(wf2.pull()["status"], "empty")

        # 3. Bare #tb with a background run_command still pending when user asks a new question
        wr3 = test_wait_receipts.WaitReceipts()
        self.addCleanup(wr3.doCleanups)
        wr3.setUp()
        wf3 = wr3.f
        wf3.ag("question", "#tb")
        wf3.ag("reply", "", tool_calls=[{"name": "run_command"}])
        wf3.ag("GENERIC", "Tool is running as a background task with task id: conv/task-77\n", source="MODEL")
        wf3.ag("reply", "后台巡检已发现异常，暂停发布。")
        wf3.ag("reply", "check status", tool_calls=[{"name": "manage_task"}])
        wf3.ag("question", "另一个问题")
        wf3.ag("reply", "另一个答复")
        out3 = wf3.pull()
        t3 = [a["text"] for t in out3["turns"] for a in t["answers"]]
        self.assertIn("后台巡检已发现异常，暂停发布。", t3)
        self.assertIn("另一个答复", t3)
        rec3 = wf3.cli("recover", "peer", "--turns", "5", actor=wf3.c)
        self.assertIn("后台巡检已发现异常，暂停发布。", [a["text"] for t in rec3["turns"] for a in t["answers"]])

    def test_verbatim_empty_sync_notices_do_not_echo_while_substantive_suffix_forwards(self):
        notices = (
            "对端暂无新增问答，可用 [同步] 最近5轮 回看。",
            "对端暂无新增问答。仅可回看此绑定已授权的问答。",
            "对端暂无新增问答。此绑定仅共享起点之后的问答。",
            "暂无新增的配对问答。重启后的独立答复需单独核对。",
        )
        for notice in notices:
            self.f.turn("#tb", notice)
            self.f.ag("question", "#tb")
            self.f.ag("reply", notice)
        self.assertEqual(decoded(self.h.chat("#tb", "antigravity"))["status"], "empty")
        self.assertEqual(decoded(self.h.chat("#tb", "codex"))["status"], "empty")

        # Substantive decision appended after empty-sync notice MUST still forward
        self.f.ag("question", "#tb")
        self.f.ag("reply", "对端暂无新增问答。但复核发现严重问题，停止发布。")
        pulled = decoded(self.h.chat("#tb", "codex"))
        self.assertEqual(pulled["status"], "ok")
        self.assertIn("停止发布", pulled["turns"][0]["answers"][0]["text"])

    def test_multi_subagent_user_interjection_full_order_permutations(self):
        from tests import test_wait_receipts

        cases = (
            ("before_both", ("第一项复核不通过，停止发布。", "第二项通过。"), "#tb", "wait", False),
            ("before_both", ("第一项通过。", "第二项复核不通过，停止发布。"), "【同步】", "run_command", False),
            ("before_both", ("第一项复核不通过，停止发布。", "第二项通过。"), "#tb", "wait", True),
            ("between", ("第一项复核不通过，停止发布。", "第二项通过。"), "#tb", "wait", False),
            ("between", ("第一项通过。", "第二项复核不通过，停止发布。"), "【同步】", "run_command", True),
            ("after_both", ("第一项复核不通过，停止发布。", "第二项通过。"), "#tb", "wait", False),
            ("twice", ("第一项复核不通过，停止发布。", "第二项通过。"), "【同步】", "wait", True),
        )
        for timing, (v1, v2), cmd, mid_tool, read_early in cases:
            with self.subTest(timing=timing, v1=v1[:6], cmd=cmd, mid_tool=mid_tool, read_early=read_early):
                wr = test_wait_receipts.WaitReceipts()
                self.addCleanup(wr.doCleanups)
                wr.setUp()
                wf = wr.f
                other = wr.add_child()
                wr.start(cmd, other=other, announce=False)

                delivered: list[str] = []

                def _pull_collect() -> None:
                    out = wf.pull()
                    if out["status"] == "ok":
                        delivered.extend(a["text"] for t in out["turns"] for a in t["answers"])

                if timing in ("before_both", "twice"):
                    wf.ag("question", "提前插问")
                    wf.ag("reply", "提前插问回复")

                wr.wake(wr.worker, v1)
                wf.ag("reply", "waiting for sibling", tool_calls=[{"name": mid_tool}])

                if timing in ("between", "twice"):
                    wf.ag("question", "中间插问")
                    wf.ag("reply", "中间插问回复")

                if read_early:
                    _pull_collect()

                wr.wake(other, v2)

                if timing == "after_both":
                    wf.ag("question", "事后追问")
                    wf.ag("reply", "事后追问回复")

                _pull_collect()
                # Repeated pull must be empty (no duplicates)
                self.assertEqual(wf.pull()["status"], "empty")
                # Both verdicts delivered EXACTLY once and in chronological order
                self.assertEqual(delivered.count(v1), 1, f"delivered={delivered}")
                self.assertEqual(delivered.count(v2), 1, f"delivered={delivered}")
                self.assertLess(delivered.index(v1), delivered.index(v2), f"delivered={delivered}")

                # Both verdicts remain visible in recover peer and recover local
                for side, target in ((wf.c, "peer"), (wf.a, "local")):
                    rec = wf.cli("recover", target, "--turns", "8", actor=side)
                    rec_texts = [a["text"] for t in rec["turns"] for a in t["answers"]]
                    self.assertIn(v1, rec_texts)
                    self.assertIn(v2, rec_texts)

        # Control 1: pure ack during segmented child wake stays filtered
        wr_ack = test_wait_receipts.WaitReceipts()
        self.addCleanup(wr_ack.doCleanups)
        wr_ack.setUp()
        wf_ack = wr_ack.f
        other_ack = wr_ack.add_child()
        wr_ack.start("#tb", other=other_ack, announce=False)
        wf_ack.ag("question", "插问A")
        wf_ack.ag("reply", "插问回复A")
        wr_ack.wake(wr_ack.worker, "已同步，收到。")
        wf_ack.ag("reply", "waiting", tool_calls=[{"name": "wait"}])
        wr_ack.wake(other_ack, "第二项通过。")
        out_ack = wf_ack.pull()
        ack_texts = [a["text"] for t in out_ack["turns"] for a in t["answers"]]
        self.assertNotIn("已同步，收到。", ack_texts)
        self.assertIn("第二项通过。", ack_texts)

        # Control 2: cancelled turn with issue is not falsely promoted
        wr_can = test_wait_receipts.WaitReceipts()
        self.addCleanup(wr_can.doCleanups)
        wr_can.setUp()
        wf_can = wr_can.f
        wf_can.ag("question", "#tb")
        wf_can.ag("reply", "草稿结论，后被取消")
        wf_can.ag("ERROR_MESSAGE", "cancelled by user", source="SYSTEM", status="CANCELED")
        wf_can.ag("question", "后续正常问题")
        wf_can.ag("reply", "后续正常答复")
        out_can = wf_can.pull()
        can_texts = [a["text"] for t in out_can["turns"] for a in t["answers"]]
        self.assertNotIn("草稿结论，后被取消", can_texts)
        self.assertIn("后续正常答复", can_texts)


if __name__ == "__main__":
    unittest.main()
