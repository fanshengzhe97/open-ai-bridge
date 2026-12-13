"""Synthetic private state only. Exercise the cache through their public operations."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import index
from ai_bridge.scope import Project


class StoreTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        state = self.root / "test #1?" / "sample"
        self.project = Project("sample", state, {}, frozenset(), frozenset(), (), "policy")
        self.index = state / "index.sqlite3"


    def rejected(self, path, reason):
        p = self.project
        calls = (lambda: index.search(p, "sample"), lambda: index.sync(p, rebuild=True))
        for call in calls:
            with self.assertRaisesRegex(ValueError, reason):
                call()

    def test_directory_and_ancestor_links(self):
        p = self.project
        index.sync(p)
        parent = p.directory.parent
        moved = parent.rename(self.root / "moved")
        parent.symlink_to(moved)
        with patch("sqlite3.connect", side_effect=AssertionError):
            for path in (self.index,):
                self.rejected(path, "链接")
            parent.unlink()
            moved.rename(parent)
            p.directory.chmod(0o500)
            try:
                for path in (self.index,):
                    self.rejected(path, "0700")
            finally:
                p.directory.chmod(0o700)

    def test_private_files_checked_before_connect(self):
        index.sync(self.project)
        target = self.root / "unrelated"
        target.touch(mode=0o600)
        target.write_bytes(b"preserve")
        with patch("sqlite3.connect", side_effect=AssertionError):
            for path in (self.index,):
                path.chmod(0o700)
                self.rejected(path, "0600")
                path.chmod(0o600)
                for suffix in ("-shm", "-wal", "-journal"):
                    with self.subTest(file=path.name, suffix=suffix):
                        side = path.with_name(path.name + suffix)
                        side.symlink_to(self.root / "absent")
                        self.rejected(path, "链接")
                        side.unlink()
                        side.hardlink_to(target)
                        self.rejected(path, "链接")
                        side.unlink()
                        side.touch()
                        side.chmod(0o640)
                        self.rejected(path, "0600")
                        side.unlink()
        self.assertEqual(target.read_bytes(), b"preserve")

    def test_orphaned_journal_never_claimed(self):
        self.project.directory.mkdir(mode=0o700, parents=True)
        for path in (self.index,):
            side = path.with_name(path.name + "-journal")
            side.touch(mode=0o600)
            side.write_bytes(b"preserve")
            self.rejected(path, "主文件缺失")
            self.assertEqual(side.read_bytes(), b"preserve")
            self.assertFalse(path.exists())

    def test_corruption_and_foreign_schema_do_not_reinitialize(self):
        self.project.directory.mkdir(mode=0o700, parents=True)
        for path in (self.index,):
            path.touch(mode=0o600)
            path.write_bytes(b"broken database")
            self.rejected(path, "损坏")
            self.assertEqual(path.read_bytes(), b"broken database")
            path.write_bytes(b"")
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE unrelated(value TEXT)")
            before = path.read_bytes()
            self.rejected(path, "版本|结构")
            self.assertEqual(path.read_bytes(), before)
            with closing(sqlite3.connect(path)) as db:
                db.execute("DROP TABLE unrelated")
            self.rejected(path, "版本|结构")

    def test_policy_must_be_unambiguous(self):
        index.sync(self.project)
        for change in ("INSERT INTO meta VALUES ('extra')", "DELETE FROM meta"):
            with closing(sqlite3.connect(self.index)) as db, db:
                db.execute(change)
            before = self.index.read_bytes()
            self.rejected(self.index, "授权记录")
            self.assertEqual(self.index.read_bytes(), before)

    def test_uncommitted_first_write_then_retry(self):
        p = self.project
        with self.assertRaisesRegex(ValueError, "路径"):
            index.sync(replace(p, homes={"wsl": self.root / "missing"}, roots=frozenset({"/demo"})))
        with self.assertRaisesRegex(ValueError, "search"):
            index.search(p, "sample")
        self.assertEqual(index.sync(p)["indexed"], 0)
