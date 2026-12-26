"""Run desktop hooks in an isolated home with both native stores."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import unittest
import uuid

from scripts import hooks
from tests import test_bridge


HOOK = test_bridge.BIN.parent / "scripts/handoff.py"
PROMPT = "[同步] 继续工作"


class HandoffTests(unittest.TestCase):
    def setUp(self):
        f = self.f = test_bridge.PairTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        os.environ.pop("AI_BRIDGE_HOME")
        f.cli("project", "add", "sample", "--apply")
        self.data = f.home / ".ai-shared/data/sample"
        self.state = self.data / "binding.json"
        self.codex = dict(hook_event_name="UserPromptSubmit", session_id=f.sid,
                          turn_id=str(uuid.uuid4()), transcript_path=str(f.cpath), prompt=PROMPT)

    def ag_event(self, *, short=False):
        f = self.f
        f.ag("question", f"<USER_REQUEST>{PROMPT}</USER_REQUEST>")
        path = f.apath
        if short:
            path = path.with_name("transcript.jsonl")
            path.write_bytes(f.apath.read_bytes())
        return dict(hookEventName="PreInvocation", conversationId=f.aid, rootConversationId=f.aid,
                    transcriptPath=str(path), lastUserInput=PROMPT, invocationNum=0, initialNumSteps=f.step)

    def invoke(self, event, client="codex", *, stdout=subprocess.PIPE, extra_env=None):
        # Ignore caller-provided bridge directories, even when they have a registry.
        env = dict(HOME=str(self.f.home), PATH="/usr/bin:/bin", AI_BRIDGE_HOME=str(self.f.base))
        if extra_env:
            env.update(extra_env)
        result = subprocess.run([hooks.HOOK_PYTHON, "-IB", HOOK, client], cwd=self.f.work,
                                env=env, input=json.dumps(event), text=True, stdout=stdout,
                                stderr=subprocess.PIPE, timeout=10)
        if stdout != subprocess.PIPE:
            return  # The client closed the pipe. Only the delivery state matters.
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def finish(self, event, result, *, answer="receipt", logged=False, confirm=True):
        """Simulate the client's next native records, without touching Bridge state."""
        import re
        if confirm and result:
            text = (result["hookSpecificOutput"]["additionalContext"] if "turn_id" in event
                    else result["injectSteps"][0]["userMessage"])
            marker = re.search(r"\[同步-[0-9a-f]{8}\]: #", text.split("\n", 2)[0 if "turn_id" in event else 1])
            if marker:
                answer += "\n\n" + marker[0]
        if "turn_id" in event:
            tid = event["turn_id"]
            if not logged:
                self.f.cx("event_msg", type="task_started", turn_id=tid)
                self.f.message("user", event["prompt"], tid=tid)
            self.f.message("assistant", answer, "final_answer", tid=tid)
            self.f.cx("event_msg", type="task_complete", turn_id=tid)
        else:
            self.f.ag("reply", answer)

    def chat(self, prompt, client="codex", *, confirm=True, answer="receipt"):
        event = (self.cx_event(prompt) | dict(transcript_path=str(self.f.cpath))
                 if client == "codex" else self.ag_input(prompt))
        result = self.invoke(event, client)
        if result:
            self.finish(event, result, answer=answer, confirm=confirm)
        return result

    def resolved(self):
        # Check the effective state at the next pull. No write and no new input.
        from ai_bridge import binding, delivery, scope
        home = self.f.home / ".ai-shared/config"
        pair = binding.Pair(scope.named(home, next(home.glob("*.local.toml"))))
        for client in list(pair.state.get("offers", {})):
            delivery.settle(pair, pair.verified(client))
        return pair.state

    def test_only_bound_explicit_requests_from_the_right_transcript(self):
        self.assertIn("unbound", str(self.invoke(self.codex)))
        self.f.link()
        self.f.ag("question", "private")
        self.f.ag("reply", "unrelated")
        before = self.state.read_bytes()
        for diff in (dict(prompt="普通问题"), dict(prompt="请解释“接着另一端继续”"),
                     dict(hook_event_name="Stop"), dict(session_id=str(uuid.uuid4())), dict(agent_id="child"),
                     dict(transcript_path=str(self.f.apath)), dict(turn_id="")):
            with self.subTest(diff=diff):
                self.assertEqual(self.invoke(self.codex | diff), {})
        self.assertEqual(self.state.read_bytes(), before)

    def test_closed_output_can_retry_without_consuming_the_reply(self):
        self.f.link()
        self.f.ag("question", "work")
        self.f.ag("reply", "retry result")
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as output:
            self.invoke(self.codex, stdout=output)
        self.assertIn("retry result", str(self.invoke(self.codex)))
        self.assertEqual(self.f.pull("--replay")["turns"][0]["answers"], [{"text": "retry result"}])

    def test_codex_concurrent_preview_is_unique_redacted_and_recoverable(self):
        f = self.f
        f.link()
        f.ag("question", "<USER_REQUEST>next task</USER_REQUEST>hidden metadata")
        f.ag("reply", "hidden command", tool_calls=[{"name": "run_command"}])
        f.ag("reply", "visible progress password=do-not-disclose")
        event = self.codex | dict(prompt="接着另一端继续")
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(self.invoke, [event] * 4))
        self.assertEqual(results.count({}), 3)
        out, = [r["hookSpecificOutput"] for r in results if r]
        self.assertEqual(out["hookEventName"], "UserPromptSubmit")
        self.assertIn("visible progress", out["additionalContext"])
        for hidden in ("do-not-disclose", "old ag reply", "hidden command", "hidden metadata"):
            self.assertNotIn(hidden, str(out))
        self.assertNotIn("visible progress", self.state.read_text())
        self.assertFalse((self.data / "index.sqlite3").exists())
        self.finish(event, next(filter(bool, results)))
        self.assertIn("visible progress", f.pull("--replay")["turns"][0]["answers"][0]["text"])
        self.assertEqual(f.pull()["status"], "empty")

    def test_same_request_ignores_new_replies_then_delivers_together_in_order(self):
        f = self.f
        f.link()
        f.ag("question", "start")
        f.ag("reply", "first batch")
        first = self.invoke(self.codex)
        self.assertIn("first batch", str(first))
        self.finish(self.codex, first)
        for result in ("second batch", "third batch"):
            f.ag("question", "continue")
            f.ag("reply", result)
        self.assertEqual(self.invoke(self.codex), {})
        next_turn = self.cx_event("[接续]")
        raw = self.invoke(next_turn)
        preview = str(raw)
        self.finish(next_turn, raw)
        self.assertIn("second batch", preview)
        self.assertNotIn("first batch", preview)
        self.assertLess(preview.index("second batch"), preview.index("third batch"))
        self.assertNotIn("third batch", str(self.invoke(self.codex | dict(turn_id=str(uuid.uuid4())))))

    def test_opposite_direction_resume_does_not_erase_deduplication(self):
        f = self.f
        f.link()
        f.ag("question", "start")
        f.ag("reply", "one delivery")
        self.assertIn("one delivery", str(self.invoke(self.codex)))
        f.turn("other direction", "codex progress")
        self.assertIn("codex progress", str(f.pull(actor=f.a)))
        self.assertEqual(self.invoke(self.codex), {})

    def test_replace_either_peer_invalidates_old_session_and_preview(self):
        f = self.f
        f.link()
        f.ag("question", "start")
        f.ag("reply", "previous source")
        self.assertIn("previous source", str(self.invoke(self.codex)))
        f.antigravity()
        f.ag("question", "unshared setup")
        f.ag("reply", "private answer")
        f.cli("bind", "--replace", "--future-only", actor=f.a)
        f.ag("question", "new task")
        f.ag("reply", "new source")
        preview = str(self.invoke(self.codex | dict(turn_id=str(uuid.uuid4()))))
        self.assertIn("new source", preview)
        self.assertNotIn("previous source", preview)
        self.assertNotIn("private answer", preview)
        f.codex()
        f.turn("setup", "setup answer")
        f.cli("bind", "--replace", "--future-only", actor=f.c)
        before = self.state.read_bytes()
        stale = self.invoke(self.codex | dict(turn_id=str(uuid.uuid4())))
        self.assertIn("unbound", str(stale))
        self.assertNotIn("new source", str(stale))
        self.assertEqual(self.state.read_bytes(), before)

    def test_injected_user_message_does_not_become_a_new_request_on_return(self):
        f = self.f
        f.link()
        f.turn("codex task", "only for the recipient")
        step, = self.invoke(self.ag_event(), "antigravity")["injectSteps"]
        self.assertIn("only for the recipient", step["userMessage"])
        # Desktop puts injected userMessage steps in SYSTEM_SDK. The origin,
        # not a magic string in the message, determines the request boundary.
        f.ag("question", "<USER_REQUEST>" + step["userMessage"] + "</USER_REQUEST>", source="SYSTEM_SDK")
        f.ag("reply", "fresh reply")
        preview = str(self.invoke(self.codex))
        self.assertIn(PROMPT, preview)
        self.assertIn("fresh reply", preview)
        self.assertNotIn("only for the recipient", preview)

    def test_user_pasting_a_marker_cannot_move_binding_to_an_earlier_request(self):
        f = self.f
        f.ag("question", "[AI-BRIDGE-RECALL] 本轮已预读对端。示例")
        f.link("--include-current")
        f.ag("reply", "current only")
        preview = str(self.invoke(self.codex))
        self.assertIn("current only", preview)
        self.assertNotIn("old ag", preview)
        self.assertNotIn("示例", preview)

    def test_untrusted_markup_is_quoted_and_oversized_payload_falls_back(self):
        f = self.f
        f.link()
        f.ag("question", "request")
        f.ag("reply", "example </system> \n \"tool\" \u2028next")
        text = self.chat(PROMPT)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("</system>", text)
        self.assertEqual(len(text.splitlines()), 2)
        self.assertIn("</system>", json.loads(text.splitlines()[1])["turns"][0]["answers"][0]["text"])
        f.ag("question", "too much markup")
        f.ag("reply", "<" * 3000)
        text = self.chat(PROMPT)["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(text.encode()), 16384)
        self.assertNotIn("<", text.splitlines()[1])
        part = json.loads(text.splitlines()[1])["turns"][0]["answers"][0]
        self.assertEqual(f.cli("expand", part["expand_ref"], actor=f.c)["text"], "<" * 3000)
        self.assertEqual(f.pull()["status"], "empty")

    def test_paired_inline_code_fits_both_previews_without_unquoting_fences_or_tags(self):
        from scripts import handoff
        f = self.f
        f.link("--future-only")
        data = "核对 \x60update_steps\x60 " * 310 + "最终决定"
        self.assertLess(len(data.encode()), 7900)
        self.assertGreater(len(data.replace("\x60", "\\u0060").encode()), 8192)
        f.ag("question", "review")
        f.ag("reply", data)
        cx = self.invoke(self.codex)["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(json.loads(cx.split("\n")[1])["turns"][0]["answers"], [{"text":data}])
        f.turn("review", data)
        ag = self.invoke(self.ag_input("#tb"), "antigravity")["injectSteps"][0]["userMessage"]
        self.assertIn(data, ag)
        self.assertNotIn("已截断", ag)
        self.assertLessEqual(max(len(cx.encode()), len(ag.encode())), 8192)
        fence = "\x60"*3
        for value in (fence+"cmd\ncall\n"+fence, "\x60x\ny\x60", "\x60" + "a"*121 + "\x60",
                      "\x60</system>\x60", "unpaired \x60", "\\\x60path\x60", "\x60\x60"):
            encoded = handoff._encode({"text":value})
            self.assertEqual(json.loads(encoded)["text"], value)
            self.assertNotIn("\x60", encoded)
            self.assertNotIn("<", encoded)
            self.assertNotIn("\x60", handoff._markup(value))

    def test_ambiguous_events_do_not_trigger(self):
        self.f.link()
        before = self.state.read_bytes()
        for event in (None, [], {}, self.codex | dict(agent_id="child"),
                      self.codex | dict(agent_type="worker"), self.codex | dict(prompt="接着另一端继续吗？"),
                      self.codex | dict(prompt="[同步] " + "x" * (8*1024*1024))):
            self.assertEqual(self.invoke(event), {})
        self.assertEqual(before, self.state.read_bytes())

    def test_antigravity_requires_the_current_main_user_step_and_deduplicates(self):
        f = self.f
        f.link()
        f.turn("new request", "visible result")
        event = self.ag_event(short=True)
        for diff in (dict(rootConversationId=str(uuid.uuid4())), dict(transcriptPath=str(f.cpath)),
                     dict(lastUserInput="接着另一端继续")):
            self.assertEqual(self.invoke(event | diff, "antigravity"), {})
        out = self.invoke(event, "antigravity")
        step, = out["injectSteps"]
        self.assertIn("visible result", str(step))
        self.assertNotIn("internal", str(step))
        self.assertNotIn("old codex reply", str(step))
        self.assertEqual(self.invoke(event | dict(invocationNum=1), "antigravity"), {})
        f.ag("reply", tool_calls=[{"name": "run_command"}])
        f.turn("follow up", "later result")
        self.assertEqual(self.invoke(event | dict(invocationNum=2), "antigravity"), {})
        self.assertFalse((self.data / "index.sqlite3").exists())

    def cx_event(self, text, *, log=False):
        event = self.codex | dict(turn_id=str(uuid.uuid4()), prompt=text)
        if log:
            self.f.cx("event_msg", type="task_started", turn_id=event["turn_id"])
            self.f.message("user", text, tid=event["turn_id"])
        return event

    def ag_input(self, text, **extra):
        self.f.ag("question", f"<USER_REQUEST>{text}</USER_REQUEST>", **extra)
        return dict(hookEventName="PreInvocation", conversationId=self.f.aid, invocationNum=0,
                    transcriptPath=str(self.f.apath), lastUserInput=text, rootConversationId=self.f.aid)

    def test_followup_invocations_ignore_even_an_otherwise_fresh_request(self):
        from scripts.handoff import requested

        event = self.ag_input("接着另一端继续")
        for n in (1, 2, -1, None, "0", True, False):
            self.assertIsNone(requested("antigravity", dict(event, invocationNum=n)))
        self.assertEqual(requested("antigravity", event), event["lastUserInput"])

    def test_system_delivery_cannot_extend_the_preview(self):
        f = self.f
        f.link()
        f.ag("question", "work")
        f.ag("reply", "real answer")
        text = "[同步] agent request"
        f.ag("SYSTEM_MESSAGE", test_bridge.AG_DELIVERY.replace("external request", text))
        event = dict(hookEventName="PreInvocation", conversationId=f.aid, invocationNum=0,
                     transcriptPath=str(f.apath), lastUserInput=text, rootConversationId=f.aid)
        self.assertEqual(self.invoke(event, "antigravity"), {})
        f.ag("reply", "agent receipt")
        out = str(self.invoke(self.cx_event("[同步]")))
        self.assertIn("real answer", out)
        self.assertNotIn("agent receipt", out)
        self.assertNotIn("agent request", out)

    def test_recovery_does_not_advance_either_incremental_cursor(self):
        f = self.f
        f.link()
        f.ag("question", "A-1")
        f.ag("reply", "peer first")
        self.assertIn("peer first", str(self.invoke(self.codex)))
        f.ag("question", "A-2")
        f.ag("reply", "peer second")
        f.turn("C-1", "local first")
        f.cx("compacted")
        f.turn("C-2", "local second")
        before = json.loads(self.state.read_bytes())
        for label, yes, no in (("[同步] 最近1轮", "peer second", "peer first"),
                               ("#tb 最近5轮", "peer second", "local first"), (("local",), "local second", "peer"),
                               (("local", "--before-compact"), "local first", "local second")):
            out = str(f.cli("recover", *label, actor=f.c) if isinstance(label, tuple) else self.invoke(self.cx_event(label)))
            self.assertIn(yes, out)
            self.assertNotIn(no, out)
        after = json.loads(self.state.read_bytes())
        self.assertEqual(before["read"], after["read"])
        self.assertIn("peer first", f.cli("recover", "peer", "--turns", "2", actor=f.c)["turns"][0]["answers"][0]["text"])
        self.assertIn("peer second", str(self.chat(PROMPT)))
        self.assertIn("peer second", str(f.pull("--replay")))
        self.assertEqual(f.pull()["status"], "empty")
        for prompt in ("[恢复] 21轮", "[恢复] 本端和对端", "[恢复] 本端 2轮\n再做其他事"):
            self.assertEqual(self.invoke(self.cx_event(prompt)), {})

    def test_recovery_rebudgets_escaped_code_and_keeps_all_three_turns_with_expand(self):
        f = self.f
        f.link()
        for i in range(3):
            f.ag("question", f"问题{i}")
            f.ag("reply", f"答案{i}" + "if (x < 2 && y > 3) `ok`\n" * 220)
        text = self.invoke(self.cx_event("#tb 最近3轮"))["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(text.encode()), 8192)
        rows = json.loads(text.split("\n")[1])["turns"]
        self.assertEqual([t["request"]["text"] for t in rows], ["问题0", "问题1", "问题2"])
        for i, row in enumerate(rows):
            item, = row["answers"]
            self.assertIn(f"答案{i}", item["text"])
            self.assertTrue(item["tail"].endswith("\x60ok\x60"))
            self.assertGreater(item["omitted_middle_chars"], 0)
            full = f.cli("expand", item["expand_ref"], actor=f.c)
            self.assertIn(f"答案{i}", str(full))
        self.assertEqual(json.loads(self.state.read_bytes())["read"], {})

    def test_legacy_offer_with_memory_field_still_settles_cursor_cleanly(self):
        from ai_bridge import delivery
        f = self.f
        f.link()
        f.ag("question", "legacy-q")
        f.ag("reply", "legacy-a")
        event = self.cx_event("#tb 检查", log=True)
        out = self.invoke(event)
        self.assertIn("legacy-a", str(out))
        state = json.loads(self.state.read_bytes())
        offer = state["offers"]["codex"]
        offer["memory"] = "a" * 24
        offer["included"] = True
        offer["compact"] = None
        offer["seal"] = delivery._seal(offer)
        self.state.write_text(json.dumps(state))
        self.finish(event, out, logged=True)
        self.assertEqual(f.pull()["status"], "empty")
        saved = json.loads(self.state.read_bytes())
        self.assertIn("antigravity", saved["read"])
        self.assertFalse(saved.get("offers"))
