"""Export just the selected chat under its current whole-history grant."""
import json
import os
import subprocess
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import cli, index, scope
from ai_bridge.adapters import current
from tests import test_bookmarks, test_bridge


class ExportTests(TestCase):
    def setUp(self):
        self.f = test_bridge.PairTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()

    def bind(self, *args):
        for actor in (self.f.a, self.f.c):
            self.f.cli("bind", *args, actor=actor)

    def export(self, *args, actor=None):
        return self.f.cli("export", "--peer", *args, actor=actor or self.f.c, commit=False)

    def test_independent_question_and_answer_follow_the_selected_history_route(self):
        f = self.f
        self.bind("--backfill", "0")
        f.turn("【独立】cx-hypothesis", "cx-alternate")
        f.turn("cx-ordinary", "cx-confirmed")
        for question, answer in (("[独立] ag-hypothesis", "ag-alternate"), ("ag-ordinary", "ag-confirmed")):
            f.ag("question", question)
            f.ag("reply", answer)
        for provider, receiver, tag in ((f.a, f.c, "ag"), (f.c, f.a, "cx")):
            with self.subTest(provider=tag):
                synced = f.pull(actor=receiver)
                saved = f.state.read_bytes()
                self.assertIn(tag + "-confirmed", str(synced))
                raw = [r["text"] for r in self.export(actor=receiver)]
                for term in (tag + "-hypothesis", tag + "-alternate"):
                    self.assertNotIn(term, str(synced))
                    for mode, actor in (("peer", receiver), ("local", provider)):
                        self.assertNotIn(term, str(f.cli("recover", mode, actor=actor)))
                    for route in (("--session", provider), ("--project", "sample"), ("--all",)):
                        self.assertFalse(f.cli("search", term, *route)["results"])
                    self.assertTrue(any(term in text for text in raw))
                    self.assertEqual(len(f.cli("search", term, actor=receiver)["results"]), 1)
                    hit, = f.cli("search", term, "--peer", actor=receiver)["results"]
                    self.assertTrue(hit.get("sync_excluded"))
                kept, = f.cli("search", tag + "-confirmed", "--peer", actor=receiver)["results"]
                self.assertNotIn("sync_excluded", kept)
                self.assertEqual(saved, f.state.read_bytes())

    def test_independent_is_not_a_whole_history_grant(self):
        f = self.f
        self.bind("--future-only")
        f.turn("【独立】private-case", "private-result")
        for command in (("export", "--peer"), ("search", "private-result", "--peer")):
            with self.assertRaisesRegex(ValueError, "整段历史"):
                f.cli(*command, actor=f.a)
        self.assertNotIn("private-result", str(f.cli("recover", "peer", actor=f.a)))

    def run_cli(self, *args, code=0):
        result = subprocess.run([test_bridge.BIN, "--as", self.f.c, *args], cwd=self.f.work,
                                encoding="utf-8", capture_output=True, timeout=15)
        self.assertEqual(result.returncode, code, result.stderr)
        if code:
            self.assertEqual(result.stdout, "")
        return result.stdout

    def test_jsonl_has_full_visible_text_positions_and_no_side_effects_on_binding(self):
        f = self.f
        self.bind()
        start = f.apath.stat().st_size
        question = "请核对\n下一行\u2028再一行\u2029新段落\u0085末行"
        f.ag("question", f"<USER_REQUEST>{question}</USER_REQUEST>private metadata")
        f.ag("reply", "tool payload", tool_calls=[{"name": "example"}])
        f.ag("SYSTEM_MESSAGE", "system text")
        f.ag("reply", "[AI-BRIDGE-RECALL] injected")
        body = "回答🙂" * 1800
        f.ag("reply", body + " password=canary")
        f.ag("reply", body + " password=canary")
        before = f.state.read_bytes(), f.apath.read_bytes(), f.cpath.read_bytes()
        data = self.run_cli("export", "--peer")
        self.assertTrue(data.endswith("\n"))
        rows = [json.loads(line) for line in data.splitlines()]
        self.assertEqual([r["text"] for r in rows],
                         ["old ag", "old ag reply", question] + [body + " password=[REDACTED]"] * 2)
        self.assertEqual(rows[2], dict(source=f.a, page=1, offset=start, role="user",
                                       at="2026-01-02T03:04:05.000000+00:00", text=question))
        self.assertEqual(rows[-1]["role"], "assistant")
        self.assertLess(rows[-2]["offset"], rows[-1]["offset"])
        self.assertEqual(before, (f.state.read_bytes(), f.apath.read_bytes(), f.cpath.read_bytes()))
        self.assertFalse(list(f.base.rglob("*.jsonl")))
        self.assertEqual(self.run_cli("export", "--peer", "--since", "2030-01-01"), "")

    def test_external_delivery_separates_replay_search_and_incremental_export(self):
        f = self.f
        self.bind()
        f.ag("question", "real question")
        f.ag("reply", "real answer")
        before = self.export()
        f.ag("SYSTEM_MESSAGE", test_bridge.AG_DELIVERY)
        self.assertEqual(self.export(), before)
        f.ag("reply", "agent receipt")
        self.assertFalse(f.cli("search", "--peer", "receipt", actor=f.c)["results"])
        f.ag("question", "hook", source="SYSTEM_SDK")
        f.ag("reply", "another receipt")
        self.assertEqual(self.export(), before)
        f.ag("question", "human again")
        f.ag("reply", "recovered")
        self.assertEqual([r["text"] for r in self.export()[len(before):]], ["human again", "recovered"])
        self.assertEqual([a["text"] for t in f.pull()["turns"] for a in t["answers"]],
                         ["old ag reply", "real answer", "recovered"])
        self.assertNotIn("receipt", str(f.cli("recover", "peer", "--turns", "5", actor=f.c)))

    def test_external_boundary_follows_publication_and_rewind(self):
        f = self.f
        self.bind()
        f.ag("SYSTEM_MESSAGE", test_bridge.AG_DELIVERY)
        f.ag("reply", "external reply")
        f.ag("question", "not yet visible")
        f.ag("reply", "visible later")
        for limit, last in [(2, "old ag reply"), (3, "old ag reply"), (4, "old ag reply"),
                            (6, "visible later"), (4, "old ag reply")]:
            test_bridge.sql(f.adb, "UPDATE conversation_summaries SET step_count=?", (limit,))
            rows = self.export()
            self.assertEqual(rows[-1]["text"], last)
            self.assertNotIn("external reply", str(rows))
        f.ag("SYSTEM_MESSAGE", "ordinary update", step=2)
        f.ag("reply", "valid continuation")
        self.assertEqual(self.export()[-1]["text"], "valid continuation")

    def test_growth_after_external_message_keeps_earlier_reference_valid(self):
        f = self.f
        self.bind()
        f.ag("question", "original")
        f.ag("reply", "earlier " + "context " * 180)
        f.ag("SYSTEM_MESSAGE", test_bridge.AG_DELIVERY)
        ref = f.cli("search", "--peer", "earlier", actor=f.c)["results"][0]["expand_ref"]
        f.ag("reply", "must stay outside")
        self.assertIn("earlier", str(f.cli("expand", ref, actor=f.c)))
        self.assertNotIn("must stay outside", str(self.export()))

    def test_closed_pipe_exits_quietly_without_acknowledging_delivery(self):
        self.bind()
        f = self.f
        before = f.state.read_bytes()
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as sink:
            proc = subprocess.run([test_bridge.BIN, "--as", f.c, "export", "--peer"], cwd=f.work,
                                  stdout=sink, stderr=subprocess.PIPE, timeout=15)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.stderr, b"")
        self.assertEqual(before, f.state.read_bytes())

    def test_pages_obey_cutoffs_and_numeric_order_even_after_reindex(self):
        f = self.f
        self.bind()
        first = f.cpath
        f.turn("discarded", "withdrawn")
        f.page(truncate=6)
        expected = ["old codex", "old codex reply"]
        for number in range(2, 12):
            if number > 2:
                f.page()
            f.turn(f"q{number}", "same answer")
            expected.extend([f"q{number}", "same answer"])
        rows = self.export(actor=f.a)
        self.assertEqual([r["text"] for r in rows], expected)
        self.assertEqual([r["page"] for r in rows], [n for n in range(1, 12) for _ in range(2)])
        self.assertEqual({r["source"] for r in rows}, {f.c})
        first.write_bytes(first.read_bytes().replace(b"old codex reply", b"new codex reply"))
        expected[1] = "new codex reply"
        self.assertEqual([r["text"] for r in self.export(actor=f.a)], expected)

    def test_ag_rewind_and_summary_boundary_override_cached_messages(self):
        f = self.f
        self.bind()
        f.ag("question", "keep")
        f.ag("reply", "superseded")
        self.assertEqual(self.export()[-1]["text"], "superseded")
        f.ag("CHECKPOINT", step=3)
        f.ag("reply", "replacement")
        self.assertEqual([r["text"] for r in self.export()][2:], ["keep", "replacement"])
        test_bridge.sql(f.adb, "UPDATE conversation_summaries SET step_count=4")
        self.assertEqual(self.export()[-1]["text"], "keep")
        test_bridge.sql(f.adb, "UPDATE conversation_summaries SET step_count=5")
        self.assertEqual(self.export()[-1]["text"], "replacement")

    def test_half_open_utc_range_excludes_unknown_times_only_when_bounded(self):
        self.bind()
        self.f.ag("question", "unknown", created_at=None)
        self.f.ag("reply", "start", created_at="2026-02-01T08:00:00+08:00")
        self.f.ag("reply", "end", created_at="2026-02-01T00:00:00.000001Z")
        self.assertEqual(self.export()[2]["at"], "")
        until = ("--until", "2026-02-01T08:00:00.000001+08:00")
        self.assertEqual([r["text"] for r in self.export(*until)], ["old ag", "old ag reply", "start"])
        row, = self.export("--since", "2026-02-01", *until)
        self.assertEqual(row["text"], "start")
        self.assertEqual(self.export("--since", "2026-02-02"), [])

    def test_bad_scope_or_dates_never_refresh_or_print(self):
        self.bind()
        with patch.object(index, "sync", side_effect=AssertionError):
            for opts in (("--since", "invalid"), ("--until", "2026-01-01T01:00:00"),
                         ("--since", "2026-02-01", "--until", "2026-01-31"),
                         ("--since", "2026-02-01", "--until", "2026-02-01")):
                with self.subTest(opts=opts), self.assertRaises(ValueError):
                    self.export(*opts)
            with self.assertRaises(ValueError):
                self.f.cli("export", "--peer")
        self.run_cli("export", code=2)
        self.run_cli("export", "--peer", "--cached", code=2)
        self.run_cli("-c", self.f.base / "config/sample.local.toml", "export", "--peer", code=2)
        self.assertFalse((self.f.state.parent / "index.sqlite3").exists())

    def test_binding_grant_can_be_revoked_without_leaking_cached_rows(self):
        f = self.f
        self.bind("--future-only")
        with self.assertRaises(ValueError):
            self.export()
        f.cli("bind", "--history", actor=f.a)
        self.assertTrue(self.export())
        f.cli("bind", "--no-history", actor=f.a)
        self.run_cli("export", "--peer", code=2)
        f.cli("bind", "--remove", "antigravity", actor=f.c)
        self.run_cli("export", "--peer", code=2)

    def link_ag(self):
        cmd = ("project", "migrate", "--link", self.f.a)
        self.f.cli(*cmd, "--plan", self.f.cli(*cmd)["plan"], "--apply")

    def test_independent_link_still_needs_a_live_pair(self):
        f = self.f
        self.link_ag()
        self.bind("--future-only")
        self.assertTrue(self.export())
        with self.assertRaises(ValueError):
            self.export(actor=f.a)
        f.cli("bind", "--remove", "antigravity", actor=f.c)
        self.assertTrue(f.cli("search", "old ag")["results"])
        with self.assertRaises(ValueError):
            self.export()

    def test_only_peer_is_refreshed_and_streaming_stops_at_a_broken_pipe(self):
        f = self.f
        self.link_ag()
        f.antigravity()
        f.ag("question", "new question")
        f.ag("reply", "new reply")
        self.bind()
        self.assertTrue(f.cli("search", "old ag")["results"])
        with patch.object(index, "_import_thread", wraps=index._import_thread) as load:
            self.assertEqual([r["text"] for r in self.export()], ["new question", "new reply"])
        self.assertEqual([scope.key(c.args[2]) for c in load.call_args_list], [f.a])
        args = f.parser.parse_args(["--as", f.c, "export", "--peer"])
        with patch.object(index, "visible_text", wraps=index.visible_text) as check:
            with self.assertRaises(BrokenPipeError):
                cli._run(args, lambda row: (_ for _ in ()).throw(BrokenPipeError()))
            self.assertEqual(check.call_count, 1)

    def test_stale_routes_and_withheld_threads_fail_before_the_first_row(self):
        f = self.f
        self.bind()
        refresh = index.sync

        def move(*args, **kwargs):
            refresh(*args, **kwargs)
            test_bridge.sql(f.adb, "UPDATE conversation_summaries SET workspace_uris=?", (json.dumps([str(f.work)]),))

        args = f.parser.parse_args(["--as", f.c, "export", "--peer"])
        out = []
        with patch.object(index, "sync", side_effect=move), self.assertRaises(ValueError):
            cli._run(args, out.append)
        self.assertEqual(out, [])
        test_bridge.sql(f.adb, "UPDATE conversation_summaries SET workspace_uris='[]'")
        test_bridge.append(f.apath, {"step_index": "ambiguous"})
        self.run_cli("export", "--peer", code=2)
        f.cx("turn_context", cwd="/unrelated")
        with self.assertRaises(ValueError):
            self.export(actor=f.a)

    def test_later_page_mutation_after_refresh_withholds_earlier_pages_too(self):
        f = self.f
        self.bind()
        f.page()
        f.turn("new question", "last page")
        refresh = index.sync

        def change(*args, **kwargs):
            refresh(*args, **kwargs)
            f.turn("another", "concurrent write")

        args = f.parser.parse_args(["--as", f.a, "export", "--peer"])
        out = []
        with patch.object(index, "sync", side_effect=change), self.assertRaises(ValueError):
            cli._run(args, out.append)
        self.assertEqual(out, [])

    def test_single_message_grant_cannot_be_exported_as_a_chat(self):
        b = test_bookmarks.BookmarkTests()
        self.addCleanup(b.doCleanups)
        b.setUp()
        p = b.grant(b.refs()[0])
        self.assertTrue(index.search(p, "proof", refresh=True)["results"])
        peer = current.resolve(b.home, "antigravity", "mix")
        with patch.object(index, "sync", side_effect=AssertionError):
            for source in (peer, None):
                with self.assertRaises(ValueError):
                    list(index.export(p, source))

    def test_named_source_only_accepts_exact_independently_authorized_id(self):
        f = self.f
        self.bind()
        for name in (f.a, f.aid, "", "antigravity@windows:" + f.aid, f.c, "codex@wsl:../id"):
            self.run_cli("export", "--source", name, code=2)
        self.run_cli("export", "--source", f.a, "--peer", code=2)
        self.assertTrue(self.export())
        f.cli("bind", "--remove", "antigravity", actor=f.c)
        cmd = ("project", "migrate", "--link", f.a)
        f.cli(*cmd, "--plan", f.cli(*cmd)["plan"], "--apply")
        lines = self.run_cli("export", "--source", f.a, "--since", "2026-01-01")
        self.assertEqual([json.loads(line)["text"] for line in lines.splitlines()], ["old ag", "old ag reply"])
        self.run_cli("export", "--source", f.c, code=2)
        self.run_cli("export", "--peer", code=2)
        f.cli("project", "unlink", f.a, "--apply")
        self.run_cli("export", "--source", f.a, code=2)

    def test_large_chat_message_survives_index_refresh_and_export(self):
        f = self.f
        self.bind()
        body = "文" * 90000 + " END-OF-LONG-ANSWER"
        f.ag("question", "long answer")
        f.ag("reply", body)
        self.assertEqual(self.export()[-1]["text"], body)
        self.assertTrue(f.cli("search", "--peer", "END-OF-LONG-ANSWER", actor=f.c)["results"])
        self.assertEqual(self.export()[-1]["text"], body)
