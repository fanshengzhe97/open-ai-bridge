"""The hook installer must never use the operator's real home in these tests."""
import json
import os
from pathlib import Path
import shlex
import shutil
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
            self.assertEqual(shlex.split(entry["command"]), [hooks.HOOK_PYTHON, "-IB", str(self.script), client])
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

    def test_upgrade_only_the_matching_prompt_handler_preserves_order_and_trust(self):
        self.run_action("enable")
        template = json.loads(self.cx.read_bytes())
        entries = template["hooks"]["UserPromptSubmit"]
        self.assertEqual(entries[0]["hooks"][0].pop("additionalContextLimit"), 5000)
        self.assertNotIn("SessionStart", template["hooks"])
        self.assertNotIn(b"additionalContextLimit", self.ag.read_bytes())
        entries.insert(0, {"hooks": [{"type": "command", "command": "other"}]})
        self.cx.write_text(json.dumps(template))
        before = self.cx.read_bytes()
        self.assertEqual(self.run_action("status")["codex"], "limited")
        self.assertEqual(before, self.cx.read_bytes())
        self.assertEqual(self.run_action("enable", "codex")["codex"], "configured")
        entries[1]["hooks"][0]["additionalContextLimit"] = 5000
        self.assertEqual(template, json.loads(self.cx.read_bytes()))
        self.assertFalse((self.cx.parent / "config.toml").exists())
        entries[1]["hooks"][0]["additionalContextLimit"] = 99
        self.cx.write_text(json.dumps(template))
        with self.assertRaises(ValueError):
            self.run_action("enable", "codex")
        self.assertEqual(template, json.loads(self.cx.read_bytes()))
        self.cx.write_bytes(before)
        self.run_action("disable", "codex")
        self.assertEqual(json.loads(self.cx.read_bytes())["hooks"]["UserPromptSubmit"], entries[:1])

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

    def test_legacy_compact_is_not_added_by_enable_and_is_removed_by_disable(self):
        self.cx.parent.mkdir(parents=True)
        legacy = {
            "matcher": "^compact$",
            "hooks": [{
                "type": "command",
                "command": f"{shlex.quote(hooks.HOOK_PYTHON)} -IB {shlex.quote(str(self.script))} codex-compact",
                "timeout": 5,
            }],
        }
        other = {"matcher": "^startup$", "hooks": []}
        existing = {"hooks": {"SessionStart": [other]}}
        self.cx.write_text(json.dumps(existing))
        self.run_action("enable", "codex")
        self.assertEqual(json.loads(self.cx.read_bytes())["hooks"]["SessionStart"], [other])
        with_legacy = json.loads(self.cx.read_bytes())
        with_legacy["hooks"]["SessionStart"].append(legacy)
        self.cx.write_text(json.dumps(with_legacy))
        current = self.cx.read_bytes()
        status = self.run_action("status", "codex")
        self.assertEqual(status["codex-compact"], "configured")
        self.assertEqual(self.run_action("enable", "codex"), status)
        self.assertEqual(self.cx.read_bytes(), current)
        self.cx.write_bytes(current.replace(b"^compact$", b"^.*$"))
        with self.assertRaises(ValueError):
            self.run_action("disable")
        self.cx.write_bytes(current)
        self.run_action("disable")
        self.assertEqual(json.loads(self.cx.read_bytes()), existing)

    def test_install_sh_end_to_end_idempotent_status_and_uninstall(self):
        repo = Path(__file__).resolve().parents[1]
        installer = repo / "install.sh"
        env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}

        # 1. Fresh install enables both skills and both hooks
        r1 = subprocess.run([str(installer)], env=env, text=True, capture_output=True)
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assertIn('"codex": "enabled"', r1.stdout)
        self.assertIn('"antigravity": "enabled"', r1.stdout)
        self.assertIn('"codex-dispatch": "enabled"', r1.stdout)
        self.assertIn('"codex": "configured"', r1.stdout)
        self.assertIn('"antigravity": "configured"', r1.stdout)
        self.assertTrue((self.home / ".gemini/config/skills/codex-dispatch/SKILL.md").is_symlink())
        self.assertFalse((self.home / ".codex/skills/codex-dispatch").exists())
        self.assertFalse((self.home / ".codex/skills/codex-dispatch").is_symlink())
        cx_bytes = self.cx.read_bytes()
        ag_bytes = self.ag.read_bytes()

        # 2. Repeat install is idempotent and does not alter hook configs
        r2 = subprocess.run([str(installer)], env=env, text=True, capture_output=True)
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertEqual(self.cx.read_bytes(), cx_bytes)
        self.assertEqual(self.ag.read_bytes(), ag_bytes)

        # 3. Read-only --status reports enabled/configured
        rs = subprocess.run([str(installer), "--status"], env=env, text=True, capture_output=True)
        self.assertEqual(rs.returncode, 0, rs.stdout + rs.stderr)
        self.assertIn('"codex": "enabled"', rs.stdout)
        self.assertIn('"antigravity": "configured"', rs.stdout)

        # 4. --uninstall cleanly removes hooks and skills
        ru = subprocess.run([str(installer), "--uninstall"], env=env, text=True, capture_output=True)
        self.assertEqual(ru.returncode, 0, ru.stdout + ru.stderr)
        self.assertIn('"codex": "absent"', ru.stdout)
        self.assertIn('"antigravity": "absent"', ru.stdout)
        self.assertIn('"codex-dispatch": "absent"', ru.stdout)
        self.assertFalse((self.home / ".codex/skills/ai-bridge").exists())
        self.assertFalse((self.home / ".gemini/config/skills/ai-bridge").exists())
        self.assertFalse((self.home / ".gemini/config/skills/codex-dispatch").exists())

        # 5. --no-hooks enables skills while keeping hooks absent
        rnh = subprocess.run([str(installer), "--no-hooks"], env=env, text=True, capture_output=True)
        self.assertEqual(rnh.returncode, 0, rnh.stdout + rnh.stderr)
        self.assertIn('"codex": "enabled"', rnh.stdout)
        self.assertIn('"codex": "absent"', rnh.stdout)
        self.assertEqual(subprocess.run([str(installer), "--uninstall"], env=env, capture_output=True).returncode, 0)

        # 6. Invalid option exits 2
        rbad = subprocess.run([str(installer), "--bad-flag"], env=env, text=True, capture_output=True)
        self.assertEqual(rbad.returncode, 2)

        # 7. Mutually exclusive mode flags exit 2 without mutating
        rmut1 = subprocess.run([str(installer), "--status", "--uninstall"], env=env, text=True, capture_output=True)
        self.assertEqual(rmut1.returncode, 2)
        rmut2 = subprocess.run([str(installer), "--status", "--pip"], env=env, text=True, capture_output=True)
        self.assertEqual(rmut2.returncode, 2)
        rmut3 = subprocess.run([str(installer), "--uninstall", "--pip"], env=env, text=True, capture_output=True)
        self.assertEqual(rmut3.returncode, 2)

        # 8. --client codex scopes BOTH skills and hooks; antigravity stays untouched
        self.cx.unlink(missing_ok=True)
        self.ag.unlink(missing_ok=True)
        rcx = subprocess.run([str(installer), "--client", "codex"], env=env, text=True, capture_output=True)
        self.assertEqual(rcx.returncode, 0, rcx.stdout + rcx.stderr)
        self.assertTrue((self.home / ".codex/skills/ai-bridge").is_symlink())
        self.assertTrue(self.cx.exists())
        self.assertFalse((self.home / ".gemini/config/skills/ai-bridge").exists())
        self.assertFalse((self.home / ".gemini/config/skills/codex-dispatch").exists())
        self.assertFalse((self.home / ".codex/skills/codex-dispatch").exists())
        self.assertFalse(self.ag.exists())
        rucx = subprocess.run([str(installer), "--uninstall", "--client", "codex"], env=env, text=True, capture_output=True)
        self.assertEqual(rucx.returncode, 0, rucx.stdout + rucx.stderr)
        self.assertFalse((self.home / ".codex/skills/ai-bridge").exists())

        # 9. Hook conflict fails in preflight BEFORE creating any skills
        self.cx.unlink(missing_ok=True)
        self.cx.parent.mkdir(parents=True, exist_ok=True)
        conflict_bytes = b'{"hooks":{"UserPromptSubmit":[{"hooks":[{"type":"command","command":"python3 scripts/handoff.py codex","timeout":99}]}]}}\n'
        self.cx.write_bytes(conflict_bytes)
        rconf = subprocess.run([str(installer)], env=env, text=True, capture_output=True)
        self.assertNotEqual(rconf.returncode, 0)
        self.assertFalse((self.home / ".codex/skills/ai-bridge").exists())
        self.assertFalse((self.home / ".gemini/config/skills/ai-bridge").exists())
        self.assertEqual(self.cx.read_bytes(), conflict_bytes)
        self.cx.unlink()

        # 10. --pip failure rolls back newly enabled skills and hooks cleanly
        fake_bin = self.home / "fake_bin"
        fake_bin.mkdir()
        fake_py = fake_bin / "python3"
        fake_py.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "$*" == "-m pip --version" ]]; then exit 0; fi\n'
            'if [[ "${1:-}" == "-m" && "${2:-}" == "pip" && "${3:-}" == "install" ]]; then\n'
            '  echo "simulated pip failure" >&2\n'
            "  exit 1\n"
            "fi\n"
            f'exec "{sys.executable}" "$@"\n',
            encoding="utf-8",
        )
        fake_py.chmod(0o755)
        pre_ag = b'{"other": {"enabled": true}}\n'
        self.ag.parent.mkdir(parents=True, exist_ok=True)
        self.ag.write_bytes(pre_ag)
        env_pip_fail = {"HOME": str(self.home), "PATH": f"{fake_bin}:{env['PATH']}"}
        rpip = subprocess.run([str(installer), "--pip"], env=env_pip_fail, text=True, capture_output=True)
        self.assertNotEqual(rpip.returncode, 0)
        self.assertFalse((self.home / ".codex/skills/ai-bridge").exists())
        self.assertFalse((self.home / ".gemini/config/skills/ai-bridge").exists())
        self.assertFalse((self.home / ".gemini/config/skills/codex-dispatch").exists())
        self.assertFalse(self.cx.exists())
        self.assertEqual(self.ag.read_bytes(), pre_ag)

        # 11. Partial pre-existing ai-bridge on Antigravity survives rollback while newly added codex-dispatch rolls back
        rpre = subprocess.run(
            [sys.executable, "-IB", str(repo / "scripts/skill.py"), "enable", "--skill", "ai-bridge", "--client", "antigravity"],
            env=env, text=True, capture_output=True,
        )
        self.assertEqual(rpre.returncode, 0, rpre.stdout + rpre.stderr)
        rpip2 = subprocess.run([str(installer), "--pip", "--client", "antigravity"], env=env_pip_fail, text=True, capture_output=True)
        self.assertNotEqual(rpip2.returncode, 0)
        self.assertTrue((self.home / ".gemini/config/skills/ai-bridge/SKILL.md").is_symlink())
        self.assertFalse((self.home / ".gemini/config/skills/codex-dispatch").exists())
        self.assertEqual(self.ag.read_bytes(), pre_ag)

        # 12. A Bridge-only install must snapshot its new links, leaving Dispatch intact.
        subprocess.run([installer, "--dispatch-only"], env=env, check=True, capture_output=True)
        dispatch = self.home / ".gemini/config/skills/codex-dispatch/SKILL.md"
        inode = dispatch.lstat().st_ino
        failure = subprocess.run([installer, "--no-dispatch", "--pip"], env=env_pip_fail,
                                 text=True, capture_output=True)
        self.assertNotEqual(failure.returncode, 0)
        self.assertIn("simulated pip failure", failure.stderr)
        self.assertFalse((self.home / ".codex/skills/ai-bridge").is_symlink())
        self.assertTrue((self.home / ".gemini/config/skills/ai-bridge/SKILL.md").is_symlink())
        self.assertEqual(dispatch.lstat().st_ino, inode)
        self.assertFalse(self.cx.exists())
        self.assertEqual(self.ag.read_bytes(), pre_ag)


class TestInstallScopes(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = Path(__file__).resolve().parents[1]
        self.cx, self.ag = (self.home / rel for rel in hooks.FILES.values())
        self.dispatch = self.home / ".gemini/config/skills/codex-dispatch/SKILL.md"
        self.bridge = self.dispatch.parents[1] / "ai-bridge"

    def install(self, *flags, rc=0):
        env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        proc = subprocess.run([self.repo / "install.sh", *flags], env=env, text=True, capture_output=True)
        self.assertEqual(proc.returncode, rc, proc.stdout + proc.stderr)
        return proc.stdout

    def test_getting_started_preserves_the_documented_narrow_boundary(self):
        dispatch = self.install("--dispatch-only")
        self.assertNotIn(" bind ", dispatch)
        self.assertNotIn("review the prompt hook", dispatch)
        for args, hook, guide in [
            (("--no-hooks",), "", True),
            (("--client", "antigravity"), "Antigravity", True),
            (("--client", "codex"), "Codex", False),
            (("--no-dispatch",), "both clients", False),
            ((), "both clients", True),
        ]:
            with self.subTest(args=args):
                text = self.install(*args).split("Next steps", 1)[-1]
                self.assertEqual([line.strip().split(" bind ")[1] for line in text.splitlines()
                                  if " bind " in line], ["demo --future-only"])
                self.assertIn("-p demo status", text)
                self.assertIn("history", text)
                self.assertEqual("review the prompt hook" in text, bool(hook))
                if hook:
                    self.assertIn(f"In {hook}, review the prompt hook", text)
                self.assertEqual("docs/dispatch.md" in text, guide)

    def test_dispatch_only_ignores_bridge_conflicts_and_hook_files(self):
        status = self.install("--dispatch-only", "--status")
        self.assertIn('"codex-dispatch": "absent"', status)
        self.assertEqual(list(self.home.iterdir()), [])
        self.bridge.parent.mkdir(parents=True)
        foreign = self.home / "foreign"
        foreign.write_text("leave alone")
        self.ag.symlink_to(foreign)
        self.bridge.symlink_to(foreign)
        first = self.install("--dispatch-only", "--client", "antigravity")
        self.assertTrue(self.dispatch.samefile(self.repo / "skills/codex-dispatch/SKILL.md"))
        inode = self.dispatch.lstat().st_ino
        again = self.install("--dispatch-only", "--no-hooks")
        self.assertEqual(self.dispatch.lstat().st_ino, inode)
        sidecar = self.dispatch.with_name("local.md")
        sidecar.write_text("custom")
        enabled = self.install("--status", "--dispatch-only")
        self.assertIn('"codex-dispatch": "enabled"', enabled)
        disabled = self.install("--uninstall", "--dispatch-only")
        self.assertFalse(self.dispatch.is_symlink())
        self.assertEqual(sidecar.read_text(), "custom")
        for output in (status, first, again, enabled, disabled):
            self.assertNotIn("hooks:", output)
            self.assertNotIn('"antigravity":', output)
            self.assertNotIn(" bind ", output)
        self.assertEqual(self.ag.readlink(), foreign)
        self.assertEqual(self.bridge.readlink(), foreign)
        self.assertEqual(foreign.read_text(), "leave alone")
        self.assertFalse((self.home / ".codex").exists())

    def test_bridge_only_ignores_foreign_dispatch_link_and_scopes_both_clients(self):
        self.dispatch.parent.mkdir(parents=True)
        other = self.home / "other-checkout"
        self.dispatch.symlink_to(other)
        self.install(rc=1)
        self.install("--dispatch-only", rc=1)
        self.assertFalse(self.cx.exists() or self.ag.exists() or self.bridge.exists())
        self.assertNotIn("codex-dispatch", self.install("--no-dispatch"))
        self.assertTrue(self.cx.exists() and self.ag.exists() and self.bridge.exists())
        status = self.install("--no-dispatch", "--status", "--client", "antigravity")
        self.assertNotIn("codex-dispatch", status)
        self.assertNotIn('"codex":', status)
        self.assertIn('"antigravity": "enabled"', status)
        self.install("--uninstall", "--client", "antigravity", "--no-dispatch")
        self.assertFalse(self.bridge.exists())
        self.assertNotIn("ai-bridge", json.loads(self.ag.read_bytes()))
        status = self.install("--no-dispatch", "--status")
        self.assertIn('"codex": "enabled"', status)
        self.assertIn('"codex": "configured"', status)
        self.assertIn("conflict", self.install("--dispatch-only", "--uninstall"))
        self.assertEqual(self.dispatch.readlink(), other)

    def test_dispatch_only_preflights_without_invoking_cli_or_requiring_bridge_hooks(self):
        checkout = self.home / "dispatch checkout"
        for name in ("install.sh", "scripts/skill.py", "skills/codex-dispatch/SKILL.md",
                     "src/ai_bridge/__init__.py", "src/ai_bridge/skill_links.py", "src/ai_bridge/path_identity.py"):
            (checkout / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self.repo / name, checkout / name)
        self.repo = checkout
        self.install("--dispatch-only", rc=1)
        self.assertFalse((self.home / ".gemini").exists())
        cli = checkout / "scripts/dispatch.py"
        cli.write_text("from pathlib import Path\n(Path.home() / 'started').touch()\n")
        self.install("--dispatch-only")
        status = subprocess.check_output(
            [sys.executable, "-IB", checkout / "scripts/skill.py", "status", "--skill", "codex-dispatch"],
            env={"HOME": str(self.home)},
        )
        self.assertEqual(json.loads(status), {"antigravity": "enabled"})
        cli.unlink()
        (checkout / "skills/codex-dispatch/SKILL.md").unlink()
        self.assertIn('"codex-dispatch": "broken"', self.install("--dispatch-only", "--status"))
        self.assertIn('"codex-dispatch": "absent"', self.install("--dispatch-only", "--uninstall"))
        self.assertFalse(self.dispatch.is_symlink())
        self.assertFalse((self.home / "started").exists())

    def test_incompatible_scopes_fail_without_writes(self):
        for flags in (
            ("--dispatch-only", "--no-dispatch"),
            ("--no-dispatch", "--dispatch-only", "--status"),
            ("--dispatch-only", "--no-skill"),
            ("--pip", "--dispatch-only"),
            ("--client", "codex", "--dispatch-only"),
            ("--dispatch-only", "--client", "codex", "--uninstall"),
            ("--client", "antigravity", "--client", "codex"),
        ):
            with self.subTest(flags=flags):
                self.install(*flags, rc=2)
        self.assertEqual(list(self.home.iterdir()), [])
