import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ai_bridge import cli, store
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

    def test_preview_and_full_pages_reassemble_same_filtered_rule(self):
        name = "规" * 84
        text = ("一\\二\t😀\n\"\u2028" * 500) + "\npassword=PRIVATE\n" + "中文\n" * 4000 + "END"
        self.write(name + ".md", text)
        for first in (None, "0"):
            page = first
            chunks = []
            for _ in range(16):
                result = lookup(self.home, name, page=page)
                self.assertEqual(result["truncated"], "next_page" in result)
                self.assertLessEqual(len(store.json_line(result).encode()) + 1, 900 if page is None else 12288)
                self.assertTrue(result["redacted"])
                self.assertNotIn("PRIVATE", str(result))
                chunks.append(result["excerpt"])
                page = result.get("next_page")
                if not page:
                    break
            self.assertGreater(len(chunks), 1)
            self.assertEqual("".join(chunks), text.replace("PRIVATE", "[REDACTED]"))

    def test_page_binds_source_version_position_and_link_target(self):
        path = self.write("alpha.md", "文字😀" * 3000)
        target = self.rules / "soft.md"
        target.symlink_to(path)
        token = lookup(self.home, "soft")["next_page"]
        other = self.write("beta.md", "文字😀" * 3000)
        for name, value in (("beta", token), ("soft", "1" + token), ("soft", ""), ("soft", "-1")):
            with self.assertRaises(ValueError):
                lookup(self.home, name, page=value)
        target.unlink()
        target.symlink_to(other)
        with self.assertRaises(ValueError):
            lookup(self.home, "soft", page=token)
        new = lookup(self.home, "soft")["next_page"]
        other.write_text("new" * 5000, encoding="utf-8")
        with self.assertRaises(ValueError):
            lookup(self.home, "soft", page=new)
        self.assertEqual(cli._parser().parse_args(["project", "rule", "soft", "--page", new]).page, new)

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

    def test_linked_rule_files(self):
        shared = self.home / ".ai-shared/rules"
        shared.mkdir(parents=True)
        target = shared / "common.md"
        target.write_text("shared rule", encoding="utf-8")
        (self.rules / "soft.md").symlink_to(os.path.relpath(target, self.rules))
        (self.rules / "hard.md").hardlink_to(target)
        for name in ("soft", "hard"):
            with self.subTest(name=name):
                result = lookup(self.home, name)
                self.assertEqual(result["excerpt"], "shared rule")
                self.assertTrue(result["source"].endswith(f"/rules/{name}.md"))
        target.write_text("password=PRIVATE", encoding="utf-8")
        self.assertEqual(lookup(self.home, "soft")["excerpt"], "password=[REDACTED]")

    def test_no_traversal_backup_name_or_special_file(self):
        backup = self.rules.parent / "backups"
        backup.mkdir()
        target = backup / "saved.md"
        target.write_text("CONFIDENTIAL", encoding="utf-8")
        os.mkfifo(self.rules / "fifo.md")
        (self.rules / "pipe.md").symlink_to("fifo.md")
        (self.rules / "missing.md").symlink_to("absent.md")
        (self.rules / "loop.md").symlink_to("loop.md")
        (self.rules / "folder.md").symlink_to(backup, target_is_directory=True)
        large = self.home / "large.md"
        large.write_bytes(b"x" * (512 * 1024 + 1))
        (self.rules / "large.md").symlink_to(large)
        self.write("rule.bak.md", "CONFIDENTIAL")
        self.write("backup-rule.md", "CONFIDENTIAL")
        for name in ("../backups/saved.md", str(target), r"..\backups\saved.md",
                     "pipe", "missing", "loop", "folder", "large", "fifo", "backup-rule", "rule.bak.md", "", "absent"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                lookup(self.home, name)

    def test_rule_directory_symlink(self):
        self.rules.rmdir()
        target = self.home / "target"
        target.mkdir()
        self.rules.symlink_to(target, target_is_directory=True)
        (target / "document.md").write_text("shared", encoding="utf-8")
        self.assertEqual(lookup(self.home, "document")["excerpt"], "shared")

    def test_multi_plugin_rules_discovery_disambiguation_and_cli_ascii_prefixed_error(self):
        import io
        from contextlib import redirect_stderr
        from unittest.mock import patch

        ml_rules = self.home / ".gemini/config/plugins/ml-research/rules"
        pe_rules = self.home / ".gemini/config/plugins/personal-env/rules"
        ml_rules.mkdir(parents=True)
        pe_rules.mkdir(parents=True)
        (ml_rules / "antigravity-research.md").write_text("ml rule body", encoding="utf-8")
        (pe_rules / "antigravity-ops.md").write_text("ops rule body", encoding="utf-8")
        (ml_rules / "shared-name.md").write_text("from ml", encoding="utf-8")
        (pe_rules / "shared-name.md").write_text("from pe", encoding="utf-8")

        r1 = lookup(self.home, "antigravity-research")
        self.assertEqual(r1["excerpt"], "ml rule body")
        self.assertEqual(r1["source"], "~/.gemini/config/plugins/ml-research/rules/antigravity-research.md")
        self.assertEqual(lookup(self.home, "antigravity-ops")["excerpt"], "ops rule body")
        with self.assertRaisesRegex(ValueError, "插件名/规则名"):
            lookup(self.home, "shared-name")
        self.assertEqual(lookup(self.home, "ml-research/shared-name")["excerpt"], "from ml")
        self.assertEqual(lookup(self.home, "personal-env/shared-name")["excerpt"], "from pe")

        # cli.main preserves ASCII-prefixed Chinese ValueError messages instead of swallowing to 'ValueError'
        buf = io.StringIO()
        with patch.object(cli, "_run", side_effect=ValueError("--background 仅支持与 --curate 搭配")), redirect_stderr(buf):
            rc = cli.main(["project", "rule", "antigravity-ops"])
        self.assertEqual(rc, 2)
        self.assertIn("--background 仅支持与 --curate 搭配", buf.getvalue())
