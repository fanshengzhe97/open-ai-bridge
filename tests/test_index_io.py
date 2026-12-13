"""Exercise the indexer's read pattern with an in-memory log and database."""
from collections import Counter
import hashlib
from io import BytesIO
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from ai_bridge import index
from ai_bridge.model import Source


class CountedLog(BytesIO):
    read_bytes = 0

    def fileno(self):
        return -1  # os.fstat is mocked

    def read(self, size=-1):
        data = super().read(size)
        self.read_bytes += len(data)
        return data

    def readinto(self, buffer):
        size = super().readinto(buffer)
        self.read_bytes += size
        return size

    def readline(self, size=-1):
        data = super().readline(size)
        self.read_bytes += len(data)
        return data


class IndexReadTests(TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(index._SCHEMA)
        path = Mock(spec=Path)
        path.resolve.return_value = path
        path.is_file.return_value = True
        path.suffix = ".jsonl"
        self.source = Source("codex", "wsl", "sample", path)

    def ingest(self, data, *, expected_reads=None):
        old = self.db.execute("SELECT * FROM files").fetchone()
        stream = CountedLog(data)
        self.source.path.open.return_value = stream
        stat = SimpleNamespace(st_dev=1, st_ino=2, st_nlink=1, st_size=len(data), st_mtime_ns=3)
        self.source.path.stat.return_value = stat
        stats = Counter()
        with patch("ai_bridge.index.os.fstat", return_value=stat):
            index._import(self.db, self.source, old, stats)
        self.assertEqual(stream.read_bytes, len(data) if expected_reads is None else expected_reads)
        cursor, guard = self.db.execute("SELECT cursor, guard FROM files").fetchone()
        complete = data.rfind(b"\n") + 1
        self.assertEqual(cursor, complete)
        self.assertEqual(guard, hashlib.sha256(data[:complete]).hexdigest())
        return stats

    def test_document_read_once_and_oversize_not_read(self):
        self.source.path.suffix = ".md"
        for size in (42, index.MAX_BODY + 1):
            with self.subTest(size=size):
                data = b"x" * size
                stream = CountedLog(data)
                self.source.path.open.return_value = stream
                info = SimpleNamespace(st_dev=1, st_ino=2, st_nlink=1, st_size=size, st_mtime_ns=3)
                self.source.path.stat.return_value = info
                stats = Counter()
                with patch("ai_bridge.index.os.fstat", return_value=info):
                    index._import(self.db, self.source, None, stats)
                self.assertEqual(stream.read_bytes, size if size <= index.MAX_BODY else 0)
                self.assertEqual(stats["bytes_considered"], stream.read_bytes)
                self.assertEqual(stats["oversize"], int(size > index.MAX_BODY))

    def test_batch_remove_skips_retained_sources(self):
        rows = [(str(i),) for i in range(1002)]
        self.db.executemany("INSERT INTO files(id) VALUES (?)", rows)
        self.db.executemany("INSERT INTO messages(source,body) VALUES (?, 'content')", rows)
        deletes = []
        self.db.set_trace_callback(lambda stmt: deletes.append(stmt)
                                   if stmt.startswith("DELETE FROM messages ") else None)
        index._remove(self.db, [r[0] for r in rows[:-1]])
        self.assertEqual(len(deletes), 3)
        self.assertEqual([r[0] for r in self.db.execute("SELECT id FROM files")], ["1001"])
        self.assertEqual([r[0] for r in self.db.execute("SELECT source FROM messages")], ["1001"])

    def test_prefix_read_once_and_append_hashed_during_parse(self):
        prefix = b'{"padding":"' + b"x" * 1_200_000 + b'"}\n'
        self.ingest(prefix)
        data = prefix + b"{}\n"
        delta = self.ingest(data)
        self.assertEqual((delta["bytes_considered"], delta["bytes_verified"]), (3, len(prefix)))
        steady = self.ingest(data, expected_reads=0)
        self.assertEqual((steady["unchanged"], steady["bytes_verified"]), (1, 0))

    def test_short_reads_can_never_verify_a_truncated_prefix(self):
        class SplitRead(CountedLog):
            def readinto(self, buffer):
                return super().readinto(buffer[:17])
        data = b"0123456789" * 5000
        self.assertEqual(index._guard(SplitRead(data), len(data)), hashlib.sha256(data).hexdigest())
        with self.assertRaisesRegex(ValueError, "截断"):
            index._guard(SplitRead(data), len(data)+1)

    @patch("ai_bridge.index.MAX_RECORD", 128)
    def test_split_oversize_and_malformed_rows(self):
        data = b"{}\nbad-json\n" + b"x" * 180_000
        first = self.ingest(data)
        self.assertEqual((first["malformed"], first["pending"], first["oversize"]), (1, 1, 0))
        data += b"more\n{}\n{"
        second = self.ingest(data)
        self.assertEqual((second["replaced"], second["oversize"], second["pending"]), (0, 1, 1))
        last = self.ingest(data + b"}\n")
        self.assertEqual((last["replaced"], last["pending"], last["bytes_considered"]), (0, 0, 3))

    def test_prefix_mismatch_restarts_hash(self):
        old = b'{}\n{"a":1}\n{}\n'
        self.ingest(old)
        data = old.replace(b"1", b"2") + b"{}\n"
        changed = self.ingest(data, expected_reads=len(old) + len(data))
        self.assertEqual(changed["replaced"], 1)
        self.assertEqual(self.ingest(data + b"{}\n")["replaced"], 0)
