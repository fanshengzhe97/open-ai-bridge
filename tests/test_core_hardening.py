"""Regression tests for core cross-platform hardening fixes (M1-M6)."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from ai_bridge import binding, bookmarks, model, scope, store
from ai_bridge.adapters import codex, snapshot
from ai_bridge.dispatch import env as disp_env
from ai_bridge.dispatch import protocol, rpc

ROOT = Path(__file__).resolve().parents[1]


class TestCoreHardening(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_m1_damaged_final_verdict_revision_never_falls_back_to_earlier_pass(self):
        earlier_pass = (
            '```json\n'
            '{"worker_verdict": "PASS", "summary": "initial ok", "evidence": ["a"], "key_findings": ["k1"]}\n'
            '```\n\nWait, found a critical bug:\n\n'
        )
        # Control 1: complete closed revision returns FAIL
        complete_fail = earlier_pass + (
            '```json\n'
            '{"worker_verdict": "FAIL", "summary": "actual bug", "evidence": ["b"], "key_findings": ["k2"]}\n'
            '```\n'
        )
        res_ok = protocol.parse_worker_structured_output(complete_fail)
        self.assertTrue(res_ok["parsed"])
        self.assertEqual(res_ok["worker_verdict"], "FAIL")

        # Control 2: unrelated non-verdict closed JSON after PASS still returns PASS
        unrelated_after = earlier_pass + '```json\n{"example_config": true}\n```\n'
        res_unrel = protocol.parse_worker_structured_output(unrelated_after)
        self.assertTrue(res_unrel["parsed"])
        self.assertEqual(res_unrel["worker_verdict"], "PASS")

        # Space between fence and json, tilde fence: must parse revised FAIL (never stale PASS)
        spaced_fail = earlier_pass + (
            '``` json\n'
            '{"worker_verdict": "FAIL", "summary": "spaced fence bug", "evidence": ["c"], "key_findings": ["k3"]}\n'
            '```\n'
        )
        res_spaced = protocol.parse_worker_structured_output(spaced_fail)
        self.assertTrue(res_spaced["parsed"])
        self.assertEqual(res_spaced["worker_verdict"], "FAIL")

        tilde_fail = earlier_pass + (
            '~~~json\n'
            '{"worker_verdict": "FAIL", "summary": "tilde fence bug", "evidence": ["d"], "key_findings": ["k4"]}\n'
            '~~~\n'
        )
        res_tilde = protocol.parse_worker_structured_output(tilde_fail)
        self.assertTrue(res_tilde["parsed"])
        self.assertEqual(res_tilde["worker_verdict"], "FAIL")

        # Damaged final revisions must NEVER fall back to earlier PASS
        cases = {
            "truncated": earlier_pass + '```json\n{"worker_verdict": "FAIL", "summary": "cut off',
            "truncated_at_verdict_key": earlier_pass + '```json\n{"summary": "failed", "worker_verdict"',
            "truncated_mid_verdict_key": earlier_pass + '```json\n{"summary": "failed", "worker_verd',
            "unfenced_truncated_revision": earlier_pass + '{"worker_verdict": "FAIL", "summary": "cut',
            "unclosed_fence": earlier_pass + (
                '```json\n'
                '{"worker_verdict": "FAIL", "summary": "unclosed", "evidence": [], "key_findings": []}\n'
            ),
            "trailing_comma": earlier_pass + (
                '```json\n'
                '{"worker_verdict": "FAIL", "summary": "bad comma", "evidence": [], "key_findings": [],}\n'
                '```\n'
            ),
        }
        for name, text in cases.items():
            with self.subTest(case=name):
                parsed = protocol.parse_worker_structured_output(text)
                self.assertFalse(parsed["parsed"])
                self.assertEqual(parsed["worker_verdict"], "INCOMPLETE")

        # Anti-regression: valid unrelated JSON mentioning "worker_verdict" inside arrays/strings
        # must NEVER invalidate an earlier complete PASS or FAIL (fenced or unfenced).
        for base_verdict in ("PASS", "FAIL"):
            base_block = (
                f'```json\n{{"worker_verdict": "{base_verdict}", "summary": "done", '
                f'"evidence": ["e"], "key_findings": ["k"]}}\n```\n\n'
            )
            for label, trailer in (
                ("fenced_fields_list", '```json\n{"fields": ["worker_verdict", "summary"]}\n```\n'),
                ("unfenced_fields_list", 'Schema reference: {"fields": ["worker_verdict", "summary"]}\n'),
                ("prose_brace_and_json", 'Note {not json} and {"note": "see {broken"}\n'),
            ):
                with self.subTest(base_verdict=base_verdict, trailer=label):
                    res = protocol.parse_worker_structured_output(base_block + trailer)
                    self.assertTrue(res["parsed"], res)
                    self.assertEqual(res["worker_verdict"], base_verdict)

        # Property sweep: character-by-character truncation across EVERY key position and field order
        verdict_last = '{"summary":"tests failed","evidence":["e"],"key_findings":["k"],"worker_verdict":"FAIL"}'
        verdict_first = '{"worker_verdict":"FAIL","summary":"tests failed","evidence":["e"],"key_findings":["k"]}'
        for order_name, payload_str in (("verdict_last", verdict_last), ("verdict_first", verdict_first)):
            # Start from first letter of first key (index 2: '{"s' or '{"w') up to len-1
            for cut in range(3, len(payload_str)):
                frag = payload_str[:cut]
                for mode, candidate_text in (
                    ("fenced", earlier_pass + f"```json\n{frag}"),
                    ("unfenced", earlier_pass + frag),
                ):
                    with self.subTest(order=order_name, mode=mode, cut=cut):
                        res = protocol.parse_worker_structured_output(candidate_text)
                        self.assertFalse(res["parsed"], f"cut={cut} frag={frag!r} -> {res}")
                        self.assertEqual(res["worker_verdict"], "INCOMPLETE")

    def test_m3_extra_toml_placed_before_features_and_keeps_top_level(self):
        ch = self.root / "codex_home"
        disp_env.build_codex_home(
            ch,
            model="fixture-model",
            effort="low",
            auth_source=self.root / "missing_auth.json",
            extra_toml='model_verbosity = "low"\n\n[shell_environment_policy]\ninherit = "core"\n',
        )
        cfg = tomllib.loads((ch / "config.toml").read_text(encoding="utf-8"))
        self.assertEqual(cfg["model"], "fixture-model")
        self.assertEqual(cfg["model_verbosity"], "low")
        self.assertEqual(cfg["shell_environment_policy"], {"inherit": "core"})
        self.assertEqual(cfg["features"], {"memories": False, "external_agent_memory_import": False})

    def test_m4_rapid_same_size_rewrites_invalidate_codex_and_snapshot_caches(self):
        # 1. Codex rollout header cache: 30 rapid same-length in-place rewrites
        home = self.root / "home"
        logs = home / ".codex/sessions"
        logs.mkdir(parents=True)
        path = logs / "rollout-rapid.jsonl"
        for i in range(30):
            target_cwd = f"/w{i:02d}"
            path.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "rapid", "cwd": target_cwd}}),
                encoding="utf-8",
            )
            with snapshot.metadata_request():
                got1 = [s.workspace for s in codex.discover(home, "wsl", accept=lambda s: True)]
                self.assertEqual(got1, [target_cwd])
                next_cwd = f"/x{i:02d}"
                path.write_text(
                    json.dumps({"type": "session_meta", "payload": {"id": "rapid", "cwd": next_cwd}}),
                    encoding="utf-8",
                )
                got2 = [s.workspace for s in codex.discover(home, "wsl", accept=lambda s: True)]
                self.assertEqual(got2, [next_cwd])
        path.unlink()

        # 1b. Long (>64 KiB) Codex rollout header: 30 rapid same-length in-place rewrites
        long_path = logs / "rollout-long.jsonl"
        padding = "x" * 70000
        for i in range(30):
            target_cwd = f"/l{i:02d}"
            long_path.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "long", "pad": padding, "cwd": target_cwd}}) + "\n",
                encoding="utf-8",
            )
            with snapshot.metadata_request():
                got1 = [s.workspace for s in codex.discover(home, "wsl", accept=lambda s: s.session == "long")]
                self.assertEqual(got1, [target_cwd])
                next_cwd = f"/m{i:02d}"
                long_path.write_text(
                    json.dumps({"type": "session_meta", "payload": {"id": "long", "pad": padding, "cwd": next_cwd}}) + "\n",
                    encoding="utf-8",
                )
                got2 = [s.workspace for s in codex.discover(home, "wsl", accept=lambda s: s.session == "long")]
                self.assertEqual(got2, [next_cwd])
        long_path.unlink()

        # 2. SQLite snapshot cache: 30 rapid same-size UPDATEs within one metadata_request
        db_path = self.root / "meta.sqlite"
        with closing(sqlite3.connect(db_path)) as live:
            live.execute("CREATE TABLE demo(value INTEGER)")
            live.execute("INSERT INTO demo VALUES (0)")
            live.commit()
            with snapshot.metadata_request():
                for n in range(1, 31):
                    live.execute("UPDATE demo SET value=?", (n,))
                    live.commit()
                    with snapshot.metadata_copy(db_path) as copy_db:
                        self.assertIsNotNone(copy_db)
                        self.assertEqual(copy_db.execute("SELECT value FROM demo").fetchone()[0], n)

    def test_m5_reject_unsupported_schema_version(self):
        ws = self.root / "ws"
        ws.mkdir()
        with self.assertRaisesRegex(ValueError, "schema_version"):
            protocol.TaskSpec.from_dict({
                "schema_version": "dispatch.v999",
                "project": "p",
                "owner": "o",
                "task_id": "t-ver",
                "attempt_id": "a01",
                "goal": "g",
                "cwd": str(ws),
            })
        # Omitted schema_version still defaults to dispatch.v1
        spec = protocol.TaskSpec.from_dict({
            "project": "p",
            "owner": "o",
            "task_id": "t-ver-ok",
            "attempt_id": "a01",
            "goal": "g",
            "cwd": str(ws),
        })
        self.assertEqual(spec.schema_version, protocol.SCHEMA_VERSION)

    def test_m6_atomic_write_enforces_256kib_limit_before_mutating_disk(self):
        state_dir = self.root / "state"
        state_dir.mkdir(mode=0o700)
        target = state_dir / "binding.json"
        initial = b'{"version":3,"ok":true}'
        store.atomic_write(target, initial, None)
        oversized = b"x" * (256 * 1024 + 1)
        with self.assertRaisesRegex(ValueError, "过大"):
            store.atomic_write(target, oversized, initial)
        self.assertEqual(store.read_private(target), initial)

    def test_m2_install_rollback_preserves_concurrent_hook_edits_and_restores_legacy_skill(self):
        # Verify legacy skill rollback via --no-hooks (works across Linux and macOS)
        # and concurrent hooks.json edit preservation when hooks are enabled.
        home = self.root / "inst_home"
        home.mkdir(mode=0o700)
        fake_bin = self.root / "fake_bin"
        fake_bin.mkdir()
        hook_file = home / ".codex/hooks.json"
        concurrent_marker = self.root / "inject_concurrent"

        fake_py = fake_bin / "python3"
        fake_py.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "${1:-}" == "-m" && "${2:-}" == "pip" && "${3:-}" == "install" ]]; then\n'
            f'  if [[ -f "{concurrent_marker}" ]]; then\n'
            f'    "{sys.executable}" -c \'import json, pathlib; p = pathlib.Path("{hook_file}"); '
            'd = json.loads(p.read_text()); d.setdefault("hooks", {})["SessionStart"] = [{"matcher": "^custom$", "hooks": []}]; '
            "p.write_text(json.dumps(d) + \"\\n\")'\n"
            "  fi\n"
            '  echo "simulated pip failure" >&2\n'
            "  exit 17\n"
            "fi\n"
            f'exec "{sys.executable}" "$@"\n',
            encoding="utf-8",
        )
        fake_py.chmod(0o755)
        env = {"HOME": str(home), "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"}

        # 1. Legacy Codex skill layout must be restored on --pip failure
        legacy_dir = home / ".codex/skills/ai-bridge"
        legacy_dir.mkdir(parents=True, mode=0o700)
        src_skill = ROOT / "skills/ai-bridge/SKILL.md"
        (legacy_dir / "SKILL.md").symlink_to(src_skill)
        r_leg = subprocess.run(
            [str(ROOT / "install.sh"), "--client", "codex", "--no-hooks", "--pip"],
            env=env, text=True, capture_output=True,
        )
        self.assertEqual(r_leg.returncode, 17, r_leg.stdout + r_leg.stderr)
        self.assertFalse(legacy_dir.is_symlink(), "legacy directory was not restored on rollback")
        self.assertTrue(legacy_dir.is_dir())
        self.assertTrue((legacy_dir / "SKILL.md").is_symlink())
        self.assertEqual((legacy_dir / "SKILL.md").readlink(), src_skill)

        # 2. Concurrent hooks.json edit during --pip failure must NOT be overwritten or deleted
        # (On main before macOS hook-python support, install.sh requires /usr/bin/python3 >= 3.11)
        usr_py_ok = subprocess.run(
            ["/usr/bin/python3", "-c", "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        ).returncode == 0
        if usr_py_ok or sys.platform == "darwin" and "resolve_python" in (ROOT / "install.sh").read_text(encoding="utf-8"):
            concurrent_marker.write_text("1", encoding="utf-8")
            # Case 2a: hooks.json did not exist beforehand; concurrent editor adds SessionStart during pip
            r_miss = subprocess.run(
                [str(ROOT / "install.sh"), "--client", "codex", "--no-skill", "--pip"],
                env=env, text=True, capture_output=True,
            )
            self.assertEqual(r_miss.returncode, 17, r_miss.stdout + r_miss.stderr)
            self.assertTrue(hook_file.exists(), "rollback deleted hooks.json containing concurrent edit")
            data_miss = json.loads(hook_file.read_text(encoding="utf-8"))
            self.assertIn("SessionStart", data_miss.get("hooks", {}))
            self.assertNotIn("UserPromptSubmit", data_miss.get("hooks", {}))

            # Case 2b: hooks.json already existed with another entry; concurrent editor adds SessionStart during pip
            hook_file.write_text(json.dumps({"hooks": {"Stop": []}}) + "\n", encoding="utf-8")
            r_ex = subprocess.run(
                [str(ROOT / "install.sh"), "--client", "codex", "--no-skill", "--pip"],
                env=env, text=True, capture_output=True,
            )
            self.assertEqual(r_ex.returncode, 17, r_ex.stdout + r_ex.stderr)
            data_ex = json.loads(hook_file.read_text(encoding="utf-8"))
            self.assertEqual(data_ex["hooks"].get("Stop"), [])
            self.assertIn("SessionStart", data_ex["hooks"])
            self.assertNotIn("UserPromptSubmit", data_ex["hooks"])

            # Case 2c: paired snapshot recorded by hooks.py only for modified files,
            # and concurrent edits BEFORE hooks.py reads (between install.sh start and hooks.py)
            # are preserved across all 3 initial states (existing, already-configured, missing).
            from scripts import hooks as hooks_mod

            # 2c-1: hooks.py writes .snapshot.json when changed, and writes NO snapshot when unchanged
            snap_dir = self.root / "snap_verify"
            snap_dir.mkdir(mode=0o700)
            hook_file.write_text(json.dumps({"hooks": {"Stop": []}}) + "\n", encoding="utf-8")
            with patch.dict(os.environ, {"AI_BRIDGE_HOOK_SNAPSHOT_DIR": str(snap_dir)}, clear=False):
                hooks_mod.manage(home, "enable", client="codex")
            self.assertTrue((snap_dir / "codex.snapshot.json").is_file())
            snap_obj = json.loads((snap_dir / "codex.snapshot.json").read_text(encoding="utf-8"))
            self.assertEqual(snap_obj["pre_state"], "absent")
            (snap_dir / "codex.snapshot.json").unlink()
            # Re-running enable when already configured must NOT emit any snapshot
            with patch.dict(os.environ, {"AI_BRIDGE_HOOK_SNAPSHOT_DIR": str(snap_dir)}, clear=False):
                hooks_mod.manage(home, "enable", client="codex")
            self.assertFalse((snap_dir / "codex.snapshot.json").exists())

            # 2c-2: Full pre-read concurrent timing matrix via fake python3 wrapper:
            # inject SessionStart RIGHT BEFORE hooks.py enable runs (after install.sh preflight).
            pre_enable_mode = self.root / "pre_enable_mode"
            fake_py2 = fake_bin / "python3"
            fake_py2.write_text(
                "#!/usr/bin/env bash\n"
                'if [[ "${1:-}" == "-m" && "${2:-}" == "pip" && "${3:-}" == "install" ]]; then\n'
                '  echo "simulated pip failure" >&2\n'
                "  exit 17\n"
                "fi\n"
                'if [[ "${3:-}" == "enable" && "${2:-}" == */scripts/hooks.py && -f "' + str(pre_enable_mode) + '" ]]; then\n'
                f'  mode="$(cat "{pre_enable_mode}")"\n'
                f'  "{sys.executable}" -c \'import json, pathlib, sys; p = pathlib.Path(sys.argv[1]); mode = sys.argv[2]\n'
                'p.parent.mkdir(parents=True, exist_ok=True)\n'
                'd = json.loads(p.read_text()) if p.exists() else {"hooks": {}}\n'
                'd.setdefault("hooks", {})["SessionStart"] = [{"matcher": "^pre_enable$", "hooks": []}]\n'
                'p.write_text(json.dumps(d) + "\\n")\' ' + f'"{hook_file}" "$mode"\n'
                "fi\n"
                f'exec "{sys.executable}" "$@"\n',
                encoding="utf-8",
            )
            fake_py2.chmod(0o755)
            pre_enable_mode.write_text("inject", encoding="utf-8")

            # Scenario A: file existed with Stop; concurrent editor adds SessionStart before hooks.py reads
            hook_file.write_text(json.dumps({"hooks": {"Stop": []}}) + "\n", encoding="utf-8")
            r_a = subprocess.run(
                [str(ROOT / "install.sh"), "--client", "codex", "--no-skill", "--pip"],
                env=env, text=True, capture_output=True,
            )
            self.assertEqual(r_a.returncode, 17, r_a.stdout + r_a.stderr)
            da = json.loads(hook_file.read_text(encoding="utf-8"))
            self.assertEqual(da["hooks"].get("Stop"), [])
            self.assertIn("SessionStart", da["hooks"])
            self.assertNotIn("UserPromptSubmit", da["hooks"])

            # Scenario B: file existed with Stop AND bridge hook already configured;
            # concurrent editor adds SessionStart before hooks.py reads -> rollback is a strict no-op
            hook_file.write_text(json.dumps({"hooks": {"Stop": []}}) + "\n", encoding="utf-8")
            hooks_mod.manage(home, "enable", client="codex")
            r_b = subprocess.run(
                [str(ROOT / "install.sh"), "--client", "codex", "--no-skill", "--pip"],
                env=env, text=True, capture_output=True,
            )
            self.assertEqual(r_b.returncode, 17, r_b.stdout + r_b.stderr)
            db = json.loads(hook_file.read_text(encoding="utf-8"))
            self.assertEqual(db["hooks"].get("Stop"), [])
            self.assertIn("SessionStart", db["hooks"])
            self.assertIn("UserPromptSubmit", db["hooks"])

            # Scenario C: hooks.json did NOT exist initially; concurrent editor creates it with
            # SessionStart before hooks.py reads -> rollback must NOT delete hooks.json!
            hook_file.unlink()
            r_c = subprocess.run(
                [str(ROOT / "install.sh"), "--client", "codex", "--no-skill", "--pip"],
                env=env, text=True, capture_output=True,
            )
            self.assertEqual(r_c.returncode, 17, r_c.stdout + r_c.stderr)
            self.assertTrue(hook_file.exists(), "rollback deleted externally created hooks.json")
            dc = json.loads(hook_file.read_text(encoding="utf-8"))
            self.assertIn("SessionStart", dc["hooks"])
            self.assertNotIn("UserPromptSubmit", dc["hooks"])

            # Scenario D: hooks.json did NOT exist initially and NO concurrent edits -> rollback removes it cleanly
            pre_enable_mode.unlink()
            hook_file.unlink()
            r_d = subprocess.run(
                [str(ROOT / "install.sh"), "--client", "codex", "--no-skill", "--pip"],
                env=env, text=True, capture_output=True,
            )
            self.assertEqual(r_d.returncode, 17, r_d.stdout + r_d.stderr)
            self.assertFalse(hook_file.exists(), "rollback should remove newly created unmodified hooks.json")

    def test_m7_bookmarks_eligible_handles_spaces_unicode_and_mixed_dir_names(self):
        import unicodedata

        home = self.root / "bm_home"
        work = home / "work"
        work.mkdir(parents=True)
        for dirname in (
            "Workspace",
            "项目",
            "Workspace Lab",
            unicodedata.normalize("NFC", "Caf\u00e9"),
            unicodedata.normalize("NFD", "Caf\u00e9"),
            "Lab中文",
        ):
            root_path = str(work / dirname)
            proj = scope.Project(
                name="demo",
                directory=self.root / "state" / "demo",
                homes={"wsl": home},
                roots=frozenset({root_path}),
                selected=frozenset(),
                docs=(),
                policy="p",
            )
            with self.subTest(dirname=dirname):
                self.assertTrue(bookmarks.eligible(proj, "wsl", f"first proof {root_path}/train.py"))
                self.assertTrue(bookmarks.eligible(proj, "wsl", f"summary for {root_path}"))
                self.assertFalse(bookmarks.eligible(proj, "wsl", f"not a match {root_path}-copy"))
                self.assertFalse(bookmarks.eligible(proj, "wsl", f"not a match {root_path}2/a.py"))
                self.assertFalse(
                    bookmarks.eligible(proj, "wsl", f"compared {root_path} and {work}/other-proj/b.py")
                )

        # P2-02 regression: Workspace Lab must NEVER match Workspace Lab Copy (quoted or unquoted),
        # Lab① must NEVER match Lab1 (and vice versa), and on Linux ext4 NFC Café != NFD Cafe\u0301.
        ws_lab = work / "Workspace Lab"
        ws_lab_copy = work / "Workspace Lab Copy"
        ws_lab.mkdir()
        ws_lab_copy.mkdir()
        p_lab = scope.Project(
            name="lab", directory=self.root / "state" / "lab",
            homes={"wsl": home}, roots=frozenset({str(ws_lab)}),
            selected=frozenset(), docs=(), policy="p",
        )
        self.assertTrue(bookmarks.eligible(p_lab, "wsl", f'proof "{ws_lab}/train.py"'))
        self.assertFalse(bookmarks.eligible(p_lab, "wsl", f'proof "{ws_lab_copy}/train.py"'))
        self.assertFalse(bookmarks.eligible(p_lab, "wsl", f"proof {ws_lab_copy}/train.py"))
        self.assertFalse(bookmarks.eligible(p_lab, "wsl", f"proof {ws_lab_copy}"))

        lab_c = work / "Lab\u2460"
        lab_1 = work / "Lab1"
        p_c = scope.Project(
            name="c", directory=self.root / "state" / "c",
            homes={"wsl": home}, roots=frozenset({str(lab_c)}),
            selected=frozenset(), docs=(), policy="p",
        )
        p_1 = scope.Project(
            name="c1", directory=self.root / "state" / "c1",
            homes={"wsl": home}, roots=frozenset({str(lab_1)}),
            selected=frozenset(), docs=(), policy="p",
        )
        self.assertTrue(bookmarks.eligible(p_c, "wsl", f"proof {lab_c}/a.py"))
        self.assertFalse(bookmarks.eligible(p_c, "wsl", f"proof {lab_1}/a.py"))
        self.assertFalse(bookmarks.eligible(p_1, "wsl", f"proof {lab_c}/a.py"))

        nfc_path = str(work / unicodedata.normalize("NFC", "Caf\u00e9"))
        nfd_path = str(work / unicodedata.normalize("NFD", "Caf\u00e9"))
        p_nfc = scope.Project(
            name="nfc", directory=self.root / "state" / "nfc",
            homes={"wsl": home}, roots=frozenset({nfc_path}),
            selected=frozenset(), docs=(), policy="p",
        )
        with patch.object(sys, "platform", "linux"):
            self.assertTrue(bookmarks.eligible(p_nfc, "wsl", f"proof {nfc_path}/a.py"))
            self.assertFalse(bookmarks.eligible(p_nfc, "wsl", f"proof {nfd_path}/a.py"))

    def test_m8_dispatch_comments_missing_verdict_array_and_null_final_notification(self):
        earlier_pass = (
            '```json\n'
            '{"worker_verdict": "PASS", "summary": "tests PASS", "evidence": ["a"], "key_findings": ["k"]}\n'
            '```\n\nFinal revision:\n'
        )
        # P1-01: leading // or /* */ comment in damaged FAIL revision -> INCOMPLETE (never PASS)
        comment_fail = earlier_pass + (
            '```json\n{\n  // final result after tests\n'
            '  "worker_verdict": "FAIL", "summary": "tests FAIL", "evidence": ["note"], "key_findings": ["r"]}\n```\n'
        )
        block_comment_fail = earlier_pass + (
            '```json\n{/* note */ "worker_verdict": "FAIL", "summary": "tests FAIL", "evidence": [], "key_findings": []}\n```\n'
        )
        # P1-01: complete JSON missing worker_verdict but containing all sibling verdict keys -> INCOMPLETE
        missing_verdict = earlier_pass + (
            '```json\n{"summary": "tests FAIL", "evidence": ["note"], "key_findings": ["result"]}\n```\n'
        )
        for label, txt in (
            ("line_comment", comment_fail),
            ("block_comment", block_comment_fail),
            ("missing_verdict_key", missing_verdict),
        ):
            with self.subTest(case=label):
                res = protocol.parse_worker_structured_output(txt)
                self.assertFalse(res["parsed"], res)
                self.assertEqual(res["worker_verdict"], "INCOMPLETE")

        # P2-01: trailing top-level JSON array example [{"worker_verdict": "string"}] preserves PASS / FAIL
        for base_v in ("PASS", "FAIL"):
            base_block = (
                f'```json\n{{"worker_verdict": "{base_v}", "summary": "done", '
                f'"evidence": ["e"], "key_findings": ["k"]}}\n```\n\n'
            )
            for trailer in (
                '```json\n[{"worker_verdict":"string"}]\n```\n',
                'Example schema: [{"worker_verdict": "string"}]\n',
            ):
                with self.subTest(base=base_v, trailer=trailer[:20]):
                    res = protocol.parse_worker_structured_output(base_block + trailer)
                    self.assertTrue(res["parsed"], res)
                    self.assertEqual(res["worker_verdict"], base_v)

        # P1-02: extract_final_agent_text never falls back to earlier PASS when final_answer has null/missing text
        pass_json = json.dumps({"worker_verdict": "PASS", "summary": "ok", "evidence": [], "key_findings": []})
        def _note(phase, item_extra):
            item = {"type": "agentMessage", **item_extra}
            if phase is not None:
                item["phase"] = phase
            return {"msg": {"method": "item/completed", "params": {"threadId": "t1", "turnId": "u1", "item": item}}}

        self.assertEqual(
            rpc.extract_final_agent_text([_note(None, {"text": pass_json}), _note("final_answer", {"text": None})], "t1", "u1"),
            "",
        )
        self.assertEqual(
            rpc.extract_final_agent_text([_note(None, {"text": pass_json}), _note("final_answer", {})], "t1", "u1"),
            "",
        )
        self.assertEqual(
            rpc.extract_final_agent_text([_note("final_answer", {"text": pass_json}), _note("final_answer", {"text": None})], "t1", "u1"),
            "",
        )
        # Non-final commentary phase with null text does NOT overwrite a valid final_answer
        self.assertEqual(
            rpc.extract_final_agent_text([_note("final_answer", {"text": pass_json}), _note("commentary", {"text": None})], "t1", "u1"),
            pass_json,
        )

    def test_m9_hook_snapshot_failure_rolls_back_and_preserves_compact_entry(self):
        from scripts import hooks as hooks_mod

        home = self.root / "hook_tx_home"
        home.mkdir(mode=0o700)
        snap_dir = self.root / "hook_snaps"
        snap_dir.mkdir(mode=0o700)
        hook_file = home / ".codex/hooks.json"

        # 1. If snapshot write fails (ENOSPC), hooks.py immediately rolls back hooks.json in-memory
        hook_file.parent.mkdir(parents=True, mode=0o700)
        initial = json.dumps({"hooks": {"Stop": []}}, indent=2) + "\n"
        hook_file.write_text(initial, encoding="utf-8")
        with patch.dict(os.environ, {"AI_BRIDGE_HOOK_SNAPSHOT_DIR": str(snap_dir)}, clear=False), \
                patch.object(hooks_mod, "_record_change_snapshot", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                hooks_mod.manage(home, "enable", client="codex")
        self.assertEqual(hook_file.read_text(encoding="utf-8"), initial)

        # 2. Pre-existing legacy codex-compact entry + concurrent Stop edit: rollback_added removes ONLY UserPromptSubmit
        compact_cmd = f"/usr/bin/python3 -IB {hooks_mod.SCRIPT} codex-compact"
        with_compact = {
            "hooks": {
                "SessionStart": [{"matcher": "^compact$", "hooks": [{"type": "command", "command": compact_cmd, "timeout": 5}]}]
            }
        }
        hook_file.write_text(json.dumps(with_compact, indent=2) + "\n", encoding="utf-8")
        with patch.dict(os.environ, {"AI_BRIDGE_HOOK_SNAPSHOT_DIR": str(snap_dir)}, clear=False):
            hooks_mod.manage(home, "enable", client="codex")
        snap = json.loads((snap_dir / "codex.snapshot.json").read_text(encoding="utf-8"))
        self.assertEqual(snap["added_keys"], ["codex"])
        # Simulate concurrent Stop addition
        cur = json.loads(hook_file.read_text(encoding="utf-8"))
        cur["hooks"]["Stop"] = []
        hook_file.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")
        hooks_mod.rollback_added(home, "codex", snap["added_keys"])
        after = json.loads(hook_file.read_text(encoding="utf-8"))
        self.assertIn("SessionStart", after["hooks"])
        self.assertEqual(after["hooks"].get("Stop"), [])
        self.assertNotIn("UserPromptSubmit", after["hooks"])

    def test_m10_binding_origin_normalizes_equivalent_uris_and_keeps_legacy_compat(self):
        p = self.root / "log.jsonl"
        p.write_text("", encoding="utf-8")
        ws = self.root / "workspace"
        ws.mkdir()
        s_plain = model.Source("antigravity", "wsl", "s1", p, workspace=f"file://{ws}")
        s_slash = model.Source("antigravity", "wsl", "s1", p, workspace=f"file://{ws}/")
        s_local = model.Source("antigravity", "wsl", "s1", p, workspace=f"file://localhost{ws}")
        pct_ws = str(ws).replace("workspace", "%77orkspace")
        s_pct = model.Source("antigravity", "wsl", "s1", p, workspace=f"file://{pct_ws}")
        other = self.root / "other_ws"
        other.mkdir()
        s_other = model.Source("antigravity", "wsl", "s1", p, workspace=f"file://{other}")

        base = binding._origin(s_plain)
        self.assertEqual(binding._origin(s_slash), base)
        self.assertEqual(binding._origin(s_local), base)
        self.assertEqual(binding._origin(s_pct), base)
        self.assertNotEqual(binding._origin(s_other), base)
        self.assertNotEqual(binding._legacy_origin(s_plain), base)

    def test_m11_binding_origin_upgrade_migration_and_downgrade_compat(self):
        from tests.test_bridge import PairTests, sql

        f = PairTests()
        f.setUp()
        try:
            uri = f.work.as_uri()
            sql(f.adb, "UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id=?",
                (json.dumps([uri]), f.aid))
            # 1. Fresh bind stores BOTH legacy origin (for downgrade compat) and origin_canonical
            self.assertEqual(f.cli("bind", "--future-only", actor=f.a)["bound"], f.a)
            self.assertEqual(f.cli("bind", "--future-only", actor=f.c)["bound"], f.c)
            saved = json.loads(f.state.read_text(encoding="utf-8"))
            ag_end = saved["ends"]["antigravity"]
            src_ag = binding.Pair(scope.here(f.base / "config", f.work)).source("antigravity", f.aid)
            self.assertEqual(ag_end["origin"], binding._legacy_origin(src_ag))
            self.assertEqual(ag_end["origin_canonical"], binding._origin(src_ag))
            self.assertNotEqual(ag_end["origin"], ag_end["origin_canonical"])

            # 2. Malformed origin_canonical is rejected by Pair.__init__
            corrupt = json.loads(f.state.read_text(encoding="utf-8"))
            corrupt["ends"]["antigravity"]["origin_canonical"] = "not-sha256"
            f.state.write_text(json.dumps(corrupt), encoding="utf-8")
            with self.assertRaises(ValueError):
                binding.Pair(scope.here(f.base / "config", f.work))

            # 3. Legacy binding (only legacy origin, no origin_canonical) survives URI spelling changes
            # BEFORE any write, and migrates on repeat bind while keeping unchanged=True
            legacy = json.loads(json.dumps(saved))
            for end in legacy["ends"].values():
                end.pop("origin_canonical", None)
            f.state.write_text(json.dumps(legacy), encoding="utf-8")

            # Change URI to trailing slash BEFORE any new write -> read-only verification still succeeds
            sql(f.adb, "UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id=?",
                (json.dumps([uri + "/"]), f.aid))
            self.assertTrue(f.cli("status")["ready"])
            # Read-only status must not mutate binding.json
            self.assertNotIn("origin_canonical", json.loads(f.state.read_text(encoding="utf-8"))["ends"]["antigravity"])

            # Restore original URI, run ordinary repeat bind -> persists origin_canonical while unchanged=True
            sql(f.adb, "UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id=?",
                (json.dumps([uri]), f.aid))
            rebind = f.cli("bind", actor=f.a)
            self.assertTrue(rebind["unchanged"])
            migrated = json.loads(f.state.read_text(encoding="utf-8"))
            self.assertEqual(migrated["ends"]["antigravity"]["origin"], binding._legacy_origin(src_ag))
            self.assertEqual(migrated["ends"]["antigravity"]["origin_canonical"], binding._origin(src_ag))

            # Equivalent URIs (slash, localhost, percent-encoded) all pass after migration
            for variant in (
                uri + "/",
                uri.replace("file:///", "file://localhost/", 1),
                uri.replace("workspace", "%77orkspace"),
            ):
                sql(f.adb, "UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id=?",
                    (json.dumps([variant]), f.aid))
                self.assertTrue(f.cli("status")["ready"], msg=f"failed variant {variant}")

            # Sibling directory and symlink stay rejected and do not mutate binding.json
            sibling = f.work.with_name("Workspace Other")
            sibling.mkdir()
            sym = f.work.with_name("workspace-link")
            sym.symlink_to(f.work, target_is_directory=True)
            before = f.state.read_bytes()
            for bad in (sibling, sym):
                sql(f.adb, "UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id=?",
                    (json.dumps([bad.as_uri()]), f.aid))
                with self.assertRaises(ValueError, msg=f"should reject {bad}"):
                    binding.Pair(scope.here(f.base / "config", f.work)).verified("antigravity", f.aid)
            self.assertEqual(f.state.read_bytes(), before)
        finally:
            f.doCleanups()

    def test_m12_bookmarks_reject_unquoted_punctuation_suffixes_and_preserve_prose(self):
        work = self.root / "bm_punct"
        work.mkdir()
        home = self.root / "bm_punct_home"
        home.mkdir(mode=0o700)
        for name in ("Project", "Workspace Lab", "项目"):
            local = work / name
            local.mkdir()
            proj = scope.Project(
                "trial",
                self.root / f"st/{name}",
                {"wsl": home},
                frozenset({str(local)}),
                frozenset(),
                (),
                "p",
            )
            for suffix in (" Copy", " Copy Two", " (copy)", "+next", "@next", "~2", "#2", "[old]", "_2", ".old", "-next"):
                sib = work / (name + suffix)
                sib.mkdir(exist_ok=True)
                for body in (f"review {sib}/foo.py", f"review {sib}", f'review "{sib}/foo.py"'):
                    self.assertFalse(bookmarks.eligible(proj, "wsl", body), msg=f"false positive: {body!r}")
            # Legitimate prose delimiters and subpaths must remain eligible
            for good in (
                f"review {local}/foo.py",
                f"review {local}",
                f"review [{local}]",
                f"review ({local})",
                f"参考 {local}(主仓库)",
                f"review {local}/README.md#L10",
                f"review {local}, please",
            ):
                self.assertTrue(bookmarks.eligible(proj, "wsl", good), msg=f"false negative: {good!r}")

    def test_m13_install_lock_hashes_home_inode_identity(self):
        import ast

        script = (ROOT / "install.sh").read_text(encoding="utf-8")
        marker = "<<'PY'\n"
        start = script.index(marker) + len(marker)
        end = script.index("\nPY\n", start)
        lock_src = script[start:end]
        tree = ast.parse(lock_src)
        stat_calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "os"
            and node.func.attr == "stat"
        ]
        self.assertTrue(stat_calls, "installer lock bootstrap must call os.stat(home)")
        real_home = self.root / "lock_real_home"
        real_home.mkdir(mode=0o700)
        link_home = self.root / "lock_link_home"
        link_home.symlink_to(real_home, target_is_directory=True)
        st_real = os.stat(real_home)
        st_link = os.stat(link_home)
        self.assertEqual((st_real.st_dev, st_real.st_ino), (st_link.st_dev, st_link.st_ino))
        pip_appends = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "keys"
            and node.func.attr == "append"
            and len(node.args) == 1
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "pip"
        ]
        self.assertTrue(pip_appends, "installer lock bootstrap must append shared 'pip' lock key")

    def test_m14_origin_refresh_supports_intermediate_and_uri_change_rollbacks(self):
        from tests.test_bridge import PairTests, sql

        f = PairTests()
        f.setUp()
        try:
            uri = f.work.as_uri()
            sql(f.adb, "UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id=?",
                (json.dumps([uri]), f.aid))
            f.cli("bind", "--future-only", actor=f.a)
            f.cli("bind", "--future-only", actor=f.c)
            src_ag = binding.Pair(scope.here(f.base / "config", f.work)).source("antigravity", f.aid)

            # 1. Intermediate binding (origin == _origin(src), no origin_canonical) refreshes origin -> _legacy_origin
            inter = json.loads(f.state.read_text(encoding="utf-8"))
            inter["ends"]["antigravity"]["origin"] = binding._origin(src_ag)
            inter["ends"]["antigravity"].pop("origin_canonical", None)
            f.state.write_text(json.dumps(inter), encoding="utf-8")
            self.assertTrue(f.cli("bind", actor=f.a)["unchanged"])
            refreshed = json.loads(f.state.read_text(encoding="utf-8"))
            self.assertEqual(refreshed["ends"]["antigravity"]["origin"], binding._legacy_origin(src_ag))
            self.assertEqual(refreshed["ends"]["antigravity"]["origin_canonical"], binding._origin(src_ag))

            # 2. Normal legacy binding (origin == _legacy_origin(src), no origin_canonical) upgraded across a
            # trailing-slash URI change adds origin_canonical while preserving bind-time origin immutably.
            legacy = json.loads(f.state.read_text(encoding="utf-8"))
            legacy["ends"]["antigravity"]["origin"] = binding._legacy_origin(src_ag)
            legacy["ends"]["antigravity"].pop("origin_canonical", None)
            f.state.write_text(json.dumps(legacy), encoding="utf-8")
            slash_uri = uri + "/"
            sql(f.adb, "UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id=?",
                (json.dumps([slash_uri]), f.aid))
            f.turn("q1", "cx-1")
            res = f.cli("resume", actor=f.a)
            self.assertEqual(res["status"], "ok")
            after_slash = json.loads(f.state.read_text(encoding="utf-8"))
            self.assertEqual(after_slash["ends"]["antigravity"]["origin"], binding._legacy_origin(src_ag))
            self.assertEqual(after_slash["ends"]["antigravity"]["origin_canonical"], binding._origin(src_ag))
        finally:
            f.doCleanups()

    def test_m15_bookmarks_longer_sibling_short_circuits_on_complete_component(self):
        work = self.root / "bm_fast"
        work.mkdir()
        proj_dir = work / "Project"
        proj_dir.mkdir()
        for i in range(4):
            (work / f"Project-branch-{i}").mkdir()
        with patch.object(Path, "iterdir", side_effect=AssertionError("iterdir should not be called")):
            self.assertFalse(bookmarks._existing_longer_sibling(str(work), "Project", "Project/readme.md"))
            self.assertFalse(bookmarks._existing_longer_sibling(str(work), "Project", "Project"))


if __name__ == "__main__":
    unittest.main()
