"""An active Codex chat must remain in scope when receiving peer data."""
import json
import os
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import binding, scope, turns
from ai_bridge.adapters import codex, snapshot
from tests import test_handoff


class RecipientTests(TestCase):
    def setUp(self):
        self.h = test_handoff.HandoffTests()
        self.addCleanup(self.h.doCleanups)
        self.h.setUp()
        f = self.f = self.h.f
        f.cli("bind", "--future-only", actor=f.c)
        f.cli("bind", actor=f.a)
        f.ag("question", "new work")
        f.ag("reply", "peer result")
        self.other = str(f.home / "other-workspace")

    def test_busy_retries_decode_a_large_unchanged_envelope_once_per_request(self):
        f = self.f
        marker = "large-only-in-fixture"
        f.cx("compacted", message=marker * 700)
        f.cx("event_msg", type="item_completed", item=marker * 700)
        f.cx("response_item", type="custom_tool_call_output", output=marker * 700)
        f.turn("visible", "remains visible")
        home = scope.home() / "config"
        pair = binding.Pair(scope.named(home, home / "sample.local.toml"))
        original = json.loads
        decoded = []

        def track(line, *args, **kwargs):
            data = original(line, *args, **kwargs)
            if isinstance(line, bytes) and marker.encode() in line:
                decoded.append(data["type"])
            return data

        with patch.object(json, "loads", track):
            for request in (1, 2):
                with snapshot.metadata_request():
                    src = pair.verified("codex", f.sid)
                    boundary = pair.codex_boundary
                    for _ in range(2):
                        f.cx("event_msg", type="token_count")
                        pair.verified("codex", f.sid)
                        self.assertEqual(pair.codex_boundary, boundary)
                    events, _ = turns.scan(src, pair.project, pair.ends["codex"]["start"])
                    self.assertIn("remains visible", [e.text for e in events])
                    self.assertNotIn(marker, repr(snapshot.header_cache()))
                self.assertIsNone(snapshot.header_cache())
                self.assertEqual(decoded, ["compacted", "event_msg", "response_item"] * request)

    def test_same_size_replacement_during_retry_revalidates_scope_and_rollback(self):
        f = self.f
        home = scope.home() / "config"
        pair = binding.Pair(scope.named(home, home / "sample.local.toml"))
        prefix = f.cpath.read_bytes()
        f.cx("event_msg", type="item_completed", item="x" * 20000)
        size = f.cpath.stat().st_size - len(prefix)
        before = self.h.state.read_bytes()
        with snapshot.metadata_request():
            pair.verified("codex", f.sid)
            mutations = (("turn_context", dict(cwd=self.other), "工作区"),
                         ("event_msg", dict(type="thread_rolled_back", num_turns=1), "起点"),
                         ("bad", {}, "日志记录"))
            for i, (kind, payload, error) in enumerate(mutations):
                with self.subTest(kind=kind):
                    record = json.dumps(dict(type=kind, payload=payload)).encode() if kind != "bad" else b"{"
                    f.cpath.write_bytes(prefix + record.ljust(size-1) + b"\n")
                    os.utime(f.cpath, (1000+i, 1000+i))
                    with self.assertRaisesRegex(ValueError, error):
                        pair.verified("codex", f.sid)
        self.assertEqual(self.h.state.read_bytes(), before)

    def test_workspace_change_blocks_receiving(self):
        f, h = self.f, self.h
        before = h.state.read_bytes()
        f.cx("turn_context", cwd=self.other)
        for prompt in ("[同步]", "[同步] 重读", "[同步] 最近1轮", "[恢复] 本端"):
            with self.subTest(prompt=prompt):
                self.assertEqual(h.invoke(h.cx_event(prompt)), {})
        compact = dict(hook_event_name="SessionStart", session_id=f.sid,
                       transcript_path=str(f.cpath), source="compact")
        self.assertEqual(h.invoke(compact, "codex-compact", extra_env={"AI_BRIDGE_MEMORY_PUSH": "1"}), {})
        self.assertEqual(h.state.read_bytes(), before)

    def test_intermediate_switch_across_pages_blocks_reads_before_any_output(self):
        f, h = self.f, self.h
        f.page()
        f.cx("turn_context", cwd=self.other)
        f.cx("turn_context", cwd=str(f.home))
        f.page()
        before = h.state.read_bytes()
        for command in (("resume",), ("resume", "--replay"), ("recover", "peer"), ("recover", "last"),
                        ("export", "--peer"), ("search", "result", "--peer")):
            with self.subTest(command=command), self.assertRaisesRegex(ValueError, "工作区"):
                f.cli(*command, actor=f.c)
        self.assertFalse((h.data / "index.sqlite3").exists())
        self.assertEqual(h.state.read_bytes(), before)

    def test_growing_unopened_page_is_read_including_a_late_workspace_switch(self):
        f = self.f
        f.page()
        directory = scope.home() / "config"
        pair = binding.Pair(scope.named(directory, directory / "sample.local.toml"))
        original, reads = turns._row, []

        def append_before_tail(fd, page, number, *args, **kwargs):
            if number == 0 and not reads:
                f.cx("event_msg", type="token_count")
            elif number == 0 and switch:
                f.cx("turn_context", cwd=self.other)
            reads.append(number)
            return original(fd, page, number, *args, **kwargs)

        with patch.object(turns, "_row", side_effect=append_before_tail), \
                patch.object(turns, "scan", wraps=turns.scan) as scan:
            switch = False
            pair.verified("codex", f.sid)
            self.assertIn(1, reads)
            self.assertEqual(scan.call_count, 1)
            switch = True
            with self.assertRaisesRegex(ValueError, "工作区"):
                pair.verified("codex", f.sid)

    def test_partial_recipient_record_does_not_consume_work(self):
        f, h = self.f, self.h
        before = h.state.read_bytes()
        with f.cpath.open("ab") as log:
            log.write(b'{"type":"turn_context","payload":')
        with self.assertRaisesRegex(ValueError, "本端日志"):
            f.pull()
        with self.assertRaisesRegex(ValueError, "本端日志"):
            f.cli("recover", "local", actor=f.c)
        self.assertEqual(h.state.read_bytes(), before)
        with f.cpath.open("ab") as log:
            log.write(json.dumps({"cwd": str(f.work)}).encode() + b'}\n')
        self.assertIn("peer result", str(f.pull()))

    def test_workspace_change_blocks_previous_search_and_sync_references(self):
        f = self.f
        f.ag("question", "review")
        f.ag("reply", "needle " + "C" * 18000)
        search = f.cli("search", "needle", "--peer", actor=f.c)["results"][0]
        synced = f.pull()["turns"][-1]["answers"][0]
        f.cx("turn_context", cwd=self.other)
        for item in (search, synced):
            with self.assertRaisesRegex(ValueError, "工作区"):
                f.cli("expand", item["expand_ref"], actor=f.c)

    def test_validations_reuse_only_the_current_request_and_file_generation(self):
        f, h = self.f, self.h
        f.cx("turn_context", cwd=str(f.work))
        f.turn("local task", "local result")
        start = json.loads(h.state.read_bytes())["ends"]["codex"]["start"]
        directory = scope.home() / "config"
        project = scope.named(directory, directory / "sample.local.toml")
        with (patch.object(turns, "scan", wraps=turns.scan) as scan,
              patch.object(codex, "parse", side_effect=AssertionError("extracted recipient text"))):
            self.assertTrue(f.cli("bind", actor=f.c)["unchanged"])
            scan.assert_not_called()
            self.assertTrue(f.cli("export", "--peer", actor=f.c, commit=False))
            self.assertEqual(scan.call_count, 1)
            self.assertTrue(scan.call_args.kwargs["routing_only"])
            self.assertEqual(scan.call_args.args[2], start)
            with snapshot.metadata_request():
                for _ in range(2):
                    binding.Pair(project).verified("codex", f.sid)
                self.assertEqual(scan.call_count, 2)
                f.cx("turn_context", cwd=self.other)
                with self.assertRaisesRegex(ValueError, "工作区"):
                    binding.Pair(project).verified("codex", f.sid)
                self.assertEqual(scan.call_count, 3)
