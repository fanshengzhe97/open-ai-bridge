"""Every metadata use rechecks its native DB and WAL, even within one request."""
from contextlib import closing
import errno
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ai_bridge.adapters import snapshot


class SnapshotTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "测 试#?.db"
        self.create(self.path, 1)
        self.copy = shutil.copyfile
        self.copies = self.enterContext(patch.object(snapshot.shutil, "copyfile", wraps=self.copy))

    def create(self, path, value):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE demo(value)")
            db.execute("INSERT INTO demo VALUES(?)", (value,))

    def value(self, path=None):
        with snapshot.metadata_copy(path or self.path) as db:
            return db.execute("SELECT value FROM demo").fetchone()[0] if db else None

    def targets(self):
        return [Path(call.args[1]) for call in self.copies.call_args_list]

    def test_full_temp_volume_retries_the_whole_wal_snapshot_once(self):
        home = self.root / "home"
        home.mkdir()
        def write(src, dst):
            if src.name.endswith("-wal") and home not in dst.parents:
                dst.write_bytes(b"incomplete")
                raise OSError(errno.ENOSPC, "volume full")
            return self.copy(src, dst)

        with closing(sqlite3.connect(self.path)) as live, patch.dict(os.environ, HOME=str(home)):
            live.execute("PRAGMA journal_mode=WAL")
            live.execute("UPDATE demo SET value=2")
            live.commit()
            self.copies.side_effect = write
            with snapshot.metadata_request():
                self.assertEqual(self.value(), 2)
                first, wal, second, second_wal = self.targets()
                self.assertEqual(first.parent, wal.parent)
                self.assertFalse(first.parent.exists())
                self.assertEqual(second.parent, second_wal.parent)
                self.assertEqual(second.parent.parent, home)
                self.assertEqual(second.parent.stat().st_mode & 0o777, 0o700)
                self.assertEqual(self.value(), 2)
                self.assertEqual(self.copies.call_count, 4)
            self.assertFalse(list(home.iterdir()))

    def test_storage_failure_is_bounded_and_other_errors_do_not_fall_back(self):
        self.copies.side_effect = OSError(errno.ENOSPC, "disk")
        with patch.dict(os.environ, HOME=str(self.root)), self.assertRaisesRegex(ValueError, "临时空间"):
            self.value()
        self.assertEqual(self.copies.call_count, 2)
        self.assertTrue(all(not t.parent.exists() for t in self.targets()))
        self.copies.side_effect = PermissionError(errno.EACCES, "denied")
        with self.assertRaises(PermissionError):
            self.value()
        self.assertEqual(self.copies.call_count, 3)

    def test_one_copy_per_request_and_no_connection_state_leaks(self):
        with snapshot.metadata_request():
            with snapshot.metadata_copy(self.path) as db:
                db.row_factory = lambda cursor, row: ("changed",)
                db.execute("PRAGMA query_only=OFF")
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute("DELETE FROM demo")
            self.assertEqual(self.value(), 1)
            target, = self.targets()
            self.assertTrue(target.exists())
            self.assertEqual(target.parent.stat().st_mode & 0o777, 0o700)
            with snapshot.metadata_request():
                self.assertEqual(self.value(), 1)
            self.assertFalse(self.targets()[-1].exists())
            self.assertEqual(self.value(), 1)
            self.assertEqual(self.copies.call_count, 2)
        self.assertFalse(target.parent.exists())
        self.assertEqual(self.value(), 1)
        self.assertEqual(self.copies.call_count, 3)
        self.assertFalse(self.targets()[-1].parent.exists())

    def test_wal_changes_invalidate_the_copy(self):
        with closing(sqlite3.connect(self.path)) as live, snapshot.metadata_request():
            live.execute("PRAGMA journal_mode=WAL")
            live.execute("PRAGMA wal_autocheckpoint=0")
            for value in (2, 3, 4):
                live.execute("UPDATE demo SET value=?", (value,))
                live.commit()
                before = {p: p.read_bytes() for p in self.root.iterdir()}
                self.assertEqual(self.value(), value)
                self.assertEqual(self.value(), value)
                self.assertEqual(before, {p: p.read_bytes() for p in self.root.iterdir()})
            self.assertEqual(self.copies.call_count, 6)
        self.assertFalse(any(p.exists() for p in self.targets()))

    def test_removal_replacement_and_symlink_do_not_return_a_prior_copy(self):
        with snapshot.metadata_request():
            self.assertEqual(self.value(), 1)
            old = self.path.stat()
            other = self.root / "new"
            self.create(other, 2)
            os.utime(other, ns=(old.st_atime_ns, old.st_mtime_ns))
            other.replace(self.path)
            self.assertEqual(self.value(), 2)
            self.path.rename(other)
            self.assertIsNone(self.value())
            self.path.symlink_to(other)
            with self.assertRaises(OSError):
                self.value()
            self.assertEqual(self.copies.call_count, 2)

    def test_collision_and_exception_cleanup(self):
        other = self.root / "windows" / self.path.name
        other.parent.mkdir()
        self.create(other, 2)
        with self.assertRaisesRegex(RuntimeError, "interrupt"):
            with snapshot.metadata_request():
                self.assertEqual((self.value(), self.value(other), self.value()), (1, 2, 1))
                raise RuntimeError("interrupt")
        self.assertEqual(self.copies.call_count, 2)
        self.assertFalse(any(p.parent.exists() for p in self.targets()))

    def test_failed_revalidation_never_falls_back_to_previous_copy(self):
        with snapshot.metadata_request():
            self.assertEqual(self.value(), 1)
            versions = [{self.path: (0, 0, v, 0, 0)} for v in range(6)]
            with patch.object(snapshot, "_snapshot", side_effect=versions), self.assertRaises(OSError):
                self.value()
        self.assertFalse(any(p.parent.exists() for p in self.targets()))

    def test_two_racing_writes_release_stale_copies_before_retry(self):
        with closing(sqlite3.connect(self.path)) as live, snapshot.metadata_request():
            def race(src, dst):
                self.copy(src, dst)
                n = self.copies.call_count
                if n < 3:
                    live.execute("UPDATE demo SET value=?", (n+1,))
                    live.commit()
            self.copies.side_effect = race
            self.assertEqual(self.value(), 3)
            self.assertEqual(self.value(), 3)
            a, b, current = self.targets()
            self.assertFalse(a.exists() or b.exists())
            self.assertTrue(current.exists())
        self.assertFalse(current.exists())
