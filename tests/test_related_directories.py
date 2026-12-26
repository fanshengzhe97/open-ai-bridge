"""A directory can follow an accepted source without enrolling its neighbors."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from ai_bridge import scope
from tests import test_workers
from tests.test_bridge import sql
from tests.test_workers import write


def checkout(main, other):
    """Minimal on-disk Git layout. No shell commands, no repository configuration."""
    common = main / ".git"
    admin = common / "worktrees/checkout"
    admin.mkdir(parents=True)
    (common / "objects").mkdir()
    (common / "HEAD").write_text("ref: refs/heads/main\n")
    other.mkdir()
    (other / ".git").write_text("gitdir: " + str(admin) + "\n")
    (admin / "commondir").write_text("../..\n")
    (admin / "gitdir").write_text(str(other / ".git") + "\n")
    return admin


class RelatedDirectoryTests(unittest.TestCase):
    def setUp(self):
        h = self.h = test_workers.WorkerTests()
        self.addCleanup(h.doCleanups)
        h.setUp()
        self.f = f = h.f
        self.other = f.home / "second checkout"
        self.admin = checkout(f.work, self.other)
        self.config = f.base / "config"
        self.profile = self.config / "sample.local.toml"
        self.p = scope.Project.load(self.profile)

    def test_linked_worktree_supports_delivery_recovery_search_and_both_worker_formats(self):
        f = self.f
        f.cx("turn_context", cwd=str(self.other))
        f.turn("this project", "linked outcome")
        child = self.other / "data"
        child.mkdir()
        with patch.object(Path, "cwd", return_value=child):
            self.assertEqual(scope.here(self.config, child), self.p)
            self.assertEqual(f.cli("status")["project"], "sample")
            self.assertIn("linked outcome", str(f.pull(actor=f.a)))
            self.assertIn("linked outcome", str(f.cli("recover", "peer", actor=f.a)))
        self.assertTrue(f.cli("search", "--peer", "linked outcome", actor=f.a)["results"])
        self.h.allow(f.c)
        self.h.allow(f.a)
        cid, path, rows = self.h.cx_child(inherited=False)
        rows[0]["payload"]["cwd"] = str(self.other)
        rows[2]["payload"]["cwd"] = str(child)
        write(path, rows)
        sql(f.cdb, "UPDATE threads SET cwd=? WHERE id=?", (str(self.other), cid))
        a, _, _ = self.h.ag_child()
        sql(f.adb, "UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id=?",
            (json.dumps([child.as_uri()]), a))
        self.assertEqual(self.h.find("AG conclusion")["results"][0]["worker"], a)
        self.assertEqual(self.h.find("CX conclusion", source="codex")["results"][0]["worker"], cid)
        self.assertEqual(scope.Project.load(self.profile).roots, {str(f.work)})

    def test_crossing_a_link_does_not_share_unselected_sibling_chats(self):
        f = self.f
        from ai_bridge.model import Source
        for provider in ("antigravity", "codex"):
            src = Source(provider, "wsl", "separate", f.cpath, str(self.other))
            self.assertFalse(self.p.accepts(src))
        copy = f.home / "copy"
        copy.mkdir()
        (copy / ".git").write_text((self.other / ".git").read_text())
        self.assertFalse(self.p.permits_context(str(f.work), str(copy)))
        (self.admin / "commondir").write_text("..\n")
        self.assertFalse(self.p.permits_context(str(f.work), str(self.other)))
        (self.admin / "commondir").write_text("../..\n")
        alias = f.home / "alias"
        alias.symlink_to(self.other, target_is_directory=True)
        self.assertFalse(self.p.permits_context(str(f.work), str(alias)))

    def test_cache_and_all_pages_recheck_the_git_relationship_without_log_edits(self):
        f = self.f
        f.cx("turn_context", cwd=str(self.other))
        f.turn("switch", "moved response")
        f.page()
        f.cx("turn_context", cwd=str(f.work))
        f.turn("after", "postmove " + "文"*1000)

        def hits(*args):
            return f.cli("search", "--peer", "postmove", *args, actor=f.a)["results"]

        ref = hits()[0]["expand_ref"]
        self.assertTrue(hits("--cached"))
        f.turn("added", "tail")
        self.assertTrue(hits())
        link = self.admin / "gitdir"
        target = link.read_text()
        for _ in range(2):
            link.write_text(str(f.home / "unrelated/.git"))
            self.assertFalse(hits("--cached"))
            with self.assertRaises(ValueError):
                f.cli("expand", ref, actor=f.a)
            with self.assertRaisesRegex(ValueError, "工作区"):
                f.cli("recover", "peer", actor=f.a)
            self.assertFalse(hits())
            self.assertFalse(hits())
            link.write_text(target)
            ref = hits()[0]["expand_ref"]
            self.assertTrue(hits("--cached"))

    def test_nearest_foreign_registration_wins_over_git_and_cached_hits(self):
        f = self.f
        f.cx("turn_context", cwd=str(self.other))
        f.turn("question", "existing answer")
        self.assertTrue(f.cli("search", "--peer", "existing answer", actor=f.a)["results"])
        with patch.object(Path, "cwd", return_value=self.other):
            f.cli("project", "add", "foreign", "--apply")
            self.assertEqual(scope.here(self.config, self.other).name, "foreign")
            with self.assertRaisesRegex(ValueError, "冲突"):
                f.cli("recover", "peer", actor=f.a)
        for opts in (("--cached",), ()):
            self.assertFalse(f.cli("search", "--peer", "existing answer", *opts, actor=f.a)["results"])

    def test_chat_only_workspace_follows_its_real_subdirectories_and_checkout_siblings(self):
        f = self.f
        original = f.work / "one"
        sibling = f.work / "two"
        child = original / "folder"
        child.mkdir(parents=True)
        sibling.mkdir()
        p = scope.Project("single", self.p.directory, self.p.homes, frozenset(), frozenset(), (), "only",
                          no_project=True)
        for folder in (child, sibling, self.other):
            self.assertTrue(p.permits_context(str(original), str(folder)))
        self.assertFalse(p.permits_context(str(f.home), str(sibling)))
        self.assertFalse(p.permits_context("", str(sibling)))
        self.assertFalse(p.permits_context(str(original), str(f.home)))
        other = f.home / "separate project"
        other.mkdir()
        self.assertTrue(p.permits_context(str(f.home / "separate project"), str(other)))
        self.assertFalse(p.permits_context(str(original), str(other)))
        # No Git metadata is required to keep working in a selected folder.
        nested = other / "run"
        nested.mkdir()
        self.assertTrue(p.permits_context(str(other), str(nested)))
        self.assertFalse(p.permits_context(str(other), str(other / "missing")))
        link = other / "link"
        link.symlink_to(f.work, target_is_directory=True)
        self.assertFalse(p.permits_context(str(other), str(link)))
