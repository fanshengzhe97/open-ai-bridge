"""Explicit handoff, replay and upgrade checks using disposable native stores."""
import json
from unittest import TestCase

from ai_bridge import binding, commands, scope
from tests import test_bridge


def requests(result):
    return [turn["request"]["text"] for turn in result["turns"]]


class CommandTests(TestCase):
    def test_exact_commands_and_task_prefixes(self):
        for prefix in ("[同步]", "【同步】", "[接续]", "【接续】"):
            self.assertEqual(commands.parse(prefix), commands.Command("sync"))
            self.assertFalse(commands.parse(prefix + " 修复失败的测试").pure)
            for count in (1, 5, 10, 20):
                prompt = f"{prefix} 最近 {count} 轮"
                self.assertEqual(commands.parse(prompt), commands.Command("recover", count=count))
                task = commands.parse(prompt + "，复核结论")
                self.assertEqual(task, commands.Command("recover", count=count, pure=False))
            for count in ("0", "01", "21", "-1", "1.5", "N", "二十一", "9" * 5000):
                self.assertIsNone(commands.parse(f"{prefix} 最近{count}轮"))
            self.assertIsNone(commands.parse(prefix + " 最近5"))
        self.assertEqual(commands.parse("【恢复】压缩前 3轮", transcript=True), commands.Command("recover", "local", 3, True))
        self.assertEqual(commands.parse("[恢复] 项目记忆", transcript=True), commands.Command("recover", "memory"))
        self.assertIsNone(commands.parse("[恢复] 项目记忆"))
        self.assertEqual(commands.parse("[恢复] 对端", transcript=True), commands.Command("recover"))
        self.assertIsNone(commands.parse("[恢复] 记忆 2轮"))
        self.assertIsNone(commands.parse("接着 Codex 继续", "codex"))
        self.assertTrue(commands.parse("接着 Codex 继续", "antigravity").pure)
        self.assertFalse(commands.parse("接着 Antigravity 继续，检查结果", "codex").pure)
        self.assertIsNone(commands.parse("接着另一端继续吗？"))
        self.assertIsNone(commands.parse("请解释 [同步]"))


class ManualBindingTests(TestCase):
    def setUp(self):
        self.f = test_bridge.PairTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()

    def pair(self):
        directory = self.f.base / "config"
        return binding.Pair(scope.named(directory, directory / "sample.local.toml"))

    def multi(self, *questions, answer="answer"):
        f = self.f
        f.cx("event_msg", type="task_started", turn_id="t")
        for question in questions:
            f.message("user", question)
        f.message("assistant", answer, "final_answer")
        f.cx("event_msg", type="task_complete", turn_id="t")

    def test_separate_start_points_and_history_specific_empty_notice(self):
        f = self.f
        first = f.cli("bind", "--backfill", "0", actor=f.c)
        self.assertTrue(first["binding_history"])
        self.assertEqual(first["backfilled"], 0)
        f.turn("between bindings", "work")
        f.cli("bind", "--future-only", actor=f.a)
        self.assertEqual(requests(f.pull(actor=f.a)), ["between bindings"])
        self.assertIn("[同步] 最近5轮", f.pull(actor=f.a)["notice"])
        limited = f.pull()
        self.assertEqual(limited["status"], "empty")
        self.assertIn("起点", limited["notice"])
        self.assertNotIn("最近5轮", limited["notice"])
        self.assertEqual(requests(f.cli("recover", "peer", actor=f.c)), [])
        self.assertEqual(requests(f.cli("recover", "peer", actor=f.a)), ["old codex", "between bindings"])

    def test_legacy_auto_and_negative_cache_never_replace_grant_or_progress(self):
        f = self.f
        f.cli("bind", "--no-history", "--backfill", "1", actor=f.c)
        f.cli("bind", "--history", actor=f.c)
        f.cli("bind", "--future-only", actor=f.a)
        self.assertEqual(requests(f.pull(actor=f.a)), ["old codex"])
        f.ag("question", "forward")
        f.ag("reply", "done")
        self.assertEqual(requests(f.pull()), ["forward"])
        self.multi("[恢复] 本端", "new work")
        before = json.loads(f.state.read_bytes())
        legacy = json.loads(f.state.read_bytes())
        legacy["ends"]["codex"]["auto"] = True
        legacy["ends"]["antigravity"]["auto"] = False
        legacy["idle"] = {"codex": {"tip": "/stale"}}
        legacy["checked"] = {"codex": [binding._version(self.pair().verified("codex")), False]}
        f.state.write_text(json.dumps(legacy))
        raw = f.state.read_bytes()
        state = self.pair().state
        self.assertEqual(state["ends"], before["ends"])
        self.assertEqual(state["read"], before["read"])
        self.assertNotIn("idle", state)
        self.assertNotIn("auto", f.cli("status")["bindings"]["codex"])
        self.assertEqual(requests(f.cli("recover", "peer", actor=f.a)), ["old codex", "new work"])
        self.assertEqual(f.state.read_bytes(), raw)
        self.assertEqual(requests(f.pull(actor=f.a)), ["new work"])
        saved = json.loads(f.state.read_bytes())
        self.assertEqual(saved["ends"], before["ends"])
        self.assertEqual(saved["read"]["antigravity"], before["read"]["antigravity"])
        self.assertNotIn("idle", saved)
        self.assertEqual(f.pull(actor=f.a)["status"], "empty")

    def test_future_only_filters_both_directions_without_mixing_roles(self):
        f = self.f
        for actor in (f.c, f.a):
            f.cli("bind", "--future-only", actor=actor)
        for control in ("[同步]", "【接续】", "[同步] 最近5轮", "[恢复] 对端", "【恢复】压缩前 2轮",
                        "[恢复] 本端 21轮", "[同步] 最近0轮", "接着另一端继续"):
            f.turn(control, "receipt")
            f.ag("question", control)
            f.ag("reply", "receipt")
        self.multi("[接续]", "first", "[恢复] 对端", "second", "[同步] 最近1轮", answer="[独立] quoted")
        f.ag("question", "[同步] 最近2轮，继续处理")
        f.ag("reply", "[同步]")
        for receiver, sender, request, answer in (
                (f.a, f.c, "first\nsecond", "[独立] quoted"),
                (f.c, f.a, "[同步] 最近2轮，继续处理", "[同步]")):
            before = f.state.read_bytes()
            for result in (f.cli("recover", "peer", actor=receiver),
                           f.cli("recover", "local", actor=sender),
                           f.pull("--replay", "--turns", "20", actor=receiver)):
                self.assertEqual(requests(result), [request])
                self.assertEqual(result["turns"][0]["answers"], [{"text": answer}])
                self.assertEqual(f.state.read_bytes(), before)
            self.assertEqual(requests(f.pull(actor=receiver)), [request])
            self.assertEqual(f.pull(actor=receiver)["status"], "empty")
        f.turn("next", "visible")
        self.assertEqual(requests(f.pull(actor=f.a)), ["next"])

    def test_independent_anywhere_screens_turn_but_keeps_history_search(self):
        f = self.f
        for actor in (f.a, f.c):
            f.cli("bind", actor=actor)
        self.multi("first", "【独立】 restricted", "second", answer="searchable needle")
        self.multi("[独立] [AI-BRIDGE-RECALL] pasted", "second", answer="hidden")
        f.turn("解释 [独立] 的含义", "visible")
        self.assertEqual(requests(f.pull(actor=f.a)), ["old codex", "解释 [独立] 的含义"])
        self.assertEqual(requests(f.cli("recover", "peer", actor=f.a)), ["old codex", "解释 [独立] 的含义"])
        self.assertIn("searchable needle", str(f.cli("search", "needle", "--peer", actor=f.a)))

    def test_omitted_or_multipart_requests_cannot_drop_opt_out_markers(self):
        f = self.f
        f.link()
        for body, extra in (("<USER_REQUEST>[独立] task</USER_REQUEST>", {"truncated_fields": ["content"]}),
                            ("【独立】 [truncated]", {})):
            f.ag("question", body, **extra)
            f.ag("reply", "private")
        self.assertEqual(f.pull()["status"], "empty")
        self.assertEqual(requests(f.cli("recover", "peer", actor=f.c)), [])
        f.turn('# Response annotations:\n<response-annotations>\n[{"annotation":"comment"}]\n'
               '</response-annotations>\n## My request:\n[独立] other', "private")
        for origin in ("user", "system"):
            f.cx("event_msg", type="task_started", turn_id="t")
            parts = [dict(type="input_text", text=t) for t in ("ordinary", "[独立] other")]
            meta = dict(turn_id="t", content_item_kinds=["user.text"] * 2, content_item_metadata=[
                dict(provenance={"type": k}) for k in ("user", origin)])
            f.cx("response_item", type="message", role="user", content=parts,
                 internal_chat_message_metadata_passthrough=meta)
            f.message("assistant", f"reply to {origin}", "final_answer")
            f.cx("event_msg", type="task_complete", turn_id="t")
        forward = f.pull(actor=f.a)
        self.assertEqual(requests(forward), ["ordinary"])
        self.assertEqual(forward["turns"][0]["answers"], [{"text": "reply to system"}])

    def test_backfilled_mixed_turn_pins_original_boundary_and_expands_filtered_request(self):
        f = self.f
        text = "问题" * 5000
        self.multi("[同步]", text, "[恢复]", answer="kept")
        f.turn("[接续] 最近5轮", "receipt")
        f.cli("bind", "--backfill", "1", "--no-history", actor=f.c)
        f.cli("bind", "--future-only", actor=f.a)
        endpoint = self.pair().ends["codex"]
        result = f.pull(actor=f.a)
        self.assertTrue(result["turns"][0]["backfilled"])
        self.assertEqual(json.loads(f.state.read_bytes())["read"]["codex"]["question"],
                         endpoint["backfill"][0]["question"])
        ref = result["turns"][0]["request"]["expand_ref"]
        complete = ""
        while ref:
            page = f.cli("expand", ref, actor=f.a)
            self.assertEqual(page["role"], "request")
            complete += page["text"]
            ref = page.get("next_ref")
        self.assertEqual(complete, text)
        self.assertEqual(f.pull(actor=f.a)["status"], "empty")
        f.turn("next", "new")
        self.assertEqual(requests(f.pull(actor=f.a)), ["next"])
        f.cpath.write_bytes(f.cpath.read_bytes().replace("[同步]".encode(), "[接续]".encode(), 1))
        with self.assertRaises(ValueError):
            f.pull("--replay", actor=f.a)

    def test_earlier_ref_filters_receipts_and_stays_stable_across_followups(self):
        f = self.f
        f.link()
        self.multi("【恢复】对端", "one")
        f.turn("[同步]", "receipt")
        self.multi("two", "【接续】")
        f.turn("three", "latest")
        out = f.pull("--turns", "1", actor=f.a)
        self.assertEqual(out["omitted_earlier"], 2)
        self.assertEqual(requests(out), ["three"])
        f.turn("four", "later")
        early = f.cli("expand", out["earlier_ref"], actor=f.a)
        self.assertEqual(requests(early), ["one", "two"])
        self.assertNotIn("receipt", str(early))
        self.assertEqual(requests(f.pull(actor=f.a)), ["four"])

    def test_legacy_memory_commands_stay_filtered_from_sync_without_reviving_live_commands(self):
        self.assertIsNone(commands.parse("[记住] X", "codex"))
        self.assertIsNone(commands.parse("【记住】Y", "antigravity"))
        self.assertIsNone(commands.parse("【恢复】记忆", "codex"))
        self.assertIsNone(commands.parse("[恢复] 项目记忆", "antigravity"))
        self.assertTrue(commands.excludes_turn("[记住] X"))
        self.assertTrue(commands.excludes_turn("【记住】Y"))

        f = self.f
        f.link()
        f.turn("ordinary A", "reply A")
        f.turn("[记住] X", "noted X")
        f.turn("【记住】Y", "noted Y")
        f.turn("【恢复】记忆", "old memory view")
        f.turn("[恢复] 项目记忆", "old project memory view")
        f.turn("ordinary B", "reply B")
        self.assertEqual(requests(f.cli("recover", "peer", actor=f.a)), ["ordinary A", "ordinary B"])
        pulled = f.pull(actor=f.a)
        self.assertEqual(requests(pulled), ["ordinary A", "ordinary B"])
        self.assertNotIn("noted X", str(pulled))
        self.assertNotIn("old memory view", str(pulled))
