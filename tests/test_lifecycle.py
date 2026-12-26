"""Visible responses across desktop lifecycle events. All examples are synthetic."""
from unittest import TestCase
from unittest.mock import patch

from ai_bridge.adapters import antigravity

from tests import test_bound_history

CP = ("# Resuming from a compaction\n\nYou are continuing work on the task described above, "
      "but you have lost access to the full conversation history, and need to resume work efficiently "
      "using the progress summary below:\n\nNEVER_SHARE_THE_SUMMARY")
FAIL = ("The following is a <SYSTEM_MESSAGE> not actually sent by the user. It is provided by the system "
        "as important information to pay attention to.\n\n<SYSTEM_MESSAGE>\n"
        "[Message] timestamp=2026-01-02T03:04:05Z sender=system priority=MESSAGE_PRIORITY_HIGH "
        'content=The subagent Example (research) with id "{}" encountered an error and has either '
        "stopped or failed to start execution: RESOURCE_EXHAUSTED (code 429): NEVER_SHARE_THE_ERROR\n"
        "</SYSTEM_MESSAGE>")


class Lifecycle(TestCase):
    def setUp(self):
        b = self.b = test_bound_history.BoundHistoryTests()
        self.addCleanup(b.doCleanups)
        b.setUp()
        b.bind("--backfill", "0")
        self.job = b.worker()
        self.f = b.f

    def compact(self):
        f = self.f
        f.ag("question", "/compact retain comparison criteria")
        f.ag("SYSTEM_MESSAGE", "bookkeeping", source="SYSTEM_SDK")
        f.ag("CHECKPOINT", CP)

    def test_probe_counts_native_shapes_even_if_parser_would_filter_them(self):
        f = self.f
        self.compact()
        f.ag("reply", "visible")
        f.ag("reply", " \n\t")
        f.message("assistant", " \n\t", "final_answer")
        f.ag("CHECKPOINT", "unknown resume content")
        f.cx("event_msg", type="context_compacted")
        f.ag("reply", "unknown payload", source="MODEL_V2")
        f.message("assistant", "different phase", "answer_v2")
        before = f.state.read_bytes()
        result = f.cli("doctor", "--probe")["parser_probe"]
        ag, cx = result["antigravity"], result["codex"]
        self.assertEqual((ag["native_answers"], ag["unknown_answers"], ag["compactions"],
                          ag["unknown_checkpoints"], ag["status"]), (2, 1, 1, 1, "review"))
        self.assertEqual((cx["native_answers"], cx["unknown_answers"], cx["status"]), (1, 1, "review"))
        self.assertEqual(cx["compactions"], 1)
        self.assertNotIn("unknown resume content", str(result))
        self.assertNotIn("unknown payload", str(result))
        self.assertEqual(before, f.state.read_bytes())
        f.cli("bind", "--no-history", actor=f.a)
        ag = f.cli("doctor", "--probe")["parser_probe"]["antigravity"]
        self.assertEqual(ag["sessions"], 0)

    def test_compact_and_parallel_child_results_survive_across_cursors(self):
        f, job = self.f, self.job
        f.ag("question", "closed job")
        f.ag("reply", "closed answer")
        f.pull()
        self.compact()
        other = job.add_child()
        f.ag("reply", "", tool_calls=[{"name": "invoke_subagent"}]*2)
        for child in (job.worker, other):
            f.ag("GENERIC", '{"conversationId":"'+child+'"}', source="MODEL")
        f.ag("reply", "stage zero")
        first = f.pull()
        self.assertIn("stage zero", str(first))
        self.assertTrue(first["turns"][0]["after_compact"])
        f.ag("question", "next actual question")
        f.ag("reply", "separate result")
        job.wake(job.worker, "stage one")
        job.wake(other, "stage two")
        second = f.pull()
        self.assertEqual([x["text"] for row in second["turns"] for x in row["answers"]],
                         ["separate result", "stage one", "stage two"])
        for row in second["turns"][1:]:
            self.assertTrue(row["after_compact"])
            self.assertNotIn("next actual", row["request"]["text"])
        self.assertEqual(f.pull()["status"], "empty")
        history = f.cli("recover", "peer", actor=f.c)
        self.assertIn("stage zero", str(history))
        self.assertIn("stage two", str(history))
        for result in (first, second, history):
            self.assertIn("[压缩时用户补充要求] retain comparison criteria", str(result))
            self.assertNotIn("NEVER_SHARE", str(result))

    def test_no_new_answer_no_false_pending_or_forwarding_of_checkpoint(self):
        f = self.f
        self.compact()
        self.assertEqual(f.pull()["status"], "empty")
        f.ag("question", "another task")
        f.ag("reply", "unrelated")
        self.assertNotIn("after_compact", str(f.pull()))

    def test_search_does_not_offer_compact_command_as_parent_question(self):
        f = self.f
        f.ag("question", "previous request")
        f.ag("reply", "previous result")
        self.compact()
        f.ag("reply", "resumed finding")
        f.ag("question", "next request")
        f.ag("reply", "next result")
        before = f.state.read_bytes()
        for flags in ((), ("--cached",), ("--compact",)):
            hit, = self.b.find("resumed finding", *flags)["results"]
            self.assertTrue(hit["after_compact"])
            self.assertNotIn("context", hit)
            self.assertNotIn("paired_with", hit)
        both = self.b.find("resumed finding", "--or", "retain comparison criteria")["results"]
        self.assertEqual({r["role"] for r in both}, {"user", "assistant"})
        self.assertFalse(any("paired_with" in r or "context" in r for r in both))
        hit, = self.b.find("resumed finding", "--around", "1")["results"]
        self.assertTrue(hit["after_compact"])
        self.assertNotIn("retain comparison criteria", str(hit))
        self.assertEqual({r["relative_turn"] for r in hit["context"]}, {-1, 1})
        other, = self.b.find("next result", "--around", "1")["results"]
        self.assertNotIn("after_compact", other)
        self.assertNotIn("retain comparison criteria", str(other))
        self.assertTrue(next(r for r in other["context"] if r["excerpt"] == "resumed finding")["after_compact"])
        self.assertEqual(f.state.read_bytes(), before)

    def test_explicit_lookup_and_expansion_keep_continuation_labels(self):
        f = self.f
        self.compact()
        f.ag("reply", "resumed finding")
        before = f.state.read_bytes()
        hit, = f.cli("search", "--session", f.a, "resumed finding")["results"]
        opened = f.cli("expand", hit["ref"])
        for item in (hit, opened):
            self.assertTrue(item["after_compact"])
            self.assertNotIn("retain comparison criteria", str(item))
        self.assertEqual(f.state.read_bytes(), before)

    def test_empty_checkpoint_does_not_consume_a_neighboring_turn(self):
        f = self.f
        f.ag("question", "first request")
        f.ag("reply", "first result")
        self.compact()
        f.ag("question", "second request")
        f.ag("reply", "second result")
        hit, = self.b.find("second result", "--around", "1")["results"]
        self.assertNotIn("after_compact", hit)
        self.assertNotIn("retain comparison criteria", str(hit))
        self.assertEqual([r["excerpt"] for r in hit["context"] if r["relative_turn"] == -1],
                         ["first request", "first result"])
        raw, = self.b.find("retain comparison criteria")["results"]
        self.assertEqual(raw["role"], "user")
        self.assertNotIn("context", raw)

    def test_signed_delivery_before_upgrade_is_exact_even_when_hidden_answer_returns(self):
        f = self.f
        f.ag("question", "prior")
        f.ag("reply", "prior answer")
        self.compact()
        f.ag("reply", "recovered behind saved cursor")
        f.ag("question", "later")
        f.ag("reply", "later answer")
        with patch.object(antigravity, "compaction", return_value=False):
            delivered = f.pull("--turns", "1")
        before = f.state.read_bytes()
        old = f.cli("recover", "last", actor=f.c)
        early = f.cli("expand", delivered["earlier_ref"], actor=f.c)
        gap = f.pull("--fill", commit=False)
        self.assertIn("later answer", str(old))
        for item in (early, gap):
            self.assertIn("prior answer", str(item))
        self.assertNotIn("behind saved cursor", str((old, early, gap)))
        self.assertIn("behind saved cursor", str(f.cli("recover", "peer", actor=f.c)))
        self.assertEqual(f.state.read_bytes(), before)
        self.assertEqual(f.pull()["status"], "empty")
        f.apath.write_bytes(f.apath.read_bytes().replace(b"later answer", b"other answer"))
        with self.assertRaises(ValueError):
            f.cli("recover", "last", actor=f.c)

    def test_replay_before_upgrade_does_not_attach_recovered_failure(self):
        f = self.f
        self.job.start("research")
        f.ag("SYSTEM_MESSAGE", FAIL.format(self.job.worker))
        f.ag("reply", "recovered failure")
        f.ag("question", "different")
        f.ag("reply", "new result")
        with patch.object(antigravity, "failed_child", return_value=None):
            delivered = f.pull()
        restored = f.cli("recover", "last", actor=f.c)
        self.assertEqual(restored["turns"], delivered["turns"])
        self.assertNotIn("recovered failure", str(restored))
        self.assertIn("recovered failure", str(f.cli("recover", "peer", actor=f.c)))

    def test_unverified_checkpoint_or_opt_out_never_opens_the_next_turn(self):
        f = self.f
        for body, extra in (("plain", {}), (CP, {"source": "MODEL"}), (CP, {"status": "ERROR"})):
            f.ag("question", "/compact")
            f.ag("CHECKPOINT", body, **extra)
            f.ag("reply", "suppressed")
        f.ag("question", "【独立】 secret")
        f.ag("reply", "private")
        self.compact()
        f.ag("reply", "continued private")
        self.assertFalse(f.pull()["turns"])
        self.assertFalse(f.cli("recover", "peer", actor=f.c)["turns"][-1].get("after_compact"))

    def test_verified_failure_keeps_parent_and_updates_warm_index(self):
        f, job = self.f, self.job
        job.start("original task")
        self.b.find("waiting")
        f.pull()
        job.wake(job.worker, "stage before failure")
        f.pull()
        f.ag("question", "unrelated")
        f.ag("reply", "unrelated reply")
        f.pull()
        f.ag("SYSTEM_MESSAGE", FAIL.format(job.worker))
        f.ag("reply", "parent recovery confirmed")
        out = f.pull()
        self.assertIn("parent recovery confirmed", str(out))
        self.assertEqual(out["turns"][0]["request"]["text"], "original task")
        self.assertEqual(f.pull()["status"], "empty")
        hit, = self.b.find("parent recovery confirmed")["results"]
        self.assertIn("original task", str(hit))
        self.assertTrue(hit["after_child_error"])
        direct, = f.cli("search", "--session", f.a, "parent recovery confirmed")["results"]
        self.assertTrue(direct["after_child_error"])
        self.assertTrue(f.cli("expand", direct["ref"])["after_child_error"])
        self.assertNotIn("NEVER_SHARE", str((hit, out)))

    def test_sibling_return_has_its_own_attribution_after_failure(self):
        f, job = self.f, self.job
        other = job.add_child()
        job.start("two jobs", other=other)
        f.pull()
        f.ag("SYSTEM_MESSAGE", FAIL.format(job.worker))
        f.ag("reply", "one worker needs attention")
        first, = f.pull()["turns"]
        self.assertTrue(first["after_child_error"])
        job.wake(other, "the other worker finished")
        second, = f.pull()["turns"]
        self.assertEqual(second["request"]["text"], "two jobs")
        self.assertNotIn("after_child_error", second)
        self.assertEqual(f.pull()["status"], "empty")

    def test_altered_or_unrelated_notices_are_external(self):
        f, job = self.f, self.job
        for i, msg in enumerate((FAIL.replace("encountered", "forwarded").format(job.worker),
                                 FAIL.format(job.add_child()), FAIL.format(job.worker)+"postscript")):
            job.start("parent task")
            f.ag("SYSTEM_MESSAGE", msg)
            f.ag("reply", f"unrelated output {i}")
        self.assertNotIn("unrelated output", str(f.pull()))
        self.assertFalse(self.b.find("unrelated output")["results"])


class DesktopFixture(TestCase):
    def setUp(self):
        from tests.test_handoff import HandoffTests
        self.h = HandoffTests()
        self.addCleanup(self.h.doCleanups)
        self.h.setUp()
        f = self.f = self.h.f
        f.link()

    def send(self, text="#tb"):
        return str(self.h.chat(text, "antigravity"))


class PromptTests(DesktopFixture):
    def test_no_history_widening_when_asking_for_pre_compact_original(self):
        f = self.f
        f.ag("question", "local")
        f.ag("reply", "original text")
        f.ag("CHECKPOINT", CP)
        f.ag("question", "later")
        f.ag("reply", "new text")
        output = str(f.cli("recover", "local", "--before-compact", actor=f.a))
        self.assertIn("original text", output)
        for key in ("new text", "old ag reply", "NEVER_SHARE"):
            self.assertNotIn(key, output)

    def test_retired_restore_is_only_kept_for_transcript_parsing(self):
        from ai_bridge import commands
        self.f.pull(actor=self.f.c)
        self.f.pull(actor=self.f.a)
        for text in ("【恢复】", "[恢复] 本端", "[恢复] 压缩前"):
            self.assertIsNone(commands.parse(text, "codex"))
            self.assertEqual(commands.parse(text, "codex", transcript=True).action, "recover")
            self.assertEqual(self.h.invoke(self.h.cx_event(text)), {})
            self.assertEqual(self.send(text), "{}")

    def test_only_one_escaped_codex_prefix_is_normalized(self):
        from tests.test_handoff_ux import annotated
        f, h = self.f, self.h
        f.pull(actor=f.c)
        f.pull(actor=f.a)
        f.ag("question", "actual")
        f.ag("reply", "TEST_ANSWER")
        for text in (r"`\#tb`", r"\\#tb task", r"\#tbc", r"eg \#tb task", annotated(quote=r"\#tb")):
            self.assertEqual(h.invoke(h.cx_event(text)), {})
        self.assertEqual(self.send(r"\#tb task"), "{}")
        self.assertIn("TEST_ANSWER", str(h.invoke(h.cx_event(annotated(r"\#tb 最近1轮")))))
        event = h.cx_event(r"\#tb task")
        self.assertIn("TEST_ANSWER", str(h.invoke(event)))
        self.assertEqual(h.invoke(event), {})

    def test_status_query_can_precede_one_late_delivery(self):
        h, f = self.h, self.f
        f.turn("fetch", "RIGHT")
        for args, ok in (({"Action": "kill"}, False), ({"Action": "status", "TaskId": "other/task-2"}, False),
                         ({"Action": "list", "extra": 1}, False),
                         ({"Action": "status", "TaskId": f.aid+"/task-32"}, True)):
            e = h.ag_input("#tb 请求")
            f.ag("reply", "", tool_calls=[dict(name="manage_task", args=args)])
            f.ag("GENERIC", "hidden", source="MODEL")
            e.update(invocationNum=1, initialNumSteps=f.step)
            response = h.invoke(e, "antigravity")
            self.assertEqual("RIGHT" in str(response), ok)
            self.assertNotIn("hidden", str(response))
            self.assertEqual(h.invoke(e, "antigravity"), {})
