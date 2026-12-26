import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ai_bridge.adapters.antigravity import discover, parse
from ai_bridge.model import Message, Source


class ParseTest(unittest.TestCase):
    user = dict(source="USER_EXPLICIT", type="USER_INPUT", status="DONE",
                content="<USER_REQUEST>\nhello\n</USER_REQUEST>\n"
                        "<ADDITIONAL_METADATA>private</ADDITIONAL_METADATA>")
    model = dict(source="MODEL", type="PLANNER_RESPONSE", status="DONE",
                 content="reply", thinking="private", created_at="2025-02-01T09:00:00Z")

    def test_only_visible_content(self):
        self.assertEqual(parse(self.user), Message("user", "hello"))
        self.assertEqual(parse(self.model), Message("assistant", "reply", self.model["created_at"]))
        self.assertEqual(parse(dict(self.user, content="plain")), Message("user", "plain"))

    def test_skip_unsafe_steps(self):
        for bad in (
            {"source": "SYSTEM"}, {"type": "GENERIC"}, {"source": "USER_EXPLICIT"},
            {"status": "RUNNING"}, {"status": "ERROR"}, {"status": "CANCELED"},
            {"error": "bad"}, {"tool_calls": [{}]}, {"truncated_fields": ["content"]},
            {"content": "<thinking>private</thinking>reply"}, {"content": "[truncated]"},
            {"content": "  "}, {"content": ["text"]}, {"content": None},
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(parse(self.model | bad))
        for body in ("<USER_REQUEST>partial", "<USER_REQUEST></USER_REQUEST>",
                     "preface<USER_REQUEST>text</USER_REQUEST>",
                     "<ADDITIONAL_METADATA>private</ADDITIONAL_METADATA>"):
            self.assertIsNone(parse(dict(self.user, content=body)))
        self.assertIsNone(parse(None))


class DiscoveryTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.root = self.home / ".gemini/antigravity"
        self.root.mkdir(parents=True)
        self.database = self.root / "conversation_summaries.db"

    def transcript(self, key, full=True):
        path = self.root / "brain" / key / ".system_generated/logs"
        path.mkdir(parents=True, exist_ok=True)
        log = path / ("transcript_full.jsonl" if full else "transcript.jsonl")
        log.touch()
        return log

    def database_wal(self):
        db = sqlite3.connect(self.database)
        self.addCleanup(db.close)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE conversation_summaries "
                   "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT)")
        db.execute("CREATE TABLE conversation_parents (conversation_id TEXT, parent_id TEXT)")
        db.commit()
        return db

    def test_fallback_and_one_log_per_session(self):
        self.assertEqual(list(discover(self.home, "wsl")), [])
        self.transcript("first", full=False)
        full = self.transcript("first")
        short = self.transcript("second", full=False)
        self.assertEqual(list(discover(self.home, "windows")), [
            Source("antigravity", "windows", "first", full),
            Source("antigravity", "windows", "second", short),
        ])
        self.database.write_bytes(b"invalid database")
        self.assertEqual(len(list(discover(self.home, "wsl"))), 2)

    def test_wal_metadata_without_changing_source_files(self):
        db = self.database_wal()
        uri = "file:///example%20project"
        db.executemany("INSERT INTO conversation_summaries VALUES(?,?,?)", [
            ("root", json.dumps([uri]), ""), ("child", "", "root"),
            ("separate", '["file:///a","file:///b"]', "root"),
            ("bad", "?", "root"),
        ])
        db.execute("INSERT INTO conversation_parents VALUES ('leaf','child')")
        db.commit()
        for key in ("root", "child", "leaf", "separate", "bad"):
            self.transcript(key)

        def original_files():
            return {p: (p.stat().st_mtime_ns, p.read_bytes())
                    for p in self.root.iterdir() if p.is_file()}

        before = original_files()
        self.assertTrue(Path(str(self.database) + "-wal").stat().st_size)
        got = {s.session: (s.workspace, s.parent) for s in discover(self.home, "wsl")}
        self.assertEqual(before, original_files())
        self.assertEqual(got, {
            "root": (uri, ""), "child": (uri, "root"), "leaf": (uri, "child"),
            "separate": ("", "root"), "bad": ("", "root"),
        })

    def test_conflicting_parents_or_cycles(self):
        db = self.database_wal()
        for key in ("conflict", "loop"):
            self.transcript(key)
            db.execute("INSERT INTO conversation_summaries VALUES(?,?,?)",
                       (key, '["file:///example"]', "other"))
        db.executemany("INSERT INTO conversation_parents VALUES(?,?)",
                       [("conflict", "different"), ("other", "loop")])
        db.commit()
        self.assertEqual([(s.workspace, s.parent) for s in discover(self.home, "wsl")],
                         [("", ""), ("", "")])

    def test_changed_snapshot_rejected(self):
        self.transcript("root")
        db = self.database_wal()
        db.execute("INSERT INTO conversation_summaries VALUES(?,?,?)", ("root", '["/path"]', ""))
        db.commit()
        states = [{self.database: (0, 0, size, 0, 0)} for size in range(6)]
        with patch("ai_bridge.adapters.snapshot._snapshot", side_effect=states):
            self.assertEqual(next(discover(self.home, "wsl")).workspace, "")

    def test_no_symlink(self):
        log = self.transcript("linked")
        log.unlink()
        log.symlink_to(self.database)
        self.database.touch()
        self.assertEqual(list(discover(self.home, "wsl")), [])
