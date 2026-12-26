"""Dispatch model and write-scope contracts against the offline App Server."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from ai_bridge.dispatch import cli, protocol, runner


class DispatchScopeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.ws = self.root / "ws"
        self.extra = self.root / "external"
        self.ws.mkdir()
        self.extra.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root),
            "AI_BRIDGE_DISPATCH_HOME": str(self.root / "state"),
            "AI_BRIDGE_CODEX_AUTH": str(self.root / "no-auth"),
            "AI_BRIDGE_CODEX_BIN": str(Path(__file__).resolve().with_name("fake_codex_app_server.py")),
        }))
        os.environ.pop("AI_BRIDGE_DISPATCH_MODEL", None)
        self.calls = []
        original_request = runner.StdioRpcClient.request

        def observe(client, method, params, **kwargs):
            self.calls.append((method, params))
            return original_request(client, method, params, **kwargs)

        self.enterContext(patch.object(runner.StdioRpcClient, "request", observe))

    def attempt(self, name, aid):
        return self.root / "state/tasks" / name / "attempts" / aid

    def invoke(self, *args, rc=0):
        out, err = StringIO(), StringIO()
        self.calls.clear()
        with redirect_stdout(out), redirect_stderr(err):
            actual = cli.main(args)
        self.assertEqual(actual, rc, out.getvalue() + err.getvalue())
        if rc == 2:
            self.assertEqual(self.calls, [])
            self.assertEqual(out.getvalue(), "")
            return json.loads(err.getvalue())["error"]
        return json.loads(out.getvalue().splitlines()[-1])

    def start(self, name, *flags, cwd=None, rc=0):
        return self.invoke("run", "--project", "p", "--owner", "o", "--task-id", name,
                           "--attempt-id", "one", "--goal", "fixture", "--cwd", str(cwd or self.ws),
                           "--reuse-thread", *flags, rc=rc)

    def resume(self, name, *flags, rc=0):
        return self.invoke("resume", "--task-id", name, "--from-attempt", "one",
                           "--new-attempt-id", "two", *flags, rc=rc)

    def run_json(self, name, rc=0, **fields):
        path = self.root / "input.json"
        path.write_text(json.dumps(dict(project="p", owner="o", task_id=name, attempt_id="one",
                                        goal="fixture", cwd=str(self.ws), reuse_thread=True) | fields))
        return self.invoke("run", "--spec-file", str(path), rc=rc)

    def check_model(self, name, aid, receipt, expected, effort="low"):
        attempt = self.attempt(name, aid)
        method = "thread/start" if aid == "one" else "thread/resume"
        requests = dict(self.calls)
        settings = tomllib.loads((attempt / "codex_home/config.toml").read_text())
        self.assertEqual(settings["model_reasoning_effort"], effort)
        self.assertEqual(requests["turn/start"]["effort"], effort)
        for entry in (settings, requests[method], json.loads((attempt / "spec.json").read_text()),
                      json.loads((attempt / "state.json").read_text())):
            self.assertEqual("model" in entry, expected is not None)
            self.assertEqual(entry.get("model"), expected)
        self.assertNotIn("model", requests["turn/start"])
        for entry in (receipt, json.loads((attempt / "result.json").read_text())["model_info"]):
            self.assertEqual("requested_model" in entry, expected is not None)
            self.assertEqual(entry.get("requested_model"), expected)
            self.assertEqual(entry["observed_model"], "unknown")
            self.assertEqual(entry["requested_effort"], effort)
            self.assertEqual(entry["resolved_effort"], "unknown")

    def test_effort_is_independent_of_subagent_permission_and_blind_review(self):
        (self.ws / "evidence.md").write_text("fixture")
        for effort in ("max", "ultra"):
            with self.subTest(effort=effort):
                receipt = self.start(effort, "--blind-review", "--effort", effort)
                self.check_model(effort, "one", receipt, None, effort)
                self.assertFalse(receipt["allow_subagents"])
                error = self.start("conflict", "--blind-review", "--allow-subagents",
                                   "--effort", effort, rc=2)
                self.assertIn("allow_subagents", error)
                self.assertFalse(self.attempt("conflict", "one").exists())
        receipt = self.start("opt-in", "--effort", "ultra", "--allow-subagents")
        self.check_model("opt-in", "one", receipt, None, "ultra")
        self.assertTrue(receipt["allow_subagents"])
        self.assertFalse(receipt["parallel_delegated"])

    def test_resume_command_inherits_effort_but_json_uses_its_own_default(self):
        self.start("effort", "--effort", "max")
        os.environ["AI_BRIDGE_DISPATCH_MODEL"] = "changed"
        self.check_model("effort", "two", self.resume("effort"), None, "max")
        third = self.run_json("effort", attempt_id="three", resume_from_attempt="two")
        self.check_model("effort", "three", third, None, "low")

    def check_destructive(self, name, aid):
        attempt = self.attempt(name, aid)
        spec = json.loads((attempt / "spec.json").read_text())
        state = json.loads((attempt / "state.json").read_text())
        latest = json.loads((attempt.parents[1] / "task.json").read_text())["spec"]
        self.assertEqual(spec, latest)
        self.assertIs(spec["destructive"], True)
        self.assertIs(state["destructive"], True)
        self.assertFalse(spec.get("force_resume"))
        self.assertEqual(protocol.TaskSpec.from_dict(spec).spec_digest(), state["spec_digest"])

    def test_destructive_json_and_cli_resumes_require_fresh_confirmation(self):
        for name, fields in (("cli", None), ("omitted", {}), ("explicit", {"destructive": True})):
            with self.subTest(name=name):
                self.start(name, "--destructive", "--model", "chosen")
                second = dict(attempt_id="two", resume_from_attempt="one")
                if fields is None:
                    self.assertIn("destructive", self.resume(name, rc=2))
                    self.resume(name, "--force-resume")
                else:
                    self.assertIn("destructive", self.run_json(name, **second, **fields, rc=2))
                    self.run_json(name, **second, **fields, force_resume=True)
                self.assertIn("thread/resume", dict(self.calls))
                self.check_destructive(name, "two")
                # A retry has no effects, even with a different timeout and no confirmation.
                if name == "omitted":
                    path = self.attempt(name, "two") / "state.json"
                    state = json.loads(path.read_text())
                    del state["destructive"]
                    path.write_text(json.dumps(state))
                retry = self.run_json(name, **second, timeout_s=120, rc=20)
                self.assertTrue(retry["duplicate_prevented"])
                self.assertEqual(self.calls, [])
                self.assertIn("destructive", self.invoke(
                    "resume", "--task-id", name, "--from-attempt", "two", "--new-attempt-id", "three", rc=2,
                ))
                self.assertIn("destructive", self.run_json(
                    name, attempt_id="three", resume_from_attempt="two", rc=2,
                ))
                self.assertFalse(self.attempt(name, "three").exists())

    def test_explicit_destructive_downgrade_is_rejected_even_with_force(self):
        self.start("downgrade", "--destructive")
        for force in (False, True):
            error = self.run_json("downgrade", attempt_id="two", resume_from_attempt="one",
                                  destructive=False, force_resume=force, rc=2)
            self.assertIn("destructive", error)
            self.assertFalse(self.attempt("downgrade", "two").exists())
        self.start("ordinary")
        self.run_json("ordinary", attempt_id="two", resume_from_attempt="one", destructive=False)
        self.assertIn("turn/start", dict(self.calls))
        # If the spec survives only in the verified task metadata, a stale state cannot override it.
        parent = self.attempt("downgrade", "one")
        (parent / "spec.json").unlink()
        state = parent / "state.json"
        state.write_text(json.dumps(json.loads(state.read_text()) | {"destructive": False}))
        self.assertIn("destructive", self.resume("downgrade", rc=2))

    def test_destructive_ancestor_survives_old_degraded_records(self):
        name = "legacy"
        self.start(name, "--destructive")
        self.resume(name, "--force-resume")
        # Reproduce a self-consistent old record, including the now stale confirmation.
        attempt = self.attempt(name, "two")
        spec = json.loads((attempt / "spec.json").read_text())
        spec.update(destructive=False, force_resume=True)
        (attempt / "spec.json").write_text(json.dumps(spec))
        digest = protocol.TaskSpec.from_dict(spec).spec_digest()
        for filename in ("state.json", "result.json"):
            data = json.loads((attempt / filename).read_text())
            data["spec_digest"] = digest
            if filename == "state.json":
                data["destructive"] = False
            (attempt / filename).write_text(json.dumps(data))
        meta = attempt.parents[1] / "task.json"
        meta.write_text(json.dumps(json.loads(meta.read_text()) | {"spec": spec}))
        # Older states may omit the marker. The verified original spec remains authoritative.
        original = self.attempt(name, "one") / "state.json"
        old_state = json.loads(original.read_text())
        del old_state["destructive"]
        original.write_text(json.dumps(old_state))
        third = ("resume", "--task-id", name, "--from-attempt", "two", "--new-attempt-id", "three")
        self.assertIn("destructive", self.invoke(*third, rc=2))
        self.assertIn("destructive", self.run_json(name, attempt_id="three", resume_from_attempt="two", rc=2))
        self.assertIn("destructive", self.run_json(name, attempt_id="three", resume_from_attempt="two",
                                                  destructive=False, force_resume=True, rc=2))
        self.assertFalse(self.attempt(name, "three").exists())
        self.invoke(*third, "--force-resume")
        self.check_destructive(name, "three")
        self.assertIn("destructive", self.run_json(name, attempt_id="four", resume_from_attempt="three", rc=2))
        original.with_name("spec.json").unlink()
        self.assertIn("legacy/one", self.run_json(name, attempt_id="four", resume_from_attempt="three",
                                                  force_resume=True, rc=2))

    def test_destructive_marker_follows_thread_across_branches_only(self):
        name = "branches"
        self.start(name)
        self.run_json(name, attempt_id="two", resume_from_attempt="one", destructive=True, force_resume=True)
        self.assertIn("destructive", self.run_json(name, attempt_id="branch", resume_from_attempt="one", rc=2))
        self.run_json(name, attempt_id="branch", resume_from_attempt="one", force_resume=True)
        self.check_destructive(name, "branch")
        self.run_json(name, attempt_id="other")
        self.run_json(name, attempt_id="next", resume_from_attempt="other")
        self.assertIn("turn/start", dict(self.calls))

    def test_resume_git_summary_excludes_sibling_names_and_cross_directory_renames(self):
        def git(*args):
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@invalid.example", *args],
                           cwd=self.ws, check=True, capture_output=True)

        sub = self.ws / "selected"
        other = self.ws / "private-sibling"
        sub.mkdir()
        other.mkdir()
        for folder, filename in ((sub, "visible"), (sub, "outgoing"), (other, "secret-source"),
                                 (other, "secret-edit")):
            (folder / filename).write_text(filename + "\n")
        git("init", "-q")
        git("add", ".")
        git("commit", "-qm", "fixture")
        git("mv", "private-sibling/secret-source", "selected/incoming")
        git("mv", "selected/outgoing", "private-sibling/secret-destination")
        (sub / "visible").write_text("changed\n")
        (sub / "untracked").write_text("new\n")
        (other / "secret-edit").write_text("changed\n")
        (other / "secret-untracked").write_text("new\n")
        self.start("git-scope", cwd=sub)
        self.resume("git-scope")
        prompt = dict(self.calls)["turn/start"]["input"][0]["text"]
        self.assertNotIn("private-sibling", prompt)
        self.assertNotIn("secret-", prompt)
        status, stat = prompt.split("### git diff --stat")
        self.assertIn("### git status --short", status)
        for name in ("incoming", "outgoing", "visible", "untracked"):
            self.assertIn(name, status)
        self.assertIn("visible", stat)

    def test_long_summary_alone_can_be_truncated(self):
        with patch.dict(os.environ, {"FAKE_LONG_SUMMARY": "1"}):
            receipt = self.start("long", "--summary-max-bytes", "256")
        self.assertTrue(receipt["summary_truncated"])
        self.assertFalse(receipt["receipt_truncated"])
        self.assertEqual(len(json.loads(Path(receipt["result_path"]).read_text())["summary"]), 4000)

    def test_model_selection_survives_environment_changes_and_resume(self):
        for name, env, flags, expected in (
            ("default", None, [], None),
            ("empty-env", "  ", [], None),
            ("env", " from-env ", [], "from-env"),
            ("cli", "from-env", ["--model", "explicit"], "explicit"),
        ):
            with self.subTest(name=name):
                if env is not None:
                    os.environ["AI_BRIDGE_DISPATCH_MODEL"] = env
                self.check_model(name, "one", self.start(name, *flags), expected)
                os.environ["AI_BRIDGE_DISPATCH_MODEL"] = "changed"
                self.check_model(name, "two", self.resume(name), expected)
        for value in ("", "  "):
            self.assertIn("model", self.start("bad", "--model", value, rc=2))

    def test_json_model_omission_null_explicit_and_legacy_digest(self):
        os.environ["AI_BRIDGE_DISPATCH_MODEL"] = "default-env"
        for name, fields, expected in (
            ("omitted", {}, "default-env"),
            ("null", {"model": None}, "default-env"),
            ("pinned", {"model": "legacy-choice"}, "legacy-choice"),
        ):
            self.check_model(name, "one", self.run_json(name, **fields), expected)
        for bad in (False, "", " ", 123):
            self.assertIn("model", self.run_json("bad", model=bad, rc=2))
        os.environ["AI_BRIDGE_DISPATCH_MODEL"] = "changed"
        resume = dict(attempt_id="two", resume_from_attempt="one")
        self.check_model("pinned", "two", self.run_json("pinned", **resume), "legacy-choice")
        self.assertTrue(self.run_json("pinned", **resume, rc=20)["duplicate_prevented"])
        self.assertIn("Cannot change model", self.run_json(
            "pinned", attempt_id="three", resume_from_attempt="one", model="different", rc=2,
        ))
        self.assertFalse(self.attempt("pinned", "three").exists())
        os.environ.pop("AI_BRIDGE_DISPATCH_MODEL")
        self.check_model("unset", "one", self.run_json("unset", model=None), None)
        self.assertIn("Cannot change model", self.run_json("unset", **resume, model="different", rc=2))

    def test_ungranted_destinations_and_broad_roots_fail_before_launch(self):
        flags = ("--sandbox", "workspace-write")
        (self.ws / "out").symlink_to(self.extra)
        (self.ws / "final-link").symlink_to(self.extra / "future")
        for target in (self.extra / "x", self.ws / "../external/x", self.ws / "out/x",
                       self.ws / "final-link", self.root / "ws-other/future/x"):
            with self.subTest(target=target):
                msg = self.start("bad", *flags, "--deliverable", str(target), rc=2)
                self.assertIn("--writable-root", msg)
        home_link = self.root / "home-link"
        home_link.symlink_to(self.root)
        for root in ("/", self.root, home_link):
            self.assertIn("broad root/home", self.start("bad", *flags, cwd=root, rc=2))
            self.assertIn("broad root/home", self.start("bad", *flags, "--writable-root", str(root), rc=2))
        self.assertIn("existing directory", self.start("bad", *flags, "--writable-root",
                                                         str(self.extra / "missing"), rc=2))
        self.assertFalse(self.attempt("bad", "one").exists())
        # The same directory remains a legal read-only workspace.
        self.assertEqual(self.start("read", cwd=self.root)["status"], "completed")

    def test_external_root_must_cover_real_target_and_cannot_expand_on_resume(self):
        alias = self.root / "alias"
        alias.symlink_to(self.extra)
        sub = self.extra / "sub"
        sub.mkdir()
        target = sub / "out.json"
        first = self.run_json("write", sandbox="workspace-write",
                              extra_writable_roots=[str(alias)], deliverables=[str(target)])
        self.assertEqual(first["status"], "completed")
        roots = dict(self.calls)["turn/start"]["sandboxPolicy"]["writableRoots"]
        self.assertCountEqual(roots, [str(self.ws), str(self.extra), str(self.attempt("write", "one") / "artifacts")])
        outside = self.root / "elsewhere"
        outside.mkdir()
        self.assertIn("--writable-root", self.resume("write", "--deliverable", str(outside / "x"), rc=2))
        sub.rmdir()
        sub.symlink_to(outside)
        self.assertIn("--writable-root", self.resume("write", rc=2))
        self.assertFalse(self.attempt("write", "two").exists())
        # An old attempt remains inspectable even after the target changes.
        saved = json.loads((self.attempt("write", "one") / "spec.json").read_text())
        digest = protocol.TaskSpec.from_dict(saved, resolve_cwd=False).spec_digest()
        self.assertEqual(digest, json.loads((self.attempt("write", "one") / "state.json").read_text())["spec_digest"])
        self.assertEqual(self.resume("write", "--deliverable", str(self.extra / "another"))["status"], "completed")

    def test_attempt_artifacts_cannot_be_redirected_or_forged(self):
        attempt = self.attempt("redirect", "one")
        attempt.mkdir(parents=True)
        (attempt / "artifacts").symlink_to(self.extra)
        flags = ("--sandbox", "workspace-write", "--deliverable", str(self.extra / "out"))
        self.assertIn("redirected", self.start("redirect", *flags, rc=2))
        self.assertIn("Unknown TaskSpec", self.run_json(
            "forged", sandbox="workspace-write", artifacts_dir=str(self.extra), rc=2,
        ))

    def test_resume_rejects_retargeted_workspace(self):
        self.start("ws-redirect", "--sandbox", "workspace-write")
        self.ws.rmdir()
        self.ws.symlink_to(self.extra)
        self.assertIn("Cannot switch cwd", self.resume("ws-redirect", rc=2))
        self.assertFalse(self.attempt("ws-redirect", "two").exists())
