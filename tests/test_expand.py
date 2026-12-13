import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ai_bridge.cli import _parser, _run
from ai_bridge.index import expand, search, sync
from ai_bridge.scope import Project


class ExpandTests(TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.cfg = self.home / "profile.toml"
        self.cfg.write_text(f'''version = 1
project = "example"
state_dir = "{self.home}/state"
include = ["antigravity@wsl:demo"]
[homes]
wsl = "{self.home}"
''')
        self.p = Project.load(self.cfg)
        self.log = self.home / ".gemini/antigravity/brain/demo/.system_generated/logs/transcript.jsonl"
        self.log.parent.mkdir(parents=True)
        self.text = "🌆样本A" * 215 + "结论在这里" + "结束🧪Z" * 231
        self.write(self.text)
        sync(self.p)

    def write(self, text):
        row = dict(type="USER_INPUT", source="USER_EXPLICIT", status="DONE",
                   created_at="2026-12-01T12:00:00Z", content=text)
        self.log.write_text(json.dumps(row, ensure_ascii=False) + "\n")

    def ref(self):
        return search(self.p, "结论在这里")["results"][0]["expand_ref"]

    def test_windows_roundtrip_without_extra_imports(self):
        ref = self.ref()
        args = _parser().parse_args(["-c", str(self.cfg), "expand", ref])
        with patch("ai_bridge.index.sync", side_effect=AssertionError()):
            center = _run(args)["result"]
        self.assertIn("结论在这里", center["excerpt"])
        self.assertEqual(center["source"], "antigravity@wsl:demo")
        self.assertEqual(center["role"], "user")
        self.assertIn("next_ref", center)
        self.assertIn("previous_ref", center)
        whole = center["excerpt"]
        for field in ("previous_ref", "next_ref"):
            part = center
            for _ in range(8):
                if field not in part:
                    break
                part = expand(self.p, part[field])["result"]
                self.assertLessEqual(len(part["excerpt"].encode()), 1200)
                whole = (part["excerpt"] + whole if field == "previous_ref" else whole + part["excerpt"])
        self.assertEqual(whole, self.text)

    def test_unicode_case_matching_preserves_the_original_offset(self):
        for prefix, token, query in (("前言" * 300, "µm晶圆", "μm晶圆"),
                                     ("İstanbul " * 40, "结论在此", "结论在此")):
            self.write(prefix + token + "尾" * 600)
            sync(self.p)
            row = search(self.p, query, budget=480)["results"][0]
            self.assertIn(token, row["excerpt"])
            self.assertLessEqual(len(row["excerpt"].encode()), 160)
            self.assertIn(token, expand(self.p, row["expand_ref"])["result"]["excerpt"])

    def test_first_match_and_tiny_messages(self):
        msg = search(self.p, "样本A", "antigravity")["results"][0]
        expanded = expand(self.p, msg["expand_ref"])["result"]
        self.assertTrue(expanded["excerpt"].startswith(msg["excerpt"]))
        self.assertNotIn("previous_ref", expanded)
        self.write("短文本")
        sync(self.p)
        self.assertNotIn("expand_ref", search(self.p, "短文本")["results"][0])

    def test_match_at_end_keeps_entire_reply_when_within_byte_budget(self):
        # The final receipt is a common search term for a short desktop reply.
        for prefix in ("甲" * 50, "🍊" * 37 + "ab", "x" * 150):
            body = prefix + "BR12345678"
            self.assertEqual(len(body.encode()), 160)
            self.write(body)
            sync(self.p)
            hit, = search(self.p, "BR12345678", budget=480)["results"]
            self.assertEqual(hit["excerpt"], body)
            self.assertNotIn("expand_ref", hit)
            self.write("+" + body)
            sync(self.p)
            hit, = search(self.p, "BR12345678", budget=480)["results"]
            self.assertLessEqual(len(hit["excerpt"].encode()), 160)
            self.assertTrue(hit["excerpt"].endswith("BR12345678"))
            self.assertIn("expand_ref", hit)

    def test_changed_and_reused_rows_never_expand(self):
        ref = self.ref()
        self.write("another message")
        with self.assertRaises(ValueError):
            expand(self.p, ref)
        sync(self.p, rebuild=True)
        with self.assertRaises(ValueError):
            expand(self.p, ref)

    def test_policy_and_replacement(self):
        ref = self.ref()
        alt = Project.parse(self.cfg.read_text().replace("example", "other"))
        sync(alt)
        with self.assertRaises(ValueError):
            expand(alt, ref)
        self.log.with_name("transcript_full.jsonl").write_text("{}\n")
        with self.assertRaises(ValueError):
            expand(self.p, ref)

    def test_input_is_not_a_path_or_sql(self):
        for value in ("", "../user", "1 or 1", "ffffffffffffffff.n0.0123456789abcdef",
                      "0.n0.0000000000000000", self.ref()[:-2], self.ref().replace(".n", ".p")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                expand(self.p, value)
