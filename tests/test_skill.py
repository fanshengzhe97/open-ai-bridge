from pathlib import Path
import json
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.skill import manage
from ai_bridge.scope import here

ROOT = Path(__file__).resolve().parents[1]


class TestSkill(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.repo = self.home / 'bridge'
        self.repo.mkdir(mode=0o700, parents=True)
        self.source = self.repo / 'skills/ai-bridge/SKILL.md'
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes((ROOT / 'skills/ai-bridge/SKILL.md').read_bytes())
        self.workspace = self.home / "project"
        self.workspace.mkdir()
        self.config = self.repo / "project.local.toml"
        self.config.write_text(f'''version=1
project="test"
roots=["{self.workspace}"]
state_dir="{self.home}/.ai-shared/data"
[homes]
wsl="{self.home}"
''')

    def test_links_and_no_overwrite(self):
        hooks = self.home / ".codex/hooks.json"
        hooks.parent.mkdir()
        hooks.write_bytes(b"leave alone")
        self.assertEqual(set(manage(self.home,"enable",self.source).values()),{"enabled"})
        self.assertEqual(set(manage(self.home,"enable",self.source).values()),{"enabled"})
        link = self.home / ".gemini/config/skills/ai-bridge/SKILL.md"
        self.assertTrue(link.samefile(self.source))
        link.unlink()
        link.write_text("customized")
        state = manage(self.home, "disable", self.source)
        self.assertEqual(state, {"codex":"absent","antigravity":"conflict"})
        self.assertEqual(link.read_text(), "customized")
        with self.assertRaises(ValueError):
            manage(self.home,"enable",self.source)
        self.assertFalse((self.home / ".codex/skills/ai-bridge").exists())
        self.assertEqual(hooks.read_bytes(),b"leave alone")

    def legacy(self):
        entries = []
        for root in (".codex/skills", ".gemini/config/skills"):
            entry = self.home / root / "ai-bridge"
            entry.mkdir(parents=True, mode=0o700)
            (entry / "SKILL.md").symlink_to(self.source)
            entries.append(entry)
        return entries

    def test_codex_scanner_sees_a_regular_skill_file_after_upgrade(self):
        import os
        codex, ag = self.legacy()
        ag_inode = (ag / "SKILL.md").lstat().st_ino
        def discover():
            # Codex follows visible directory symlinks, skips symlinked files.
            with os.scandir(codex) as items:
                return [f.name for f in items if f.name == "SKILL.md" and f.is_file(follow_symlinks=False)]
        self.assertEqual(discover(), [])
        self.assertEqual(manage(self.home, "status", self.source),
                         {"codex": "legacy", "antigravity": "enabled"})
        self.assertEqual(set(manage(self.home, "enable", self.source).values()), {"enabled"})
        self.assertEqual(discover(), ["SKILL.md"])
        self.assertEqual(codex.readlink(), self.source.parent)
        inode = codex.lstat().st_ino
        manage(self.home, "enable", self.source)
        self.assertEqual(codex.lstat().st_ino, inode)
        self.assertEqual((ag / "SKILL.md").lstat().st_ino, ag_inode)
        self.assertEqual(list(codex.parent.iterdir()), [codex])
        self.assertEqual(set(manage(self.home, "disable", self.source).values()), {"absent"})
        self.assertFalse(codex.is_symlink())
        self.assertTrue(self.source.is_file())

    def test_legacy_migration_preserves_foreign_content_and_links(self):
        codex, ag = self.legacy()
        before = self.source.read_bytes()
        extra = codex / ".custom"
        extra.write_bytes(b"keep")
        with self.assertRaises(ValueError):
            manage(self.home, "enable", self.source)
        self.assertEqual(manage(self.home, "status", self.source)["codex"], "conflict")
        self.assertEqual(extra.read_bytes(), b"keep")
        self.assertTrue((codex / "SKILL.md").is_symlink())
        self.assertTrue((ag / "SKILL.md").is_symlink())
        extra.unlink()
        (codex / "SKILL.md").unlink()
        codex.rmdir()
        unrelated = self.home / "other"
        unrelated.mkdir()
        (unrelated / "SKILL.md").symlink_to(self.source)
        codex.symlink_to(unrelated, target_is_directory=True)
        with self.assertRaises(ValueError):
            manage(self.home, "enable", self.source)
        self.assertEqual(manage(self.home, "disable", self.source)["codex"], "conflict")
        self.assertEqual(codex.readlink(), unrelated)
        self.assertTrue((unrelated / "SKILL.md").is_symlink())
        self.assertEqual(self.source.read_bytes(), before)

    def test_failed_legacy_upgrade_restores_old_entry(self):
        codex, ag = self.legacy()
        ag_inode = (ag / "SKILL.md").lstat().st_ino
        original = Path.symlink_to
        def no_dir_links(dest, target, *args, **kwargs):
            if target == self.source.parent:
                raise OSError("cannot create a directory symlink")
            return original(dest, target, *args, **kwargs)
        with patch.object(Path, "symlink_to", no_dir_links), self.assertRaises(OSError):
            manage(self.home, "enable", self.source)
        self.assertEqual(list(codex.parent.iterdir()), [codex])
        self.assertEqual((codex / "SKILL.md").readlink(), self.source)
        self.assertEqual((ag / "SKILL.md").lstat().st_ino, ag_inode)

    def test_enable_never_shares_an_unrelated_source_file(self):
        extra = self.source.parent / "unrelated.md"
        extra.write_text("private")
        with self.assertRaises(ValueError):
            manage(self.home, "enable", self.source)
        self.assertFalse((self.home / ".codex/skills/ai-bridge").exists())
        self.assertFalse((self.home / ".gemini/config/skills/ai-bridge").exists())

    def test_broken_directory_link_uninstalls_without_walking_target(self):
        manage(self.home, "enable", self.source)
        codex = self.home / ".codex/skills/ai-bridge"
        self.assertTrue(codex.is_symlink())
        self.source.unlink()
        self.source.parent.rmdir()
        self.assertEqual(set(manage(self.home, "status", self.source).values()), {"broken"})
        self.assertEqual(set(manage(self.home, "disable", self.source).values()), {"absent"})
        self.assertFalse(codex.is_symlink())

    def test_registered_directory_only(self):
        self.assertEqual(here(self.repo,self.workspace).name,"test")
        for p in (self.home, self.home/"project-other", self.workspace/"subdir"):
            p.mkdir(exist_ok=True)
            (p/"fake.local.toml").write_bytes(self.config.read_bytes())
            with self.assertRaises(ValueError):
                here(self.repo,p)
        (self.repo/"duplicate.local.toml").write_bytes(self.config.read_bytes())
        with self.assertRaises(ValueError):
            here(self.repo,self.workspace)
        self.assertFalse((self.home / "state").exists())

    def test_cloned_profile_rejected(self):
        (self.repo/"link.local.toml").symlink_to(self.config)
        with self.assertRaises(ValueError):
            here(self.repo,self.workspace)


    def test_installation_rollback(self):
        target = self.home / ".codex/skills/ai-bridge"
        other = self.home / ".gemini/config/skills"
        other.parent.mkdir(parents=True)
        other.write_text("not a directory")
        with self.assertRaises(OSError):
            manage(self.home, "enable", self.source)
        self.assertFalse(target.exists())
        self.assertEqual(other.read_text(), "not a directory")


    def test_two_user_skills_without_changing_real_home(self):
        import shutil
        import subprocess
        import os
        test_repo = self.home / ".ai-shared/nonstandard checkout"
        for folder in ["src/ai_bridge", "skills/ai-bridge"]:
            shutil.copytree(ROOT / folder, test_repo / folder)
        shutil.copy2(ROOT/"ai-bridge", test_repo/"ai-bridge")
        (test_repo/"scripts").mkdir()
        shutil.copy2(ROOT/"scripts/skill.py",test_repo/"scripts/skill.py")
        config=test_repo.parent/"config/project.local.toml"
        config.parent.mkdir(mode=0o700)
        config.write_text(self.config.read_text().replace(
            '[homes]', 'include=["antigravity@wsl:alpha","codex@wsl:beta"]\n[homes]'))
        home=self.home
        cx=home/".codex/sessions/rollout-beta.jsonl"
        ag=home/".gemini/antigravity/brain/alpha/.system_generated/logs/transcript_full.jsonl"
        cx.parent.mkdir(parents=True)
        ag.parent.mkdir(parents=True)
        stamp="2026-12-12T11:22:00Z"
        cx.write_text(json.dumps(dict(type="session_meta",payload={"id":"beta"}))+"\n"+
                      json.dumps(dict(type="response_item",timestamp=stamp,payload={
                          "type":"message","role":"assistant","phase":"final_answer",
                          "content":[{"type":"output_text","text":"实验丙"}]}))+"\n")
        ag.write_text(json.dumps(dict(source="USER_EXPLICIT",type="USER_INPUT",status="DONE",
                                      created_at=stamp,content="实验甲"))+"\n")
        before=cx.read_bytes(),ag.read_bytes()
        env={**os.environ,"HOME":str(home),"AI_BRIDGE_HOME":""}
        def install(action):
            return json.loads(subprocess.check_output(["python3",test_repo/"scripts/skill.py",action],
                env=env,cwd=self.workspace))
        self.assertEqual(set(install("enable").values()),{"enabled"})
        command = self.source.read_text().split("```bash\n")[1].splitlines()[0]
        version = subprocess.check_output(["bash", "-c", command.removesuffix("resume") + "--version"],
                                          cwd=self.workspace, env=env, text=True)
        self.assertEqual(version.strip(), "1.1.0")
        for client,dest,expected in [
            ("codex",".codex/skills","实验甲"),("antigravity",".gemini/config/skills","实验丙")]:
            self.assertEqual((home/dest/"ai-bridge/SKILL.md").read_bytes(),self.source.read_bytes())
            data = json.loads(subprocess.check_output([test_repo/"ai-bridge","--here","search",expected],
                                                      env=env,cwd=self.workspace))
            self.assertEqual(data["results"][0]["excerpt"], expected)
        self.assertEqual((cx.read_bytes(),ag.read_bytes()),before)
        self.assertEqual(set(install("disable").values()),{"absent"})
        self.assertFalse((home/".codex/skills/ai-bridge").exists())
