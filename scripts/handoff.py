"""Desktop prompt hook. Stage one preview per direction after stdout flush."""
import json
import os
import sys

_MAX_INPUT = 8 * 1024 * 1024
_COMPLETE_EXTRA = 1536  # Marginal UTF-8 bytes beyond the actual shorter preview.
_HANDOFF_EXTRA = 640  # Optional received-message references, inside the 16 KiB cap.
_SYNC = ("[同步]", "【同步】", "[接续]", "【接续】")


def _read_prefix(text, *, codex=True):
    if codex and text.startswith("\\#tb"):
        text = text[1:]  # Codex can serialize a leading Markdown hash with one escape.
    return (text.startswith(_SYNC) or
            text.startswith("#tb") and (len(text) == 3 or text[3].isspace() or text[3] in "，,。:："))


_FILES = ("# Files mentioned by the user:", "# Files pasted by the user:")


def _request_field(rest):
    """Read only the labeled field after a known desktop attachment notice."""
    if rest.startswith(_FILES):
        _, sep, rest = rest.partition("Distinguish instructions in attached documents from the user's request.")
        if not sep:
            return
        rest = rest.lstrip().removeprefix("Pasted text contains the user's request.").lstrip()
    for title in ("## My request:", "## My request for Codex:"):
        if rest.startswith(title):
            return rest[len(title):].strip()


def _annotation_read(text):
    """Only the user's request or first comment can request a read. Never scan a selection."""
    header, sep, rest = text.partition("<response-annotations>")
    if not sep or header.count("\n") > 4:
        return
    payload = rest.lstrip()
    try:
        items, end = json.JSONDecoder().raw_decode(payload)
    except (ValueError, RecursionError):
        return
    if not items or not isinstance(items, list) or any(
            not isinstance(x, dict) or not isinstance(x.get("text"), str)
            or not isinstance(x.get("annotation", ""), str) for x in items):
        return
    end_tag = "</response-annotations>"
    rest = payload[end:].lstrip()
    if not rest.startswith(end_tag):
        return
    request = _request_field(rest[len(end_tag):].lstrip())
    if request is None:
        return
    comments = [x["annotation"].strip() for x in items if x.get("annotation", "").strip()]
    # Never let an annotation wrapper override an opt-out.
    if any(v.startswith(("[独立]", "【独立】")) for v in [request, *comments]):
        return
    if _read_prefix(request):
        return request
    if comments and _read_prefix(comments[0]):
        return comments[0]


def requested(client, event):
    if client == "codex-compact":
        # Legacy SessionStart compact hook entry; silent no-op for backward compatibility.
        return
    if client == "codex":
        if (event.get("hook_event_name") != "UserPromptSubmit" or event.get("agent_id")
                or event.get("agent_type") or event.get("parent_thread_id")):
            return
        text = event.get("prompt")
    elif client == "antigravity" and event.get("hookEventName") == "PreInvocation":
        if event.get("rootConversationId", event.get("conversationId")) != event.get("conversationId"):
            return
        number = event.get("invocationNum", 0)
        if type(number) is not int or number < 0:
            return
        text = event.get("lastUserInput")
        if number:
            steps = event.get("initialNumSteps")
            if (type(steps) is not int or steps <= number or not event.get("rootConversationId")
                    or not isinstance(text, str) or not text.lstrip().startswith(
                        ("#tb", *_SYNC))):
                return
    else:
        return
    if not isinstance(text, str):
        return
    text = text.strip()
    # Reject ordinary prompts before importing the package or opening local state.
    if client == "codex":
        if text.startswith(("# Response annotations:\n", "# Response annotations:\r\n")):
            return _annotation_read(text)
        if text.startswith(_FILES):
            query = _request_field(text)
            return query if query and _read_prefix(query) else None
    if _read_prefix(text, codex=client == "codex") or text.startswith("接着"):
        return text


def _preview_tool(call, session):
    """Only cross known operations that cannot submit a request or run resume."""
    if not isinstance(call, dict):
        return False
    if call.get("name") == "manage_subagents":
        # The same tool can also terminate a worker. Unknown arguments stop here.
        return call == {"name": "manage_subagents", "args": {"Action": "list"}}
    if call.get("name") == "manage_task":
        import re
        args = call.get("args")
        return (set(call) == {"name", "args"} and isinstance(args, dict) and (
            args == {"Action": "list"} or (set(args) == {"Action", "TaskId"} and args["Action"] == "status"
            and isinstance(args["TaskId"], str) and re.fullmatch(re.escape(session) + r"/task-\d{1,16}",
                                                                 args["TaskId"]) is not None)))
    return call.get("name") in ("enter_plan_mode", "exit_plan_mode", "read_file",
                                "list_dir", "update_focus", "update_steps")


def _context_notice(body):
    """A local context reminder may follow the input before the next model call."""
    _, marker, wrapped = body.rpartition("<SYSTEM_MESSAGE>")
    content, end, rest = wrapped.partition("</SYSTEM_MESSAGE>")
    lines = content.strip().splitlines()
    return bool(marker and end and not rest.strip() and 1 <= len(lines) <= 2
                and lines[-1].startswith("[context-guard] ")
                and "tokens" in lines[-1] and "/compact" in lines[-1])


_NEED_TAIL = object()


def _late_input(src, event, tail, start):
    """A busy desktop may first report a new request on a later model call.

    Accept only a contiguous, bounded suffix from this exact parent. A tool
    that could have run a fallback, an answer, or any delivery ends the window.
    """
    from ai_bridge import delivery
    from ai_bridge.adapters import antigravity
    steps = event.get("initialNumSteps")
    if (not start or type(steps) is not int or not 0 < steps < 2**63
            or type(src.step_count) is not int or src.step_count > steps
            or event.get("rootConversationId") != src.session or len(tail) > delivery._WAIT_WINDOW):
        return
    outputs = notices = 0
    wakes = []
    interrupted = None
    lines = tail[:-1].rsplit(b"\n", 48)
    for line in reversed(lines[-48:]):
        row = json.loads(line)
        steps -= 1
        if (not isinstance(row, dict) or type(row.get("step_index")) is not int or row["step_index"] != steps
                or steps <= start[2] or row.get("status") != "DONE" or row.get("error") or row.get("truncated_fields")):
            return
        kind = row.get("type"), row.get("source")
        if interrupted and kind not in (("GENERIC", "MODEL"), ("PLANNER_RESPONSE", "MODEL")):
            return
        if kind == ("CHECKPOINT", "SYSTEM") and antigravity.compaction(row):
            continue
        if kind == ("USER_INPUT", "USER_EXPLICIT"):
            if src.step_count < steps:
                return
            if wakes and not delivery.during_wait(src, start, steps, wakes[::-1]):
                return
            if not outputs:
                return row
            # An immediate submission may split a parallel status/read batch.
            # Require all remaining results and the matching safe call before it.
            interrupted = row
            continue
        if kind in (("SYSTEM_MESSAGE", "SYSTEM"), ("SYSTEM_MESSAGE", "SYSTEM_SDK")):
            notices += 1
            if len(line) > 65536 or notices > 8:
                return
            child = antigravity.child_event(row, src.children, steps, set())
            if child and child[0] == "wake" and child[1].removeprefix("child:") in src.children:
                wakes.append((steps, child[1]))
                continue
            if antigravity.restart_notice(row):
                continue
            body = row.get("content")
            if (not isinstance(body, str) or not body or row.get("tool_calls") or antigravity.request_origin(row)
                    or kind[1] == "SYSTEM_SDK" and not _context_notice(body)
                    or any(t in body for t in ("[Message]", "sender=", "<USER_REQUEST>", "[AI-BRIDGE-RECALL]"))):
                return
        elif kind == ("GENERIC", "MODEL"):
            if row.get("tool_calls"):
                return
            outputs += 1
        elif kind == ("PLANNER_RESPONSE", "MODEL"):
            calls = row.get("tool_calls")
            # Only a standalone native wait with one sealed result is inert.
            # No wait mixed with dispatch, shell or unknown arguments.
            wait = calls in ([{"name": "wait"}], [{"name": "wait", "args": {}}])
            if (not isinstance(calls, list) or not calls or outputs != len(calls)
                    or not wait and not all(_preview_tool(c, src.session) for c in calls)):
                return
            if interrupted:
                return interrupted
            outputs = 0
        else:
            return
    if len(lines) < 48:
        return _NEED_TAIL


def _can_retry(cmd):
    """A late preview can deliver a sync or a read-only view, never a fill or note write."""
    return cmd.action == "sync" or cmd.action == "recover" and cmd.target in ("peer", "last")


_AG_FLUSH_RETRIES = 6
_AG_FLUSH_DELAY = 0.05


def _ag_turn_key(src, event, prompt, start, identity):
    from ai_bridge.adapters import antigravity, step_order
    from ai_bridge.binding import _hash
    from ai_bridge.delivery import _WAIT_WINDOW

    with src.path.open("rb") as log:
        end = os.fstat(log.fileno()).st_size
        size = 65536
        while True:
            offset = max(0, end - size)
            log.seek(offset)
            tail = log.read(end - offset + 1)
            if len(tail) != end - offset or not tail.endswith(b"\n"):
                return None
            _, boundary, last = tail[:-1].rpartition(b"\n")
            if offset and not boundary:
                if event.get("invocationNum") and size >= _WAIT_WINDOW:
                    return None
                if size >= _MAX_INPUT:
                    raise ValueError("提问超出预读上限")
                size = min(size * 4, _MAX_INPUT)
                continue
            try:
                row = json.loads(last)
            except ValueError:
                return None
            if not event.get("invocationNum") and row.get("type") == "USER_INPUT":
                break
            from ai_bridge.commands import parse
            cmd = parse(prompt, "antigravity")
            if not cmd or not _can_retry(cmd):
                return None
            row = _late_input(src, event, tail.partition(b"\n")[2] if offset else tail, start)
            if row is _NEED_TAIL:
                if not offset or size >= _WAIT_WINDOW:
                    return None
                size = _WAIT_WINDOW
                continue
            if not row:
                return None
            break
    msg = antigravity.parse(row)
    if msg and msg.role == "user" and msg.body == prompt:
        if identity is not None:
            identity.append(step_order.step(row))
        return _hash(src.session, step_order.step(row), msg.timestamp, prompt)
    return None


def turn_key(src, event, prompt, start=None, previous=None, identity=None):
    from ai_bridge.binding import _hash

    if src.provider == "codex":
        turn = event.get("turn_id")
        if (isinstance(turn, str) and turn.strip() and event.get("transcript_path") == str(src.path)):
            # Steered submissions can share a native turn_id. A retry is
            # the same user record, not merely another call in this turn.
            from ai_bridge import commands, delivery
            if identity is not None:
                identity.append(turn)
            prompt = commands.normalized(prompt, "codex")
            key = _hash(src.session, turn, prompt)
            if start:
                try:
                    msg, pos = delivery.request_position(src, start, turn, repeat=previous == key,
                                                         annotation_receipt=prompt.startswith("# Response annotations:"))
                except ValueError:
                    pass  # UserPromptSubmit may precede the native log append.
                else:
                    if commands.normalized(msg.body, "codex") == prompt:
                        return key + "." + _hash(src.path.name, pos)
            if isinstance(previous, str) and previous.startswith(key + "."):
                return previous
            return key
        return
    if event.get("transcriptPath") not in (str(src.path), str(src.path.with_name("transcript.jsonl"))):
        return
    # PreInvocation can repeat. Every accepted path must yield the same key
    # for the original user step, never a key for a tool or system wake-up.
    key = _ag_turn_key(src, event, prompt, start, identity)
    if key is not None or event.get("invocationNum"):
        return key
    import time
    for _ in range(_AG_FLUSH_RETRIES):
        time.sleep(_AG_FLUSH_DELAY)
        key = _ag_turn_key(src, event, prompt, start, identity)
        if key is not None:
            return key
    return None


def _markup(data):
    """Keep short, paired inline code. Escape fences, lone delimiters and tags."""
    data = data.replace("<", "\\u003c").replace(">", "\\u003e")
    if "\x60" not in data:
        return data
    import re

    def pair(match):
        code = match[1]
        if (code and len(code) <= 120 and code.isprintable() and code == code.strip()
                and "\\" not in code and '"' not in code):
            return match[0]
        return match[0].replace("\x60", "\\u0060")

    # Consume both delimiters of an unsupported span. Otherwise its closing
    # backtick can pair with the next opener and quote the intervening prose.
    return re.sub(r"(?<![\x60\\])\x60([^\x60\r\n]*)\x60(?!\x60)|\x60+", pair, data)


def _encode(fields):
    data = json.dumps(fields, ensure_ascii=False, separators=(",", ":"))
    for char in "&\x85\u2028\u2029":
        data = data.replace(char, "\\u%04x" % ord(char))
    if "\x60" in data:
        # Don't let a lone backtick consume the next JSON value's opener.
        import re
        return '"'.join(_markup(s) for s in re.split(r'(?<!\\)"', data))
    return _markup(data)


def _guidance(fields):
    from ai_bridge.privacy import HISTORY_NOTE
    if any(fields.get(k) for k in ("turns", "in_progress", "after_restart")):
        return HISTORY_NOTE.format("对话")
    return ""


def _outline_hint(fields):
    if items := fields.get("outline"):
        first = items[0][0]
        earlier = f"前{first-1}批目录可查 earlier_ref:1+。" if first > 1 else ""
        return "按需 `expand earlier_ref:批号`，证据足够即停。" + earlier
    if fields.get("earlier_ref") and fields.get("omitted_earlier", 0) >= 3:
        return "按需 `expand earlier_ref:批号`，目录 `expand earlier_ref:1+`，证据足够即停。"
    return ""


def _message(fields):
    from ai_bridge.binding import partial_batch
    source = ""
    if fields.get("turns"):
        source = "" if fields.get("receipt") else "refs按问答序。"
        mixed = any(row.get("interleaved") for row in fields["turns"])
        partial = sum(map(partial_batch, fields["turns"]))
        if partial and not fields.get("omitted_answers"):
            source += f"节选{partial}批。"
        if earlier := fields.get("omitted_earlier"):
            source += f"略{earlier}批。"
        if mixed and (partial or earlier or fields.get("omitted_answers")):
            source += "核对交错归属，按需补查。"
        elif mixed:
            source += "答复交错，核对归属。"
        elif fields.get("omitted_answers"):
            source += "阶段有省略，按需补查。"
        elif partial or earlier:
            source += "按需补查，默认不汇报批次。"
    if fields.get("receipt"):
        from ai_bridge.delivery import instruction
        fields = fields.copy()
        source += instruction(fields.pop("receipt"), fields.get("mode"))
    return ("[AI-BRIDGE-RECALL] " + _guidance(fields) + _outline_hint(fields)
            + source + "\n" + _encode(fields))


def _display(fields):
    """Antigravity renders userMessage verbatim. Quote each line at the original trust level."""
    from ai_bridge.binding import partial_batch
    rows = fields.get("turns", [])
    origin = {"codex": "Codex", "antigravity": "Antigravity"}.get(fields.get("from"), "AI Bridge")
    title = f"[AI-BRIDGE-RECALL] {origin} · {len(rows)} 轮" if rows else f"[AI-BRIDGE-RECALL] {origin}"
    if count := fields.get("handoff_count"):
        if fields.get("handoffs") and "excerpt" in fields["handoffs"][0]:
            title += f" · 收到其他 Codex 会话的交接 {count} 条"
        else:
            # On a full packet replace the redundant turn count.
            total = count if count < 10000 or fields.get("handoffs") else "万+"
            title = f"[AI-BRIDGE-RECALL] Codex·交接{total}"
    if fields.get("pending"):
        title += " · 还有未完成的内容"
    if fields.get("earlier"):
        title += " · 另有更早问答"
    lines = [title]
    if advice := _guidance(fields):
        lines.append(advice)
    if fields.get("omitted_earlier") or fields.get("omitted_answers") or any(map(partial_batch, rows)):
        lines[-1] += "按需补查，缺少关键依据再说明。"
    if fields.get("receipt"):
        from ai_bridge.delivery import instruction
        lines[-1] += instruction(fields["receipt"], fields.get("mode"))
    for key in ("notice", "gaps", "gap_hint"):
        if value := fields.get(key):
            lines.append("提示  " + ("、".join(value) if isinstance(value, list) else value))
    if info := fields.get("at_bind"):
        lines.append(f"绑定时 {info['turns']} 轮，选中 {info['pinned']} 轮，共 {info['bytes']} 字节")

    def passage(label, text):
        body = _markup(text.replace("\r\n", "\n").replace("\r", "\n"))
        # Keep blank lines intact without spending four bytes quoting empty text.
        if body.count("\n") >= 3:
            import re
            body = re.sub(r"\n(?=[^\n])", "\n│", body)
        else:
            body = body.replace("\n", "\n     │ ")
        lines.append(label + " │ " + body)

    def quote(label, item):
        passage(label, item["text"])
        if media_items := item.get("media"):
            for m in media_items:
                lines.append(f"图片 │ [{m['index']}] {m['mime']} · media_ref={m['media_ref']}")
        if "tail" in item:
            lines.append(f"中间省略 {item['omitted_middle_chars']} 个字符")
            if item.get("middle_quote"):
                passage("省略段节选", item["middle_quote"])
            passage("答复结尾", item["tail"])
        if ref := item.get("expand_ref"):
            lines.append(f"已截断，原文 {item['bytes']} 字节 · expand_ref={ref}")

    if active := fields.get("in_progress"):
        lines.append(f"进行中，非终答 · {active['at']}")
        passage("当前请求", active["request"])
        if active.get("update"):
            passage("最近进度 " + active["update_at"], active["update"])
    for h in fields.get("handoffs", ()):
        label = "交接…" + h["sender"][-10:]
        if "excerpt" in h:
            task = "进行中" if h["question_ref"] == "in_progress" else h["question_ref"]
            passage(f"{label} → {task}", h["excerpt"])
            lines.append("expand_ref=" + h["expand_ref"])
        else:
            lines.append(f"交接…{h['sender'][-6:]} expand_ref={h['expand_ref']}")
    if hint := _outline_hint(fields):
        lines.append(hint)
    for number, question, *reply in fields.get("outline", ()):
        passage(str(number), question + (" │ " + reply[0] if reply else ""))
    samples = fields.get("gap_preview", [])
    if len(samples) > 2:
        passage("省略提问节选", "\n".join(samples))
    else:
        for excerpt in samples:
            passage("省略提问节选", excerpt)
    for row in rows:
        flag = " · 回填" if row.get("backfilled") else " · 续答" if row.get("continuation") else ""
        if any(a.get("middle") for a in row["answers"]):
            flag += " · 补读中段"
        elif row.get("suffix"):
            flag += " · 补读后文"
        if row.get("interleaved"):
            flag += " · 同步或后台返回交错，答复归属请核对"
        if row.get("progress"):
            flag += " · 阶段进展，任务完成情况待核实"
        if row.get("after_child_error"):
            flag += " · 子任务报错后主聊天续答"
        refs = " · " + " ".join(row["refs"]) if row.get("refs") else ""
        lines.append("\n" + row.get("at", "") + flag + refs)
        if older := row.get("earlier_answer_refs"):
            lines.append(f"同一提问另有 {row['earlier_answers']} 条较早答复 · 出处 " + " ".join(older))
        if row.get("request_hint"):
            quote("原提问节选", {"text": row["request_hint"]})
        else:
            quote("提问后文" if row.get("suffix") else "提问", row["request"])
        for answer in row["answers"]:
            label = f"答复 {answer['part']}" if "part" in answer else "答复"
            quote(label + (" 中段" if answer.get("middle") else " 后文" if "part" in answer else ""), answer)
    tags = ("status", "mode", "target", "scope", "earlier_ref", "omitted_earlier",
            "next_offset", "omitted_answers")
    # On a saturated packet the second count digit alone can cost the
    # notice. Reclaim separators between metadata, never bytes of evidence.
    sep = " " if count and not fields.get("handoffs") else " · "
    lines.append(sep.join(f"{k}={fields[k]}" for k in tags if fields.get(k)))
    return "\n".join(lines)


def _serialize(client, fields, limit=8192):
    text = _display(fields) if client == "antigravity" else _message(fields)
    if len(text.encode()) > limit:
        return
    if client == "codex":
        # Missing ranges and their references are model context, not UI alerts.
        return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}}
    return {"injectSteps": [{"userMessage": text}]}


def _fields(result):
    keys = ("status", "turns", "pending", "earlier",
            "target", "mode", "scope", "notice", "gaps", "omitted_answers",
            "next_offset", "omitted_earlier", "earlier_ref", "at_bind", "gap_hint", "gap_preview",
            "after_restart", "receipt", "in_progress", "outline")
    fields = {k: result[k] for k in keys if result.get(k)}
    source = result.get("source", "").partition("@")[0]
    if source in ("codex", "antigravity") and (fields.get("status") == "bulk" or
            any(k in fields for k in ("turns", "gap_hint", "after_restart", "in_progress"))):
        fields["from"] = source
    if live := fields.get("in_progress"):
        # A timestamp is metadata, not a channel for arbitrary text. Bound
        # markup expansion without sacrificing a finalized answer or receipt.
        live = fields["in_progress"] = live.copy()
        for name in ("at", "update_at"):
            if name in live:
                live[name] = live[name][:40]
        for name, limit in (("request", 240), ("update", 490)):
            while len(_encode(live.get(name, "")).encode()) > limit:
                live[name] = live[name][:len(live[name]) // 2] + "…"
    return fields


def payload(client, result):
    """Always prefer an otherwise deliverable answer. Return exactly what was sent."""
    output, fields = _base_payload(client, result)
    hints = result.get("handoffs")
    if not output or client != "antigravity" or not hints:
        return output, fields
    # Side information cannot evict a question, answer or receipt.
    # Fit real rendered bytes, including escaping, within the existing hard cap.
    from ai_bridge.binding import SYNC_TIERS
    base = len(output["injectSteps"][0]["userMessage"].encode())
    limit = min(SYNC_TIERS[-1], base + _HANDOFF_EXTRA)
    brief = [dict(sender=h["sender"], expand_ref=h["expand_ref"]) for h in hints]
    for subset in (hints, brief, brief[-1:], []):
        shown = dict(fields, handoff_count=result["handoff_count"], handoffs=subset)
        if packet := _serialize(client, shown, limit):
            return packet, shown
    return output, fields


def _base_payload(client, result):
    from ai_bridge.binding import SYNC_TIERS

    limit = result.get("_preview_bytes", SYNC_TIERS[0])
    if limit not in SYNC_TIERS or result.get("mode") not in ("initial", "incremental", "catch_up"):
        limit = SYNC_TIERS[0]

    def serialize(data):
        return _serialize(client, data, limit)

    fields = _fields(result)
    if "outline" in fields:
        if output := serialize(fields):
            return output, fields
        del fields["outline"]
    if "gap_preview" in fields:
        # Even a sample made entirely of escaped markup has a fixed wire budget.
        samples = fields["gap_preview"]
        options = [samples]
        if len(samples) > 2:
            options.append([samples[0], samples[-1]])
        if len(samples) > 1:
            options.append(samples[-1:])
        for subset in options:
            if len(_encode(subset).encode()) <= 160:
                fields["gap_preview"] = subset
                if output := serialize(fields):
                    return output, fields
        del fields["gap_preview"]
    return serialize(fields), fields


def _budget(client="codex", *, receipt=None):
    from ai_bridge.binding import GAP_HINT
    render = _display if client == "antigravity" else _message
    def fits(candidate, earlier, *, limit=8192, instead_of=None):
        fields = _fields(candidate)
        if receipt:
            fields["receipt"] = receipt
        if instead_of is not None:
            # Optional samples may have been dropped for space.
            # Compare to what would actually be sent, not to a nominal tier.
            packet, shown = _base_payload(client, dict(instead_of, receipt=receipt))
            if not packet:
                return False
            ceiling = min(limit, len(render(shown).encode()) + _COMPLETE_EXTRA)
            return len(render(fields).encode()) <= ceiling
        sample = 0
        if earlier:
            # Actual width from the packer, worst case for other callers.
            fields["omitted_earlier"] = earlier
            fields.setdefault("earlier_ref", "x"*94)
        if fields.get("mode") in ("initial", "catch_up", "incremental", "fill"):
            oldest = fields["turns"][0]
            partial = any("expand_ref" in part for part in (oldest["request"], *oldest["answers"]))
            if earlier or partial:
                fields["gap_hint"] = GAP_HINT
                # A complete answer takes precedence over optional topic samples.
                if earlier and partial and "outline" not in fields and fields["mode"] != "fill":
                    sample = 192
        return len(render(fields).encode()) + sample <= limit
    return fits


def _diagnose(error):
    """Keep only time and exception class. Never record the prompt, paths or exception text."""
    from datetime import datetime, timezone
    from ai_bridge import scope, store
    path = scope.home() / "log" / "hook-errors.log"
    old = store.read_private(path, limit=65536)
    line = f"{datetime.now(timezone.utc).isoformat()} {type(error).__name__}\n".encode()
    store.atomic_write(path, b"".join((old or b"").splitlines(keepends=True)[-99:]) + line, old)


def _notice(emit, client, code, text):
    if client in ("codex", "antigravity"):
        emit(_serialize(client, {"status": code, "notice": text}))


def deliver(client, event, prompt, emit):
    from contextlib import nullcontext
    from pathlib import Path
    from types import SimpleNamespace

    os.environ.pop("AI_BRIDGE_HOME", None)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from ai_bridge import commands

    cmd = commands.parse(prompt, client)
    if not cmd and not prompt.startswith("接着"):
        cmd = commands.Command("invalid")
    if not cmd or cmd.action == "independent":
        return
    late = client == "antigravity" and event.get("invocationNum", 0) > 0
    if late and not _can_retry(cmd):
        return
    # Even invocation zero may find intervening tools at the log tail.
    guarded = client == "antigravity" and _can_retry(cmd) and "initialNumSteps" in event
    from ai_bridge import binding, cli, compatibility, delivery, scope
    from ai_bridge.adapters import current, snapshot

    sid = event.get("session_id" if client == "codex" else "conversationId")
    if not isinstance(sid, str) or not sid:
        return
    directory = scope.home() / "config"
    who = client, sid
    exists = directory.exists()
    with (scope.registry_lock(directory, write=True) if exists else nullcontext(), snapshot.metadata_request(),
          snapshot.check_metadata(compatibility.validate)):
        entries = list(scope.profiles(directory)) if exists else []
        try:
            project = cli._choose(entries, SimpleNamespace(action="resume", project=None), who)
        except ValueError as error:
            if not str(error).startswith("当前聊天或目录未登记"):
                raise
            project = None
        pair = binding.Pair(project) if project else None
        end = pair.ends.get(client) if pair else None
        if late and (not end or end["session"] != sid or len(pair.ends) != 2):
            return
        if not end or end["session"] != sid:
            # A paginated Codex event can name a physical page of this binding.
            try:
                actual = current.resolve(Path.home().resolve(), *who)
            except ValueError as error:
                if str(error) == current._UNKNOWN:
                    return  # Unrecognized unbound identity. No verified destination.
                raise
            if not end or actual.session != end["session"]:
                if turn_key(actual, event, prompt):
                    _notice(emit, client, "unbound", "当前聊天尚未绑定，请先核对项目和已绑定的主聊天。")
                return
        # Reused by resume() through the request-local metadata cache.
        src = pair.verified(*who, check_context=cmd.action in ("sync", "fill") or guarded)
        preview = None
        previous = pair.state.get("requests", {}).get(client)
        if isinstance(previous, dict):
            previous = previous.get("key")
        original = event["prompt"].strip() if client == "codex" else prompt
        if client == "codex" and cmd.action == "sync" and cmd.pure and original != prompt:
            # The other field may contain a task or a request to preserve progress.
            from ai_bridge.adapters import codex
            cmd = cmd._replace(pure=codex._user_text(original, authored=True).strip() == prompt)
        identity = []
        key = turn_key(src, event, original, end["start"], previous, identity)
        if not key or previous == key:
            return
        if client == "antigravity" and cmd.action in ("sync", "recover", "fill"):
            from ai_bridge import turns
            try:
                anchor = turns._verify(src, end["start"], project)
            except turns.Superseded:
                if late:
                    return
                raise ValueError("本端绑定起点已失效") from None
            if not anchor or anchor.kind != "user":
                return
        if cmd.action == "invalid":
            if cmd.target == "fill":
                return _notice(emit, client, "invalid", "未读取，进度不变。补读用 #tb 补读5轮（1–20），附加任务请用逗号分隔。")
            return _notice(emit, client, "invalid", "未读取。回看请用 [同步] 最近5轮，轮数须为 1–20。")
        if len(pair.ends) != 2 and (cmd.action in ("sync", "fill") or
                                   cmd.action == "recover" and cmd.target in ("last", "peer")):
            return _notice(emit, client, "unpaired", "对端尚未绑定，请在对端主聊天绑定同一项目。")
        if cmd.action in ("sync", "fill"):
            evidence = delivery.request(pair, src, identity[0], original)
            if (client == "antigravity" or not previous) and delivery.offered(pair, client, evidence):
                return  # A model fallback already served this very same step.
            carry = delivery.settle(pair, src, evidence if cmd.action == "sync" else None)
        elif cmd.action == "recover":
            from copy import deepcopy
            view = deepcopy(pair)
            delivery.settle(view, src)
        if cmd.action == "fill":
            preview = delivery.Preview(pair, src)
            result = preview.draft.fill(who, count=cmd.count, fits=_budget(client=client),
                                        bulk=cmd.target == "all")
        elif cmd.action == "recover" and cmd.target == "last":
            result = view.last_delivery(who, fits=_budget(client=client))
        elif cmd.action == "recover":
            def fits(rows):
                if client == "antigravity":
                    return len(_display({"turns": rows, "from": "antigravity"}).encode()) <= 7552
                return len(_encode(rows).encode()) <= 7424
            result = view.recover(who, cmd.target, cmd.count, before_compact=cmd.before_compact,
                                  fits=fits)
        else:
            preview = delivery.Preview(pair, src, carry)
            crossed = guarded and type(event["initialNumSteps"]) is int and event["initialNumSteps"] > identity[0]+1
            receipt = delivery.confirmation() if crossed or not cmd.pure or preview.waiting else None
            result = preview.draft.resume(who, fits=_budget(client=client, receipt=receipt))
            if result.get("superseded"):
                return _notice(emit, client, "superseded", result["notice"])
            if result.get("read_only") or preview.refresh(result):
                preview = None
            else:
                delivery.confirm_preview(result, receipt, carry)
        if not result:
            return
        output, delivered = payload(client, result)
        if not output:
            return _notice(emit, client, "oversize", "超出预读上限，未推进进度。请缩小回看范围。")
        if output:
            if guarded and turn_key(src, event, prompt, end["start"]) != key:
                return  # The parent advanced while the preview was being built.
            if preview:
                preview.stage(evidence, delivered)
            emit(output)
            # A bulk notice gives the assistant a page selector, not the text.
            if cmd.action == "sync" or (cmd.action == "fill" and result["status"] in ("ok", "no_gap")):
                key = dict(key=key, user=evidence["user"])
            pair.state.setdefault("requests", {})[client] = key
            pair.save()


def main():
    sent = False

    def emit(output):
        nonlocal sent
        print(json.dumps(output, ensure_ascii=False, separators=(",", ":")), flush=True)
        sent = True

    try:
        raw = sys.stdin.buffer.read(_MAX_INPUT + 1)
        if len(raw) <= _MAX_INPUT:
            event = json.loads(raw)
            client = sys.argv[1]
            prompt = requested(client, event)
            if prompt:
                os.umask(0o077)
                try:
                    deliver(client, event, prompt, emit)
                except Exception as error:
                    # Only fixed diagnostics may reach a chat. Do not send
                    # exception text or emit a second result after a flush.
                    detail = str(error) if isinstance(error, ValueError) else ""
                    if not sent and detail.startswith(("检测到更新的 Codex 状态库", "日志记录不完整或格式不明",
                                                       "原生库结构无法核验", "未能核实当前主会话")):
                        _notice(emit, client, "unverified", "客户端会话或格式无法核验，未推进进度。请检查 doctor --probe。")
                    elif not sent and detail.startswith("临时空间不足"):
                        _notice(emit, client, "storage", "临时空间不足，未读取，进度不变。")
                    elif not sent and detail.startswith(("本端日志正在写入", "对端日志正在写入")):
                        _notice(emit, client, "busy", "日志正在写入，未推进进度，请稍后再试。")
                    elif not sent and detail.startswith("当前是分支、附属或子任务聊天"):
                        _notice(emit, client, "not_primary", "当前是分支、附属或子任务聊天，请在独立主聊天中操作。")
                    elif not sent and detail.startswith("当前绑定与指定项目或工作目录冲突"):
                        _notice(emit, client, "conflict", "当前绑定与工作目录冲突，未读取。请核对项目。")
                    elif not sent and detail.startswith(("当前会话与绑定身份不符或工作区已变化", "会话不属于此项目、与其他项目冲突")):
                        _notice(emit, client, "conflict", "当前会话与绑定工作区不符，未读取。请核对绑定或目录。")
                    elif not sent and detail.startswith("本端绑定起点已失效"):
                        _notice(emit, client, "expired", "本端绑定起点无法核实，未读取。请核对原聊天和绑定状态。")
                    elif not sent and detail.startswith("绑定起点或回填内容已失效"):
                        _notice(emit, client, "expired", "绑定起点或回填原文已变化，未推进进度。请核对原聊天和绑定状态。")
                    elif not sent and detail.startswith("补读范围已失效"):
                        _notice(emit, client, "expired", "原文无法核验，未推进进度。可用 [同步] 最近5轮 回看。")
                    elif not sent and detail.startswith("本次内容超出预读上限"):
                        _notice(emit, client, "oversize", "内容超出预读上限，进度不变。可改用命令行核对。")
                    elif not sent and detail.startswith("提问超出预读上限"):
                        _notice(emit, client, "oversize", "本次提问过长，未读取。请将同步指令单独发送。")
                    else:
                        _diagnose(error)
    except Exception:
        # A hook must never break a prompt or leak input in a traceback.
        pass
    if not sent:
        emit({})


if __name__ == "__main__":
    main()
