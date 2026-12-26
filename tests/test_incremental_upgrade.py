"""Only temporary, synthetic rollouts. Cover growth races and step-boundary reuse."""
from dataclasses import replace
import hashlib
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import cli, index
from ai_bridge.adapters import codex
from tests import test_bookmarks, test_expand, test_pages, test_source_guard, test_step_order
from tests.test_source_guard import header, row, user
from tests.test_step_order import line


def append(path, data):
    with path.open("ab") as stream:
        stream.write(data)


def lookup(project):
    hit, = index.search(project, "anchor", refresh=True)["results"]
    return hit["expand_ref"]


ANCHOR = "anchor " + "舊記錄🌆" * 210


class IncrementalTests(TestCase):
    def fixture(self, case):
        fixture = case()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        return fixture

    def legacy(self):
        fixture = self.fixture(test_source_guard.SourceGuardTests)
        fixture.cx.write_bytes(header() + row(user(ANCHOR)))
        return fixture.cx, fixture.project

    def desktop(self):
        f = self.fixture(test_step_order.StepOrderTests)
        f.log.write_bytes(line(0, ANCHOR))
        f.bound(1)
        return f

    def test_grown_source_refresh_is_one_thread_only_and_opt_in(self):
        path, project = self.legacy()
        other = path.with_name("rollout-z.jsonl")
        other.write_bytes(header().replace(b'"x"', b'"z"') + row(user("sibling")))
        ref = lookup(project)
        original = index.expand(project, ref)
        append(path, row(user("new message")))
        append(other, row(user("unrelated update")))
        with patch.object(index, "_import_thread", side_effect=AssertionError()):
            with self.assertRaises(ValueError):
                index.expand(project, ref)
            for direction in ("n", "p"):
                bad = ref.replace(".v", "." + direction)
                self.assertNotEqual(bad, ref)
                with self.assertRaises(ValueError):
                    index.expand(project, bad, refresh=True)
        with patch.object(index, "_import_thread", wraps=index._import_thread) as load:
            self.assertEqual(index.expand(project, ref, refresh=True), original)
            self.assertEqual(index.expand(project, ref, refresh=True), original)
            self.assertEqual(load.call_count, 1)
        self.assertEqual(index.expand(project, ref), original)
        self.assertTrue(index.search(project, "new message")["results"])
        self.assertFalse(index.search(project, "unrelated update")["results"])
        self.assertEqual(index.sync(project)["added"], 1)

    def test_cli_refresh_default_does_not_apply_to_cached(self):
        f = self.fixture(test_expand.ExpandTests)
        ref = f.ref()
        original = index.expand(f.p, ref)
        append(f.log, row(test_source_guard.ag_user("another message")))

        def command(*options):
            return cli._run(cli._parser().parse_args(["-c", str(f.cfg), "expand", *options, ref]))

        with patch.object(index, "_import_thread", side_effect=AssertionError()):
            with self.assertRaises(ValueError):
                command("--cached")
        self.assertEqual(command(), original)
        self.assertEqual(command("--cached"), original)

    def test_expansion_rejects_internal_rewrites_then_normal_sync_rebuilds(self):
        path, project = self.legacy()
        append(path, row(user("earlier")))
        ref = lookup(project)
        old = path.read_bytes()
        path.write_bytes(old.replace(b"earlier", b"changed") + row(user("new message")))
        with self.assertRaises(ValueError):
            index.expand(project, ref, refresh=True)
        self.assertFalse(index.search(project, "changed")["results"])
        stats = index.sync(project)
        self.assertEqual((stats["prefix_checks"], stats["prefix_mismatches"], stats["replaced"]),
                         (1, 1, 1))
        self.assertGreater(stats["prefix_check_ns"], 0)
        self.assertEqual(stats["bytes_verified"], len(old))
        self.assertTrue(index.search(project, "changed")["results"])

    def test_expansion_rejects_conflicting_rollbacks_and_incomplete_writes(self):
        path, project = self.legacy()
        original = path.read_bytes()
        for delta in (row({"type": "turn_context", "payload": {"cwd": "/else"}}),
                      row({"type": "event_msg", "payload": {"type": "thread_rolled_back"}}),
                      b"bad json\n", b'{"partial"'):
            with self.subTest(delta=delta):
                path.write_bytes(original)
                ref = lookup(project)
                append(path, delta)
                with self.assertRaises(ValueError):
                    index.expand(project, ref, refresh=True)
                self.assertFalse(index.search(project, "anchor")["results"])

    def test_expansion_never_follows_replaced_revoked_or_duplicate_logs(self):
        path, project = self.legacy()
        ref = lookup(project)
        append(path, row(user("append")))
        excluded = replace(project, excluded=frozenset({"codex@wsl:x"}))
        changed = replace(project, policy="other")
        for current in (excluded, changed):
            with self.assertRaises(ValueError):
                index.expand(current, ref, refresh=True)
        duplicate = path.with_name("rollout-copy.jsonl")
        duplicate.write_bytes(path.read_bytes())
        with self.assertRaises(ValueError):
            index.expand(project, ref, refresh=True)
        duplicate.replace(path)
        with self.assertRaises(ValueError):
            index.expand(project, ref, refresh=True)

    def test_expansion_aborts_if_source_keeps_growing(self):
        path, project = self.legacy()
        ref = lookup(project)
        append(path, row(user("first delta")))
        parse = codex.parse

        def change(record):
            append(path, row(user("second delta")))
            return parse(record)

        with patch.object(codex, "parse", side_effect=change) as read:
            with self.assertRaises(ValueError):
                index.expand(project, ref, refresh=True)
            self.assertEqual(read.call_count, 1)
        self.assertEqual(index.sync(project)["added"], 2)

    def test_retries_count_io_without_double_counting_results(self):
        path, project = self.legacy()
        index.sync(project)
        original = path.stat().st_size
        first, second = row(user("first delta")), row(user("second delta"))
        append(path, first)
        parse = codex.parse
        changed = False

        def grow(record):
            nonlocal changed
            if not changed:
                append(path, second)
                changed = True
            return parse(record)

        with patch.object(codex, "parse", side_effect=grow):
            stats = index.sync(project)
        self.assertEqual((stats["indexed"], stats["added"]), (3, 2))
        self.assertEqual((stats["growth_retries"], stats["prefix_checks"]), (1, 2))
        self.assertEqual(stats["bytes_verified"], original * 2)
        self.assertEqual(stats["bytes_considered"], len(first) * 2 + len(second))

    def test_expansion_rechecks_authority_before_commit(self):
        f = self.desktop()
        ref = lookup(f.p)
        f.append(line(1, "extra"))
        f.bound(2)
        load = index._import_thread

        def move(*args):
            load(*args)
            f.update("UPDATE conversation_summaries SET workspace_uris='[\"/other\"]'")

        with patch.object(index, "_import_thread", side_effect=move):
            with self.assertRaises(ValueError):
                index.expand(f.p, ref, refresh=True)
        self.assertFalse(index.search(f.p, "anchor")["results"])
        with index._open(f.p) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0], 1)

    def test_growing_tip_allows_earlier_page_only_in_same_active_chain(self):
        f = self.fixture(test_pages.PageTests)
        first = f.page(1, ANCHOR)
        middle = f.page(2, "middle", first)
        f.page(3, "tip", middle)
        f.page(4, "branch", first)
        ref = lookup(f.project)
        initial = index.expand(f.project, ref)
        append(f.path(3), test_pages.message(4, "new tip"))
        self.assertEqual(index.expand(f.project, ref, refresh=True), initial)
        append(f.path(3), test_pages.message(5, "abandoned"))
        f.point_to(4)
        with self.assertRaises(ValueError):
            index.expand(f.project, ref, refresh=True)

    def test_expansion_honors_desktop_rewinds_and_summary_rollback(self):
        f = self.desktop()
        ref = lookup(f.p)
        initial = index.expand(f.p, ref)
        f.append(line(1, "next step"))
        f.bound(2)
        self.assertEqual(index.expand(f.p, ref, refresh=True), initial)
        f.append(line(2, "later"))
        f.bound(1)
        with self.assertRaises(ValueError):
            index.expand(f.p, ref, refresh=True)
        f.append(line(0, "replacement"))
        f.bound(3)
        with self.assertRaises(ValueError):
            index.expand(f.p, ref, refresh=True)
        self.assertFalse(index.search(f.p, "anchor", refresh=True)["results"])

    def test_expansion_does_not_upgrade_a_bookmark_to_a_thread(self):
        f = self.fixture(test_bookmarks.BookmarkTests)
        p = f.grant(f.refs()[0])
        ref = index.search(p, "first", refresh=True)["results"][0]["expand_ref"]
        f.rows.append(test_bookmarks.step(11, f"append {f.alpha}"))
        f.write()
        f.update("UPDATE conversation_summaries SET step_count=12")
        with patch.object(index, "_import_thread", side_effect=AssertionError()):
            with self.assertRaises(ValueError):
                index.expand(p, ref, refresh=True)
        self.assertFalse(index.search(p, "append", refresh=True)["results"])
        self.assertTrue(index.search(p, "first")["results"])

    def test_metadata_only_update_reuses_fully_visible_history_without_log_reads(self):
        f = self.desktop()
        ref = lookup(f.p)
        original = index.expand(f.p, ref)
        for limit in (10, 8, 1):
            f.bound(limit)
            with patch.object(index, "_lines", side_effect=AssertionError()):
                stats = index.sync(f.p)
            self.assertEqual((stats["bytes_considered"], stats["bytes_verified"], stats["summary_reused"]),
                             (0, 0, 1))
            self.assertEqual(index.expand(f.p, ref), original)
        f.bound(0)
        self.assertEqual(index.sync(f.p)["indexed"], 0)
        with self.assertRaises(ValueError):
            index.expand(f.p, ref, refresh=True)

    def test_unpublished_steps_resume_from_last_admitted_byte(self):
        f = self.desktop()
        prefix = f.log.read_bytes()
        second = line(1, "second")
        third = line(2, "third")
        f.append(second + third)
        stats = index.sync(f.p)
        self.assertEqual((stats["indexed"], stats["paused_tails"]), (1, 1))
        with index._open(f.p) as db:
            cursor, guard = db.execute("SELECT cursor, guard FROM files").fetchone()
        self.assertEqual(cursor, len(prefix + second + third))
        self.assertTrue(guard.endswith(hashlib.sha256(prefix + second + third).hexdigest()
                                       + f":held:{len(prefix)}:2"))
        self.assertEqual(index.sync(f.p)["bytes_considered"], 0)
        for limit, delta in ((2, second + third), (3, third)):
            f.bound(limit)
            stats = index.sync(f.p)
            self.assertEqual((stats["indexed"], stats["added"], stats["replaced"]), (limit, 1, 0))
            self.assertEqual((stats["bytes_verified"], stats["bytes_considered"]), (0, len(delta)))
            self.assertEqual(stats["summary_resumed"], 1)
            self.assertEqual(stats["paused_tails"], int(limit < 3))
        self.assertTrue(index.search(f.p, "third")["results"])

    def test_unchanged_limit_appends_parse_only_new_steps(self):
        f = self.desktop()
        f.append(line(1, "queued one"))
        self.assertEqual(index.sync(f.p)["paused_tails"], 1)
        for n in range(2, 8):
            delta = line(n, f"queued {n}")
            old = f.log.stat().st_size
            f.append(delta)
            stats = index.sync(f.p)
            self.assertEqual((stats["bytes_considered"], stats["bytes_verified"]), (len(delta), old))
            self.assertEqual((stats["indexed"], stats["added"], stats["paused_tails"]), (1, 0, 1))
        f.bound(8)
        stats = index.sync(f.p)
        self.assertEqual((stats["indexed"], stats["added"], stats["summary_resumed"]), (8, 7, 1))
        self.assertEqual(stats["bytes_verified"], 0)

    def test_rewind_within_unpublished_suffix_drops_discarded_step(self):
        f = self.desktop()
        f.append(line(2, "abandoned"))
        self.assertEqual(index.sync(f.p)["paused_tails"], 1)
        f.append(line(1, "new"))
        stats = index.sync(f.p)
        self.assertEqual((stats["desktop_rewinds"], stats["indexed"]), (1, 1))
        f.bound(3)
        self.assertEqual(index.sync(f.p)["indexed"], 2)
        self.assertFalse(index.search(f.p, "abandoned")["results"])
        self.assertTrue(index.search(f.p, "new")["results"])

    def test_unknown_checkpoint_replays_instead_of_trusting_offset(self):
        f = self.desktop()
        f.append(line(1, "on hold"))
        index.sync(f.p)
        with index._open(f.p, write=True) as db:
            db.execute("UPDATE files SET guard=guard||':unknown'")
        f.bound(2)
        stats = index.sync(f.p)
        self.assertEqual((stats["summary_resumed"], stats["indexed"], stats["replaced"]), (0, 2, 1))
        self.assertEqual(stats["bytes_considered"], f.log.stat().st_size)

    def test_growth_and_release_never_hash_a_paused_tail_twice(self):
        f = self.desktop()
        f.append(line(1, "queued one"))
        index.sync(f.p)
        f.append(line(2, "new two"))
        f.bound(3)
        self.assertEqual(index.sync(f.p)["indexed"], 3)
        f.append(line(3, "new three"))
        f.bound(4)
        stats = index.sync(f.p)
        self.assertEqual((stats["prefix_mismatches"], stats["added"], stats["indexed"]), (0, 1, 4))

    def test_windows_mount_never_uses_local_metadata_shortcut(self):
        f = self.desktop()
        p = replace(f.p, homes={"windows": f.p.homes["wsl"]})
        index.sync(p)
        f.bound(2)
        stats = index.sync(p)
        self.assertEqual(stats["summary_reused"], 0)
        self.assertEqual(stats["bytes_considered"], f.log.stat().st_size)
        self.assertEqual(stats["indexed"], 1)

    def test_paused_suffix_cannot_hide_a_rewind_or_an_edit(self):
        f = self.desktop()
        f.append(line(1, "second"))
        f.bound(2)
        index.sync(f.p)
        f.append(line(3, "hidden") + line(4, "hidden again"))
        self.assertEqual(index.sync(f.p)["paused_tails"], 1)
        f.append(line(1, "new branch"))
        stats = index.sync(f.p)
        self.assertEqual((stats["desktop_rewinds"], stats["indexed"], stats["prefix_checks"]), (1, 2, 1))
        self.assertFalse(index.search(f.p, "second")["results"])
        self.assertTrue(index.search(f.p, "new branch")["results"])
        f.append(line(2, "hidden"))
        self.assertEqual(index.sync(f.p)["paused_tails"], 1)
        f.log.write_bytes(f.log.read_bytes().replace(b"anchor", b"edited") + line(3, "visible"))
        f.bound(4)
        stats = index.sync(f.p)
        self.assertEqual((stats["prefix_mismatches"], stats["desktop_rewinds"]), (1, 1))
        self.assertFalse(index.search(f.p, "anchor")["results"])
        self.assertTrue(index.search(f.p, "edited")["results"])
