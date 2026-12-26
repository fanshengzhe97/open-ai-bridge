"""Read only explicit messages and session metadata from Antigravity."""
from collections.abc import Iterable, Mapping, Set
from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3
from types import MappingProxyType

from .. import media as media_mod
from ..model import MediaRefMeta, Message, Source
from . import PRIVATE_ENVELOPE
from .snapshot import metadata_copy


_ARTIFACT = re.compile(r"Comments on artifact URI: [^\r\n]+\r?\n\r?\n")
_TRAILER = re.compile(r"</USER_REQUEST>\s*<ADDITIONAL_METADATA>")
_PLACEHOLDER = re.compile(r"(?:\[truncated\]|\(output truncated\)|<truncated>)", re.I)
_ID = re.compile(r"[a-zA-Z0-9_.-]+")


def _request_text(inner: str) -> str | None:
    """A pasted, closed log can precede the real metadata. Do not enter live metadata."""
    boundaries = _TRAILER.finditer(inner)
    trailer = next(boundaries, None)
    if trailer is None:
        body, end, suffix = inner.rpartition("</USER_REQUEST>")
        return body if end and not (suffix and "</USER_REQUEST>" in body) else None
    for later in boundaries:
        # Advance only past a complete embedded block. A second opener
        # inside the real metadata must never expose that metadata as text.
        if inner.find("</ADDITIONAL_METADATA>", trailer.end(), later.start()) < 0:
            break
        trailer = later
    # Some clients end at the outer closing tag without their own trailer.
    # Only accept that shape when the embedded request and metadata both close.
    before = inner[:trailer.start()]
    if (inner.endswith("</USER_REQUEST>") and before.rfind("<USER_REQUEST>") > before.rfind("</USER_REQUEST>")
            and "</ADDITIONAL_METADATA>" in inner[trailer.end():]):
        return inner.removesuffix("</USER_REQUEST>")
    return before


_SYSTEM_DELIVERY = re.compile(
    r"<SYSTEM_MESSAGE>\r?\n\[Message\] timestamp=\S+ sender=system "
    r"priority=MESSAGE_PRIORITY_\w+ content="
)
_RESUME = ("# Resuming from a compaction\n\nYou are continuing work on the task described above, "
           "but you have lost access to the full conversation history, and need to resume work efficiently "
           "using the progress summary below:\n\n")


def compaction(record):
    """Match a completed desktop resume header, never use the summary as a message."""
    body = record.get("content")
    return (record.get("type") == "CHECKPOINT" and record.get("source") == "SYSTEM"
            and record.get("status") == "DONE" and isinstance(body, str)
            and not any(record.get(k) for k in ("error", "truncated_fields", "tool_calls"))
            and body[:320].replace("\r\n", "\n").startswith(_RESUME))


_SYSTEM_PREAMBLE = (
    r"The following is a <SYSTEM_MESSAGE> not actually sent by the user\. It is provided by the system "
    r"as important information to pay attention to\.\n\n<SYSTEM_MESSAGE>\n"
    r"\[Message\] timestamp=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z sender=system "
)
_NOTICE = re.compile(
    _SYSTEM_PREAMBLE + r"priority=MESSAGE_PRIORITY_(NORMAL|LOW) content=\[Notice\] ([^\n<>]+)\n</SYSTEM_MESSAGE>"
)
_WORKER_FAILURE = re.compile(
    _SYSTEM_PREAMBLE + r'priority=MESSAGE_PRIORITY_HIGH content=The subagent [^"<>\n]{1,256} '
    r'with id "([a-f0-9-]{36})" encountered an error and has either stopped or failed to start execution: '
    r'[A-Z_]+ \(code \d{3}\): [^\n<>]+\n</SYSTEM_MESSAGE>'
)


def failed_child(record):
    """This is only a candidate. Both the parent link and launch still have to match."""
    body = record.get("content")
    if (record.get("type") == "SYSTEM_MESSAGE" and record.get("source") == "SYSTEM"
            and record.get("status") == "DONE" and isinstance(body, str) and len(body) <= 4096
            and not any(record.get(k) for k in ("error", "truncated_fields", "tool_calls"))
            and (match := _WORKER_FAILURE.fullmatch(body.replace("\r\n", "\n")))):
        return match[1]
_RESTART = {
    "NORMAL": "All your background tasks have been stopped due to server restart. "
              "Interrupted subagents are being resumed automatically and may report back on their own. "
              "Please resume your work and restart tasks as needed.",
    "LOW": "All your subagents and background tasks have been stopped due to server restart. "
           "If you want a subagent to continue working, it needs to be revived by sending it a new message. "
           "If resuming work, please check on status and restart as needed.",
}


def restart_notice(record):
    """Only the two complete client lifecycle notices are neutral to attribution."""
    body = record.get("content")
    if (record.get("type") == "SYSTEM_MESSAGE" and record.get("source") == "SYSTEM"
            and record.get("status") == "DONE" and isinstance(body, str) and len(body) <= 640
            and not any(record.get(k) for k in ("error", "truncated_fields", "tool_calls"))
            and (notice := _NOTICE.fullmatch(body.replace("\r\n", "\n"))) and notice[2] == _RESTART[notice[1]]):
        return "all" if notice[1] == "LOW" else "background"


_WAKE = re.compile(r'<SYSTEM_MESSAGE>\r?\n\[Message\] timestamp=\S+ sender=([^/\s]+)/task-([0-9]{1,16}) '
                   r'priority=MESSAGE_PRIORITY_\w+ content=Task id ')


def task_event(record, session, step):
    """Only a native task in this same chat can end a wait. Never return tool output."""
    body = record.get("content")
    if not isinstance(body, str):
        return
    if (record.get("type") == "GENERIC" and record.get("source") == "MODEL"
            and record.get("status") == "RUNNING"
            and any(line.endswith(f"task id: {session}/task-{step}") for line in body[:512].splitlines()[:2])):
        return "task", str(step)
    if (record.get("type") == "SYSTEM_MESSAGE" and record.get("source") == "SYSTEM"
            and record.get("status") == "DONE" and (sender := _WAKE.search(body[:512]))
            and sender[1] == session):
        return "wake", sender[2]


_CHILD_REPLY = re.compile(r'<SYSTEM_MESSAGE>\r?\n\[Message\] timestamp=\S+ sender=([a-f0-9-]{36}) '
                          r'priority=MESSAGE_PRIORITY_\w+ content=')


def _receipt_id(body):
    """Tolerate changed headings, formatting and optional fields. Never match nested IDs."""
    raw = body[:4096]
    start = raw.find("{")
    if start < 0 or raw.count('"conversationId"') != 1:
        return
    try:
        obj, _ = json.JSONDecoder().raw_decode(raw, start)
    except (ValueError, RecursionError):
        return
    if isinstance(obj, dict) and isinstance(obj.get("conversationId"), str):
        return obj["conversationId"]


def child_event(record, children, step, launches):
    """Only the parent's own completed task receipts. No tool or child text leaves this function."""
    kind = record.get("type")
    body = record.get("content")
    done = record.get("status") == "DONE" and not record.get("error") and not record.get("truncated_fields")
    if kind == "SYSTEM_MESSAGE" and (failed := failed_child(record)) and failed in children:
        return "failed_child", "child:" + failed
    if kind == "SYSTEM_MESSAGE" and isinstance(body, str) and (match := _CHILD_REPLY.search(body[:512])):
        # Even a retired worker's notification ends attribution to the latest
        # question. Only a verified spawn can redirect its answer to a task.
        if done and record.get("source") == "SYSTEM":
            return "wake", ("child:" if match[1] in children else "unverified:") + match[1]
        return "wake", "child:"  # Unmatched. Other confirmed workers can still report.
    if not done:
        return
    if kind == "PLANNER_RESPONSE" and record.get("source") == "MODEL":
        calls = record.get("tool_calls")
        if isinstance(calls, list):
            launches.update(step+i for i, c in enumerate(calls, 1)
                            if isinstance(c, dict) and c.get("name") == "invoke_subagent")
        return
    if not isinstance(body, str):
        return
    if kind == "GENERIC" and step in launches and record.get("source") == "MODEL":
        child = _receipt_id(body)
        if child in children:
            return "spawn", "child:" + child
        if child and re.fullmatch(r"[a-f0-9-]{36}", child):
            return "candidate", "unverified:" + child


def busy(status, not_fully_idle):
    """An idle main chat or stage leader can still have unfinished work."""
    return (status == "CASCADE_RUN_STATUS_RUNNING" or
            status == "CASCADE_RUN_STATUS_IDLE" and not_fully_idle == 1)


def saw_preview(record, marker):
    """Match only an actual hook delivery. A quote, tool result or user paste is not evidence."""
    body = record.get("content")
    if (record.get("type") != "USER_INPUT" or record.get("source") != "SYSTEM_SDK"
            or record.get("status") != "DONE" or not isinstance(body, str)
            or any(record.get(k) for k in ("error", "truncated_fields", "tool_calls"))):
        return False
    if body.startswith("<USER_REQUEST>"):
        body = _request_text(body.removeprefix("<USER_REQUEST>")) or ""
    lines = body.strip().split("\n", 2)
    return len(lines) == 3 and lines[0].startswith("[AI-BRIDGE-RECALL] ") and lines[1].rstrip().endswith(marker)


def request_origin(record: dict) -> str | None:
    """A native agent message can wake the model without a new human prompt."""
    kind = record.get("type")
    if kind == "USER_INPUT":
        source = record.get("source")
        if source == "USER_EXPLICIT":
            return "user"
        # Unknown authors must break attribution. An SDK context step is
        # part of the pending user request, never a separate human input.
        if source != "SYSTEM_SDK":
            return "external"
    if kind == "SYSTEM_MESSAGE" and record.get("source") == "SYSTEM":
        body = record.get("content")
        if isinstance(body, str) and _SYSTEM_DELIVERY.search(body) and not restart_notice(record):
            return "external"
    return None


def extract_media(record: dict) -> list[dict]:
    """Return image attachment descriptors ({kind, mime, uri, bytes_est}) without reading image bytes."""
    if not isinstance(record, dict) or record.get("source") != "USER_EXPLICIT" or record.get("type") != "USER_INPUT":
        return []
    found: list[dict] = []
    for key in ("media", "images"):
        entries = record.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            uri = ""
            raw_mime = ""
            if isinstance(entry, dict):
                uri = entry.get("uri") or entry.get("path") or entry.get("url") or ""
                raw_mime = entry.get("mime_type") or entry.get("mimeType") or entry.get("mime") or ""
            elif isinstance(entry, str):
                uri = entry
            if not isinstance(uri, str) or not uri.strip():
                continue
            uri = uri.strip()
            if uri.startswith("data:"):
                parsed = media_mod.parse_data_url_header(uri)
                if not parsed:
                    continue
                mime, _, est = parsed
                found.append({"kind": "data_url", "mime": mime, "uri": uri, "bytes_est": est})
            else:
                mime = media_mod.normalize_mime(raw_mime) or media_mod.mime_from_path(uri)
                if not mime:
                    continue
                found.append({"kind": "file", "mime": mime, "uri": uri.strip(), "bytes_est": 0})
        if found:
            break
    return found


def parse(record: dict) -> Message | None:
    """Ignore tool steps, partial messages and all fields outside visible content."""
    if not isinstance(record, dict) or record.get("status") != "DONE":
        return None
    if any(record.get(k) for k in ("tool_calls", "error", "truncated_fields")):
        return None
    body = record.get("content")
    if not isinstance(body, str):
        return None
    body = body.strip()
    media_meta: tuple[MediaRefMeta, ...] = ()
    match record.get("source"), record.get("type"):
        case "USER_EXPLICIT", "USER_INPUT":
            role = "user"
            comment = ""
            if header := _ARTIFACT.match(body):
                # Only retain the visible comment, not the local URI or the metadata trailer.
                comment, marker, rest = body[header.end():].partition("<USER_REQUEST>")
                if not marker or not comment.endswith(("\n\n", "\r\n\r\n")):
                    return None
                comment = comment.strip()
                if PRIVATE_ENVELOPE.search(comment) or "</USER_REQUEST>" in comment:
                    return None
                body = marker + rest
            if body.startswith("<USER_REQUEST>"):
                inner = body.removeprefix("<USER_REQUEST>")
                body = _request_text(inner)
                if body is None:
                    return None
                body = body.strip()
            elif "</USER_REQUEST>" in body and ("<USER_REQUEST>" in body or "<ADDITIONAL_METADATA>" in body):
                return None
            if comment:
                if PRIVATE_ENVELOPE.search(body):
                    return None
                body = "\n\n".join(filter(None, (comment, body)))
            raw_media = extract_media(record)
            if raw_media:
                media_meta = tuple(
                    MediaRefMeta(i, m["mime"], m["kind"], m["bytes_est"], media_mod.attachment_fingerprint(m))
                    for i, m in enumerate(raw_media, 1)
                )
            if not body:
                if media_meta:
                    body = "[用户通过图片提问]"
                elif isinstance(record.get("images"), list) and record["images"]:
                    body = "[用户通过图片提问，未读取图片]"
        case "MODEL", "PLANNER_RESPONSE":
            role = "assistant"
        case _:
            return None
    if not body or PRIVATE_ENVELOPE.search(body) or _PLACEHOLDER.fullmatch(body):
        return None
    stamp = record.get("created_at")
    try:
        datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        stamp = ""
    return Message.visible(role, body, stamp, media=media_meta)


def _workspace_uris(raw: str | None) -> set[str]:
    # Keep every reported URI for conflict checks. Only an absent workspace
    # may inherit from a parent. A malformed entry blocks automatic matching.
    if raw in (None, ""):
        return set()
    try:
        values = json.loads(raw)
    except (ValueError, TypeError):
        return {""}
    if not isinstance(values, list):
        return {""}
    return {v if isinstance(v, str) else "" for v in values}


def _merge(mapping: dict[str, str], key: str, value: str) -> None:
    if mapping.setdefault(key, value) != value:
        mapping[key] = ""  # conflicting rows


def _lineage(key: str, workspaces: Mapping[str, Set[str]], parents: Mapping[str, str],
             *, conflicts=None) -> tuple[str, str] | None:
    # Do not let a corrupt parent relation turn a child into a selectable root.
    current = key
    seen = set()
    workspace = workspaces.get(key) or None
    while current in parents:
        seen.add(current)
        current = parents[current]
        if not isinstance(current, str) or not _ID.fullmatch(current) or current in seen:
            return None if conflicts else ("", "")
        if workspace is None:
            workspace = workspaces.get(current) or None
    # Empty summaries can be pinned. Missing rows and malformed URIs cannot
    # rule out a conflict. Check all inherited URIs before collapsing them.
    if conflicts and (key not in workspaces or (not workspace and current not in workspaces) or
                      len(workspace or ()) > 1 or
                      any(not uri or conflicts(uri) for uri in workspace or ())):
        return None
    uri = next(iter(workspace)) if workspace and len(workspace) == 1 else ""
    return uri if uri.startswith(("file:///", "/")) else "", parents.get(key, "")


def _read_tables(db: sqlite3.Connection, *, strict=False, limits=None):
    """Reuse immutable ownership data only within one verified copy of the DB and WAL."""
    cache = getattr(db, "routing", None) if strict else None
    if cache is None:
        return _decode_tables(db, strict=strict, limits=limits)
    if "antigravity" not in cache:
        counts = {}
        spaces, parents = _decode_tables(db, strict=True, limits=counts)
        frozen = MappingProxyType({k: frozenset(v) for k, v in spaces.items()})
        cache["antigravity"] = frozen, MappingProxyType(parents), MappingProxyType(counts)
    spaces, parents, counts = cache["antigravity"]
    if limits is not None:
        limits.update(counts)
    return spaces, parents


def _decode_tables(db: sqlite3.Connection, *, strict=False, limits=None):
    workspaces, parents = {}, {}
    needs_parent = set()
    columns = {r[1] for r in db.execute("PRAGMA table_info(conversation_summaries)")}
    if strict and not {"conversation_id", "workspace_uris", "parent_conversation_id"} <= columns:
        raise ValueError("摘要表缺少必要的归属信息，同步已取消")
    if "conversation_id" in columns:
        fields = [k if k in columns else "NULL"
                  for k in ("workspace_uris", "parent_conversation_id")]
        fields.extend([k if strict and k in columns else fallback for k, fallback in
                       (("killed", "0"), ("nesting_depth", "0"), ("project_id", "NULL"))])
        has_limits = strict and limits is not None and "step_count" in columns
        fields.append("step_count" if has_limits else "NULL")
        query = f"SELECT conversation_id, {', '.join(fields)} FROM conversation_summaries"
        for key, raw, parent, killed, depth, project_id, count in db.execute(query):
            paths = _workspace_uris(raw)
            if has_limits:
                limits[key] = count if type(count) is int and count >= 0 and key not in limits else 0
            if strict:
                # Keep an invalid entry distinct from a legitimate No Project chat.
                if key in workspaces or killed != 0:
                    paths.add("")
                if depth != 0 or (not paths and project_id not in (None, "", "outside-of-project")):
                    needs_parent.add(key)
            workspaces.setdefault(key, set()).update(paths)
            if parent:
                _merge(parents, key, parent)
    columns = {r[1] for r in db.execute("PRAGMA table_info(conversation_parents)")}
    if {"conversation_id", "parent_id"} <= columns:
        for key, parent in db.execute("SELECT conversation_id, parent_id FROM conversation_parents"):
            if parent:
                _merge(parents, key, parent)
    for key in needs_parent - parents.keys():
        workspaces[key].add("")
    return workspaces, parents


def _metadata(root: Path, strict: bool, limits=None) -> tuple[Mapping[str, Set[str]], Mapping[str, str]]:
    try:
        with metadata_copy(root / "conversation_summaries.db") as db:
            if db is None:
                return {}, {}
            return _read_tables(db, strict=strict, limits=limits)
    except (OSError, sqlite3.Error):
        pass
    if strict:
        raise ValueError("摘要库正忙、损坏或格式未知，稍后重试")
    return {}, {}


def selected(home: Path, host: str, session_id: str) -> Source | None:
    """A pinned ID requires no scan of siblings or copy of the metadata DB."""
    if session_id in (".", "..") or not _ID.fullmatch(session_id):
        return None
    logs = home.absolute() / ".gemini/antigravity/brain" / session_id / ".system_generated/logs"
    for name in ("transcript_full.jsonl", "transcript.jsonl"):
        path = logs / name
        if path.is_file():
            # A transcript has no independent session header. Never attribute
            # the same file to two conversations, or bypass a suspect full log.
            if path.resolve() != path or path.stat().st_nlink != 1:
                return None
            return Source("antigravity", host, session_id, path)
    return None


def discover(home: Path, host: str, *, strict: bool = False, accept=None,
             conflicts=None, sessions=None) -> Iterable[Source]:
    root = home.absolute() / ".gemini" / "antigravity"
    brain = root / "brain"
    if not brain.is_dir() or any(p.is_symlink() for p in (root.parent, root, brain)):
        return
    limits = {}
    workspaces, parents = _metadata(root, strict, limits)
    candidates = sorted(brain.iterdir()) if sessions is None else (brain / sid for sid in sessions)
    for session in candidates:
        lineage = _lineage(session.name, workspaces, parents, conflicts=conflicts)
        if lineage is None:
            continue
        workspace, parent = lineage
        if accept and not accept(Source("antigravity", host, session.name, session, workspace, parent)):
            continue
        src = selected(home, host, session.name)
        if src is not None:
            yield Source(src.provider, host, session.name, src.path, workspace, parent,
                         step_count=limits.get(session.name))
