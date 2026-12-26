"""Read visible events from a validated session. Nothing here uses the search cache."""
from dataclasses import dataclass, field, replace
from functools import cached_property
import hashlib
import json
import os
import re

from . import media as media_mod
from .adapters import antigravity, answer_shape, codex, current as identity, pages, rollout, snapshot, step_order
from .commands import compact_note, excludes_turn, parse
from .model import Page
from .privacy import visible_text
from .scope import canonical

_MAX = 8 * 1024 * 1024
READ_ATTEMPTS = 3
_GAP = "日志记录不完整或格式不明，未推进读取位置"
COMPACT_PLACEHOLDER = "[压缩后续答，原提问未确认]"
_OMITTED = "[无法分离可见正文，已省略]"
WAITING_CHILD = "子任务归属待核实，进度已保留。下次同步会重试。可用 #tb 最近5轮 回看后续问答。"
_WAIT_FIELDS = {"step_index", "source", "type", "status", "created_at", "model", "thinking",
                "input_tokens", "cache_read_tokens", "output_tokens", "tool_calls", "truncated_fields", "error"}
_BIND = re.compile(r"^(?:(?:\S*ai-bridge\s+(?:-p\s+\S+\s+)?)?bind(?:\s+--|$)|"
                   r"(?:请)?(?:把|将)?(?:当前|这个|本次|本)?(?:聊天|会话)?绑定(?:到|至|$))", re.I)


class Superseded(ValueError):
    """An append can invalidate a delivered step without changing its bytes."""


class GrowingLog(ValueError):
    """All bounded reads overlapped growth of the same log."""


@dataclass
class Event:
    point: list  # physical page ordinal, byte offset, step, line+file digest
    kind: str
    text: str = ""
    at: str = ""
    turn: str = ""
    excluded: bool = False
    delegated: bool = False
    progress: bool = False  # Evidence of later work, never a task-completion claim.
    compacted: bool = False  # A verified resume followed a user /compact command.
    after_failure: bool = False  # Verified child failure reopened the parent.
    receipt: str = ""
    media: tuple = ()  # tuple of (MediaRefMeta, source_point, orig_index)

    @cached_property
    def body_hash(self):
        # A merged request or multi-block final can change at the same anchor.
        return hashlib.sha256(self.text.encode()).hexdigest()


_PURE_SYNC_ACK_EN = re.compile(
    r"^(?:"
    r"(?:sync|separate|view)?\s*receipt(?:\s+only)?"
    r"|ack(?:nowledged)?(?:\s+only)?"
    r"|ok(?:ay)?|done|synced|noted|got\s+it|understood|confirmed|checked"
    r"|no\s+new(?:\s+(?:turns?|messages?|updates?))?(?:\s+yet)?"
    r"|nothing\s+new(?:\s+received)?(?:\s+yet)?"
    # Require explicit receipt wording for changes. A short verdict can also start with "No changes".
    r"|no\s+(?:new\s+)?(?:changes|messages|updates|turns)\s+(?:have\s+been\s+)?received"
    r"(?:\s+from\s+(?:the\s+)?peer)?(?:\s+(?:yet|so\s+far))?"
    r")[\s.!,;。！？，、]*$",
    re.I,
)
_ZH_ACK_CLAUSE = (
    r"(?:好的|收到|已收到|明白了?|知道了|了解|已确认|已同步|同步完成|同步成功|已读|已核对|无异议"
    r"|(?:对端)?(?:暂?无|没有)(?:新增|新)(?:问答|内容|消息|进展|意见)?(?:[，,、]?(?:按当前方案继续|保持现状|无需处理|继续当前工作))?"
    r"|(?:对端)?暂无新增的配对问答"
    r"|可用\s*(?:\[同步\]|【同步】|#tb)\s*最近\d+轮\s*回看"
    r"|仅可回看此绑定已授权的问答"
    r"|此绑定仅共享起点之后的问答"
    r"|重启后的独立答复需单独核对)"
)
_PURE_SYNC_ACK_ZH = re.compile(
    rf"^{_ZH_ACK_CLAUSE}(?:[\s，,、。！!；;]+{_ZH_ACK_CLAUSE})*[\s.!,;。！？，、]*$"
)


def _is_bare_sync_question(question, client):
    if question.excluded or _BIND.match(question.text):
        return False
    cmd = parse(question.text, client, transcript=True)
    return bool(cmd and cmd.pure and cmd.action == "sync")


def _is_pure_bare_sync_turn(turn, desktop: bool) -> bool:
    if turn.excluded or not turn.questions:
        return False
    client = "antigravity" if desktop else "codex"
    return all(_is_bare_sync_question(q, client) for q in turn.questions)


def _is_pure_ack_line(line: str) -> bool:
    return bool(_PURE_SYNC_ACK_EN.fullmatch(line) or _PURE_SYNC_ACK_ZH.fullmatch(line))


def _substantive_bare_sync(answers):
    body = "\n".join(a.text.strip() for a in answers if a.text and a.text != _OMITTED).strip()
    if not body:
        return False
    if len(body.encode("utf-8")) >= 160:
        return True
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    if not lines:
        return False
    if all(_is_pure_ack_line(ln) for ln in lines):
        return False
    return True


@dataclass
class Turn:
    questions: list[Event]
    answers: list[Event] = field(default_factory=list)
    end: Event | None = None
    issue: str = ""
    continuation: bool = False
    backfilled: bool = False
    task_start: list | None = None
    working: bool = False
    interleaved: bool = False
    background: set[str] = field(default_factory=set)
    children: set[str] = field(default_factory=set)  # Correlation, never a liveness claim.
    update: Event | None = None  # Last visible Codex progress, never an answer or a pin.
    handoffs: list = field(default_factory=list, compare=False, repr=False)  # Not a cursor.
    bare_sync_substantive: bool = False  # Preserved across answer slicing/replace().
    closed_by_user: bool = False  # A subsequent user turn started after this desktop turn with no open jobs.
    compact_placeholder: bool = False  # Reconstruct pre-focus signed pages with their exact offsets.
    segmented: bool = False  # A subsequent user turn or child-wake continuation moved current past this desktop segment.

    @property
    def ready(self):
        return bool(self.answers and self.end)

    @property
    def complete(self):
        return self.ready and not self.working and not self.issue

    @property
    def intact(self):
        return all(e.text != _OMITTED for e in self.questions + self.answers)

    @property
    def deliverable(self):
        # A DONE desktop response can precede another tool or a new question.
        # Never relax the Codex task boundary or promote an ambiguous stage.
        return self.complete or (self.ready and self.end.point[2] >= 0 and not self.issue and self.intact)

    @property
    def excluded(self):
        return any(q.excluded or excludes_turn(q.text) for q in self.questions)

    @cached_property
    def request(self):
        """Keep original questions for gates, pins and cursors, filter only the displayed request."""
        client = "codex" if self.questions[0].point[2] == -1 else "antigravity"
        if self.excluded:
            return None
        visible = []
        bare_sync = True
        for question in self.questions:
            cmd = parse(question.text, client, transcript=True)
            if question.compacted and self.answers:
                # Only the user's suffix is evidence. The checkpoint and the
                # original task are never a source of text for this field.
                if self.compact_placeholder:
                    return Event(question.point, "request", COMPACT_PLACEHOLDER, question.at, compacted=True)
                note = visible_text(compact_note(question.text) or "")
                label = f"[压缩时用户补充要求] {note}" if note else COMPACT_PLACEHOLDER
                visible.append(Event(question.point, "request", label, question.at, compacted=True))
                bare_sync = False
            elif not cmd or not cmd.pure:
                if visible and visible[0].compacted:
                    question = replace(question, text="[追加提问] " + question.text)
                visible.append(question)
                bare_sync = False
            elif cmd.action != "sync":
                bare_sync = False
        if visible:
            first = visible[0]
            merged_media = []
            for q in visible:
                for meta, src_point, orig_idx in q.media:
                    merged_media.append((replace(meta, index=len(merged_media) + 1), src_point, orig_idx))
            return Event(first.point, "request", "\n".join(q.text for q in visible), first.at,
                         delegated=any(q.delegated for q in visible), compacted=first.compacted,
                         media=tuple(merged_media))
        if bare_sync and not any(_BIND.match(q.text) for q in self.questions):
            if self.bare_sync_substantive or (
                self.answers and not self.working and not self.issue and _substantive_bare_sync(self.answers)
            ):
                first = self.questions[0]
                merged_media = []
                for q in self.questions:
                    for meta, src_point, orig_idx in q.media:
                        merged_media.append((replace(meta, index=len(merged_media) + 1), src_point, orig_idx))
                return Event(first.point, "request", "[同步]", first.at,
                             delegated=any(q.delegated for q in self.questions), media=tuple(merged_media))

    @property
    def control(self):
        return self.request is None

    @property
    def recoverable(self):
        """Visible, sealed messages only. The larger task may still be running."""
        return self.deliverable and self.shareable

    @property
    def shareable(self):
        return self.intact and not self.control and not any(_BIND.match(q.text) for q in self.questions)

    @property
    def previewable(self):
        """Only a verified, open parent task can contribute a provisional excerpt."""
        return (not self.end and not self.answers and not self.issue and self.shareable
                and not self.continuation and not self.request.compacted
                and bool(self.task_start or self.working or self.children or self.background)
                and all(not q.delegated for q in self.questions))


def _excluded_part(payload, meta):
    """The Codex adapter joins multiple user.text parts into a single message."""
    items = payload.get("content")
    kinds = meta.get("content_item_kinds")
    if not isinstance(items, list):
        return False
    for i, part in enumerate(items):
        if kinds is not None and (i >= len(kinds) or kinds[i] != "user.text"):
            continue
        if not isinstance(part, dict) or part.get("type") != "input_text":
            continue
        text = part.get("text")
        if not isinstance(text, str):
            continue
        fields = meta.get("content_item_metadata")
        origin = (fields[i].get("provenance") if isinstance(fields, list) and i < len(fields)
                  and isinstance(fields[i], dict) else None)
        if origin is not None and (not isinstance(origin, dict) or origin.get("type") != "user"):
            continue
        text = text.lstrip()
        if text.startswith("# Response annotations:") and any(
                excludes_turn(c) for c in codex._answers(text, "response-annotations", "annotation")):
            return True
        if excludes_turn(codex._user_text(text) if text.startswith("#") else text):
            return True
    return False


def _event(src, row, point, project):
    if src.provider == "antigravity":
        kind = row.get("type")
        if kind == "CHECKPOINT" and antigravity.compaction(row):
            return Event(point, "compact")
        if kind == "SYSTEM_MESSAGE" and (reset := antigravity.restart_notice(row)):
            return Event(point, "restart", reset)
        origin = antigravity.request_origin(row)
        if origin == "external":
            if kind == "USER_INPUT":
                raise ValueError(_GAP)
            return Event(point, "external")
        if kind in ("GENERIC", "SYSTEM_MESSAGE") and (task := antigravity.task_event(row, src.session, point[2])):
            return Event(point, *task)
        if origin == "user":
            role = "user"
        elif kind == "PLANNER_RESPONSE" and row.get("source") == "MODEL" and row.get("tool_calls"):
            if row.get("status") == "CANCELED":
                # Only an unambiguous single wait can leave sibling jobs intact.
                wait = (not row.get("error") and not row.get("truncated_fields") and
                        row["tool_calls"] in ([{"name": "wait"}], [{"name": "wait", "args": {}}]))
                return Event(point, "cancel", "wait" if wait else "")
            if row.get("status") == "ERROR":
                return Event(point, "abort")
            return
        elif kind == "PLANNER_RESPONSE" and answer_shape(row, True) is False:
            raise ValueError(_GAP)
        elif kind == "PLANNER_RESPONSE" and row.get("source") == "MODEL":
            role = "assistant"
        elif kind == "ERROR_MESSAGE":
            if row.get("status") == "DONE" and row.get("source") == "SYSTEM" and not row.get("truncated_fields"):
                return Event(point, "retry")
            return Event(point, "abort")
        else:
            return
        if row.get("status") not in ("DONE", "ERROR", "CANCELED"):
            return Event(point, "pending")
        if row["status"] == "CANCELED":
            return Event(point, "cancel")
        if role == "assistant" and row["status"] == "ERROR" and not row.get("truncated_fields"):
            return Event(point, "retry")
        if row.get("error") or row.get("status") != "DONE":
            return Event(point, "abort")
        # A successful wait may contain only accounting fields. Keep its
        # physical position for pre-upgrade cursors, never read hidden fields.
        if role == "assistant" and not any(row.get(k) for k in ("truncated_fields", "images", "media", "attachments")):
            if row.keys() <= _WAIT_FIELDS:
                return Event(point, "blank", _OMITTED)
            if isinstance(row.get("content"), str) and not row["content"].strip():
                return
        msg, turn = antigravity.parse(row), ""
    else:
        p = row.get("payload")
        if not isinstance(p, dict):
            return
        kind = row.get("type")
        if kind == "turn_context" and "cwd" in p:
            cwd = canonical(pages.workspace(p["cwd"], src.host))
            if not project.permits_context(src.workspace, cwd):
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
            return Event(point, "user", "[Codex 桌面委托，未共享工具正文]", turn=meta["turn_id"], delegated=True)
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
                if not any(k in ("user.text", "user.image", "input_image", "local_image") for k in kinds):
                    return
                # Older logs may not annotate the parts. An explicit unknown
                # author must never turn into a citation for a user statement.
                fields = meta.get("content_item_metadata", [])
                if not isinstance(fields, list):
                    raise ValueError(_GAP)
                for label, field in zip(kinds, fields):
                    if (label in ("user.text", "user.image", "input_image", "local_image")
                            and isinstance(field, dict) and "provenance" in field):
                        author = field["provenance"]
                        if not isinstance(author, dict) or author.get("type") not in ("user", "system"):
                            raise ValueError(_GAP)
        elif role == "assistant" and answer_shape(row, False) is False:
            raise ValueError(_GAP)
        elif role != "assistant" or p.get("phase") != "final_answer" or p.get("tool_calls"):
            return
        msg, turn = codex.parse(row, keep_trailer=True), meta.get("turn_id", "")
        if msg and msg.receipt and not msg.body:
            return Event(point, "trailer", turn=turn, receipt=msg.receipt)
        if not msg and role == "user" and not meta:
            return  # Legacy harness envelope.
    # Keep the boundary even if a payload cannot be shown. Never attach its
    # answer to an earlier, readable prompt.
    text = visible_text(msg.body) if msg else ""
    excluded = False
    if role == "user":
        # Unparsed fields may only suppress a turn. Keep the original pin digest.
        if src.provider == "codex":
            excluded = _excluded_part(p, meta)
        elif isinstance(raw := row.get("content"), str):
            # A comment may precede the request, including an opt-out marker.
            if raw.lstrip().startswith("Comments on artifact URI:"):
                excluded = excludes_turn(raw.partition("<USER_REQUEST>")[2])
            elif not text:
                excluded = excludes_turn(raw.lstrip().removeprefix("<USER_REQUEST>"))
        if not text and msg:
            excluded = excluded or excludes_turn(msg.body)
    ev_media = ()
    if msg and msg.media:
        if project is not None:
            roots = media_mod.allowed_roots(
                project.homes[src.host], src.provider, src.session, project.roots, foreign_roots=project.foreign_roots
            )
            extractor = antigravity.extract_media if src.provider == "antigravity" else codex.extract_media
            raw_atts = extractor(row)
            enriched = []
            for m in msg.media:
                csha = ""
                if 1 <= m.index <= len(raw_atts) and raw_atts[m.index - 1].get("kind") == "file":
                    csha = media_mod.safe_file_sha256(raw_atts[m.index - 1], roots=roots) or ""
                enriched.append((replace(m, content_sha256=csha) if csha else m, point, m.index))
            ev_media = tuple(enriched)
        else:
            ev_media = tuple((m, point, m.index) for m in msg.media)
    return Event(point, role, text or _OMITTED, msg.timestamp if msg else "", turn, excluded,
                 receipt=msg.receipt if msg else "", media=ev_media)


def _pages(src):
    return src.pages or (Page(src.path),)


# Only these Codex records are completely described for this reader by their
# two type fields. Never cache a workspace, task boundary, rollback or message.
_HEADER_ONLY = (("compacted", None), ("event_msg", "item_completed"), ("event_msg", "token_count"),
                ("response_item", "reasoning"), ("response_item", "custom_tool_call"),
                ("response_item", "custom_tool_call_output"))


def _row(fd, page, number, end, desktop, *, full=False):
    pos = fd.tell()
    line = fd.readline(min(end - pos, _MAX + 1))
    if not line or len(line) > _MAX:
        raise ValueError(_GAP)
    if not line.endswith(b"\n"):
        return None
    # A growing log can require another pass over hundreds of MB. Recheck
    # every byte, but decode large, identical headers once per request.
    digest = hashlib.sha256(os.fsencode(rollout.logical(page.path).name) + b"\0")
    digest.update(line)
    key = digest.digest()
    tag = key[:16].hex()
    cache = snapshot.header_cache() if not full and not desktop and len(line) >= 4096 else None
    if cache is not None and key in cache:
        kind, item = cache[key]
        return {"type": kind, "payload": {"type": item}}, [number, pos, -1, tag]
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
    if cache is not None and len(cache) < 8192 and isinstance(data.get("payload"), dict):
        shape = (data.get("type"), data["payload"].get("type"))
        for header in _HEADER_ONLY:
            if shape == header:
                cache[key] = header
                break
    return data, [number, pos, step, tag]


def verified_record(src, point, *, full=False):
    n, pos, step, _ = point
    chain = _pages(src)
    if n >= len(chain) or (src.step_count is not None and step >= src.step_count):
        raise Superseded
    page = chain[n]
    with rollout.open_log(page.path) as fd:
        info = os.fstat(fd.fileno())
        end = page.end if page.end is not None else info.st_size
        if (pos >= end or info.st_nlink != 1 or (full and page.path.resolve() != page.path)
                or (end > info.st_size and not rollout.compressed(page.path))):
            raise Superseded
        fd.seek(pos)
        desktop = src.provider == "antigravity"
        row = _row(fd, page, n, end, desktop, full=True) if full else _row(fd, page, n, end, desktop)
        if not row or row[1] != point:
            raise Superseded
        return row


def _verify(src, point, project):
    return _event(src, *verified_record(src, point), project)


def _fallback_tools(row):
    """Only a completed, known tool dispatch can account for trailing result slots."""
    calls = row.get("tool_calls")
    if (row.get("type") == "PLANNER_RESPONSE" and row.get("source") == "MODEL"
            and row.get("status") == "DONE" and not row.get("error") and not row.get("truncated_fields")
            and isinstance(calls, list) and 1 <= len(calls) <= 8 and all(
                isinstance(c, dict) and c.get("name") in ("run_command", "read_file") for c in calls)):
        return calls
    return []


def scan(src, project, start=None, *, anchoring=False, attempts=READ_ATTEMPTS, compactions=False, routing_only=False,
         indexed_answers=None, until_complete=None, fallback=False, activity=False, preview=None, trace=None,
         observed=None, incoming=False):
    """Read a verified tail. Only a separate, already routed Codex receipt check may stop early."""
    desktop = src.provider == "antigravity"
    events, pending = [], False
    stopped = False
    last_verified = None
    update = question = None
    launches = set()
    last_step = -1
    results_through = -1
    first = start[0] if start else 0
    if first >= len(_pages(src)):
        raise Superseded
    for n, page in enumerate(_pages(src)):
        if n < first:
            continue
        with rollout.open_log(page.path) as fd:
            info = os.fstat(fd.fileno())
            end = info.st_size if page.end is None else page.end
            if (info.st_nlink != 1 or page.path.resolve() != page.path
                    or (end > info.st_size and not rollout.compressed(page.path))):
                raise ValueError(_GAP)
            if observed is not None:
                # The live tail can grow while we traverse older sealed pages.
                # Compare against the file we opened, including that growth.
                observed[page.path] = info
            offset = start[1] if start and n == first else 0
            if offset and offset >= end:
                raise Superseded
            fd.seek(offset)
            lines = 0
            while fd.tell() < end:
                row = (_row(fd, page, n, end, desktop) if trace is None else
                       _row(fd, page, n, end, desktop, full=True))
                if row is None:
                    if trace is not None:
                        raise GrowingLog("日志末行尚未写完")
                    pending = True
                    break
                lines += 1
                data, point = row
                if start and n == first and lines == 1 and point != start:
                    raise Superseded
                if desktop:
                    step = point[2]
                    contiguous = step == last_step + 1
                    if fallback:
                        result_slot = (contiguous and step <= results_through and data.get("type") == "GENERIC"
                                       and data.get("source") == "MODEL" and data.get("status") == "DONE"
                                       and not data.get("tool_calls") and not data.get("error")
                                       and not data.get("truncated_fields"))
                        if not result_slot:
                            results_through = step + len(_fallback_tools(data)) if step < src.step_count else -1
                    if launches and (not contiguous or data.get("type") != "GENERIC"):
                        launches.clear()
                    last_step = step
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
                        # A published parallel call may leave several private
                        # result slots just ahead of the metadata. Cross only
                        # those slots and the running CLI, never a new author.
                        if fallback and contiguous and events and events[-1].kind in ("user", "working"):
                            if result_slot:
                                continue
                            if fd.tell() == end:
                                calls = _fallback_tools(data)
                                if len(calls) == 1 and calls[0]["name"] == "run_command":
                                    continue
                        if not (anchoring and (hidden or tool and data.get("source") == "MODEL")):
                            pending = True
                        continue
                elif data.get("type") == "session_meta":
                    if not codex.header_matches(src, page if src.pages else None, data.get("payload")):
                        raise ValueError("分页链归属已更改")
                elif compactions and isinstance(data.get("payload"), dict):
                    # A Codex lifecycle record is a boundary, not a source of summary text.
                    # An Antigravity CHECKPOINT alone does not prove compaction.
                    if (data.get("type") == "compacted" or
                            data.get("type") == "event_msg" and data["payload"].get("type") == "context_compacted"):
                        events.append(Event(point, "compact"))
                if routing_only:
                    # Check workspace switches and rollbacks without extracting
                    # user/assistant text or retaining events from the recipient.
                    if data.get("type") in ("turn_context", "event_msg"):
                        boundary = _event(src, data, point, project)
                        if not desktop and boundary and boundary.kind in ("start", "end"):
                            # Reuse the latest task boundary even across pages and large attachments.
                            last_verified = point
                    if desktop and compactions:
                        last_verified = point
                        if antigravity.compaction(data):
                            events.append(Event(point, "compact"))
                    continue
                link = None
                if desktop:
                    link = antigravity.child_event(data, src.children, step, launches)
                if desktop and preview and antigravity.saw_preview(data, preview):
                    item = Event(point, "preview")
                elif link:
                    item = Event(point, *link)
                elif desktop and indexed_answers is not None and point[1] in indexed_answers:
                    # Search needs only ownership. Its revalidated index already
                    # identifies the visible answers and supplies their text.
                    ans_text = indexed_answers[point[1]] if isinstance(indexed_answers, dict) else ""
                    item = Event(point, "assistant", ans_text)
                else:
                    item = _event(src, data, point, project)
                if item:
                    update = None
                    question = item if item.kind == "user" else None
                    events.append(item)
                    if (until_complete and not desktop and item.kind == "end" and point != start
                            and until_complete(item.turn)):
                        stopped = True
                        break
                elif (activity and not desktop and question
                      and data.get("type") == "response_item" and isinstance(data.get("payload"), dict)
                      and data["payload"].get("phase") == "commentary"):
                    # Only parse the last candidate if the task is still open at EOF.
                    update = data, point
                elif (incoming and data.get("type") == "response_item"
                      and isinstance(data.get("payload"), dict) and data["payload"].get("name") == "send_message_to_thread"):
                    # Reuse the verified receiver envelope in this very scan. No
                    # other tool output, sender transcript or cached search hit.
                    from .adapters.trace import handoff_preview
                    if mark := handoff_preview(data, point):
                        events.append(mark)
                elif (desktop and events and events[-1].kind in ("user", "assistant", "blank") and data.get("tool_calls")
                      and data.get("type") == "PLANNER_RESPONSE" and data.get("source") == "MODEL"):
                    # A visible plan followed by tool calls is still in progress.
                    events.append(Event(point, "working"))
                if trace is not None and (mark := trace(data, point)):
                    # Keep marks on the rewind stack without displacing working
                    # boundaries or labelling progress as a final answer.
                    events.append(mark)
            if not stopped and page.end is not None and (pending or (not offset and lines != page.lines)):
                raise ValueError("分页边界不一致")
            after = page.path.stat()
            if ((info.st_ino, info.st_size, info.st_ctime_ns) !=
                    (after.st_ino, after.st_size, after.st_ctime_ns)):
                if info.st_ino == after.st_ino and info.st_size < after.st_size:
                    if attempts <= 1:
                        raise GrowingLog("对端日志正在写入，请重试")
                    return scan(src, project, start, anchoring=anchoring, attempts=attempts-1,
                                compactions=compactions, routing_only=routing_only, indexed_answers=indexed_answers, trace=trace,
                                until_complete=until_complete, fallback=fallback, activity=activity, preview=preview,
                                observed=observed, incoming=incoming)
                raise ValueError("对端日志正在写入，请重试")
            if stopped:
                break
    if last_verified:
        events.append(Event(last_verified, "checked"))
    if update and not pending:
        raw, point = update
        meta = raw["payload"].get("internal_chat_message_metadata_passthrough")
        if (isinstance(meta, dict) and question.turn and question.turn == meta.get("turn_id")
                and (msg := codex.parse(raw, commentary=True)) and msg.role == "assistant"
                and not msg.receipt and (body := visible_text(msg.body))):
            events.append(Event(point, "commentary", body, msg.timestamp, question.turn))
    for i, event in enumerate(events):
        if event.kind == "pending":
            return events[:i], True
    return events, pending


def group(events, desktop, *, resumed=False, keep_blank=None, legacy=False, hold=None, launches=None,
          detached=None, verified_failures=None):
    turns = []
    current = None
    started = None
    receipt = False
    receipt_source = None
    suppressed_owner = None
    unresolved = None
    owners = {}
    latest = {}
    siblings = set()
    returned_at = None
    closed = None
    after_failure = False
    for ev in events:
        if ev.kind == "trace":
            # Keep the object until the turn closes. Later steering can still exclude it.
            if current and not receipt:
                if desktop or (started and started.turn and ev.turn == started.turn):
                    ev.owner = current
                    if not desktop and ev.parts and ev.parts[0].role == "handoff":
                        current.handoffs.extend(ev.parts)
            continue
        if ev.kind == "failed_child":
            after_failure = ev.text in owners
            ev = replace(ev, kind="wake" if after_failure else "external")
            if verified_failures is not None and ev.kind == "wake":
                verified_failures.add(ev.point[1])
        elif ev.kind in ("user", "external", "restart", "wake", "cancel", "abort"):
            # A sibling's normal return starts a different follow-up.
            after_failure = False
        if ev.kind == "compact":
            if desktop and current and not current.ready:
                q = current.questions[0]
                cmd = parse(q.text, "antigravity", transcript=True)
                if cmd and cmd.action == "compact":
                    current.questions[0] = replace(q, compacted=True)
            continue
        if ev.kind in ("user", "wake", "external", "abort", "retry", "cancel"):
            closed = None
            unresolved = None
        if ev.kind == "blank":
            # Older deliveries signed the omission marker. Recreate it only
            # when verifying such a range or locating its existing cursor.
            if not legacy and ev.point != keep_blank:
                continue
            ev = replace(ev, kind="assistant")
        if ev.kind == "start":
            if current and not current.ready:
                current.issue = "上轮中断"
            started, current, suppressed_owner, receipt_source = ev, None, None, None
        elif ev.kind == "restart":
            suppressed_owner = None
            # A lifecycle notice neither asks a question nor reopens a closed
            # conversation. Retire the stopped jobs, keeping the live request.
            if current and current.complete and not (current.children or current.background):
                if detached is not None and not receipt and current.recoverable:
                    closed = current.questions[0].point, ev.point
                receipt = True
                receipt_source = "restart"
            elif not receipt:
                receipt_source = None
            for job in list(owners):
                if ev.text == "all" or not job.startswith(("child:", "unverified:")):
                    owner = owners.pop(job)
                    owner.background.discard(job)
                    owner.children.discard(job)
            if ev.text == "all":
                siblings.clear()
                unresolved = None
            if current:
                current.background.clear()
                if ev.text == "all":
                    current.children.clear()
        elif ev.kind == "external":
            # An out-of-band request ends attribution to the previous question.
            if current and not current.complete:
                current.issue = "外部消息中断，后续答复归属不明"
                current.working = False
            started, current, suppressed_owner, receipt_source = None, None, None, None
            owners.clear()
            latest.clear()
            siblings.clear()
        elif ev.kind == "user":
            suppressed_owner = None
            if started and ev.turn and started.turn and ev.turn != started.turn:
                raise ValueError(_GAP)
            interleaved = False
            if desktop and current and ev.text.startswith("/compact") and current.excluded:
                ev = replace(ev, excluded=True)
            if (desktop and current and (current.working or current.background or current.children)
                    and not current.issue and not ev.excluded):
                cmd = parse(ev.text, "antigravity", transcript=True)
                if cmd and cmd.action in ("sync", "recover", "fill"):
                    if cmd.pure:
                        # A receipt while a task is in flight is not a new
                        # answer owner. Preserve any opt-out on the original.
                        current.interleaved = True
                        # A background notification will reopen the task. Do
                        # not mistake a command acknowledgement for its result.
                        receipt = bool(current.background or current.children)
                        receipt_source = "sync" if receipt else None
                        continue
                    interleaved = True
                    if not current.ready and not (resumed and len(turns) == 1):
                        siblings.clear()
                        current.questions.append(ev)
                        current.interleaved = True
                        receipt = False
                        receipt_source = None
                        continue
                    # Never change the request/digest of an already visible answer.
                    if current.excluded:
                        ev = replace(ev, excluded=True)
                    if current.ready:
                        current.end.progress = True
                    current.working = False
            siblings.clear()
            receipt = False
            receipt_source = None
            if (not desktop and current and not current.end
                    and (started or ev.turn and ev.turn == current.questions[0].turn)):
                current.questions.append(ev)
            else:
                if current:
                    if (not current.ready and not current.children
                            and not current.background and not current.continuation):
                        current.issue = current.issue or "前一请求无可见答复"
                    if desktop:
                        current.segmented = True
                        if not current.children and not current.background:
                            current.closed_by_user = True
                current = Turn([ev], task_start=started.point if started else None, interleaved=interleaved)
                turns.append(current)
        elif current:
            if ev.kind == "wake":
                siblings.clear()
                launch = owners.get(ev.text)
                if not launch:
                    receipt = True
                    receipt_source = "unknown_wake"
                    suppressed_owner = None
                    continue
                # Launch identity proves attribution. A sibling's answer may
                # already have continued this question in a newer segment.
                root = tuple(launch.questions[0].point)
                owner = latest.get(root, launch)
                # A notification alone cannot make a pre-bind, private or
                # cancelled task part of a later public question.
                if launch.issue or owner.issue or owner.excluded or current.excluded:
                    owner.children.discard(ev.text)
                    owner.background.discard(ev.text)
                    receipt = True
                    receipt_source = "foreign_wake"
                    suppressed_owner = owner
                    continue
                if ev.text.startswith("unverified:"):
                    # This is never a verified return. Only an actual suppressed
                    # parent answer can make an incremental read pause here.
                    unresolved = owner, ev.text.partition(":")[2]
                    receipt = True
                    receipt_source = "foreign_wake"
                    suppressed_owner = owner
                    continue
                suppressed_owner = None
                if owner.ready:
                    owner.end.progress = True
                if current is not owner and not ev.text.startswith("child:"):
                    # A background command finishing during a different user
                    # task is not proof that the parent switched questions.
                    owner.background.discard(ev.text)
                    current.interleaved = True
                    continue
                if current is not launch and ev.text.startswith("child:"):
                    # Use a separate continuation in answer order. Appending
                    # to the older row could rewind a newer delivery cursor.
                    if desktop:
                        current.segmented = True
                    current = Turn(list(owner.questions), continuation=owner.ready or owner.continuation,
                                   interleaved=owner.interleaved or current.interleaved,
                                   children=owner.children.copy(), background=owner.background.copy())
                    turns.append(current)
                    latest[root] = current
                    owners[ev.text] = current
                current.children.discard(ev.text)
                current.background.discard(ev.text)
                siblings = current.children.copy() if ev.text.startswith("child:") else set()
                returned_at = ev.point[:2]
                current.working = True
                receipt = False
                receipt_source = None
                continue
            if receipt and ev.kind not in ("abort", "retry", "cancel"):
                if closed and ev.kind == "assistant" and ev.text != _OMITTED:
                    detached(*closed, ev)
                if unresolved and ev.kind == "assistant" and hold and hold(*unresolved, ev):
                    turns.append(Turn(list(unresolved[0].questions), issue=WAITING_CHILD))
                    break
                continue
            if ev.kind == "candidate":
                if hold:
                    owners[ev.text] = current
                    current.children.add(ev.text)
                continue
            if ev.kind in ("spawn", "task"):
                if launches is not None and ev.kind == "spawn":
                    # Only a unique dispatch can identify the launch question.
                    cid = ev.text.removeprefix("child:")
                    launches[cid] = current if cid not in launches else None
                active = current.children if ev.kind == "spawn" else current.background
                active.add(ev.text)
                siblings.discard(ev.text)
                owners[ev.text] = current
                continue
            expected = current.questions[0].turn or (started.turn if started else "")
            if ev.turn and expected and expected != ev.turn:
                raise ValueError("轮次归属不一致，未推进读取位置")
            if ev.kind == "commentary":
                if not desktop and started and started.turn and started.turn == ev.turn:
                    current.update = ev
            elif ev.kind == "trailer":
                # A split final marker can only finish an existing visible
                # answer in this same task. It is never an answer by itself.
                if (ev.turn and current.answers and current.answers[-1].turn == ev.turn
                        and current.answers[-1].point[:2] > current.questions[-1].point[:2]):
                    current.answers[-1] = replace(current.answers[-1], receipt=ev.receipt)
            elif ev.kind == "working":
                current.working = True
            elif ev.kind == "assistant":
                if after_failure:
                    ev = replace(ev, after_failure=True)
                # Antigravity can retry after a provider error in this same
                # user turn. Only a later visible answer can close the retry.
                if desktop and current.issue == "对端错误或中断" and ev.text != _OMITTED:
                    current.issue = ""
                current.working = False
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
                        a.text for a in current.answers), last.at, last.turn, receipt=last.receipt)]
                current, started = None, None
            elif ev.kind in ("abort", "retry", "cancel"):
                if receipt and receipt_source == "restart":
                    siblings.clear()
                    receipt = True
                    continue
                if receipt and receipt_source == "unknown_wake":
                    siblings.clear()
                    receipt = True
                    if ev.kind == "cancel" and (current.children or current.background):
                        owners = {job: o for job, o in owners.items()
                                  if o.questions[0] is not current.questions[0]}
                        current.children.clear()
                        current.background.clear()
                        current.working = False
                        if not current.ready:
                            current.issue = "对端错误或中断"
                    continue
                if receipt and receipt_source == "foreign_wake" and isinstance(suppressed_owner, Turn):
                    target = suppressed_owner
                    siblings.clear()
                    had_issue = bool(target.issue)
                    if target.ready and not target.excluded and not had_issue:
                        if ev.kind != "retry" or legacy:
                            target.background.clear()
                            target.children.clear()
                            owners = {job: o for job, o in owners.items()
                                      if o.questions[0] is not target.questions[0]}
                        receipt = True
                        continue
                    target.issue = "对端错误或中断"
                    if ev.kind != "retry" or target.excluded or legacy or had_issue:
                        target.background.clear()
                        target.children.clear()
                        if not target.excluded:
                            owners = {job: o for job, o in owners.items()
                                      if o.questions[0] is not target.questions[0]}
                    receipt = True
                    continue
                if ev.kind == "cancel":
                    # A parent cancellation retires every return path for this
                    # question. A single cancelled wait after a visible stage
                    # can retain only previously dispatched, pending siblings.
                    keep = (siblings & current.children if ev.text == "wait" and siblings and current.ready
                            and current.end.point[:2] > returned_at and current.end.text != _OMITTED
                            and not (current.issue or legacy) else set())
                    owners = {job: owner for job, owner in owners.items()
                              if owner.questions[0] is not current.questions[0] or job in keep}
                    if keep:
                        current.working = False
                        current.end.progress = True
                        current.children = keep
                        current.background.clear()
                        # Isolate the interrupted wait from its sealed answer.
                        current = Turn(list(current.questions))
                        turns.append(current)
                    receipt = True  # Stray output cannot reverse an explicit cancellation.
                siblings.clear()
                current.issue = "对端错误或中断"
                # A native provider error may be retried within this request.
                # The issue blocks returns until a visible parent answer clears
                # it. Cancellation, a new question or a receipt cannot do so.
                if ev.kind == "retry" and not receipt and not legacy:
                    for job in current.children | current.background:
                        owners[job] = current
                    continue
                for job in current.children | current.background:
                    owners.pop(job, None)
                current.background.clear()
                current.children.clear()
                if not desktop:
                    current, started = None, None
    if desktop:
        for g in turns:
            for a in g.answers:
                if a is not g.end or g.working or g.background or g.children:
                    a.progress = True
    for g in turns:
        if (_is_pure_bare_sync_turn(g, desktop) and g.answers
                and (not g.working or g.closed_by_user or g.segmented)
                and not g.issue and _substantive_bare_sync(g.answers)):
            g.bare_sync_substantive = True
            g.__dict__.pop("request", None)
    return turns


def _pin(turn):
    """Freeze the exact set of questions and answers, including merged final blocks."""
    digest = hashlib.sha256()
    for event in turn.questions + turn.answers:
        digest.update(json.dumps(event.point).encode())
        digest.update(hashlib.sha256(event.text.encode()).digest())
    return dict(question=turn.questions[0].point, end=turn.end.point, digest=digest.hexdigest())


def anchor(src, project, *, backfill=0, live=False, measure=False):
    events, pending = scan(src, project, anchoring=True)
    turns = group(events, src.provider == "antigravity")
    if pending or not turns or events[-1].kind == "start":
        raise ValueError("本轮用户输入尚未完整落盘，请稍后重试绑定")
    # Keep the 1.1 gate intact. A live binding prompt may already have a
    # visible plan response, but the user did not ask to share that prompt.
    # A late worker return can follow a different, newer user request.
    first = max(turns, key=lambda g: g.questions[0].point[:2])
    start = first.questions[0].point
    pins = []
    count = size = 0
    if backfill:
        for g in reversed(turns):
            if ((not g.complete and not (g.closed_by_user and g.deliverable))
                    or not g.recoverable or (live and g.questions[0].point == start)):
                continue
            if measure:
                count += 1
                size += sum(len(e.text.encode()) for e in (g.request, *g.answers))
            if len(pins) < backfill:
                first = g
                pins.append(_pin(g))
                if len(pins) == backfill and not measure:
                    break
    # Starting at the question alone would split untagged follow-up inputs
    # inside the same Codex task, possibly exposing part of the binding turn.
    prior = dict(turns=count, bytes=size, pinned=len(pins)) if count else None
    return start, pins[::-1], first.task_start, prior


def _pinned(groups, pins, cursor):
    """Only restore the exact approved records, never intervening or later text."""
    ends = {tuple(p["end"]) for p in pins}
    # Codex seals a turn with a separate task_complete. Antigravity may
    # append a later answer after the one that the binding originally pinned.
    by_end = {tuple(g.end.point): g for g in groups if g.end and tuple(g.end.point) in ends}
    for g in groups:
        if g.end and g.end.point[2] >= 0:
            by_end.update((tuple(a.point), g) for a in g.answers if tuple(a.point) in ends)
    selected = []
    for pin in pins:
        g = by_end.get(tuple(pin["end"]))
        if not g or not g.ready:
            raise Superseded
        # A late Antigravity reply to a pre-bind question is outside the grant.
        if g.end.point != pin["end"]:
            answers = [a for a in g.answers if a.point[:2] <= pin["end"][:2]]
            if not answers or answers[-1].point != pin["end"]:
                raise Superseded
            g = replace(g, answers=answers, end=answers[-1])
        if _pin(g) != pin:
            raise Superseded
        if cursor:
            if cursor["question"] != pin["question"] or cursor["end"] != pin["end"]:
                continue
            if cursor["answer"] != g.answers[-1].point:
                raise Superseded
            cursor = None
            continue
        selected.append(replace(g, backfilled=True, working=False))
    if cursor:
        raise Superseded
    return selected


def _window(src, project, endpoint, cursor, before_compact, history, *, keep_blank=None, legacy=False,
            hold=None, detached=None, activity=False, observed=None):
    """Only a validated full-history recovery can bypass the incremental gate."""
    start = endpoint["start"]
    pins = endpoint.get("backfill", [])
    boundary = min((pin["question"] for pin in pins), default=start)
    first = endpoint.get("task_start", boundary)
    events, pending = scan(src, project, None if history else first, compactions=before_compact,
                           activity=activity, observed=observed,
                           incoming=activity and src.provider == "codex" and endpoint.get("history") and not src.desktop_created)
    groups = group(events, src.provider == "antigravity", keep_blank=keep_blank, legacy=legacy,
                   hold=hold, detached=detached)
    if not history:
        gate = next((i for i, g in enumerate(groups) if g.questions[0].point == start), None)
        if gate is None:
            raise Superseded
        prior = _pinned(groups, pins, cursor) if pins else []
        groups = prior + [g for g in groups[gate:] if g.questions[0].point[:2] > start[:2]
                          or endpoint["include"] and g.questions[0].point == start]
    if before_compact:
        last = next((e for e in reversed(events) if e.kind == "compact"), None)
        if not last or not history and last.point[:2] <= boundary[:2]:
            return None, pending
        groups = [g for g in groups if g.end and g.end.point[:2] < last.point[:2]]
    return groups, pending


def read(src, project, endpoint, cursor=None, *, before_compact=False, history=False, incremental=False,
         after_restart=None, observed=None):
    """Regular reads stay after the gate except for individually pinned old turns."""
    if not endpoint or cursor and (before_compact or history):
        raise ValueError("需要有效的绑定，增量读取不能扩展历史范围")
    def missing(owner, child, answer):
        start = endpoint["start"]
        question = owner.questions[0].point
        eligible = (not owner.control) or (
            _is_pure_bare_sync_turn(owner, True) and _substantive_bare_sync([answer])
        )
        return (eligible and (question[:2] > start[:2] or endpoint["include"] and question == start)
                and (not cursor or answer.point[:2] > cursor["end"][:2])
                and identity.retry_child(project.homes[src.host], src.session, child))

    hold = missing if incremental and src.provider == "antigravity" else None

    def separate(question, notice, answer):
        # A closed question is a lower bound only, never the owner of this reply.
        start = endpoint["start"]
        if ((question[:2] > start[:2] or endpoint["include"] and question == start)
                and (not cursor or answer.point[:2] > cursor["end"][:2])):
            after_restart.append((notice, answer))

    detached = separate if after_restart is not None and endpoint.get("history") and src.provider == "antigravity" else None
    if not cursor or (endpoint.get("backfill") and cursor["question"][:2] <= endpoint["start"][:2]):
        try:
            return _window(src, project, endpoint, cursor, before_compact, history, hold=hold,
                           detached=detached, activity=incremental, observed=observed)
        except Superseded:
            if cursor:
                raise
            raise ValueError("绑定起点或回填内容已失效，请核对后用 bind --restart 重设") from None
    start = endpoint["start"]
    desktop = src.provider == "antigravity"
    gate = _verify(src, start, project)
    if not gate or gate.kind != "user":
        raise Superseded
    if cursor["question"][:2] < start[:2] or (not endpoint["include"] and cursor["question"] == start):
        raise Superseded
    question = _verify(src, cursor["question"], project)
    if not question or question.kind != "user":
        raise Superseded
    if cursor["answer"] != cursor["end"]:
        answer = _verify(src, cursor["answer"], project)
        if not answer or answer.kind != "assistant":
            raise Superseded
    mixed = desktop and cursor.get("revisit") is True
    tail, pending = scan(src, project, cursor["question"] if mixed else cursor["end"],
                         activity=incremental, observed=observed,
                         incoming=incremental and not desktop and endpoint.get("history") and not src.desktop_created)
    if not tail or (not mixed and (tail[0].point != cursor["end"] or tail[0].kind not in ("assistant", "end", "blank"))):
        raise Superseded
    if desktop:
        # An asynchronous completion can follow a visible reply with no new
        # user message. Reuse the original question only for that continuation.
        wakes = {e.text for e in tail if e.kind == "wake"}
        restart = any(e.kind in ("restart", "failed_child") for e in tail)
        if wakes or mixed or restart:
            # A continuation needs the same merged question as the original
            # delivery. Reconstruct only this task, keeping the range digest
            # consistent with replay and fill without storing prompt text.
            if restart or wakes and (not mixed or wakes.difference(e.text for e in tail if e.kind in ("spawn", "task"))):
                # A new notification can refer to a launch before the most
                # recent question. A restart also needs the original task's
                # completion state. Recheck only the authorized window.
                turns, pending = _window(src, project, endpoint, None, False, False,
                                         keep_blank=cursor["end"], hold=hold, detached=detached)
            else:
                turns = group(tail, True, keep_blank=cursor["end"], hold=hold)
            stop = next(((i, j) for i, t in enumerate(turns) if t.questions[0].point == cursor["question"]
                         for j, a in enumerate(t.answers) if a.point == cursor["end"]), None)
            if stop is None:
                raise Superseded
            i, j = stop
            turns = turns[i:]
            if turns[0].answers and _is_pure_bare_sync_turn(turns[0], True) and _substantive_bare_sync(turns[0].answers):
                turns[0].bare_sync_substantive = True
                turns[0].__dict__.pop("request", None)
            del turns[0].answers[:j+1]
        else:
            turns = group([question, *tail[1:]], True, resumed=True)
            if turns and turns[0].questions[0].point == cursor["question"] and _is_bare_sync_question(question, "antigravity"):
                turns[0].bare_sync_substantive = True
                turns[0].__dict__.pop("request", None)
        if turns[0].answers or turns[0].issue == "对端错误或中断":
            turns[0].continuation = True
        else:
            # A tool after the delivered answer is positive evidence of more
            # work, even before a new visible response exists.
            pending |= len(turns) == 1 and bool(turns[0].working or turns[0].background)
            turns.pop(0)
        return turns, pending
    return group(tail[1:], False), pending
