"""The hook installer must never use the operator's real home in these tests."""
import json
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import hooks


class TestHookInstaller(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.script = self.home / "it's a test/scripts/handoff.py"
        self.script.parent.mkdir(parents=True)
        self.script.touch()
        self.cx, self.ag = (self.home / rel for rel in hooks.FILES.values())

    def run_action(self, action, client=None):
        return hooks.manage(self.home, action, client, self.script)

    def test_append_preserve_repeat_and_remove(self):
        old = {"type": "command", "command": "another script", "timeout": 5}
        originals = {self.cx: {"hooks": {"UserPromptSubmit": [{"hooks": [old]}], "Stop": []}},
                     self.ag: {"context-guard": {"enabled": True, "PreInvocation": [old]}}}
        for path, obj in originals.items():
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(obj))
            path.chmod(0o640)
        trust = self.cx.parent / "config.toml"
        trust.write_bytes(b"# unchanged")
        expected = self.run_action("enable")
        self.assertIn("notice", expected)
        inodes = [p.stat().st_ino for p in originals]
        self.assertEqual(self.run_action("enable"), expected)
        self.assertEqual(self.run_action("status"), expected)
        self.assertEqual([p.stat().st_ino for p in originals], inodes)
        for client, path in zip(hooks.FILES, originals):
            data = json.loads(path.read_bytes())
            entry = (data["hooks"]["UserPromptSubmit"][-1]["hooks"][0] if client == "codex" else
                     data["ai-bridge"]["PreInvocation"][0])
            self.assertEqual(shlex.split(entry["command"]), ["/usr/bin/python3", "-IB", str(self.script), client])
            self.assertEqual(entry["timeout"], 5)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        self.assertEqual(self.run_action("disable"), {"codex": "absent", "antigravity": "absent"})
        self.run_action("disable")
        for path, obj in originals.items():
            self.assertEqual(json.loads(path.read_bytes()), obj)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        self.assertEqual(trust.read_bytes(), b"# unchanged")

    def test_only_selected_client_and_missing_config(self):
        self.run_action("status")
        self.run_action("disable")
        self.assertFalse(self.cx.exists() or self.ag.exists())
        self.assertEqual(self.run_action("enable", "antigravity"), {"antigravity": "configured"})
        self.assertFalse(self.cx.exists())
        self.assertEqual(stat.S_IMODE(self.ag.stat().st_mode), 0o600)
        self.script.unlink()
        with self.assertRaises(ValueError):
            self.run_action("enable")
        self.run_action("disable")
        self.assertEqual(json.loads(self.ag.read_bytes()), {})

    def test_conflicts_never_overwritten_or_removed(self):
        self.run_action("enable")
        for client, path in zip(hooks.FILES, [self.cx, self.ag]):
            data = path.read_bytes()
            path.write_bytes(data.replace(b'"timeout": 5', b'"timeout": 6'))
            before = [p.read_bytes() for p in (self.cx, self.ag)]
            self.assertEqual(self.run_action("status")[client], "conflict")
            for action in ("enable", "disable"):
                with self.assertRaises(ValueError):
                    self.run_action(action)
                self.assertEqual([p.read_bytes() for p in (self.cx, self.ag)], before)
            path.write_bytes(data)

    def test_second_failure_rolls_back_first(self):
        self.cx.parent.mkdir(parents=True)
        write = hooks._write

        def fail_second(path, *args):
            if path == self.ag:
                raise OSError("simulated")
            write(path, *args)

        with patch.object(hooks, "_write", fail_second):
            for original in (None, b'{"hooks": {}}\n'):
                if original:
                    self.cx.write_bytes(original)
                with self.assertRaisesRegex(OSError, "simulated"):
                    self.run_action("enable")
                self.assertEqual(self.cx.read_bytes() if self.cx.exists() else None, original)
                self.assertFalse(self.ag.exists())

    def test_concurrent_edit_wins(self):
        self.cx.parent.mkdir(parents=True)
        self.cx.write_bytes(b'{"hooks":{}}')
        snapshot = hooks._read(self.cx)
        self.cx.write_bytes(b'{"hooks":{"Stop":[]}}')
        with self.assertRaises(ValueError):
            hooks._write(self.cx, snapshot, (b'{}', 0o600))
        self.assertEqual(self.cx.read_bytes(), b'{"hooks":{"Stop":[]}}')

    def test_invalid_or_linked_configuration(self):
        self.ag.parent.mkdir(parents=True)
        for data in (b"", b"[]", b'{"other":1,"other":2}'):
            self.ag.write_bytes(data)
            with self.assertRaises(ValueError):
                self.run_action("enable")
            self.assertFalse(self.cx.exists())
        self.ag.unlink()
        self.ag.symlink_to(self.script)
        with self.assertRaises(ValueError):
            self.run_action("enable")
        self.assertEqual(self.script.read_bytes(), b"")

    def test_cli_with_isolated_home(self):
        installer = self.script.with_name("hooks.py")
        installer.write_bytes(Path(hooks.__file__).read_bytes())
        result = subprocess.check_output([sys.executable, "-IB", installer, "enable", "--client", "codex"],
                                         env={"HOME": str(self.home)})
        self.assertEqual(json.loads(result)["codex"], "configured")
        self.assertFalse(self.ag.exists())
