import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ai_bridge.adapters.codex import discover, header_matches, parse
from ai_bridge.adapters import codex, snapshot
from ai_bridge.model import Message, Source


STAMP = "2026-01-01T12:30:20.000Z"


def message(role, text, **fields):
    kind = "input_text" if role == "user" else "output_text"
    return {"timestamp": STAMP, "type": "response_item",
            "payload": {"type": "message", "role": role,
                        "content": [{"type": kind, "text": text}], **fields}}


class CodexTest(unittest.TestCase):
    def test_header_cache_observes_rewrites_duplicates_and_request_boundaries(self):
        with TemporaryDirectory() as directory:
            home = Path(directory)
            logs = home / ".codex/sessions"
            logs.mkdir(parents=True)
            path = logs / "rollout-one.jsonl"
            def write(file, cwd):
                file.write_text(json.dumps(dict(type="session_meta", payload=dict(
                    id="one", cwd=cwd, base_instructions={"text": "never-cache"}))))
            def lookup(host="wsl"):
                return [s.workspace for s in discover(home, host, accept=lambda s: True)]
            write(path, "/one")
            with patch.object(codex, "_header", wraps=codex._header) as read:
                with snapshot.metadata_request():
                    self.assertEqual(lookup(), ["/one"])
                    self.assertEqual(lookup(), ["/one"])
                    self.assertEqual(read.call_count, 1)
                    self.assertNotIn("never-cache", str(snapshot.header_cache()))
                    write(path, "/two")
                    self.assertEqual(lookup(), ["/two"])
                    self.assertEqual(read.call_count, 2)
                    duplicate = logs / "rollout-two.jsonl"
                    write(duplicate, "/one")
                    self.assertFalse(lookup())
                    duplicate.unlink()
                    self.assertEqual(lookup(), ["/two"])
                    self.assertEqual(read.call_count, 3)
                    self.assertEqual(lookup("windows"), ["/two"])
                    self.assertEqual(read.call_count, 4)
                self.assertIsNone(snapshot.header_cache())
                with snapshot.metadata_request():
                    self.assertEqual(lookup(), ["/two"])
                self.assertEqual(read.call_count, 5)

    def test_windows_single_file_device_path_matches_its_header(self):
        with TemporaryDirectory() as directory:
            home = Path(directory)
            root = home / ".codex/sessions"
            root.mkdir(parents=True)
            payload = {"id": "local", "cwd": r"\\?\C:\Work\Lab"}
            (root / "rollout-local.jsonl").write_text(json.dumps({"type": "session_meta", "payload": payload}))
            found, = discover(home, "windows")
            self.assertEqual(found.workspace, r"C:\Work\Lab")
            self.assertTrue(header_matches(found, None, payload))
            self.assertFalse(header_matches(found, None, dict(payload, cwd=r"\\?\D:\Work\Lab")))
            local, = discover(home, "wsl")
            self.assertEqual(local.workspace, "")

    def test_discover(self):
        with TemporaryDirectory() as directory:
            home = Path(directory)
            root = home / ".codex" / "sessions" / "2026" / "02" / "01"

            def log(name, *payloads):
                path = root / name
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_text("\n".join(json.dumps({"type": "session_meta", "payload": p})
                                          for p in payloads))
                return path

            main = {"id": "root", "cwd": r"C:\project"}
            p = log("rollout-a.jsonl", main)
            spawn = {"source": {"subagent": {"thread_spawn": {"parent_thread_id": "root"}}}}
            q = log("rollout-b.jsonl", {"id": "child", "session_id": "root", **spawn}, main)
            r = log("rollout-c.jsonl", {"session_id": "fork", "forked_from_id": "root",
                                        "cwd": "relative", "parent_thread_id": "child"})
            log("rollout-d.jsonl", main)
            log("remote/rollout-remote.jsonl", {"id": "remote"})
            log("other.jsonl", {"id": "other"})
            log("rollout-empty.jsonl", {"cwd": "/tmp"})
            log("rollout-broken.jsonl").write_bytes(b"{bad\n")
            self.assertEqual(list(discover(home, "windows")), [
                Source("codex", "windows", "root", p, r"C:\project"),
                Source("codex", "windows", "child", q, "", "root"),
                Source("codex", "windows", "fork", r, "", "child"),
            ])

    def test_unreliable_ancestry_and_collisions(self):
        with TemporaryDirectory() as directory:
            home = Path(directory)
            root = home / ".codex" / "sessions"
            root.mkdir(parents=True)

            def log(name, **fields):
                row = {"type": "session_meta", "payload": {"id": name, "cwd": "/project", **fields}}
                (root / f"rollout-{name}.jsonl").write_text(json.dumps(row))

            log("missing", source={"subagent": {"thread_spawn": {}}})
            log("broken", source={"subagent": []}, parent_thread_id=["bad"])
            log("fork", forked_from_id="")
            log("self", parent_thread_id="self")
            log("marker", thread_source="subagent")
            log("bad-id", id=[], session_id="fallback")
            log("future", history_mode="unknown")
            log("bad-base", history_base={})
            log("one", id="conflict")
            log("two", id="conflict", cwd="/other")
            log("three", id="conflict")
            rows = list(discover(home, "wsl"))
            self.assertEqual({s.session for s in rows}, {"missing", "broken", "fork", "self", "marker"})
            self.assertTrue(all(not s.workspace for s in rows))

    def test_nonregular_files_never_opened(self):
        with TemporaryDirectory() as directory:
            home = Path(directory)
            root = home / ".codex" / "sessions"
            root.mkdir(parents=True)
            os.mkfifo(root / "rollout-pipe.jsonl")
            target = home / "outside.jsonl"
            target.touch()
            (root / "rollout-link.jsonl").symlink_to(target)
            with patch("ai_bridge.adapters.codex._header") as read:
                self.assertEqual(list(discover(home, "wsl")), [])
                read.assert_not_called()

    def test_user(self):
        self.assertEqual(parse(message("user", " 中文测试 ")), Message("user", "中文测试", STAMP))
        record = message("user", "context", internal_chat_message_metadata_passthrough={
            "content_item_kinds": ["unknown", "user.text", "user.image", "user.text"]})
        record["payload"]["content"].extend([
            {"type": "input_text", "text": "# Files mentioned by the user:\nfile\n## My request:\n正文"},
            {"type": "input_image", "image_url": "data:..."},
            {"type": "input_text", "text": "<image></image>"},
        ])
        self.assertEqual(parse(record), Message("user", "正文", STAMP))
        attachment = message("user", "# Files pasted by the user:\nprivate attachment\n## My request:\n",
                             internal_chat_message_metadata_passthrough={
                                 "content_item_kinds": ["user.text"],
                                 "content_item_metadata": [{"provenance": {"type": "user"}}]})
        self.assertEqual(parse(attachment).body, "[用户通过附件提问，未读取附件]")
        for text in ("<environment_context>data</environment_context>", "<turn_aborted>",
                     "# AGENTS.md instructions for /tmp", "<system>data", "<image>",
                     "# Files mentioned by the user:\nfile\n## My request:\n"):
            self.assertIsNone(parse(message("user", text)))

    def test_final_only(self):
        answer = message("assistant", "done", phase="final_answer", status="completed",
                         encrypted_content="opaque")
        self.assertEqual(parse(answer), Message("assistant", "done", STAMP))
        for obj in (None, {}, {"type": "response_item", "payload": []},
                    {**answer, "type": "event_msg"}, message("developer", "hidden"),
                    message("user", "context", internal_chat_message_metadata_passthrough=[]),
                    message("assistant", "partial"), message("assistant", "progress", phase="commentary"),
                    message("assistant", "partial", phase="final_answer", status="incomplete"),
                    message("assistant", "ok", phase="final_answer", type="function_call"),
                    message("assistant", "<think>hidden</think>", phase="final_answer"),
                    message("assistant", "opaque", phase="final_answer", content=[
                        {"type": "reasoning", "text": "private"}])):
            self.assertIsNone(parse(obj))

    def test_replay_of_another_threads_header(self):
        with TemporaryDirectory() as temp:
            home = Path(temp)
            folder = home / '.codex/sessions'
            folder.mkdir(parents=True)
            wrong = folder / 'rollout-11111111-1111-1111-1111-111111111111.jsonl'
            wrong.write_text(json.dumps({"type":"session_meta","payload":{
                "id":"22222222-2222-2222-2222-222222222222", "cwd":"/proj"}}))
            self.assertEqual(list(discover(home,"wsl")), [])
