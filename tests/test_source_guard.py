"""Synthetic transcript changes and client envelopes. Never load a real profile."""
import json
import os
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ai_bridge.adapters import antigravity, codex
from ai_bridge.index import expand, search, sync
from ai_bridge.scope import Project


STAMP = "2026-12-13T00:00:05Z"


def row(data):
    return json.dumps(data).encode() + b"\n"


def user(text):
    return dict(type="response_item", timestamp=STAMP, payload={
        "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]})


def ag_user(text):
    return dict(type="USER_INPUT", source="USER_EXPLICIT", status="DONE",
                content=text, created_at=STAMP)


def header(cwd="/test"):
    return row(dict(type="session_meta", payload=dict(id="x", cwd=cwd)))


class SourceGuardTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.home = root / "user"
        self.cx = self.home / ".codex/sessions/rollout-x.jsonl"
        self.cx.parent.mkdir(parents=True)
        self.logs = self.home / ".gemini/antigravity/brain/y/.system_generated/logs"
        self.logs.mkdir(parents=True)
        self.short = self.logs / "transcript.jsonl"
        self.full = self.logs / "transcript_full.jsonl"
        self.project = Project("test", root / "index", {"wsl": self.home},
                               frozenset({"/test"}), frozenset(), (), "policy")

    def test_preferred_transcript_changed_while_fallback_unchanged(self):
        p = replace(self.project, selected=frozenset({"antigravity@wsl:y"}))
        self.short.write_bytes(row(ag_user("obsolete")))
        sync(p)
        self.full.write_bytes(row(ag_user("updated")))
        with patch.object(antigravity, "discover", side_effect=AssertionError()):
            self.assertEqual(search(p, "obsolete")["stale_matches"], 1)
            self.assertFalse(search(p, "updated", "antigravity")["results"])
        sync(p)
        self.assertEqual(search(p, "updated", "antigravity")["results"][0]["excerpt"], "updated")

    def test_missing_ag_metadata_does_not_clear_index(self):
        self.full.write_bytes(row(ag_user("message")))
        state = self.home / ".gemini/antigravity/conversation_summaries.db"
        with closing(sqlite3.connect(state)) as db, db:
            db.execute("CREATE TABLE conversation_summaries "
                       "(conversation_id,workspace_uris,parent_conversation_id)")
            db.execute("INSERT INTO conversation_summaries VALUES ('y',?,NULL)", ('["/test"]',))
        sync(self.project)
        offline = state.with_suffix(".offline")
        state.rename(offline)
        self.assertFalse(search(self.project, "message")["results"])
        with self.assertRaises(ValueError):
            sync(self.project)
        offline.rename(state)
        self.assertEqual(sync(self.project)["unchanged"], 1)

    def test_mtime_preserving_overwrite_and_workspace_change(self):
        self.cx.write_bytes(header() + row(user("old value")))
        sync(self.project)
        info = self.cx.stat()
        self.cx.write_bytes(header() + row(user("new value")))
        os.utime(self.cx, ns=(info.st_atime_ns, info.st_mtime_ns))
        if info.st_ctime_ns == self.cx.stat().st_ctime_ns:
            self.skipTest("filesystem has no independent change time")
        self.assertFalse(search(self.project, "old value")["results"])
        self.assertEqual(sync(self.project)["replaced"], 1)
        self.cx.write_bytes(header("/else") + row(user("new value")))
        os.utime(self.cx, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertFalse(search(self.project, "new value")["results"])
        self.assertEqual(sync(self.project)["removed"], 1)

    def test_codex_workspace_switch_between_discovery_and_import(self):
        self.cx.write_bytes(header() + row(user("ok")))
        approved = list(self.project.sources())
        self.cx.write_bytes(header("/else") + row(user("outside")))
        with patch.object(Project, "sources", return_value=iter(approved)):
            with self.assertRaises(ValueError):
                sync(self.project)
        sync(self.project)
        self.assertFalse(search(self.project, "outside")["results"])

    def test_live_append_retries_once_and_rolls_back_if_unstable(self):
        self.cx.write_bytes(header() + row(user("before")))
        parse = codex.parse
        attempts = 0

        def grow(record):
            nonlocal attempts
            if record.get("type") == "session_meta":
                attempts += 1
                if attempts != 2:
                    with self.cx.open("ab") as f:
                        f.write(row(user("during" + str(attempts))))
            return parse(record)

        with patch.object(codex, "parse", side_effect=grow):
            stable = sync(self.project)
            self.assertEqual((attempts, stable["indexed"], stable["added"]), (2, 2, 2))
            self.assertTrue(search(self.project, "during1")["results"])
            with self.assertRaisesRegex(ValueError, "仍在写入"):
                sync(self.project, rebuild=True)
            self.assertEqual(attempts, 4)
            self.assertFalse(search(self.project, "during1")["results"])
        # The two writes on unstable attempts were not committed. A normal
        # incremental sync must import each exactly once after the writer stops.
        recovered = sync(self.project)
        self.assertEqual((recovered["indexed"], recovered["added"]), (4, 2))

    def test_codex_incompatible_header_appended(self):
        self.cx.write_bytes(header() + row(user("ok")))
        sync(self.project)
        with self.cx.open("ab") as fd:
            fd.write(header("/else") + row(user("outside")))
        with self.assertRaises(ValueError):
            sync(self.project)
        self.assertFalse(search(self.project, "outside")["results"])
        self.assertFalse(search(self.project, "ok")["results"])

    def test_legacy_rollback_discards_the_prefix_until_a_new_user_request(self):
        def rollback(n):
            return row(dict(type="event_msg", payload=dict(type="thread_rolled_back", num_turns=n)))

        def reply(text):
            return row(dict(type="response_item", timestamp=STAMP, payload={
                "type": "message", "role": "assistant", "phase": "final_answer",
                "content": [{"type": "output_text", "text": text}]}))

        self.cx.write_bytes(header() + row(user("withdrawn " + "甲" * 300)) + reply("old answer") + rollback(0))
        p = self.project
        hit, = search(p, "withdrawn", refresh=True)["results"]
        with self.cx.open("ab") as fd:
            fd.write(rollback(1))
        self.assertFalse(search(p, "withdrawn")["results"])
        stats = sync(p)
        self.assertEqual((stats["indexed"], stats["legacy_rollbacks"], stats["workspace_conflicts"]), (0, 1, 0))
        self.assertEqual(sync(p)["bytes_considered"], 0)
        with self.assertRaises(ValueError):
            expand(p, hit["expand_ref"])
        with self.cx.open("ab") as fd:
            fd.write(reply("late answer"))
        self.assertFalse(search(p, "late answer", "codex", refresh=True)["results"])
        safe = row(user("new request")) + reply("new answer")
        with self.cx.open("ab") as fd:
            fd.write(safe)
        stats = sync(p)
        self.assertEqual((stats["indexed"], stats["added"], stats["bytes_considered"]), (2, 2, len(safe)))
        for rebuild in (False, True):
            self.assertEqual(sync(p, rebuild=rebuild)["indexed"], 2)
            seen = search(p, "new", "codex")
            self.assertIn("撤回", seen["notice"])
            self.assertEqual({r["excerpt"] for r in seen["results"]}, {"new request", "new answer"})
            self.assertFalse(search(p, "withdrawn")["results"])
        with self.cx.open("ab") as fd:
            fd.write(rollback(2) + row(user("subsequent")))
        self.assertEqual(sync(p)["indexed"], 1)
        self.assertFalse(search(p, "new request")["results"])

    def test_append_between_refresh_and_lookup_retries_once_except_for_cached(self):
        self.cx.write_bytes(header() + row(user("sample one")))
        attempts = 0

        def sync_then_append(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            report = sync(*args, **kwargs)
            if attempts == 1:
                with self.cx.open("ab") as log:
                    log.write(row(user("sample two")))
            return report

        with patch("ai_bridge.index.sync", side_effect=sync_then_append):
            result = search(self.project, "sample", "codex", refresh=True)
            self.assertEqual(attempts, 2)
            self.assertEqual({h["excerpt"] for h in result["results"]}, {"sample one", "sample two"})
            self.assertEqual(result["stale_matches"], 0)
            with self.cx.open("ab") as log:
                log.write(row(user("sample three")))
            cached = search(self.project, "sample", "codex")
            self.assertEqual((cached["results"], cached["stale_matches"]), ([], 1))
            self.assertEqual(attempts, 2)

    def test_refresh_retry_honors_revocation_and_stops_for_continuous_writes(self):
        for moved in (True, False):
            self.cx.write_bytes(header() + row(user("stable")))
            def change(*args, **kwargs):
                report = sync(*args, **kwargs)
                if moved:
                    self.cx.write_bytes(header("/elsewhere") + row(user("stable foreign")))
                else:
                    with self.cx.open("ab") as log:
                        log.write(row(user("stable more")))
                return report

            with patch("ai_bridge.index.sync", side_effect=change) as refresh:
                result = search(self.project, "stable", "codex", refresh=True)
                self.assertEqual(refresh.call_count, 2)
                self.assertEqual(result["results"], [])
                self.assertEqual(result["stale_matches"], int(not moved))
                self.assertNotIn("foreign", str(result))

    def test_normalization_cannot_reveal_hidden_markers_in_visible_messages(self):
        p = replace(self.project, selected=frozenset({"antigravity@wsl:y"}))
        self.cx.write_bytes(header() + row(user("visible codex")) +
                            row(user("<app-\x00context>internal codex")))
        self.full.write_bytes(row(ag_user("visible desktop")) +
                              row(ag_user("<tool_\u202eresult>internal desktop")))
        stats = sync(p)
        self.assertEqual((stats["indexed"], stats["filtered"]), (2, 2))
        self.assertFalse(search(p, "internal")["results"])
        for provider in ("antigravity", "codex"):
            only, = search(p, "visible", provider)["results"]
            self.assertIn("visible", only["excerpt"])
        with closing(sqlite3.connect(p.directory / "index.sqlite3")) as db:
            self.assertFalse(db.execute("SELECT 1 FROM messages WHERE body LIKE '%internal%'").fetchall())

    def test_client_envelopes_not_part_of_user_text(self):
        for body in ("<send_user_message_question_reply>[private]</send_user_message_question_reply>",
                     "# Response annotations:\n<response-annotations>private</response-annotations>",
                     "<app-context>private</app-context>", "<user_instructions>private</user_instructions>",
                     "<subagent_notification>private</subagent_notification>"):
            with self.subTest(body=body):
                self.assertIsNone(codex.parse(user(body)))
                self.assertIsNone(antigravity.parse(ag_user("<USER_REQUEST>" + body + "</USER_REQUEST>")))
        body = "# Response annotations:\n<response-annotations>private</response-annotations>\n## My request:\nvisible"
        self.assertEqual(codex.parse(user(body)).body, "visible")
        self.assertEqual(antigravity.parse(ag_user("<USER_REQUEST>visible</USER_REQUEST>"
                                                 "<ADDITIONAL_METADATA>private</ADDITIONAL_METADATA>")).body,
                         "visible")
