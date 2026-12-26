"""Synthetic WSL paginated rollouts. No native client files are consulted."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from unittest.mock import patch
from tempfile import TemporaryDirectory
from unittest import TestCase

from ai_bridge.index import search, sync
from ai_bridge import compatibility
from ai_bridge.scope import Project


def uid(n):
    return f"019b0000-0000-7000-8000-{n:012x}"


def line(row):
    return json.dumps(row, ensure_ascii=False).encode() + b"\n"


def message(n, text):
    return line({"type": "response_item", "timestamp": f"2026-01-01T00:00:{n:02d}Z",
                 "payload": {"type": "message", "role": "user",
                             "content": [{"type": "input_text", "text": "记录" + text}]}})


class PageTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        home = root / "home"
        self.sessions = home / ".codex/sessions/2026/01/01"
        self.sessions.mkdir(parents=True)
        config = root / "project.toml"
        config.write_text(f"""version = 1
project = "pages"
state_dir = "{root}/state"
roots = ["/work/test"]
[homes]
wsl = "{home}"
""")
        self.project = Project.load(config)
        self.set_pages()
        self.state = home / ".codex/state_5.sqlite"
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("""CREATE TABLE threads(id TEXT, rollout_path TEXT, cwd TEXT,
                thread_source TEXT, agent_path TEXT, history_mode TEXT, creator_user_id TEXT,
                creator_account_id TEXT)""")
            db.execute("INSERT INTO threads VALUES (?,?,?, 'user',NULL,'paginated','owner','owner')",
                       (uid(1), str(self.path(3)), "/work/test"))

    def path(self, n):
        return self.sessions / f"rollout-{uid(n)}.jsonl"

    def test_upgraded_state_does_not_leave_an_old_page_head_in_service(self):
        home = self.project.homes["wsl"]
        before = sync(self.project)
        self.assertTrue(before["indexed"])
        next_db = self.state.with_name("state_6.sqlite")
        next_db.touch()
        self.assertEqual(compatibility.inspect(home, "codex")["status"], "newer_state")
        for call in [lambda: sync(self.project), lambda: search(self.project, "记录", "codex")]:
            with self.assertRaisesRegex(ValueError, "状态库"):
                call()
        next_db.unlink()
        self.assertEqual(before["indexed"], sync(self.project)["indexed"])

    def test_layout_change_and_in_memory_parser_are_separate_checks(self):
        home = self.project.homes["wsl"]
        self.assertEqual(compatibility.inspect(home, "codex")["status"], "changed")
        tested = compatibility.probe(self.project, "codex")
        self.assertEqual(tested["status"], "ok")
        self.assertFalse(self.project.directory.exists())
        self.assertEqual(tested["visible"], sync(self.project)["indexed"])
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("UPDATE threads SET history_mode='unknown-private-value'")
        report = compatibility.inspect(home, "codex")
        self.assertEqual(report, {"status":"unknown_history_mode"})
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("ALTER TABLE threads RENAME COLUMN creator_user_id TO other")
        self.assertEqual(compatibility.inspect(home, "codex"),
                         {"status": "incompatible", "missing_fields": ["creator_user_id"]})

    def page(self, n, text, base=None, suffix=b"", **changes):
        meta = dict(id=uid(1), session_id=uid(1), cwd="/work/test", history_mode="paginated",
                    source="vscode", thread_source="user", creator_user_id="owner",
                    creator_account_id="owner")
        if base:
            meta["history_base"] = base
        meta.update(changes)
        prefix = line({"type": "session_meta", "payload": meta}) + message(n, text)
        self.path(n).write_bytes(prefix + suffix)
        previous = base["end_ordinal_exclusive"] if base else 0
        return dict(thread_id=uid(n), end_byte_offset=len(prefix),
                    end_ordinal_exclusive=previous + prefix.count(b"\n"))

    def point_to(self, n):
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("UPDATE threads SET rollout_path=?", (str(self.path(n)),))

    def check_active(self, *texts):
        self.assertEqual(sync(self.project)["indexed"], len(texts))
        source = "codex@wsl:" + uid(1)
        for text in texts:
            hits = search(self.project, text)["results"]
            self.assertEqual([(r["source"], r["excerpt"]) for r in hits], [(source, "记录" + text)])

    def check_hidden(self, query):
        try:
            rows = search(self.project, query)["results"]
        except ValueError:
            return
        self.assertFalse(any(query in r["excerpt"] for r in rows), rows)

    def check_rejected(self, query="记录"):
        self.check_hidden(query)
        try:
            sync(self.project)
        except ValueError:
            pass
        self.check_hidden(query)

    def test_conflicting_turn_hides_every_active_page_but_not_discarded_suffix(self):
        self.assertEqual(sync(self.project)["indexed"], 3)
        foreign = line({"type": "turn_context", "payload": {"cwd": "/work/elsewhere"}})
        # This portion of an older page was deliberately dropped by the client.
        with self.path(1).open("ab") as log:
            log.write(foreign)
        self.assertEqual(sync(self.project)["indexed"], 3)
        old_tip = self.path(3).read_bytes()
        with self.path(3).open("ab") as log:
            log.write(foreign + message(5, "新目录"))
        self.check_hidden("记录")
        self.assertEqual(sync(self.project)["indexed"], 0)
        self.assertEqual(sync(self.project)["bytes_considered"], 0)
        self.check_hidden("记录")
        self.assertEqual(sync(self.project, rebuild=True)["indexed"], 0)
        self.path(3).write_bytes(old_tip)
        self.assertEqual(sync(self.project)["indexed"], 3)

    def test_legacy_rollback_inside_active_chain_withholds_ambiguous_history(self):
        marker = line({"type": "event_msg", "payload": {"type": "thread_rolled_back", "num_turns": 1}})
        with self.path(1).open("ab") as f:
            f.write(marker)
        self.assertEqual(sync(self.project)["indexed"], 3)
        with self.path(3).open("ab") as f:
            f.write(marker)
        stats = sync(self.project)
        self.assertEqual((stats["indexed"], stats["legacy_rollbacks"], stats["workspace_conflicts"]), (0, 1, 0))
        held = search(self.project, "记录", "codex")
        self.assertFalse(held["results"])
        self.assertIn("撤回", held["notice"])
        self.assertEqual(sync(self.project)["bytes_considered"], 0)
        self.point_to(4)
        self.check_active("第一页", "旁支")
        self.assertNotIn("notice", search(self.project, "记录", "codex"))

    def test_prior_page_changes_owner_between_discovery_and_import(self):
        approved = list(self.project.sources())
        self.assertEqual(len(approved), 1)
        first = self.path(1)
        first.write_bytes(first.read_bytes().replace(b'"owner"', b'"other"'))
        with patch.object(Project, "sources", return_value=iter(approved)):
            with self.assertRaisesRegex(ValueError, "归属"):
                sync(self.project)
        self.check_hidden("记录")

    def test_append_and_roll_over_with_trimmed_suffixes(self):
        self.check_active("第一页", "第二页", "第三页")
        self.check_hidden("已撤回")
        self.check_hidden("旁支")
        with self.path(3).open("ab") as log:
            log.write(message(5, "同页追加"))
        self.check_active("第一页", "第二页", "第三页", "同页追加")
        self.page(6, "新末页", self.tip)
        self.point_to(6)
        self.check_hidden("同页追加")
        self.check_active("第一页", "第二页", "第三页", "新末页")

    def test_switch_to_sibling_without_touching_rollouts(self):
        self.check_active("第一页", "第二页", "第三页")
        self.point_to(4)
        for revoked in ("第二页", "第三页"):
            self.check_hidden(revoked)
        self.check_active("第一页", "旁支")

    def test_account_changed_only_in_state(self):
        self.check_active("第一页", "第二页", "第三页")
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("UPDATE threads SET creator_account_id='other'")
        self.check_rejected()

    def test_ancestor_rewrite_then_truncation(self):
        self.check_active("第一页", "第二页", "第三页")
        path = self.path(2)
        mtime = path.stat().st_mtime_ns + 1_000_000_000
        path.write_bytes(path.read_bytes().replace("第二页".encode(), "替换页".encode()))
        os.utime(path, ns=(mtime, mtime))
        self.check_hidden("第二页")
        self.check_active("第一页", "替换页", "第三页")
        path.write_bytes(path.read_bytes()[:self.middle["end_byte_offset"] - 1])
        self.check_rejected()

    def test_timestamp_ties_are_ordered_by_page_not_last_import(self):
        for n in (2, 3):
            path = self.path(n)
            path.write_bytes(path.read_bytes().replace(f"00:00:0{n}Z".encode(), b"00:00:01Z"))
        def check_order():
            self.assertEqual([r["page"] for r in search(self.project, "记录")["results"]], [3, 2, 1])
        sync(self.project)
        check_order()
        with self.path(1).open("ab") as f:
            f.write(message(11, "未提交"))
        self.assertEqual(sync(self.project)["added"], 0)
        check_order()
        path = self.path(1)
        path.write_bytes(path.read_bytes().replace("第一页".encode(), "替换页".encode()))
        self.assertEqual(sync(self.project)["added"], 1)
        check_order()
        self.assertFalse(search(self.project, "未提交")["results"])

    def test_invalid_active_chain(self):
        for change in (dict(thread_id=uid(99)), dict(thread_id=uid(3)),
                       dict(end_byte_offset=10**9),
                       dict(end_byte_offset=self.middle["end_byte_offset"] - 1),
                       dict(end_ordinal_exclusive=99)):
            with self.subTest(change=change):
                self.page(3, "第三页", self.middle | change)
                self.check_rejected()
        for change in (dict(creator_account_id="other"), dict(creator_user_id="other"),
                       dict(parent_thread_id=uid(99)), dict(thread_source="subagent")):
            with self.subTest(change=change):
                self.page(3, "第三页", self.middle, **change)
                self.check_rejected()

    def test_broken_headers_never_expose_the_discarded_tails(self):
        for missing in ("thread_source", "session_id", "history_mode"):
            with self.subTest(missing=missing):
                for n in (1, 2, 3, 4):
                    path = self.path(n)
                    raw, rest = path.read_bytes().split(b"\n", 1)
                    row = json.loads(raw)
                    row["payload"].pop(missing, None)
                    path.write_bytes(line(row) + rest)
                self.check_rejected("已撤回")
                self.set_pages()

    def set_pages(self):
        self.first = self.page(1, "第一页", suffix=message(58, "已撤回甲"))
        self.middle = self.page(2, "第二页", self.first, suffix=message(59, "已撤回乙"))
        self.tip = self.page(3, "第三页", self.middle)
        self.page(4, "旁支", self.first)

    def test_windows_device_prefix_case_and_drive_mapping(self):
        from dataclasses import replace
        from ai_bridge.adapters import pages
        self.assertTrue(pages.same_path(Path("/mnt/c/Work/foo"), r"\\?\C:\work\foo", "windows"))
        self.assertFalse(pages.same_path(Path("/mnt/c/Work/foo"), r"\\?\D:\work\foo", "windows"))
        self.assertNotEqual(pages.workspace("/Root", "wsl"), pages.workspace("/root", "wsl"))
        self.project = replace(self.project, homes={"windows": self.project.homes["wsl"]},
                               roots=frozenset({"/mnt/c/work/test"}))
        self.page(1, "旧版", cwd=r"\\?\C:\work\Test")
        self.point_to(1)
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("UPDATE threads SET cwd=?", ("c:/Work/test",))
        self.assertEqual(sync(self.project)["indexed"], 1)
        self.assertEqual(search(self.project, "旧版")["results"][0]["source"], "codex@windows:" + uid(1))

    def test_input_bounds_and_old_cache(self):
        self.check_active("第一页", "第二页", "第三页")
        unchanged = sync(self.project)
        self.assertEqual((unchanged["sources"], unchanged["files"], unchanged["bytes_considered"]),
                         (1, 3, 0))
        with closing(sqlite3.connect(self.project.directory / "index.sqlite3")) as db, db:
            db.execute("UPDATE meta SET policy=?", (self.project.policy,))
        with self.assertRaises(ValueError):
            search(self.project, "记录")
        self.assertEqual(sync(self.project)["added"], 3)

    def test_wal_only_switch_does_not_mutate_source(self):
        self.check_active("第一页", "第二页", "第三页")
        with closing(sqlite3.connect(self.state)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("UPDATE threads SET rollout_path=?", (str(self.path(4)),))
            db.commit()
            native = [self.state, *self.state.parent.glob("state_5.sqlite-*")]
            before = {f: (f.read_bytes(), f.stat().st_mtime_ns) for f in native}
            self.check_hidden("第三页")
            self.check_active("第一页", "旁支")
            self.assertEqual(before, {f: (f.read_bytes(), f.stat().st_mtime_ns) for f in native})

    def test_unrelated_project_does_not_open_native_db(self):
        from dataclasses import replace
        other = replace(self.project, roots=frozenset({"/other"}))
        with patch("ai_bridge.adapters.pages.metadata_copy", side_effect=AssertionError()):
            self.assertEqual(list(other.sources("codex")), [])

    def test_missing_state_does_not_erase_or_return_cached_history(self):
        self.check_active("第一页", "第二页", "第三页")
        offline = self.state.with_suffix(".offline")
        self.state.rename(offline)
        self.check_hidden("记录")
        with self.assertRaises(ValueError):
            sync(self.project)
        offline.rename(self.state)
        self.assertEqual(sync(self.project)["unchanged"], 3)

    def test_paginated_children_never_fall_back_to_single_file(self):
        from dataclasses import replace
        self.page(1, "子线程", parent_thread_id=uid(7), thread_source="subagent")
        self.point_to(1)
        self.assertEqual(sync(self.project)["indexed"], 0)
        explicit = replace(self.project, selected=frozenset({"codex@wsl:" + uid(1)}))
        with self.assertRaises(ValueError):
            sync(explicit)
