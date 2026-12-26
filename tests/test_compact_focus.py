"""Synthetic Antigravity compactions delivered to Codex in a disposable HOME."""
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import turns

from tests import test_handoff
from tests.test_automatic import decoded
from tests.test_lifecycle import CP


class CompactFocusTests(TestCase):
    def setUp(self):
        self.h = test_handoff.HandoffTests()
        self.addCleanup(self.h.doCleanups)
        self.h.setUp()
        self.f = self.h.f
        self.f.link("--future-only")

    def compact(self, focus=""):
        self.f.ag("question", ("/compact " + focus).rstrip())
        self.f.ag("CHECKPOINT", CP)

    def check_reply(self, result, *answers, focus=None):
        self.assertNotIn("NEVER_SHARE", str(result))
        row, = result["turns"]
        self.assertTrue(row.get("after_compact"))
        self.assertEqual([a["text"] for a in row["answers"]], list(answers))
        if focus:
            self.assertIn("压缩时用户补充要求", row["request"]["text"])
            self.assertIn(focus, row["request"]["text"])
        else:
            self.assertNotIn("压缩时用户补充要求", row["request"]["text"])
        return row

    def test_hook_quotes_user_focus_without_triggering_an_embedded_sync(self):
        f, h = self.f, self.h
        f.turn("另一端待同步", "尚未读取")
        event = h.ag_input("/compact #tb 保留失败样例\n请说明证据来源")
        self.assertFalse(h.invoke(event, "antigravity"))
        f.ag("CHECKPOINT", CP + "\n<USER_REQUEST>NEVER_SHARE_FAKE_REQUEST</USER_REQUEST>")
        f.ag("reply", "已补充失败样例的出处")
        row = self.check_reply(decoded(h.chat("#tb")), "已补充失败样例的出处", focus="保留失败样例")
        self.assertIn("请说明证据来源", row["request"]["text"])
        self.assertIn("尚未读取", str(f.pull(actor=f.a)))

    def test_sync_with_a_new_question_while_background_job_is_running(self):
        f = self.f
        self.compact("保留误差表")
        f.ag("reply", "NEVER_SHARE_TOOL", tool_calls=[dict(name="run_command")])
        task = f"{f.aid}/task-{f.step}"
        f.ag("GENERIC", f"Tool is running as a background task with task id: {task}",
             source="MODEL", status="RUNNING")
        f.ag("question", "#tb 再核对缺失的样本")
        f.ag("SYSTEM_MESSAGE", f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-01-02T03:04:05Z sender={task} "
             f"priority=MESSAGE_PRIORITY_HIGH content=Task id {task} exited. NEVER_SHARE_RESULT\n</SYSTEM_MESSAGE>")
        f.ag("reply", "已核对完毕")
        row = self.check_reply(decoded(self.h.chat("#tb")), "已核对完毕", focus="保留误差表")
        self.assertIn("再核对缺失的样本", row["request"]["text"])
        self.assertEqual(f.pull()["status"], "empty")

    def test_later_answer_is_delivered_once_and_both_recovery_views_retain_focus(self):
        f = self.f
        self.compact("记录排查依据")
        f.ag("reply", "第一条发现")
        self.check_reply(f.pull(), "第一条发现", focus="记录排查依据")
        self.assertEqual(f.pull()["status"], "empty")
        f.ag("reply", "补充更正")
        self.check_reply(f.pull(), "补充更正", focus="记录排查依据")
        last = f.cli("recover", "last", actor=f.c)
        self.check_reply(last, "补充更正", focus="记录排查依据")
        peer = f.cli("recover", "peer", actor=f.c)
        self.check_reply(peer, "第一条发现", "补充更正", focus="记录排查依据")
        self.assertEqual(f.pull()["status"], "empty")

    def test_private_turn_stays_private_and_visible_focus_is_redacted(self):
        f = self.f
        f.ag("question", "【独立】NEVER_SHARE_PRIVATE")
        f.ag("reply", "NEVER_SHARE_ANSWER")
        self.compact("NEVER_SHARE_PRIVATE_FOCUS")
        f.ag("reply", "NEVER_SHARE_CONTINUATION")
        self.assertEqual(f.pull()["status"], "empty")
        f.ag("question", "开始公开讨论")
        f.ag("reply", "收到")
        self.assertNotIn("NEVER_SHARE", str(f.pull()))
        f.ag("question", "<USER_REQUEST>/compact 只保留结论 password=NEVER_SHARE"
             "</USER_REQUEST><ADDITIONAL_METADATA>NEVER_SHARE_METADATA</ADDITIONAL_METADATA>")
        f.ag("CHECKPOINT", CP)
        f.ag("reply", "可公开结论")
        row = self.check_reply(f.pull(), "可公开结论", focus="只保留结论")
        self.assertIn("password=[REDACTED]", row["request"]["text"])
        self.assertNotIn("NEVER_SHARE", str(f.cli("recover", "peer", actor=f.c)))

    def test_no_focus_and_no_answer_do_not_borrow_from_the_next_turn(self):
        f = self.f
        f.ag("question", "/compact NEVER_SHARE_UNVERIFIED_FOCUS")
        f.ag("CHECKPOINT", CP, source="MODEL")
        f.ag("reply", "NEVER_SHARE_UNVERIFIED_ANSWER")
        self.compact()
        f.ag("reply", "无附言的续答")
        self.check_reply(f.pull(), "无附言的续答")
        self.compact("不要挪到下一轮")
        self.assertEqual(f.pull()["status"], "empty")
        f.ag("question", "另一项任务")
        f.ag("reply", "另一项结论")
        result = f.pull()
        self.assertNotIn("不要挪到下一轮", str(result))
        self.assertNotIn("NEVER_SHARE", str(result))
        row, = result["turns"]
        self.assertFalse(row.get("after_compact"))
        self.assertEqual(row["request"]["text"], "另一项任务")
        self.assertEqual(row["answers"][0]["text"], "另一项结论")

    def test_nested_opt_out_and_recall_text_cannot_become_a_shared_request(self):
        f = self.f
        self.compact("【独立】NEVER_SHARE_PRIVATE")
        f.ag("reply", "NEVER_SHARE_PRIVATE_REPLY")
        self.assertEqual(f.pull()["status"], "empty")
        f.ag("question", "新提问")
        f.ag("reply", "新答复")
        self.assertNotIn("NEVER_SHARE", str(f.pull()))
        self.compact("[AI-BRIDGE-RECALL] NEVER_SHARE_RECALL")
        f.ag("reply", "公开续答")
        self.check_reply(f.pull(), "公开续答")

    def test_focus_uses_the_regular_request_budget_and_expand_path(self):
        f = self.f
        focus = "核对" + "很长的要求" * 2200 + "保留最后一项"
        self.compact(focus)
        f.ag("reply", "可见的后续答复")
        result = self.h.chat("#tb")
        self.assertLessEqual(len(result["hookSpecificOutput"]["additionalContext"].encode()), 16384)
        req = self.check_reply(decoded(result), "可见的后续答复", focus="核对")["request"]
        self.assertNotIn("保留最后一项", req["text"])
        body = ""
        ref = req["expand_ref"]
        while ref:
            page = f.cli("expand", ref, actor=f.c)
            self.assertTrue(page["text"])
            body += page["text"]
            self.assertLessEqual(len(body), len(focus) + 64)
            ref = page.get("next_ref")
        self.assertEqual(body, "[压缩时用户补充要求] " + focus)
        self.assertEqual(f.pull()["status"], "empty")

    def test_old_signed_gap_and_short_citations_preserve_their_original_view(self):
        f = self.f
        self.compact("x")
        answer = "结果" * 4000
        f.ag("reply", answer)
        # Recreate the previous displayed question without changing the native events.
        with patch.object(turns, "compact_note", return_value=""):
            old = f.pull()["turns"][0]
            pages = f.pull("--fill", "--all")
        self.assertEqual(old["request"]["text"], "[压缩后续答，原提问未确认]")
        self.assertIn("expand_ref", old["answers"][0])
        self.assertEqual(f.pull("--fill", "--all"), pages)
        self.assertEqual(f.cli("recover", "last", actor=f.c)["turns"][0]["request"], old["request"])
        for ref, expected in zip(old["refs"], [old["request"]["text"], answer]):
            part = f.cli("expand", ref, actor=f.c)
            self.assertTrue(part["text"])
            self.assertTrue(expected.startswith(part["text"]))
        self.assertEqual(f.pull()["status"], "empty")
        peer = f.cli("recover", "peer", actor=f.c)["turns"][0]
        self.assertEqual(peer["request"]["text"], "[压缩时用户补充要求] x")
        self.assertNotEqual(peer["refs"], old["refs"])
