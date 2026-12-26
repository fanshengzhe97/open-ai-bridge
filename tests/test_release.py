"""Validate externally shipped files and the public upgrade baseline."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import re
import tomllib
import unittest

from ai_bridge import __version__
from tests.compare_delivery import public_v1

ROOT = Path(__file__).resolve().parents[1]


class ReleaseTests(unittest.TestCase):
    def test_only_public_legacy_version_without_fixture_is_exempt(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for version in ("1.1.0", "1.8.6", __version__):
                (root / "pyproject.toml").write_text(f'[project]\nversion = "{version}"\n')
                self.assertEqual(public_v1(root), version == "1.1.0")
            (root / "pyproject.toml").write_text('[project]\nversion = "1.1.0"\n')
            (root / "tests").mkdir()
            (root / "tests/test_fill.py").touch()
            self.assertFalse(public_v1(root))

    def test_readme_media_are_pinned_in_the_release(self):
        manifest = tomllib.loads((ROOT / "release-manifest.toml").read_text())
        for filename in ("README.md", "README.zh-CN.md"):
            body = (ROOT / filename).read_text()
            images = re.findall(r"!\[[^\]]*\]\(([^)]+)\)", body)
            self.assertIn("docs/assets/bridge-demo.gif", images)
            for image in images:
                with self.subTest(readme=filename, image=image):
                    self.assertIn(image, manifest["files"])
                    asset = (ROOT / image).read_bytes()
                    self.assertLessEqual(len(asset), manifest.get("max_bytes", 2 ** 21))
                    self.assertEqual(sha256(asset).hexdigest(), manifest["reviewed"].get(image))

    def test_release_contract(self):
        manifest = tomllib.loads((ROOT / "release-manifest.toml").read_text())
        project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
        self.assertEqual(__version__, project["version"])
        self.assertEqual(__version__, manifest["version"])
        self.assertEqual(project["license"], manifest["license"])
        files = manifest["files"]
        self.assertEqual(files, sorted(set(files)))
        for path in files:
            item = ROOT / path
            self.assertTrue(item.is_file() and not item.is_symlink(), path)
        for filename in ("README.md", "README.zh-CN.md"):
            body = (ROOT / filename).read_text()
            self.assertEqual(re.findall(r"https://github[.]com/[^ ]+?[.]git\b", body),
                             ["https://github.com/fanshengzhe97/open-ai-bridge.git"])
            self.assertIn("--dispatch-only", body)
            self.assertIn("--no-dispatch", body)

    def test_first_handoff_keeps_its_scope_through_troubleshooting(self):
        docs = ROOT / "docs"
        config = (docs / "configuration.md").read_text()
        troubleshooting = (docs / "troubleshooting.md").read_text()
        self.assertIn("configuration.md#workspaces-and-identity", troubleshooting)
        self.assertIn("bind --future-only", troubleshooting)
        self.assertIn('"$B" project add demo --no-project', config)
        # Inspect every manual bind example, including ones that might silently
        # restore the broader default while trying to supply a missing ID.
        examples = re.findall(r'''"\$B" -p demo --as '(\w+)@wsl:ID' bind([^\n`]*)''', config)
        self.assertCountEqual(examples, [(client, " --future-only") for client in ("codex", "antigravity")])
        for client, _ in examples:
            self.assertIn(f'"$B" -p demo project candidates {client} --recent', config)

        version = __version__.replace("rc", "-rc.")
        self.assertIn(f"`{__version__}`", config)
        self.assertIn(f"## {version}\n", (ROOT / "CHANGELOG.md").read_text())
        for name in ("README.md", "README.zh-CN.md"):
            body = (ROOT / name).read_text()
            with self.subTest(readme=name):
                self.assertIn(f"--branch v{version} --single-branch", body)
                self.assertIn(f"`{__version__}`", body)
                self.assertIn(f"umask 077 && python3 -m zipfile -e ai-bridge-{version}.zip .", body)
                self.assertIn(f"cd ai-bridge-{version} && chmod u+x ai-bridge install.sh scripts/dispatch.py", body)
                self.assertIn('"$HOME/.ai-shared/ai-bridge/ai-bridge" bind demo --future-only', body)
                self.assertIn("docs/troubleshooting.md", body)
                self.assertRegex(body, r'`#tb [^`\n]*"\$HOME/\.ai-shared/ai-bridge/ai-bridge" -p demo resume[^`\n]*`')
