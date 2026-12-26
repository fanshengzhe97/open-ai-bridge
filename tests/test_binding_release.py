"""First-run and upgrade paths against two disposable native stores."""
from contextlib import redirect_stderr
import io
import json
import os
import shlex
import shutil
import subprocess
import unittest
from unittest.mock import patch

from ai_bridge import binding, cli
from tests import test_bridge


class BindingReleaseTests(unittest.TestCase):
    def setUp(self):
        f = self.f = test_bridge.PairTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.env = {"HOME": str(f.home), "PATH": os.environ["PATH"], "LANG": "C.UTF-8"}
        self.cx = {"CODEX_THREAD_ID": f.sid}
        self.ag = {"ANTIGRAVITY_CONVERSATION_ID": f.aid}

    def invoke(self, *args, actor=None, error=False, entry=test_bridge.BIN):
        proc = subprocess.run([entry, *args], env=self.env | (actor or {}), cwd=self.f.work,
                              capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 2 if error else 0, proc.stderr)
        if error:
            self.assertEqual(proc.stdout, "")
            return proc.stderr
        return json.loads(proc.stdout)

    def test_missing_identity_preserves_future_only_in_both_directions(self):
        f = self.f
        for actor, missing in ((self.cx, f.a), (self.ag, f.c)):
            provider = missing.split("@")[0]
            with self.subTest(missing=provider):
                self.env["AI_BRIDGE_HOME"] = str(f.home / provider)
                self.invoke("bind", "demo", "--future-only", actor=actor)
                self.assertIn("--as", self.invoke("bind", "demo", "--future-only", error=True))
                choices = self.invoke("-p", "demo", "project", "candidates", provider, "--recent")
                self.assertEqual([row["id"] for row in choices["candidates"]], [missing])
                manual = ("-p", "demo", "--as", missing)
                result = self.invoke(*manual, "bind", "--future-only")
                self.assertTrue(result["paired"])
                self.assertEqual(result["backfilled"], 0)
                for key in ("workers", "binding_history", "history_including_future"):
                    self.assertFalse(result[key])
                self.assertEqual(self.invoke("resume", actor=actor)["status"], "empty")
                self.assertEqual(self.invoke(*manual, "resume")["status"], "empty")
                self.assertEqual(self.invoke("recover", "peer", actor=actor)["turns"], [])
                self.invoke("search", "--peer", "old", actor=actor, error=True)
                f.turn("new codex", "codex answer")
                f.ag("question", "new ag")
                f.ag("reply", "ag answer")
                a, b = self.invoke("resume", actor=actor), self.invoke(*manual, "resume")
                cx, ag = (a, b) if actor == self.cx else (b, a)
                for result, answer in ((cx, "ag answer"), (ag, "codex answer")):
                    row, = result["turns"]
                    self.assertEqual(row["answers"], [{"text": answer}])
                    self.assertNotIn("old", str(result))

    def test_missing_first_identity_can_register_without_granting_a_directory(self):
        args = ("project", "add", "demo", "--no-project")
        preview = self.invoke(*args)
        self.assertEqual((preview["roots"], preview["include"]), ([], []))
        self.assertEqual(self.invoke(*args, "--apply"), preview | {"applied": True})
        for who in (self.f.c, self.f.a):
            result = self.invoke("-p", "demo", "--as", who, "bind", "--future-only")
            self.assertFalse(result["history_including_future"])
            self.assertEqual(self.invoke("--as", who, "recover", "local")["turns"], [])

    def test_second_chat_can_run_the_quoted_checkout_command_outside_path(self):
        f = self.f
        # Keep an eligible older exchange behind each live binding request.
        f.turn("bind this chat", "binding")
        f.ag("question", "bind this chat")
        f.ag("reply", "binding")
        folder = f.home / "用户's local checkout"
        shutil.copytree(test_bridge.BIN.parent / "src", folder / "src", ignore=shutil.ignore_patterns("__pycache__"))
        entry = shutil.copy2(test_bridge.BIN, folder)
        first = self.invoke("bind", "demo", "--no-workers", "--backfill", "0",
                            actor=self.ag, entry=entry)
        hint = first["next_step"]
        self.assertIn("独立选择", hint)
        self.assertIn("不允许子任务检索", hint)
        self.assertIn("不回填", hint)
        self.assertEqual(self.invoke("-p", "demo", "status", entry=entry)["next_step"], hint)
        command = hint.split("\n", 1)[1]
        self.assertEqual(shlex.split(command), [str(entry), "bind", "demo", "--no-workers", "--backfill", "0"])
        second = self.invoke("-c", command, actor=self.cx, entry="/bin/sh")
        self.assertTrue(second["paired"])
        self.assertTrue(second["binding_history"])
        self.assertFalse(second["workers"])
        self.assertEqual(second["backfilled"], 0)
        self.assertEqual(self.invoke("resume", actor=self.ag, entry=entry)["status"], "empty")

    def test_backfill_hint_preserves_the_requested_limit_and_independent_choices(self):
        f = self.f
        first = f.cli("bind", "--no-history", "--backfill", "3", actor=f.c)
        self.assertEqual(first["backfilled"], 1)
        self.assertIn("--no-history --backfill 3", first["next_step"])
        again = f.cli("bind", "--backfill", "8", actor=f.c)
        self.assertTrue(again["unchanged"])
        self.assertEqual(again["next_step"], first["next_step"])
        second = f.cli("bind", "--include-current", actor=f.a)
        self.assertTrue(second["workers"])
        self.assertEqual(second["start"], "current_request")
        cx = f.cli("status")["bindings"]["codex"]
        self.assertFalse(cx["binding_history"])
        self.assertEqual(cx["backfilled"], 1)

    def test_older_binding_hints_never_infer_extra_turns_or_change_state(self):
        f = self.f
        first = f.cli("bind", "--no-workers", actor=f.a)
        self.assertIn("最多回填 5 轮", first["next_step"])
        state = json.loads(f.state.read_bytes())
        end = state["ends"]["antigravity"]
        end.pop("backfill_limit")
        for count in (1, 0):
            if not count:
                end.pop("backfill")
                end.pop("at_bind")
            f.state.write_text(json.dumps(state))
            before = f.state.read_bytes()
            hint = f.cli("status")["next_step"]
            self.assertIn(f"--no-workers --backfill {count}", hint)
            self.assertEqual(f.cli("bind", actor=f.a)["next_step"], hint)
            self.assertEqual(f.state.read_bytes(), before)
        for invalid in (True, -1, 21, "0"):
            end["backfill_limit"] = invalid
            f.state.write_text(json.dumps(state))
            with self.assertRaises(ValueError):
                f.cli("status")

    def test_preview_without_a_registry_matches_applied_sources(self):
        f = self.f
        windows = f.home / "mounted home"
        windows.mkdir()
        args = ("project", "add", "demo", "--windows-home", windows,
                "--include", "antigravity@windows:win", "--include", f.c)
        preview = self.invoke(*args)
        self.assertEqual(preview["include"], ["antigravity@windows:win", f.c])
        self.assertEqual(preview["included_ids"], 2)
        self.assertEqual(preview["homes"], {"wsl": str(f.home), "windows": str(windows)})
        self.assertFalse((f.home / ".ai-shared").exists())
        self.assertEqual(self.invoke(*args, "--apply"), preview | {"applied": True})

    def test_first_preview_rejects_invalid_selectors_and_orphaned_state(self):
        f = self.f
        base = f.home / ".ai-shared"
        for flags in (("--here",), ("-p", "demo"), ("-c", "missing.toml")):
            self.invoke(*flags, "project", "add", "demo", error=True)
            self.assertFalse(base.exists())
        (base / "data/demo").mkdir(parents=True)
        args = ("project", "add", "demo")
        error = self.invoke(*args, error=True)
        self.assertFalse((base / "config").exists())
        self.assertIn("状态目录", error)
        self.assertEqual(self.invoke(*args, "--apply", error=True), error)

    def test_legacy_error_is_actionable_and_discloses_only_the_known_diagnostic(self):
        f = self.f
        self.env["AI_BRIDGE_HOME"] = str(f.base)
        f.state.parent.mkdir(mode=0o700, parents=True)
        old = b'{"version":1,"project":"private-value"}'
        f.state.write_bytes(old)
        f.state.chmod(0o600)
        for action in ("status", "bind"):
            error = self.invoke("-p", "sample", action, actor=self.cx, error=True)
            self.assertIn("v1.1", error)
            self.assertIn("-p PROJECT doctor", error)
            self.assertIn("docs/configuration.md#upgrade-and-rollback", error)
            self.assertNotIn("private-value", error)
        self.assertIn("legacy_binding", self.invoke("-p", "sample", "doctor", actor=self.cx)["errors"])
        self.assertEqual(f.state.read_bytes(), old)
        f.state.write_text('{"version":true,"project":"private-value"}')
        invalid = self.invoke("-p", "sample", "status", actor=self.cx, error=True)
        self.assertNotIn("v1.1", invalid)
        self.assertNotIn("private-value", invalid)
        for error in (binding.LegacyBinding("敏感文本"), UnicodeError("敏感文本")):
            with patch.object(cli, "_run", side_effect=error), redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(cli.main(["status"]), 2)
            self.assertNotIn("敏感文本", stderr.getvalue())
