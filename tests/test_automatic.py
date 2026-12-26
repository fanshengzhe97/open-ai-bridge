"""On-demand sync delivery in isolated desktop homes."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import unittest

from tests import test_bridge, test_handoff
from scripts import handoff


def questions(result):
    return [row["request"]["text"] for row in result["turns"]]


def decoded(reply):
    if not reply:
        return {}
    text = (reply["hookSpecificOutput"]["additionalContext"] if "hookSpecificOutput" in reply
            else reply["injectSteps"][0]["userMessage"])
    if "hookSpecificOutput" in reply:
        return json.loads(text.split("\n", 1)[1])
    # The Antigravity client displays quoted lines. Assert what a user sees.
    lines = text.splitlines()
    result = dict(item.split("=", 1) for item in lines[-1].split(" · "))
    if " · " in lines[0]:
        result["from"] = lines[0].split(" · ", 1)[0].split()[-1].lower()
    for line in lines[1:-1]:
        label, _, body = line.partition(" │ ")
        if label == "原提问节选":
            result.setdefault("turns", []).append(dict(request={"text":""}, answers=[], suffix=True, request_hint=body))
        elif label in ("提问", "提问后文"):
            result.setdefault("turns", []).append(dict(request={"text":body}, answers=[]))
        elif label == "答复结尾":
            result["turns"][-1]["answers"][-1]["tail"] = body
        elif line.startswith("中间省略 "):
            result["turns"][-1]["answers"][-1]["omitted_middle_chars"] = int(line.split()[1])
        elif label == "答复" or label.startswith("答复 ") and label.endswith((" 中段", " 后文")):
            part = {"text":body}
            if label.endswith("中段"):
                part["middle"] = True
            if len(label.split()) == 3:
                part["part"] = int(label.split()[1])
            result["turns"][-1]["answers"].append(part)
        elif line.startswith("绑定时 "):
            result["at_bind"] = {"turns":int(line.split()[1])}
        elif line.startswith("提示  "):
            result["notice"] = line
    return result


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.h = test_handoff.HandoffTests()
        self.addCleanup(self.h.doCleanups)
        self.h.setUp()
        self.f = self.h.f
        self.state = self.h.state

    def bind(self, *flags):
        return [self.f.cli("bind", *flags, actor=who) for who in (self.f.a, self.f.c)]

    def ag(self, q, a="result"):
        self.f.ag("question", q)
        self.f.ag("reply", a)

    def incoming(self, prompt="[同步]"):
        return decoded(self.h.chat(prompt))

    def assert_empty_sync(self):
        result = self.incoming()
        self.assertEqual(result["status"], "empty")
        self.assertIn("notice", result)
        self.assertFalse({"turns", "pending"} & result.keys())

    def test_previews_label_both_directions_and_local_recovery_without_identifiers(self):
        f, h = self.f, self.h
        self.bind("--future-only")
        self.ag("from one")
        delivered = self.incoming()
        f.turn("from two", "reply")
        reverse = decoded(h.invoke(h.ag_input("[同步]"), "antigravity"))
        recovered = decoded(handoff.payload("codex", f.cli("recover", "local", actor=f.c))[0])
        for out, provider in ((delivered, "antigravity"), (reverse, "codex"), (recovered, "codex")):
            self.assertEqual(out["from"], provider)
            self.assertNotIn(f.aid, str(out))
            self.assertNotIn(f.sid, str(out))
            self.assertNotIn(str(f.home), str(out))
        self.assertEqual(recovered["target"], "local")

    def test_recent_view_preserves_progress_and_returns_only_the_real_task(self):
        f, h = self.f, self.h
        self.bind("--future-only")
        f.turn("step one", "checked")
        f.turn("step two", "ready")
        task = "[同步] 最近1轮，请核对下一步"
        for prompt, response in (("[同步] 最近1轮", "view receipt"), (task, "review result")):
            view = decoded(h.invoke(h.ag_input(prompt), "antigravity"))
            self.assertEqual(view["target"], "peer")
            self.assertEqual(questions(view), ["step two"])
            f.ag("reply", response)
        state = json.loads(self.state.read_bytes())
        self.assertEqual(state["read"], {})
        batch = decoded(h.invoke(h.ag_input("[同步]"), "antigravity"))
        self.assertEqual(questions(batch), ["step one", "step two"])
        f.ag("reply", "sync receipt")
        reverse = self.incoming()
        self.assertEqual(questions(reverse), [task])
        self.assertEqual(reverse["turns"][0]["answers"], [{"text": "review result"}])
        self.assert_empty_sync()
        self.assertEqual(f.pull(actor=f.a)["status"], "empty")

    def test_chinese_window_latest_whole_then_contiguous_partial_or_range(self):
        self.bind("--future-only")
        for n in (700, 2100, 2700, 7000):
            old = "评审" + "论文与图表🙂" * 600
            answer = "中" * n
            self.ag("older", old)
            self.ag("latest", answer)
            data = self.h.chat("[同步]")
            out = decoded(data)
            self.assertLessEqual(len(data["hookSpecificOutput"]["additionalContext"].encode()), 8192 if n <= 2100 else 12288 if n == 2700 else 16384)
            latest = out["turns"][-1]["answers"][0]
            if n <= 2700:
                self.assertEqual(latest, {"text": answer})
                part = out["turns"][-2]["answers"][0]
                self.assertTrue(old.startswith(part["text"]))
                self.assertTrue(old.endswith(part["tail"]))
                self.assertGreater(len((part["text"]+part["tail"]).encode()), 480)
                self.assertEqual(len(old), len(part["text"])+len(part["tail"])+part["omitted_middle_chars"])
                self.assertIn("expand_ref", part)
            else:
                self.assertTrue(answer.startswith(latest["text"]))
                self.assertTrue(answer.endswith(latest["tail"]))
                self.assertIn("expand_ref", latest)
                self.assertEqual(out["omitted_earlier"], 1)
                self.assertEqual(questions(self.earlier(out)), ["older"])
            self.assert_empty_sync()

    def test_page_rotation_and_rewind_invalidate_only_affected_ranges(self):
        f = self.f
        self.bind("--future-only")
        f.turn("old", "must survive")
        original = f.cpath
        f.page()
        f.turn("new", "middle")
        f.turn("last", "latest")
        ref = f.pull("--turns", "1", actor=f.a)["earlier_ref"]
        f.page()
        f.turn("later", "last")
        self.assertEqual(questions(f.cli("expand", ref, actor=f.a)), ["old", "new"])
        self.assertEqual(questions(f.pull(actor=f.a)), ["later"])
        f.page(truncate=1)
        self.assertEqual(questions(f.cli("expand", ref, actor=f.a)), ["old", "new"])
        original.write_bytes(original.read_bytes().replace(b"must survive", b"was replaced"))
        with self.assertRaises(ValueError):
            f.cli("expand", ref, actor=f.a)

    def test_explicit_backfill_ten_across_pages_then_consume_once_both_directions(self):
        f = self.f
        for i in range(13):
            if i == 9:
                f.page()
            self.ag(f"a{i}")
            f.turn(f"c{i}", "reply")
        for binding in self.bind("--backfill", "10"):
            self.assertNotIn("auto", binding)
            self.assertTrue(binding["binding_history"])
            self.assertFalse(binding["independent_history"])
            self.assertEqual(binding["backfilled"], 10)
        out = self.incoming()
        self.assertEqual(questions(out), [f"a{i}" for i in range(3, 13)])
        self.assertNotIn("divergence", out)
        self.assertEqual(f.pull()["status"], "empty")
        self.assert_empty_sync()
        ag = decoded(self.h.invoke(self.h.ag_input("[同步] 真的是这样吗"), "antigravity"))
        self.assertEqual(questions(ag), [f"c{i}" for i in range(3, 13)])
        self.assertNotIn("divergence", ag)
        f.ag("reply", "A done")
        self.assertEqual(questions(self.incoming()), ["[同步] 真的是这样吗"])
        self.assertEqual(self.incoming("[接续]")["status"], "empty")
        self.assertFalse((self.h.data / "index.sqlite3").exists())
        for text in ("A done", "真的是这样吗"):
            self.assertNotIn(text, self.state.read_text())

    def test_ordinary_messages_leave_new_work_for_explicit_sync(self):
        self.assertEqual(self.incoming("plain"), {})
        for item in self.bind("--backfill", "0"):
            self.assertEqual(item["backfilled"], 0)
            self.assertTrue(item["binding_history"])
        self.assert_empty_sync()
        self.ag("undelivered")
        before = self.state.read_bytes()
        for prompt in ("plain", "继续工作", "请解释 [同步]"):
            self.assertEqual(self.incoming(prompt), {})
        self.assertEqual(self.state.read_bytes(), before)
        result = self.incoming()
        self.assertEqual(questions(result), ["undelivered"])
        self.assert_empty_sync()

    def test_future_only_and_rebind_do_not_widen_or_repeat(self):
        f = self.f
        outcomes = self.bind("--future-only")
        for item in outcomes:
            self.assertNotIn("auto", item)
            self.assertFalse(item["binding_history"])
            self.assertEqual(item["backfilled"], 0)
        self.assert_empty_sync()
        self.ag("later")
        self.assertEqual(questions(f.pull()), ["later"])
        self.assert_empty_sync()
        before = self.state.read_bytes()
        for item in self.bind():
            self.assertTrue(item["unchanged"])
            self.assertFalse(item["binding_history"])
        self.assertEqual(self.state.read_bytes(), before)
        for flags in (("--future-only",), ("--restart", "--future-only", "--history")):
            with self.assertRaises(ValueError):
                f.cli("bind", *flags, actor=f.a)
        self.assertEqual(questions(f.cli("recover", "peer", actor=f.c)), ["later"])
        self.assertNotIn("old ag", str(f.cli("recover", "peer", actor=f.c)))

    def test_incompatible_bindings_are_never_upgraded_or_widened_silently(self):
        self.f.link()
        state = json.loads(self.state.read_bytes())
        for version in (1, 2, 4):
            self.state.write_text(json.dumps(state | {"version": version}))
            before = self.state.read_bytes()
            with self.assertRaises(ValueError):
                self.f.cli("bind", actor=self.f.c)
            self.assertFalse(self.incoming("[接续]"))
            self.assertEqual(before, self.state.read_bytes())

    def test_parallel_work_stays_directional_and_independent_turns_are_skipped(self):
        f = self.f
        self.bind("--future-only")
        self.ag("from A")
        before = self.state.read_bytes()
        self.assertEqual(self.incoming("【独立】 写个例子"), {})
        self.assertEqual(self.state.read_bytes(), before)
        f.turn("from C", "same file changed")
        reply = self.incoming()
        self.assertEqual(questions(reply), ["from A"])
        self.assertNotIn("divergence", reply)
        self.assertNotIn("same file changed", str(reply))
        reverse = f.pull(actor=f.a)
        self.assertEqual(questions(reverse), ["from C"])
        self.assertNotIn("divergence", reverse)
        f.turn("[独立] unrelated", "not handed off")
        self.assertEqual(f.pull(actor=f.a)["status"], "empty")
        f.turn("still working", "not final", finish=False)
        self.ag("next from A")
        self.assertEqual(questions(decoded(self.h.invoke(self.h.cx_event("#tb")))), ["next from A"])
        self.assertEqual(f.pull(actor=f.a)["status"], "pending")

    def test_ignore_control_and_system_prompts_while_preserving_real_work(self):
        f, h = self.f, self.h
        self.bind("--future-only")
        for i in ("[同步]", "【同步】", "[接续]", "【接续】"):
            self.ag(i, "sync receipt")
        for i in ("[同步] 最近3轮", "[独立] A", "[恢复] 本端"):
            self.ag(i, "ignored")
        f.ag("question", "injected", source="SYSTEM_SDK")
        self.assert_empty_sync()
        self.ag("[接续] 完成工作", "result")
        self.assertEqual(questions(self.incoming()), ["[接续] 完成工作"])
        f.turn("new message", "valid")
        event = h.ag_input("[同步]")
        for diff in (dict(invocationNum=1), dict(invocationNum=True), dict(rootConversationId="child"),
                     dict(transcriptPath=str(f.cpath)), dict(lastUserInput="[同步] wrong")):
            self.assertEqual(h.invoke(event | diff, "antigravity"), {})
        self.assertIn("new message", str(h.invoke(event, "antigravity")))
        self.assertEqual(h.invoke(event, "antigravity"), {})

    def test_sync_sees_db_only_commit_and_rotating_page(self):
        f, h = self.f, self.h
        self.bind("--future-only")
        self.ag("delayed")
        test_bridge.sql(f.adb, "UPDATE conversation_summaries SET step_count=?", (f.step-1,))
        pending = self.incoming()
        self.assertEqual(pending["status"], "pending")
        self.assertTrue(pending["pending"])
        self.assertNotIn("delayed", str(pending))
        test_bridge.sql(f.adb, "UPDATE conversation_summaries SET step_count=?", (f.step,))
        self.assertEqual(questions(self.incoming()), ["delayed"])
        self.assertFalse(h.invoke(h.ag_input("nothing"), "antigravity"))
        f.ag("reply", "next")
        f.page()
        f.turn("after page turn", "new")
        evt = h.ag_input("[同步] check")
        self.assertIn("after page turn", str(h.invoke(evt, "antigravity")))
        event = h.cx_event("[同步] current") | dict(session_id=f.cpath.stem[-36:], transcript_path=str(f.cpath))
        self.assertIn("nothing", str(h.invoke(event)))

    def test_stdout_failure_and_race_do_not_consume_or_duplicate(self):
        self.bind("--future-only")
        self.ag("exactly once")
        event = self.h.cx_event("[同步]")
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as pipe:
            self.h.invoke(event, stdout=pipe)
        with ThreadPoolExecutor(4) as pool:
            outputs = list(pool.map(self.h.invoke, [event]*4))
        self.assertEqual(sum("exactly once" in str(o) for o in outputs), 1)
        self.h.finish(event, next(filter(bool, outputs)))
        self.assertEqual(self.f.pull()["status"], "empty")
        self.ag("later result")
        self.assertFalse(self.h.invoke(event))
        self.assertEqual(questions(self.incoming()), ["later result"])

    def earlier(self, out):
        return self.f.cli("expand", out["earlier_ref"], actor=self.f.c)

    def test_chained_older_refs_are_read_only_and_do_not_drift(self):
        f = self.f
        self.bind("--future-only")
        for i in range(43):
            self.ag(f"change {i}", str(i))
        first = self.incoming()
        self.assertEqual(questions(first), [f"change {i}" for i in range(33, 43)])
        self.assertEqual(first["omitted_earlier"], 33)
        self.assert_empty_sync()
        self.ag("current")
        self.assertEqual(questions(self.incoming()), ["current"])
        before = self.state.read_bytes()
        seen, page = [], first
        for number in (23, 13, 3, 0):
            page = self.earlier(page)
            self.assertEqual(page.get("omitted_earlier", 0), number)
            seen = questions(page) + seen
        self.assertEqual(seen, [f"change {i}" for i in range(33)])
        self.assertNotIn("earlier_ref", page)
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(f.pull()["status"], "empty")
        self.assertNotIn("change 4", self.state.read_text())

    def test_sparse_omissions_keep_a_constant_prompt_and_never_block_new_work(self):
        self.bind("--future-only")
        for i in range(75):
            self.ag(f"older {i}")
            self.ag(f"recent {i}")
            result = self.f.pull("--turns", "1")
            self.assertEqual(result["omitted_earlier"], 1)
            if not i:
                first, size = result, self.state.stat().st_size
                reminder = self.incoming()
        self.assertEqual(self.incoming(), reminder)
        # Exact references with digests for 75 holes. No question text in the cursor.
        self.assertLess(self.state.stat().st_size, size+4200)
        self.assertNotIn("older 74", self.state.read_text())
        self.assertEqual(questions(self.earlier(first)), ["older 0"])
        self.assertEqual(questions(self.earlier(result)), ["older 74"])
        self.ag("latest")
        self.assertEqual(questions(self.incoming()), ["latest"])
        seen = []
        while True:
            page = self.f.pull("--fill")
            seen = questions(page) + seen
            if not page.get("gap_hint"):
                break
            self.assertLess(len(seen), 75)
        self.assertEqual(seen, [f"older {i}" for i in range(75)])
        self.assert_empty_sync()

    def test_multiple_ranges_revalidate_source_recipient_digest_and_binding(self):
        f = self.f
        self.bind("--future-only")
        pages = []
        for n in ("one", "two"):
            for i in range(13):
                self.ag(f"{n} record {i}")
            pages.append(self.incoming())
        first, second = pages
        self.assertEqual(questions(self.earlier(second)), [f"two record {i}" for i in range(3)])
        before = self.state.read_bytes()
        ref = first["earlier_ref"]
        for bad, who in ((ref, f.a), (ref+"0", f.c), (ref[:-1]+("a" if ref[-1]!="a" else "b"), f.c)):
            with self.assertRaises(ValueError):
                f.cli("expand", bad, actor=who)
        f.apath.write_bytes(f.apath.read_bytes().replace(b"one record 1", b"bad record 1"))
        with self.assertRaises(ValueError):
            self.earlier(first)
        self.assertEqual(self.state.read_bytes(), before)
        f.cli("bind", "--restart", actor=f.c)
        with self.assertRaises(ValueError):
            self.earlier(second)

    def test_oversize_escaped_output_preserves_refs_and_older_rounds(self):
        f, h = self.f, self.h
        self.bind("--future-only")
        self.ag("older", "keep this" * 4000)
        self.ag("latest", "<\x60>"*9000)
        text = h.chat("[同步]")["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(text.encode()), 16384)
        out = json.loads(text.split("\n", 1)[1])
        self.assertEqual(questions(out), ["latest"])
        self.assertEqual(out["omitted_earlier"], 1)
        ref = out["turns"][0]["answers"][0]["expand_ref"]
        self.assertTrue(f.cli("expand", ref, actor=f.c)["text"].startswith("<\x60>"))
        self.assertIn("keep this", str(self.earlier(out)))
        self.ag("one daily", "<\x60>"*1800)
        text = h.chat("[同步]")["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(text.encode()), 16384)
        self.assertIn("expand_ref", text)
        self.assert_empty_sync()

    def test_explicit_recovery_pages_scope_validation_and_compact(self):
        f = self.f
        for i in range(31):
            self.ag(f"a{i}", "body"*8000 if i == 3 else "reply")
            f.turn(f"c{i}", "answer")
            if i == 8:
                f.cx("compacted", message="never read as a summary")
        self.bind("--backfill", "0")
        before = self.state.read_bytes()
        out = f.cli("recover", "peer", "--turns", "20", actor=f.c)
        self.assertEqual(questions(out), [f"a{i}" for i in range(11, 31)])
        self.assertEqual(out["next_offset"], 20)
        second = f.cli("recover", "peer", "--offset", "20", "--turns", "10", actor=f.c)
        self.assertEqual(questions(second), [f"a{i}" for i in range(1, 11)])
        ref = second["turns"][2]["answers"][0]["expand_ref"]
        self.assertIn("body", f.cli("expand", ref, actor=f.c)["text"])
        prior = f.cli("recover", "local", "--before-compact", actor=f.c)
        self.assertEqual(questions(prior), [f"c{i}" for i in range(4, 9)])
        self.assertNotIn("summary", str(prior))
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(len(self.incoming("#tb 最近20轮")["turns"]), 20)
        self.assertEqual(self.incoming("#tb 最近21轮")["status"], "invalid")
        self.assert_empty_sync()
        self.assertFalse(json.loads(self.state.read_bytes())["read"])
        f.cli("bind", "--no-history", actor=f.a)
        with self.assertRaises(ValueError):
            f.cli("expand", ref, actor=f.c)
        self.assertEqual(f.cli("recover", "peer", actor=f.c)["turns"], [])

    def test_asynchronous_splits_preserve_each_answer_and_fresh_continuation(self):
        f = self.f
        self.bind("--future-only")
        f.ag("question", "multi")
        for i in range(35):
            f.ag("reply", str(i))
        result = f.pull("--turns", "2")
        newest = [m["text"] for t in result["turns"] for m in t["answers"]]
        f.ag("reply", "later")
        previous = self.earlier(result)
        older = [m["text"] for t in previous["turns"] for m in t["answers"]]
        self.assertEqual(older + newest, list(map(str, range(35))))
        new = self.incoming()
        self.assertTrue(new["turns"][0]["continuation"])
        self.assertEqual(new["turns"][0]["answers"][0]["text"], "later")

    def test_long_interleaving_preserves_every_completion_exactly_once(self):
        f = self.f
        self.bind("--future-only")
        delivered = {"codex": [], "antigravity": []}
        def pull(key, actor, *args):
            batch = f.pull(*args, actor=actor)
            while True:
                seen = [item["text"] for t in batch["turns"] for item in t["answers"]]
                self.assertFalse(set(seen).intersection(delivered[key]))
                delivered[key].extend(seen)
                if "earlier_ref" not in batch:
                    return
                batch = f.cli("expand", batch["earlier_ref"], actor=actor)
        for n in range(113):
            self.ag(f"A{n}", f"reply-A{n}")
            f.turn(f"C{n}", f"reply-C{n}")
            if n % 17 == 6:
                f.page()
            if n % 19 == 8:
                f.cx("compacted", message="summary")
            if n % 11 == 0:
                pull("antigravity", f.c, "--turns", "4")
            if n % 15 == 0:
                pull("codex", f.a)
        for key, actor, prefix in (("codex", f.a, "C"), ("antigravity", f.c, "A")):
            pull(key, actor)
            self.assertCountEqual(delivered[key], [f"reply-{prefix}{i}" for i in range(113)])
            self.assertEqual(f.pull(actor=actor)["status"], "empty")
        self.assertLess(self.state.stat().st_size, 8192)

    def test_compaction_handoff_and_recovery_cooperate(self):
        f, h = self.f, self.h
        self.bind("--future-only")
        self.ag("large", "B"*16500)
        out = self.incoming()
        self.assertIn("expand_ref", out["turns"][0]["answers"][0])
        self.ag("new work", "do not persist this")
        evt = dict(hook_event_name="SessionStart", session_id=f.sid, transcript_path=str(f.cpath), source="compact")
        self.assertEqual(h.invoke(evt, "codex-compact", extra_env={"AI_BRIDGE_MEMORY_PUSH": "1"}), {})
        self.assertIn("new work", str(self.incoming("#tb 最近5轮")))
        out = self.incoming()
        self.assertEqual(questions(out), ["new work"])
        self.assertFalse((f.home / ".ai-shared/memory").exists())

    def test_sealed_plan_delivers_once_while_following_tool_is_pending(self):
        f = self.f
        self.bind("--future-only")
        self.ag("finished", "one")
        self.ag("working", "plan")
        f.ag("reply", tool_calls=[dict(name="run_command")])
        first = self.incoming()
        self.assertEqual(questions(first), ["finished", "working"])
        self.assertTrue(first["pending"])
        self.assertTrue(f.pull()["pending"])
        self.assertEqual(first["turns"][-1]["answers"], [{"text":"plan"}])
        self.assertTrue(first["turns"][-1]["progress"])
        self.assertNotIn("progress", first["turns"][0])
        pending = self.incoming()
        self.assertEqual(pending["status"], "pending")
        self.assertNotIn("turns", pending)
        f.ag("reply", "done")
        final = self.incoming()
        self.assertEqual(questions(final), ["working"])
        self.assertTrue(final["turns"][0]["continuation"])
        self.assertNotIn("progress", final["turns"][0])
        self.assertEqual(final["turns"][0]["answers"], [{"text":"done"}])
        self.assert_empty_sync()

    def test_history_regrant_does_not_resurrect_search_handles(self):
        f = self.f
        self.bind()
        self.ag("lookup", "needle" + "Y"*9600)
        ref = f.cli("search", "needle", "--peer", actor=f.c)["results"][0]["expand_ref"]
        f.cli("bind", "--no-history", actor=f.a)
        f.cli("bind", "--history", actor=f.a)
        with self.assertRaises(ValueError):
            f.cli("expand", ref, actor=f.c)
        self.assertNotEqual(ref, f.cli("search", "needle", "--peer", actor=f.c)["results"][0]["expand_ref"])

    def test_user_with_long_question_and_short_answer_keeps_both_in_budget(self):
        f = self.f
        self.bind("--future-only")
        self.ag("多"*2300, "yes")
        out = f.pull()
        self.assertEqual(questions(out), ["多"*2300])
        self.assertEqual(out["turns"][0]["answers"], [{"text": "yes"}])
