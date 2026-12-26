"""Prompt-level acceptance tests with private, disposable desktop stores."""
import json
import os
from pathlib import Path
import re
import subprocess
import unittest

from ai_bridge import commands
from scripts import handoff, hooks
from tests import test_handoff
from tests.test_automatic import decoded


class PublishedExamples(unittest.TestCase):
    def test_inline_chat_examples_on_both_clients(self):
        root = Path(__file__).resolve().parents[1]
        docs = [*root.glob("README*.md"), *(root / "docs").glob("*.md")]
        examples = {text for doc in docs for text in re.findall(
            r"\x60((?:#tb|\[同步\]|【同步】|\[接续\]|【接续】|\[独立\]|【独立】)[^\x60\n]*)\x60",
            doc.read_text(encoding="utf-8"))}
        # Pin the documented actions independently of the parser. Ordinary
        # questions following the shortcut should still request new work.
        fixed = {"补读": commands.Command("fill"),
                 "补读5轮": commands.Command("fill", count=5),
                 "补读上次省略的五轮": commands.Command("fill", count=5),
                 "补读全部": commands.Command("fill", "all"),
                 "重读": commands.Command("recover", "last"),
                 "最近5轮": commands.Command("recover", count=5),
                 "最近五轮": commands.Command("recover", count=5)}
        self.assertTrue({"#tb", "#tb 补读上次省略的五轮", "【同步】补读全部", "#tb 最近5轮"} <= examples)
        for text in sorted(examples):
            if text == "#tbabc":
                expected = None
            elif text.startswith(("[独立]", "【独立】")):
                expected = commands.Command("independent")
            else:
                rest = text[3 if text.startswith("#tb") else 4:].strip()
                name, _, task = rest.partition("，")
                expected = (fixed[name]._replace(pure=not task) if name in fixed
                            else commands.Command("sync", pure=not rest))
            for client, event in (
                    ("codex", dict(hook_event_name="UserPromptSubmit", prompt=text)),
                    ("antigravity", dict(hookEventName="PreInvocation", lastUserInput=text))):
                with self.subTest(client=client, text=text):
                    active = expected and expected.action != "independent"
                    self.assertEqual(handoff.requested(client, event), text if active else None)
                    self.assertEqual(commands.parse(text, client), expected)
                    self.assertEqual(commands.parse(text, client, transcript=True), expected)


class ExplicitHookTests(unittest.TestCase):
    def setUp(self):
        self.h = test_handoff.HandoffTests()
        self.addCleanup(self.h.doCleanups)
        self.h.setUp()
        self.f = self.h.f
        for actor in (self.f.c, self.f.a):
            self.f.cli("bind", "--backfill", "0", actor=actor)

    def test_ordinary_prompt_never_opens_state_even_with_legacy_auto_on_and_unread_work(self):
        h, f = self.h, self.f
        state = json.loads(h.state.read_bytes())
        for endpoint in state["ends"].values():
            endpoint["auto"] = True
        h.state.write_text(json.dumps(state))
        f.turn("codex task", "C")
        f.ag("question", "antigravity task")
        f.ag("reply", "A")
        before = h.state.read_bytes()
        # Ordinary prompts and legacy codex-compact events stay completely quiet
        # and open ZERO files under $HOME (nor import ai_bridge), even if legacy
        # memory env vars are set and peer work is unread.
        audit_default = """
import os, sys, runpy
home = os.environ['HOME']
def record(name, args):
    if name in ('open', 'os.scandir', 'os.listdir') and args and str(args[0]).startswith(home):
        print(name, args[0], file=sys.stderr)
sys.addaudithook(record)
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name='__main__')
if 'ai_bridge' in sys.modules:
    print('package loaded', file=sys.stderr)
"""
        compact_event = dict(hook_event_name="SessionStart", source="compact",
                             session_id=f.sid, transcript_path=str(f.cpath))
        for env_extra in ({}, {"AI_BRIDGE_MEMORY_PUSH": "1", "AI_BRIDGE_AUTO_CURATE": "1"}):
            for client, event in (
                    ("codex", h.cx_event("继续")),
                    ("antigravity", h.ag_input("继续")),
                    ("codex-compact", compact_event)):
                result = subprocess.run(
                    [hooks.HOOK_PYTHON, "-IB", "-c", audit_default, str(test_handoff.HOOK), client],
                    input=json.dumps(event), text=True, capture_output=True, timeout=10,
                    cwd=f.work, env=dict(HOME=str(f.home), PATH=os.defpath, **env_extra))
                self.assertEqual((result.returncode, result.stdout.strip(), result.stderr), (0, "{}", ""))
        self.assertEqual(h.state.read_bytes(), before)
        synced = decoded(h.chat("[同步]"))
        self.assertNotIn("memory", synced)
        self.assertEqual(synced["turns"][0]["answers"][0]["text"], "A")

    def test_alternating_real_hook_processes_deliver_each_answer_once(self):
        h, f = self.h, self.f
        f.ag("question", "seed")
        f.ag("reply", "A0")
        for n in range(1, 11):
            for client, source, request, expected in (
                    ("codex", "antigravity", f"[同步] 复核 C{n}", f"A{n-1}"),
                    ("antigravity", "codex", f"【同步】核对 A{n}", f"C{n}")):
                event = h.cx_event(request) if client == "codex" else h.ag_input(request)
                raw = h.invoke(event, client)
                delivery = decoded(raw)
                self.assertEqual(delivery["from"], source)
                row, = delivery["turns"]
                self.assertEqual(row["answers"], [{"text": expected}])
                self.assertEqual(h.invoke(event, client), {})
                if client == "antigravity":
                    f.ag("SYSTEM_MESSAGE", "internal event")
                    f.ag("reply", "tool", tool_calls=[{"name": "example"}])
                h.finish(event, raw, answer=f"C{n}" if client == "codex" else f"A{n}")
        self.assertEqual(decoded(h.chat("[接续]"))["turns"][0]["answers"][0]["text"], "A10")
        self.assertEqual(decoded(h.chat("[同步]"))["status"], "empty")
        self.assertFalse((h.data / "index.sqlite3").exists())

    def test_invalid_recent_count_cannot_acknowledge_work_and_retry_is_read_only(self):
        h, f = self.h, self.f
        f.ag("question", "new task")
        f.ag("reply", "new answer")
        before = h.state.read_bytes()
        for command in ("[同步] 最近0轮", "【同步】最近21轮，接手", "[接续] 最近-2轮", "#tb 最近21轮"):
            self.assertEqual(decoded(h.invoke(h.cx_event(command)))["status"], "invalid")
        self.assertEqual(h.state.read_bytes(), before)
        synced = decoded(h.chat("[同步]"))
        self.assertEqual(synced["turns"][0]["answers"], [{"text": "new answer"}])
        self.assertEqual(decoded(h.chat("[同步]"))["status"], "empty")
        after = json.loads(h.state.read_bytes())
        replay = decoded(h.invoke(h.cx_event("[同步] 最近1轮，接着做")))
        self.assertEqual(replay["target"], "peer")
        self.assertEqual(replay["turns"], synced["turns"])
        self.assertEqual(json.loads(h.state.read_bytes())["read"], after["read"])
