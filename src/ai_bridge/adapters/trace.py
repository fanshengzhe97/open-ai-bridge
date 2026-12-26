"""Explicit, ephemeral work history. Never read thinking, replacement histories or media."""
from collections import Counter
from dataclasses import dataclass
import hashlib
import heapq
import json
from operator import itemgetter
import re

from . import antigravity, codex, pages
from ..commands import excludes_turn
from ..privacy import clip, visible_text

_NAME = re.compile(r"[A-Za-z_][\w.:-]{0,119}", re.ASCII)
# An agent dispatch can contain another chat's history. The corresponding
# report already has its own, separately checked worker grant.
_MESSAGES = {"invoke_subagent", "manage_subagents", "send_message", "send_message_to_thread",
             "create_thread", "spawn_agent", "followup_task", "wait_agent", "untrusted_input",
             "request_user_input_async", "send_message_to_user_async", "new_conversation",
             "read_conversation", "get_conversation", "list_conversations", "read_thread"}
_PRIVATE = re.compile(
    r"\[AI-BRIDGE-RECALL\]|<ai_bridge_context\b|(?:<!--tb:|\[同步-[a-f0-9]{8}\])|"
    r"(?:collaboration|codex_app|agentapi)[._ ]+(?:send|list|spawn|wait|read|get|create)|"
    r"(?:^|\n)(?:# AGENTS\.md instructions|# Response annotations:|Message Type: )|"
    r"<(?:system_message|private_reasoning|think(?:ing)?|reasoning|codex_delegation|subagent_notification|"
    r"additional_metadata|user_request|developer|app-context|environment_context)\b|"
    r'["\x27](?:encrypted_content|thinking|reasoning|private_reasoning|internal_chat_message_metadata_passthrough)'
    r'["\x27]\s*:|["\x27](?:type|role)["\x27]\s*:\s*["\x27](?:reasoning|private_reasoning|thinking|'
    r'response_item|turn_context|system|developer|analysis)["\x27]|\bdata:[\w./+-]+;base64,|'
    r"\brollout-[^\s/]*\.jsonl|\btranscript(?:_full)?\.jsonl|\.codex/(?:sessions|archived_sessions)/|"
    r"\.gemini/antigravity/(?:brain|conversations)/|\.ai-shared/(?:data|memory)/|"
    r"(?:\.codex/auth\.json|\.gemini/[^ \n\"']*oauth|\.ssh/id_(?:rsa|ed25519)|\.netrc\b|\.aws/credentials)",
    re.I)
# A command that fetches history must not re-export its output. Documentation
# that simply mentions the command is not a fetched history envelope.
_RETRIEVE = re.compile(
    r"(?:\bai[-_]bridge(?:\.cli)?|\$\{?B\}?)[\\\"'\x60]*\s+(?:-\S+\s+\S+\s+){0,2}"
    r"(?:expand|search|resume|project|export|recover)\b|(?:^|[;&|\s])(?:printenv|env)(?=$|[\s;&|\"'])", re.I)
_SECRET_KEY = (r"(?:password|passwd|passphrase|token|secret|credentials?|api[_-]?key|cookie|signature|"
               r"access[_-]?key|auth(?:orization)?|private[_-]?key|session[_-]?key)(?:[_-](?:id|value|key))?")
_PRIVATE_FIELD = re.compile(r"(?i)(?:" + _SECRET_KEY + r"|^env|^headers)$")
# Tool arguments and stdout also contain shell environment assignments and
# JSON dictionaries. Screen structured fields *before* serialization or clipping.
_ASSIGNMENT = re.compile(
    r"""(?ix)(?<![\w.-])((?:--(?:password|passwd|token|api[-_]?key|secret)[ \t]+|"""
    r"""[\w.-]{0,72}""" + _SECRET_KEY +
    r"""[\\'"]*[ \t]*[:=][ \t]*))[^\n]*""")
_OPAQUE = re.compile(r"[A-Za-z0-9_+/=-]{180,}")
_TRUNCATED = re.compile(r"(?i)\(output truncated\)|\[truncated\]|<truncated>|\d+ tokens truncated")
_ARTIFACT_ROOT = re.compile(
    r"(?:(?:file://)?(?:~|/(?:home|Users)/[\w.-]+)/)?\.gemini/antigravity/brain/"
    r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}(?=/|\s|$)", re.I)
_HANDOFF = re.compile(
    r"<codex_delegation>\n[ \t]*<source_thread_id>([0-9a-fA-F-]{36})</source_thread_id>\n"
    r"[ \t]*<input>(.+)</input>\n[ \t]*</codex_delegation>\s*", re.S)


def delegation(p):
    """The receiving chat owns this copy. Do not follow the sender ID."""
    if (p.get("type") != "function_call_output" or p.get("namespace") != "codex_app"
            or p.get("name") != "send_message_to_thread" or not isinstance(p.get("output"), str)
            or p.get("status", "completed") != "completed" or p.get("error") or p.get("call_id")):
        return
    match = _HANDOFF.fullmatch(p["output"].replace("\r\n", "\n"))
    if not match or not pages.UUID.fullmatch(match[1]):
        return
    text = match[2].strip()
    if not excludes_turn(text) and not re.search(r"</?(?:input|source_thread_id|codex_delegation)\b", text, re.I):
        return match[1].lower(), text


def _args(obj, clean=False):
    if isinstance(obj, dict):
        return {key: "[REDACTED]" if _PRIVATE_FIELD.search(key) else _args(v, clean) for key, v in obj.items()
                if key.lower() not in ("reasoning", "thinking", "encrypted_content", "private_reasoning", "image_url")}
    if isinstance(obj, list):
        return [_args(v, clean) for v in obj]
    return _clean(obj) if clean and isinstance(obj, str) else obj


def _clean(value):
    if not value:
        return ""
    text = visible_text(value)
    if not text or _PRIVATE.search(text):
        return ""
    return _ASSIGNMENT.sub(r"\1[REDACTED]", _OPAQUE.sub("[REDACTED]", text))


def _output(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(x["text"] for x in value if isinstance(x, dict)
                         and x.get("type") in ("input_text", "output_text", "text") and isinstance(x.get("text"), str))
    return ""


@dataclass
class Piece:
    role: str
    text: str
    timestamp: str
    pos: str
    key: str = ""
    tool: str = ""
    status: str = ""
    link: str = ""
    digest: str = ""
    offset: int = 0
    clipped: bool = False
    truncated: bool = False
    invocation: object = None
    location: list | None = None
    rank: int = 0
    stage: bool = False
    sender: str = ""

    @property
    def point(self):
        return [int(n, 16) for n in self.pos.split("-")]


@dataclass
class Mark:
    point: list
    turn: str
    parts: list
    owner: object = None
    kind = "trace"


class Reader:
    """Retain only matching text plus short join keys. A rewind discards its marks with the turn."""

    def __init__(self, mode, find=None, targets=None, *, window=None):
        # Count eligible native summaries separately from keyword matches.
        self.mode, self.targets = mode, targets
        self.find = None if mode == "summary" else find
        self.window = window

    def select(self, items, read):
        """Verify eligibility before calling this. Count only visible matches
        against each ordered page. A raw hit in a masked field costs no slot.
        """
        counts = Counter()
        for at, owner, part in sorted(items, key=lambda x: (x[0], x[2].point), reverse=True):
            if not at:
                continue
            if part.location:
                low, high, limit = self.window
                slot = part.rank, part.role
                if at < low or high and at >= high or counts[slot] >= limit:
                    continue
                selected = Reader(self.mode, targets={part.pos})(*read(part.location), stage=part.stage)
                found = next((p for p in selected.parts if p.pos == part.pos and p.role == part.role), None) if selected else None
                if not found or not found.text or not (hit := self.find(found.text)):
                    continue
                if hit.rank == part.rank:
                    counts[slot] += 1
                part.digest, part.truncated = found.digest, found.truncated
                start = max(0, hit.positions[0].start()-32) if len(found.text) > 1024 else 0
                stop = max(1024, max(m.end() for m in hit.positions)+900)
                part.offset = start
                part.clipped = bool(start or stop < len(found.text))
                part.text = found.text[start:stop]
            yield at, owner, part

    def __call__(self, row, point, *, stage=False):
        desktop = point[2] >= 0
        typ = row.get("type")
        p = row if desktop else row.get("payload")
        if not isinstance(p, dict):
            return
        at = row.get("created_at" if desktop else "timestamp")
        if not isinstance(at, str):
            return
        turn = ""
        if not desktop:
            meta = p.get("internal_chat_message_metadata_passthrough")
            turn = meta.get("turn_id") if isinstance(meta, dict) else None
            if typ != "compacted" and (typ != "response_item" or not isinstance(turn, str) or not turn):
                return
        pieces = []
        pos = f"{point[0]:x}-{point[1]:x}"

        def add(role, body, key="", tool="", status="", ordinal=0, structured=None):
            location = f"{pos}-{ordinal:x}"
            part = Piece(role, "", at, location, key, tool, status, stage=stage)
            if role == "call":
                part.link = hashlib.sha256(f"{location}/{key}/{body}".encode(errors="replace")).hexdigest()[:12]
            if (self.mode not in ("all", role) and not (self.mode == "tools" and key)
                    or self.targets is not None and location not in self.targets):
                body = ""
            if body and self.find:
                candidate = self.find(body)
                if not candidate:
                    body = ""
                elif self.window:
                    # On a large main chat, keep native offsets instead of
                    # retaining all matching logs or rendering every result.
                    part.location, part.rank = point, candidate.rank
                    body = ""
            if body:
                if structured is not None:
                    # Redact individual lines before JSON escapes the newlines.
                    body = visible_text(tool + " " + json.dumps(_args(structured, True), ensure_ascii=False,
                                                                sort_keys=True))
                else:
                    body = _clean(body)
            if body:
                part.digest = hashlib.sha256(body.encode()).hexdigest()
                part.truncated = bool(_TRUNCATED.search(body))
                part.text = body
            if body or key or part.location:
                pieces.append(part)

        def call(item, key, ordinal=0):
            name = item.get("name")
            ns = item.get("namespace")
            if (not isinstance(name, str) or not _NAME.fullmatch(name)
                    or name.lower().split(".")[-1].split("__")[-1] in _MESSAGES
                    or ns and (not isinstance(ns, str) or not _NAME.fullmatch(ns)
                               or ns in ("codex_app", "collaboration"))):
                return
            name = f"{ns}.{name}" if ns else name
            if desktop:
                args = item.get("args", {})
            elif item["type"] == "custom_tool_call":
                args = item.get("input")
            else:
                try:
                    args = json.loads(item.get("arguments", "{}"))
                except (ValueError, TypeError, RecursionError):
                    return
            if not isinstance(args, (dict, str)):
                return
            try:
                value = args if isinstance(args, str) else json.dumps(_args(args), ensure_ascii=False, sort_keys=True)
            except RecursionError:
                return
            if _PRIVATE.search(value) or _RETRIEVE.search(value) or visible_text(name) != name:
                return  # Withhold both the invocation and any output it retrieved.
            add("call", name + " " + value, key, name, ordinal=ordinal,
                structured=args if isinstance(args, dict) else None)

        if self.mode == "handoff":
            if not desktop and typ == "response_item" and (message := delegation(p)):
                sender, text = message
                add("handoff", text)
                if pieces:
                    pieces[-1].sender = sender
        elif self.mode == "summary":
            if desktop and antigravity.compaction(row):
                body = row["content"].replace("\r\n", "\n").removeprefix(antigravity._RESUME)
                if body.count("<summary>") == body.count("</summary>") == 1 and body.index("<summary>") < body.index("</summary>"):
                    # Desktop checkpoints often cite their own task.md. Mask
                    # the directory only. Log names and private envelopes are
                    # still checked, and no referenced file is opened.
                    section = body.partition("<summary>")[2].partition("</summary>")[0]
                    if ".system_generated/" not in section:
                        add("summary", _ARTIFACT_ROOT.sub("[产物目录已省略]", section))
            elif not desktop and typ == "compacted" and isinstance(p.get("message"), str):
                add("summary", p["message"])
        elif desktop:
            if row.get("source") != "MODEL" or row.get("status") != "DONE" or row.get("error"):
                return
            step = point[2]
            if typ == "PLANNER_RESPONSE" and not row.get("truncated_fields"):
                calls = row.get("tool_calls")
                if stage and not calls and isinstance(row.get("content"), str):
                    add("progress", row["content"])
                elif isinstance(calls, list) and calls:
                    if isinstance(row.get("content"), str):
                        add("progress", row["content"])
                    if self.mode != "progress":
                        for i, item in enumerate(calls, 1):
                            if isinstance(item, dict):
                                call(item, str(step + i), i)
            elif typ == "GENERIC" and not row.get("tool_calls") and not row.get("truncated_fields"):
                code = row.get("exit_code")
                add("result", _output(row.get("content")), str(step),
                    status=f"exit {code}" if type(code) is int else "")
        elif p.get("status", "completed") == "completed" and not p.get("error"):
            kind = p.get("type")
            cid = p.get("call_id")
            if kind == "message" and p.get("phase") == "commentary":
                msg = codex.parse(row, commentary=True)
                if msg and msg.role == "assistant" and not msg.receipt:
                    add("progress", msg.body)
            elif self.mode != "progress" and isinstance(cid, str) and 0 < len(cid) <= 256:
                if kind in ("function_call", "custom_tool_call"):
                    key = kind + ":" + cid
                    call(p, key)
                    if not pieces:
                        add("call", "", key)  # An unsafe duplicate ID still makes the call ambiguous.
                elif kind in ("function_call_output", "custom_tool_call_output"):
                    add("result", _output(p.get("output")), kind.removesuffix("_output") + ":" + cid)
        if pieces:
            return Mark(point, turn, pieces)


def joined(marks):
    """Require exactly one invocation in this task. Outputs never borrow a neighbouring call."""
    starts = Counter((id(m.owner), p.key) for m in marks for p in m.parts if p.role == "call")
    ends = Counter((id(m.owner), p.key) for m in marks for p in m.parts if p.role == "result")
    calls = {}
    last_slot, run = None, 0
    for mark in marks:
        for part in mark.parts:
            if part.key:
                key = id(mark.owner), part.key
                if part.role == "call":
                    if starts[key] != 1 or not part.tool:
                        continue
                    calls[key] = part
                else:
                    call = calls.get(key)
                    if mark.point[2] >= 0:
                        # AG has no call_id. A parallel slot is attributable
                        # only after every earlier slot was a completed result.
                        step = mark.point[2]
                        run = run + 1 if last_slot == (id(mark.owner), step-1) else 1
                        last_slot = (id(mark.owner), step)
                        if call and call.point[2] > run:
                            continue
                    if not call or ends[key] != 1:
                        continue
                    part.tool, part.link, part.invocation = call.tool, call.link, call
            if part.text or part.location:
                yield mark.owner, part


def label(part):
    info = {}
    if part.sender:
        info.update(sender="codex@wsl:" + part.sender, author="agent")
    if part.tool:
        info.update(tool=part.tool, call=part.link)
    if part.status:
        info["status"] = part.status
    if part.truncated:
        info["source_truncated"] = True
    return info


def handoff_preview(row, point):
    """Keep only a bounded excerpt. References use the digest of the full cleaned body."""
    mark = Reader("handoff")(row, point)
    if mark:
        part, = mark.parts
        text = " ".join(part.text.split())
        part.text = clip(text, 93) + "…" if len(text.encode()) > 96 else text
        return mark


def identity(part):
    # A result is invalidated if the invocation changes, even at the same
    # position. The call key is stable when locating it from a result only.
    return (part.role, part.pos, part.timestamp, part.link, part.status, part.sender,
            part.digest if part.role != "call" else "")


def priority(role):
    return {"progress": 2, "result": 1, "call": 0}.get(role, 3)


def ranked(hits, count, mode):
    """Prefer one example of each kind before repeats for the same search term.

    Keep only the best hit per (term, kind) and a bounded page prefix. The
    order is independent of page size, including when only one hit fits.
    """
    if mode not in ("tools", "all"):
        return heapq.nlargest(count, hits, key=itemgetter(0))
    leaders = {}

    def candidates():
        for item in hits:
            group = item[0][:2]
            if group not in leaders or item[0] > leaders[group][0]:
                leaders[group] = item
            yield item

    page = heapq.nlargest(count, candidates(), key=itemgetter(0))
    repeats = [item for item in page if item is not leaders[item[0][:2]]]

    def order(item):
        score = item[0]
        return score[0], item is leaders[score[:2]], score[1:]

    return heapq.nlargest(count, [*leaders.values(), *repeats], key=order)
