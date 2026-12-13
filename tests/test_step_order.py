"""Compare incremental Antigravity indexing with an independent active-branch model."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import random
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import compatibility, index
from ai_bridge.adapters import antigravity
from ai_bridge.adapters.snapshot import metadata_copy, metadata_request
from ai_bridge.scope import Project


def line(number, text, *, visible=True):
    record = dict(type="PLANNER_RESPONSE", source="MODEL", status="DONE", content=text,
                  created_at="2026-12-01T10:10:11Z")
    if number is not None:
        record["step_index"] = number
    if not visible:
        record["tool_calls"] = [{"name": "not_visible"}]
    return json.dumps(record, ensure_ascii=False).encode() + b"\n"


class StepOrderTests(TestCase):
    def setUp(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        self.p = Project("demo", home / "index", {"wsl": home},
                         frozenset({"/work/lab"}), frozenset(), (), "policy")
        root = home / ".gemini/antigravity"
        self.log = root / "brain/desktop/.system_generated/logs/transcript_full.jsonl"
        self.log.parent.mkdir(parents=True)
        self.state = root / "conversation_summaries.db"
        self.update("CREATE TABLE conversation_summaries "
                    "(conversation_id, workspace_uris, parent_conversation_id, step_count)")
        self.update("""INSERT INTO conversation_summaries VALUES
                    ('desktop','["/work/lab"]',NULL,3)""")

    def update(self, sql, values=()):
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute(sql, values)

    def bound(self, value):
        self.update("UPDATE conversation_summaries SET step_count=?", (value,))

    def append(self, data):
        with self.log.open("ab") as f:
            f.write(data)

    def test_rewind_over_gap_removes_old_suffix_then_appends_incrementally(self):
        self.log.write_bytes(line(0, "first") + line(1, "former") + line(2, "gone" + "旧"*500))
        old = index.search(self.p, "gone", refresh=True)["results"][0]["expand_ref"]
        self.append(line(3, "tentative") + line(1, "replacement") + line(5, "tail"))
        self.bound(6)
        self.assertFalse(index.search(self.p, "gone")["results"])
        with self.assertRaises(ValueError):
            index.expand(self.p, old)
        stats = index.sync(self.p)
        self.assertEqual((stats["desktop_rewinds"], stats["indexed"], stats["added"]), (1, 3, 3))
        for text in ("former", "gone", "tentative"):
            self.assertFalse(index.search(self.p, text)["results"])
        for text in ("first", "replacement", "tail"):
            self.assertTrue(index.search(self.p, text)["results"])
        length = self.log.stat().st_size
        last = line(9, "final")
        self.append(last)
        self.bound(10)
        stats = index.sync(self.p)
        self.assertEqual((stats["added"], stats["bytes_considered"], stats["bytes_verified"]),
                         (1, len(last), length))
        latest = index.search(self.p, "final", "antigravity")
        self.assertEqual([h["excerpt"] for h in latest["results"]], ["final"])
        self.assertEqual(index.sync(self.p, rebuild=True)["indexed"], 4)
        self.assertEqual(index.search(self.p, "final", "antigravity"), latest)

    def test_routing_cache_tracks_wal_and_never_crosses_requests(self):
        self.log.write_bytes(line(0, "visible") + line(2, "last"))
        with closing(sqlite3.connect(self.state)) as live, patch.object(
                antigravity, "_decode_tables", wraps=antigravity._decode_tables) as decode:
            live.execute("PRAGMA journal_mode=WAL")
            live.execute("PRAGMA wal_autocheckpoint=0")
            with metadata_request():
                with metadata_copy(self.state) as db:
                    spaces, parents = antigravity._read_tables(db, strict=True)
                    with self.assertRaises(TypeError):
                        parents["desktop"] = "other"
                    self.assertIsInstance(spaces["desktop"], frozenset)
                self.assertTrue(index.search(self.p, "last", refresh=True)["results"])
                self.assertEqual(decode.call_count, 1)
                live.execute("UPDATE conversation_summaries SET step_count=1")
                live.commit()
                self.assertFalse(index.search(self.p, "last")["results"])
                self.assertEqual(index.sync(self.p)["indexed"], 1)
                self.assertEqual(decode.call_count, 2)
            with metadata_request():
                self.assertTrue(index.search(self.p, "visible", refresh=True)["results"])
                self.assertEqual(decode.call_count, 3)

    def test_summary_only_shrink_rejects_automatic_and_manually_selected_hits(self):
        self.log.write_bytes(line(0, "first") + line(2, "discarded" + "旧"*500))
        for project in (self.p, replace(self.p, selected=frozenset({"antigravity@wsl:desktop"}))):
            with metadata_request():
                self.bound(3)
                hit = index.search(project, "discarded", refresh=True)["results"][0]
                self.bound(1)
                self.assertFalse(index.search(project, "discarded")["results"])
                with self.assertRaises(ValueError):
                    index.expand(project, hit["expand_ref"])
                self.assertEqual(index.sync(project)["indexed"], 1)
                self.assertFalse(index.search(project, "discarded")["results"])
                self.assertTrue(index.search(project, "first")["results"])
                for invalid in (0, -1, None, "unknown"):
                    self.bound(invalid)
                    self.assertEqual(index.sync(project)["indexed"], 0)
                self.bound(3)
                self.assertEqual(index.sync(project)["indexed"], 2)

    def test_bad_step_withholds_all_rows_until_corrected(self):
        for value in (True, None, "1", -1, 2**63):
            with self.subTest(value=value):
                self.log.write_bytes(line(0, "start") + line(value, "malformed"))
                stats = index.sync(self.p)
                self.assertEqual((stats["indexed"], stats["unverified_steps"]), (0, 1))
                self.assertFalse(index.search(self.p, "start")["results"])
                self.assertEqual(index.sync(self.p)["bytes_considered"], 0)
                probe = compatibility.probe(self.p, "antigravity")
                self.assertEqual((probe["status"], probe["visible"]), ("review", 0))
                self.assertEqual(probe["unverified_steps"], 1)
                self.log.write_bytes(line(0, "start") + line(1, "recovered"))
                self.assertEqual(index.sync(self.p)["indexed"], 2)

    def test_old_unnumbered_logs_do_not_mix_with_numbered_steps(self):
        self.update("ALTER TABLE conversation_summaries DROP COLUMN step_count")
        self.log.write_bytes(line(None, "legacy"))
        self.assertEqual(index.sync(self.p)["indexed"], 1)
        self.append(line(1, "replacement"))
        self.assertEqual(index.sync(self.p)["unverified_steps"], 1)
        self.assertFalse(index.search(self.p, "legacy")["results"])
        self.log.write_bytes(line(0, "first") + line(1, "later") + line(0, "new"))
        self.assertEqual(index.sync(self.p)["indexed"], 1)
        self.assertTrue(index.search(self.p, "new")["results"])

    def test_random_rewinds_limits_hidden_steps_and_split_writes(self):
        rng = random.Random(4701)
        active = {}
        self.log.touch()

        def check(boundary, *, rebuild=False):
            self.bound(boundary)
            stats = index.sync(self.p, rebuild=rebuild)
            expected = [s for n, s in active.items() if n < boundary and s]
            with index._open(self.p) as db:
                actual = [r[0] for r in db.execute("SELECT body FROM messages ORDER BY pos")]
            self.assertEqual(actual, expected)
            self.assertEqual(stats["indexed"], len(expected))
            latest = index.search(self.p, "可见", "antigravity", limit=2)["results"]
            self.assertEqual([r["excerpt"] for r in latest], expected[-2:][::-1])

        for i in range(100):
            end = max(active, default=-1) + 1
            number = rng.randrange(end + 1) if rng.randrange(4) == 0 else end + rng.randrange(3)
            body = f"可见正文 {i}"
            visible = rng.randrange(5) != 0
            data = line(number, body, visible=visible)
            if i % 7 == 0:
                cut = rng.randrange(1, len(data))
                self.append(data[:cut])
                check(end)
                data = data[cut:]
            self.append(data)
            active = {n: s for n, s in active.items() if n < number}
            active[number] = body if visible else ""
            check(number + 1)
            if i % 5 == 0:
                check(rng.randrange(number + 1))
            if i % 11 == 0:
                check(number + 1, rebuild=True)
