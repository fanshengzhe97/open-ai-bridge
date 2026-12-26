from pathlib import Path
import json
import os
import sys
from tempfile import TemporaryDirectory
import tomllib
import unittest
from unittest.mock import patch

from scripts.skill import manage, manage_all, rollback_skill_snapshots
from ai_bridge.scope import here

ROOT = Path(__file__).resolve().parents[1]


class TestSkill(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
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

    def test_registered_tree_only(self):
        self.assertEqual(here(self.repo,self.workspace).name,"test")
        child = self.workspace / "subdir"
        child.mkdir()
        (child / "fake.local.toml").write_bytes(self.config.read_bytes())
        self.assertEqual(here(self.repo, child).name, "test")
        for p in (self.home, self.home/"project-other"):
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
            return json.loads(subprocess.check_output([sys.executable,test_repo/"scripts/skill.py",action],
                env=env,cwd=self.workspace))
        self.assertEqual(set(install("enable").values()),{"enabled"})
        command = self.source.read_text().split("```bash\n")[1].split("```")[0].strip()
        version = subprocess.check_output(["bash", "-c", command.removesuffix("resume") + "--version"],
                                          cwd=self.workspace, env=env, text=True)
        self.assertEqual(version.strip(), tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"])
        # Each entry works even when the other client isn't installed.
        for missing, identity in ((".codex/skills", "ANTIGRAVITY_CONVERSATION_ID"),
                                  (".gemini/config/skills", "CODEX_THREAD_ID")):
            entry = home/missing/"ai-bridge"
            parked = entry.rename(entry.with_name("parked"))
            try:
                result = subprocess.check_output(["bash", "-eu", "-c", command.removesuffix("resume") + "--version"],
                                                 cwd=self.workspace, text=True,
                                                 env={"HOME": str(home), "PATH": env["PATH"], identity: "test"})
                self.assertEqual(result, version)
            finally:
                parked.rename(entry)
        for client,dest,expected in [
            ("codex",".codex/skills","实验甲"),("antigravity",".gemini/config/skills","实验丙")]:
            self.assertEqual((home/dest/"ai-bridge/SKILL.md").read_bytes(),self.source.read_bytes())
            data = json.loads(subprocess.check_output([test_repo/"ai-bridge","--here","search",expected],
                                                      env=env,cwd=self.workspace))
            self.assertEqual(data["results"][0]["excerpt"], expected)
        self.assertEqual((cx.read_bytes(),ag.read_bytes()),before)
        self.assertEqual(set(install("disable").values()),{"absent"})
        self.assertFalse((home/".codex/skills/ai-bridge").exists())

    def test_client_scoped_enable_status_and_disable(self):
        st_cx = manage(self.home, "enable", self.source, client="codex")
        self.assertEqual(st_cx, {"codex": "enabled"})
        self.assertTrue((self.home / ".codex/skills/ai-bridge").is_symlink())
        self.assertFalse((self.home / ".gemini/config/skills/ai-bridge").exists())
        self.assertEqual(manage(self.home, "status", self.source, client="antigravity"), {"antigravity": "absent"})
        self.assertEqual(manage(self.home, "disable", self.source, client="codex"), {"codex": "absent"})
        self.assertFalse((self.home / ".codex/skills/ai-bridge").exists())

    def test_dispatch_only_requires_source_and_snapshots_only_new_dispatch(self):
        with self.assertRaises(ValueError):
            manage_all(self.home, "enable", repo=self.repo, skill="codex-dispatch")
        with self.assertRaises(ValueError):
            manage_all(self.home, "status", repo=self.repo, skill="codex-dispatch", client="codex")
        self.assertFalse((self.home / ".gemini").exists())
        source = self.repo / "skills/codex-dispatch/SKILL.md"
        source.parent.mkdir(parents=True)
        source.write_bytes((ROOT / "skills/codex-dispatch/SKILL.md").read_bytes())
        bridge = self.home / ".gemini/config/skills/ai-bridge/SKILL.md"
        manage_all(self.home, "enable", repo=self.repo, skill="ai-bridge")
        inode = bridge.lstat().st_ino
        snapshots = self.home / "snapshots"
        snapshots.mkdir(mode=0o700)
        with patch.dict(os.environ, AI_BRIDGE_SKILL_SNAPSHOT_DIR=str(snapshots)):
            state = manage_all(self.home, "enable", repo=self.repo, skill="codex-dispatch")
        self.assertEqual(state, {"codex-dispatch": "enabled"})
        self.assertEqual([p.name for p in snapshots.iterdir()], ["codex-dispatch.skill_snapshot.json"])
        rollback_skill_snapshots(self.home, snapshots, repo=self.repo)
        self.assertEqual(bridge.lstat().st_ino, inode)
        self.assertFalse((bridge.parents[1] / "codex-dispatch").exists())

    def test_bridge_rollback_preserves_a_redirected_skill_directory(self):
        codex, _ = self.legacy()
        snapshots = self.home / "snapshots"
        snapshots.mkdir(mode=0o700)
        with patch.dict(os.environ, AI_BRIDGE_SKILL_SNAPSHOT_DIR=str(snapshots)):
            manage_all(self.home, "enable", repo=self.repo, client="codex", skill="ai-bridge")
        self.assertTrue(codex.is_symlink())
        codex.parent.rename(self.home / "original-skills")
        other = self.home / "another-profile"
        other.mkdir()
        (other / "ai-bridge").symlink_to(self.source.parent, target_is_directory=True)
        codex.parent.symlink_to(other, target_is_directory=True)
        rollback_skill_snapshots(self.home, snapshots, repo=self.repo)
        self.assertEqual((other / "ai-bridge").readlink(), self.source.parent)

    def test_codex_dispatch_antigravity_only_atomic_preflight_and_broken_cleanup(self):
        dispatch_src = self.repo / "skills/codex-dispatch/SKILL.md"
        dispatch_src.parent.mkdir(parents=True)
        dispatch_src.write_bytes((ROOT / "skills/codex-dispatch/SKILL.md").read_bytes())
        dispatch_src.chmod(0o644)

        # 1. --client codex omits codex-dispatch completely
        st_cx = manage_all(self.home, "enable", client="codex", repo=self.repo)
        self.assertEqual(st_cx, {"codex": "enabled"})
        self.assertFalse((self.home / ".codex/skills/codex-dispatch").exists())
        self.assertFalse((self.home / ".gemini/config/skills/codex-dispatch").exists())
        self.assertEqual(manage_all(self.home, "disable", client="codex", repo=self.repo), {"codex": "absent"})

        # 2. Conflict on codex-dispatch fails preflight atomically before touching ai-bridge
        conflict = self.home / ".gemini/config/skills/codex-dispatch/SKILL.md"
        conflict.parent.mkdir(parents=True, mode=0o700)
        conflict.write_text("custom local skill")
        with self.assertRaises(ValueError):
            manage_all(self.home, "enable", repo=self.repo)
        self.assertFalse((self.home / ".codex/skills/ai-bridge").exists())
        self.assertFalse((self.home / ".gemini/config/skills/ai-bridge").exists())
        self.assertEqual(conflict.read_text(), "custom local skill")
        conflict.unlink()
        conflict.parent.rmdir()

        # 3. Full enable links codex-dispatch ONLY on Antigravity, never Codex
        st_all = manage_all(self.home, "enable", repo=self.repo)
        self.assertEqual(st_all, {"codex": "enabled", "antigravity": "enabled", "codex-dispatch": "enabled"})
        self.assertTrue((self.home / ".gemini/config/skills/codex-dispatch/SKILL.md").samefile(dispatch_src))
        self.assertFalse((self.home / ".codex/skills/codex-dispatch").exists())
        self.assertFalse((self.home / ".codex/skills/codex-dispatch").is_symlink())
        self.assertEqual(manage(self.home, "status", dispatch_src, client="codex", skill_name="codex-dispatch"), {})

        # 4. --client antigravity scopes to antigravity ai-bridge + codex-dispatch
        st_ag = manage_all(self.home, "status", client="antigravity", repo=self.repo)
        self.assertEqual(st_ag, {"antigravity": "enabled", "codex-dispatch": "enabled"})

        # 5. Broken codex-dispatch link is reported as broken and cleaned up by disable
        dispatch_src.unlink()
        dispatch_src.parent.rmdir()
        st_broken = manage_all(self.home, "status", client="antigravity", repo=self.repo)
        self.assertEqual(st_broken, {"antigravity": "enabled", "codex-dispatch": "broken"})
        st_off = manage_all(self.home, "disable", repo=self.repo)
        self.assertEqual(st_off, {"codex": "absent", "antigravity": "absent"})
        self.assertFalse((self.home / ".gemini/config/skills/codex-dispatch").exists())
