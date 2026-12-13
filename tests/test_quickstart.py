"""Run the onboarding flow with synthetic native stores and a clean bridge home."""
import json
import os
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
        self.assertEqual(installer("skill", "status"), absent)
        self.assertEqual(installer("skill", "enable"), dict(codex="enabled", antigravity="enabled"))
        self.assertFalse(cli("project", "add", "demo")["applied"])
        self.assertFalse(base.exists())
        self.assertTrue(cli("project", "add", "demo", "--apply")["applied"])
        for actor in (cx, ag):
            self.assertEqual(cli("-p", "demo", "bind", actor=actor)["start"], "next_request")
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
                     transcript_path=str(f.cpath), prompt="[接续] Check the fix and run the tests.")
        output = json.loads(run(*shlex.split(command), stdin=json.dumps(event)))
        self.assertIn("cobalt 19", output["hookSpecificOutput"]["additionalContext"])
        self.assertFalse((base / "data/demo/index.sqlite3").exists())

        self.assertEqual(installer("hooks", "disable"), absent)
        self.assertEqual(installer("skill", "disable"), absent)
        self.assertFalse((f.home / ".codex/config.toml").exists())
        self.assertTrue(cli("-p", "demo", "status")["ready"])
        self.assertEqual(cli("resume", actor=cx)["turns"][0]["answers"][0]["text"], "cobalt 19")
