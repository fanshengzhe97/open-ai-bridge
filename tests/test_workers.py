"""On-demand worker-tree search in isolated copies of both desktop formats."""
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch
import uuid

from ai_bridge import workers
from ai_bridge.adapters import worker_logs
from tests import test_bridge, test_wait_receipts
from tests.test_bridge import STAMP, append, sql


def cx(kind, **fields):
    return dict(type=kind, timestamp=STAMP, payload=fields)


def ag(sender, body, step=0):
    return dict(type="SYSTEM_MESSAGE", source="SYSTEM", status="DONE", step_index=step, created_at=STAMP,
                content="Client notice.\n\n<SYSTEM_MESSAGE>\n[Message] timestamp=now "
                        f"sender={sender} priority=MESSAGE_PRIORITY_HIGH content={body}\n</SYSTEM_MESSAGE>")


def answer(text, step, **extra):
    return dict(type="PLANNER_RESPONSE", source="MODEL", status="DONE", step_index=step, created_at=STAMP,
                content=text, thinking="RAW_THOUGHT") | extra


def write(path, rows):
    path.write_bytes(b"")
    for row in rows:
        append(path, row)


class WorkerTests(unittest.TestCase):
    def setUp(self):
        f = self.f = test_bridge.PairTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        sql(f.cdb, "CREATE TABLE thread_spawn_edges(parent_thread_id, child_thread_id, status)")
        for who in (f.c, f.a):
            f.cli("bind", "--backfill", "0", "--no-workers", actor=who)

    def allow(self, who):
        return self.f.cli("bind", "--workers", actor=who)

    def find(self, query, *args, source="antigravity", local=False):
        side = self.f.c if (source == "codex") == local else self.f.a
        return self.f.cli("search", "--workers", *([] if local else ["--peer"]), *args, "--", query, actor=side)

    def ag_child(self, body="AG conclusion", report="AG report", *, start=True, question="assigned"):
        f = self.f
        job = test_wait_receipts.WaitReceipts()
        job.f = f
        cid = job.worker = job.add_child()
        if start:
            job.start(question, announce=False)
        path = f.adb.parent / "brain" / cid / ".system_generated/logs/transcript_full.jsonl"
        path.parent.mkdir(parents=True)
        rows = [ag(f.aid, "RAW_PROMPT"), answer("RAW_ARGS", 1, tool_calls=[{"name": "send_message"}]),
                dict(type="GENERIC", source="MODEL", step_index=2, status="DONE", content="RAW_OUTPUT"),
                answer(body, 3)]
        write(path, rows)
        sql(f.adb, "UPDATE conversation_summaries SET step_count=? WHERE conversation_id=?", (len(rows), cid))
        if report is not None:
            f.ag("SYSTEM_MESSAGE", ag(cid, report)["content"])
            f.ag("reply", "parent says OK")
        return cid, path, rows

    def cx_child(self, body="CX conclusion", inherited=True, parent="t"):
        f = self.f
        cid, agent = str(uuid.uuid4()), "/root/worker"
        path = f.cpath.with_name("rollout-date-" + cid + ".jsonl")
        launch = dict(parent_thread_id=f.sid, agent_path=agent, depth=1)
        meta = dict(f.meta, id=cid, parent_thread_id=f.sid, agent_path=agent, thread_source="subagent",
                    source=dict(subagent=dict(thread_spawn=launch)))
        tid = str(uuid.uuid4())
        attribution = dict(parent_turn_id=parent, root_turn_id=parent, turn_id=tid, initiating_agent_path="/root")
        turn = [cx("event_msg", type="task_started", turn_id=tid, turn_attribution=attribution, root_turn_id=parent),
                cx("turn_context", cwd=str(f.home), turn_id=tid),
                cx("response_item", type="reasoning", content="RAW_REASONING"),
                cx("response_item", type="function_call_output", output="RAW_OUTPUT"),
                cx("response_item", type="message", role="assistant", phase="commentary",
                   content=[dict(type="output_text", text="RAW_COMMENT")]),
                cx("response_item", type="message", role="assistant", phase="final_answer",
                   content=[dict(type="output_text", text=body)], internal_chat_message_metadata_passthrough={"turn_id": tid}),
                cx("event_msg", type="task_complete", turn_id=tid, last_agent_message=body)]
        rows = [cx("session_meta", **meta)]
        if inherited:
            rows.extend(json.loads(line) for line in f.cpath.read_bytes().splitlines())
            rows[0]["payload"].update(forked_from_id=f.sid, subagent_history_start_ordinal=len(rows))
            rows.append(cx("event_msg", type="thread_settings_applied", thread_id=cid))
        rows.extend(turn)
        write(path, rows)
        sql(f.cdb, """INSERT INTO threads VALUES(?,?,?,'user','account','subagent',?,'paginated',NULL,0,'t',0)""",
            (cid, str(path), str(f.home), agent))
        sql(f.cdb, "INSERT INTO thread_spawn_edges VALUES(?,?,'open')", (f.sid, cid))
        return cid, path, rows

    def test_restart_preserves_only_an_automatically_resumed_assignment(self):
        from tests.test_restarts import notice
        f = self.f
        self.allow(f.a)
        cid, path, rows = self.ag_child(report=None)
        rows.extend([ag(f.aid, "", 4) | {"content": notice("NORMAL")}, answer("auto reply", 5),
                     ag(f.aid, "", 6) | {"content": notice()}, answer("stopped reply", 7),
                     ag(f.aid, "", 8) | {"content": notice("NORMAL")}, answer("stale reply", 9),
                     ag(f.aid, "fresh", 10), answer("renewed reply", 11)])
        write(path, rows)
        sql(f.adb, "UPDATE conversation_summaries SET step_count=? WHERE conversation_id=?", (len(rows), cid))
        out = self.find("reply")
        self.assertEqual({r["excerpt"] for r in out["results"]}, {"auto reply", "renewed reply"})
        self.assertEqual(out["skipped_answers"], 2)

    def test_opt_out_is_per_source_without_implicit_directory_or_history_access(self):
        f = self.f
        self.ag_child()
        self.cx_child()
        before = f.state.read_bytes()
        with patch.object(worker_logs, "roster", side_effect=AssertionError):
            for side in ("codex", "antigravity"):
                for local in (False, True):
                    with self.assertRaisesRegex(ValueError, "未授权"):
                        self.find("conclusion", source=side, local=local)
        self.assertEqual(before, f.state.read_bytes())
        self.assertTrue(self.allow(f.a)["workers"])
        self.assertTrue(self.allow(f.a)["unchanged"])
        self.assertTrue(self.find("AG conclusion")["results"])
        with self.assertRaisesRegex(ValueError, "未授权"):
            self.find("CX conclusion", source="codex")
        status = f.cli("status")["bindings"]
        self.assertTrue(status["antigravity"]["workers"])
        self.assertFalse(status["codex"]["workers"])

    def test_ordinary_sync_recovery_index_and_export_do_not_include_workers(self):
        f = self.f
        for actor in (f.c, f.a):
            self.allow(actor)
        self.cx_child()
        self.ag_child()
        with patch.object(worker_logs, "read", side_effect=AssertionError), \
                patch.object(worker_logs, "roster", side_effect=AssertionError):
            for actor in (f.c, f.a):
                self.assertEqual(f.cli("search", "--peer", "conclusion", actor=actor)["results"], [])
                self.assertNotIn("AG report", str(f.cli("export", "--peer", actor=actor, commit=False)))
                for result in (f.pull(actor=actor), f.cli("recover", "peer", actor=actor)):
                    self.assertNotIn("conclusion", str(result))
                    self.assertNotIn("AG report", str(result))
            f.cli("project", "sync")
            self.assertEqual(f.cli("search", "conclusion")["results"], [])
        self.assertFalse(any(marker in path.read_bytes() for path in f.state.parent.iterdir()
                             if path.is_file() for marker in (b"AG report", b"conclusion", b"RAW_")))

    def test_both_directions_have_provenance_and_never_persist_or_acknowledge(self):
        f = self.f
        a, _, _ = self.ag_child()
        c, _, _ = self.cx_child()
        f.pull()
        before = json.loads(f.state.read_bytes())
        for actor in (f.a, f.c):
            self.allow(actor)
        after = json.loads(f.state.read_bytes())
        for endpoint in after["ends"].values():
            self.assertTrue(endpoint.pop("worker_grant"))
        self.assertEqual(after, before)
        files = {p: p.read_bytes() for p in f.base.rglob("*") if p.is_file()}
        for source, cid, owner, receiver in (("codex", c, f.c, f.a), ("antigravity", a, f.a, f.c)):
            out = self.find("conclusion", source=source)
            self.assertEqual(out["scope"], "peer_workers")
            self.assertEqual(out["parent"], owner)
            own = self.find("conclusion", source=source, local=True)
            self.assertEqual(own["scope"], "local_workers")
            self.assertEqual(out["results"], own["results"])
            hit, = out["results"]
            self.assertEqual((hit["worker"], hit["role"]), (cid, "assistant"))
            for actor in (owner, receiver):
                extra = f.cli("expand", hit["expand_ref"], actor=actor)
                self.assertEqual((extra["text"], extra["worker"]), (hit["excerpt"], cid))
                self.assertEqual(extra["parent_ref"], hit["parent_ref"])
                parent = f.cli("expand", hit["parent_ref"], actor=actor)
                self.assertEqual(parent["role"], "user")
                self.assertEqual(parent["text"], "old codex" if source == "codex" else "assigned")
            self.assertNotIn("RAW_", str(out))
            self.assertFalse(self.find("RAW_", source=source)["results"])
        self.assertEqual(files, {p: p.read_bytes() for p in f.base.rglob("*") if p.is_file()})

    def test_parent_ref_never_guesses_a_later_question_or_an_unsealed_turn(self):
        f = self.f
        self.allow(f.a)
        self.allow(f.c)
        child, _, _ = self.ag_child(report=None)
        self.assertNotIn("parent_ref", self.find("AG conclusion")["results"][0])
        f.ag("question", "interruption")
        f.ag("reply", "unrelated")
        f.ag("SYSTEM_MESSAGE", ag(child, "worker report")["content"])
        f.ag("reply", "verified response")
        report, = self.find("worker report")["results"]
        self.assertEqual(f.cli("expand", report["parent_ref"], actor=f.c)["text"], "assigned")
        f.turn("duplicate task ID", "other answer")
        self.cx_child()
        self.assertNotIn("parent_ref", self.find("CX conclusion", source="codex")["results"][0])

    def test_completed_child_of_interrupted_parent_has_no_invented_request_citation(self):
        f = self.f
        self.allow(f.c)
        f.cx("event_msg", type="task_started", turn_id="unfinished")
        f.message("user", "unfinished", tid="unfinished")
        f.cx("event_msg", type="turn_aborted", turn_id="unfinished")
        self.cx_child(parent="unfinished")
        hit, = self.find("CX conclusion", source="codex")["results"]
        self.assertNotIn("parent_ref", hit)

    def test_reports_keep_their_original_question_reference(self):
        f = self.f
        self.allow(f.a)
        self.ag_child()
        f.ag("question", "next task")
        f.ag("reply", "another answer")
        hits = self.find("AG")["results"]
        self.assertEqual({h["role"] for h in hits}, {"report", "assistant"})
        parent, = {h["parent_ref"] for h in hits}
        self.assertEqual(f.cli("expand", parent, actor=f.c)["text"], "assigned")

    def test_disable_and_reenable_cannot_revive_old_refs(self):
        f = self.f
        self.ag_child()
        self.allow(f.a)
        ref = self.find("conclusion")["results"][0]["expand_ref"]
        for flag in ("--no-workers", "--no-history"):
            self.assertFalse(f.cli("bind", flag, actor=f.a)["workers"])
            with self.assertRaisesRegex(ValueError, "未授权"):
                f.cli("expand", ref, actor=f.c)
            f.cli("bind", "--history", "--workers", actor=f.a)
            with self.assertRaisesRegex(ValueError, "引用"):
                f.cli("expand", ref, actor=f.c)
            ref = self.find("conclusion")["results"][0]["expand_ref"]

    def test_replacing_removing_or_restarting_one_end_retires_grants(self):
        f = self.f
        self.ag_child()
        self.allow(f.a)
        self.allow(f.c)
        ref = self.find("conclusion")["results"][0]["expand_ref"]
        f.cli("bind", "--restart", actor=f.c)
        self.assertFalse(any(s["workers"] for s in f.cli("status")["bindings"].values()))
        self.allow(f.a)
        with self.assertRaisesRegex(ValueError, "引用"):
            f.cli("expand", ref, actor=f.c)
        f.codex()
        f.turn("new", "reply")
        f.cli("bind", "--replace", actor=f.c)
        self.assertFalse(f.cli("status")["bindings"]["antigravity"]["workers"])
        self.allow(f.c)
        f.cli("bind", "--remove", "antigravity")
        self.assertFalse(f.cli("status")["bindings"]["codex"]["workers"])

    def test_no_history_future_only_unbound_and_spoofed_requests_are_rejected(self):
        f = self.f
        self.ag_child()
        self.allow(f.a)
        before = f.state.read_bytes()
        with self.assertRaises(ValueError):
            f.cli("bind", "--workers", "--restart", "--future-only", actor=f.a)
        self.assertEqual(f.state.read_bytes(), before)
        with self.assertRaises(ValueError):
            f.cli("search", "abc", "--workers")
        with self.assertRaises(ValueError):
            f.cli("search", "abc", "--workers", "--peer", actor=f.c.replace(f.sid, "absent"))
        f.cli("bind", "--restart", "--future-only", actor=f.a)
        with self.assertRaises(ValueError):
            self.allow(f.a)
        with self.assertRaises(ValueError):
            self.find("AG conclusion")

    def test_no_inherited_codex_history_or_wrong_worker_identity(self):
        f = self.f
        self.allow(f.c)
        cid, path, rows = self.cx_child()
        self.assertEqual(self.find("old codex reply", source="codex")["results"], [])
        self.assertTrue(self.find("CX conclusion", source="codex")["results"])
        header = rows[0]["payload"]
        boundary = header["subagent_history_start_ordinal"]
        for field, value in (("session_id", cid), ("forked_from_id", cid), ("agent_path", "/root/a/b"),
                             ("creator_user_id", "other"), ("cwd", "/other"), ("history_base", {}),
                             ("subagent_history_start_ordinal", boundary - 1),
                             ("subagent_history_start_ordinal", boundary + 1),
                             ("subagent_history_start_ordinal", True), ("parent_thread_id", cid)):
            with self.subTest(field=field), patch.dict(header, {field: value}):
                write(path, rows)
                self.assertFalse(self.find("CX", source="codex")["results"])
        with patch.dict(header["source"]["subagent"]["thread_spawn"], depth=2):
            write(path, rows)
            self.assertFalse(self.find("CX", source="codex")["results"])
        write(path, rows)
        sql(f.cdb, "INSERT INTO thread_spawn_edges VALUES(?,?,'open')", (str(uuid.uuid4()), cid))
        self.assertFalse(self.find("CX", source="codex")["results"])

    def test_registered_child_workspaces_and_later_turn_directories_are_checked(self):
        f = self.f
        self.allow(f.c)
        cid, path, rows = self.cx_child(inherited=False)
        folder = f.work / "experiments"
        run = folder / "stage-3"
        run.mkdir(parents=True)
        rows[0]["payload"]["cwd"] = str(folder)
        rows[2]["payload"]["cwd"] = str(run)
        write(path, rows)
        # The thread table and rollout header must identify the same workspace.
        self.assertEqual(self.find("CX", source="codex")["skipped_workers"], 1)
        sql(f.cdb, "UPDATE threads SET cwd=? WHERE id=?", (str(folder), cid))
        for local in (False, True):
            hit, = self.find("CX conclusion", source="codex", local=local)["results"]
            self.assertEqual(hit["worker"], cid)
        ref = hit["expand_ref"]
        self.assertEqual(f.cli("expand", ref, actor=f.a)["text"], "CX conclusion")
        with patch.object(Path, "cwd", return_value=folder):
            f.cli("project", "add", "nested", "--apply")
        self.assertEqual(self.find("CX", source="codex")["skipped_workers"], 1)
        with self.assertRaises(ValueError):
            f.cli("expand", ref, actor=f.a)

    def test_worker_context_never_grants_a_sibling_symlink_or_unregistered_home(self):
        f = self.f
        self.allow(f.c)
        cid, path, rows = self.cx_child(inherited=False)
        outside = f.home / "workspace-other"
        outside.mkdir()
        alias = f.work / "link"
        alias.symlink_to(outside)
        loop = f.work / "loop"
        loop.symlink_to(loop)
        for value in (outside, alias, loop, f.home / "unregistered", str(f.work) + "/../workspace/child"):
            with self.subTest(workspace=value):
                rows[2]["payload"]["cwd"] = str(value)
                write(path, rows)
                self.assertEqual(self.find("CX", source="codex")["skipped_workers"], 1)
        rows[2]["payload"]["cwd"] = str(f.work)
        rows[0]["payload"]["cwd"] = str(alias)
        write(path, rows)
        sql(f.cdb, "UPDATE threads SET cwd=? WHERE id=?", (str(alias), cid))
        self.assertFalse(self.find("CX", source="codex")["results"])

    def test_codex_worker_only_releases_completed_matching_answers(self):
        f = self.f
        self.allow(f.c)
        _, path, rows = self.cx_child(inherited=False)
        self.assertTrue(self.find("CX", source="codex")["results"])
        for which, diff in ((1, {"turn_id": "not-the-turn"}), (1, {"root_turn_id": "unrelated"}),
                            (2, {"cwd": "/other"}), (-2, {"status": "incomplete"}),
                            (-1, {"type": "turn_aborted"}), (-1, {"last_agent_message": "not the reply"}),
                            (-1, {"turn_id": "other"})):
            with self.subTest(which=which, field=next(iter(diff))), patch.dict(rows[which]["payload"], diff):
                write(path, rows)
                self.assertFalse(self.find("CX", source="codex")["results"])
        for bad in (rows[:-1], rows + [cx("event_msg", type="thread_rolled_back", num_turns=1)], rows + rows[:1]):
            write(path, bad)
            self.assertFalse(self.find("CX", source="codex")["results"])
        write(path, rows)
        sql(f.cdb, "UPDATE threads SET archived=1 WHERE thread_source='subagent'")
        self.assertFalse(self.find("CX", source="codex")["results"])

    def test_antigravity_verifies_launch_parent_sender_and_worker_boundaries(self):
        f = self.f
        self.allow(f.a)
        self.ag_child("no launch", None, start=False)
        self.assertFalse(self.find("no launch")["results"])
        cid, path, rows = self.ag_child()
        report, = self.find("AG report")["results"]
        self.assertEqual(report["role"], "report")
        for sequence in (rows[1:], [ag(str(uuid.uuid4()), "wrong parent"), *rows[1:]],
                         rows + [answer("invalidated", 1)], [answer("forged", 0), *rows[1:]]):
            write(path, sequence)
            self.assertFalse(self.find("AG")["results"])
        write(path, rows)
        sql(f.adb, "INSERT INTO conversation_parents VALUES(?,?)", (cid, str(uuid.uuid4())))
        self.assertFalse(self.find("conclusion")["results"])
        with self.assertRaises(ValueError):
            f.cli("expand", report["expand_ref"], actor=f.c)

    def test_ag_skip_unsealed_or_external_answer_and_unpublished_steps(self):
        f = self.f
        self.allow(f.a)
        cid, path, rows = self.ag_child(report=None)
        for change in (dict(status="RUNNING"), dict(status="CANCELED"), dict(status="ERROR"),
                       dict(truncated_fields=["content"]), dict(tool_calls=[{"name": "read_file"}]),
                       dict(error="failed"), dict(source="SYSTEM_SDK"), dict(content="<think>AG conclusion</think>")):
            with self.subTest(fields=list(change)):
                write(path, rows[:-1] + [rows[-1] | change])
                self.assertFalse(self.find("AG conclusion")["results"])
        write(path, rows + [answer("future result", 4)])
        self.assertFalse(self.find("future result")["results"])
        self.assertTrue(self.find("AG conclusion")["results"])
        write(path, [rows[0], ag("system", "external", 1), answer("external result", 2),
                     ag(f.aid, "from original parent", 3), answer("resumed result", 4)])
        sql(f.adb, "UPDATE conversation_summaries SET step_count=5 WHERE conversation_id=?", (cid,))
        self.assertFalse(self.find("external")["results"])
        self.assertTrue(self.find("resumed result")["results"])

    def test_report_is_a_validated_native_delivery_not_a_matching_string(self):
        f = self.f
        self.allow(f.a)
        cid, _, _ = self.ag_child(report=None)
        notice = ag(cid, "not admissible")["content"]
        f.ag("reply", notice)
        f.ag("SYSTEM_MESSAGE", notice, source="SYSTEM_SDK")
        f.ag("SYSTEM_MESSAGE", notice, truncated_fields=["content"])
        f.ag("SYSTEM_MESSAGE", notice.partition("</SYSTEM_MESSAGE>")[0])
        f.ag("SYSTEM_MESSAGE", ag("system", notice)["content"])
        f.ag("SYSTEM_MESSAGE", ag(str(uuid.uuid4()), "not admissible")["content"])
        f.ag("SYSTEM_MESSAGE", ag(cid, "real delivery")["content"])
        gone = self.find("not admissible")
        self.assertFalse(gone["results"])
        self.assertGreater(gone["skipped_reports"], 0)
        report, = self.find("real delivery")["results"]
        self.assertEqual(report["role"], "report")
        self.assertEqual(report["excerpt"], "real delivery")

    def test_missing_worker_unsupported_schema_and_untrusted_paths(self):
        f = self.f
        self.allow(f.c)
        _, path, rows = self.cx_child()
        moved = path.with_name("other.jsonl")
        path.rename(moved)
        self.assertEqual(self.find("CX", source="codex")["skipped_workers"], 1)
        path.symlink_to(moved)
        self.assertFalse(self.find("CX", source="codex")["results"])
        path.unlink()
        path.hardlink_to(moved)
        self.assertFalse(self.find("CX", source="codex")["results"])
        path.unlink()
        write(path, rows)
        with path.open("ab") as fd:
            fd.write(b'{"type": "response_item"')
        self.assertFalse(self.find("CX", source="codex")["results"])
        sql(f.cdb, "DROP TABLE thread_spawn_edges")
        with self.assertRaisesRegex(ValueError, "关系"):
            self.find("CX", source="codex")

    def test_unverified_nesting_and_unrelated_workers_do_not_become_sources(self):
        f = self.f
        self.allow(f.a)
        self.allow(f.c)
        child, _, _ = self.ag_child("direct", report=None)
        nested, _, _ = self.ag_child("hidden nested", report=None)
        sql(f.adb, "UPDATE conversation_summaries SET nesting_depth=2,parent_conversation_id=? "
                   "WHERE conversation_id=?", (child, nested))
        self.assertFalse(self.find("hidden nested")["results"])
        sql(f.adb, "UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id=?",
            (json.dumps(["file:///elsewhere"]), child))
        self.assertFalse(self.find("direct")["results"])
        cid, _, _ = self.cx_child("another nested")
        sql(f.cdb, "UPDATE thread_spawn_edges SET parent_thread_id=? WHERE child_thread_id=?", (child, cid))
        with patch.object(worker_logs, "read", side_effect=AssertionError):
            self.assertFalse(self.find("another nested", source="codex")["results"])

    def test_grant_state_and_input_options_fail_closed(self):
        f = self.f
        self.allow(f.a)
        for flags in (("--cached",), ("--documents",), ("--from", "codex"), ("--around", "1"),
                      ("--prior",), ("--limit", "3"), ("--offset", "-1"), ("--since", "bad"),
                      ("--since", "2026-01-02", "--until", "2026-01-01")):
            with self.subTest(flags=flags), self.assertRaises(ValueError):
                self.find("key", *flags)
        for word in ("  ", "q" * 129, "password=do-not-send"):
            with self.assertRaises(ValueError):
                self.find(word)
        with self.assertRaises(ValueError):
            f.cli("bind", "--workers", "--remove", "codex")
        state = json.loads(f.state.read_text())
        state["ends"]["antigravity"]["worker_grant"] = True
        f.state.write_text(json.dumps(state))
        with self.assertRaises(ValueError):
            self.find("key")

    def test_alt_terms_order_offsets_time_range_and_separate_provenance(self):
        self.allow(self.f.a)
        for term in ("first", "second", "third", "fourth"):
            self.ag_child("same data " + term, report=None)
        flags = ("--or", "same", "--since", "2026-01-02", "--until", "2026-01-03")
        page = self.find("THIRD", *flags)
        self.assertEqual(page["results"][0]["excerpt"], "same data third")
        self.assertEqual(page["next_offset"], 2)
        later = self.find("THIRD", *flags, "--offset", "2")
        self.assertNotIn("next_offset", later)
        self.assertEqual(len({v["worker"] for v in page["results"] + later["results"]}), 4)
        self.assertFalse(self.find("same", "--until", "2026-01-02")["results"])
        self.assertFalse(self.find("same", "--since", "2026-01-03")["results"])

    def test_worker_multiword_search_preserves_message_boundary_and_output_cap(self):
        self.allow(self.f.a)
        self.ag_child("alpha", report="beta")
        self.assertFalse(self.find("alpha beta")["results"])
        self.ag_child("alpha " + "🌱" * 900 + " beta", report=None)
        result = self.find("alpha beta")
        hit, = result["results"]
        self.assertEqual(hit["match"], "all_terms")
        self.assertIn("alpha", hit["excerpt"])
        self.assertIn("beta", hit["also"][0])
        self.assertLessEqual(workers._size(result), 1024)

    def test_private_fields_redacted_before_search_and_expand(self):
        for side, actor in (("codex", self.f.c), ("antigravity", self.f.a)):
            self.allow(actor)
            text = "metric password=RESTRICTED result"
            if side == "codex":
                self.cx_child(text)
            else:
                self.ag_child(text, "metric token=RESTRICTED result")
            self.assertFalse(self.find("RESTRICTED", source=side)["results"])
            for r in self.find("metric", source=side)["results"]:
                self.assertIn("[REDACTED]", r["excerpt"])
                self.assertNotIn("RESTRICTED", str(self.f.cli("expand", r["expand_ref"], actor=actor)))

    def test_expand_batch_revalidates_both_sources_and_all_refs(self):
        f = self.f
        self.allow(f.a)
        self.allow(f.c)
        _, path, rows = self.ag_child()
        self.cx_child()
        ra = self.find("AG conclusion")["results"][0]["expand_ref"]
        rc = self.find("CX", source="codex")["results"][0]["expand_ref"]
        out = f.cli("expand", "--batch", ra, rc, ra, actor=f.c)
        self.assertEqual([p["scope"] for p in out["parts"]], ["peer_workers", "local_workers"])
        for flags in (("--cached", ra), (ra[:-1] + "xxx",), (ra[:-1] + "fff",), (ra.replace("wa.", "wc."),)):
            with self.assertRaises(ValueError):
                f.cli("expand", *flags, actor=f.c)
        rows[-1]["content"] = "new answer"
        write(path, rows)
        with self.assertRaises(ValueError):
            f.cli("expand", "--batch", rc, ra, actor=f.c)
        self.assertTrue(self.find("new answer")["results"])

    def test_long_answers_obey_wire_budget_and_can_be_reassembled_exactly(self):
        f = self.f
        self.allow(f.a)
        body = "开头" + '\x60 例子 "\\\n\t\u2028😺' * 200 + "MATCH" + ' \x85\u2029🚀' * 350 + "保留结尾"
        self.ag_child(body, report=body + "说明")
        for length in (1, 2):
            out = self.find("MATCH", "--limit", str(length))
            other = self.find("MATCH", "--limit", str(length), local=True)
            self.assertEqual(out["results"], other["results"])
            self.assertEqual(len(out["results"]), length)
            for result in (out, other):
                self.assertLessEqual(workers._size(result), length * 1024)
            for row in out["results"]:
                self.assertIn("MATCH", row["excerpt"])
                self.assertTrue(row["truncated"])
        for row in out["results"]:
            target = body + ("说明" if row["role"] == "report" else "")
            ref = row["expand_ref"]
            tail = f.cli("expand", "--tail", ref, actor=f.c)
            self.assertTrue(target.endswith(tail["text"]))
            self.assertNotIn("next_ref", tail)
            parts = []
            while ref:
                chunk = f.cli("expand", ref, actor=f.c)
                self.assertTrue(chunk["text"])
                self.assertLessEqual(len(chunk["text"].encode()), 12 * 1024)
                self.assertEqual(chunk.get("skipped_chars", 0), sum(map(len, parts)))
                parts.append(chunk["text"])
                ref = chunk.get("next_ref")
            self.assertEqual("".join(parts), target)

    def test_changing_parent_or_worker_while_scanning_does_not_release_a_stale_answer(self):
        f = self.f
        self.allow(f.a)
        cid, path, rows = self.ag_child()
        read = worker_logs.read

        def detach(*args):
            result = read(*args)
            sql(f.adb, "UPDATE conversation_summaries SET nesting_depth=2 WHERE conversation_id=?", (cid,))
            return result

        with patch.object(worker_logs, "read", side_effect=detach), self.assertRaisesRegex(ValueError, "变化"):
            self.find("AG")
        sql(f.adb, "UPDATE conversation_summaries SET nesting_depth=1 WHERE conversation_id=?", (cid,))
        reader = worker_logs._antigravity

        def append_during(*args):
            yield from reader(*args)
            append(path, answer("later", 4))

        def rewrite_after(*args):
            result = read(*args)
            write(path, rows[:1])
            return result

        for name, operation in (("_antigravity", append_during), ("read", rewrite_after)):
            with patch.object(worker_logs, name, side_effect=operation):
                result = self.find("AG")
                self.assertFalse(result["results"])
                self.assertEqual(result["skipped_workers"], 1)
            write(path, rows)
        self.assertTrue(self.find("AG")["results"])
        routes = worker_logs.routes

        def append_after(*args):
            result = routes(*args)
            f.ag("question", "next")
            return result

        with patch.object(worker_logs, "routes", side_effect=append_after), self.assertRaisesRegex(ValueError, "变化"):
            self.find("AG")

    def test_real_executable_both_sides_preserves_wire_budget_and_creates_no_index(self):
        f = self.f
        self.ag_child("verified AG\n" * 220, report=None)
        self.cx_child("verified CX\u2028" * 220)
        self.allow(f.a)
        self.allow(f.c)
        files = set(f.base.rglob("*"))
        for key, sid, label in (("CODEX_THREAD_ID", f.sid, "AG"), ("ANTIGRAVITY_CONVERSATION_ID", f.aid, "CX")):
            env = dict(os.environ) | {key: sid}
            proc = subprocess.run([test_bridge.BIN, "search", "--peer", "--workers", "--limit", "1", "verified"],
                                  cwd=f.work, env=env, capture_output=True, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(len(proc.stdout.decode().splitlines()), 1)
            self.assertLessEqual(len(proc.stdout), 1024)
            out = json.loads(proc.stdout)
            self.assertEqual(workers._size(out), len(proc.stdout))
            self.assertIn(label, out["results"][0]["excerpt"])
        self.assertEqual(set(f.base.rglob("*")), files)

    def test_ag_worker_can_resume_after_its_own_worker_but_not_after_an_unrelated_delivery(self):
        f = self.f
        self.allow(f.a)
        child, path, items = self.ag_child(report=None)
        nested = str(uuid.uuid4())
        sql(f.adb, "INSERT INTO conversation_summaries VALUES"
                   "(?,2,?,1,2,'outside-of-project','[]','IDLE',0,'test')", (nested, child))
        rows = [items[0], answer("", 1, tool_calls=[{"name": "invoke_subagent"}]),
                dict(type="GENERIC", source="MODEL", status="DONE", step_index=2,
                     content=json.dumps(dict(conversationId=nested))),
                ag(nested, "nested private", 3), answer("direct verified", 4),
                ag(str(uuid.uuid4()), "other", 5), answer("unrelated", 6),
                ag(nested, "nested private", 7), answer("still unrelated", 8),
                ag(f.aid, "new task", 9), answer("direct resumed", 10)]
        write(path, rows)
        sql(f.adb, "UPDATE conversation_summaries SET step_count=? WHERE conversation_id=?", (len(rows), child))
        with patch.object(worker_logs, "read", wraps=worker_logs.read) as reader:
            hits = self.find("direct")["results"]
            self.assertEqual({h["excerpt"] for h in hits}, {"direct verified", "direct resumed"})
            # The nested receipt is genuine but its own log is missing.
            self.assertEqual([c.args[1] for c in reader.call_args_list], [child, nested])
        result = self.find("unrelated", "--or", "nested")
        self.assertFalse(result["results"])
        self.assertEqual(result["skipped_answers"], 2)
        for bad in (dict(name="read_file"), dict(name="unknown")):
            with patch.dict(rows[1], tool_calls=[bad]):
                write(path, rows)
                self.assertFalse(self.find("direct verified")["results"])
        write(path, rows)
        sql(f.adb, "UPDATE conversation_summaries SET project_id='other' WHERE conversation_id=?", (nested,))
        self.assertFalse(self.find("direct verified")["results"])

    def test_repeated_reports_keep_their_origin_but_do_not_drown_out_other_hits(self):
        f = self.f
        self.allow(f.a)
        cid, _, _ = self.ag_child("same receipt", "same receipt")
        for _ in range(3):
            f.ag("SYSTEM_MESSAGE", ag(cid, "same receipt")["content"])
        result = self.find("same receipt")
        self.assertEqual({r["role"] for r in result["results"]}, {"assistant", "report"})
        self.assertNotIn("next_offset", result)
        self.assertEqual(len({r["expand_ref"] for r in result["results"]}), 2)

    def test_codex_parent_activity_allows_confirmed_append_and_rejects_rollback(self):
        f = self.f
        self.allow(f.c)
        self.cx_child()
        read = worker_logs.read

        def progress(*args):
            rows = read(*args)
            f.cx("event_msg", type="token_count")
            return rows

        def rollback(*args):
            rows = read(*args)
            f.cx("event_msg", type="thread_rolled_back", num_turns=1)
            return rows

        with patch.object(worker_logs, "read", side_effect=progress):
            self.assertTrue(self.find("conclusion", source="codex")["results"])
        with patch.object(worker_logs, "read", side_effect=rollback), self.assertRaises(ValueError):
            self.find("conclusion", source="codex")

    def test_worker_background_notifications_use_sender_not_english_wording(self):
        f = self.f
        self.allow(f.a)
        cid, path, rows = self.ag_child(report=None)
        for sender, ok in ((cid + "/task-10", True), (f.aid + "/task-10", False),
                           ("unknown", False), (cid + "/task-name", False), ("system", False)):
            with self.subTest(ok=ok):
                write(path, [rows[0], ag(sender, "后台命令运行状态已更新", 1), answer("after notice", 2)])
                self.assertEqual(bool(self.find("after notice")["results"]), ok)
        first = rows[0] | {"content": rows[0]["content"].partition("</SYSTEM_MESSAGE>")[0]}
        write(path, [first, answer("after notice", 1)])
        self.assertFalse(self.find("after notice")["results"])

    def test_a_busy_worker_cannot_hide_a_stable_sibling(self):
        f = self.f
        self.allow(f.a)
        self.ag_child("steady value 12", report=None)
        moving, path, _ = self.ag_child("live value 10", report=None)
        read = worker_logs.read

        def append_new_step(*args):
            rows = read(*args)
            if args[1] == moving:
                append(path, answer("live value 11", 4))
                sql(f.adb, "UPDATE conversation_summaries SET step_count=5 WHERE conversation_id=?", (moving,))
            return rows

        with patch.object(worker_logs, "read", side_effect=append_new_step):
            result = self.find("value")
        self.assertEqual(result["skipped_workers"], 1)
        self.assertEqual([r["excerpt"] for r in result["results"]], ["steady value 12"])
        self.assertEqual(self.find("live value 11")["results"][0]["worker"], moving)

    def test_parent_workspace_change_and_missing_codex_edge_field_do_not_release_results(self):
        f = self.f
        self.allow(f.c)
        self.cx_child()
        sql(f.cdb, "ALTER TABLE thread_spawn_edges RENAME COLUMN status TO unknown_status")
        with self.assertRaisesRegex(ValueError, "关系"):
            self.find("conclusion", source="codex")
        sql(f.cdb, "ALTER TABLE thread_spawn_edges RENAME COLUMN unknown_status TO status")
        f.cx("turn_context", cwd="/elsewhere")
        with self.assertRaisesRegex(ValueError, "工作区"):
            self.find("conclusion", source="codex")

    def test_worker_cannot_act_as_the_caller_or_grant_its_own_access(self):
        f = self.f
        child_a, _, _ = self.ag_child()
        child_c, _, _ = self.cx_child()
        self.allow(f.a)
        self.allow(f.c)
        before = f.state.read_bytes()
        for ident in ("codex@wsl:" + child_c, "antigravity@wsl:" + child_a):
            with self.assertRaises(ValueError):
                f.cli("bind", "--replace", "--workers", actor=ident)
            for flags in ((), ("--peer",)):
                with self.assertRaises(ValueError):
                    f.cli("search", "--workers", "conclusion", *flags, actor=ident)
        self.assertEqual(before, f.state.read_bytes())

    def test_existing_without_grant_is_not_implicitly_upgraded(self):
        f = self.f
        before = f.state.read_bytes()
        for actor in (f.a, f.c):
            result = f.cli("bind", actor=actor)
            self.assertTrue(result["unchanged"])
            self.assertFalse(result["workers"])
        self.assertEqual(f.state.read_bytes(), before)

    def test_new_full_bindings_default_to_workers_and_opt_out_sticks(self):
        f = self.f
        for side in ("antigravity", "codex"):
            f.cli("bind", "--remove", side)
        for actor in (f.c, f.a):
            bound = f.cli("bind", actor=actor)
            self.assertTrue(bound["workers"])
            self.assertIn("--no-workers", bound["notice"])
        self.cx_child()
        self.ag_child()
        self.assertTrue(self.find("CX", source="codex")["results"])
        self.assertTrue(self.find("AG")["results"])
        self.assertFalse(f.cli("bind", "--no-workers", actor=f.a)["workers"])
        self.assertFalse(f.cli("bind", "--history", actor=f.a)["workers"])
        self.assertTrue(f.cli("bind", actor=f.c)["workers"])
        with self.assertRaisesRegex(ValueError, "未授权"):
            self.find("AG")

    def test_restricted_first_bindings_remain_off_even_if_history_is_added_later(self):
        f = self.f
        for side in ("antigravity", "codex"):
            f.cli("bind", "--remove", side)
        for actor, flag in ((f.c, "--future-only"), (f.a, "--no-history")):
            self.assertFalse(f.cli("bind", flag, actor=actor)["workers"])
            self.assertFalse(f.cli("bind", "--history", actor=actor)["workers"])
            self.assertTrue(self.allow(actor)["workers"])

    def test_first_binding_can_opt_in_and_rebinding_preserves_the_choice(self):
        f = self.f
        for side in ("antigravity", "codex"):
            f.cli("bind", "--remove", side)
        self.ag_child()
        self.assertTrue(self.allow(f.a)["workers"])
        self.assertTrue(self.find("AG report", local=True)["results"])
        f.cli("bind", actor=f.c)
        ref = self.find("AG report")["results"][0]["expand_ref"]
        self.assertTrue(f.cli("bind", actor=f.a)["workers"])
        self.assertTrue(f.cli("bind", actor=f.a)["unchanged"])
        self.assertEqual(f.cli("expand", ref, actor=f.c)["role"], "report")
        self.assertTrue(f.cli("bind", actor=f.c)["workers"])
        f.cli("bind", "--remove", "codex")
        self.assertFalse(f.cli("status")["bindings"]["antigravity"]["workers"])

    def test_only_the_cited_child_file_is_opened_by_expand(self):
        f = self.f
        self.allow(f.a)
        target, _, _ = self.ag_child("specific answer", report=None)
        self.ag_child("another answer", report=None)
        ref = self.find("specific answer")["results"][0]["expand_ref"]
        with patch.object(worker_logs, "read", wraps=worker_logs.read) as reader:
            f.cli("expand", ref, actor=f.c)
        self.assertEqual([call.args[1] for call in reader.call_args_list], [target])
        with self.assertRaises(ValueError):
            f.cli("expand", ref)

    def test_corrupt_child_does_not_supply_a_report_or_hide_other_answers(self):
        f = self.f
        self.allow(f.a)
        _, path, _ = self.ag_child("broken worker", "broken report")
        self.ag_child("available worker", report=None)
        for bad in (b"not-json\n", b"[]\n", b"{}\n", b"{", b"\xff\n"):
            path.write_bytes(bad)
            out = self.find("worker", "--or", "report")
            self.assertEqual(out["skipped_workers"], 1)
            self.assertEqual([r["excerpt"] for r in out["results"]], ["available worker"])
