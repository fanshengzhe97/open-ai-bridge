"""Exercise registration only against temporary, synthetic homes."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
import errno
import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from ai_bridge import profiles
from ai_bridge.scope import Project, here


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), AI_BRIDGE_HOME="", CODEX_THREAD_ID="", ANTIGRAVITY_CONVERSATION_ID=""))
        self.repo = self.home / ".ai-shared/config"
        self.cwd = self.home / 'A "测试" 项目'
        self.other = self.home / "other"
        self.windows = self.home / "windows"
        for directory in (self.repo, self.cwd, self.other, self.windows):
            directory.mkdir(parents=True, mode=0o700)
        self.parser = argparse.ArgumentParser()
        profiles.configure(self.parser)
        self.profile = self.repo / "alpha.local.toml"

    def command(self, *args, cwd=None):
        return profiles.run(self.parser.parse_args(list(map(str, args))), self.repo, cwd or self.cwd)

    def test_preview_add_list_and_workspace_match(self):
        args = ("add", "alpha", "--root", "../other", "--windows-home", self.windows,
                "--include", "antigravity@wsl:abc", "--include", "codex@windows:xyz")
        (self.cwd / "fake.local.toml").write_text("unused")
        with patch.object(Project, "sources", side_effect=AssertionError("history scan")):
            self.assertEqual(self.command("list"), {"projects": []})
            draft = self.command(*args)
            self.assertFalse(draft["applied"])
            self.assertEqual(list(self.repo.iterdir()), [])
            self.assertEqual(self.command(*args, "--apply"), draft | {"applied": True})
            self.assertEqual(list(self.repo.iterdir()), [self.profile])
            self.assertEqual(self.profile.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.profile.stat().st_nlink, 1)
            project = Project.load(self.profile)
            self.assertEqual(project.homes, {"wsl": self.home, "windows": self.windows})
            self.assertEqual(project.selected, {"antigravity@wsl:abc", "codex@windows:xyz"})
            self.assertEqual(project.directory, self.repo.parent / "data/alpha")
            self.assertFalse(project.directory.exists())
            for root in (self.cwd, self.other):
                self.assertEqual(here(self.repo, root), project)
            sub = self.cwd / "sub"
            sub.mkdir()
            self.assertEqual(here(self.repo, sub), project)
            self.assertNotIn(str(sub), project.roots)
            with self.assertRaises(ValueError):
                here(self.repo, self.home)
            listed, = self.command("list")["projects"]
            self.assertEqual((listed["project"], listed["included_ids"]), ("alpha", 2))
            self.assertNotIn("include", listed)

    def test_reject_implicit_apply_and_invalid_input(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.command("add", "alpha", "--app")
        alias = self.home / "alias"
        alias.symlink_to(self.home)
        for root in ("/", "/home", self.home, alias, self.cwd, self.home / "missing"):
            with self.subTest(root=root), self.assertRaises((ValueError, OSError)):
                self.command("add", "alpha", "--root", root, "--apply")
        for args in (("../bad",), ("a\nb",), ("alpha", "--include", "codex@windows:abc"),
                     ("alpha", "--include", "codex@wsl:.."), ("alpha", "--include", "bad"),
                     ("alpha", "--include", "codex@wsl:a", "--include", "codex@wsl:a"),
                     ("alpha", "--windows-home", self.home)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.command("add", *args, "--apply")
        self.assertEqual(list(self.repo.iterdir()), [])

    def test_conflicting_projects(self):
        self.command("add", "alpha", "--include", "codex@wsl:a", "--apply")
        before = self.profile.read_bytes()
        for name, cwd, args in [("alpha", self.other, []), ("ALPHA", self.other, []),
                                ("beta", self.other, ["--include", "codex@wsl:a"]),
                                ("beta", self.cwd, []), ("beta", self.other, ["--root", self.cwd])]:
            with self.subTest(name=name, cwd=cwd, args=args), self.assertRaises(ValueError):
                self.command("add", name, *args, "--apply", cwd=cwd)
        self.assertEqual(self.profile.read_bytes(), before)
        self.assertEqual(list(self.repo.iterdir()), [self.profile])
        self.profile.rename(self.repo / "beta.local.toml")
        with self.assertRaises(ValueError):
            self.command("add", "beta", "--apply", cwd=self.other)

    def test_orphaned_or_linked_state_rejected(self):
        target = self.repo.parent / "data/alpha"
        target.mkdir(parents=True)
        with self.assertRaises(ValueError):
            self.command("add", "alpha", "--apply")
        target.rmdir()
        target.symlink_to(self.other)
        with self.assertRaises(ValueError):
            self.command("add", "alpha", "--apply")
        target.unlink()
        target.parent.rmdir()
        target.parent.symlink_to(self.other)
        with self.assertRaises(ValueError):
            self.command("add", "alpha", "--apply")
        self.assertFalse(self.profile.exists())

    def test_unsafe_registry_rejected(self):
        self.repo.chmod(0o777)
        with self.assertRaises(ValueError):
            self.command("add", "alpha", "--apply")
        self.repo.chmod(0o700)
        self.profile.symlink_to(self.other / "missing")
        with self.assertRaises(ValueError):
            self.command("add", "alpha", "--apply")
        self.assertTrue(self.profile.is_symlink())

    def test_concurrent_claims_are_serialized(self):
        gate = Barrier(5)

        def register(i):
            gate.wait(timeout=5)
            try:
                self.command("add", f"proj-{i}", "--apply")
                return True
            except ValueError:
                return False

        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(sum(pool.map(register, range(5))), 1)
        self.assertEqual(len(self.command("list")["projects"]), 1)
        self.assertEqual(here(self.repo, self.cwd).roots, {str(self.cwd)})

    def test_no_overwrite_on_late_file_creation(self):
        real_link = os.link

        def race(*args, **kwargs):
            self.profile.write_text("existing")
            return real_link(*args, **kwargs)

        with patch.object(os, "link", side_effect=race), self.assertRaises(FileExistsError):
            self.command("add", "alpha", "--apply")
        self.assertEqual(self.profile.read_text(), "existing")
        self.assertEqual(list(self.repo.iterdir()), [self.profile])

    def test_named_temp_fallback_and_interrupted_write(self):
        real_open = os.open
        tmpfile_flag = getattr(os, "O_TMPFILE", 0)

        def unsupported(path, flags, *args, **kwargs):
            if tmpfile_flag and flags & tmpfile_flag == tmpfile_flag:
                raise OSError(errno.EOPNOTSUPP, "temporary inode unsupported")
            return real_open(path, flags, *args, **kwargs)

        with patch.object(os, "open", side_effect=unsupported):
            with patch.object(os, "fsync", side_effect=OSError), self.assertRaises(OSError):
                self.command("add", "alpha", "--apply")
            self.assertEqual(list(self.repo.iterdir()), [])
            self.assertTrue(self.command("add", "alpha", "--apply")["applied"])
        self.assertEqual(list(self.repo.iterdir()), [self.profile])
        self.assertEqual(here(self.repo, self.cwd).name, "alpha")
