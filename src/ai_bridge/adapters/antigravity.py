"""Read only explicit messages and session metadata from Antigravity."""
from collections.abc import Iterable, Mapping, Set
from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3
from types import MappingProxyType

from ..model import Message, Source
from . import PRIVATE_ENVELOPE
from .snapshot import metadata_copy


_PRIVATE = re.compile(
    r"</?user_request\b|"
    r"[\[<(][^\]\n>)]{0,60}\btruncated\b",
    re.IGNORECASE,
)
_ID = re.compile(r"[a-zA-Z0-9_.-]+")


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
    match record.get("source"), record.get("type"):
        case "USER_EXPLICIT", "USER_INPUT":
            role = "user"
            if body.startswith("<USER_REQUEST>"):
                body, end, _ = body.removeprefix("<USER_REQUEST>").partition("</USER_REQUEST>")
                if not end:
                    return None
                body = body.strip()
        case "MODEL", "PLANNER_RESPONSE":
            role = "assistant"
        case _:
            return None
    if not body or PRIVATE_ENVELOPE.search(body) or _PRIVATE.search(body):
        return None
    stamp = record.get("created_at")
    try:
        datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        stamp = ""
    return Message(role, body, stamp)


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
