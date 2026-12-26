"""Desktop lifecycle events must neither lose nor invent an answer owner."""
from dataclasses import replace
import json
import shutil
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import index, scope
from ai_bridge.adapters import antigravity, current, step_order
from scripts import handoff
from tests import test_bridge, test_wait_receipts
from tests.test_automatic import decoded


def notice(level="LOW"):
    background = ("All your background tasks have been stopped due to server restart. "
                  "Interrupted subagents are being resumed automatically and may report back on their own. "
                  "Please resume your work and restart tasks as needed.")
    all_stopped = ("All your subagents and background tasks have been stopped due to server restart. "
                   "If you want a subagent to continue working, it needs to be revived by sending it a new message. "
                   "If resuming work, please check on status and restart as needed.")
    return ("The following is a <SYSTEM_MESSAGE> not actually sent by the user. It is provided by the system "
            "as important information to pay attention to.\n\n<SYSTEM_MESSAGE>\n"
            f"[Message] timestamp={test_bridge.STAMP} sender=system "
            f"priority=MESSAGE_PRIORITY_{level} content=[Notice] "
            + (all_stopped if level == "LOW" else background) + "\n</SYSTEM_MESSAGE>")


class RestartTests(TestCase):
    def setUp(self):
        self.f = test_bridge.PairTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        for actor in (self.f.a, self.f.c):
            self.f.cli("bind", "--backfill", "0", actor=actor)

    def job(self):
        job = test_wait_receipts.WaitReceipts()
        job.f = self.f
        job.worker = job.add_child()
        return job

    def test_in_progress_question_survives_in_sync_history_search_and_export(self):
        f = self.f
        f.ag("question", "【同步】看看最新评审")
        f.ag("question", "[AI-BRIDGE-RECALL] forbidden", source="SYSTEM_SDK")
        f.ag("SYSTEM_MESSAGE", notice())
        self.assertEqual(f.pull()["status"], "pending")
        self.assertFalse(f.cli("search", "--peer", "reviewed", actor=f.c)["results"])
        f.ag("reply", "reviewed")
        row, = f.pull()["turns"]
        self.assertEqual(row["request"]["text"], "【同步】看看最新评审")
        self.assertEqual(row["answers"], [{"text": "reviewed"}])
        self.assertEqual(f.pull()["status"], "empty")
        self.assertEqual(f.cli("recover", "peer", actor=f.c)["turns"][-1]["answers"], row["answers"])
        hit, = f.cli("search", "--peer", "reviewed", actor=f.c)["results"]
        self.assertEqual(hit["context"][0]["excerpt"], row["request"]["text"])
        exported = str(f.cli("export", "--peer", actor=f.c, commit=False))
        self.assertIn("reviewed", exported)
        self.assertNotIn("forbidden", exported)
        self.assertNotIn("restart", exported)

    def test_lifecycle_message_is_not_a_new_question_or_a_return(self):
        f = self.f
        for level in ("NORMAL", "LOW"):
            f.ag("question", "finished")
            f.ag("reply", "done")
            self.assertEqual(f.pull()["status"], "ok")
            f.ag("SYSTEM_MESSAGE", notice(level))
            f.ag("reply", "unsolicited")
            self.assertEqual(f.pull()["status"], "empty")
            self.assertNotIn("unsolicited", str(f.cli("recover", "peer", actor=f.c)))

    def test_separate_reference_does_not_reopen_the_last_question(self):
        f = self.f
        f.ag("question", "answered")
        f.ag("reply", "complete")
        f.pull()
        cursor = json.loads(f.state.read_bytes())["read"]
        f.ag("SYSTEM_MESSAGE", notice())
        body = "独立报告" * 530 + "末尾"
        f.ag("reply", body)
        result = f.pull()
        self.assertEqual((result["status"], result["turns"]), ("empty", []))
        self.assertEqual(cursor, json.loads(f.state.read_bytes())["read"])
        output, _ = handoff.payload("codex", result)
        wire = decoded(output)
        self.assertEqual(wire["from"], "antigravity")
        self.assertNotIn("独立报告", str(wire))
        info = wire["after_restart"]
        self.assertEqual((info["count"], info["attribution"]), (1, "unassigned"))
        ref, = info["latest"]
        before = f.state.read_bytes()
        for actor in (f.c, f.a):
            first = f.cli("expand", ref, actor=actor)
            self.assertEqual(first["attribution"], "unassigned")
            self.assertNotIn("request", first)
            second = f.cli("expand", first["next_ref"], actor=actor)
            third = f.cli("expand", second["next_ref"], actor=actor)
            self.assertEqual(first["text"] + second["text"] + third["text"], body)
            self.assertTrue(f.cli("expand", ref, "--tail", actor=actor)["text"].endswith("末尾"))
        self.assertEqual(before, f.state.read_bytes())
        self.assertNotIn("after_restart", f.pull())
        f.ag("question", "fresh")
        self.assertNotIn("after_restart", f.pull())
        f.ag("reply", "received")
        new = f.pull()
        self.assertNotIn("after_restart", new)
        self.assertEqual([t["request"]["text"] for t in new["turns"]], ["fresh"])
        self.assertNotIn("独立报告", str(f.cli("recover", "peer", actor=f.c)))

    def test_restart_hint_is_bounded_deduplicated_and_revocable(self):
        f = self.f
        f.ag("question", "prior")
        f.ag("reply", "done")
        f.ag("SYSTEM_MESSAGE", notice("NORMAL"))
        for n in range(5):
            f.ag("reply", f"detached{n}")
        first = f.pull()
        self.assertNotIn("detached", str(first))
        self.assertEqual(first["after_restart"]["count"], 5)
        refs = first["after_restart"]["latest"]
        self.assertEqual(len(refs), 3)
        parts = f.cli("expand", "--batch", *refs, actor=f.c)["parts"]
        self.assertEqual([r["text"] for r in parts], [f"detached{n}" for n in range(2, 5)])
        f.ag("reply", "detached5")
        later = f.pull()["after_restart"]
        self.assertEqual(later["count"], 1)
        newref, = later["latest"]
        self.assertEqual(f.cli("expand", newref, actor=f.c)["text"], "detached5")
        f.apath.write_bytes(f.apath.read_bytes().replace(b"detached5", b"replaced5"))
        with self.assertRaises(ValueError):
            f.cli("expand", newref, actor=f.c)
        f.cli("bind", "--no-history", actor=f.a)
        with self.assertRaises(ValueError):
            f.cli("expand", refs[0], actor=f.c)
        f.cli("bind", "--history", actor=f.a)
        with self.assertRaises(ValueError):
            f.cli("expand", refs[0], actor=f.c)

    def test_restart_reference_never_crosses_privacy_or_delivery_boundaries(self):
        f = self.f
        for request in ("【独立】private", "#tb", "【同步】最近五轮", "#tb 补读全部"):
            f.ag("question", request)
            f.ag("reply", "sync receipt" if request == "#tb" else "private")
            f.ag("SYSTEM_MESSAGE", notice())
            f.ag("reply", "private")
        for kind in ("external", "cancel"):
            f.ag("question", "ok")
            f.ag("reply", "ok")
            f.ag("SYSTEM_MESSAGE", notice())
            if kind == "external":
                f.ag("SYSTEM_MESSAGE", test_bridge.AG_DELIVERY)
            else:
                f.ag("reply", "", status="CANCELED")
            f.ag("reply", "private")
        result = f.pull()
        self.assertNotIn("after_restart", result)
        self.assertNotIn("private", str(result))
        f.cli("bind", "--no-history", actor=f.a)
        f.ag("question", "new")
        f.ag("reply", "done")
        f.ag("SYSTEM_MESSAGE", notice())
        f.ag("reply", "private")
        result = f.pull()
        self.assertNotIn("after_restart", result)
        self.assertNotIn("private", str(result))

    def test_restart_before_a_zero_backfill_binding_does_not_generate_a_hint(self):
        f = self.f
        f.ag("SYSTEM_MESSAGE", notice())
        f.ag("reply", "after an older question")
        self.assertNotIn("after_restart", f.pull())

    def test_old_desktop_cache_refreshes_without_invalidating_codex(self):
        f = self.f
        f.ag("question", "queued question")
        f.ag("SYSTEM_MESSAGE", notice())
        f.ag("reply", "recoverable result")
        before = f.state.read_bytes()
        with patch.object(step_order, "_FORMAT", "ag1"), patch.object(antigravity, "restart_notice", return_value=None):
            self.assertFalse(f.cli("search", "--peer", "recoverable result", actor=f.c)["results"])
            self.assertTrue(f.cli("search", "--peer", "old codex", actor=f.a)["results"])
        hit, = f.cli("search", "--peer", "recoverable result", actor=f.c)["results"]
        self.assertEqual(hit["context"][0]["excerpt"], "queued question")
        self.assertTrue(f.cli("search", "--peer", "--cached", "old codex", actor=f.a)["results"])
        self.assertEqual(before, f.state.read_bytes())

    def test_real_delivery_stays_external_across_a_restart_and_cached_index(self):
        f = self.f
        for raw in (test_bridge.AG_DELIVERY, notice() + "more", notice().replace("LOW", "HIGH"),
                    notice().replace("stopped", "altered")):
            f.ag("question", "pending")
            f.ag("SYSTEM_MESSAGE", raw)
            f.cli("search", "--peer", "sideload", actor=f.c)
            f.ag("SYSTEM_MESSAGE", notice("NORMAL"))
            f.ag("reply", "sideload")
            f.ag("question", "new question")
            f.ag("reply", "visible")
            self.assertNotIn("sideload", str(f.pull()))
            self.assertNotIn("sideload", str(f.cli("recover", "peer", actor=f.c)))
            self.assertFalse(f.cli("search", "--peer", "sideload", actor=f.c)["results"])

    def test_late_callback_crosses_exact_notice_only(self):
        f = self.f
        src = current.resolve(f.home, "antigravity", f.aid)
        event = dict(initialNumSteps=3, rootConversationId=f.aid)
        common = dict(status="DONE", created_at=test_bridge.STAMP)
        q = dict(common, step_index=1, type="USER_INPUT", source="USER_EXPLICIT", content="#tb")
        r = dict(common, step_index=2, type="SYSTEM_MESSAGE", source="SYSTEM", content=notice())
        def check(change):
            tail = "".join(json.dumps(row) + "\n" for row in (q, r | change))
            return handoff._late_input(replace(src, step_count=3), event, tail.encode(), [0, 0, 0])
        self.assertEqual(check({}), q)
        self.assertEqual(check({"content": notice("NORMAL").replace("\n", "\r\n")}), q)
        for change in (dict(content=test_bridge.AG_DELIVERY), dict(status="ERROR"),
                       dict(content=notice() + "extra"), dict(source="SYSTEM_SDK"),
                       dict(error=True), dict(truncated_fields=["content"]), dict(tool_calls=[{}])):
            self.assertIsNone(check(change), change)

    def test_interrupted_child_resumes_only_with_a_verified_return(self):
        f, job = self.f, self.job()
        job.start("launch question")
        f.ag("SYSTEM_MESSAGE", notice("NORMAL"))
        job.receipt("other question")
        job.wake(job.worker, "resumed worker")
        rows = f.pull()["turns"]
        self.assertEqual(rows[-1]["request"]["text"], "launch question")
        self.assertEqual(rows[-1]["answers"], [{"text": "resumed worker"}])

    def test_stopped_children_cannot_answer_a_new_request(self):
        f, job = self.f, self.job()
        job.start("launch question")
        f.ag("SYSTEM_MESSAGE", notice())
        job.receipt("other question")
        job.wake(job.worker, "late result")
        self.assertNotIn("late result", str(f.pull()))
        self.assertNotIn("late result", str(f.cli("recover", "peer", actor=f.c)))

    def test_windows_history_can_pair_a_late_reply_without_selecting_a_windows_caller(self):
        f, job = self.f, self.job()
        job.start("original job")
        job.receipt("different question")
        job.wake(job.worker, "unique final")
        win = f.home / "windows"
        shutil.copytree(f.home / ".gemini", win / ".gemini")
        ids = frozenset({f.a.replace("@wsl:", "@windows:")})
        p = replace(scope.Project.load(f.base / "config/sample.local.toml"), homes={"windows": win},
                    roots=frozenset(), selected=ids, verified_sessions=ids)
        hit, = index.search(p, "unique final", around=1, refresh=True)["results"]
        self.assertEqual([c["excerpt"] for c in hit["context"] if c["relative_turn"] == 0],
                         ["original job", "waiting"])
        with self.assertRaises(ValueError):
            current.resolve(win, "antigravity", f.aid)

    def test_preserve_chinese_inline_commands_without_joining_invalid_spans(self):
        raw = "口令是 `【同步】` 或 `补读`，`a\\b` 后面接 `#tb`，取 `提升 ≥ 5%`。"
        rendered = handoff._markup(raw)
        self.assertEqual(rendered, raw.replace("`a\\b`", r"\u0060a\b\u0060"))
        paired = handoff._encode({"first": "`unmatched", "second": "`【同步】`"})
        self.assertIn("`【同步】`", paired)
        self.assertNotIn("`unmatched", paired)
        for value in (raw, "```代码```", "`a\nb`", "`<open>`", "``", "`" + "a"*121 + "`"):
            self.assertEqual(json.loads(handoff._encode({"msg": value}))["msg"], value)
            if value != raw:
                self.assertNotIn("`", handoff._markup(value))
