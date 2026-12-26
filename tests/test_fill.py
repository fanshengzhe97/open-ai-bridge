"""Skipped batches, clipped middles and suffixes persist independently of new work."""
import json
import os
import re
import subprocess
from unittest import TestCase
from unittest.mock import patch

from ai_bridge import binding, cli, commands, index, store
from tests import test_bridge, test_handoff
from tests.test_automatic import decoded, questions


class FillTests(TestCase):
    def setUp(self):
        self.h = test_handoff.HandoffTests()
        self.addCleanup(self.h.doCleanups)
        self.h.setUp()
        self.f = f = self.h.f
        for who in (f.a, f.c):
            f.cli("bind", "--future-only", actor=who)

    def add(self, start, stop, source="antigravity", answer="answer"):
        for i in range(start, stop+1):
            if source == "codex":
                self.f.turn(f"Q{i}", answer)
            else:
                self.f.ag("question", f"Q{i}")
                self.f.ag("reply", answer)

    def send(self, prompt, client="codex"):
        raw = self.h.chat(prompt, client)
        if client == "antigravity":
            text = raw["injectSteps"][0]["userMessage"]
        else:
            text = raw["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(text.encode()), 8192 if "补读" in prompt else 16384)
        return decoded(raw), text

    def cursor(self, name="antigravity"):
        return self.h.resolved()["read"][name]

    def pages(self, flag, **kwargs):
        rows = []
        n, total = 1, None
        while True:
            page = self.f.pull("--fill", flag, **kwargs)
            self.assertTrue(page["read_only"])
            self.assertLessEqual(len(store.json_line(page).encode())+1, binding.PAGE_BYTES)
            self.assertEqual(page.get("page", 1), n)
            if total is None:
                total = page.get("pages", 1)
            self.assertEqual(page.get("pages", 1), total)
            self.assertLessEqual(n, total)
            self.assertEqual(page["complete"], n == total)
            if "page" in page:
                self.assertEqual((page["page_end"], page["parts"]), (n, len(page["turns"])))
            rows.extend(page["turns"])
            if page["complete"]:
                self.assertNotIn("next_range", page)
                return rows
            flag = "--all=" + page["next_range"]
            n += 1

    def test_small_premium_completes_all_batches_once_in_both_clients(self):
        for client, source in (("codex", "antigravity"), ("antigravity", "codex")):
            with self.subTest(client=client):
                answer = "中文" * 450
                self.add(1, 3, source, answer)
                raw = self.h.chat("【同步】", client)
                text = (raw["hookSpecificOutput"]["additionalContext"] if client == "codex"
                        else raw["injectSteps"][0]["userMessage"])
                self.assertGreater(len(text.encode()), 8192)
                self.assertLessEqual(len(text.encode()), 8192 + 1536)
                self.assertNotIn("systemMessage", raw)
                self.assertNotIn("节选", text)
                result = decoded(raw)
                self.assertEqual(questions(result), ["Q1", "Q2", "Q3"])
                self.assertEqual([r["answers"][0]["text"] for r in result["turns"]], [answer]*3)
                self.assertNotIn("gap", self.cursor(source))
                self.assertEqual(decoded(self.h.chat("#tb", client))["status"], "empty")

    def test_partial_previews_keep_references_without_announcing_batch_counts(self):
        # The entire delta could fit the next tier, but not at the permitted
        # extra cost. Do not pay for a larger fragment or expose text in a UI notice.
        for client, source in (("codex", "antigravity"), ("antigravity", "codex")):
            with self.subTest(client=client):
                self.add(1, 3, source, "敏感样例" + "x"*3560)
                raw = self.h.chat("【同步】", client)
                self.assertNotIn("systemMessage", raw)
                if client == "codex":
                    self.assertEqual(set(raw), {"hookSpecificOutput"})
                    text = raw["hookSpecificOutput"]["additionalContext"]
                else:
                    text = raw["injectSteps"][0]["userMessage"]
                    self.assertNotIn("批", text.splitlines()[0])
                self.assertNotIn("首句", text)
                self.assertLessEqual(len(text.encode()), 8192)
                info = decoded(raw)
                rows = info["turns"]
                self.assertEqual(questions(info)[-2:], ["Q2", "Q3"])
                if len(rows) == 2:
                    self.assertEqual(int(info["omitted_earlier"]), 1)
                    self.assertTrue(info["earlier_ref"])
                else:
                    self.assertIn("expand_ref", text)
                self.assertIn("敏感样例", text)
                self.assertIn("gap", self.cursor(source))
                nxt = self.h.chat("#tb", client)
                self.assertNotIn("systemMessage", nxt)
                self.assertEqual(decoded(nxt)["status"], "empty")
                self.assertIn("gap", self.cursor(source))

    def test_codex_does_not_post_a_banner_for_two_skips_and_one_excerpt(self):
        answer = "abc" * 1500
        self.add(1, 4, answer=answer)
        raw = self.h.chat("【同步】")
        self.assertEqual(set(raw), {"hookSpecificOutput"})
        self.assertEqual(set(raw["hookSpecificOutput"]), {"hookEventName", "additionalContext"})
        text = raw["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("首句", text)
        self.assertNotIn("前2批未展开", text)
        self.assertIn("默认不汇报批次", text.splitlines()[0])
        body = decoded(raw)
        self.assertEqual(body["omitted_earlier"], 2)
        self.assertTrue(body["earlier_ref"])
        self.assertEqual(questions(body), ["Q3", "Q4"])
        part = body["turns"][0]["answers"][0]
        self.assertIn("expand_ref", part)
        self.assertEqual(body["turns"][1]["answers"][0]["text"], answer)
        saved = self.cursor()
        pages = self.pages("--all")
        self.assertEqual(self.cursor(), saved)
        pieces = {}
        for row in pages:
            for ref, piece in zip(row["refs"][1:], row["answers"], strict=True):
                pieces[ref] = pieces.get(ref, "") + piece["text"]
        self.assertEqual(len(pieces), 3)
        self.assertEqual(part["text"] + pieces.pop(body["turns"][0]["refs"][1]) + part.get("tail", ""), answer)
        self.assertEqual(list(pieces.values()), [answer, answer])

    def test_cli_reports_range_and_read_only_fill_keeps_cursor(self):
        self.add(1, 4, answer="Z"*7000)
        out = self.f.pull()
        self.assertEqual(out["coverage"], "前2批未展开，第3批节选，第4批完整")
        before = self.cursor()
        self.pages("--all")
        self.assertEqual(self.cursor(), before)

    def test_long_stream_allows_page_numbers_over_256(self):
        def read(n):
            row = dict(request=dict(text="q"), answers=[dict(text="x" * 10240)], refs=["q", "a"])
            return binding._bulk_page("codex", (dict(row, at=i) for i in range(258)), "t", n)
        self.assertEqual(read(256)["next_range"], "t.257")
        self.assertEqual(read(257)["turns"][0]["at"], 256)
        self.assertTrue(read(258)["complete"])
        with self.assertRaises(ValueError):
            read(259)

    def test_explicit_all_only_and_independent_cursors(self):
        for command in ("#tb 补读全部", "【同步】补读全部", "[同步] 补读 全部。"):
            self.assertEqual(commands.parse(command), commands.Command("fill", "all"))
        self.assertFalse(commands.parse("#tb 补读全部，核对结论").pure)
        self.assertEqual(commands.parse("#tb 一次补齐，修复文档").action, "sync")
        self.assertEqual(commands.parse("#tb 补读全部项目"), commands.Command("sync", pure=False))
        for flags in (("--all",), ("--fill", "--all="), ("--fill", "--turns", "2", "--all")):
            with self.assertRaises(ValueError):
                self.f.pull(*flags)
        self.add(1, 24)
        self.send("#tb")
        saved = self.cursor()
        saved.pop("gap")
        self.add(25, 25)
        self.assertEqual(self.f.pull("--fill", "--all", actor=self.f.a)["status"], "no_gap")
        page, _ = self.send("【同步】补读全部")
        self.assertEqual(questions(page), [f"Q{i}" for i in range(1, 15)])
        self.assertEqual(self.cursor(), saved)
        self.assertEqual(self.f.pull("--fill", "--all")["status"], "no_gap")
        self.assertEqual(questions(self.f.pull()), ["Q25"])

    def test_large_all_is_read_only_pinned_and_reassembles_clipped_middle(self):
        self.add(1, 13)
        long = "始" + "段落\u2028下一行" * 1700 + "末"
        self.add(14, 14, answer=long)
        first, _ = self.send("#tb")
        item = first["turns"][0]["answers"][0]
        before = self.cursor()
        self.add(15, 15)
        preflight, text = self.send("#tb 补读全部")
        self.assertEqual(preflight["status"], "bulk")
        self.assertEqual(preflight["from"], "antigravity")
        self.assertIn("技能的本地入口", text)
        self.assertNotIn("段落", text)
        self.assertEqual(before, self.cursor())
        tag = re.search(r"--all=[a-f0-9]{24}", text)[0]
        state = self.h.state.read_bytes()
        page = self.f.pull("--fill", tag)
        self.assertEqual(page, self.f.pull("--fill", "--all"))
        self.assertFalse(page["complete"])
        rows = self.pages(tag)
        self.assertEqual([t["request"]["text"] for t in rows if not t.get("fragment")], [f"Q{i}" for i in range(1, 14)])
        pieces = [t["answers"][0] for t in rows if t.get("fragment") and t["answers"]]
        middle = ""
        for part in pieces:
            self.assertEqual(part["offset"], len(middle))
            middle += part["text"]
        self.assertEqual(item["text"] + middle + item["tail"], long)
        for suffix in (".", ".0", ".00", ".1000", ".1.0", ".+1", ".1x"):
            with self.assertRaisesRegex(ValueError, "页码无效"):
                self.f.pull("--fill", tag+suffix)
        self.assertEqual(state, self.h.state.read_bytes())
        self.add(16, 26)
        self.f.pull()
        saved = self.cursor()
        with self.assertRaisesRegex(ValueError, "范围已变化"):
            self.f.pull("--fill", tag)
        with self.assertRaisesRegex(ValueError, "范围已变化"):
            self.f.pull("--fill", "--all="+page["next_range"])
        self.assertEqual(saved, self.cursor())
        self.assertNotIn("Q26", str(self.f.pull("--fill", "--all")))

    def test_reverse_all_fallback_is_visible_and_failure_cannot_advance(self):
        f = self.f
        self.add(1, 13, "codex", answer="正文"*1200)
        self.send("#tb", "antigravity")
        saved = self.cursor("codex")
        _, text = self.send("【同步】补读全部", "antigravity")
        self.assertIn("Codex", text.splitlines()[0])
        flag = re.search(r"--all=[a-f0-9]{24}", text)[0]
        self.assertEqual(saved, self.cursor("codex"))
        result = f.pull("--fill", flag, actor=f.a)
        self.assertTrue(result["read_only"] and not result["complete"])
        self.assertTrue(self.pages(flag, actor=f.a))
        self.assertEqual(result["source"], "codex")
        self.assertEqual(saved, self.cursor("codex"))
        f.cpath.write_bytes(f.cpath.read_bytes().replace(b'"Q1"', b'"Z1"', 1))
        with self.assertRaises(ValueError):
            f.pull("--fill", flag, actor=f.a)
        self.assertEqual(saved, self.cursor("codex"))

    def test_all_over_256_kib_reassembles_only_missing_text_without_consuming_it(self):
        answers = [f"第{i}份" + "正文"*6200 + f"终{i}" for i in range(1, 9)]
        for i, answer in enumerate(answers, 1):
            self.add(i, i, answer=answer)
        preview = self.send("#tb")[0]["turns"][-1]["answers"][0]
        saved = self.cursor()
        info, wire = self.send("#tb 补读全部")
        self.assertEqual(info["status"], "bulk")
        flag = re.search(r"--all=[a-f0-9]{24}", wire)[0]
        self.add(9, 9)
        pieces = {}
        for row in self.pages(flag):
            for answer in row["answers"]:
                ref = row["refs"][1]
                self.assertEqual(answer["offset"], len(pieces.setdefault(ref, "")))
                pieces[ref] += answer["text"]
        received = list(pieces.values())
        received[-1] = preview["text"] + received[-1] + preview["tail"]
        self.assertEqual(received, answers)
        self.assertEqual(saved, self.cursor())
        self.assertTrue(self.f.pull("--fill")["turns"])
        self.assertEqual(questions(self.f.pull()), ["Q9"])

    def test_late_continuation_cannot_move_a_page_boundary(self):
        answer = "A" * 54000 + "更正" + "B" * 35000
        self.add(1, 1, answer=answer)
        visible = self.f.pull()["turns"][0]["answers"][0]
        first = self.f.pull("--fill", "--all")
        flag = "--all=" + first["next_range"]
        second = self.f.pull("--fill", flag)
        self.f.ag("reply", "new continuation")
        retry = self.f.pull("--fill", flag)
        self.assertEqual(second["turns"][0]["answers"], retry["turns"][0]["answers"])
        self.assertTrue(retry["turns"][0]["progress"])
        text = first["turns"][0]["answers"][0]["text"]
        while True:
            page = self.f.pull("--fill", flag)
            part, = page["turns"][0]["answers"]
            self.assertEqual(part["offset"], len(text))
            text += part["text"]
            if page["complete"]:
                break
            flag = "--all=" + page["next_range"]
        self.assertEqual(visible["text"] + text + visible["tail"], answer)
        self.assertEqual(self.f.pull()["turns"][0]["answers"], [{"text": "new continuation"}])

    def test_a_complete_new_delivery_keeps_an_unchanged_fill_selector(self):
        self.add(1, 15, answer="evidence" * 600)
        self.f.pull()
        token = "--all=" + self.f.pull("--fill", "--all")["next_range"]
        previous = self.f.pull("--fill", token)
        self.add(16, 16)
        self.assertEqual(questions(self.f.pull()), ["Q16"])
        self.assertEqual(self.f.pull("--fill", token), previous)
        self.f.pull("--fill", "--turns", "1")
        with self.assertRaisesRegex(ValueError, "范围已变化"):
            self.f.pull("--fill", token)

    def test_desktop_fallback_command_uses_the_same_private_range_on_both_sides(self):
        f = self.f
        help_text = subprocess.check_output([test_bridge.BIN, "resume", "--help"], cwd=f.work,
                                            env=dict(HOME=str(f.home), PATH="/usr/bin:/bin"), timeout=10)
        self.assertIn(f"每页最多{binding.PAGE_BYTES // 1024}KiB", "".join(help_text.decode().split()))
        for source, target, identity in (("antigravity", "codex", {"CODEX_THREAD_ID": f.sid}),
                                         ("codex", "antigravity", {"ANTIGRAVITY_CONVERSATION_ID": f.aid})):
            self.add(1, 8, source, answer="一\u2028二\u2029三"*700)
            self.send("#tb", target)
            _, text = self.send("【同步】补读全部", target)
            args = re.search(r"resume --fill --all=[0-9a-f]{24}", text)[0].split()
            before = self.h.state.read_bytes()
            n = 0
            while n < 64:
                data = subprocess.check_output([test_bridge.BIN, *args], cwd=f.work, timeout=10,
                                               env=dict(identity, HOME=str(f.home), PATH="/usr/bin:/bin"))
                self.assertLessEqual(len(data), 12 * 1024)
                self.assertEqual(len(data.decode().splitlines()), 1)
                payload = json.loads(data)
                n += 1
                self.assertEqual(payload["page"], n)
                self.assertEqual(payload["source"], source)
                self.assertTrue(payload["read_only"] and payload["turns"])
                if payload["complete"]:
                    self.assertTrue(data.endswith(b'"complete":true}\n'))
                    break
                self.assertTrue(data.endswith(b'"complete":false}\n'))
                args[-1] = "--all=" + payload["next_range"]
            self.assertEqual(payload["pages"], n)
            self.assertTrue(payload["complete"] and n > 1)
            with patch.object(binding, "PAGE_BYTES", len(data) - 1), self.assertRaises(ValueError):
                cli._emit(payload)
            self.assertEqual(len(store.json_line(payload).encode()) + 1, len(data))
            self.assertEqual(before, self.h.state.read_bytes())

    def test_all_crosses_256_without_changing_a_range_on_replay(self):
        self.add(1, 267)
        self.f.pull()
        saved = self.cursor()
        first = self.f.pull("--fill", "--all")
        self.assertEqual(first["status"], "ok")
        self.assertEqual(questions(dict(turns=self.pages("--all"))), [f"Q{i}" for i in range(1, 258)])
        self.assertEqual(first, self.f.pull("--fill", "--all"))
        self.assertEqual(saved, self.cursor())
        self.f.pull("--fill", "--turns", "1")
        with self.assertRaisesRegex(ValueError, "范围已变化"):
            self.f.pull("--fill", "--all="+first["next_range"])
        self.assertEqual(len(self.pages("--all")), 256)

    def test_a_thousand_outstanding_batches_across_disjoint_deliveries(self):
        # Independent ledger of the authored messages. The ten full rows
        # after each burst are already delivered and must never reappear.
        for source, recipient in (("codex", self.f.a), ("antigravity", self.f.c)):
            ledger = []
            for i, count in enumerate((100, 256, 500, 1000)):
                answer = f"已核对第{count}组 🌱"
                first, last = len(ledger) + 10*i + 1, count + 10*i
                self.add(first, last, source, answer)
                ledger.extend((f"Q{n}", answer) for n in range(first, last+1))
                self.add(last+1, last+10, source, "already delivered")
                latest = self.f.pull(actor=recipient)
                self.assertEqual(questions(latest), [f"Q{n}" for n in range(last+1, last+11)])
                self.assertEqual(latest["omitted_earlier"], last-first+1)
                before = self.h.state.read_bytes()
                rows = self.pages("--all", actor=recipient)
                got = [(row["request"]["text"], row["answers"][0]["text"]) for row in rows]
                self.assertEqual(got, ledger)
                self.assertEqual(before, self.h.state.read_bytes())
            self.add(1041, 1041, source, "new work")
            self.assertEqual(questions(self.f.pull("--fill", "--turns", "5", actor=recipient)),
                             [f"Q{n}" for n in range(1026, 1031)])
            self.assertEqual(questions(self.f.pull(actor=recipient)), ["Q1041"])

    def test_paged_question_and_multiple_answers_keep_source_and_unicode(self):
        messages = ["引号\"\n😃\\"*3400, "换行\u2029"*3900, "结论"*6100]
        row = dict(at="now", progress=True, refs=["q", "a", "b"], request=dict(text=messages[0]),
                   answers=[dict(text=s) for s in messages[1:]])
        parts = {k: "" for k in row["refs"]}
        for n in range(1, 64):
            result = binding._bulk_page("codex", [row], "test", n)
            self.assertLessEqual(len(store.json_line(result).encode())+1, 12288)
            self.assertEqual((result["page_end"], result["parts"]), (n, len(result["turns"])))
            for unit in result["turns"]:
                self.assertTrue(unit["fragment"] and unit["progress"])
                for ref, part in zip(unit["refs"], [unit["request"], *unit["answers"]], strict=True):
                    if part["text"]:
                        self.assertEqual(part["offset"], len(parts[ref]))
                        parts[ref] += part["text"]
            if result["complete"]:
                break
        self.assertEqual(list(parts.values()), messages)

    def test_failed_all_output_preserves_the_small_range(self):
        self.add(1, 14)
        self.f.pull()
        saved = self.h.state.read_bytes()
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as pipe:
            self.h.invoke(self.h.cx_event("#tb 补读全部"), stdout=pipe)
        self.assertEqual(saved, self.h.state.read_bytes())
        self.assertEqual(questions(self.f.pull("--fill", "--all")), ["Q1", "Q2", "Q3", "Q4"])
        self.assertNotIn("gap", self.cursor())

    def test_oldest_survives_two_new_syncs_and_fill_leaves_future_work_unread(self):
        f = self.f
        for start, stop in ((1, 25), (26, 28), (29, 53)):
            self.add(start, stop)
            result, text = self.send("#tb")
            self.assertEqual(questions(result), [f"Q{i}" for i in range(max(start, stop-9), stop+1)])
            self.assertEqual("#tb 补读" in text, start != 26)
            if start == 26:
                self.assertIn("历史节选", text)
                self.assertNotIn("gap_preview", result)
                self.assertNotIn("Q1", text)
            else:
                self.assertEqual(result["outline"], [[i+1, f"Q{start+i}"] for i in range(15)])
        saved = self.cursor()
        self.assertEqual(len(saved.pop("gap")["spans"]), 2)
        self.assertNotIn("Q1", self.h.state.read_text())
        self.add(54, 54)
        for numbers in (range(34, 44), [*range(11,16), *range(29,34)], range(1,11)):
            page, text = self.send("#tb 补读")
            self.assertEqual((page["mode"], page["from"]), ("fill", "antigravity"))
            self.assertEqual(questions(page), [f"Q{i}" for i in numbers])
            self.assertEqual("#tb 补读" in text, numbers[0] != 1)
        self.assertEqual(self.cursor(), saved)
        self.assertEqual(self.send("#tb 补读")[0]["status"], "no_gap")
        self.assertEqual(questions(self.send("#tb 重读")[0]), [f"Q{i}" for i in range(44,54)])
        new, text = self.send("#tb")
        self.assertEqual(questions(new), ["Q54"])
        self.assertNotIn("gap_hint", new)
        self.assertFalse((self.h.data/"index.sqlite3").exists())

    def test_antigravity_quoted_preview_origin_rewind_and_pure_commands(self):
        f = self.f
        self.add(1, 12, "codex")
        first, text = self.send("【同步】", "antigravity")
        self.assertEqual(first["from"], "codex")
        self.assertIn("省略提问节选 │ Q1", text)
        self.assertIn("省略提问节选 │ Q2", text)
        f.page()
        self.add(13, 13, "codex")
        new, text = self.send("#tb", "antigravity")
        self.assertEqual(questions(new), ["Q13"])
        self.assertNotIn("#tb 补读", text)
        self.assertIn("历史节选", text)
        self.assertNotIn("省略提问节选", text)
        fill, text = self.send("[同步] 补读", "antigravity")
        self.assertEqual((fill["from"], questions(fill)), ("codex", ["Q1", "Q2"]))
        self.assertEqual(f.pull()["status"], "empty")
        self.assertNotIn("gap", self.cursor("codex"))

    def test_budget_omission_uses_sanitized_request_samples_only(self):
        f = self.f
        for q in ("[独立] private", "[同步]", "first password=secret-value\nextra"):
            f.ag("question", q)
            f.ag("reply", "sync receipt" if q == "[同步]" else "omitted answer")
        self.add(2, 2, answer="长文"*5400)
        first, text = self.send("#tb")
        self.assertEqual(first["omitted_earlier"], 1)
        self.assertIn("[REDACTED]", str(first["gap_preview"]))
        for word in ("private", "secret-value", "omitted answer", "extra"):
            self.assertNotIn(word, text)
        self.assertIn("expand_ref", text)
        self.assertIn("历史", self.send("#tb")[0]["gap_hint"])
        fill = f.pull("--fill")
        self.assertIn("gap_hint", fill)
        self.assertNotIn("omitted answer", str(fill))
        fill = f.pull("--fill")
        self.assertIn("omitted answer", str(fill))
        self.assertNotIn("private", str(fill))
        self.assertNotIn("gap", self.cursor())

    def test_long_turns_show_more_topics_once_within_the_original_budget(self):
        for client, source in (("codex", "antigravity"), ("antigravity", "codex")):
            self.add(1, 7, source, "excluded details")
            self.add(8, 8, source, "分阶段记录🌐\n" * 1200)
            first, text = self.send("#tb", client)
            self.assertEqual(questions(first), ["Q8"])
            for n in (1, 3, 5, 7):
                self.assertIn("Q" + str(n), text)
            self.assertNotIn("excluded details", text)
            if client == "antigravity":
                self.assertGreater(text.count("分阶段记录🌐"), 300)
            else:
                self.assertEqual(first["outline"], [[i, f"Q{i}"] for i in range(1, 8)])
                self.assertLessEqual(len(json.dumps(first["outline"], ensure_ascii=False).encode()), 160)
            _, later = self.send("#tb", client)
            self.assertNotIn("Q3", later)
            self.assertIn("历史", later)

    def test_long_report_uses_compact_quoted_lines_and_exact_suffix(self):
        f = self.f
        body = "details\n" * 1700
        f.turn("lines", body + "END")
        _, text = self.send("#tb", "antigravity")
        self.assertIn("已截断", text)
        lines = [line for line in text.splitlines() if "details" in line]
        self.assertGreater(len(lines), 580)
        self.assertTrue(all(line.startswith(("│details", "答复 │ details", "答复结尾 │ details")) for line in lines))
        rest = f.pull("--fill", actor=f.a)["turns"][0]
        self.assertTrue(rest["suffix"])
        prefix = text.split("答复 │ ", 1)[1].split("\n中间省略", 1)[0].replace("\n│", "\n")
        tail = text.split("答复结尾 │ ", 1)[1].split("\n已截断", 1)[0].replace("\n│", "\n")
        self.assertTrue(rest["answers"][0]["middle"])
        self.assertEqual(prefix + rest["answers"][0]["text"] + tail, body + "END")
        self.assertEqual(f.pull("--fill", actor=f.a)["status"], "no_gap")

    def test_compaction_keeps_omission_topics_in_both_previews(self):
        from tests.test_lifecycle import CP
        f = self.f
        for client in ("codex", "antigravity"):
            self.send("#tb", client)
        f.cx("compacted", message="not for delivery")
        f.ag("CHECKPOINT", CP)
        for n in range(8):
            text = f"Topic-{n} " + "阶段结论"*5
            reply = "context" if n < 7 else "详情"*4000
            f.turn(text, reply)
            f.ag("question", text)
            f.ag("reply", reply)
        for client in ("codex", "antigravity"):
            _, rendered = self.send("#tb", client)
            self.assertNotIn("NEVER_SHARE", rendered)
            for i in (0, 2, 4, 6):
                self.assertIn(f"Topic-{i}", rendered)
            self.assertNotIn("context", rendered)
            self.assertIn("Topic-7", rendered)
            self.assertIn("expand_ref", rendered)
            self.assertNotIn("Topic-0", self.send("#tb", client)[1])

    def test_blank_paragraphs_save_space_but_all_text_remains_quoted(self):
        body = ("段落\n\n" * 550) + "查验结论\n    保留原文缩进\n\n\nEND"
        self.f.turn("report", body)
        _, text = self.send("#tb", "antigravity")
        self.assertNotIn("已截断", text)
        answer = text.split("答复 │ ", 1)[1].rsplit("\nstatus=", 1)[0]
        self.assertNotIn("\n│\n", answer)
        self.assertTrue(all(not line or line.startswith("│") for line in answer.split("\n")[1:]))
        self.assertEqual(answer.replace("\n│", "\n"), body)

    def test_fill_keeps_stage_label_when_final_already_fit(self):
        f = self.f
        f.ag("question", "long")
        f.ag("reply", "provisional " * 850)
        f.ag("reply", "final check")
        first, _ = self.send("#tb")
        row, = first["turns"]
        self.assertNotIn("progress", row)
        self.assertEqual(row["answers"][-1]["text"], "final check")
        self.assertNotIn("expand_ref", row["answers"][-1])
        extra, _ = self.send("#tb 补读")
        part, = extra["turns"]
        self.assertTrue(part["progress"])
        self.assertEqual(part["refs"], row["refs"][:2])
        self.assertEqual(part["answers"][0]["part"], 1)
        self.assertEqual(self.send("#tb 补读")[0]["status"], "no_gap")

    def test_multiple_omissions_skip_previously_delivered_text_without_an_index(self):
        f = self.f
        with patch.object(index, "sync", side_effect=AssertionError):
            for n in range(0, 40, 2):
                self.add(n, n+1)
                f.pull("--turns", "1")
            self.assertEqual(len(self.cursor()["gap"]["spans"]), 20)
            self.assertLess(len(json.dumps(self.cursor()["gap"])), 1200)
            pages = []
            while "gap" in self.cursor():
                pages = questions(f.pull("--fill")) + pages
                self.assertLess(len(pages), 41)
            self.assertEqual(pages, [f"Q{i}" for i in range(0, 40, 2)])

    def test_more_than_128_separate_gaps_never_swallow_delivered_rows(self):
        for i in range(1, 261, 2):
            self.add(i, i+1, "codex")
            self.f.pull("--turns", "1", actor=self.f.a)
        self.add(261, 261, "codex")
        rows = self.pages("--all", actor=self.f.a)
        self.assertEqual([t["request"]["text"] for t in rows], [f"Q{i}" for i in range(1, 261, 2)])
        self.assertEqual(questions(self.f.pull(actor=self.f.a)), ["Q261"])

    def test_old_combined_position_range_still_checks_original_digest(self):
        for i in range(1, 7, 2):
            self.add(i, i+1)
            self.f.pull("--turns", "1")
        state = json.loads(self.h.state.read_bytes())
        spans = state["read"]["antigravity"]["gap"]["spans"]
        spans[:2] = [[binding._span_bounds(spans[0])[0], binding._span_bounds(spans[1])[1]]]
        self.h.state.write_text(json.dumps(state))
        self.assertEqual(questions(self.f.pull("--fill", commit=False)), ["Q1", "Q2", "Q3", "Q5"])
        self.f.apath.write_bytes(self.f.apath.read_bytes().replace(b'"Q2"', b'"Z2"'))
        with self.assertRaisesRegex(ValueError, "补读范围已失效"):
            self.f.pull("--fill", "--all")

    def test_full_metadata_allows_preview_but_never_advances_or_merges(self):
        from scripts import handoff
        for source, client, actor in (("antigravity", "codex", self.f.c), ("codex", "antigravity", self.f.a)):
            self.add(1, 12, source)
            self.f.pull(actor=actor)
            before = self.cursor(source)
            self.add(13, 24, source)
            prompt = "【同步】"
            event = self.h.cx_event(prompt, log=True) if client == "codex" else self.h.ag_input(prompt)
            packets = []
            with patch.object(binding, "_GAP_BYTES", len(store.json_line(before["gap"]).encode()) + 2):
                handoff.deliver(client, event, prompt, packets.append)
                out = decoded(packets[0])
                self.assertEqual(out["status"], "held")
                self.assertIn("进度", str(packets))
                self.assertEqual(questions(out)[-1], "Q24")
                self.h.finish(event, packets[0], logged=True)
                self.assertEqual(self.cursor(source), before)
                self.assertTrue(self.f.pull(actor=actor)["read_only"])
                self.assertEqual(self.cursor(source), before)
                self.assertEqual(questions(self.f.pull("--fill", actor=actor)), ["Q1", "Q2"])
            self.assertEqual(questions(self.f.pull(actor=actor))[0], "Q15")
            self.assertEqual(questions(self.f.pull("--fill", actor=actor)), ["Q13", "Q14"])

    def test_refusal_and_stdout_failure_never_consume_or_swap_an_omission(self):
        f, h = self.f, self.h
        self.add(1, 12)
        delivery = f.pull()
        before = h.state.read_bytes()
        self.assertEqual(questions(f.pull("--fill", commit=False)), ["Q1","Q2"])
        self.assertEqual(questions(f.cli("expand", delivery["earlier_ref"], actor=f.c)), ["Q1","Q2"])
        self.assertEqual(f.pull("--fill", actor=f.a)["status"], "no_gap")
        with self.assertRaises(ValueError):
            f.pull("--dismiss-gap", "--turns", "3")
        reader, writer = os.pipe()
        os.close(reader)
        event = h.cx_event("#tb 补读")
        with os.fdopen(writer,"wb") as pipe:
            h.invoke(event, stdout=pipe)
        self.assertEqual(h.state.read_bytes(), before)
        f.apath.write_bytes(f.apath.read_bytes().replace(b"Q1\"",b"Z1\"",1))
        self.assertEqual(decoded(h.invoke(event))["status"], "expired")
        self.assertEqual(h.state.read_bytes(), before)
        self.add(13, 13)
        self.assertEqual(f.pull("--dismiss-gap")["status"], "dismissed")
        self.assertEqual(questions(f.pull()), ["Q13"])

    def test_async_continuation_keeps_attribution_and_new_message(self):
        f = self.f
        self.add(1, 1)
        f.pull()
        for i in range(11):
            f.ag("reply", f"continuation-{i}")
        f.pull("--turns","1")
        f.ag("reply","later")
        page = f.pull("--fill")
        self.assertTrue(page["turns"][0]["continuation"])
        self.assertEqual([a["text"] for a in page["turns"][0]["answers"]],
                         [f"continuation-{i}" for i in range(8)])
        self.assertEqual(f.pull()["turns"][0]["answers"], [{"text":"later"}])

    def test_parent_wait_then_late_report_survives_fill_without_child_steps(self):
        f = self.f
        f.ag("question", "请做评审")
        f.ag("reply", "正在等待评审")
        self.assertEqual(f.pull()["turns"][0]["answers"], [{"text": "正在等待评审"}])
        f.ag("reply", "private invocation", tool_calls=[{"name":"manage_subagents"}])
        f.ag("GENERIC", "private report", source="MODEL")
        waiting = f.pull()
        self.assertTrue(waiting["pending"])
        self.assertFalse(waiting["turns"])
        f.ag("CHECKPOINT")
        report = "主聊天结论" + "依据🌍"*1900 + "尾部修正"
        f.ag("reply", report)
        first, text = self.send("#tb")
        self.assertEqual(questions(first), ["请做评审"])
        self.assertTrue(first["turns"][0]["continuation"])
        self.assertIn("gap_hint", first)
        self.assertNotIn("private", text)
        f.ag("reply", "另外完成的核对")
        second, text = self.send("#tb 补读")
        piece = second["turns"][0]
        self.assertTrue(piece["suffix"])
        self.assertTrue(piece["continuation"])
        self.assertEqual(piece["request_hint"], "请做评审")
        part = first["turns"][0]["answers"][0]
        self.assertEqual(part["text"] + piece["answers"][0]["text"] + part["tail"], report)
        self.assertNotIn("private", text)
        self.assertNotIn("gap_hint", second)
        self.assertEqual(f.pull()["turns"][0]["answers"], [{"text":"另外完成的核对"}])

    def test_both_desktops_fill_a_long_reply_across_pages_and_keep_new_work(self):
        for client, other in (("codex","antigravity"), ("antigravity","codex")):
            with self.subTest(client=client):
                answer = "".join(f"结果{i}🌐" for i in range(2500)) + "最终修订"
                self.add(1, 1, other, answer)
                first, raw = self.send("#tb", client)
                self.assertIn("expand_ref", raw)
                self.assertIn("#tb 补读", raw)
                part = first["turns"][0]["answers"][0]
                self.assertTrue(part["tail"].endswith("最终修订"))
                self.assertEqual(part["omitted_middle_chars"], len(answer)-len(part["text"])-len(part["tail"]))
                delivered = part["text"]
                self.add(2, 2, other)
                before = self.cursor(other)
                bad, _ = self.send("#tb 补读0轮", client)
                self.assertEqual(bad["status"], "invalid")
                self.assertEqual(self.cursor(other), before)
                for _ in range(10):
                    page, raw = self.send("【同步】补读", client)
                    self.assertEqual(page["mode"], "fill")
                    suffix = page["turns"][0]
                    self.assertTrue(suffix["suffix"])
                    self.assertEqual(suffix["request_hint"], "Q1")
                    self.assertTrue(suffix["answers"][0]["middle"])
                    delivered += suffix["answers"][0]["text"]
                    self.assertTrue(answer.startswith(delivered))
                    if "#tb 补读" not in raw:
                        break
                self.assertEqual(delivered + part["tail"], answer)
                before.pop("gap")
                self.assertEqual(self.cursor(other), before)
                self.assertEqual(questions(self.send("#tb 重读", client)[0]), ["Q1"])
                self.assertEqual(questions(self.send("#tb", client)[0]), ["Q2"])

    def test_fill_handles_clipped_questions_and_multiple_replies_without_repetition(self):
        f = self.f
        request = "提问 " + "细节"*3200 + "末尾需求"
        answers = ["简短进度", "初步意见"*1920, "最后修正"*1132]
        f.ag("question", request)
        for answer in answers:
            f.ag("reply", answer)
        initial = f.pull()
        tails = [a.get("tail", "") for a in initial["turns"][0]["answers"]]
        delivered_q = ""
        delivered_a = [""] * len(answers)
        pages = 0
        page = initial
        while True:
            row, = page["turns"]
            delivered_q += row["request"]["text"]
            for i, piece in enumerate(row["answers"]):
                part = piece["part"] - 1 if pages else i
                delivered_a[part] += piece["text"]
                self.assertTrue(answers[part].startswith(delivered_a[part]))
            pages += 1
            self.assertLess(pages, 10)
            if "gap_hint" not in page:
                break
            page = f.pull("--fill")
        self.assertTrue(delivered_q == request)
        self.assertEqual([a+b for a,b in zip(delivered_a, tails)], answers)
        self.assertEqual(f.pull("--fill")["status"], "no_gap")

    def test_middle_reference_is_bounded_across_batch_pages_and_keeps_original_lookup(self):
        f = self.f
        body = "首先" + "".join(f"第{i}组🌱" for i in range(3500)) + "尾注"
        self.add(1, 1, answer=body)
        first, _ = self.send("#tb")
        item = first["turns"][0]["answers"][0]
        prefix, tail, ref = item["text"], item["tail"], item["expand_ref"]
        self.assertTrue(prefix.startswith("首先") and tail.endswith("尾注"))
        self.assertLessEqual(abs(len(prefix.encode()) - len(tail.encode())), 6)
        before = self.h.state.read_bytes()
        self.assertNotIn("尾注", before.decode())
        self.assertTrue(f.cli("expand", ref, actor=f.c)["text"].startswith("首先"))
        self.assertTrue(f.cli("expand", ref, "--tail", actor=f.c)["text"].endswith("尾注"))
        for invalid in (ref.split("-")[0] + "." + ref.split(".")[1], ref.replace("-", "-1", 1)):
            with self.assertRaises(ValueError):
                f.cli("expand", "--batch", invalid, actor=f.c)
        middle = ""
        while ref:
            batch = f.cli("expand", "--batch", ref, actor=f.c)
            page, = batch["parts"]
            self.assertTrue(page["middle"] and page["text"])
            middle += page["text"]
            ref = page.get("next_ref")
            self.assertEqual(bool(ref), bool(batch.get("partial_parts")))
            self.assertLessEqual(len(middle), item["omitted_middle_chars"])
        self.assertEqual(prefix + middle + tail, body)
        self.assertEqual(self.h.state.read_bytes(), before)
        f.cli("bind", "--restart", actor=f.a)
        with self.assertRaises(ValueError):
            f.cli("expand", "--batch", item["expand_ref"], actor=f.c)

    def test_multi_answer_middle_and_question_suffix_with_newer_work(self):
        f = self.f
        request = "开头" + "长问题🌍"*1250 + "要求"
        answers = ["案一🌐"*2100 + "更正甲", "完整短答", "案二🌍"*1380 + "更正乙"]
        f.ag("question", request)
        for a in answers:
            f.ag("reply", a)
        first, _ = self.send("#tb")
        row, = first["turns"]
        fragments = [part["text"] for part in row["answers"]]
        ends = [part.get("tail", "") for part in row["answers"]]
        self.assertTrue(ends[0].endswith("更正甲") and ends[2].endswith("更正乙"))
        self.assertFalse(ends[1])
        q = row["request"]["text"]
        self.assertTrue(request.startswith(q))
        self.assertNotIn("tail", row["request"])
        self.assertIn("stops", self.cursor()["gap"]["spans"][-1])
        self.add(2, 2, answer="fresh")
        self.assertEqual(questions(self.send("#tb")[0]), ["Q2"])
        for _ in range(12):
            result, _ = self.send("【同步】补读")
            more, = result["turns"]
            q += more["request"]["text"]
            for item in more["answers"]:
                self.assertTrue(item["middle"])
                self.assertNotIn("tail", item)
                fragments[item["part"]-1] += item["text"]
            if "gap_hint" not in result:
                break
        self.assertEqual(q, request)
        self.assertEqual([a+b for a, b in zip(fragments, ends)], answers)
        self.assertEqual(f.pull("--fill")["status"], "no_gap")
        self.assertEqual(f.pull()["status"], "empty")

    def test_invalid_middle_does_not_advance_and_suffix_only_span_still_fills(self):
        f = self.f
        self.add(1, 1, answer="旧"*5200)
        with test_bridge.prefix_preview():
            old = f.pull()["turns"][0]["answers"][0]
        self.assertNotIn("tail", old)
        self.add(2, 2, answer="新"*6200 + "END")
        newer, _ = self.send("#tb")
        item = newer["turns"][0]["answers"][0]
        state = self.h.state.read_bytes()
        broken = self.h.resolved()
        broken["read"]["antigravity"]["gap"]["spans"][-1]["stops"][1] = 10**6
        self.h.state.write_text(json.dumps(broken))
        altered = self.h.state.read_bytes()
        self.assertEqual(self.send("#tb 补读")[0]["status"], "expired")
        self.assertEqual(self.h.state.read_bytes(), altered)
        self.h.state.write_bytes(state)
        second, = f.pull("--fill", "--turns", "1")["turns"]
        self.assertEqual(item["text"] + second["answers"][0]["text"] + item["tail"], "新"*6200+"END")
        first, = f.pull("--fill")["turns"]
        self.assertEqual(old["text"] + first["answers"][0]["text"], "旧"*5200)
        self.assertEqual(f.pull("--fill")["status"], "no_gap")

    def test_failed_intermediate_answer_is_not_an_omission_or_a_rewrite(self):
        f = self.f
        self.add(1, 1)
        f.ag("question", "interrupted")
        f.ag("reply", "unfinished")
        f.ag("ERROR_MESSAGE")
        self.add(2, 13)
        batch = f.pull()
        expected = ["Q1", "Q2", "Q3"]
        self.assertEqual(questions(f.cli("expand", batch["earlier_ref"], actor=f.c)), expected)
        self.add(14, 14)
        f.pull()
        self.assertEqual(questions(f.pull("--fill")), expected)

    def test_later_failure_after_a_delivery_keeps_earlier_range(self):
        f = self.f
        self.add(1, 12)
        f.pull()
        f.ag("ERROR_MESSAGE")
        self.add(13, 13)
        self.assertEqual(questions(f.pull()), ["Q13"])
        self.assertEqual(questions(f.pull("--fill")), ["Q1","Q2"])

    def test_unrelated_failures_before_and_after_delivery_cannot_expire_a_gap(self):
        f = self.f
        self.add(1, 2)
        self.assertEqual(questions(f.pull("--turns", "1")), ["Q2"])
        f.ag("ERROR_MESSAGE")  # after Q2 was delivered
        self.add(3, 3)
        f.ag("ERROR_MESSAGE")  # before Q3 was delivered
        self.add(4, 5)
        self.assertEqual(questions(f.pull("--turns", "1")), ["Q5"])
        self.assertEqual(questions(f.pull("--fill")), ["Q1", "Q4"])
        self.assertEqual(f.pull("--fill")["status"], "no_gap")

    def test_previous_position_only_range_can_coexist_with_new_clips(self):
        f = self.f
        self.add(1, 12)
        first = f.pull()
        raw = json.loads(self.h.state.read_bytes())
        gap = raw["read"]["antigravity"]["gap"]
        gap["spans"] = [binding._bounds(first["earlier_ref"])]
        self.h.state.write_text(json.dumps(raw))
        self.add(13, 13, answer="a"*14000+"END")
        latest = f.pull()
        self.assertIn("expand_ref", latest["turns"][0]["answers"][0])
        fill = f.pull("--fill")
        self.assertEqual(questions(fill), ["Q1", "Q2", ""])
        part, = latest["turns"][0]["answers"]
        self.assertEqual(part["text"]+fill["turns"][-1]["answers"][0]["text"]+part["tail"], "a"*14000+"END")
        self.assertNotIn("gap", self.cursor())

    def test_changed_clipped_reply_and_invalid_offsets_do_not_acknowledge(self):
        f = self.f
        self.add(1, 1, answer="abc"*9000+"FINISH")
        self.send("#tb")
        before = self.h.state.read_bytes()
        original = f.apath.read_bytes()
        f.apath.write_bytes(original.replace(b"FINISH", b"EDITED"))
        self.assertEqual(self.send("#tb 补读")[0]["status"], "expired")
        self.assertEqual(self.h.state.read_bytes(), before)
        f.apath.write_bytes(original)
        data = self.h.resolved()
        data["read"]["antigravity"]["gap"]["spans"][0]["offsets"][1] = 1000000
        self.h.state.write_text(json.dumps(data))
        altered = self.h.state.read_bytes()
        self.assertEqual(self.send("#tb 补读")[0]["status"], "expired")
        self.assertEqual(self.h.state.read_bytes(), altered)

    def test_expired_older_gap_does_not_hide_a_verified_newer_gap(self):
        f = self.f
        for n in (1, 3):
            self.add(n, n+1)
            f.pull("--turns", "1")
        f.apath.write_bytes(f.apath.read_bytes().replace(b'Q1"', b'Z1"'))
        page, _ = self.send("#tb 补读")
        self.assertEqual(questions(page), ["Q3"])
        self.assertIn("失效", page["gap_hint"])
        self.assertNotIn("Z1", str(page))
        self.assertEqual(len(self.cursor()["gap"]["spans"]), 1)
        self.assertEqual(self.send("#tb 补读")[0]["status"], "expired")

    def test_changed_pinned_reply_before_first_sync_reports_expiry(self):
        f = self.f
        f.cli("bind", "--restart", "--backfill", "1", actor=f.a)
        f.apath.write_bytes(f.apath.read_bytes().replace(b"old ag reply", b"new ag reply"))
        before = self.h.state.read_bytes()
        page, text = self.send("#tb")
        self.assertEqual(page["status"], "expired")
        self.assertIn("回填", text)
        self.assertNotIn("new ag", text)
        self.assertEqual(self.h.state.read_bytes(), before)

    def test_restart_and_unbind_retire_only_old_markers(self):
        f = self.f
        for flags in (("--restart","--future-only"), ("--remove","antigravity")):
            self.add(1, 12)
            f.pull()
            self.assertTrue(f.cli("status")["bindings"]["antigravity"]["has_omissions"])
            f.cli("bind", *flags, actor=f.a)
            self.assertEqual(json.loads(self.h.state.read_bytes())["read"], {})

    def test_idempotent_rebind_retains_gaps_selection_and_receipts(self):
        f = self.f
        self.add(1, 13)
        self.add(1, 13, "codex")
        f.pull()
        f.pull(actor=f.a)
        previous = self.h.state.read_bytes()
        for who in (f.c, f.a):
            for flags in ((), ("--backfill","20")):
                bound = f.cli("bind", "sample", *flags, actor=who)
                self.assertTrue(bound["unchanged"])
                if flags:
                    self.assertIn("未重新回填", bound["notice"])
                self.assertEqual(bound["backfilled"], 0)
                self.assertEqual(self.h.state.read_bytes(), previous)
        self.assertEqual(questions(f.pull("--fill", actor=f.a)), ["Q1", "Q2", "Q3"])
        self.assertIn("gap", self.cursor())
        self.assertEqual(questions(f.pull("--fill")), ["Q1", "Q2", "Q3"])

    def test_fill_grammar(self):
        for text in ("#tb 补读", "【同步】补读", "[接续] 补读。"):
            self.assertEqual(commands.parse(text), commands.Command("fill"))
        self.assertEqual(commands.parse("#tb 补读15轮"), commands.Command("fill", count=15))
        self.assertEqual(commands.parse("【同步】重读"), commands.Command("recover", "last"))
        for text in ("#tb 需要补读吗", "#tb 补读之前的15轮", "#tb 重读一下上一批", "#tb 补读怎么用"):
            self.assertEqual(commands.parse(text), commands.Command("sync", pure=False))
        self.assertEqual(commands.parse("#tb 补读，核对参数"), commands.Command("fill",pure=False))
        self.assertEqual(commands.parse("#tb 需要补读吗").action, "sync")
        self.assertIsNone(commands.parse("提到 #tb 补读"))
        for number in ("0", "二十一", "01", "-1", "2.5", "N"):
            self.assertEqual(commands.parse(f"【同步】补读上次省略的{number}轮").action, "invalid")
        self.assertEqual(commands.parse("【同步】补读上次省略的两轮，核对参数"),
                         commands.Command("fill", count=2, pure=False))
        self.assertEqual(commands.parse("#tb 补读上次省略的五轮实验报告"),
                         commands.Command("sync", pure=False))

    def test_documented_fill_only_shrinks_the_gap_in_both_directions(self):
        for source, client in (("antigravity", "codex"), ("codex", "antigravity")):
            self.add(1, 18, source)
            self.send("#tb", client)
            saved = self.cursor(source)
            self.add(19, 19, source)
            out, _ = self.send("#tb 补读上次省略的五轮", client)
            self.assertEqual(out["mode"], "fill")
            self.assertEqual(questions(out), ["Q4", "Q5", "Q6", "Q7", "Q8"])
            self.assertEqual(saved["end"], self.cursor(source)["end"])
            self.assertEqual(questions(self.send("#tb 补读", client)[0]), ["Q1", "Q2", "Q3"])
            self.assertEqual(questions(self.send("#tb", client)[0]), ["Q19"])

    def test_directory_never_displaces_a_complete_latest_answer(self):
        for source, client in (("antigravity", "codex"), ("codex", "antigravity")):
            self.add(1, 89, source, answer="阶段更正，" + "较早记录"*80)
            latest = "最终结论，" + "正文"*755 + "终"
            self.add(90, 90, source, latest)
            out, text = self.send("#tb", client)
            self.assertEqual(out["turns"][-1]["answers"][-1]["text"], latest)
            self.assertIn("earlier_ref", text)
            self.assertIn("更正", text)
            self.assertIn("earlier_ref:1+", text)

    def test_middle_decision_and_later_correction_in_both_directions(self):
        f = self.f
        for client, actor in (("codex", f.c), ("antigravity", f.a)):
            for i in range(1, 21):
                q = f"问题Q{i:02}核对进展"
                a = "记录" * 400 + {8:"已确定上限为三", 14:"更正，上限改为八"}.get(i, str(i)) + "记录"*980
                if client == "codex":
                    f.ag("question", q)
                    f.ag("reply", a)
                else:
                    f.turn(q, a)
            first, text = self.send("【同步】", client)
            for i in range(1, 21):
                self.assertIn(f"Q{i:02}", text)
            self.assertLess(text.index("已确定上限为三"), text.index("更正，上限改为八"))
            ref = first["earlier_ref"]
            before = self.h.state.read_bytes()
            with patch.object(binding.turns, "read", wraps=binding.turns.read) as reader:
                details = f.cli("expand", ref+":8", ref+":14", actor=actor)
                self.assertEqual(reader.call_count, 1)
            self.assertEqual([questions(p) for p in details["parts"]], [["问题Q08核对进展"], ["问题Q14核对进展"]])
            self.assertEqual(details["emitted_parts"], 2)
            self.assertEqual(details["partial_parts"], [1, 2])
            self.assertIn("已确定上限为三", str(details["parts"][0]))
            self.assertIn("上限改为八", str(details["parts"][1]))
            self.assertEqual(before, self.h.state.read_bytes())
            self.assertNotIn("Q08", self.send("#tb", client)[1])

    def test_escaped_long_delta_still_has_a_number_for_each_batch(self):
        for n in range(1, 21):
            self.f.ag("question", f"q{n}" + "<>&"*120)
            self.f.ag("reply", f"a{n}" + "><&"*1700)
        first, text = self.send("#tb")
        self.assertIn("earlier_ref", text)
        self.assertEqual([item[0] for item in first.get("outline", [])],
                         list(range(1, first["omitted_earlier"]+1)))
        self.assertEqual(questions(self.f.cli("expand", first["earlier_ref"]+":8", actor=self.f.c)),
                         ["q8" + "<>&"*120])

    def test_directory_bounded_numbered_pages_do_not_acknowledge_or_widen(self):
        f = self.f
        for n in range(1, 114):
            if n == 9:
                f.ag("question", "【独立】hidden")
                f.ag("reply", "hidden")
            f.ag("question", f"request-{n}")
            f.ag("reply", f"answer-{n}" + "细节"*3100 + " token=hidden")
        first, text = self.send("#tb")
        self.assertNotIn("hidden", text)
        self.assertIn("earlier_ref:1+", text)
        ref = first["earlier_ref"]
        self.assertEqual(first["outline"][-1][0], first["omitted_earlier"])
        self.assertEqual(len(first["outline"]), 72)
        self.add(114, 114, answer="new work")
        before = self.h.state.read_bytes()
        page_ref, batches = ref+":1+", []
        while page_ref:
            details = f.cli("expand", page_ref, actor=f.c)
            self.assertNotIn("new work", str(details))
            self.assertNotIn("hidden", str(details))
            self.assertLessEqual(len(store.json_line(details).encode()) + 1, binding.PAGE_BYTES)
            batches.extend(details["outline"])
            page_ref = details.get("next_ref")
        self.assertEqual([r[:2] for r in batches], [[i, f"request-{i}"] for i in range(1,113)])
        clipped = f.cli("expand", ref + ":8", actor=f.c)
        self.assertFalse(clipped["batch_complete"])
        self.assertNotIn("notice", clipped)
        self.assertIn("expand_ref", clipped["turns"][0]["answers"][-1])
        for ending in ("0", "-1", "01", "113", "2:3", ".1", "113+", "+", "1.5"):
            with self.assertRaises(ValueError):
                f.cli("expand", ref + ":" + ending, actor=f.c)
        self.assertEqual(before, self.h.state.read_bytes())
        self.assertEqual(questions(f.pull()), ["Q114"])
        f.apath.write_bytes(f.apath.read_bytes().replace(b"answer-12", b"modify-12"))
        for suffix in (":12", ":8", ":1+"):
            with self.assertRaises(ValueError):
                f.cli("expand", ref+suffix, actor=f.c)

    def test_directory_control_filter_and_advice_on_both_clients(self):
        for provider in ("codex", "antigravity"):
            for question, answer in [("【独立】hidden", "hidden"),
                                     ("【同步】最近3轮", "hidden"), ("【同步】", "sync receipt"),
                                     ("one", "已确定 password=hidden"),
                                     ("two", "二"), ("three", "三"), ("four", "🌱"*3400)]:
                if provider == "codex":
                    self.f.turn(question, answer)
                else:
                    self.f.ag("question", question)
                    self.f.ag("reply", answer)
        for client in ("codex", "antigravity"):
            result, text = self.send("【同步】", client)
            self.assertNotIn("hidden", text)
            self.assertIn("[REDACTED]", text)
            self.assertIn("以下对话仅供参考，以当前用户请求为准。", text)
            self.assertNotIn("以下对话", self.send("#tb", client)[1])

    def test_hidden_amendment_can_be_checked_once_without_loading_an_excluded_alternative(self):
        f = self.f
        for client, actor in (("codex", f.c), ("antigravity", f.a)):
            for i in range(1, 22):
                q, a = f"记录{i:02}", "普通记录"
                if i == 1:
                    a = "旧稿配额 87"
                if i == 8:
                    q, a = "替换旧稿的签字页", "最终配额 19，撤销上线，未复验"
                if i == 16:
                    q, a = "【独立】备选稿", "例外配额 99"
                a = "背景" * 180 + a + "附录" * 1370
                if client == "codex":
                    f.ag("question", q)
                    f.ag("reply", a)
                else:
                    f.turn(q, a)
            data, text = self.send("【同步】", client)
            self.assertIn("签字页", text)
            self.assertNotIn("最终配额 19", text)
            self.assertNotIn("例外配额", text)
            self.assertNotIn("备选稿", text)
            self.assertIn("expand", text.split("earlier_ref:")[0])
            self.assertIn("证据足够即停", text)
            before = self.h.state.read_bytes()
            page = f.cli("expand", data["earlier_ref"] + ":8", actor=actor)
            self.assertIn("最终配额 19，撤销上线，未复验", str(page))
            self.assertNotIn("旧稿配额", str(page))
            self.assertEqual(before, self.h.state.read_bytes())

    def test_no_room_for_outline_keeps_a_numbered_correction_and_stop_hint(self):
        # A complete final can leave room for only the short sample. The
        # guidance and the correction's range address must survive together.
        for client, actor in (("codex", self.f.c), ("antigravity", self.f.a)):
            for i in range(1, 21):
                question = "变更记录" if i == 8 else f"day-{i}"
                reply = ("撤回此前的发货提议" if i == 8 else "记录") + "X" * (11240 if i == 20 else 3100)
                if client == "codex":
                    self.f.ag("question", question)
                    self.f.ag("reply", reply)
                else:
                    self.f.turn(question, reply)
            data, text = self.send("【同步】", client)
            if client == "antigravity":
                self.assertNotIn("批", text.splitlines()[0])
                self.assertEqual(data["omitted_earlier"], "19")
            else:
                self.assertEqual(data["omitted_earlier"], 19)
                self.assertNotIn("outline", data)
            self.assertEqual(data["turns"][-1]["answers"][-1]["text"], reply)
            self.assertIn("8 变更记录", text)
            self.assertNotIn("发货提议", text)
            self.assertIn("expand earlier_ref:1+", text)
            self.assertIn("证据足够即停", text)
            before = self.h.state.read_bytes()
            page = self.f.cli("expand", data["earlier_ref"] + ":8", actor=actor)
            self.assertIn("撤回此前的发货提议", str(page))
            self.assertTrue(page["batch_complete"])
            self.assertIn("停止", page["notice"])
            self.assertEqual(before, self.h.state.read_bytes())

    def test_middle_quote_does_not_skip_a_single_character_of_a_gap(self):
        raw = "旧计划" + "算"*3600 + "更正，部署窗口改为周三。" + "精"*3690 + "落款"
        for client, actor in (("codex", self.f.c), ("antigravity", self.f.a)):
            self.add(1, 1, "antigravity" if client == "codex" else "codex", raw)
            # Keep the simulated reply to the first sync out of the reverse
            # delta. A sync that also asks a substantive question is shareable.
            result, wire = self.send("【同步】", client)
            self.assertIn("部署窗口改为周三", wire)
            part = result["turns"][0]["answers"][0]
            self.assertIn("expand_ref", wire)
            if client == "codex":
                self.assertIn("部署窗口改为周三", part["middle_quote"])
            else:
                self.assertIn("省略段节选", wire)
            middle = ""
            for _ in range(4):
                item = self.f.pull("--fill", actor=actor)
                if item["status"] == "no_gap":
                    break
                middle += item["turns"][0]["answers"][0]["text"]
            self.assertEqual(part["text"] + middle + part["tail"], raw)
