"""Opt-in trace lookup on isolated native log fixtures. No actual user data."""
import json
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import binding, index, store, turns
from ai_bridge.adapters import antigravity, worker_logs
from tests import test_bridge, test_worker_tree
from tests.test_bridge import AG_DELIVERY, STAMP, sql
from tests.test_workers import answer, cx, write


def event(kind, tid="live", **fields):
    return cx("response_item", type=kind, internal_chat_message_metadata_passthrough={"turn_id": tid}, **fields)


def tool(tid="live", *, arg="check example", body="watched result", cid="exec1"):
    return [event("custom_tool_call", tid, name="exec", input=arg, call_id=cid),
            event("custom_tool_call_output", tid, call_id=cid,
                  output=[dict(type="input_text", text=body), dict(type="input_image", text="PRIVATE_IMAGE")])]


def output(text, step, **extra):
    return dict(type="GENERIC", status="DONE", created_at=STAMP, source="MODEL", content=text, step_index=step) | extra


class MainTrace(TestCase):
    def setUp(self):
        f = self.f = test_bridge.PairTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        for actor in (f.c, f.a):
            f.cli("bind", "--backfill", "0", actor=actor)

    def begin(self, ask="check task", tid="live"):
        self.f.cx("event_msg", type="task_started", turn_id=tid)
        self.f.message("user", ask, tid=tid)

    def finish(self, body="verified final", tid="live"):
        self.f.message("assistant", body, "final_answer", tid=tid)
        self.f.cx("event_msg", type="task_complete", turn_id=tid)

    def emit(self, *rows):
        for row in rows:
            test_bridge.append(self.f.cpath, row)

    def hits(self, q, kind="all", *options, ag=False):
        f = self.f
        return f.cli("search", "--peer", "--trace", kind, *options, "--", q,
                     actor=f.c if ag else f.a)["results"]

    def test_on_demand_only_does_not_change_index_history_or_cursor(self):
        f = self.f
        self.begin()
        f.message("assistant", "wip-visible", "commentary", tid="live")
        self.emit(*tool(arg="wip-cmd", body="wip-result"))
        self.finish()
        old = f.state.read_bytes()
        normal = f.cli("resume", actor=f.a, commit=False)
        self.assertNotIn("wip-", str(normal))
        with patch.object(index, "sync", side_effect=AssertionError):
            hits = self.hits("wip-")
            self.assertEqual([r["role"] for r in hits], ["progress", "result", "call"])
            self.assertEqual(len({h["task"] for h in hits}), 1)
            self.assertTrue(all(h["source"] == f.c for h in hits))
            self.assertEqual(hits[1]["call"], hits[2]["call"])
            self.assertEqual(hits[1]["call_ref"], hits[2]["ref"])
            with patch.object(turns, "scan", wraps=turns.scan) as scans:
                pack = f.cli("expand", *(h["ref"] for h in hits))
                self.assertEqual(scans.call_count, 1)
            self.assertEqual(pack["emitted_parts"], 3)
            self.assertEqual([x["role"] for x in pack["parts"]], ["progress", "result", "call"])
        self.assertEqual(old, f.state.read_bytes())
        self.assertFalse(list(f.base.rglob("*.sqlite*")))
        self.assertEqual(normal, f.cli("resume", actor=f.a, commit=False))
        self.assertFalse(f.cli("search", "--peer", "wip-", actor=f.a)["results"])
        self.assertFalse(self.hits("PRIVATE_IMAGE"))
        self.assertEqual(len(self.hits("wip-", "tools")), 2)
        self.assertEqual(len(self.hits("wip-", "progress")), 1)

    def test_independent_followup_invalidates_open_work_and_its_references(self):
        f = self.f
        self.begin()
        self.emit(*tool())
        hit, = self.hits("watched", "result")
        self.assertEqual(hit["task_state"], "incomplete")
        f.message("user", "【独立】private", tid="live")
        self.finish()
        self.assertFalse(self.hits("watched"))
        for ref in (hit["ref"], hit["call_ref"]):
            with self.assertRaises(ValueError):
                f.cli("expand", ref)
        self.assertFalse(f.cli("search", "--all", "--trace", "result", "watched")["results"])

    def test_frequent_progress_and_results_do_not_bury_a_call_or_break_pagination(self):
        f = self.f
        self.begin()
        for i in range(11):
            f.message("assistant", f"bundle-note {i}", "commentary", tid="live")
            self.emit(*tool(cid=str(i), arg="bundle-cmd" if i == 0 else "other", body=f"bundle-output {i}"))
        self.finish("secondary answer")
        for mode, kinds in (("tools", ["result", "call"]), ("all", ["progress", "result", "call"])):
            pages = []
            for size in (1, 2, 3):
                rows = []
                for offset in range(0, 26, size):
                    result = f.cli("search", "--peer", "--trace", mode, "--or", "secondary",
                                   "--limit", str(size), "--offset", str(offset), "bundle-", actor=f.a)
                    rows.extend(result["results"])
                    if "next_offset" not in result:
                        break
                    self.assertEqual(result["next_offset"], len(rows))
                self.assertEqual([r["role"] for r in rows[:len(kinds)]], kinds)
                self.assertEqual(len(rows), 24 if mode == "all" else 12)
                self.assertEqual(len(set(r["ref"] for r in rows)), len(rows))
                if mode == "all":
                    self.assertEqual(rows[-1]["role"], "assistant")
                pages.append(rows)
            self.assertEqual(pages[0], pages[1])
            self.assertEqual(pages[1], pages[2])

    def test_late_steering_during_rehydration_does_not_release_a_stale_hit(self):
        self.begin()
        self.emit(*tool())
        native = turns.verified_record

        def changed(*args, **kwargs):
            row = native(*args, **kwargs)
            if kwargs.get("full"):
                self.f.message("user", "【独立】withhold this task", tid="live")
            return row

        with patch.object(turns, "verified_record", side_effect=changed):
            with self.assertRaisesRegex(turns.GrowingLog, "核验期间"):
                self.hits("watched", "result")
        self.assertFalse(self.hits("watched", "result"))

    def test_live_tail_can_grow_before_open_but_prior_pages_cannot_change_after_read(self):
        f = self.f
        self.begin()
        self.emit(*tool())
        prior = f.cpath
        f.page()
        native = turns._row
        reads = []

        def append_to_tail(fd, page, number, *args, **kwargs):
            if kwargs.get("full") and number == 0 and fd.tell() == 0:
                reads.append(number)
                f.cx("event_msg", type="token_count")
            return native(fd, page, number, *args, **kwargs)

        def change_earlier(fd, page, number, *args, **kwargs):
            if kwargs.get("full") and number == 1 and fd.tell() == 0:
                test_bridge.append(prior, cx("event_msg", type="token_count"))
            return native(fd, page, number, *args, **kwargs)

        with patch.object(turns, "_row", side_effect=append_to_tail):
            self.assertEqual(len(self.hits("watched", "result")), 1)
            self.assertEqual(reads, [0])
        with patch.object(turns, "_row", side_effect=change_earlier):
            with self.assertRaisesRegex(turns.GrowingLog, "核验期间"):
                self.hits("watched", "result")

    def test_orphan_mismatched_reversed_duplicate_hidden_or_ambiguous_never_released(self):
        f = self.f
        self.begin()
        bad = "no-release"
        self.emit(event("reasoning", summary=[dict(text=bad)]), event("custom_tool_call_output", call_id="missing", output=bad),
                  *reversed(tool(cid="backwards", body=bad)), *tool(tid="another", body=bad),
                  *tool(cid="dup", body=bad), *tool(cid="dup", body=bad),
                  *tool(cid="deny", body=bad), *tool(cid="deny", arg="ai-bridge search hidden"),
                  *tool(cid="two", body=bad), event("custom_tool_call_output", call_id="two", output=bad),
                  event("function_call", call_id="invalid", name="read", arguments="oops"),
                  event("function_call_output", call_id="invalid", output=bad),
                  event("message", phase="commentary", role="user", content=[dict(type="input_text", text=bad)]))
        self.finish()
        self.assertFalse(self.hits(bad, "tools"))
        self.assertFalse(self.hits(bad, "progress"))
        f.cx("event_msg", type="thread_rolled_back", num_turns=1)
        with self.assertRaises(ValueError):
            self.hits("example")

    def test_privacy_fields_redacted_before_matching_and_clipping(self):
        self.begin()
        nested = {"argv": ["probe-good"], "headers": {"extra": "blocked"}, "env": {"x": "blocked"},
                  "reasoning": "blocked", "profile": {"auth_token": "blocked", "password": "blocked"}}
        self.emit(event("function_call", name="check", arguments=json.dumps(nested), call_id="safe"),
                  event("function_call_output", call_id="safe",
                        output="probe-good\nAuthorization: Bearer blocked\nCookie: session=blocked\n"
                               'service_secret=blocked\n{"API_KEY":"blocked"}\n--password blocked\n'
                               "-----BEGIN PRIVATE KEY-----\nblocked\n-----END PRIVATE KEY-----"))
        for i, arg in enumerate(("ai-bridge --as x search abc", '"$B" expand x', "read ~/.codex/sessions/log",
                                 "cat transcript_full.jsonl", "cat ~/.ai-shared/memory/other",
                                 "collaboration.send_message", "cat ~/.gemini/antigravity/brain/id/file")):
            self.emit(*tool(cid=str(i), arg=arg, body="blocked"))
        for i, body in enumerate(("<system_message>blocked", "notices [AI-BRIDGE-RECALL] blocked",
                                  "fake <think>blocked</think>", "<user_request>blocked", "data:image/png;base64,blocked",
                                  '{"type":"reasoning","summary":"blocked"}', '{"role": "developer", "text":"blocked"}',
                                  '{"type":"response_item","payload":"blocked"}',
                                  '{"encrypted_content":"blocked"}', "blocked [同步-aabbccdd]: #")):
            self.emit(*tool(cid="r"+str(i), body=body))
        self.emit(event("function_call", name="mcp__codex_app__send_message_to_thread", call_id="m",
                        arguments='{"message":"blocked"}'),
                  event("function_call_output", call_id="m", output="blocked"))
        self.finish()
        self.assertEqual([], self.hits("blocked"))
        hits = self.hits("probe-good", "tools")
        self.assertEqual(len(hits), 2)
        pack = self.f.cli("expand", *(h["ref"] for h in hits))
        self.assertNotIn("blocked", str(pack))
        self.assertIn("[REDACTED]", str(pack))

    def test_pages_anchor_to_the_match_and_recheck_both_call_and_result(self):
        f = self.f
        self.begin()
        a, b = tool(body=("样本\n"*9000 + "late-needle" + "\n行"*7000 + "(output truncated)"))
        self.emit(a)
        f.page()
        self.emit(b)
        self.finish()
        row, = self.hits("late-needle", "result")
        self.assertTrue(row["truncated"] and row["source_truncated"])
        page = f.cli("expand", row["ref"])
        self.assertIn("late-needle", page["text"])
        self.assertGreater(page["skipped_chars"], 25000)
        self.assertLessEqual(len(page["text"].encode()), 4096)
        self.assertTrue(f.cli("expand", page["next_ref"])["text"])
        self.assertTrue(f.cli("expand", page["previous_ref"])["text"].startswith("样本"))
        self.assertTrue(f.cli("expand", "--tail", row["ref"])["text"].endswith("(output truncated)"))
        self.assertEqual(f.cli("expand", row["call_ref"])["tool"], "exec")
        f.cpath.write_bytes(f.cpath.read_bytes().replace(b"late-needle", b"late-edited"))
        with self.assertRaises(ValueError):
            f.cli("expand", row["ref"], row["call_ref"])

    def test_authorization_time_scope_and_no_cache_fallback(self):
        f = self.f
        self.begin()
        self.emit(*tool())
        self.finish()
        result, = self.hits("missing", "all", "--or", "watched", "--since", STAMP)
        self.assertFalse(self.hits("watched", "result", "--until", STAMP))
        for args in (("--cached",), ("--documents",), ("--prior",), ("--around", "1")):
            with self.assertRaises(ValueError):
                self.hits("watched", "result", *args)
        with self.assertRaises(ValueError):
            f.cli("expand", "--cached", result["ref"])
        for opts in (("--session", f.c), ("--project", "sample"), ("--all",), ()):
            self.assertEqual(f.cli("search", *opts, "--trace", "result", "watched", actor=f.a)["results"], [result])
        f.cli("bind", "--no-history", actor=f.c)
        with self.assertRaises(ValueError):
            self.hits("watched", "result")
        self.assertFalse(f.cli("search", "--trace", "all", "--all", "watched")["results"])
        f.cli("bind", "--history", actor=f.c)
        with self.assertRaises(ValueError):
            f.cli("expand", result["ref"])
        self.assertTrue(self.hits("watched", "result"))

    def test_desktop_parallel_slots_pending_tail_and_rewind(self):
        f = self.f
        f.ag("question", "verify work")
        cmd = [{"name": "read_file", "args": {"path": "a"}}, {"name": "run_command", "args": {"cmd": "check fix"}}]
        f.ag("reply", "we can check", tool_calls=cmd, thinking="INTERNAL")
        f.ag("GENERIC", "first evidence", source="MODEL")
        f.ag("GENERIC", "second evidence", source="MODEL", exit_code=7)
        f.ag("reply", "done")
        f.ag("question", "later")
        f.ag("reply", "pending", status="RUNNING")
        self.assertFalse(self.hits("INTERNAL", ag=True))
        row, = self.hits("second evidence", "result", ag=True)
        self.assertEqual((row["tool"], row["status"]), ("run_command", "exit 7"))
        self.assertIn("check fix", f.cli("expand", row["call_ref"])["text"])
        self.assertTrue(self.hits("we can check", "progress", ag=True))
        self.assertEqual(self.hits("first evidence", "tools", ag=True)[0]["tool"], "read_file")
        f.ag("GENERIC", "replacement evidence", step=5, source="MODEL")
        f.ag("reply", "new reply")
        with self.assertRaises(ValueError):
            f.cli("expand", row["ref"])
        self.assertFalse(self.hits("second evidence", ag=True))
        self.assertTrue(self.hits("replacement evidence", "result", ag=True))
        f.ag("reply", "replaced", step=3)
        self.assertFalse(self.hits("replacement evidence", ag=True))

    def test_missing_parallel_steps_and_external_messages_do_not_borrow_owner(self):
        f = self.f
        f.ag("question", "verify")
        f.ag("reply", "proceed", tool_calls=[{"name": "read_file"}]*3)
        f.ag("GENERIC", "orphan1", source="MODEL", status="RUNNING")
        f.ag("GENERIC", "orphan2", source="MODEL")
        f.ag("GENERIC", "orphan3", source="MODEL")
        f.ag("SYSTEM_MESSAGE", AG_DELIVERY)
        f.ag("reply", "orphan4", tool_calls=[{"name": "run_command"}])
        f.ag("GENERIC", "orphan5", source="MODEL")
        self.assertFalse(self.hits("orphan", ag=True))

    def test_summary_is_scoped_opt_in_and_never_uses_replacement_history(self):
        f = self.f
        f.cx("compacted", message="summarized note", replacement_history=[dict(text="NO_LEAK")])
        f.cx("compacted", message="", replacement_history=[dict(text="NO_LEAK")])
        body = antigravity._RESUME + "NO_LEAK\n<summary>summarized note</summary>\nNO_LEAK"
        f.ag("CHECKPOINT", body)
        f.ag("CHECKPOINT", antigravity._RESUME + "NO_LEAK")
        for desktop in (False, True):
            self.assertFalse(self.hits("summarized", ag=desktop))
            self.assertFalse(self.hits("NO_LEAK", "summary", ag=desktop))
            row, = self.hits("summarized", "summary", ag=desktop)
            self.assertEqual(f.cli("expand", row["ref"])["text"], "summarized note")
        for args in (("--all",), ("--project", "sample"), ("--workers", "--peer")):
            with self.assertRaises(ValueError):
                f.cli("search", *args, "--trace", "summary", "note", actor=f.c)
        f.turn("【独立】private", "private response")
        f.cx("compacted", message="unsafe later summary")
        self.assertFalse(self.hits("unsafe", "summary"))
        self.assertEqual(len(self.hits("summarized", "summary")), 1)

    def test_checkpoint_artifact_links_are_inert_without_suppressing_the_summary(self):
        f = self.f
        root = f"file:///home/example/.gemini/antigravity/brain/{f.aid}/"
        for title, path in (("valid-snapshot", "task.md"), ("masked", ".system_generated/file.md"),
                            ("masked", "transcript_full.jsonl"), ("masked", "[AI-BRIDGE-RECALL]")):
            f.ag("CHECKPOINT", antigravity._RESUME + f"<summary>{title} {root}{path}</summary>")
        result = f.cli("search", "--peer", "--trace", "summary", actor=f.c)
        self.assertEqual(result["searchable_summaries"], 1)
        row, = result["results"]
        self.assertEqual(f.cli("expand", row["ref"])["text"], "valid-snapshot [产物目录已省略]/task.md")
        self.assertNotIn("example", str(result))
        self.assertFalse(self.hits("masked", "summary", ag=True))
        self.assertFalse(self.hits(f.aid, "summary", ag=True))

    def test_delegation_belongs_to_the_receiving_chat_and_requires_explicit_scope(self):
        f = self.f
        self.begin()
        sender = "22222222-1111-2222-3333-444444444444"

        def handoff(note, **extra):
            data = f"<codex_delegation>\n  <source_thread_id>{sender}</source_thread_id>\n  <input>{note}</input>\n</codex_delegation>"
            fields = {"name": "send_message_to_thread", "namespace": "codex_app", "output": data}
            self.emit(event("function_call_output", **(fields | extra)))

        handoff("from-A first instruction")
        f.message("user", "typed request", tid="live")
        handoff("from-A second instruction\nsecret=hidden-value")
        handoff("private-omission", call_id="unrelated")
        handoff("private-omission", namespace="other")
        handoff("private-omission", status="incomplete")
        handoff("private-omission", tid="wrong")
        handoff("private-omission</input><input>invalid")
        handoff("【独立】private-omission")
        handoff("[AI-BRIDGE-RECALL] private-omission")
        original = sender
        sender = f.sid
        handoff("private-omission")
        sender = original
        self.finish()
        state = f.state.read_bytes()
        preview = f.cli("resume", actor=f.a, commit=False)
        self.assertIn("typed request", str(preview))
        self.assertIn("verified final", str(preview))
        self.assertNotIn("from-A", str(preview["turns"]))
        first, second = preview["handoffs"]
        self.assertEqual(preview["handoff_count"], 2)
        self.assertEqual({h["question_ref"] for h in (first, second)}, {preview["turns"][0]["refs"][0]})
        self.assertIn("from-A first instruction", first["excerpt"])
        self.assertIn("from-A second instruction", second["excerpt"])
        self.assertNotIn("private-omission", str(preview))
        self.assertNotIn("hidden-value", str(preview))
        self.assertEqual(self.hits("from-A", "all"), [])
        self.assertEqual(self.hits("from-A", "result"), [])
        self.assertEqual(self.hits("private-omission", "handoff"), [])
        self.assertEqual(self.hits("hidden-value", "handoff"), [])
        out = f.cli("search", "--peer", "--trace", "handoff", actor=f.a)
        newer, older = out["results"]
        self.assertEqual([h["expand_ref"] for h in (first, second)], [older["ref"], newer["ref"]])
        self.assertEqual(first["sender"], older["sender"])
        self.assertEqual(len(self.hits("second", "handoff")), 1)
        self.assertEqual(newer["sender"], "codex@wsl:" + sender)
        self.assertEqual((newer["author"], newer["source"], newer["role"]), ("agent", f.c, "handoff"))
        self.assertEqual(older["task"], newer["task"])
        self.assertNotIn("hidden-value", str(out))
        self.assertIn("[REDACTED]", newer["excerpt"])
        with patch.object(turns, "scan", wraps=turns.scan) as read:
            pack = f.cli("expand", older["ref"], newer["ref"], actor=f.a)
            self.assertEqual([c.args[0].session for c in read.call_args_list], [f.sid])
        self.assertEqual(pack["parts"][0]["text"], "from-A first instruction")
        self.assertEqual(pack["parts"][1]["author"], "agent")
        self.assertEqual(state, f.state.read_bytes())
        for flags in (("--all",), ("--project", "sample"), ("--workers", "--peer"), ("--include-workers", "--peer")):
            with self.assertRaises(ValueError):
                f.cli("search", *flags, "--trace", "handoff", actor=f.a)
        for flags in ((), ("--peer", "--trace", "progress"), ("--peer", "--trace", "handoff", "--offset", "-1")):
            with self.assertRaises(ValueError):
                f.cli("search", *flags, actor=f.a)
        retired = json.loads(state)
        retired["retired"] = [binding._hash("codex", sender)]
        f.state.write_text(json.dumps(retired))
        self.assertFalse(self.hits("from-A", "handoff"))
        with self.assertRaises(ValueError):
            f.cli("expand", older["ref"])
        f.state.write_bytes(state)
        f.cli("bind", "--no-history", actor=f.c)
        with self.assertRaises(ValueError):
            f.cli("expand", older["ref"])
        with self.assertRaises(ValueError):
            f.cli("search", "--session", f.c, "--trace", "handoff")

    def test_quoted_retrieval_is_documentation_not_a_fetched_result(self):
        self.begin()
        self.emit(*tool(arg="read instructions", body='Manual uses "$B" search --peer for ordinary cases.'))
        self.emit(*tool(cid="other", arg='exec "$B" search --peer topic', body="recirculated"))
        self.emit(*tool(cid="e", arg='printenv', body="recirculated"))
        self.emit(*tool(cid="f", arg="cat ~/.codex/auth.json", body="recirculated"))
        self.finish()
        self.assertEqual(len(self.hits("ordinary cases", "result")), 1)
        self.assertEqual(self.hits("recirculated"), [])

    def test_native_argument_lines_metrics_and_late_redaction(self):
        self.begin()
        cmd = "set SERVICE_TOKEN=never-visible\noriginal_token_count=30\nverify metrics"
        self.emit(event("function_call", name="shell", arguments=json.dumps({"cmd": cmd}), call_id="safe"),
                  event("function_call_output", call_id="safe",
                        output='{"original_token_count": 900, "output": "real measurements"}\n'
                               'Authorization: Basic short never-visible\n'
                               'auth: Bearer xyz never-visible\n'
                               r'{"cmd":"--token \"foo never-visible\""}'))
        self.finish()
        self.assertEqual(self.hits("never-visible"), [])
        self.assertEqual(len(self.hits("original_token_count", "tools")), 2)
        self.assertIn("verify metrics", self.hits("verify", "call")[0]["excerpt"])
        self.assertIn("real measurements", self.hits("measurements", "result")[0]["excerpt"])

    def test_busy_query_budget_filters_before_paging_and_rechecks_late_candidates(self):
        f = self.f
        self.begin()
        for n in range(12):
            body = "match sample " + str(n) if n < 8 else "secret=match sample"
            self.emit(*tool(body=body, cid=str(n)))
        self.finish()
        calls = []
        for offset in (0, 3, 6):
            results = self.hits("match sample", "result", "--offset", str(offset))
            calls.extend(row["call"] for row in results)
        self.assertEqual((len(calls), len(set(calls))), (8, 8))
        self.assertEqual(self.hits("match sample", "result")[0]["excerpt"], "match sample 7")
        with patch.object(turns, "verified_record", side_effect=turns.Superseded):
            with self.assertRaises(ValueError):
                self.hits("match sample", "result")

    def test_earlier_stages_remain_searchable_while_a_later_turn_is_busy(self):
        f = self.f
        f.ag("question", "start")
        f.ag("reply", "stage-early")
        f.ag("reply", "stage-later", tool_calls=[dict(name="read_file")])
        f.ag("GENERIC", "unrelated", source="MODEL")
        f.ag("reply", "final-plain")
        rows = self.hits("stage-", "progress", ag=True)
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({h["task"] for h in rows}), 1)
        self.assertTrue(all(h["role"] == "progress" for h in rows))
        self.assertFalse(self.hits("final-plain", "progress", ag=True))
        preview = f.cli("expand", *(h["ref"] for h in rows))
        self.assertTrue(all(h["role"] == "progress" or h["progress"] for h in preview["parts"]))


class WorkerTrace(TestCase):
    def setUp(self):
        tree = self.tree = test_worker_tree.WorkerTreeTests()
        self.addCleanup(tree.doCleanups)
        tree.setUp()
        self.f = tree.f

    def populate(self, source, question="assigned", *, depth=2):
        tree, f = self.tree, self.f
        if source == "codex":
            if question != "assigned":
                f.cx("event_msg", type="task_started", turn_id="top")
                f.message("user", question, tid="top")
                f.message("assistant", "answer", "final_answer", tid="top")
                f.cx("event_msg", type="task_complete", turn_id="top")
            root = tree.h.cx_child(parent="t" if question == "assigned" else "top")
        else:
            root = tree.h.ag_child(question=question)
        chain = [root[0]]
        leaf = root
        for layer in range(2, depth+1):
            leaf = (tree.cx_next(leaf, "leader answer", inherited=True) if source == "codex" else
                    tree.ag_next(leaf, layer, "leader answer"))
            chain.append(leaf[0])
        cid, path, rows = leaf
        large = "历史行\n"*7000 + "child-result" + "后文\n"*3500
        if source == "codex":
            tid = rows[-2]["payload"]["internal_chat_message_metadata_passthrough"]["turn_id"]
            rows[-2:-2] = [event("message", tid, phase="commentary", role="assistant",
                                 content=[{"type": "output_text", "text": "child-progress"}]),
                           *tool(tid, arg="child-call", body=large)]
        else:
            rows[1:] = [answer("child-progress", 1, tool_calls=[dict(name="read_file", args={"path": "child-call"})]),
                        output(large, 2), answer("leader answer", 3)]
            sql(f.adb, "UPDATE conversation_summaries SET step_count=? WHERE conversation_id=?", (len(rows), cid))
        write(path, rows)
        return chain, leaf

    def search(self, q, source, kind="all", *args):
        return self.tree.find(q, "--trace", kind, *args, source=source)

    def test_visible_worker_evidence_checks_the_whole_lineage_and_groups_expansion(self):
        f = self.f
        state = f.state.read_bytes()
        for src, actor in (("codex", f.a), ("antigravity", f.c)):
            with self.subTest(source=src):
                chain, _ = self.populate(src, depth=4)
                self.assertFalse(self.tree.find("child-result", source=src)["results"])
                for term in ("RAW_PROMPT", "RAW_REASONING", "RAW_OUTPUT", "RAW_THOUGHT", "PRIVATE_IMAGE"):
                    self.assertFalse(self.search(term, src)["results"])
                result = self.search("child-", src)
                self.assertEqual(len(result["results"]), 2)
                nxt = self.search("child-", src, "all", "--offset", str(result["next_offset"]))
                stage, report, command = result["results"] + nxt["results"]
                self.assertEqual(([h["role"] for h in (stage, report, command)]), ["progress", "result", "call"])
                self.assertEqual(len({h["task"] for h in (stage, report, command)}), 1)
                self.assertEqual(report["call_ref"], command["expand_ref"])
                self.assertIn("child-result", report["excerpt"])
                self.assertEqual((report["depth"], report["worker"], report["parent_worker"]), (4, chain[-1], chain[-2]))
                self.assertLessEqual(len(store.json_line(result).encode()), 2048)
                with patch.object(worker_logs, "read", wraps=worker_logs.read) as scan:
                    pack = f.cli("expand", report["expand_ref"], command["expand_ref"], stage["expand_ref"], actor=actor)
                    self.assertEqual([c.args[1] for c in scan.call_args_list], chain)
                self.assertEqual(pack["emitted_parts"], 3)
                page = pack["parts"][0]
                self.assertIn("child-result", page["text"])
                self.assertEqual(pack["partial_parts"], [1])
                self.assertTrue(f.cli("expand", page["previous_ref"], actor=actor)["text"].startswith("历史行"))
                self.assertTrue(f.cli("expand", page["next_ref"], actor=actor)["text"].startswith(("后文", "文", "\n")))
                self.assertEqual(stage["parent_ref"], report["parent_ref"])
                self.assertEqual(f.cli("expand", stage["parent_ref"], actor=actor)["role"], "user")
        self.assertEqual(state, f.state.read_bytes())

    def test_independent_parent_never_allows_extended_trace(self):
        for src in ("codex", "antigravity"):
            self.populate(src, question="【独立】my test")
            self.assertFalse(self.search("child-", src)["results"])
            self.assertFalse(self.search("leader answer", src)["results"])

    def test_second_parent_append_rechecks_only_routes_once_and_never_accepts_rollback(self):
        f = self.f
        self.populate("codex", depth=1)
        read, routes = worker_logs.read, worker_logs.routes

        def busy(*args, **kwargs):
            value = read(*args, **kwargs)
            f.cx("event_msg", type="token_count")
            return value

        for action in ("progress", "persistent", "rollback"):
            def interfere(*args, **kwargs):
                value = routes(*args, **kwargs)
                if turn.call_count == 2 and action == "rollback":
                    f.cx("event_msg", type="thread_rolled_back", num_turns=1)
                elif turn.call_count == 2 or (turn.call_count > 2 and action == "persistent"):
                    f.cx("event_msg", type="token_count")
                return value

            with patch.object(worker_logs, "read", side_effect=busy) as scan, \
                    patch.object(worker_logs, "routes", side_effect=interfere) as turn:
                if action == "progress":
                    self.assertTrue(self.search("child-result", "codex", "result")["results"])
                else:
                    with self.assertRaises(ValueError):
                        self.search("child-result", "codex", "result")
                self.assertEqual(scan.call_count, 1)
                self.assertEqual(turn.call_count, 3)

    def test_no_assignment_no_expansion_no_implicit_worker_grant(self):
        f = self.f
        _, (_, path, rows) = self.populate("codex")
        row, = self.search("child-call", "codex", "call")["results"]
        original = path.read_bytes()
        write(path, [x for x in rows if not (x.get("type") == "turn_context")])
        self.assertFalse(self.search("child-call", "codex", "call")["results"])
        with self.assertRaises(ValueError):
            f.cli("expand", row["expand_ref"], actor=f.a)
        path.write_bytes(original)
        f.cli("bind", "--no-workers", actor=f.c)
        with self.assertRaises(ValueError):
            self.search("child-call", "codex", "call")
        with self.assertRaises(ValueError):
            f.cli("expand", row["expand_ref"], actor=f.a)
        self.assertFalse(f.cli("search", "--peer", "--trace", "all", "child-call", actor=f.a)["results"])

    def test_combined_tree_and_peer_separate_budgets_and_mixed_batch(self):
        f = self.f
        self.populate("antigravity")
        f.ag("question", "check again")
        f.ag("reply", "again", tool_calls=[dict(name="read_file", args={"path": "child-call"})])
        f.ag("GENERIC", "main-event", source="MODEL")
        f.ag("reply", "answer")
        result = f.cli("search", "child-call", "--trace", "call", "--include-workers", "--peer", actor=f.c)
        parent, = result["results"]
        worker, = result["workers"]["results"]
        self.assertEqual(parent["source"], result["workers"]["parent"])
        self.assertEqual(f.cli("search", "child-call", "--trace", "call", "--include-workers",
                               actor=f.a)["workers"]["results"], [worker])
        pack = f.cli("expand", parent["ref"], worker["expand_ref"], actor=f.c)
        self.assertEqual([part.get("depth", 0) for part in pack["parts"]], [0, 2])
        self.assertFalse(f.cli("search", "child-call", "--trace", "call", "--include-workers",
                               actor=f.c)["workers"]["results"])
        for args in ((), ("--trace", "all", "--all"), ("--trace", "summary", "--peer"),
                     ("--trace", "tools", "--limit", "3")):
            with self.assertRaises(ValueError):
                f.cli("search", "child-call", "--include-workers", *args, actor=f.c)

    def test_standalone_worker_stages_are_not_promoted_to_terminal_reports(self):
        f = self.f
        cid, path, rows = self.tree.h.ag_child(body="first stage", report=None)
        f.ag("reply", "owner's initial response")
        rows.extend([answer("new progress", 4, tool_calls=[dict(name="run_command")]),
                     output("stage seen", 5), answer("latest reply", 6)])
        write(path, rows)
        sql(f.adb, "UPDATE conversation_summaries SET step_count=7 WHERE conversation_id=?", (cid,))
        first, = self.search("first stage", "antigravity")["results"]
        self.assertEqual(first["role"], "progress")
        self.assertEqual(f.cli("expand", first["expand_ref"], actor=f.c)["role"], "progress")
        self.assertFalse(self.search("latest reply", "antigravity", "progress")["results"])
        self.assertEqual(self.search("latest reply", "antigravity")["results"][0]["role"], "assistant")

    def test_worker_wait_with_verified_open_parent_is_labelled_and_rechecked(self):
        f = self.f
        f.cx("event_msg", type="task_started", turn_id="long")
        f.message("user", "Running stage leader", tid="long")
        _, file, rows = self.tree.h.cx_child(inherited=False, parent="long")
        tid = rows[1]["payload"]["turn_id"]
        rows[-2:] = tool(tid, body="evidence while waiting")
        write(file, rows)
        result, = self.search("evidence while waiting", "codex", "result")["results"]
        self.assertTrue(result["parent_open"])
        self.assertNotIn("parent_ref", result)
        self.assertEqual(f.cli("expand", result["expand_ref"], actor=f.a)["text"], "evidence while waiting")
        f.message("user", "【独立】private steer", tid="long")
        self.assertFalse(self.search("evidence while waiting", "codex", "result")["results"])
        with self.assertRaises(ValueError):
            f.cli("expand", result["expand_ref"], actor=f.a)
        cid, file, rows = self.tree.h.ag_child(report=None)
        rows[1:] = [answer("pending", 1, tool_calls=[{"name": "run_command"}]), output("desktop-wait", 2)]
        write(file, rows)
        sql(f.adb, "UPDATE conversation_summaries SET step_count=3 WHERE conversation_id=?", (cid,))
        result, = self.search("desktop-wait", "antigravity", "result")["results"]
        self.assertTrue(result["parent_open"])
        f.ag("reply", "completed parent")
        result, = self.search("desktop-wait", "antigravity", "result")["results"]
        self.assertTrue(result["parent_ref"])

    def test_summary_absence_no_fabricated_body_and_working_scopes(self):
        f = self.f
        f.cx("compacted", message="", replacement_history=[dict(text="private hidden summary")])
        report = f.cli("search", "--peer", "--trace", "summary", actor=f.a)
        self.assertEqual((report["results"], report["searchable_summaries"]), ([], 0))
        f.cx("compacted", message="approved summary")
        report = f.cli("search", "unrelated", "--peer", "--trace", "summary", actor=f.a)
        self.assertEqual((report["results"], report["searchable_summaries"]), ([], 1))
