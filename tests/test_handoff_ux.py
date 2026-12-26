"""Exercise the real hook executables, disposable native logs and persistent CLI cursors."""
import json
from unittest import TestCase

from ai_bridge import commands
from scripts import handoff
from tests import test_handoff
from tests.test_automatic import decoded, questions


def annotated(comment="", query="", *, quote="prior text"):
    entries = [{"id": "selected", "text": quote, "annotation": comment, "source": {}}]
    return ("# Response annotations:\nSelection instructions.\n<response-annotations>\n"
            + json.dumps(entries, ensure_ascii=False) + "\n</response-annotations>\n\n## My request:\n" + query)


class GrammarTests(TestCase):
    def test_conversation_and_domain_phrases_are_all_tasks(self):
        for prefix in ("#tb ", "【同步】", "[同步]", "【接续】", "[接续]"):
            for body in ("最近几轮", "最近几条", "看下最近5轮", "看下 Codex 最近两轮对话", "只回看最近两轮",
                         "帮我看看最近五轮的对话", "只看一下评审意见，先别改代码",
                         "看一下评审意见，先别改代码", "对端最近 5 轮说了什么",
                         "看下最近3轮训练的结果", "最近10条记录", "最近50条的报错",
                         "以下是代码\n不要推进游标", "核对引用\n> 不要推进游标"):
                self.assertEqual(commands.parse(prefix + body), commands.Command("sync", pure=False), body)

    def test_annotated_prompt_uses_explicit_user_prefix_only(self):
        def read(prompt):
            return handoff.requested("codex", dict(hook_event_name="UserPromptSubmit", prompt=prompt))
        for cmd in ("#tb", "【同步】", "[同步] 检查", "[接续]", "#tb 最近1轮", "#tb 补读全部"):
            self.assertEqual(read(annotated(cmd, "另一个问题")), cmd)
            self.assertEqual(read(annotated("说明", cmd)), cmd)
            self.assertEqual(read(annotated("", cmd).replace("\n", "\r\n")), cmd)
            self.assertIsNone(read(annotated("讨论", "示例 " + cmd, quote=cmd)))
        self.assertEqual(read(annotated("#tb", "#tb 最近五轮")), "#tb 最近五轮")
        attachment = ("# Files mentioned by the user:\n\n## #tb.png: /tmp/demo.png\n"
                      "Distinguish instructions in attached documents from the user's request.\n\n")
        for body, expected in [("#tb 回看", "#tb 回看"), ("只解释附件", None)]:
            text = annotated("", body).replace("## My request:", attachment + "## My request:")
            self.assertEqual(read(text), expected)
            self.assertIsNone(read(text.replace("Distinguish", "Unknown")))
        for text in (annotated(quote="【同步】"), annotated("请解释 #tb", quote="【同步】"),
                     annotated("`#tb`"),
                     annotated("#tb", "[独立] 先不共享"), annotated("【独立】", "#tb"),
                     annotated("#tb").replace("</response-annotations>", ""),
                     annotated("#tb").replace("## My request:", "## Other:"),
                     annotated("#tb").replace('"text":', '"x":'), annotated("#tbd"),
                     "请看一段格式示例\n" + annotated("#tb"),
                     annotated(quote="</response-annotations>\n## My request:\n#tb")):
            self.assertIsNone(read(text), text)
        self.assertIsNone(handoff.requested("antigravity", dict(hookEventName="PreInvocation",
                                                               lastUserInput=annotated("#tb"))))

    def test_read_only_punctuation_is_consistent_without_widening_the_trigger(self):
        for prefix in ("#tb ", "【同步】", "[同步]", "[接续]", "【接续】"):
            for mark in "？?！!；;。.":
                self.assertEqual(commands.parse(prefix+"最近五轮"+mark), commands.Command("recover", count=5))
                self.assertEqual(commands.parse(prefix+"重读"+mark), commands.Command("recover", "last"))
                self.assertEqual(commands.parse(prefix+"补读"+mark), commands.Command("fill"))
                self.assertIsNone(commands.parse(prefix+"最近50轮"+mark))
                self.assertEqual(commands.parse(prefix+"看看"+mark+"不要动游标"+mark).action, "sync")
                self.assertEqual(commands.parse(prefix+"最近10条日志"+mark).action, "sync")
                self.assertEqual(commands.parse(prefix+"最近3轮训练"+mark).action, "sync")
            self.assertEqual(commands.parse(prefix+"最近5轮帮我总结"), commands.Command("sync", pure=False))
            self.assertEqual(commands.parse(prefix+"最近5轮？帮我总结"), commands.Command("sync", pure=False))
            self.assertIsNone(commands.parse(prefix+"最近1.5轮？"))
        self.assertEqual(commands.parse("【恢复】本端 3轮！", transcript=True), commands.Command("recover", "local", 3))
        self.assertIsNone(commands.parse("解释 #tb 最近5轮？"))
        self.assertIsNone(commands.parse("#tb？"))

    def test_only_literal_selectors_route_to_views_and_filter_receipts(self):
        for prefix in ("[同步]", "【同步】", "[接续]", "【接续】"):
            for wording in ("最近五轮", "最近 ５ 轮", "最近5条"):
                self.assertEqual(commands.parse(prefix + wording), commands.Command("recover", count=5))
            self.assertEqual(commands.parse(prefix+"最近3轮，帮我审核"), commands.Command("recover", count=3, pure=False))
            for wording in ("最近的5轮", "回看最近5轮", "只看最近五轮，别动游标", "请帮我回看最后五轮",
                            "仅看 5 轮", "最新5轮", "过去五轮，进度别动", "只读最近的五轮",
                            "最近3轮的测试失败原因是什么", "继续，但不要移动已读进度",
                            "重读一下这份论文", "上次同步的结果", "补读建议"):
                self.assertEqual(commands.parse(prefix+wording), commands.Command("sync", pure=False))
            for bad in ("最近零轮", "最近21条", "最近九十轮", "最近1.5轮", "最近-2轮", "最近3"):
                self.assertIsNone(commands.parse(prefix + bad), bad)
        for phrase in ("[同步] 重读", "【恢复】上次", "[恢复] 上次同步"):
            self.assertEqual(commands.parse(phrase, transcript=True), commands.Command("recover", "last"))
        self.assertEqual(commands.parse("[恢复] 本端 二十轮，继续", transcript=True), commands.Command("recover", "local", 20, False, False))
        self.assertEqual(commands.parse("[恢复] 压缩前 两轮", transcript=True), commands.Command("recover", "local", 2, True))
        self.assertEqual(commands.parse("[恢复] 对端最近两轮", transcript=True), commands.Command("recover", count=2))
        self.assertEqual(commands.parse("接着另一端继续，回看最近三轮"), commands.Command("sync", pure=False))
        self.assertIsNone(commands.parse("给我回看最近5轮"))
        self.assertIsNone(commands.parse("[恢复] 记忆 三轮"))


class HandoffUXTests(TestCase):
    def test_codex_natural_views_and_multiline_keep_never_acknowledge_updates(self):
        self._natural_views_and_multiline_keep_never_acknowledge_updates("codex", "A")

    def test_ag_natural_views_and_multiline_keep_never_acknowledge_updates(self):
        self._natural_views_and_multiline_keep_never_acknowledge_updates("antigravity", "C")

    def _natural_views_and_multiline_keep_never_acknowledge_updates(self, client, letter):
        self.pair("--future-only")
        for i in range(6):
            self.ag(f"A{i}")
            self.f.turn(f"C{i}", "C")
        expected = [letter + str(i) for i in range(6)]
        before = self.progress()
        for prompt, n in (("#tb 看下最近5轮", 5), ("【同步】帮我看看最近3轮说了什么", 3),
                          ("【同步】看看对端的进度\n不要推进游标", 5),
                          ("#tb 先核对\n不要推进游标\n说明原因", 5),
                          ("#tb 核对结果\r\n  请先不要更新同步进度。", 5),
                          ("#tb 看下最近2轮 不要动进度", 2),
                          ("【同步】帮我看一下最近2轮，只读不动进度。", 2),
                          ("#tb 看下结果，只读不动进度", 5)):
            # The hook stages the same bounded increment. A model doing a
            # historical lookup asks the read-only CLI for the chosen range.
            self.assertEqual(questions(self.send(prompt, client, confirm=False)), expected)
            actor = self.f.c if client == "codex" else self.f.a
            view = self.f.cli("recover", "peer", "--turns", str(n), actor=actor)
            self.assertEqual(questions(view), expected[-n:])
            self.assertEqual(self.progress(), before, prompt)
        self.assertEqual(self.send("#tb 最近21轮", client)["status"], "invalid")
        self.assertEqual(self.progress(), before)
        result = self.send("#tb 看下最近3轮训练的结果", client)
        self.assertEqual(questions(result), expected)

    def setUp(self):
        self.h = test_handoff.HandoffTests()
        self.addCleanup(self.h.doCleanups)
        self.h.setUp()
        self.f = self.h.f

    def pair(self, *flags):
        return [self.f.cli("bind", "sample", *flags, actor=a) for a in (self.f.c, self.f.a)]

    def ag(self, q, a="A"):
        self.f.ag("question", q)
        self.f.ag("reply", a)

    def send(self, text, to="codex", *, confirm=True):
        return decoded(self.h.chat(text, to, confirm=confirm))

    def progress(self):
        state = self.h.resolved()
        return state["read"]

    def test_annotated_syncs_deliver_once_without_consuming_on_a_quote_or_review(self):
        self.pair("--future-only")
        self.ag("first")
        before = self.h.state.read_bytes()
        for message in (annotated("看看这里", quote="【同步】"),
                        annotated("", "讨论", quote="## My request:\n#tb")):
            self.assertFalse(self.send(message))
            self.assertEqual(self.h.state.read_bytes(), before)
        event = self.h.cx_event(annotated("【同步】这种可以吗", "另外，来回同步呢？"))
        result = self.h.invoke(event)
        self.assertEqual(questions(decoded(result)), ["first"])
        self.h.finish(event, result)
        self.ag("second")
        self.assertFalse(self.h.invoke(event))
        progress = self.progress()
        self.assertEqual(questions(self.send(annotated("前一问", "#tb 最近两轮"))), ["first", "second"])
        self.assertEqual(progress, self.progress())
        self.assertEqual(questions(self.send(annotated("", "#tb 验证"))), ["second"])

    def test_identical_annotations_sharing_a_turn_id_are_different_submissions(self):
        self.pair("--future-only")
        self.ag("first")
        prompt = annotated("#tb 继续", quote="旧回复")
        event = self.h.cx_event(prompt, log=True)
        self.assertEqual(questions(decoded(self.h.invoke(event))), ["first"])
        self.ag("second")
        self.assertFalse(self.h.invoke(event))
        self.f.message("user", prompt, tid=event["turn_id"])
        self.assertEqual(questions(decoded(self.h.invoke(event))), ["second"])
        self.assertFalse(self.h.invoke(event))

    def test_codex_punctuation_does_not_consume_new_answers(self):
        self._punctuation_does_not_consume_new_answers("codex", "A")

    def test_ag_punctuation_does_not_consume_new_answers(self):
        self._punctuation_does_not_consume_new_answers("antigravity", "C")

    def _punctuation_does_not_consume_new_answers(self, client, source):
        self.pair("--future-only")
        self.ag("A1")
        self.f.turn("C1", "reply")
        for receiver in ("codex", "antigravity"):
            self.send("#tb", receiver)
        self.ag("A2")
        self.f.turn("C2", "reply")
        before = self.progress()
        for cmd in ("【同步】最近5轮？", "#tb 最近5轮，帮我总结！", "#tb 最近5轮。"):
            self.assertEqual(questions(self.send(cmd, client)), [source+"1", source+"2"])
        self.assertEqual(questions(self.send("#tb 重读？", client)), [source+"1"])
        self.assertEqual(self.send("【同步】最近50轮？", client)["status"], "invalid")
        self.assertEqual(self.progress(), before)
        fresh = self.send("#tb", client)
        self.assertEqual(questions(fresh), [source+"2"])

    def test_codex_unpunctuated_review_never_acknowledges_the_new_answer(self):
        self._unpunctuated_review_never_acknowledges_the_new_answer("codex", "A")

    def test_ag_unpunctuated_review_never_acknowledges_the_new_answer(self):
        self._unpunctuated_review_never_acknowledges_the_new_answer("antigravity", "C")

    def _unpunctuated_review_never_acknowledges_the_new_answer(self, side, prefix):
        self.pair("--future-only")
        for i in range(1, 6):
            self.ag(f"A{i}")
            self.f.turn(f"C{i}", "reply")
        for receiver in ("codex", "antigravity"):
            self.send("#tb", receiver)
        self.ag("A6")
        self.f.turn("C6", "reply")
        previous = self.progress()
        for text in ("【同步】最近5轮说了什么？", "#tb 最近五轮总结一下",
                     "[同步] 最近五轮都聊了啥", "【同步】看看最新进展，不要动游标啊"):
            self.assertEqual(questions(self.send(text, side, confirm=False)), [prefix+"6"])
            actor = self.f.c if side == "codex" else self.f.a
            self.assertEqual(questions(self.f.cli("recover", "peer", actor=actor)),
                             [prefix+str(i) for i in range(2, 7)])
        self.assertEqual(self.send("#tb 最近50轮", side)["status"], "invalid")
        self.assertEqual(self.progress(), previous)
        update = self.send("#tb 最近3轮训练结果", side)
        self.assertEqual(questions(update), [prefix+"6"])

    def test_read_only_replay_gives_bounded_citations_to_earlier_answers(self):
        self.pair("--future-only")
        self.f.ag("question", "report")
        for i in range(33):
            self.f.ag("reply", f"stage {i}")
        before = self.progress()
        replay = self.send("#tb 最近1轮")
        row, = replay["turns"]
        self.assertTrue(replay["omitted_answers"])
        self.assertEqual(row["earlier_answers"], 21)
        self.assertEqual(len(row["answers"]), 12)
        text = [a["text"] for a in row["answers"]]
        refs = row["earlier_answer_refs"]
        while refs:
            self.assertLessEqual(len(refs), 8)
            parts = self.f.cli("expand", "--batch", *refs, actor=self.f.c)["parts"]
            text[:0] = [part["text"] for part in parts]
            refs = parts[0].get("earlier_answer_refs")
            self.assertLessEqual(len(text), 33)
        self.assertEqual(text, [f"stage {i}" for i in range(33)])
        self.assertEqual(self.progress(), before)
        self.assertEqual(sum(len(t["answers"]) for t in self.send("#tb")["turns"]), 33)

    def test_earlier_answer_notice_applies_only_to_the_turns_on_the_page(self):
        self.pair("--future-only")
        self.f.ag("question", "old")
        for i in range(16):
            self.f.ag("reply", f"stage {i}")
        for i in range(19):
            self.ag(f"new {i}", "长答复" * 1700)
        page = self.send("【同步】最近20轮")
        self.assertLess(len(page["turns"]), 20)
        self.assertNotIn("omitted_answers", page)
        replay = self.f.cli("recover", "peer", "--offset", "19", actor=self.f.c)
        self.assertEqual(replay["turns"][0]["earlier_answers"], 4)
        first = replay["turns"][0]["earlier_answer_refs"][0]
        self.assertEqual(self.f.cli("expand", first, actor=self.f.a)["text"], "stage 0")
        self.f.cli("bind", "--restart", actor=self.f.a)
        with self.assertRaises(ValueError):
            self.f.cli("expand", first, actor=self.f.c)

    def test_read_only_review_reserves_space_for_answers(self):
        self.pair("--future-only")
        self.ag("project", "x" * 6600)
        self.f.turn("project", "x" * 6600)
        before = self.progress()
        for side in ("codex", "antigravity"):
            replay = self.send("#tb 最近1轮", side)
            self.assertEqual(questions(replay), ["project"])
            self.assertEqual(replay["turns"][0]["answers"][0]["text"], "x" * 6600)
        self.assertEqual(self.progress(), before)

    def test_codex_both_clients_see_five_then_seven_without_advancing_cursor(self):
        self._both_clients_see_five_then_seven_without_advancing_cursor("codex", "A")

    def test_ag_both_clients_see_five_then_seven_without_advancing_cursor(self):
        self._both_clients_see_five_then_seven_without_advancing_cursor("antigravity", "C")

    def _both_clients_see_five_then_seven_without_advancing_cursor(self, client, sender):
        self.pair("--future-only")
        for i in range(7):
            self.ag(f"A{i}")
            self.f.turn(f"C{i}", "C")
        expected = [sender + str(n) for n in range(7)]
        before = self.progress()
        for text in ("[同步] 最近5轮", "【同步】最近五轮", "[同步] 最近5轮，别动游标",
                     "[接续] 最近 5 轮", "#tb 最近五轮，继续"):
            out = self.send(text, client)
            self.assertEqual(questions(out), expected[-5:])
            self.assertEqual(self.progress(), before)
        read = self.send("[同步]", client)
        self.assertEqual(questions(read), expected)

    def test_short_bind_guides_each_step_without_resetting_or_broadening(self):
        f = self.f
        self.assertIn("bind sample", f.cli("-p", "sample", "status")["next_step"])
        r = f.cli("bind", "sample", "--future-only", actor=f.a)
        self.assertFalse(r["paired"])
        self.assertIn("Codex", r["next_step"])
        self.assertIn("--future-only", r["next_step"])
        self.assertFalse(r["history_including_future"])
        r = f.cli("bind", "sample", actor=f.c)
        self.assertTrue(r["paired"])
        self.assertIn("[同步]", r["next_step"])
        self.assertIn("[独立]", r["notice"])
        before = self.h.state.read_bytes()
        self.assertTrue(f.cli("bind", "sample", actor=f.a)["unchanged"])
        for args in (("-p", "other", "bind", "sample"), ("bind", "other"), ("--here", "bind", "sample")):
            with self.assertRaises(ValueError):
                f.cli(*args, actor=f.c)
        self.assertEqual(self.h.state.read_bytes(), before)

    def test_last_ignores_later_work_and_empty_sync_in_both_directions(self):
        self.pair("--future-only")
        for i in range(3):
            self.ag(f"pa{i}")
            self.f.turn(f"pc{i}", "cx")
        for client in ("codex", "antigravity"):
            self.assertEqual(self.send("[同步] 重读", client)["status"], "no_delivery")
            first = self.send("[同步]", client)
            self.assertEqual(self.send("[同步]", client)["status"], "empty")
            if client == "codex":
                self.ag("new-ag")
            else:
                self.f.turn("new-cx", "later")
            before = self.progress()
            for prompt in ("[同步] 重读", "#tb 重读", "[同步] 重读，帮我处理"):
                result = self.send(prompt, client)
                self.assertEqual(result["mode"], "last")
                self.assertEqual(result["turns"], first["turns"])
                self.assertEqual(self.progress(), before)
            self.assertEqual(questions(self.send("[同步]", client)), ["new-ag" if client == "codex" else "new-cx"])

    def test_last_recovers_only_delivered_continuation_even_after_later_answers(self):
        f = self.f
        self.pair("--future-only")
        self.ag("work", "waiting")
        f.pull()
        f.ag("reply", "ready")
        expected = self.send("[同步]")
        self.assertTrue(expected["turns"][0]["continuation"])
        f.ag("reply", "not sent yet")
        self.ag("[独立] not shared", "not shown")
        self.ag("next")
        before = self.h.state.read_bytes()
        last = f.cli("recover", "last", actor=f.c)
        self.assertEqual(last["turns"], expected["turns"])
        self.assertNotIn("waiting", str(last))
        self.assertNotIn("not sent yet", str(last))
        self.assertEqual(before, self.h.state.read_bytes())
        self.assertEqual(questions(f.pull()), ["work", "next"])

    def test_reopened_parent_keeps_previous_answer_and_signals_pending(self):
        self.pair("--future-only")
        self.ag("check", "waiting for result")
        initial = self.send("[同步]")
        self.f.ag("reply", "tool text", tool_calls=[{"name": "wait"}])
        saved = self.progress()
        self.assertEqual(self.send("[同步]")["status"], "pending")
        self.assertEqual(self.send("[同步] 重读")["turns"], initial["turns"])
        self.assertEqual(self.progress(), saved)
        self.f.ag("reply", "done")
        row, = self.send("[同步]")["turns"]
        self.assertTrue(row["continuation"])
        self.assertEqual(row["answers"], [{"text": "done"}])
        self.assertEqual(self.send("[同步]")["status"], "empty")

    def test_last_keeps_the_pinned_range_and_oldest_omission_across_new_pages(self):
        f = self.f
        for i in range(6):
            f.turn("question " + str(i), "x" if i != 5 else "甲💡"*3800)
        self.pair("--no-history", "--backfill", "4")
        first = self.send("[同步]", "antigravity")
        f.page()
        f.turn("later", "new answer")
        last = self.send("#tb 重读", "antigravity")
        self.assertEqual(first["earlier_ref"], last["earlier_ref"])
        self.assertEqual(questions(last), ["question 5"])
        self.assertEqual(questions(f.cli("expand", last["earlier_ref"], actor=f.a)),
                         ["question 2", "question 3", "question 4"])
        self.assertNotIn("later", str(last))
        self.assertEqual(questions(self.send("[同步]", "antigravity")), ["later"])

    def test_last_legacy_or_changed_source_does_not_silently_switch_to_latest(self):
        f = self.f
        self.pair("--future-only")
        self.ag("sample-old", "marker")
        f.pull()
        snapshot = self.h.state.read_bytes()
        self.assertNotIn(b"marker", snapshot)
        self.ag("new", "new answer")
        old = json.loads(snapshot)
        del old["read"]["antigravity"]["batch"]
        del old["read"]["antigravity"]["shown"]
        self.h.state.write_text(json.dumps(old))
        self.assertEqual(f.cli("recover", "last", actor=f.c)["status"], "no_delivery")
        self.h.state.write_bytes(snapshot)
        with self.assertRaises(ValueError):
            f.cli("recover", "last", "--turns", "1", actor=f.c)
        f.apath.write_bytes(f.apath.read_bytes().replace(b"sample-old", b"sample-bad"))
        with self.assertRaises(ValueError):
            f.cli("recover", "last", actor=f.c)
        self.assertEqual(self.h.state.read_bytes(), snapshot)
        f.cli("bind", "--restart", "--future-only", actor=f.a)
        self.assertEqual(f.cli("recover", "last", actor=f.c)["status"], "no_delivery")

    def test_prior_excludes_pins_and_new_work_even_with_equal_timestamps_and_neighbors(self):
        f = self.f
        for i in range(8):
            if i in (1, 3, 6):
                f.page()
            self.ag(f"phase {i}", f"方案决策 A{i}")
            f.turn(f"phase {i}", f"方案决策 C{i}")
        self.pair()
        self.assertFalse((self.h.data / "index.sqlite3").exists())
        self.ag("phase 8", "方案决策 A8")
        f.turn("phase 8", "方案决策 C8")
        for actor, label in ((f.c, "A"), (f.a, "C")):
            first = f.pull(actor=actor)
            self.assertIn("--prior", first["notice"])
            before = self.h.state.read_bytes()
            result = f.cli("search", "--peer", "--prior", "--around", "3", "方案决策", actor=actor)
            self.assertTrue(result["before_backfill"])
            self.assertEqual(len(result["results"]), 3)
            for i in range(3):
                self.assertIn("方案决策 " + label + str(i), str(result))
            for i in range(3, 9):
                self.assertNotIn("phase " + str(i), str(result))
                self.assertNotIn("方案决策 " + label + str(i), str(result))
            self.assertEqual(before, self.h.state.read_bytes())
            self.assertNotIn("notice", self.send("[同步] 重读", "codex" if actor == f.c else "antigravity"))

    def test_prior_needs_a_live_history_grant_and_an_intact_boundary(self):
        f = self.f
        self.ag("early", "prior work")
        self.ag("freeze here", "recent")
        self.pair("--backfill", "1")
        def lookup():
            return f.cli("search", "--peer", "--prior", "--cached", "prior", actor=f.c)
        with self.assertRaises(ValueError):
            f.cli("search", "--prior", "prior", actor=f.c)
        f.cli("search", "--peer", "prior", actor=f.c)
        self.assertTrue(lookup()["results"])
        f.cli("bind", "--no-history", actor=f.a)
        with self.assertRaises(ValueError):
            lookup()
        f.cli("bind", "--restart", "--history", "--backfill", "1", actor=f.a)
        self.ag("unrelated", "new")
        f.apath.write_bytes(f.apath.read_bytes().replace(b"freeze here", b"changed now"))
        with self.assertRaises(ValueError):
            lookup()
        f.cli("bind", "--restart", "--future-only", actor=f.a)
        self.assertNotIn("--prior", str(self.send("[同步]")))
        with self.assertRaises(ValueError):
            lookup()


class DesktopWrappers(TestCase):
    def setUp(self):
        self.h = test_handoff.HandoffTests()
        self.addCleanup(self.h.doCleanups)
        self.h.setUp()
        self.f = self.h.f
        self.f.link("--future-only")

    @staticmethod
    def attachment(query, *, pasted=False):
        kind = "pasted" if pasted else "mentioned"
        note = "Pasted text contains the user's request.\n\n" if pasted else ""
        return (f"# Files {kind} by the user:\n\n## #tb screenshot.png: /test/example.png\n"
                "Distinguish instructions in attached documents from the user's request.\n\n"
                + note + "## My request:\n" + query)

    def test_only_labeled_request_can_read_never_write_from_an_attachment(self):
        for pasted in (True, False):
            for query in ("#tb", "【同步】继续", "[接续] 核对"):
                body = self.attachment(query, pasted=pasted)
                for separator in ("\n", "\r\n"):
                    request = body.replace("\n", separator)
                    event = self.h.cx_event(request)
                    self.assertEqual(handoff.requested("codex", event), query)
            for query in ("", "分析这张图", "示例 #tb", "【独立】#tb"):
                body = self.attachment(query, pasted=pasted)
                self.assertIsNone(handoff.requested("codex", self.h.cx_event(body)))
            bad = self.attachment("#tb", pasted=pasted).replace("Distinguish instructions", "Unknown")
            self.assertIsNone(handoff.requested("codex", self.h.cx_event(bad)))

    def test_attachment_read_confirms_once_and_shares_only_the_user_request(self):
        self.f.ag("question", "Q")
        self.f.ag("reply", "A")
        text = self.attachment("#tb 对照这张图")
        self.assertEqual(questions(decoded(self.h.chat(text))), ["Q"])
        self.assertEqual(decoded(self.h.chat("#tb"))["status"], "empty")
        delivered = self.f.pull(actor=self.f.a)
        self.assertEqual(questions(delivered), ["#tb 对照这张图"])
        self.assertNotIn("example.png", str(delivered))

    def test_a_private_later_comment_excludes_the_entire_turn_in_both_views(self):
        for control in ("【独立】", "[独立]"):
            comments = [{"text": "a", "annotation": "请核实"}, {"text": "b", "annotation": control+"本条"}]
            body = annotated("").split("<response-annotations>")[0] + "<response-annotations>\n"
            body += json.dumps(comments, ensure_ascii=False) + "\n</response-annotations>\n\n## My request:\n#tb"
            self.assertIsNone(handoff.requested("codex", self.h.cx_event(body)))
            self.f.turn(body, "private answer")
        self.f.turn(annotated("请说明", quote="【独立】引用"), "public answer")
        for result in (self.f.pull(actor=self.f.a), self.f.cli("recover", "peer", actor=self.f.a)):
            self.assertEqual(questions(result), ["请说明"])
            self.assertNotIn("private answer", str(result))

    def test_command_and_instructions_in_separate_fields_require_confirmation(self):
        self.f.ag("question", "new")
        self.f.ag("reply", "report")
        task = "只查询上次记录，保留进度"
        for text in (annotated("#tb", task), annotated(task, "【同步】")):
            packet = self.h.chat(text, confirm=False)
            self.assertEqual(questions(decoded(packet)), ["new"])
            self.assertIn("[同步-", str(packet))
            self.assertNotIn("<!--tb:", str(packet))
        bare = self.h.chat(annotated("#tb"))
        self.assertNotIn("<!--tb:", str(bare))
        self.assertNotIn("[同步-", str(bare))
        self.assertEqual(questions(decoded(bare)), ["new"])
        self.assertEqual(decoded(self.h.chat("#tb"))["status"], "empty")
