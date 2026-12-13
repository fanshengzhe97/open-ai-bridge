"""Metadata-only selection and withdrawal in synthetic client homes."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import cli, documents, index, scope


class DocumentTests(TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), AI_BRIDGE_HOME="", CODEX_THREAD_ID="", ANTIGRAVITY_CONVERSATION_ID=""))
        self.repo = self.home / ".ai-shared/config"
        self.win = self.home / "windows-home"
        self.cwd = self.home / "project"
        self.ag = self.home / ".gemini/antigravity"
        for path in (self.repo, self.win, self.cwd, self.ag):
            path.mkdir(mode=0o700, parents=True)
        self.profile = self.repo / "trial.local.toml"
        self.base = (f'# 保留\nversion = 1\nproject = "trial"\nstate_dir = "{self.repo.parent}/data"\n'
                     f'roots = ["{self.cwd}"] # 仅本项目\n[homes]\nwsl = "{self.home}"\n'
                     f'windows = "{self.win}"\n')
        self.profile.write_text(self.base)
        self.profile.chmod(0o600)
        self.enterContext(patch.object(Path, "cwd", return_value=self.cwd))
        self.parser = cli._parser()

    def command(self, *args):
        return cli._run(self.parser.parse_args(["project", *args]))

    def other_project(self):
        other = self.home / "other"
        other.mkdir()
        config = self.repo / "other.local.toml"
        config.touch(mode=0o600)
        config.write_text(self.base.replace('"trial"', '"other"').replace(str(self.cwd), str(other)))
        return other, config

    def hits(self, term="可检索资料", refresh=True):
        project = scope.here(self.repo, self.cwd)
        return index.search(project, term, refresh=refresh)["results"]

    def file(self, rel, home=None, body="可检索资料"):
        path = (home or self.home) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        return path

    def metadata(self, *rows):
        with closing(sqlite3.connect(self.ag / "conversation_summaries.db")) as db, db:
            db.execute("CREATE TABLE conversation_summaries(conversation_id,workspace_uris,"
                       "parent_conversation_id,nesting_depth)")
            db.executemany("INSERT INTO conversation_summaries VALUES(?,?,?,?)", rows)

    def test_discovery_only_opens_metadata(self):
        self.file(".codex/memories/details/Plan.md")
        self.file(".codex/memories_v2/说明.md", self.win)
        original = Path.open

        def guarded(path, *args, **kwargs):
            self.assertNotEqual(path.suffix, ".md")
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", guarded):
            rows = self.command("documents")["candidates"]
            self.assertEqual(len(rows), 2)
            self.assertNotIn("可检索资料", str(rows))
            self.assertEqual(self.command("documents", "--term", "可检索资料")["total"], 0)
            page = self.command("documents", "--offset", "1", "--limit", "1")
            self.assertEqual(page["candidates"], rows[1:])
            result = self.command("documents", "--provider", "codex", "--host", "wsl", "--term", "plan")
            ref = result["candidates"][0]["ref"]
            self.assertEqual(result["total"], 1)
            self.assertFalse(self.command("attach", ref)["applied"])
            self.assertEqual(self.profile.read_text(), self.base)
            self.assertTrue(self.command("attach", ref, "--apply")["applied"])
        self.assertFalse((self.repo / "state").exists())

    def test_search_revoke_and_offline(self):
        path = self.file(".codex/memories_v2/summary.md")
        self.assertEqual(self.hits(), [])
        ref = self.command("documents")["candidates"][0]["ref"]
        self.command("attach", ref, "--apply")
        self.assertEqual(self.profile.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.hits()[0]["role"], "document")
        with self.assertRaises(ValueError):
            self.command("attach", ref, "--apply")
        self.assertFalse(self.command("detach", ref)["applied"])
        self.assertTrue(self.hits(refresh=False))
        self.command("detach", ref, "--apply")
        self.assertEqual(self.profile.read_text(), self.base)
        with self.assertRaises(ValueError):
            self.hits(refresh=False)
        self.assertFalse(self.hits())
        self.command("attach", ref, "--apply")
        path.unlink()
        with patch.object(documents, "_scan", side_effect=AssertionError):
            self.assertEqual(self.command("documents", "--attached")["candidates"][0]["ref"], ref)
            self.command("detach", ref, "--apply")
        self.assertEqual(self.profile.read_text(), self.base)

    def test_ineligible_paths_and_stale_refs(self):
        root = ".codex/memories/"
        out = self.file("elsewhere/report.md")
        for path in ("node_modules/x.md", ".cache/x.md", "private/x.md", "vendor/x.md",
                     "logs/y.md", "secret=demo.md", "item.txt", ".hidden.md"):
            self.file(root + path)
        self.file(root + "big.md", body="a" * (index.MAX_BODY + 1))
        (self.home / root / "hard.md").hardlink_to(out)
        (self.home / root / "linked").symlink_to(out.parent)
        path = self.file(root + "ok.md")
        result = self.command("documents")
        self.assertEqual(result["total"], 1)
        ref = result["candidates"][0]["ref"]
        path.unlink()
        path.symlink_to(out)
        for invalid in (ref, "../report.md", "d-" + "0" * 20):
            with self.assertRaises(ValueError):
                self.command("attach", invalid, "--apply")
        self.assertEqual(self.profile.read_text(), self.base)
        for args in (("--limit", "21"), ("--offset", "-1"), ("--term", "password=test")):
            with self.assertRaises(ValueError):
                self.command("documents", *args)

    def test_brain_ownership_and_cached_results(self):
        other, _ = self.other_project()
        own = json.dumps([self.cwd.as_uri()])
        self.metadata(("main", own, "", 0), ("dup", own, "", 0), ("dup", own, "", 0),
                      ("sub", own, "main", 0), ("depth", own, "", 2),
                      ("outside", json.dumps([other.as_uri()]), "", 0),
                      ("mixed", json.dumps([other.as_uri(), self.cwd.as_uri()]), "", 0))
        for sid in ("main", "dup", "missing", "depth", "outside", "mixed", "sub"):
            self.file(f".gemini/antigravity/brain/{sid}/plan.md")
        self.file(".gemini/antigravity/brain/main/.system_generated/logs/private.md")
        result = self.command("documents")
        self.assertEqual(result["total"], 1)
        ref = result["candidates"][0]["ref"]
        self.command("attach", ref, "--apply")
        self.assertTrue(self.hits())
        with closing(sqlite3.connect(self.ag / "conversation_summaries.db")) as db, db:
            db.execute("UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id='main'",
                       (json.dumps([other.as_uri()]),))
        self.assertFalse(self.hits(refresh=False))
        self.assertFalse(self.hits())
        self.assertEqual(self.command("documents")["total"], 0)
        self.command("detach", ref, "--apply")

    def test_missing_metadata_legacy_only(self):
        rel = ".gemini/antigravity/brain/old/report.md"
        self.file(rel)
        self.assertEqual(self.command("documents")["total"], 0)
        self.profile.write_text(self.base + '[[documents]]\nprovider="antigravity"\nhost="wsl"\n'
                                f'path="{rel}"\n')
        self.assertTrue(self.hits())
        self.other_project()
        self.assertFalse(self.hits(refresh=False))
        self.assertFalse(self.hits())

    def test_duplicate_in_another_project(self):
        rel = ".codex/memories/plan.md"
        self.file(rel)
        ref = self.command("documents")["candidates"][0]["ref"]
        _, cfg = self.other_project()
        cfg.write_text(cfg.read_text() + f'[[documents]]\nprovider="codex"\nhost="wsl"\npath="{rel}"\n')
        self.assertEqual(self.command("documents")["total"], 0)
        with self.assertRaises(ValueError):
            self.command("attach", ref, "--apply")
        self.assertEqual(self.profile.read_text(), self.base)

    def test_other_project_session_pin_blocks_document(self):
        self.metadata(("main", "", "", 0))
        self.file(".gemini/antigravity/brain/main/plan.md")
        ref = self.command("documents")["candidates"][0]["ref"]
        self.command("attach", ref, "--apply")
        self.assertTrue(self.hits())
        _, cfg = self.other_project()
        cfg.write_text(cfg.read_text().replace("roots =", 'include = ["antigravity@wsl:main"]\n#'))
        self.assertFalse(self.hits(refresh=False))
        self.assertFalse(self.hits())

    def test_multiple_records_and_no_final_newline(self):
        original = self.base.rstrip()
        self.profile.write_text(original)
        self.file('.codex/memories/review "#1".md')
        self.file(".codex/memories_v2/summary.md")
        first, second = self.command("documents")["candidates"]
        for item in (first, second):
            self.command("attach", item["ref"], "--apply")
        self.command("detach", first["ref"], "--apply")
        self.assertEqual(self.command("documents", "--attached")["candidates"],
                         [dict(second, attached=True)])
        self.command("detach", second["ref"], "--apply")
        self.assertEqual(self.profile.read_text(), original)

    def test_preserve_comments_and_fail_closed(self):
        self.file(".codex/memories/plan.md")
        ref = self.command("documents")["candidates"][0]["ref"]
        with patch("ai_bridge.store.os.replace", side_effect=OSError), self.assertRaises(OSError):
            self.command("attach", ref, "--apply")
        self.assertEqual(list(self.repo.iterdir()), [self.profile])
        self.assertEqual(self.profile.read_text(), self.base)
        self.profile.write_text("documents = []\n" + self.base)
        with self.assertRaises(ValueError):
            self.command("attach", ref, "--apply")
        self.profile.write_bytes(self.base.replace("\n", "\r\n").encode())
        self.command("attach", ref, "--apply")
        data = self.profile.read_bytes().replace(b"[[documents]]", b"[[documents]] # header\r\n# keep")
        self.profile.write_bytes(data.replace(b'host = "wsl"', b'host = "wsl" # host'))
        self.command("detach", ref, "--apply")
        self.assertEqual(self.profile.read_bytes(), self.base.replace("\n", "\r\n").encode()
                         + b"# header\r\n# keep\r\n# host\r\n")

    def test_memory_only_refresh_never_discovers_chats(self):
        def recall(*args):
            return cli._run(self.parser.parse_args(["--here", "search", "--documents", *args, "共同关键词"]))

        self.assertFalse(recall()["results"])
        self.assertFalse(scope.here(self.repo, self.cwd).directory.exists())
        path = self.file(".codex/memories_v2/notes.md", body="共同关键词 初版" + "文" * 555)
        ref = self.command("documents")["candidates"][0]["ref"]
        self.command("attach", ref, "--apply")
        p = scope.here(self.repo, self.cwd)
        header = dict(type="session_meta",payload=dict(id="test",cwd=str(self.cwd)))
        msg = dict(type="response_item",timestamp="2025-01-01T00:00:00Z",
                   payload=dict(type="message",role="user",
                                content=[dict(type="input_text",text="共同关键词 会话")]))
        self.file(".codex/sessions/rollout-test.jsonl",
                  body=json.dumps(header)+"\n"+json.dumps(msg)+"\n")
        self.assertEqual(len(index.search(p,"共同关键词",refresh=True)["results"]),2)
        with patch.object(scope.Project, "sources", side_effect=AssertionError("scanned chat sources")):
            first, = recall()["results"]
            self.assertEqual(first["document_ref"],ref)
            self.assertEqual(first["role"],"document")
            self.assertFalse(recall("--from","antigravity")["results"])
            path.write_text("共同关键词 定稿")
            self.assertFalse(recall("--cached")["results"])
            current, = recall()["results"]
            self.assertNotEqual(first["revision"],current["revision"])
            with self.assertRaises(ValueError):
                index.expand(p, first["expand_ref"])
        self.assertEqual(len(index.search(p,"共同关键词")["results"]),2)
        path.with_name("hard.md").hardlink_to(path)
        self.assertFalse(recall("--cached")["results"])
        with self.assertRaises(ValueError):
            recall()

    def test_source_kinds_do_not_infer_trust_from_markdown(self):
        self.metadata(("a", "[]", "", 0))
        for rel in (".codex/memories_v2/summary.md", ".gemini/antigravity/brain/a/task.md",
                    ".gemini/antigravity/brain/a/scratch/project/notes.md"):
            self.file(rel)
        self.assertEqual(self.command("documents")["by_kind"], {"artifact": 1, "memory": 1, "scratch": 1})
        result, = self.command("documents", "--kind", "scratch")["candidates"]
        self.command("attach", result["ref"], "--apply")
        self.assertEqual(self.hits()[0]["document_kind"], "scratch")

    def test_document_envelopes_filtered_after_control_cleanup(self):
        self.file(".codex/memories/notes.md", body="可检索资料 <thin\x00king>隐藏字段")
        ref = self.command("documents")["candidates"][0]["ref"]
        self.command("attach", ref, "--apply")
        self.assertFalse(self.hits())

    def test_single_project_moved_deleted_and_disabled_brain_withheld(self):
        self.metadata(("a", "", "", 0))
        self.file(".gemini/antigravity/brain/a/summary.md")
        ref = self.command("documents")["candidates"][0]["ref"]
        self.command("attach", ref, "--apply")
        self.assertTrue(self.hits())
        path = self.ag / "conversation_summaries.db"
        for workspace, depth in (('["file:///elsewhere"]', 0), ("", 1), ("", 0)):
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE conversation_summaries SET workspace_uris=?,nesting_depth=?",
                           (workspace, depth))
            self.assertEqual(bool(self.hits(refresh=False)), not workspace and depth == 0)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("ALTER TABLE conversation_summaries ADD COLUMN killed DEFAULT 1")
        self.assertFalse(self.hits(refresh=False))
        path.unlink()
        self.assertFalse(self.hits(refresh=False))
        self.assertFalse(self.hits())
        self.command("detach", ref, "--apply")
        self.assertEqual(self.profile.read_text(), self.base)

    def test_same_relative_path_is_distinct_across_homes(self):
        rel = ".codex/memories/MEMORY.md"
        _, cfg = self.other_project()
        other = self.home / "another-home"
        cfg.write_text(cfg.read_text().replace(f'wsl = "{self.home}"',f'wsl = "{other}"')
                       + f'[[documents]]\nprovider="codex"\nhost="wsl"\npath="{rel}"\n')
        self.file(rel, other, "other")
        self.file(rel)
        ref = self.command("documents")["candidates"][0]["ref"]
        self.command("attach", ref, "--apply")
        self.assertTrue(self.hits())
