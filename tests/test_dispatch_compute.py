"""Compute limits apply to isolated Codex homes without importing host instructions."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from ai_bridge.dispatch.compute import END, START, read_compute_rules
from ai_bridge.dispatch.env import rollout_audit, validate_extra_toml

ROOT = Path(__file__).resolve().parents[1]
BODY = '- Only short local tests.\n- 远端用授权集群或测试平台，路径 "C:\\data"。'


class ComputeRulesTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.host = self.root / ".codex" / "AGENTS.md"
        self.host.parent.mkdir()
        self.ws = self.root / "workspace"
        self.ws.mkdir()
        (self.ws / "test.txt").write_text("fixture")
        (self.ws / "AGENTS.md").write_text(f"{START}\n- PROJECT_SECRET\n{END}")
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root),
            "CODEX_HOME": str(self.ws),
            "AI_BRIDGE_DISPATCH_HOME": str(self.root / "state"),
            "AI_BRIDGE_CODEX_BIN": str(ROOT / "tests/fake_codex_app_server.py"),
            "AI_BRIDGE_CODEX_AUTH": str(self.root / "no_auth"),
        }))

    def write_rules(self, body=BODY):
        self.host.write_text(f"HOST_SECRET\n{START}\n{body}\n{END}\nAFTER_SECRET\n", encoding="utf-8")
        self.host.chmod(0o644)
        return read_compute_rules()

    def launch(self, *args, success=True):
        proc = subprocess.run(
            [sys.executable, "-IB", str(ROOT / "scripts/dispatch.py"), *args],
            cwd=self.ws, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(proc.returncode, 0 if success else 2, proc.stdout + proc.stderr)
        return proc

    def run_first(self, *flags, success=True):
        return self.launch(
            "run", "--project", "p", "--owner", "owner", "--task-id", "task",
            "--attempt-id", "one", "--goal", "fixture", "--cwd", str(self.ws),
            "--reuse-thread", *flags, success=success,
        )

    def check_attempt(self, name, expected):
        attempt = self.root / "state/tasks/task/attempts" / name
        home = attempt / "codex_home"
        cfg = tomllib.loads((home / "config.toml").read_text())
        self.assertEqual(cfg.get("developer_instructions"), expected or None)
        self.assertFalse(cfg["features"]["memories"])
        self.assertFalse((home / "AGENTS.md").exists())
        self.assertFalse((home / "auth.json").is_symlink())
        for item in ("config.toml", "../spec.json", "../state.json", "../result.json"):
            text = (home / item).read_text()
            for secret in ("HOST_SECRET", "AFTER_SECRET", "PROJECT_SECRET"):
                self.assertNotIn(secret, text)
            if item != "config.toml":
                self.assertNotIn("Only short local tests", text)
        result = json.loads((attempt / "result.json").read_text())
        self.assertEqual(result["status"], "completed")
        audit = result["rollout_audit"]
        digest = hashlib.sha256(expected.encode()).hexdigest() if expected else None
        self.assertEqual(audit["compute_rules_sha256"], digest)
        # The fake server does not echo developer messages, so configured != observed.
        self.assertIsNone(audit["compute_rules_seen_in"])
        return result

    def test_unmarked_host_and_project_are_not_sources(self):
        self.assertEqual(read_compute_rules(), "")
        self.host.write_text("HOST_SECRET\n# 科研算力与数据纪律\n- unmarked, example: " + START)
        self.run_first()
        self.check_attempt("one", "")

    def test_unsafe_and_malformed_blocks_do_not_export(self):
        self.host.symlink_to(self.ws / "AGENTS.md")
        self.assertEqual(read_compute_rules(), "")
        self.host.unlink()
        self.write_rules()
        self.host.chmod(0o666)
        with self.assertRaises(ValueError):
            read_compute_rules()
        self.host.chmod(0o600)
        for text in (START, END, END + "\n" + START, f"{START}\n{END}",
                     f"{START}\n- x\n{END}\n{START}\n- y\n{END}",
                     f"{START}\n- x\n# unrelated\n- secret\n{END}",
                     f"{START}\n- {'测' * 700}\n{END}"):
            with self.subTest(text=text[:40]):
                self.host.write_text(text)
                with self.assertRaises(ValueError):
                    read_compute_rules()
        self.run_first(success=False)
        self.assertFalse((self.root / "state/tasks/task/attempts/one").exists())

    def test_start_and_resume_read_current_user_block(self):
        original = self.write_rules()
        self.assertEqual(original.split("\n", 1)[1], BODY)
        self.run_first("--allow-subagents", "--extra-rules", "Caller text")
        first = self.check_attempt("one", original)
        latest = self.write_rules(BODY + "\n- New limit")
        self.launch("resume", "--task-id", "task", "--from-attempt", "one",
                    "--new-attempt-id", "two", "--extra-instruction", "follow up")
        second = self.check_attempt("two", latest)
        self.assertEqual(first["thread_id"], second["thread_id"])
        self.check_attempt("one", original)

    def test_blind_only_gets_the_explicit_block(self):
        limits = self.write_rules()
        self.run_first("--blind-review")
        result = self.check_attempt("one", limits)
        self.assertFalse(result["model_info"]["allow_subagents"])
        self.assertFalse(result["rollout_audit"]["agents_md_injected"])

    def test_extra_toml_cannot_supply_instructions(self):
        with self.assertRaisesRegex(ValueError, "developer_instructions"):
            validate_extra_toml('developer_instructions = "caller"')

    def test_audit_does_not_confuse_expected_limits_and_global_injection(self):
        limits = self.write_rules()
        path = self.root / "rollout-test123.jsonl"
        for role, message, seen, leaked in (
            ("developer", limits, True, False),
            ("user", limits, False, False),
            ("assistant", limits, False, False),
            ("developer", limits + "\nprivate", False, True),
            ("developer", limits + "\n# AGENTS.md", False, True),
            ("developer", limits.replace("测试平台", "other"), False, True),
            ("user", "# AGENTS.md instructions for /example\n" + limits, False, True),
            ("developer", "<INSTRUCTIONS>private</INSTRUCTIONS>", False, True),
            ("user", "<INSTRUCTIONS>private</INSTRUCTIONS>", False, True),
            ("developer", START + "\n- unapproved", False, True),
            ("developer", "An ordinary reference to a compute cluster.", False, False),
        ):
            with self.subTest(role=role, seen=seen, leaked=leaked):
                path.write_text(json.dumps({"type": "response_item", "payload": {
                    "type": "message", "role": role, "content": [{"text": message}]}}))
                data = rollout_audit(self.root, "test123", compute_rules=limits)
                self.assertEqual(data["compute_rules_seen_in"], "attempt" if seen else None)
                self.assertEqual(data["agents_md_injected"], leaked)

    @staticmethod
    def message(text, role="developer"):
        return json.dumps({"type": "response_item", "payload": {
            "type": "message", "role": role, "content": [{"text": text}]}}) + "\n"

    def test_resume_distinguishes_history_from_reinjection_and_drift(self):
        old = self.write_rules()
        current = self.write_rules(BODY + "\n- New limit")
        path = self.root / "rollout-test123.jsonl"
        prefix = self.message(old)
        path.write_text(prefix)
        kwargs = dict(since_byte_offset=len(prefix.encode()),
                      prior_compute_hashes=frozenset([hashlib.sha256(old.encode()).hexdigest()]))
        history = rollout_audit(self.root, "test123", compute_rules=old, **kwargs)
        self.assertEqual(history["compute_rules_seen_in"], "history")
        for suffix, observed, leaked in (
            ("", None, False),
            (self.message(current), "attempt", False),
            (self.message(old), None, True),
            (self.message(current) + self.message(f"{START}\n- unrelated\n{END}"), "attempt", True),
        ):
            with self.subTest(observed=observed, leaked=leaked):
                path.write_text(prefix + suffix)
                audit = rollout_audit(self.root, "test123", compute_rules=current, **kwargs)
                self.assertEqual(audit["compute_rules_seen_in"], observed)
                self.assertEqual(audit["agents_md_injected"], leaked)

    def test_child_coverage_includes_fork_prefix_and_excludes_echoes(self):
        limits = self.write_rules()
        (self.root / "rollout-root.jsonl").write_text(self.message(limits))
        for child, parent, forked, role in (
            ("a", "root", False, "developer"), ("b", "root", True, "developer"),
            ("c", "a", False, "assistant"), ("d", "other", False, "developer"),
        ):
            spawn = {"thread_spawn": {"parent_thread_id": parent, "depth": 1 if parent == "root" else 2}}
            meta = json.dumps({"type": "session_meta", "payload": {
                "id": child, "source": {"subagent": spawn}}}) + "\n"
            if forked:
                meta += json.dumps({"type": "session_meta", "payload": {"id": parent}}) + "\n"
            (self.root / f"rollout-{child}.jsonl").write_text(meta + self.message(limits, role))
        audit = rollout_audit(self.root, "root", compute_rules=limits)
        self.assertEqual(audit["spawned_subagent_count"], 3)
        self.assertEqual(audit["subagents_with_compute_rules"], 2)
