"""On-demand lookup follows verified ancestry, not a task's label or copied context."""
import json
import unittest
from unittest.mock import patch
import uuid

from ai_bridge.adapters import worker_logs
from tests import test_workers
from tests.test_bridge import append, sql
from tests.test_workers import ag, answer, cx, write


class WorkerTreeTests(unittest.TestCase):
    def setUp(self):
        h = self.h = test_workers.WorkerTests()
        self.addCleanup(h.doCleanups)
        h.setUp()
        self.f = h.f
        self.find = h.find
        for actor in (self.f.c, self.f.a):
            h.allow(actor)

    def cx_next(self, prev, value, *, inherited=False):
        f = self.f
        pid, _, previous = prev
        leader = previous[0]["payload"]["agent_path"]
        depth = leader.count("/")
        turn = next(r["payload"] for r in reversed(previous) if r["payload"].get("type") == "task_started")
        cid, path, rows = self.h.cx_child(value, inherited=False, parent=turn["root_turn_id"])
        header = rows[0]["payload"]
        agent = leader + "/worker"
        header.update(parent_thread_id=pid, agent_path=agent)
        header["source"]["subagent"]["thread_spawn"].update(parent_thread_id=pid, depth=depth, agent_path=agent)
        rows[1]["payload"]["turn_attribution"].update(parent_turn_id=turn["turn_id"], initiating_agent_path=leader)
        if inherited:
            header.update(forked_from_id=pid, subagent_history_start_ordinal=1 + len(previous))
            rows[1:1] = previous + [cx("event_msg", type="thread_settings_applied", thread_id=cid)]
        sql(f.cdb, "UPDATE thread_spawn_edges SET parent_thread_id=? WHERE child_thread_id=?", (pid, cid))
        sql(f.cdb, "UPDATE threads SET agent_path=? WHERE id=?", (agent, cid))
        write(path, rows)
        return cid, path, rows

    def ag_next(self, prev, depth, value, *, before=()):
        f = self.f
        pid, path, rows = prev
        cid = str(uuid.uuid4())
        rows.extend(before)
        pos = len(rows)
        rows.extend([answer("", pos, tool_calls=[{"name": "invoke_subagent"}]),
                     dict(type="GENERIC", source="MODEL", status="DONE", step_index=pos+1,
                          content=json.dumps(dict(conversationId=cid))),
                     ag(cid, "receipt " + value, pos+2)])
        write(path, rows)
        sql(f.adb, "UPDATE conversation_summaries SET step_count=? WHERE conversation_id=?", (len(rows), pid))
        child = f.adb.parent / "brain" / cid / ".system_generated/logs/transcript_full.jsonl"
        child.parent.mkdir(parents=True)
        items = [ag(pid, "INNER_JOB"), answer("result " + value, 1)]
        write(child, items)
        sql(f.adb, "INSERT INTO conversation_summaries VALUES"
                   "(?,2,?,1,?,'outside-of-project','[]','IDLE',0,'test')", (cid, pid, depth))
        return cid, child, items

    def test_multiple_generations_on_both_sides_with_bounded_results(self):
        f = self.f
        state = f.state.read_bytes()
        for side, top, caller, prompt in (("codex", self.h.cx_child(), f.a, "old codex"),
                                          ("antigravity", self.h.ag_child(), f.c, "assigned")):
            with self.subTest(side=side):
                leaf = top
                chain = [top[0]]
                for depth in range(2, 7):
                    prev = leaf
                    body = f"level-{depth} " + "汉" * (4300 if depth == 6 else 900)
                    leaf = (self.cx_next(leaf, body, inherited=depth in (2, 4)) if side == "codex"
                            else self.ag_next(leaf, depth, body))
                    chain.append(leaf[0])
                response = self.find("level-6", source=side)
                hits = response["results"]
                self.assertEqual({h["role"] for h in hits},
                                 {"assistant"} if side == "codex" else {"assistant", "report"})
                self.assertLessEqual(len(json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode()),
                                     len(hits)*1024)
                self.assertEqual(self.find("INNER_JOB", "--or", "RAW_", source=side)["results"], [])
                for row in hits:
                    self.assertEqual((row["depth"], row["parent_worker"], row["worker"]), (6, prev[0], leaf[0]))
                    self.assertEqual(f.cli("expand", row["parent_ref"], actor=caller)["text"], prompt)
                    with patch.object(worker_logs, "read", wraps=worker_logs.read) as trace:
                        page = f.cli("expand", row["expand_ref"], actor=caller)
                    self.assertEqual([x.args[1] for x in trace.call_args_list], chain)
                    self.assertEqual(page["parent_worker"], prev[0])
                    self.assertIn("level-6", page["text"])
                    self.assertTrue(f.cli("expand", page["next_ref"], actor=caller)["text"])
        self.assertEqual(state, f.state.read_bytes())

    def test_independent_root_is_labelled_at_every_depth_and_page(self):
        f = self.f
        original = f.state.read_bytes()
        for side, reader in (("codex", f.a), ("antigravity", f.c)):
            large = "叶级报告" + "数值🙂\n" * 1600
            if side == "codex":
                f.cx("event_msg", type="task_started", turn_id="private")
                f.message("user", "【独立】私有试算", tid="private")
                f.message("assistant", "parent result", "final_answer", tid="private")
                f.cx("event_msg", type="task_complete", turn_id="private")
                top = self.h.cx_child("直属报告", inherited=False, parent="private")
                self.cx_next(top, large, inherited=True)
            else:
                top = self.h.ag_child("直属报告", "直属报告", question="【独立】私有试算")
                self.ag_next(top, 2, large)
            for depth, term in enumerate(("直属报告", "叶级报告"), 1):
                hits = self.find(term, source=side)["results"]
                self.assertEqual({r["role"] for r in hits},
                                 {"assistant"} if side == "codex" else {"assistant", "report"})
                for hit in hits:
                    self.assertTrue(hit["sync_excluded"])
                    self.assertNotIn("parent_ref", hit)
                    self.assertEqual(hit.get("depth", 1), depth)
                    ref = hit["expand_ref"]
                    first = f.cli("expand", ref, actor=reader)
                    self.assertTrue(first["sync_excluded"])
                    if depth == 2:
                        self.assertIn(len(first["text"].encode()), range(12285, 12289))
                        rest = f.cli("expand", first["next_ref"], actor=reader)
                        self.assertTrue(rest["sync_excluded"])
                        self.assertTrue((first["text"] + rest["text"]).endswith(large.rstrip()))
                        self.assertNotIn("next_ref", rest)
                        self.assertTrue(f.cli("expand", "--tail", ref, actor=reader)["sync_excluded"])
            self.assertNotIn("私有试算", str(f.cli("recover", "peer", actor=reader)))
        self.assertEqual(original, f.state.read_bytes())
        for reader in (f.a, f.c):
            self.assertNotIn("私有试算", str(f.pull(actor=reader)))

    def test_selected_report_budget_is_not_a_search_or_batch_increase(self):
        f = self.f
        body = "查证" + "测" * 3400
        self.h.ag_child(body, body)
        hits = self.find("查证")["results"]
        self.assertEqual(len(hits), 2)
        self.assertTrue(all(h.get("truncated") for h in hits))
        for hit in hits:
            result = f.cli("expand", hit["expand_ref"], actor=f.c)
            self.assertEqual(result["text"], body)
            self.assertNotIn("next_ref", result)
            self.assertNotIn("sync_excluded", result)
            self.assertIn("parent_ref", result)
        combined = f.cli("expand", *(h["expand_ref"] for h in hits), actor=f.c)
        self.assertLessEqual(sum(len(r["text"].encode()) for r in combined["parts"]), 12288)
        self.assertTrue(all("next_ref" in r for r in combined["parts"]))

    def test_codex_fork_and_turn_provenance_rechecked_at_every_level(self):
        parent = self.h.cx_child(inherited=False)
        mid = self.cx_next(parent, "middle")
        child, path, rows = self.cx_next(mid, "last result", inherited=True)
        hit, = self.find("last result", source="codex")["results"]
        self.assertEqual(hit["worker"], child)
        start = rows[-7]["payload"]
        for item, change in [(rows[1]["payload"], {"id": parent[0]}),
                             (rows[0]["payload"], {"forked_from_id": self.f.sid}),
                             (start["turn_attribution"], {"parent_turn_id": "t"}),
                             (start["turn_attribution"], {"initiating_agent_path": "/root"}),
                             (start["turn_attribution"], {"root_turn_id": "other"})]:
            with patch.dict(item, change):
                write(path, rows)
                self.assertFalse(self.find("last result", source="codex")["results"])
        write(path, rows)
        sql(self.f.cdb, "UPDATE thread_spawn_edges SET status='closed' WHERE child_thread_id=?", (mid[0],))
        self.assertFalse(self.find("last result", source="codex")["results"])
        with self.assertRaises(ValueError):
            self.f.cli("expand", hit["expand_ref"], actor=self.f.a)

    def test_ag_requires_every_launch_and_sender_and_revokes_whole_tree(self):
        f = self.f
        top = self.h.ag_child()
        mid = self.ag_next(top, 2, "middle")
        leaf = self.ag_next(mid, 3, "leaf")
        ref = self.find("leaf")["results"][0]["expand_ref"]
        for branch, i, change in [(top, -3, dict(tool_calls=[dict(name="read_file")])),
                                  (mid, 0, dict(content=ag(f.aid, "other")["content"])),
                                  (leaf, 0, dict(content=ag(top[0], "other")["content"])),
                                  (mid, -2, dict(status="ERROR"))]:
            with patch.dict(branch[2][i], change):
                write(branch[1], branch[2])
                self.assertFalse(self.find("leaf")["results"])
                with self.assertRaises(ValueError):
                    f.cli("expand", ref, actor=f.c)
            write(branch[1], branch[2])
        self.assertTrue(f.cli("expand", ref, actor=f.c)["text"])
        f.cli("bind", "--no-workers", actor=f.a)
        with self.assertRaises(ValueError):
            f.cli("expand", ref, actor=f.c)
        self.h.allow(f.a)
        with self.assertRaises(ValueError):
            f.cli("expand", ref, actor=f.c)
        self.assertTrue(self.find("leaf")["results"])

    def test_disrupted_context_cannot_supply_a_fictitious_parent_citation(self):
        top = self.h.ag_child()
        switched = ag(str(uuid.uuid4()), "unrelated", len(top[2]))
        nested = self.ag_next(top, 2, "confirmed launch", before=[switched, answer("unrelated answer", 5)])
        hits = self.find("confirmed launch")["results"]
        self.assertEqual(len(hits), 2)
        for row in hits:
            self.assertNotIn("parent_ref", row)
            self.assertEqual(row["parent_worker"], top[0])
            self.assertTrue(row["parent_unverified"])
            self.assertTrue(self.f.cli("expand", row["expand_ref"], actor=self.f.c)["parent_unverified"])
        self.assertFalse(self.find("unrelated answer")["results"])
        human = dict(type="USER_INPUT", source="USER_EXPLICIT", status="DONE",
                     content="new request", step_index=len(nested[2]))
        self.ag_next(nested, 3, "new user job", before=[human])
        self.assertFalse(self.find("new user job")["results"])

    def test_parent_changed_during_lookup_invalidates_descendants_only(self):
        first = self.h.ag_child(report=None)
        self.ag_next(first, 2, "branch target")
        stable = self.h.ag_child("steady target", report=None)
        read = worker_logs.read

        def move(*args):
            result = read(*args)
            if args[1] == first[0]:
                append(first[1], answer("progress", 7))
            return result

        with patch.object(worker_logs, "read", side_effect=move):
            hits = self.find("target")
        self.assertEqual(hits["skipped_workers"], 2)
        self.assertEqual([h["worker"] for h in hits["results"]], [stable[0]])

    def test_cycles_and_conflicting_edges_do_not_grant_access(self):
        f = self.f
        a = self.h.ag_child()
        b = self.ag_next(a, 2, "branch target")
        sql(f.adb, "INSERT INTO conversation_parents(conversation_id,parent_id) VALUES (?,?)", (b[0], f.aid))
        self.assertFalse(self.find("branch target")["results"])
        main = self.h.cx_child()
        second = self.cx_next(main, "branch target")
        sql(f.cdb, "INSERT INTO thread_spawn_edges VALUES(?,?,'open')", (second[0], main[0]))
        self.assertFalse(self.find("branch target", source="codex")["results"])
