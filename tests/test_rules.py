import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ai_bridge.rules import lookup


class RulesTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.rules = self.home / ".gemini/config/plugins/migrated-settings/rules"
        self.rules.mkdir(parents=True)

    def write(self, name, body, trigger="model_decision"):
        path = self.rules / name
        path.write_text(f"---\ntrigger: {trigger}\ndescription: PRIVATE\n---\n{body}", encoding="utf-8")
        return path


    def test_excerpt_is_versioned_byte_bounded_and_never_expanded(self):
        path = self.write("alpha.md", 'beta.md\n"汉字"\\🙂' * 500)
        self.write("beta.md", "DO NOT EXPAND")
        result = lookup(self.home, "alpha")
        self.assertEqual(result, lookup(self.home, "alpha.md"))
        self.assertEqual(result["version"], "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertTrue(result["source"].endswith("/rules/alpha.md"))
        self.assertTrue(result["excerpt"].startswith("beta.md\n"))
        self.assertTrue(result["truncated"])
        self.assertIn("不继承授权", result["notice"])
        rendered = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
        self.assertLessEqual(len(rendered.encode()), 900)
        self.assertNotIn("PRIVATE", rendered)
        self.assertNotIn("DO NOT EXPAND", rendered)
        self.write("alpha.md", "new")
        new = lookup(self.home, "alpha")
        self.assertNotEqual(result["version"], new["version"])
        self.assertEqual(new["excerpt"], "new")
        self.assertFalse(new["truncated"])

    def test_screen_whole_file_before_truncation(self):
        self.write("sensitive.md", "A" * 1500 + "\npassword=PRIVATE")
        self.assertTrue(lookup(self.home, "sensitive")["truncated"])
        self.write("sensitive.md", "技术参数 token: 8192 auth=auto\npassword=PRIVATE\n仍可用")
        self.assertEqual(lookup(self.home, "sensitive")["excerpt"],
                         "技术参数 token: 8192 auth=auto\npassword=[REDACTED]\n仍可用")

    def test_reject_incomplete_headers_and_nontext_content(self):
        for data in (b"---  \r\ntrigger: manual\nPRIVATE", b"\x00PRIVATE", b"\xffPRIVATE"):
            (self.rules / "broken.md").write_bytes(data)
            with self.assertRaises(ValueError):
                lookup(self.home, "broken")

    def test_no_traversal_backup_link_or_special_file(self):
        backup = self.rules.parent / "backups"
        backup.mkdir()
        target = backup / "saved.md"
        target.write_text("CONFIDENTIAL", encoding="utf-8")
        (self.rules / "soft.md").symlink_to(target)
        (self.rules / "hard.md").hardlink_to(target)
        os.mkfifo(self.rules / "fifo.md")
        self.write("rule.bak.md", "CONFIDENTIAL")
        self.write("backup-rule.md", "CONFIDENTIAL")
        for name in ("../backups/saved.md", str(target), r"..\backups\saved.md",
                     "soft", "hard", "fifo", "backup-rule", "rule.bak.md", "", "absent"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                lookup(self.home, name)

    def test_no_directory_symlinks(self):
        self.rules.rmdir()
        target = self.home / "target"
        target.mkdir()
        self.rules.symlink_to(target, target_is_directory=True)
        self.write("document.md", "CONFIDENTIAL")
        with self.assertRaises(ValueError):
            lookup(self.home, "document")
