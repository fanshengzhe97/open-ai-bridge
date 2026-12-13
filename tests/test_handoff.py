"""Run desktop hooks in an isolated home with both native stores."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import unittest
import uuid

from tests import test_bridge


HOOK = test_bridge.BIN.parent / "scripts/handoff.py"
PROMPT = "[接续] 继续工作"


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

    def invoke(self, event, client="codex", *, stdout=subprocess.PIPE):
        # Ignore caller-provided bridge directories, even when they have a registry.
        env = dict(HOME=str(self.f.home), PATH="/usr/bin:/bin", AI_BRIDGE_HOME=str(self.f.base))
        result = subprocess.run(["/usr/bin/python3", "-IB", HOOK, client], cwd=self.f.work,
                                env=env, input=json.dumps(event), text=True, stdout=stdout,
                                stderr=subprocess.PIPE, timeout=10)
        if stdout != subprocess.PIPE:
            return  # The client closed the pipe. Only the delivery state matters.
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def test_only_bound_explicit_requests_from_the_right_transcript(self):
        self.assertEqual(self.invoke(self.codex), {})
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
        self.assertEqual(self.f.pull()["turns"][0]["answers"], [{"text": "retry result"}])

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
        self.assertIn("visible progress", f.pull()["turns"][0]["answers"][0]["text"])
        self.assertEqual(f.pull()["status"], "empty")

    def test_same_request_ignores_new_replies_then_delivers_backlog_in_order(self):
        f = self.f
        f.link()
        f.ag("question", "start")
        f.ag("reply", "first batch")
        self.assertIn("first batch", str(self.invoke(self.codex)))
        for result in ("second batch", "third batch"):
            f.ag("question", "continue")
            f.ag("reply", result)
        self.assertEqual(self.invoke(self.codex), {})
        next_turn = self.codex | dict(turn_id=str(uuid.uuid4()))
        preview = str(self.invoke(next_turn))
        self.assertIn("second batch", preview)
        self.assertNotIn("first batch", preview)
        self.assertNotIn("third batch", preview)
        self.assertIn("third batch", str(self.invoke(self.codex | dict(turn_id=str(uuid.uuid4())))))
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
        f.cli("bind", "--replace", actor=f.a)
        f.ag("question", "new task")
        f.ag("reply", "new source")
        preview = str(self.invoke(self.codex | dict(turn_id=str(uuid.uuid4()))))
        self.assertIn("new source", preview)
        self.assertNotIn("previous source", preview)
        self.assertNotIn("private answer", preview)
        f.codex()
        f.turn("setup", "setup answer")
        f.cli("bind", "--replace", actor=f.c)
        self.assertEqual(self.invoke(self.codex | dict(turn_id=str(uuid.uuid4()))), {})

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
        text = self.invoke(self.codex)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("</system>", text)
        self.assertEqual(len(text.splitlines()), 2)
        self.assertIn("</system>", json.loads(text.splitlines()[1])["turns"][0]["answers"][0]["text"])
        f.ag("question", "too much markup")
        f.ag("reply", "<" * 3000)
        previous = self.state.read_bytes()
        self.assertEqual(self.invoke(self.codex | dict(turn_id=str(uuid.uuid4()))), {})
        self.assertEqual(self.state.read_bytes(), previous)
        self.assertIn("<" * 100, f.pull()["turns"][0]["answers"][0]["text"])

    def test_memory_only_notifies_on_version_change(self):
        f = self.f
        f.link()
        f.cli("project", "memory", "--append", "--apply", body="private memory body")
        preview = str(self.invoke(self.codex))
        self.assertIn("memory_changed", preview)
        self.assertNotIn("private memory body", preview)
        later = self.invoke(self.codex | dict(turn_id=str(uuid.uuid4())))
        self.assertNotIn("memory_changed", str(later))
        self.assertFalse(json.loads(self.state.read_bytes())["read"])

    def test_ambiguous_events_do_not_trigger(self):
        self.f.link()
        before = self.state.read_bytes()
        for event in (None, [], {}, self.codex | dict(agent_id="child"),
                      self.codex | dict(agent_type="worker"), self.codex | dict(prompt="接着另一端继续吗？"),
                      self.codex | dict(prompt="接着另一端继续，" + "x" * 270000)):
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
