"""Synthetic local checks. Do not consult any real skill, metadata or chat."""
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ai_bridge.doctor import check
from ai_bridge import compatibility
from ai_bridge.model import Source
from ai_bridge.scope import Project


class DoctorTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "private-home"
        self.repo = self.home / ".ai-shared/config"
        self.skill = self.repo / "skills/ai-bridge/SKILL.md"
        self.skill.parent.mkdir(parents=True)
        self.skill.write_text("---\nname: ai-bridge\ndescription: private text\n---\nprivate instructions")
        entry = self.home / ".codex/skills/ai-bridge"
        entry.parent.mkdir(parents=True)
        entry.symlink_to(self.skill.parent, target_is_directory=True)
        link = self.home / ".gemini/config/skills/ai-bridge/SKILL.md"
        link.parent.mkdir(parents=True)
        link.symlink_to(self.skill)
        self.codex = self.home / ".codex/sessions/rollout-private-x.jsonl"
        self.codex.parent.mkdir(parents=True)
        self.codex.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": "private-x", "cwd": "/private-scope"}}) + "\n")
        self.ag = self.home / ".gemini/antigravity/brain/private-y/.system_generated/logs/transcript.jsonl"
        self.ag.parent.mkdir(parents=True)
        self.ag.write_text("private content")
        self.doc = self.home / ".codex/memories/private.md"
        self.doc.parent.mkdir(parents=True)
        self.doc.write_text("private document")
        self.state = self.repo.parent / "data/private-project"
        self.project = Project("sample", self.state, {"wsl": self.home}, frozenset(),
                               frozenset(("codex@wsl:private-x", "antigravity@wsl:private-y")),
                               (Source("codex", "wsl", "private-doc", self.doc),), "private-policy")

    def diagnose(self, project=None):
        result = check(project or self.project, self.repo, self.home)
        text = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("private", text)
        self.assertNotIn(str(self.root), text)
        return result

    def test_both_sources_single_scan_no_state_or_writes(self):
        def snapshot():
            return {p: (p.lstat().st_mode, p.lstat().st_size, p.lstat().st_mtime_ns)
                    for p in self.root.rglob("*")}
        before = snapshot()
        with patch.object(Project, "sources", autospec=True, side_effect=Project.sources) as scan:
            result = self.diagnose()
            scan.assert_not_called()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["cache"], "absent")
        self.assertEqual(set(result["skills"].values()), {"enabled"})
        self.assertFalse(self.state.exists())
        self.assertEqual(snapshot(), before)

    def test_probe_is_explicit_bounded_to_current_permissions_and_discloses_no_text(self):
        msg = dict(type="USER_INPUT", status="DONE", source="USER_EXPLICIT", content="private content")
        self.ag.write_text(json.dumps(msg)+"\n")
        ag2 = self.ag.parents[3] / "second/.system_generated/logs/transcript.jsonl"
        ag2.parent.mkdir(parents=True)
        ag2.write_text((json.dumps(msg)+"\n") * 2)
        self.assertEqual(self.diagnose()["parser_probe"], {})
        self.assertEqual(compatibility.probe(self.project, "antigravity")["visible"], 1)
        p = replace(self.project, selected=self.project.selected | {"antigravity@wsl:second"})
        state = check(p, self.repo, self.home, probe=True)
        self.assertNotIn("private", str(state))
        self.assertNotIn("second", str(state))
        self.assertEqual(state["parser_probe"]["antigravity"]["visible"], 3)
        self.assertEqual(state["parser_probe"]["codex"]["status"], "review")
        self.assertFalse(self.state.exists())
        self.ag.write_text("bad\n" + json.dumps(msg) + "\n{")
        item = compatibility.probe(p, "antigravity")
        self.assertEqual((item["status"], item["malformed"], item["pending"]), ("review", 1, 1))
        self.ag.unlink()
        self.assertEqual(compatibility.probe(p, "antigravity"), {"status": "missing_source"})

    def test_live_append_rechecks_permissions_and_discards_partial_counts(self):
        from ai_bridge import index

        line = json.dumps(dict(type="USER_INPUT", source="USER_EXPLICIT", status="DONE", content="test")) + "\n"
        put = index._put

        def append_during_import(*args):
            if self.ag.stat().st_size == len(line):
                with self.ag.open("a") as out:
                    out.write(line)
            return put(*args)

        self.ag.write_text(line)
        with (patch.object(index, "_put", append_during_import),
              patch.object(Project, "sources", autospec=True, side_effect=Project.sources) as scan):
            result = compatibility.probe(self.project, "antigravity")
        self.assertEqual(scan.call_count, 2)
        self.assertEqual((result["status"], result["visible"], result["sessions"]), ("ok", 2, 1))
        self.assertFalse(self.state.exists())

    def test_repeated_growth_does_not_mask_other_failures_or_retry_forever(self):
        from ai_bridge import index

        with patch.object(index, "_import_thread", side_effect=index._LogGrew) as reader:
            result = compatibility.probe(self.project, "codex")
        self.assertEqual(reader.call_count, 2)
        self.assertEqual(result, {"status": "review", "reason": "active_append"})
        with patch.object(index, "_import_thread", side_effect=ValueError("private")) as reader:
            self.assertEqual(compatibility.probe(self.project, "codex"), {"status": "failed"})
        self.assertEqual(reader.call_count, 1)
        self.assertFalse(self.state.exists())

    def test_native_db_missing_unavailable_incompatible_and_migrated(self):
        self.assertEqual(compatibility.inspect(self.home, "antigravity")["status"], "missing")
        path = self.home / ".gemini/antigravity/conversation_summaries.db"
        path.write_text("unknown")
        self.assertEqual(compatibility.inspect(self.home, "antigravity")["status"], "unavailable")
        path.unlink()
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE conversation_summaries(conversation_id,workspace_uris)")
            self.assertEqual(compatibility.inspect(self.home, "antigravity")["status"], "incompatible")
            db.execute("ALTER TABLE conversation_summaries ADD COLUMN parent_conversation_id")
            db.execute("PRAGMA user_version=7")
        db.close()
        report = compatibility.inspect(self.home, "antigravity")
        self.assertEqual((report["status"], report["user_version"]), ("changed", 7))

    def test_v1_binding_is_preserved_and_diagnosed(self):
        self.state.mkdir(parents=True, mode=0o700)
        path = self.state / "binding.json"
        v1 = json.dumps(dict(version=1, project="sample", ends={}, read={}, seen={}))
        path.write_text(v1)
        path.chmod(0o600)
        for probe in (False, True):
            result = check(self.project, self.repo, self.home, probe=probe)
            self.assertIn("legacy_binding", result["errors"])
            self.assertFalse(result["ready"])
            self.assertIn("v1.1", result["next_step"])
            self.assertEqual(path.read_text(), v1)

    def test_bad_binding_and_unusable_source_reported(self):
        self.state.mkdir(parents=True, mode=0o700)
        path = self.state / "binding.json"
        path.write_text("[]")
        path.chmod(0o600)
        self.assertEqual(self.diagnose()["errors"], ["binding.json"])
        path.unlink()
        self.ag.unlink()
        self.assertEqual(check(self.project, self.repo, self.home, probe=True)["status"], "error")

    def test_cache_status_does_not_rebuild(self):
        from ai_bridge import index
        index.sync(self.project)
        self.assertEqual(self.diagnose()["cache"], "current_policy")
        path = self.state / "index.sqlite3"
        path.write_bytes(b"broken")
        self.assertEqual(self.diagnose()["cache"], "needs_refresh")
        self.assertEqual(path.read_bytes(), b"broken")

    def test_doctor_reports_codex_dispatch_skill_when_present(self):
        dskill = self.repo / "skills/codex-dispatch/SKILL.md"
        dskill.parent.mkdir(parents=True)
        dskill.write_text("---\nname: codex-dispatch\ndescription: dispatch\n---\nbody")
        self.assertEqual(self.diagnose()["skills"]["codex-dispatch"], "absent")
        dlink = self.home / ".gemini/config/skills/codex-dispatch/SKILL.md"
        dlink.parent.mkdir(parents=True)
        dlink.symlink_to(dskill)
        self.assertEqual(self.diagnose()["skills"]["codex-dispatch"], "enabled")
