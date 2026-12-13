"""Exercise the checkout entrypoint with temporary, synthetic client homes."""
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
CANARY = "sensitive-smoke-marker"


class CliSmokeTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.home, self.state = root / "home", root / "state"
        self.config = root / "project.toml"
        self.config.write_text(f"""version = 1
project = "sample"
state_dir = "{self.state}"
roots = ["/work/demo"]
include = ["antigravity@wsl:ag"]
[homes]
wsl = "{self.home}"
""", encoding="utf-8")

        def log(path, *rows):
            path = self.home / path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

        def prompt(body):
            return {"type": "response_item", "payload": {"type": "message", "role": "user",
                    "content": [{"type": "input_text", "text": body}]}}

        log(".codex/sessions/rollout-demo.jsonl",
            {"type": "session_meta", "payload": {"id": "demo", "cwd": "/work/demo"}},
            prompt("验证结果甲"), prompt("验证结果 password=" + CANARY))
        log(".codex/sessions/rollout-other.jsonl",
            {"type": "session_meta", "payload": {"id": "other", "cwd": "/work/demo-other"}},
            prompt("验证结果" + CANARY))
        log(".gemini/antigravity/brain/ag/.system_generated/logs/transcript.jsonl",
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "验证结果乙"},
            {"type": "TOOL_RESULT", "source": "MODEL", "status": "DONE", "content": CANARY})

    def cli(self, *args, stdin="", error=False, compact=False):
        result = subprocess.run(["./ai-bridge", "-c", self.config, *args], cwd=ROOT,
                                env={**os.environ, "HOME": str(self.home), "AI_BRIDGE_HOME": ""}, input=stdin,
                                capture_output=True, encoding="utf-8", timeout=15)
        self.assertNotIn(CANARY, result.stdout + result.stderr)
        self.assertEqual(result.returncode, 2 if error else 0, result.stderr)
        if error:
            self.assertEqual(result.stdout, "")
            return
        data = json.loads(result.stdout)
        if compact:
            self.assertEqual(result.stdout, json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n")
        return data

    def test_unregistered_profile_has_no_implicit_binding(self):
        self.cli("resume", error=True)
        self.cli("bind", error=True)
        self.assertFalse(self.state.exists())

    def test_compact_only_hoists_a_shared_source_and_keeps_precise_timestamps(self):
        path = self.home / ".gemini/antigravity/brain/ag/.system_generated/logs/transcript.jsonl"
        with path.open("a") as stream:
            for i, stamp in enumerate(("2026-01-01T01:00:00Z", "2026-01-01T01:00:00.012345Z")):
                print(json.dumps(dict(type="PLANNER_RESPONSE", source="MODEL", status="DONE",
                                      created_at=stamp, content=f"摘要 {i}" + "实"*400)), file=stream)
        for args in (("search", "摘要"),):
            default = self.cli(*args)
            short = self.cli(*args, "--compact", compact=True)
            self.assertNotIn("source", default)
            self.assertEqual(short.pop("source"), "antigravity@wsl:ag")
            self.assertEqual(len(short["results"]), 2)
            for row in short["results"]:
                self.assertNotIn("source", row)
                row["source"] = "antigravity@wsl:ag"
                self.assertIn("01:00:00", row["at"])
                self.assertIn("expand_ref", row)
            self.assertEqual(short, default)
        for args in (("search", "验证结果"), ("search", "验证结果", "--limit", "1"),
                     ("search", "不存在")):
            self.assertEqual(self.cli(*args, "--compact"), self.cli(*args))

    def test_bad_queries_never_create_state(self):
        for term in ("   ", "password=" + CANARY, "你" * 43):
            self.cli("search", term, error=True)
            self.assertFalse(self.state.exists())

    def test_roundtrip(self):
        self.assertEqual(self.cli("project", "plan")["sources"], {"codex": 1, "antigravity": 1})
        self.assertFalse(self.state.exists())

        self.assertEqual(self.cli("project", "sync")["added"], 3)
        self.assertEqual(self.cli("project", "sync")["unchanged"], 2)
        results = self.cli("search", "验证结果")["results"]
        self.assertEqual({r["excerpt"] for r in results}, {"验证结果甲", "验证结果乙", "验证结果 password=[REDACTED]"})
        cached = self.cli("search", "验证", "--from", "codex", "--cached", "--limit", "1")
        self.assertEqual([r["source"] for r in cached["results"]], ["codex@wsl:demo"])

        for db in (self.state / "sample").glob("*.sqlite3"):
            self.assertNotIn(CANARY.encode(), db.read_bytes())

    def test_empty_results_distinguish_missing_sources_and_stale_hits(self):
        self.assertEqual(self.cli("project", "plan")["sources"], {"codex": 1, "antigravity": 1})
        self.assertIn("关键词", self.cli("search", "测试", "--from", "antigravity")["empty_reason"])
        self.assertIn("关键词", self.cli("search", "不存在", "--from", "codex")["empty_reason"])
        (self.home / ".codex/sessions/rollout-demo.jsonl").unlink()
        stale = self.cli("search", "验证结果", "--cached", "--from", "codex")
        self.assertEqual(stale["stale_matches"], 1)
        self.assertIn("过期", stale["empty_reason"])
        self.assertIn("没有", self.cli("search", "测试", "--from", "codex")["empty_reason"])
