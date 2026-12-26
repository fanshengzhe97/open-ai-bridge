"""Run the onboarding flow with synthetic native stores and a clean bridge home."""
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
import unittest
import uuid

from tests import test_bridge


ROOT = test_bridge.BIN.parent


class QuickstartTests(unittest.TestCase):
    def test_install_round_trip_and_uninstall(self):
        f = test_bridge.PairTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        # Use the default paths under the temporary home, as in the README.
        base = f.home / ".ai-shared"
        env = {"HOME": str(f.home), "PATH": os.environ["PATH"], "LANG": "C.UTF-8"}
        cx = {"CODEX_THREAD_ID": f.sid}
        ag = {"ANTIGRAVITY_CONVERSATION_ID": f.aid}

        def run(*args, actor=None, stdin=""):
            p = subprocess.run(args, env=env | (actor or {}), input=stdin, cwd=f.work,
                               text=True, capture_output=True, timeout=15)
            self.assertEqual(p.returncode, 0, p.stderr)
            return p.stdout.strip()

        def cli(*args, **kwargs):
            return json.loads(run(test_bridge.BIN, *args, **kwargs))

        def installer(name, action):
            return json.loads(run(sys.executable, "-IB", ROOT / "scripts" / (name + ".py"), action))

        version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
        self.assertEqual(run(test_bridge.BIN, "--version"), version)
        absent = dict(codex="absent", antigravity="absent")
        skill_absent = dict(codex="absent", antigravity="absent", **{"codex-dispatch": "absent"})
        skill_enabled = dict(codex="enabled", antigravity="enabled", **{"codex-dispatch": "enabled"})
        self.assertEqual(installer("skill", "status"), skill_absent)
        self.assertEqual(installer("skill", "enable"), skill_enabled)
        self.assertFalse((f.home / ".codex/skills/codex-dispatch").exists())
        self.assertFalse(cli("project", "add", "demo")["applied"])
        self.assertFalse(base.exists())
        self.assertTrue(cli("project", "add", "demo", "--apply")["applied"])
        for actor in (cx, ag):
            self.assertEqual(cli("-p", "demo", "bind", "--future-only", actor=actor)["start"], "next_request")
        self.assertTrue(cli("-p", "demo", "status")["ready"])
        f.ag("question", "Reply with cobalt 17")
        f.ag("reply", "cobalt 17")
        self.assertEqual(cli("resume", actor=cx)["turns"][0]["answers"][0]["text"], "cobalt 17")
        f.turn("Increment", "cobalt 18")
        self.assertEqual(cli("resume", actor=ag)["turns"][0]["answers"][0]["text"], "cobalt 18")
        self.assertEqual(cli("resume", actor=ag)["status"], "empty")

        self.assertEqual(installer("hooks", "enable")["codex"], "configured")
        config = json.loads((f.home / ".codex/hooks.json").read_text())
        command = config["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
        f.ag("question", "New result")
        f.ag("reply", "cobalt 19")
        event = dict(hook_event_name="UserPromptSubmit", session_id=f.sid, turn_id=str(uuid.uuid4()),
                     transcript_path=str(f.cpath), prompt="Check the fix and run the tests.")
        self.assertEqual(json.loads(run(*shlex.split(command), stdin=json.dumps(event))), {})
        event.update(turn_id=str(uuid.uuid4()), prompt="[同步] Check the fix and run the tests.")
        output = json.loads(run(*shlex.split(command), stdin=json.dumps(event)))
        text = output["hookSpecificOutput"]["additionalContext"]
        self.assertIn("cobalt 19", text)
        receipt = re.search(r"\[同步-([0-9a-f]{8})\]: #", text.splitlines()[0])[1]
        tid = event["turn_id"]
        f.cx("event_msg", type="task_started", turn_id=tid)
        f.message("user", event["prompt"], tid=tid)
        f.message("assistant", "reviewed\n\n[同步-" + receipt + "]: #", "final_answer", tid)
        f.cx("event_msg", type="task_complete", turn_id=tid)
        self.assertFalse((base / "data/demo/index.sqlite3").exists())

        self.assertEqual(installer("hooks", "disable"), absent)
        self.assertEqual(installer("skill", "disable"), skill_absent)
        self.assertFalse((f.home / ".codex/config.toml").exists())
        self.assertTrue(cli("-p", "demo", "status")["ready"])
        self.assertEqual(cli("resume", actor=cx)["status"], "empty")
        self.assertEqual(cli("resume", "--replay", actor=cx)["turns"][0]["answers"][0]["text"], "cobalt 19")
