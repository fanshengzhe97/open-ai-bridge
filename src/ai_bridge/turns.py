"""Read visible events from a validated session. Nothing here uses the search cache."""
from dataclasses import dataclass, field
import hashlib
import json
import os

from .adapters import antigravity, codex, pages, step_order
from .model import Page
from .privacy import visible_text
from .scope import canonical

_MAX = 8 * 1024 * 1024
_GAP = "日志记录不完整或格式不明，未推进读取位置"


class Superseded(ValueError):
    """An append can invalidate a delivered step without changing its bytes."""


@dataclass
class Event:
    point: list  # physical page ordinal, byte offset, step, line+file digest
    kind: str
    text: str = ""
    at: str = ""
    turn: str = ""


@dataclass
class Turn:
    questions: list[Event]
    answers: list[Event] = field(default_factory=list)
    end: Event | None = None
    issue: str = ""
    continuation: bool = False

    @property
    def ready(self):
        return bool(self.answers and self.end)


def _event(src, row, point, roots):
    if src.provider == "antigravity":
        kind = row.get("type")
        if kind == "USER_INPUT" and row.get("source") == "USER_EXPLICIT":
            role = "user"
        elif kind == "PLANNER_RESPONSE" and row.get("source") == "MODEL" and not row.get("tool_calls"):
            role = "assistant"
        elif kind == "ERROR_MESSAGE":
            return Event(point, "abort")
        else:
            return
        if row.get("status") not in ("DONE", "ERROR", "CANCELED"):
            return Event(point, "pending")
        if row.get("error") or row.get("status") != "DONE":
            return Event(point, "abort")
        msg, turn = antigravity.parse(row), ""
    else:
        p = row.get("payload")
        if not isinstance(p, dict):
            return
        kind = row.get("type")
        if kind == "turn_context" and "cwd" in p:
            cwd = canonical(pages.workspace(p["cwd"], src.host))
            if not cwd or (cwd != canonical(src.workspace) and cwd not in roots):
                raise ValueError("会话中途切换了工作区，停止共享")
        if kind == "event_msg":
            if codex.rollback(row):
                raise Superseded("会话发生撤回")
            label = {"task_started": "start", "task_complete": "end",
                     "turn_aborted": "abort", "error": "abort"}.get(p.get("type"))
            return Event(point, label, turn=p.get("turn_id", "")) if label else None
        # A standalone chat opened from Codex Desktop can have a delegated
        # request instead of a user message. Never return the tool payload.
        if (src.desktop_created and kind == "response_item" and p.get("type") == "function_call_output"
                and p.get("namespace") == "codex_app" and p.get("name") in ("create_thread", "send_message_to_thread")
                and isinstance(p.get("output"), str) and p["output"].startswith("<codex_delegation>\n")):
            meta = p.get("internal_chat_message_metadata_passthrough")
            if not isinstance(meta, dict) or not isinstance(meta.get("turn_id"), str) or not meta["turn_id"]:
                raise ValueError(_GAP)
            return Event(point, "user", "[Codex 桌面委托，未共享工具正文]", turn=meta["turn_id"])
        if kind != "response_item" or p.get("type") != "message":
            return
        role = p.get("role")
        meta = p.get("internal_chat_message_metadata_passthrough") or {}
        if not isinstance(meta, dict):
            raise ValueError(_GAP)
        if role == "user":
            if "content_item_kinds" in meta:
                kinds = meta["content_item_kinds"]
                if not isinstance(kinds, list):
                    raise ValueError(_GAP)
                if "user.text" not in kinds:
                    return
        elif role != "assistant" or p.get("phase") != "final_answer" or p.get("tool_calls"):
            return
        msg, turn = codex.parse(row), meta.get("turn_id", "")
        if not msg and role == "user" and not meta:
            return  # Legacy harness envelope.
    # Keep the boundary even if a payload cannot be shown. Never attach its
    # answer to an earlier, readable prompt.
    text = visible_text(msg.body) if msg else ""
    if not text:
        text = "[无法分离可见正文，已省略]"
    return Event(point, role, text, msg.timestamp if msg else "", turn)


def _pages(src):
    return src.pages or (Page(src.path),)


def _row(fd, page, number, end, desktop):
    pos = fd.tell()
    line = fd.readline(min(end - pos, _MAX + 1))
    if not line or len(line) > _MAX:
        raise ValueError(_GAP)
    if not line.endswith(b"\n"):
        return None
    try:
        data = json.loads(line)
    except (ValueError, RecursionError):
        raise ValueError(_GAP) from None
    if not isinstance(data, dict):
        raise ValueError(_GAP)
    try:
        step = step_order.step(data) if desktop else -1
    except step_order.Uncertain:
        raise ValueError(_GAP) from None
    tag = hashlib.sha256(os.fsencode(page.path.name) + b"\0" + line).hexdigest()[:32]
    return data, [number, pos, step, tag]


def _verify(src, point, roots):
    n, pos, step, _ = point
    chain = _pages(src)
    if n >= len(chain) or (src.step_count is not None and step >= src.step_count):
        raise Superseded
    page = chain[n]
    with page.path.open("rb") as fd:
        info = os.fstat(fd.fileno())
        end = page.end if page.end is not None else info.st_size
        if pos >= end or end > info.st_size or info.st_nlink != 1:
            raise Superseded
        fd.seek(pos)
        row = _row(fd, page, n, end, src.provider == "antigravity")
        if not row or row[1] != point:
            raise Superseded
        return _event(src, *row, roots)


def scan(src, roots, start=None, *, anchoring=False, retry=True):
    """Read the tail from a known boundary, inclusive. A partial last line waits."""
    desktop = src.provider == "antigravity"
    events, pending = [], False
    first = start[0] if start else 0
    if first >= len(_pages(src)):
        raise Superseded
    for n, page in enumerate(_pages(src)):
        if n < first:
            continue
        with page.path.open("rb") as fd:
            info = os.fstat(fd.fileno())
            end = info.st_size if page.end is None else page.end
            if end > info.st_size or info.st_nlink != 1 or page.path.resolve() != page.path:
                raise ValueError(_GAP)
            offset = start[1] if start and n == first else 0
            if offset and offset >= end:
                raise Superseded
            fd.seek(offset)
            lines = 0
            while fd.tell() < end:
                row = _row(fd, page, n, end, desktop)
                if row is None:
                    pending = True
                    break
                lines += 1
                data, point = row
                if start and n == first and lines == 1 and point != start:
                    raise Superseded
                if desktop:
                    step = point[2]
                    if start and lines > 1 and step <= start[2]:
                        raise Superseded
                    # A later non-message step can replace an earlier answer.
                    while events and events[-1].point[2] >= step:
                        events.pop()
                    if step >= src.step_count:
                        # Plan changes and the bind command can be ahead of
                        # the DB. Never anchor across an unconfirmed request.
                        tool = data.get("type") == "PLANNER_RESPONSE" and data.get("tool_calls")
                        hidden = data.get("type") in ("SYSTEM_MESSAGE", "GENERIC", "CHECKPOINT")
                        if not (anchoring and (hidden or tool and data.get("source") == "MODEL")):
                            pending = True
                        continue
                elif data.get("type") == "session_meta":
                    if not codex.header_matches(src, page if src.pages else None, data.get("payload")):
                        raise ValueError("分页链归属已更改")
                item = _event(src, data, point, roots)
                if item:
                    events.append(item)
            if page.end is not None and (pending or (not offset and lines != page.lines)):
                raise ValueError("分页边界不一致")
            after = page.path.stat()
            if ((info.st_ino, info.st_size, info.st_ctime_ns) !=
                    (after.st_ino, after.st_size, after.st_ctime_ns)):
                if retry and info.st_ino == after.st_ino and info.st_size < after.st_size:
                    return scan(src, roots, start, anchoring=anchoring, retry=False)
                raise ValueError("对端日志正在写入，请重试")
    for i, event in enumerate(events):
        if event.kind == "pending":
            return events[:i], True
    return events, pending


def group(events, desktop):
    turns = []
    current = None
    started = None
    for ev in events:
        if ev.kind == "start":
            if current and not current.ready:
                current.issue = "上轮中断"
            started, current = ev, None
        elif ev.kind == "user":
            if started and ev.turn and started.turn and ev.turn != started.turn:
                raise ValueError(_GAP)
            if (not desktop and current and not current.end
                    and (started or ev.turn and ev.turn == current.questions[0].turn)):
                current.questions.append(ev)
            else:
                if current and not current.ready:
                    current.issue = current.issue or "前一请求无可见答复"
                current = Turn([ev])
                turns.append(current)
        elif current:
            expected = current.questions[0].turn or (started.turn if started else "")
            if ev.turn and expected and expected != ev.turn:
                raise ValueError("轮次归属不一致，未推进读取位置")
            if ev.kind == "assistant":
                current.answers.append(ev)
                if desktop or (not started and not expected):
                    current.end = ev
            elif ev.kind == "end":
                current.end = ev
                if not current.answers:
                    current.issue = "任务结束但缺少可见终答"
                elif len(current.answers) > 1:
                    # Codex delivers all final blocks at the same task boundary.
                    last = current.answers[-1]
                    current.answers = [Event(last.point, "assistant", "\n".join(
                        a.text for a in current.answers), last.at, last.turn)]
                current, started = None, None
            elif ev.kind == "abort":
                current.issue = "对端错误或中断"
                if not desktop:
                    current, started = None, None
    return turns


def anchor(src, roots):
    events, pending = scan(src, roots, anchoring=True)
    turns = group(events, src.provider == "antigravity")
    if pending or not turns or events[-1].kind == "start":
        raise ValueError("本轮用户输入尚未完整落盘，请稍后重试绑定")
    return turns[-1].questions[0].point


def read(src, roots, endpoint, cursor=None):
    """Never move before the request that granted this binding."""
    start = endpoint["start"]
    desktop = src.provider == "antigravity"
    try:
        gate = _verify(src, start, roots)
        if not gate or gate.kind != "user":
            raise Superseded
    except Superseded:
        if cursor:
            raise
        raise ValueError("绑定起点已失效，请核对后用 bind --restart 重设") from None
    if not cursor:
        try:
            events, pending = scan(src, roots, start)
        except Superseded:
            raise ValueError("绑定起点已被撤回，请核实当前请求后用 bind --restart 重设起点") from None
        turns = group(events, desktop)
        return (turns if endpoint["include"] else turns[1:]), pending
    if cursor["question"][:2] < start[:2] or (not endpoint["include"] and cursor["question"] == start):
        raise Superseded
    question = _verify(src, cursor["question"], roots)
    if not question or question.kind != "user":
        raise Superseded
    if cursor["answer"] != cursor["end"]:
        answer = _verify(src, cursor["answer"], roots)
        if not answer or answer.kind != "assistant":
            raise Superseded
    tail, pending = scan(src, roots, cursor["end"])
    if not tail or tail[0].point != cursor["end"] or tail[0].kind not in ("assistant", "end"):
        raise Superseded
    if desktop:
        # An asynchronous completion can follow a visible reply with no new
        # user message. Reuse the original question only for that continuation.
        turns = group([question, *tail[1:]], True)
        if turns[0].answers or turns[0].issue == "对端错误或中断":
            turns[0].continuation = True
        else:
            turns.pop(0)
        return turns, pending
    return group(tail[1:], False), pending
