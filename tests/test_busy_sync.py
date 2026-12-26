"""Bounded handoffs during a running task. All logs and hooks use disposable homes."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import commands, turns
from ai_bridge.adapters import antigravity
from tests import test_bridge, test_handoff
from tests.test_automatic import decoded, questions


class LiveTurns(TestCase):
    def setUp(self):
        self.h = h = test_handoff.HandoffTests()
        self.addCleanup(h.doCleanups)
        h.setUp()
        self.f = f = h.f
        for side in (f.c, f.a):
            f.cli("bind", "--backfill", "0", actor=side)

    def peer(self, n):
        self.f.ag("question", f"Q{n}")
        self.f.ag("reply", f"A{n}")

    def test_doctor_distinguishes_continuous_log_growth_from_a_changed_binding(self):
        f = self.f
        f.turn("active question", "still working")
        saved = self.h.state.read_bytes()
        row = turns._row
        ends = set()

        def append_after_last(fd, page, number, end, desktop):
            item = row(fd, page, number, end, desktop)
            if page.path == f.cpath and fd.tell() == end and len(ends) < 3 and end not in ends:
                ends.add(end)
                f.cx("event_msg", type="token_count")
            return item

        with patch.object(turns, "_row", append_after_last):
            out = f.cli("doctor", "--probe")
        self.assertEqual(len(ends), 3)
        self.assertEqual(out["status"], "review")
        self.assertFalse(out["errors"])
        self.assertTrue(out["bindings"]["codex"]["probe_busy"])
        self.assertIn("日志正在写入", out["next_step"])
        self.assertNotIn("probe_busy", f.cli("doctor", "--probe")["bindings"]["codex"])
        with patch.object(turns, "read", side_effect=turns.Superseded()):
            invalid = f.cli("doctor", "--probe")
        self.assertEqual(invalid["status"], "error")
        self.assertIn("binding_codex", invalid["errors"])
        self.assertEqual(saved, self.h.state.read_bytes())

    def test_codex_in_progress_is_a_snapshot_then_final_arrives_once(self):
        f = self.f
        f.turn("finished", "previous")
        f.cx("event_msg", type="task_started", turn_id="now")
        f.message("user", "active", tid="now")
        for i in range(6):
            f.message("assistant", "working-" + str(i), "commentary", "now")
        f.cx("response_item", type="reasoning", content="DO_NOT_RETURN")
        f.cx("response_item", type="function_call_output", output="DO_NOT_RETURN")
        text = str(self.h.chat("【同步】 看下当前", "antigravity"))
        for term in ("previous", "active", "working-5", "进行中，非终答"):
            self.assertIn(term, text)
        for term in ("working-4", "DO_NOT_RETURN"):
            self.assertNotIn(term, text)
        current = self.h.resolved()["read"]["codex"]
        self.assertNotIn("active", self.h.state.read_text())
        page = f.pull(actor=f.a)
        self.assertEqual(page["status"], "pending")
        self.assertEqual(page["in_progress"]["update"], "working-5")
        self.assertEqual(self.h.resolved()["read"]["codex"], current)
        for args in (("recover", "peer"), ("recover", "last"), ("resume", "--replay"),
                     ("search", "--peer", "working-5")):
            self.assertNotIn("working-5", str(f.cli(*args, actor=f.a)))
        f.message("assistant", "conclusion", "final_answer", "now")
        self.assertNotIn("conclusion", str(f.pull(actor=f.a)))
        f.cx("event_msg", type="task_complete", turn_id="now")
        next_page = f.pull(actor=f.a)
        self.assertNotIn("in_progress", next_page)
        self.assertEqual(next_page["turns"][0]["answers"], [{"text": "conclusion"}])
        self.assertEqual(f.pull(actor=f.a)["status"], "empty")

    def test_codex_activity_respects_verified_parent_controls_and_redaction(self):
        f = self.f
        for request in ("【独立】 NO_OUTPUT", "#tb", "【同步】最近5轮"):
            f.cx("event_msg", type="task_started", turn_id="t")
            f.message("user", request)
            f.message("assistant", "NO_OUTPUT", "commentary")
            self.assertNotIn("in_progress", f.pull(actor=f.a))
            f.cx("event_msg", type="turn_aborted", turn_id="t")
        f.cx("event_msg", type="task_started", turn_id="t")
        f.message("user", "still working")
        f.message("assistant", "secret=NO_OUTPUT", "commentary")
        first = f.pull(actor=f.a)
        self.assertIn("[REDACTED]", first["in_progress"]["update"])
        f.message("assistant", "NO_OUTPUT", "commentary", "other-turn")
        self.assertNotIn("update", f.pull(actor=f.a)["in_progress"])
        f.message("assistant", "old progress", "commentary")
        f.message("user", "new instructions")
        self.assertNotIn("update", f.pull(actor=f.a)["in_progress"])
        f.message("user", "【独立】 NO_OUTPUT")
        self.assertNotIn("in_progress", f.pull(actor=f.a))
        f.cx("event_msg", type="turn_aborted", turn_id="t")
        self.assertNotIn("in_progress", f.pull(actor=f.a))

    def test_busy_window_bound_with_partial_lines_and_markup(self):
        f = self.f
        f.turn("sealed", "汉" * 4500)
        f.cx("event_msg", type="task_started", turn_id="t")
        f.message("user", "current" + "<" * 30000)
        f.message("assistant", "step" + ">" * 30000, "commentary")
        text = self.h.chat("#tb", "antigravity")["injectSteps"][0]["userMessage"]
        self.assertLessEqual(len(text.encode()), 16384)
        self.assertIn("sealed", text)
        self.assertIn("current", text)
        self.assertIn("step", text)
        with f.cpath.open("ab") as log:
            log.write(b'{"type":')
        self.assertNotIn("in_progress", f.pull(actor=f.a))

    def test_active_parent_never_includes_the_worker_or_tool_body(self):
        f = self.f
        f.ag("question", "new task")
        f.ag("reply", "NO_OUTPUT", tool_calls=[{"name": "invoke_subagent"}])
        f.ag("GENERIC", "NO_OUTPUT", source="MODEL")
        got = self.cx()
        self.assertEqual(got["in_progress"]["request"], "new task")
        self.assertEqual(got["from"], "antigravity")
        self.assertNotIn("NO_OUTPUT", str(got))
        self.assertNotIn("antigravity", self.h.resolved()["read"])
        f.ag("reply", "done")
        self.assertEqual(questions(self.cx()), ["new task"])

    def cx(self, prompt="#tb"):
        return decoded(self.h.chat(prompt))

    def no_body(self, **extra):
        f = self.f
        test_bridge.append(f.apath, dict(type="PLANNER_RESPONSE", status="DONE", source="MODEL",
                                         created_at=test_bridge.STAMP, step_index=f.step,
                                         thinking="HIDDEN", output_tokens=12) | extra)
        f.step += 1
        test_bridge.sql(f.adb, "UPDATE conversation_summaries SET step_count=? WHERE conversation_id=?",
                        (f.step, f.aid))

    def test_empty_success_does_not_close_a_question_or_poison_recovery(self):
        f = self.f
        f.ag("question", "evidence")
        self.no_body()
        self.assertEqual(self.cx()["status"], "pending")
        f.ag("reply", "documented answer")
        self.no_body()
        row, = self.cx()["turns"]
        self.assertEqual(row["answers"], [{"text": "documented answer"}])
        for side, target in ((f.c, "peer"), (f.a, "local")):
            page = f.cli("recover", target, "--turns", "1", actor=side)
            self.assertEqual(page["turns"], [row])
            answer = f.cli("expand", row["refs"][-1], actor=side)
            self.assertEqual(answer["text"], "documented answer")
            self.assertNotIn("HIDDEN", str(page) + str(answer))
        self.assertEqual(self.cx()["status"], "empty")

    def test_unknown_or_incomplete_step_is_never_treated_as_empty_success(self):
        f = self.f
        self.peer(1)
        for meta in ({"truncated_fields": ["content"]}, {"content": None}, {"images": [1]},
                     {"attachments": [1]}, {"newBody": "incompatible"}):
            f.ag("question", "ambiguous")
            self.no_body(**meta)
            f.ag("reply", "subsequent")
        f.ag("question", "aborted")
        self.no_body(status="CANCELED")
        f.ag("question", "running")
        self.no_body(status="RUNNING")
        for side, target in ((f.c, "peer"), (f.a, "local")):
            page = f.cli("recover", target, "--turns", "10", actor=side)
            self.assertEqual(questions(page)[-1:], ["Q1"])
        self.assertTrue(self.cx()["pending"])

    def test_completed_stages_before_a_new_question_are_replayable(self):
        f = self.f
        f.ag("question", "long task")
        for report in ("stage one", "stage two"):
            f.ag("reply", report)
            f.ag("reply", "PRIVATE TOOL", tool_calls=[{"name":"run_command"}])
        self.peer(2)
        page = self.cx()
        older, newer = page["turns"]
        self.assertTrue(older["progress"])
        self.assertNotIn("pending", page)
        self.assertNotIn("progress", newer)
        self.assertEqual([a["text"] for a in older["answers"]], ["stage one", "stage two"])
        self.assertNotIn("PRIVATE TOOL", str(page))
        self.assertEqual(page["turns"], self.cx("#tb 重读")["turns"])
        for side, target in ((f.c, "peer"), (f.a, "local")):
            view = f.cli("recover", target, "--turns", "2", actor=side)
            self.assertEqual(view["turns"], page["turns"])
            for ref in older["refs"][1:]:
                self.assertTrue(f.cli("expand", ref, actor=side)["progress"])
        self.assertEqual(self.cx()["status"], "empty")

    def test_suppressed_control_and_aborted_plans_cannot_become_progress(self):
        f = self.f
        for question in ("#tb 最近5轮", "【独立】private", "cancelled"):
            f.ag("question", question)
            f.ag("reply", "NO_STAGE")
            f.ag("reply", "tool", tool_calls=[{"name":"read"}])
            if question == "cancelled":
                f.ag("ERROR_MESSAGE")
        # Pure-ack bare sync followed by tool call stays suppressed even after a later question
        f.ag("question", "#tb")
        f.ag("reply", "已同步。")
        f.ag("reply", "tool", tool_calls=[{"name": "read"}])
        self.peer(1)
        out = self.cx()
        self.assertEqual(questions(out), ["Q1"])
        self.assertNotIn("NO_STAGE", str(out))
        self.assertNotIn("已同步。", str(out))
        self.assertIn("对端错误或中断", out["gaps"])
        self.assertNotIn("NO_STAGE", str(self.cx("#tb 最近5轮")))
        # An actively running (unclosed) bare sync with a tool call still does not leak as live progress
        f.ag("question", "#tb")
        f.ag("reply", "IN_FLIGHT_STAGE")
        f.ag("reply", "tool", tool_calls=[{"name": "read"}])
        live = self.cx()
        self.assertNotIn("IN_FLIGHT_STAGE", str(live))

    def test_old_cursor_and_sealed_range_containing_a_blank_or_skipped_stage(self):
        f = self.f
        self.peer(1)
        self.peer(2)
        f.ag("reply", "private", tool_calls=[{"name":"run_command"}])
        self.peer(3)
        self.no_body()
        f.ag("question", "waiting")
        self.no_body()
        current_event = turns._event
        def previous(*args):
            e = current_event(*args)
            return replace(e, kind="assistant") if e and e.kind == "blank" else e
        with patch.object(turns, "_event", previous), patch.object(turns.Turn, "deliverable", turns.Turn.complete):
            old = f.pull("--turns", "1")
        self.assertEqual(questions(old), ["waiting"])
        self.assertEqual(questions(self.cx("#tb 重读")), ["waiting"])
        self.assertEqual(questions(f.cli("expand", old["earlier_ref"], actor=f.c)), ["Q1","Q3"])
        self.assertEqual(questions(self.cx("#tb 补读")), ["Q1","Q3"])
        f.ag("reply", "real answer")
        self.assertEqual(self.cx()["turns"][0]["answers"], [{"text":"real answer"}])
        self.assertEqual(self.cx()["status"], "empty")

    def test_stage_then_late_answer_fill_never_repeats_the_delivered_prefix(self):
        f = self.f
        text = "初步结果🔬" * 1080
        f.ag("question", "task")
        f.ag("reply", text)
        f.ag("reply", "private tool", tool_calls=[{"name": "wait"}])
        row, = self.cx()["turns"]
        self.assertTrue(row["progress"])
        self.assertIn("expand_ref", row["answers"][0])
        self.assertEqual(self.cx()["status"], "pending")
        f.ag("reply", "latest")
        self.assertTrue(self.cx("#tb 重读")["turns"][0]["progress"])
        first, = row["answers"]
        delivered = first["text"]
        while len(delivered) + len(first["tail"]) < len(text):
            extra, = self.cx("#tb 补读")["turns"]
            self.assertTrue(extra["progress"] and extra["suffix"])
            self.assertEqual(extra["refs"], row["refs"])
            self.assertTrue(extra["answers"][0]["middle"] and extra["answers"][0]["text"])
            delivered += extra["answers"][0]["text"]
        self.assertEqual(delivered + first["tail"], text)
        final, = self.cx()["turns"]
        self.assertTrue(final["continuation"])
        self.assertNotIn("progress", final)
        self.assertEqual(final["answers"], [{"text": "latest"}])
        self.assertEqual(self.cx()["status"], "empty")

    def test_empty_steps_do_not_hide_final_or_create_false_finals(self):
        f = self.f
        self.peer(0)
        f.ag("question", "latest")
        f.ag("reply", "progress")
        for blank in ("\n", "   ", ""):
            f.ag("reply", blank)
        f.ag("reply", "complete")
        for side, target in ((f.c, "peer"), (f.a, "local")):
            row, = f.cli("recover", target, "--turns", "1", actor=side)["turns"]
            self.assertEqual(row["request"]["text"], "latest")
            self.assertEqual([a["text"] for a in row["answers"]], ["progress", "complete"])
        self.assertEqual(questions(self.cx()), ["Q0", "latest"])
        f.ag("question", "pending")
        f.ag("reply", "\n")
        self.assertEqual(self.cx()["status"], "pending")
        f.ag("reply", "done")
        self.assertEqual(questions(self.cx()), ["pending"])

    def test_same_turn_new_submissions_are_distinct_from_retries(self):
        f, h = self.f, self.h
        ev = h.cx_event("original", log=True)
        for i, prompt in enumerate(("#tb", "#tb", "【同步】review")):
            self.peer(i)
            f.message("user", prompt, tid=ev["turn_id"])
            call = ev | dict(prompt=prompt)
            with ThreadPoolExecutor(2) as pool:
                replies = list(pool.map(h.invoke, [call, call]))
            self.assertEqual(replies.count({}), 1)
            self.assertEqual(questions(decoded(next(filter(bool, replies)))), [f"Q{i}"])
            f.message("assistant", "progress", "commentary", tid=ev["turn_id"])
            self.assertEqual(h.invoke(call), {})
            self.assertEqual(f.pull(actor=f.a)["status"], "pending")
        f.message("assistant", "one answer", "final_answer", tid=ev["turn_id"])
        f.cx("event_msg", type="task_complete", turn_id=ev["turn_id"])
        self.assertEqual(questions(f.pull(actor=f.a)), ["original\n【同步】review"])

    def test_codex_retry_straddling_native_append(self):
        f, h = self.f, self.h
        ev = h.cx_event("#tb")
        f.cx("event_msg", type="task_started", turn_id=ev["turn_id"])
        self.peer(1)
        self.assertEqual(questions(decoded(h.invoke(ev))), ["Q1"])
        f.message("user", "#tb", tid=ev["turn_id"])
        self.peer(2)
        self.assertEqual(h.invoke(ev), {})
        f.message("user", "#tb", tid=ev["turn_id"])
        self.assertEqual(questions(decoded(h.invoke(ev))), ["Q2"])
        self.assertEqual(h.invoke(ev), {})

    def test_repeated_codex_hook_while_new_work_arrives(self):
        h, f = self.h, self.f
        self.peer(1)
        ev = h.cx_event("#tb", log=True)
        self.assertEqual(questions(decoded(h.invoke(ev))), ["Q1"])
        self.peer(2)
        self.assertEqual(h.invoke(ev), {})
        f.cx("event_msg", type="turn_aborted", turn_id=ev["turn_id"])
        self.assertEqual(self.cx("#tb 重读")["status"], "no_delivery")
        self.assertEqual(questions(self.cx()), ["Q1", "Q2"])
        self.assertEqual(self.cx()["status"], "empty")

    def test_inline_sync_during_tool_work_keeps_task_and_marks_uncertainty(self):
        f = self.f
        for i, cmd in enumerate(("#tb", "【同步】check also", "#tb 补读", "#tb 最近1轮")):
            f.ag("question", f"work {i}")
            f.ag("reply", "tool payload", tool_calls=[{"name":"wait"}])
            f.ag("question", cmd)
            self.assertEqual(self.cx()["status"], "pending")
            f.ag("reply", f"result {i}")
            data = self.cx()
            row, = data["turns"]
            self.assertTrue(row["interleaved"])
            expected = f"work {i}" + ("\n"+cmd if i == 1 else "")
            self.assertEqual(row["request"]["text"], expected)
            self.assertEqual(row["answers"], [{"text":f"result {i}"}])
            self.assertNotIn("tool payload", str(data))
            self.assertEqual(self.cx()["status"], "empty")

    def test_inline_sync_does_not_reopen_private_or_cancelled_work(self):
        f = self.f
        f.ag("question", "【独立】do not share")
        f.ag("reply", "wait", tool_calls=[{"name":"wait"}])
        f.ag("question", "#tb")
        f.ag("reply", "private result")
        self.assertEqual(self.cx()["status"], "empty")
        f.ag("question", "cancelled")
        f.ag("reply", "working", tool_calls=[{"name":"read"}])
        f.ag("reply", "", status="CANCELED", tool_calls=[{"name":"read"}])
        f.ag("question", "#tb")
        f.ag("reply", "ack only")
        self.assertNotIn("ack only", str(self.cx()))
        self.peer(1)
        f.ag("question", "#tb")
        f.ag("reply", "separate receipt")
        self.assertEqual(questions(self.cx()), ["Q1"])

    def test_same_task_late_answer_after_intervening_sync(self):
        f = self.f
        self.peer(1)
        self.assertEqual(questions(self.cx()), ["Q1"])
        f.ag("reply", "wait", tool_calls=[{"name":"wait"}])
        f.ag("question", "#tb")
        f.ag("reply", "late completion")
        row, = self.cx()["turns"]
        self.assertTrue(row["continuation"])
        self.assertEqual(row["answers"], [{"text":"late completion"}])
        self.assertEqual(questions(self.cx("#tb 最近1轮")), ["Q1"])

    def test_late_completion_keeps_merged_question_for_replay_and_fill(self):
        f = self.f
        f.ag("question", "initial")
        f.ag("reply", "waiting", tool_calls=[{"name": "wait"}])
        f.ag("question", "#tb check this too")
        f.ag("reply", "intermediate")
        asked = ["initial\n#tb check this too"]
        self.assertEqual(questions(self.cx()), asked)
        self.assertEqual(self.cx()["status"], "empty")
        f.ag("reply", "final" * 3950)
        page = self.cx()
        self.assertEqual(questions(page), asked)
        self.assertTrue(page["turns"][0]["continuation"])
        self.assertEqual(questions(self.cx("#tb 重读")), asked)
        extra = self.cx("#tb 补读")
        self.assertEqual(extra["status"], "ok")
        part = page["turns"][0]["answers"][0]
        self.assertEqual(part["text"] + extra["turns"][0]["answers"][0]["text"] + part["tail"], "final" * 3950)
        self.assertEqual(self.cx()["status"], "empty")

    def background(self, request):
        f = self.f
        f.ag("question", request)
        f.ag("reply", "", tool_calls=[{"name": "run_command"}])
        task = f"{f.aid}/task-{f.step}"
        f.ag("GENERIC", f"Created At: now\nTool is running as a background task with task id: {task}\n"
             "private tool payload", status="RUNNING", source="MODEL")
        f.ag("reply", "waiting")
        return task

    def wake(self, task):
        self.f.ag("SYSTEM_MESSAGE", f'<SYSTEM_MESSAGE>\n[Message] timestamp=now sender={task} '
                  f'priority=MESSAGE_PRIORITY_HIGH content=Task id "{task}" finished with result:\n'
                  "private tool output")

    def test_send_now_preserves_background_completion_and_skips_control_receipt(self):
        f = self.f
        task = self.background("work")
        first = self.cx()
        self.assertTrue(first["pending"])
        self.assertEqual(questions(first), ["work"])
        f.ag("question", "#tb")
        f.ag("reply", "receipt only")
        self.wake("another/task-2")
        f.ag("reply", "not this task")
        self.assertEqual(self.cx()["status"], "pending")
        self.wake(task)
        self.assertEqual(self.cx()["status"], "pending")
        f.ag("reply", "completed")
        final = self.cx()
        row, = final["turns"]
        self.assertTrue(row["interleaved"] and row["continuation"])
        self.assertEqual(row["answers"], [{"text": "completed"}])
        self.assertEqual(self.cx("#tb 重读")["turns"], final["turns"])
        history = self.cx("#tb 最近1轮")
        self.assertEqual([a["text"] for a in history["turns"][0]["answers"]], ["waiting", "completed"])
        self.assertNotIn("private tool", str(history))
        self.assertEqual(self.cx()["status"], "empty")

    def test_private_background_work_keeps_its_boundary_during_control(self):
        task = self.background("[独立] my task")
        self.f.ag("question", "#tb 最近3轮")
        self.f.ag("reply", "receipt")
        self.wake(task)
        self.f.ag("reply", "private final")
        task = self.background("【独立】another task")
        self.f.ag("question", "#tb also check")
        self.f.ag("reply", "new request receipt")
        self.wake(task)
        self.f.ag("reply", "another private final")
        self.peer(7)
        for data, expected in ((self.cx(), ["Q7"]), (self.cx("#tb 最近5轮"), ["old ag", "Q7"])):
            self.assertEqual(questions(data), expected)
            self.assertNotIn("private", str(data))

    def test_background_finish_during_a_different_question_does_not_steal_it(self):
        task = self.background("old task")
        self.cx()
        self.f.ag("question", "new task")
        self.f.ag("reply", "", tool_calls=[{"name":"read"}])
        self.wake(task)
        self.f.ag("reply", "new result")
        row, = self.cx()["turns"]
        self.assertEqual(row["request"]["text"], "new task")
        self.assertTrue(row["interleaved"])
        self.assertEqual(self.cx("#tb 重读")["turns"], [row])
        self.assertEqual(self.cx()["status"], "empty")

    def test_private_background_return_cannot_surface_under_public_question(self):
        task = self.background("【独立】private")
        self.peer(3)
        self.cx()
        self.wake(task)
        self.f.ag("reply", "UNSHARED")
        self.assertNotIn("UNSHARED", str(self.cx()))
        self.assertNotIn("UNSHARED", str(self.cx("#tb 最近3轮")))

    def test_queued_control_after_task_finishes_is_a_separate_receipt(self):
        task = self.background("original")
        self.wake(task)
        self.f.ag("reply", "completed before queued control")
        self.f.ag("question", "#tb")
        self.f.ag("reply", "receipt")
        row, = self.cx()["turns"]
        self.assertNotIn("interleaved", row)
        self.assertEqual([a["text"] for a in row["answers"]], ["waiting", "completed before queued control"])

    def test_numbered_fill_does_not_consume_new_work(self):
        for i in range(25):
            self.peer(i)
        self.assertEqual(self.cx()["omitted_earlier"], 15)
        self.peer(25)
        for prompt in ("#tb 补读5轮", "#tb 补读五轮"):
            out = self.cx(prompt)
            self.assertEqual(len(questions(out)), 5)
        self.assertEqual(questions(self.f.pull("--fill", "--turns", "3")), ["Q2", "Q3", "Q4"])
        for cmd in ("#tb 补读0轮", "#tb 补读21轮", "#tb 补读-2轮", "#tb 补读 0 轮"):
            self.assertEqual(self.cx(cmd)["status"], "invalid")
        self.assertEqual(questions(self.cx("#tb 补读 2 轮，查原话")), ["Q0","Q1"])
        self.assertEqual(questions(self.cx()), ["Q25"])

    def test_inline_log_keeps_followup_without_exposing_real_metadata(self):
        msg = dict(status="DONE", type="USER_INPUT", source="USER_EXPLICIT")
        pasted = "<USER_REQUEST>q</USER_REQUEST>\n<ADDITIONAL_METADATA>copy</ADDITIONAL_METADATA>"
        visible = "check " + pasted + " correction " + pasted + " last"
        outer = "<USER_REQUEST>"+visible+"</USER_REQUEST>\n<ADDITIONAL_METADATA>private</ADDITIONAL_METADATA>"
        self.assertEqual(antigravity.parse(msg | dict(content=outer)).body, visible)
        plain = "<USER_REQUEST>"+visible+"</USER_REQUEST>"
        self.assertEqual(antigravity.parse(msg | dict(content=plain)).body, visible)
        self.f.ag("question", outer)
        self.f.ag("reply", "ok")
        text, = questions(self.cx())
        self.assertIn("correction", text)
        self.assertTrue(text.endswith("last"))
        for part in ("copy", "private"):
            self.assertNotIn(part, text)
        actual = "<USER_REQUEST>public</USER_REQUEST><ADDITIONAL_METADATA>private " + pasted + "</ADDITIONAL_METADATA>"
        self.assertEqual(antigravity.parse(msg | dict(content=actual)).body, "public")
        sample = "a tag <USER_REQUEST>example</USER_REQUEST>"
        actual = "<USER_REQUEST>"+sample+"</USER_REQUEST><ADDITIONAL_METADATA>private</ADDITIONAL_METADATA></USER_REQUEST>"
        self.assertEqual(antigravity.parse(msg | dict(content=actual)).body, sample)

    def test_batch_flags_truncation_inside_an_earlier_range_without_consuming_it(self):
        f = self.f
        question = "中" * 2800
        f.ag("question", question)
        f.ag("reply", "ok")
        f.ag("question", "last")
        f.ag("reply", "x" * 27000)
        first = self.cx()
        earlier = first["earlier_ref"]
        latest = first["turns"][0]["answers"][0]["expand_ref"]
        saved = self.h.state.read_bytes()
        result = f.cli("expand", "--batch", earlier, earlier, latest, actor=f.c)
        self.assertEqual(result["partial_parts"], [1, 2])
        part = result["parts"][0]["turns"][0]["request"]
        rest = f.cli("expand", "--batch", part["expand_ref"], actor=f.c)
        self.assertNotIn("partial_parts", rest)
        self.assertEqual(part["text"] + rest["parts"][0]["text"], question)
        self.assertEqual(saved, self.h.state.read_bytes())

    def test_partial_context_and_suffix_without_batch_announcement(self):
        h, f = self.h, self.f
        f.turn("long"*4500, "short")
        f.turn("new", "answer")
        def send(prompt):
            text = h.invoke(h.ag_input(prompt), "antigravity")["injectSteps"][0]["userMessage"]
            f.ag("reply", "ack")
            self.assertLessEqual(len(text.encode()), 8192)
            return text
        start = send("#tb")
        self.assertNotIn("批", start.splitlines()[0])
        self.assertIn("expand_ref=", start)
        self.assertNotIn("首句", start)
        self.assertIn("按需", start)
        next_preview = send("#tb")
        self.assertNotIn("未读", next_preview)
        self.assertNotIn("#tb 补读", next_preview)
        self.assertIn("历史", next_preview)
        later = send("#tb 补读")
        self.assertIn("提问后文 │", later)
        self.assertNotIn("答复 │ short", later)
