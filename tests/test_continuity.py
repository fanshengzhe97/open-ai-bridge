"""Backfill and local recovery using disposable desktop stores only."""
from pathlib import Path
import json
import os
import unittest
from unittest.mock import patch
import uuid

from ai_bridge import binding, scope, turns
from tests import test_bridge, test_handoff


def questions(result):
    return [t["request"]["text"] for t in result["turns"]]


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        self.f = test_bridge.PairTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.config = self.f.base / "config/sample.local.toml"

    def pair(self):
        return binding.Pair(scope.named(self.config.parent, self.config))

    def local(self, actor, count=1, *, before=False):
        opts = ["--before-compact"] if before else []
        return self.f.cli("recover", "local", "--turns", str(count), *opts, actor=actor)

    def test_live_bind_excludes_even_a_completed_plan_and_queues_explicit_history_first(self):
        f = self.f
        f.ag("question", "one")
        f.ag("reply", "a1")
        f.ag("question", "aborted")
        f.ag("ERROR_MESSAGE")
        f.ag("question", "two")
        f.ag("reply", "a2")
        f.ag("question", "please connect")
        f.ag("reply", "plan printed before the tool")
        f.ag("reply", tool_calls=[dict(name="run_command")])
        with patch.dict(os.environ, ANTIGRAVITY_CONVERSATION_ID=f.aid):
            r = f.cli("bind", "--no-history", "--backfill", "2")
        self.assertEqual(r["backfilled"], 2)
        self.assertFalse(r["history_including_future"])
        f.cli("bind", "--no-history", actor=f.c)
        f.ag("reply", "bind result")
        f.ag("question", "three")
        f.ag("reply", "a3")
        before = f.state.read_bytes()
        self.assertEqual(questions(f.pull("--replay", "--turns", "3")), ["one", "two", "three"])
        self.assertEqual(f.state.read_bytes(), before)
        self.assertNotIn(b"please connect", before)
        self.assertNotIn(b'"one"', before)
        first = f.pull()
        self.assertEqual(questions(first), ["one", "two", "three"])
        self.assertNotIn("earlier_ref", first)
        self.assertTrue(first["turns"][0]["backfilled"])
        self.assertEqual(f.cli("bind", "--backfill", "3", actor=f.a)["backfilled"], 2)
        self.assertEqual(questions(f.pull("--turns", "3")), [])
        self.assertEqual(f.pull()["status"], "empty")
        self.assertEqual(f.cli("search", "two")["results"], [])

    def test_terminal_freezes_the_exact_latest_turn_including_multi_answer_pagination(self):
        f = self.f
        f.ag("question", "recent")
        for i in range(26):
            f.ag("reply", str(i))
        f.link("--backfill", "1")
        f.ag("reply", "later unapproved")
        f.ag("question", "after")
        f.ag("reply", "future")
        replay = f.pull("--replay", "--turns", "2")
        self.assertEqual(replay["omitted_earlier"], 3)
        self.assertEqual([a["text"] for a in replay["turns"][0]["answers"]], ["24", "25"])
        rows = f.pull()["turns"]
        self.assertTrue(all(t["backfilled"] for t in rows[:-1]))
        seen = [a["text"] for t in rows for a in t["answers"]]
        self.assertEqual(seen, [*map(str, range(26)), "future"])
        self.assertEqual(f.pull()["status"], "empty")
        self.assertNotIn("later unapproved", str(self.local(f.a, 3)))

    def test_codex_backfill_across_pages_and_discarded_tail(self):
        f = self.f
        f.page()
        f.turn("eligible", "answer")
        f.turn("incomplete", "pending", finish=False)
        f.page()
        f.turn("next", "result")
        f.cx("event_msg", type="task_started", turn_id="t")
        f.message("user", "please connect")
        with patch.dict(os.environ, CODEX_THREAD_ID=f.sid):
            self.assertEqual(f.cli("bind", "--backfill", "2")["backfilled"], 2)
        f.cli("bind", "--no-history", actor=f.a)
        self.assertEqual(questions(f.pull(actor=f.a)), ["eligible", "next"])
        f.page(truncate=2)
        self.assertTrue(f.pull(actor=f.a)["superseded"])
        with self.assertRaises(ValueError):
            self.local(f.c)

    def test_codex_untagged_followups_stay_with_their_original_task(self):
        f = self.f
        f.cx("event_msg", type="task_started", turn_id="t")
        f.message("user", "private request", tid="")
        f.message("user", "same private task", tid="")
        f.link()
        f.message("assistant", "private answer", "final_answer", tid="")
        f.cx("event_msg", type="task_complete", turn_id="t")
        self.assertEqual(f.pull(actor=f.a)["status"], "empty")
        f.cli("bind", "--restart", "--backfill", "1", actor=f.c)
        self.assertEqual(questions(f.pull(actor=f.a)), ["private request\nsame private task"])

    def test_open_antigravity_tool_round_is_not_pinned_but_visible_stage_is_recoverable(self):
        f = self.f
        f.ag("question", "unfinished")
        f.ag("reply", "plan")
        f.ag("reply", tool_calls=[dict(name="run_command")])
        f.link("--backfill", "1")
        self.assertEqual(questions(f.pull()), ["old ag"])
        f.ag("question", "in progress")
        f.ag("reply", "plan")
        f.ag("reply", tool_calls=[dict(name="run_command")])
        before = self.local(f.a)
        self.assertEqual(questions(before), ["in progress"])
        self.assertTrue(before["turns"][0]["progress"])
        self.assertEqual(before["turns"][0]["answers"], [{"text": "plan"}])
        f.ag("reply", "finished")
        after = self.local(f.a)
        self.assertEqual(questions(after), ["in progress"])
        self.assertNotIn("progress", after["turns"][0])

    def test_rewind_of_frozen_question_does_not_substitute_older_or_rewritten_text(self):
        f = self.f
        f.ag("question", "second")
        f.ag("reply", "result")
        f.ag("question", "third")
        f.ag("reply", "after")
        f.link("--backfill", "2")
        self.assertEqual(questions(f.pull()), ["second", "third"])
        saved = f.state.read_bytes()
        f.apath.write_bytes(f.apath.read_bytes().replace(b"result", b"edited"))
        self.assertTrue(f.pull()["superseded"])
        with self.assertRaisesRegex(ValueError, "回填"):
            f.pull("--replay")
        self.assertEqual(f.state.read_bytes(), saved)
        f.cli("bind", "--restart", actor=f.a)
        self.assertEqual(f.pull()["status"], "empty")

    def test_no_completed_records_no_grant_and_invalid_sizes(self):
        f = self.f
        f.antigravity()
        f.apath.touch()
        with self.assertRaisesRegex(ValueError, "落盘"):
            f.cli("bind", "--backfill", "1", actor=f.a)
        f.ag("question", "unanswered")
        self.assertEqual(f.cli("bind", "--backfill", "3", actor=f.a)["backfilled"], 0)
        self.assertEqual(f.cli("bind", "--backfill", "0", actor=f.c)["backfilled"], 0)
        self.assertEqual(f.pull(actor=f.a)["status"], "empty")
        f.ag("reply", "not included")
        self.assertEqual(f.pull()["status"], "empty")
        for n in (-1, 21, True):
            with self.assertRaises(ValueError):
                self.pair().change(binding.actor(f.a), [], backfill=n)
        with self.assertRaises(ValueError):
            self.pair().change(binding.actor(f.a), [], include=True, backfill=1)

    def test_local_originals_across_compactions_exclude_pending_and_leave_progress_intact(self):
        f = self.f
        f.link()
        f.turn("A", "actual first")
        f.cx("compacted", message="summary not shared")
        f.page()
        f.turn("B", "actual second")
        f.cx("event_msg", type="context_compacted")
        f.turn("C", "actual third")
        f.turn("pending", "not yet final", finish=False)
        before = f.state.read_bytes()
        result = self.local(f.c, 3, before=True)
        self.assertEqual(result["scope"], "binding")
        self.assertEqual(questions(result), ["A", "B"])
        self.assertNotIn("summary", str(result))
        self.assertEqual(questions(self.local(f.c, 3)), ["A", "B", "C"])
        self.assertEqual(f.state.read_bytes(), before)
        self.assertEqual(questions(f.pull(actor=f.a)), ["A", "B", "C"])
        f.ag("CHECKPOINT")
        self.assertEqual(self.local(f.a, before=True)["status"], "no_compaction")

    def test_local_does_not_cross_an_unapproved_gate(self):
        f = self.f
        f.cx("compacted", message="excluded summary")
        f.turn("new boundary", "not allowed")
        f.link()
        with self.assertRaises(ValueError):
            turns.read(self.pair().verified("codex"), [], None)
        self.assertEqual(self.local(f.c, before=True)["status"], "no_compaction")
        self.assertEqual(questions(self.local(f.c)), [])
        f.cli("bind", "--restart", "--backfill", "2", actor=f.c)
        self.assertEqual(questions(self.local(f.c, before=True)), ["old codex"])

    def test_read_only_recovery_keeps_latest_work_when_older_turns_are_large(self):
        f = self.f
        f.link()
        for label in ("older", "bind socket", "second", "latest"):
            f.turn(label, label + "文" * 3000)
        before = f.state.read_bytes()
        for row, actor in ((self.local(f.c, 3), f.c),
                           (f.cli("recover", "peer", "--turns", "3", actor=f.a), f.a)):
            self.assertEqual(questions(row), ["bind socket", "second", "latest"])
            self.assertTrue(row["earlier"])
            excerpts = [i for t in row["turns"] for i in [t["request"], *t["answers"]]]
            self.assertLessEqual(sum(len(i["text"].encode()) for i in excerpts), 24576)
            ref = row["turns"][-1]["answers"][0]["expand_ref"]
            self.assertTrue(f.cli("expand", ref, actor=actor)["text"].startswith("latest"))
        self.assertEqual(f.state.read_bytes(), before)

    def test_local_whole_history_and_expansion_never_grant_peer_access(self):
        f = self.f
        f.turn("full", "old" * 10000)
        original = self.config.read_text()
        self.config.write_text(original.replace("include = []", f'include = ["{f.c}"]'))
        f.link()
        row = self.local(f.c)
        self.assertEqual(row["scope"], "history")
        ref = row["turns"][0]["answers"][0]["expand_ref"]
        self.assertTrue(f.cli("expand", ref, actor=f.c)["next_ref"])
        self.assertEqual(f.pull(actor=f.a)["status"], "empty")
        for bad in (ref, ref.replace("bl", "b", 1)):
            with self.assertRaises(ValueError):
                f.cli("expand", bad, actor=f.a)
        self.config.write_text(original)
        with self.assertRaises(ValueError):
            f.cli("expand", ref, actor=f.c)

    def test_local_refs_and_frozen_history_are_revoked_on_restart(self):
        f = self.f
        f.ag("question", "long")
        f.ag("reply", "a" * 27000)
        f.link("--backfill", "1")
        local = self.local(f.a)["turns"][0]["answers"][0]["expand_ref"]
        peer = f.pull()["turns"][0]["answers"][0]["expand_ref"]
        self.assertNotEqual(local, peer)
        for ref, who in ((local, f.a), (peer, f.c)):
            chunks = []
            while ref:
                page = f.cli("expand", ref, actor=who)
                chunks.append(page["text"])
                ref = page.get("next_ref")
            self.assertEqual("".join(chunks), "a" * 27000)
        pair = self.pair()
        receipts = {"requests", "checked"}
        pair.state.update({key: {"codex": "old"} for key in receipts})
        pair.save()
        f.cli("bind", "--restart", actor=f.a)
        self.assertFalse(receipts.intersection(self.pair().state))
        for ref, who in ((local, f.a), (peer, f.c)):
            with self.assertRaises(ValueError):
                f.cli("expand", ref, actor=who)

    def test_control_turns_are_not_work_or_shared_requests(self):
        f = self.f
        f.link()
        f.turn("[接续] Run tests", "done")
        for command in ("[同步]", "【接续】", "[同步] 最近3轮",
                        "【恢复】 本端", "[恢复] 对端", "[独立] private"):
            reply = "sync receipt" if command in ("[同步]", "【接续】") else "control result"
            f.turn(command, reply)
            f.ag("question", command)
            f.ag("reply", reply)
        self.assertEqual(questions(self.local(f.c, 10)), ["[接续] Run tests"])
        self.assertEqual(questions(f.cli("recover", "peer", actor=f.c)), [])
        self.assertEqual(questions(f.pull(actor=f.a)), ["[接续] Run tests"])
        self.assertEqual(f.pull()["status"], "empty")
        f.turn("bind --backfill 1", "binding result")
        f.cli("bind", "--restart", "--backfill", "1", actor=f.c)
        self.assertEqual(questions(f.pull(actor=f.a)), ["[接续] Run tests"])

    def test_explicit_hook_and_cli_share_one_backfill_cursor(self):
        h = test_handoff.HandoffTests()
        self.addCleanup(h.doCleanups)
        h.setUp()
        f = h.f
        f.ag("question", "previous")
        f.ag("reply", "response")
        f.link("--backfill", "2")
        first = str(h.chat(h.codex["prompt"]))
        for word in ("old ag", "previous"):
            self.assertIn(word, first)
        self.assertNotIn("old ag", str(h.invoke(h.codex | dict(turn_id=str(uuid.uuid4())))))
        self.assertEqual(questions(f.pull("--replay", "--turns", "3")), ["old ag", "previous"])
        self.assertEqual(f.pull()["status"], "empty")

    def test_bad_pin_metadata_and_request_cache_are_rejected(self):
        f = self.f
        f.link("--backfill", "1")
        raw = f.state.read_bytes()
        state = json.loads(raw)
        state["ends"]["codex"]["backfill"] *= 2
        f.state.write_text(json.dumps(state))
        with self.assertRaises(ValueError):
            self.pair()
        for field in ("requests", "checked", "offers"):
            f.state.write_text(json.dumps(json.loads(raw) | {field: []}))
            with self.assertRaises(ValueError):
                self.pair()

    def test_no_project_can_bind_without_history_or_directory_and_stays_separate(self):
        f = self.f
        for args in (("--root", str(f.home)), ("--include", f.a)):
            with self.assertRaises(ValueError):
                f.cli("project", "add", "general", "--no-project", *args, "--apply")
        f.cli("project", "add", "general", "--no-project", "--apply")
        with patch.object(Path, "cwd", return_value=f.home):
            for actor in (f.a, f.c):
                result = f.cli("-p", "general", "bind", "--future-only", actor=actor)
                self.assertFalse(result["history_including_future"])
            self.assertFalse(f.pull()["turns"])
            f.ag("question", "No project work")
            f.ag("reply", "private pair")
            self.assertIn("private pair", str(f.pull()))
            self.assertEqual(f.cli("-p", "general", "project", "plan")["sources"], {"codex": 0, "antigravity": 0})
            with self.assertRaises(ValueError):
                f.cli("-p", "sample", "bind", actor=f.a)
