"""Exercise the CLI against two isolated desktop stores. No installed client is needed."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch
import uuid

from ai_bridge import binding, cli, scope, index
from ai_bridge.adapters import snapshot

BIN = Path(__file__).resolve().parents[1] / "ai-bridge"
STAMP = "2026-01-02T03:04:05Z"


def prefix_preview():
    """Recreate the pre-1.4.8 offset and signed prefix, using the original source."""
    render = binding.Pair._render
    def prefix(*args, **kwargs):
        return render(*args, **(kwargs | {"split": False}))
    return patch.object(binding.Pair, "_render", prefix)


def sql(db, text, parameters=()):
    with closing(sqlite3.connect(db)) as con, con:
        con.execute(text, parameters)


def append(log, row):
    with log.open("ab") as f:
        f.write((json.dumps(row, ensure_ascii=False) + "\n").encode())


AG_DELIVERY = ("Client notice.\n\n<SYSTEM_MESSAGE>\n"
               "[Message] timestamp=2026-01-02T03:04:05Z sender=system "
               "priority=MESSAGE_PRIORITY_HIGH content=external request\n</SYSTEM_MESSAGE>")


class PairTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.work = self.home / "workspace"
        self.work.mkdir()
        self.base = self.home / "private"
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), AI_BRIDGE_HOME=str(self.base)))
        for key in ("CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID"):
            os.environ.pop(key, None)
        self.enterContext(patch.object(Path, "cwd", return_value=self.work))
        self.parser = cli._parser()
        self.cli("project", "add", "sample", "--apply")
        self.state = self.base / "data/sample/binding.json"
        self.cdb = self.home / ".codex/state_5.sqlite"
        self.adb = self.home / ".gemini/antigravity/conversation_summaries.db"
        for p in (self.cdb, self.adb):
            p.parent.mkdir(parents=True)
        sql(self.cdb, """CREATE TABLE threads(id, rollout_path, cwd, creator_user_id, creator_account_id,
            thread_source, agent_path, history_mode, attached_thread_parent_id, archived, title, updated_at)""")
        sql(self.adb, """CREATE TABLE conversation_summaries(conversation_id, step_count, parent_conversation_id,
            killed, nesting_depth, project_id, workspace_uris, status, not_fully_idle, title)""")
        sql(self.adb, "CREATE TABLE conversation_parents(conversation_id, parent_id)")
        self.codex()
        self.antigravity()
        self.turn("old codex", "old codex reply")
        self.ag("question", "old ag")
        self.ag("reply", "old ag reply")

    def cli(self, *argv, actor=None, commit=True, body=""):
        if actor:
            argv = ("--as", actor, *argv)
        args = self.parser.parse_args(argv)
        args.input = body
        output = []
        result = cli._run(args, output.append if commit else None)
        return result if result is not None else output[0]

    def codex(self):
        self.sid = str(uuid.uuid4())
        self.c = "codex@wsl:" + self.sid
        self.cpath = self.cdb.parent / "sessions" / ("rollout-date-" + self.sid + ".jsonl")
        self.cpath.parent.mkdir(exist_ok=True)
        self.meta = dict(id=self.sid, session_id=self.sid, cwd=str(self.home), creator_user_id="user",
                         creator_account_id="account", history_mode="paginated", thread_source="user")
        self.cx("session_meta", **self.meta)
        sql(self.cdb, "INSERT INTO threads VALUES(?,?,?,'user','account','user',NULL,'paginated',NULL,0,'t',0)",
            (self.sid, str(self.cpath), str(self.home)))

    def page(self, truncate=0):
        prior = self.cpath
        boundary = prior.read_bytes().splitlines(keepends=True)
        if truncate:
            boundary = boundary[:-truncate]
        count = self.meta.get("history_base", {}).get("end_ordinal_exclusive", 0) + len(boundary)
        self.meta["history_base"] = dict(thread_id=prior.stem[-36:], end_ordinal_exclusive=count,
                                          end_byte_offset=sum(map(len, boundary)))
        self.cpath = prior.with_name(f"rollout-date-{uuid.uuid4()}.jsonl")
        self.cx("session_meta", **self.meta)
        sql(self.cdb, "UPDATE threads SET rollout_path=? WHERE id=?", (str(self.cpath), self.sid))

    def antigravity(self):
        self.aid = str(uuid.uuid4())
        self.a = "antigravity@wsl:" + self.aid
        self.apath = self.adb.parent / "brain" / self.aid / ".system_generated/logs/transcript_full.jsonl"
        self.apath.parent.mkdir(parents=True)
        sql(self.adb, """INSERT INTO conversation_summaries
            VALUES(?,0,'',0,0,'outside-of-project','[]','IDLE',0,'t')""", (self.aid,))
        self.step = 0

    def ag(self, kind, text="hidden", step=None, **extra):
        if step is not None:
            self.step = step
        typ, src = {"question": ("USER_INPUT", "USER_EXPLICIT"), "reply": ("PLANNER_RESPONSE", "MODEL")
                    }.get(kind, (kind, "SYSTEM"))
        entry = dict(type=typ, source=src, content=text, created_at=STAMP, status="DONE", step_index=self.step)
        append(self.apath, entry | extra)
        self.step += 1
        sql(self.adb, "UPDATE conversation_summaries SET step_count=? WHERE conversation_id=?",
            (self.step, self.aid))

    def cx(self, kind, **payload):
        append(self.cpath, dict(type=kind, payload=payload, timestamp=STAMP))

    def message(self, role, text, phase=None, tid="t"):
        kind = "input_text" if role == "user" else "output_text"
        meta = dict(turn_id=tid)
        if role == "user":
            meta.update(content_item_kinds=["user.text"], content_item_metadata=[dict(provenance={"type": "user"})])
        self.cx("response_item", type="message", role=role, phase=phase, content=[dict(type=kind, text=text)],
                internal_chat_message_metadata_passthrough=meta)

    def turn(self, request, text, finish=True):
        self.cx("event_msg", type="task_started", turn_id="t")
        self.message("user", request)
        self.message("assistant", "internal", "commentary")
        self.cx("response_item", type="reasoning", content="internal")
        self.message("assistant", text, "final_answer")
        if finish:
            self.cx("event_msg", type="task_complete", turn_id="t")

    def link(self, *options):
        # Isolate the binding scope from whole-history search grants.
        options += ("--no-history",)
        self.cli("bind", *options, actor=self.a)
        self.cli("bind", *options, actor=self.c)

    def pull(self, *args, actor=None, **kw):
        return self.cli("resume", *args, actor=actor or self.c, **kw)

    def test_three_round_trips_using_desktop_environment(self):
        def call(env, *argv):
            proc = subprocess.run([BIN, *argv], cwd=self.home, env=os.environ | env, text=True, capture_output=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout)
        ag = {"ANTIGRAVITY_CONVERSATION_ID": self.aid}
        cx = {"CODEX_THREAD_ID": self.sid}
        for env in (ag, cx):
            self.assertFalse(call(env, "-p", "sample", "bind", "--future-only")["history_including_future"])
        for n in range(3):
            self.ag("question", f"<USER_REQUEST>q{n}</USER_REQUEST>hidden")
            self.ag("reply", tool_calls=[{"name": "run_command"}, {"name": "update_focus"}])
            self.ag("SYSTEM_MESSAGE")
            self.ag("CHECKPOINT")
            self.ag("reply", f"A{n} token: 8192 auth=auto")
            row, = call(cx, "resume")["turns"]
            self.assertEqual(row["request"]["text"], f"q{n}")
            self.assertEqual(row["answers"], [{"text": f"A{n} token: 8192 auth=auto"}])
            self.turn(f"c{n}", f"C{n}")
            row, = call(ag, "resume")["turns"]
            self.assertEqual(row["request"]["text"], f"c{n}")
            self.assertEqual(row["answers"], [{"text": f"C{n}"}])
        for env in (ag, cx):
            self.assertEqual(call(env, "resume")["status"], "empty")
        self.assertFalse((self.state.parent / "index.sqlite3").exists())
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("token", self.state.read_text())

    def test_current_boundary_and_idempotent_binds(self):
        self.link()
        self.ag("SYSTEM_MESSAGE")
        self.ag("reply", "late result on previously private question")
        self.assertTrue(self.cli("bind", "--include-current", actor=self.a)["unchanged"])
        self.assertEqual(self.pull()["status"], "empty")
        self.assertEqual(self.pull(actor=self.a)["status"], "empty")
        self.cli("bind", "--restart", "--include-current", actor=self.a)
        self.assertEqual(len(self.pull()["turns"][0]["answers"]), 2)
        self.cli("bind", "--restart", "--include-current", actor=self.c)
        self.assertEqual(self.pull(actor=self.a)["turns"][0]["request"]["text"], "old codex")

    def test_external_delivery_is_not_a_late_answer_or_a_user(self):
        self.link()
        self.ag("question", "first")
        self.ag("reply", "original")
        self.assertEqual(self.pull()["turns"][0]["answers"], [{"text": "original"}])
        self.ag("SYSTEM_MESSAGE", AG_DELIVERY)
        self.ag("reply", "external ack")
        self.ag("CHECKPOINT")
        self.ag("reply", "another ack")
        self.assertEqual(self.pull()["status"], "empty")
        for who, target in ((self.a, "local"), (self.c, "peer")):
            got = self.cli("recover", target, actor=who)
            self.assertEqual(got["turns"][0]["answers"], [{"text": "original"}])
        self.ag("question", "new question")
        self.ag("reply", "new answer")
        row, = self.pull()["turns"]
        self.assertEqual(row["request"]["text"], "new question")
        self.assertEqual(row["answers"], [{"text": "new answer"}])

    def test_external_delivery_does_not_complete_unanswered_work(self):
        self.link()
        self.ag("question", "unfinished")
        self.ag("SYSTEM_MESSAGE", AG_DELIVERY)
        self.ag("reply", "external ack")
        result = self.pull()
        self.assertEqual(result["status"], "gap")
        self.assertEqual(result["turns"], [])
        self.ag("question", "continue")
        self.ag("reply", "safe")
        result = self.pull()
        self.assertTrue(result["gaps"])
        self.assertEqual(result["turns"][0]["answers"], [{"text": "safe"}])

    def test_late_answers_and_system_wake(self):
        self.link()
        self.ag("question", "work", step=208)
        self.ag("reply", "first")
        self.assertEqual(self.pull()["turns"][0]["answers"], [{"text": "first"}])
        self.ag("SYSTEM_MESSAGE")
        self.ag("reply", "second")
        row, = self.pull()["turns"]
        self.assertEqual(row["answers"], [{"text": "second"}])
        self.assertTrue(row["continuation"])
        self.assertEqual(self.pull()["status"], "empty")
        self.assertEqual(len(self.pull("--replay")["turns"][0]["answers"]), 2)
        self.ag("question", "check")
        for step, size in ((1157, 2164), (1171, 490), (1175, 201)):
            self.ag("reply", "a"*size, step=step)
        row, = self.pull()["turns"]
        self.assertEqual([len(a["text"]) for a in row["answers"]], [2164, 490, 201])

    def test_annotation_choice_followup_and_partial_turn(self):
        self.link()
        self.cx("event_msg", type="task_started", turn_id="t")
        self.message("user", '# Response annotations:\n<response-annotations>\n[{"annotation":"批注",'
                     '"text":"private quote"}]\n</response-annotations>\n## My request:\n请检查')
        self.message("user", '<send_user_message_question_reply>\n[{"question":"private option",'
                     '"answer":"选项"}]\n</send_user_message_question_reply>')
        self.message("user", "补充")
        self.message("assistant", "answer", "final_answer")
        self.assertEqual(self.pull(actor=self.a)["status"], "pending")
        self.cx("event_msg", type="task_complete", turn_id="t")
        row, = self.pull(actor=self.a)["turns"]
        self.assertEqual(row["request"]["text"], "批注\n请检查\n选项\n补充")
        self.assertEqual(row["answers"], [{"text": "answer"}])

    def test_cursor_commits_only_after_output(self):
        self.link("--include-current")
        before = self.state.read_bytes()
        args = self.parser.parse_args(["--as", self.c, "resume"])
        with self.assertRaises(BrokenPipeError):
            cli._run(args, lambda out: (_ for _ in ()).throw(BrokenPipeError()))
        self.assertEqual(self.pull(commit=False)["status"], "ok")
        self.assertEqual(self.pull("--replay")["status"], "ok")
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(self.pull()["status"], "ok")
        self.assertEqual(self.pull()["status"], "empty")

    def test_first_latest_then_incremental_and_no_fts(self):
        self.link()
        def add(n):
            self.ag("question", "x")
            self.ag("reply", str(n))
        for i in range(5):
            add(i)
        with patch.object(index, "sync", side_effect=AssertionError), patch.object(
                scope.Project, "sources", side_effect=AssertionError):
            out = self.pull()
            self.assertEqual([g["answers"][0]["text"] for g in out["turns"]], list("01234"))
            for i in range(5, 9):
                add(i)
            out = self.pull("--turns", "3")
            self.assertEqual(out["omitted_earlier"], 1)
            self.assertEqual([g["answers"][0]["text"] for g in out["turns"]], ["6", "7", "8"])
            earlier = self.cli("expand", out["earlier_ref"], actor=self.c)
            self.assertEqual(earlier["turns"][0]["answers"][0]["text"], "5")
            with patch.object(snapshot.shutil, "copyfile", wraps=snapshot.shutil.copyfile) as copies:
                self.assertEqual(self.pull()["status"], "empty")
                self.assertEqual(copies.call_count, 2)

    def test_rewind_and_recovery_after_delivery(self):
        self.link()
        self.ag("question", "new")
        self.ag("reply", "revoked")
        self.pull()
        before = self.state.read_bytes()
        self.ag("CHECKPOINT", step=3)
        self.ag("reply", "replacement")
        self.assertTrue(self.pull()["superseded"])
        self.assertNotIn("revoked", str(self.pull("--replay")))
        self.assertEqual(before, self.state.read_bytes())
        self.assertEqual(self.pull("--reset")["turns"][0]["answers"][0]["text"], "replacement")
        self.assertEqual(self.pull()["status"], "empty")
        sql(self.adb, "UPDATE conversation_summaries SET step_count=4")
        self.assertTrue(self.pull()["superseded"])

    def test_hidden_replacement_before_delivery(self):
        self.link()
        self.ag("question", "kept")
        self.ag("reply", "invalidated", step=5)
        self.ag("CHECKPOINT", step=4)
        self.ag("reply", "kept")
        row, = self.pull()["turns"]
        self.assertEqual(row["answers"], [{"text": "kept"}])

    def test_long_text_expand_and_revocation(self):
        self.link()
        self.ag("question", "问"*1024)
        text = "数据🙂"*1900
        self.ag("reply", text)
        row, = self.pull()["turns"]
        req, answer = row["request"], row["answers"][0]
        self.assertLessEqual(len((req["text"] + answer["text"] + answer["tail"]).encode()), 12288)
        self.assertEqual(self.cli("expand", req["expand_ref"], actor=self.c)["text"], "问"*1024)
        ref, found = answer["expand_ref"], ""
        while ref:
            section = self.cli("expand", ref, actor=self.c)
            found += section["text"]
            ref = section.get("next_ref")
        self.assertEqual(found, text)
        self.assertEqual(self.pull()["status"], "empty")
        self.cli("bind", "--remove", "antigravity")
        self.cli("bind", "--future-only", actor=self.a)
        self.assertEqual(self.pull()["status"], "empty")
        with self.assertRaises(ValueError):
            self.cli("expand", answer["expand_ref"], actor=self.c)

    def test_replace_keeps_peer_gate_but_invalidates_old_consumer(self):
        self.link()
        self.ag("question", "eligible")
        self.ag("reply", "answer")
        self.pull()
        old = self.c
        self.codex()
        self.turn("private", "private")
        with self.assertRaises(ValueError):
            self.cli("bind", actor=self.c)
        self.cli("bind", "--replace", "--future-only", actor=self.c)
        self.assertEqual(self.pull()["turns"][0]["request"]["text"], "eligible")
        self.assertEqual(self.pull(actor=self.a)["status"], "empty")
        with self.assertRaises(ValueError):
            self.pull(actor=old)
        self.turn("new", "new")
        self.assertEqual(self.pull(actor=self.a)["turns"][0]["request"]["text"], "new")

    def test_pagination_and_changed_page_boundary(self):
        self.link()
        self.turn("first", "ok")
        self.pull(actor=self.a)
        self.page()
        self.turn("second", "ok2")
        self.page()
        self.turn("third", "ok3")
        self.assertEqual([g["request"]["text"] for g in self.pull(actor=self.a)["turns"]], ["second", "third"])
        self.assertEqual(self.pull(actor=self.a)["status"], "empty")
        self.page(truncate=1)
        self.assertTrue(self.pull(actor=self.a)["superseded"])

    def desktop_root(self):
        self.meta.update(thread_source="agent_created_thread", source="vscode", originator="Codex Desktop")
        self.cpath.write_bytes(b"")
        self.cx("session_meta", **self.meta)
        for col in ("source", "originator"):
            sql(self.cdb, f"ALTER TABLE threads ADD COLUMN {col}")
        sql(self.cdb, """UPDATE threads SET thread_source='agent_created_thread',source='vscode',
                        originator='Codex Desktop'""")
        self.cx("event_msg", type="task_started", turn_id="t")
        self.cx("response_item", type="function_call_output", namespace="codex_app", name="create_thread",
                output="<codex_delegation>\nprivate payload", internal_chat_message_metadata_passthrough={"turn_id": "t"})

    def test_desktop_created_root_requires_live_identity_and_omits_tool_payload(self):
        self.desktop_root()
        self.cli("bind", actor=self.a)
        with self.assertRaises(ValueError):
            self.cli("bind", actor=self.c)
        with patch.dict(os.environ, CODEX_THREAD_ID=self.sid):
            result = self.cli("bind", "--include-current")
        self.assertFalse(result["history_including_future"])
        self.message("assistant", "desktop result", "final_answer")
        self.cx("event_msg", type="task_complete", turn_id="t")
        row, = self.pull(actor=self.a)["turns"]
        self.assertIn("桌面委托", row["request"]["text"])
        self.assertNotIn("private payload", str(row))
        self.assertEqual(row["answers"], [{"text": "desktop result"}])
        self.turn("typed later", "user result")
        row, = self.pull(actor=self.a)["turns"]
        self.assertEqual(row["request"]["text"], "typed later")
        self.assertEqual(row["answers"], [{"text": "user result"}])

    def test_desktop_created_root_rejects_attached_agents_or_changed_provenance(self):
        self.desktop_root()
        with patch.dict(os.environ, CODEX_THREAD_ID=self.sid):
            for col in ("attached_thread_parent_id", "agent_path", "originator", "source", "thread_source"):
                with self.subTest(col=col):
                    sql(self.cdb, f"UPDATE threads SET {col}='other'")
                    with self.assertRaises(ValueError):
                        self.cli("bind")
                    sql(self.cdb, f"UPDATE threads SET {col}=?", (self.meta.get(col),))
            self.cpath.write_bytes(self.cpath.read_bytes().replace(b"Codex Desktop", b"not desktop"))
            with self.assertRaises(ValueError):
                self.cli("bind")

    def test_no_guesses_children_or_other_projects(self):
        with self.assertRaises(ValueError):
            self.cli("bind")
        with patch.dict(os.environ, CODEX_THREAD_ID=self.sid, ANTIGRAVITY_CONVERSATION_ID=self.aid):
            with self.assertRaises(ValueError):
                self.cli("bind")
        sql(self.cdb, "UPDATE threads SET attached_thread_parent_id='parent'")
        with self.assertRaises(ValueError):
            self.cli("bind", actor=self.c)
        sql(self.adb, "INSERT INTO conversation_parents VALUES(?,'parent')", (self.aid,))
        with self.assertRaises(ValueError):
            self.cli("bind", actor=self.a)
        sql(self.adb, "DELETE FROM conversation_parents")
        self.cli("bind", actor=self.a)
        other = self.home / "other"
        other.mkdir()
        with patch.object(Path, "cwd", return_value=other):
            self.cli("project", "add", "other", "--apply")
            with self.assertRaises(ValueError):
                self.cli("bind", actor=self.a)
        sql(self.adb, "UPDATE conversation_summaries SET workspace_uris=?", (json.dumps([str(other)]),))
        self.assertFalse(self.cli("status")["ready"])

    def test_partial_tail_and_source_rewrite(self):
        self.link()
        self.ag("question", "new")
        pos = self.apath.stat().st_size
        self.ag("reply", "show")
        body = self.apath.read_bytes()
        self.apath.write_bytes(body[:-2])
        self.assertEqual(self.pull()["status"], "pending")
        self.apath.write_bytes(body)
        self.assertEqual(self.pull()["turns"][0]["answers"][0]["text"], "show")
        self.apath.write_bytes(body[:pos] + body[pos:].replace(b"show", b"mask"))
        self.assertTrue(self.pull()["superseded"])

    def test_concurrent_consumers(self):
        self.link("--include-current")
        command = [BIN, "--as", self.c, "resume"]
        procs = [subprocess.Popen(command, cwd=self.work, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                 for _ in range(4)]
        results = []
        for p in procs:
            stdout, stderr = p.communicate(timeout=10)
            self.assertEqual(p.returncode, 0, stderr)
            results.append(json.loads(stdout)["status"])
        self.assertEqual(sorted(results), ["empty"]*3 + ["ok"])

    def test_status_observes_lifecycle_and_does_not_claim_liveness(self):
        self.link()
        result = self.cli("status")
        self.assertTrue(result["ready"])
        self.assertEqual(result["bindings"]["codex"]["last_event"], "task_complete")
        self.assertEqual(result["bindings"]["antigravity"]["last_event"], "PLANNER_RESPONSE")
        self.turn("private question", "private reply", finish=False)
        result = self.cli("status")
        self.assertEqual(result["bindings"]["codex"]["last_event"], "task_started")
        self.assertNotIn("private", str(result))
        self.assertEqual(self.cli("doctor")["cache"], "absent")

    def test_in_flight_bind_tool_does_not_hide_the_current_ag_input(self):
        self.ag("question", "bind and start")
        self.ag("reply", tool_calls=[{"name": "exit_plan_mode"}])
        self.ag("GENERIC")
        self.ag("SYSTEM_MESSAGE")
        self.ag("CHECKPOINT")
        self.ag("reply", tool_calls=[{"name":"run_command"}])
        sql(self.adb, "UPDATE conversation_summaries SET step_count=5")
        self.link("--include-current")
        self.ag("reply", "started")
        self.assertEqual(self.pull()["turns"][0]["request"]["text"], "bind and start")
        sql(self.adb, "UPDATE conversation_summaries SET step_count=2")
        self.assertTrue(self.pull()["superseded"])
        with self.assertRaisesRegex(ValueError, "起点"):
            self.pull("--replay")
        with self.assertRaisesRegex(ValueError, "完整落盘"):
            self.cli("bind", "--restart", actor=self.a)

    def test_bind_does_not_step_over_unconfirmed_users_or_answers(self):
        for kind in ("reply", "question", "UNKNOWN"):
            self.ag("SYSTEM_MESSAGE")
            last = self.step
            self.ag(kind)
            sql(self.adb, "UPDATE conversation_summaries SET step_count=?", (last,))
            with self.assertRaisesRegex(ValueError, "完整落盘"):
                self.cli("bind", actor=self.a)
        self.assertFalse(self.state.exists())

    def test_single_concurrent_append_retries_without_duplicate_delivery(self):
        from ai_bridge import turns
        self.link()
        self.ag("question", "new")
        self.ag("reply", "answer")
        read = turns._row
        appended = False

        def concurrent(fd, *args):
            nonlocal appended
            if Path(fd.name) == self.apath and fd.tell() and not appended:
                appended = True
                self.ag("reply", "later")
            return read(fd, *args)
        with patch.object(turns, "_row", side_effect=concurrent):
            self.assertEqual(self.pull()["turns"][0]["answers"], [{"text": "answer"}])
        self.assertTrue(appended)
        self.assertEqual(self.pull()["turns"][0]["answers"], [{"text": "later"}])
        self.assertEqual(self.pull()["status"], "empty")

    def test_bad_cursors_get_a_diagnostic_in_an_active_chat(self):
        self.link()
        self.state.write_text('{"ends":[]}')
        with patch.dict(os.environ, CODEX_THREAD_ID=self.sid):
            result = self.cli("-p", "sample", "doctor")
            self.assertEqual(result["errors"], ["binding.json"])
            with self.assertRaises(ValueError):
                self.pull()

    def test_damaged_optional_files_do_not_disable_a_handoff(self):
        self.link("--include-current")
        (self.state.parent / "index.sqlite3").write_bytes(b"damaged")
        result = self.pull()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.pull()["status"], "empty")

    def test_legacy_memory_binding_loads_read_only_and_retires_on_save(self):
        self.link()
        self.ag("question", "after-legacy")
        self.ag("reply", "delivered-ok")
        before = json.loads(self.state.read_bytes())
        legacy = json.loads(self.state.read_bytes())
        legacy["seen"] = {"codex": "a" * 24, "antigravity": "b" * 24}
        legacy["included"] = {"codex": "a" * 24}
        legacy["compact"] = {"codex": "c" * 64, "antigravity": [0, 10, 1, "deadbeef"]}
        for end in legacy["ends"].values():
            end["memory"] = True
        self.state.write_text(json.dumps(legacy))
        raw = self.state.read_bytes()
        status = self.cli("status")
        self.assertTrue(status["ready"])
        self.assertNotIn("memory", status["bindings"]["codex"])
        self.assertEqual(self.state.read_bytes(), raw)
        out = self.pull()
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["turns"][0]["answers"][0]["text"], "delivered-ok")
        saved = json.loads(self.state.read_bytes())
        for retired in ("seen", "included", "compact"):
            self.assertNotIn(retired, saved)
        for end in saved["ends"].values():
            self.assertNotIn("memory", end)
        # Legacy read.note field is also tolerated and retired cleanly.
        saved["read"]["antigravity"]["note"] = "a" * 24
        self.state.write_text(json.dumps(saved))
        self.assertEqual(self.cli("recover", "last", actor=self.c)["status"], "ok")
        # Removed CLI memory subcommand and flags exit with parser error (code 2).
        for argv in (["-p", "sample", "project", "memory"],
                     ["-p", "sample", "bind", "--memory"],
                     ["-p", "sample", "bind", "--no-memory"],
                     ["-p", "sample", "recover", "memory"]):
            proc = subprocess.run([BIN, *argv], cwd=self.home,
                                  env=os.environ | {"HOME": str(self.home)},
                                  text=True, capture_output=True)
            self.assertEqual(proc.returncode, 2, argv)

    def test_legacy_cursor_note_pending_offer_settles_without_duplicate_delivery(self):
        from ai_bridge import delivery
        self.link()
        self.ag("question", "first-q")
        self.ag("reply", "first-a")
        self.assertEqual(self.pull()["status"], "ok")
        self.ag("question", "second-q")
        self.ag("reply", "second-a")

        # Build the post-second-turn cursor using a throwaway copy, then inject a
        # pre-retirement read["antigravity"]["note"] and a matching sealed offer.
        pre_state = json.loads(self.state.read_bytes())
        self.assertEqual(self.pull()["turns"][0]["answers"][0]["text"], "second-a")
        next_cursor = json.loads(self.state.read_bytes())["read"]["antigravity"]
        next_cursor["note"] = "b" * 24

        pre_state["read"]["antigravity"]["note"] = "a" * 24
        self.state.write_text(json.dumps(pre_state))
        project = scope.named(self.base / "config", self.base / "config" / "sample.local.toml")
        pair_for_base = binding.Pair(project)
        # Preserve legacy note when computing the pre-upgrade base hash.
        pair_for_base.read["antigravity"]["note"] = "a" * 24
        offer = {
            "base": delivery._base(pair_for_base, "codex", "antigravity"),
            "anchor": pre_state["ends"]["codex"]["start"],
            "cursor": next_cursor,
            "turn": "legacy-turn",
            "user": "legacy-user",
            "receipt": "abcd1234",
        }
        offer["seal"] = delivery._seal(offer)
        pre_state["offers"] = {"codex": offer}
        self.state.write_text(json.dumps(pre_state))

        pair = binding.Pair(project)
        self.assertEqual(pair.read["antigravity"].get("note"), "a" * 24)
        src = pair.verified("codex", self.sid)
        with patch.object(delivery, "_complete", return_value=True):
            delivery.settle(pair, src)
        pair.save()

        settled = json.loads(self.state.read_bytes())
        self.assertFalse(settled.get("offers"))
        self.assertNotIn("note", settled["read"]["antigravity"])
        self.assertEqual(settled["read"]["antigravity"]["end"], next_cursor["end"])
        self.assertEqual(self.pull()["status"], "empty")

    def test_moved_runtime_state_cannot_end_up_next_to_source(self):
        path = self.base / "config/sample.local.toml"
        text = path.read_text()
        path.write_text(text.replace(str(self.base / "data"),str(BIN.parent / "state")))
        with self.assertRaisesRegex(ValueError, "源码"):
            self.cli("project", "list")
        path.write_text(text.replace(str(self.base / "data"),str(self.base / "config")))
        with self.assertRaisesRegex(ValueError, "state_dir"):
            self.cli("project", "list")

    def test_pending_codex_tail_is_not_reparsed_without_a_change(self):
        self.link()
        self.turn("work", "answer", finish=False)
        self.assertEqual(self.pull(actor=self.a)["status"], "pending")
        before = self.state.stat().st_mtime_ns
        with patch("ai_bridge.turns.scan", side_effect=AssertionError("reread unchanged tail")):
            self.assertEqual(self.pull(actor=self.a)["status"], "pending")
        self.assertEqual(before, self.state.stat().st_mtime_ns)
        self.cx("event_msg", type="task_complete", turn_id="t")
        self.assertEqual(self.pull(actor=self.a)["status"], "ok")

    def test_cache_cannot_hide_rewinds_or_metadata_only_changes(self):
        self.link()
        self.ag("question", "evaluate")
        self.ag("reply", "outdated")
        self.pull()
        self.assertEqual(self.pull()["status"], "empty")
        sql(self.adb, "UPDATE conversation_summaries SET step_count=3")
        self.assertTrue(self.pull()["superseded"])
        self.assertEqual(self.pull("--reset")["status"], "pending")
        self.ag("reply", "current", step=3)
        self.assertEqual(self.pull()["turns"][0]["answers"], [{"text": "current"}])
        self.assertEqual(self.pull()["status"], "empty")
        self.ag("question", "revoked", step=0)
        self.assertTrue(self.pull()["superseded"])
        with self.assertRaisesRegex(ValueError, "起点"):
            self.pull("--replay")

    def test_active_physical_page_identity_and_discarded_fork(self):
        self.link()
        self.page()
        self.turn("request", "reply")
        page = self.cpath
        physical = "codex@wsl:" + page.stem[-36:]
        self.page()
        self.assertTrue(self.cli("bind", actor=physical)["unchanged"])
        sql(self.cdb, "UPDATE threads SET rollout_path=?", (str(next(
            p for p in page.parent.iterdir() if p.stem.endswith(self.sid))),))
        with self.assertRaises(ValueError):
            self.cli("bind", actor=physical)

    def test_both_ends_in_home_or_unassigned_have_separate_scopes(self):
        sql(self.adb, "UPDATE conversation_summaries SET workspace_uris=?, project_id='home'",
            (json.dumps([self.home.as_uri()]),))
        self.link()
        self.ag("question", "bridge")
        self.ag("reply", "new")
        self.assertEqual(self.pull()["status"], "ok")
        self.assertEqual(self.cli("search", "bridge")["results"], [])
        other = self.home / "different"
        other.mkdir()
        with patch.object(Path, "cwd", return_value=other):
            with self.assertRaisesRegex(ValueError, "已绑定"):
                self.cli("project", "add", "different", "--include", self.a, "--apply")
            self.cli("project", "add", "different", "--apply")
            with self.assertRaisesRegex(ValueError, "已绑定"):
                self.cli("project", "link", self.a, "--apply")
            with self.assertRaises(ValueError):
                self.pull()

    def test_rebinding_after_private_gap_never_shares_it(self):
        self.link("--include-current")
        self.assertEqual(self.pull()["status"], "ok")
        self.cli("bind", "--remove", "antigravity")
        self.ag("question", "private")
        self.ag("reply", "never deliver")
        self.cli("bind", "--future-only", actor=self.a)
        self.codex()
        self.turn("open", "second conversation")
        self.cli("bind", "--replace", "--future-only", actor=self.c)
        self.assertEqual(self.pull()["status"], "empty")
        self.ag("question", "authorized")
        self.ag("reply", "ok")
        out = self.pull("--turns", "3")
        self.assertEqual(len(out["turns"]), 1)
        self.assertNotIn("private", str(out))

    def test_many_replies_are_delivered_in_order_without_skips(self):
        self.link()
        self.ag("question", "long")
        for n in range(32):
            self.ag("reply", "x" + str(n))
        rows = self.pull()["turns"]
        self.assertEqual([t.get("continuation", False) for t in rows], [False, True, True, True])
        seen = [v["text"] for row in rows for v in row["answers"]]
        self.assertEqual(self.pull()["status"], "empty")
        self.assertEqual(seen, [f"x{i}" for i in range(32)])

    def test_full_budget_keeps_substance_and_latest_even_when_truncated(self):
        self.link()
        self.ag("question", "q"*500)
        for n in (15305, 9129, 145):
            self.ag("reply", "a"*n)
        row, = self.pull()["turns"]
        sizes = [len(a["text"]) + len(a.get("tail", "")) for a in row["answers"]]
        self.assertEqual(len(row["request"]["text"]), 500)
        self.assertEqual(sum(sizes), 12288-500)
        self.assertGreater(sizes[0], 2000)
        self.assertGreaterEqual(sizes[1], 80)
        self.assertEqual(sizes[2], 145)
        self.assertTrue(all("expand_ref" in a for a in row["answers"][:2]))
        self.ag("question", "next")
        self.ag("reply", "a"*4200)
        self.ag("question", "after")
        self.ag("reply", "b"*2200)
        rows = self.pull("--turns", "3")["turns"]
        self.assertEqual([t["request"]["text"] for t in rows], ["next", "after"])
        self.assertEqual([t["answers"] for t in rows], [[{"text": "a"*4200}], [{"text": "b"*2200}]])

    def test_ag_incomplete_payload_and_hidden_fields_are_explicit(self):
        self.link()
        self.ag("question", "question")
        self.ag("reply", "not ready", status="RUNNING")
        self.assertEqual(self.pull()["status"], "pending")
        self.ag("reply", "completed", step=self.step-1)
        self.assertEqual(self.pull()["turns"][0]["answers"], [{"text": "completed"}])
        self.ag("question", "next")
        self.ag("reply", "no text", truncated_fields=["content"])
        row, = self.pull()["turns"]
        self.assertIn("已省略", row["answers"][0]["text"])
        self.assertNotIn("no text", str(row))

    def test_codex_lifecycle_mismatch_error_and_recovery(self):
        self.link()
        self.cx("event_msg", type="task_started", turn_id="t")
        self.message("user", "question")
        self.cx("event_msg", type="turn_aborted", turn_id="t")
        self.assertEqual(self.pull(actor=self.a)["status"], "gap")
        self.turn("replacement", "done")
        result = self.pull(actor=self.a)
        self.assertTrue(result["gaps"])
        self.assertEqual(result["turns"][0]["request"]["text"], "replacement")
        self.turn("wrong", "unconfirmed", finish=False)
        self.cx("event_msg", type="task_complete", turn_id="stranger")
        before = self.state.read_bytes()
        with self.assertRaises(ValueError):
            self.pull(actor=self.a)
        self.assertEqual(before, self.state.read_bytes())

    def test_binding_survives_a_history_rebuild_and_never_becomes_history(self):
        self.link()
        self.ag("question", "temporary")
        self.ag("reply", "temporary")
        self.pull()
        before = self.state.read_bytes()
        self.cli("project", "sync", "--rebuild")
        self.assertEqual(self.state.read_bytes(), before)
        self.assertFalse(self.cli("search", "temporary")["results"])
        self.assertEqual(self.pull()["status"], "empty")
        self.cli("bind", "--remove", "antigravity")
        self.assertFalse(self.cli("search", "temporary")["results"])

    def test_every_edit_uses_the_current_version_and_refuses_overlong_stdin(self):
        proc = subprocess.run([BIN, "project", "memory", "--append", "--apply"], input=" "*16384+"tail",
                              cwd=self.work, text=True, capture_output=True)
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn("tail", proc.stderr)
        self.assertFalse((self.base / "memory").exists())

    def test_untrusted_current_project_cannot_change_workspaces_mid_turn(self):
        self.link("--include-current")
        self.cx("turn_context", cwd=str(self.home / "unrelated"))
        self.turn("different project", "hidden")
        with self.assertRaisesRegex(ValueError, "工作区"):
            self.pull(actor=self.a)

    def test_desktop_identity_must_match_an_explicit_override(self):
        self.link()
        with patch.dict(os.environ, CODEX_THREAD_ID=self.sid):
            with self.assertRaises(ValueError):
                self.pull(actor=self.a)
            self.assertTrue(self.cli("bind", actor=self.c)["unchanged"])


class RedactionTests(unittest.TestCase):
    def test_mask_only_the_value_in_technical_discussions(self):
        from ai_bridge.privacy import visible_text
        discussion = "示例 token: 8192，auth=auto。auth=a 字段和 <think>、<SYSTEM_MESSAGE> 示例保留"
        self.assertEqual(visible_text(discussion), discussion)
        self.assertEqual(visible_text("开头 <thinking>private</thinking> 正文"), "开头 [已省略内部字段] 正文")
        for secret in ("sk-"+"q"*23, "AIza"+"v"*35, "ghp_"+"y"*36, "AKIA"+"X"*16):
            with self.subTest(prefix=secret[:2]):
                self.assertEqual(visible_text("此前"+secret+"之后"), "此前[REDACTED]之后")
        body = "开始\n-----BEGIN PRIVATE KEY-----\nhidden\n-----END PRIVATE KEY-----\n结束"
        self.assertEqual(visible_text(body), "开始\n[REDACTED]\n结束")

    def test_credential_forms_redact_before_clipping_and_are_idempotent(self):
        from ai_bridge.privacy import visible_text
        for form in ("token=placeholder-value", "password: 'placeholder value'", "--api-key placeholder",
                     "Authorization: Bearer placeholder", "cookie: auth=placeholder; user=username",
                     "https://" + "name:placeholder@" + "example.invalid", "api_key=\"placeholder\""):
            text = visible_text("keep\n" + form + "\nend")
            self.assertNotIn("placeholder", text)
            self.assertIn("[REDACTED]", text)
            self.assertEqual(visible_text(text), text)
            self.assertTrue(text.startswith("keep") and text.endswith("end"))
