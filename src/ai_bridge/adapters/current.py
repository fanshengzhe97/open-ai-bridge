"""Resolve exactly one desktop user session. Never select a chat by recency."""
from dataclasses import replace
from pathlib import Path
import re
import sqlite3

from . import antigravity, codex, pages
from .snapshot import metadata_copy
from ..model import Source

_UNKNOWN = "未能核实当前主会话，检查客户端、分页和子任务归属，或用 project candidates 选择"


def _codex(home, sid):
    root = home / ".codex"
    sessions = root / "sessions"
    names = None
    if pages.newer_state(root):
        raise ValueError("检测到更新的 Codex 状态库")
    with metadata_copy(root / "state_5.sqlite") as db:
        if db is None:
            raise ValueError(_UNKNOWN)
        db.row_factory = sqlite3.Row
        columns = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
        allowed = "thread_source='user'"
        if {"source", "originator", "attached_thread_parent_id"} <= columns:
            allowed += (" OR (thread_source='agent_created_thread' AND history_mode='paginated'"
                        " AND source='vscode' AND originator='Codex Desktop')")
        filters = [f"({allowed})", "agent_path IS NULL"]
        for col in ("attached_thread_parent_id", "parent_thread_id", "forked_from_id"):
            if col in columns:
                filters.append(f"{col} IS NULL")
        if "archived" in columns:
            filters.append("archived=0")
        # The environment can contain a physical page ID. A sibling with an
        # attached_thread_parent_id alone is never proof of membership.
        sql = f"""SELECT id,rollout_path,cwd,history_mode,thread_source,
                              creator_user_id,creator_account_id FROM threads
                              WHERE {' AND '.join(filters)} AND id=? LIMIT 2"""
        rows = db.execute(sql, (sid,)).fetchall()
        if not rows and pages.UUID.fullmatch(sid):
            names = _locations(sessions)
            candidate = names.get(sid)
            if candidate:
                logical = codex._header(candidate).get("session_id")
                if isinstance(logical, str) and pages.UUID.fullmatch(logical):
                    rows = db.execute(sql, (logical,)).fetchall()
        if len(rows) != 1:
            raise ValueError(_UNKNOWN)
        head = dict(rows[0])
    tip = Path(head["rollout_path"])
    if (not tip.is_relative_to(sessions) or not tip.name.startswith("rollout-")
            or tip.suffix != ".jsonl" or "remote" in tip.relative_to(sessions).parts
            or tip.resolve() != tip or not tip.is_file()):
        raise ValueError(_UNKNOWN)
    logical = head["id"]
    meta = codex._header(tip)
    if head["history_mode"] in codex.SINGLE_FILE_MODES:
        src = Source("codex", "wsl", logical, tip, head["cwd"])
        if sid == logical and codex.header_matches(src, None, meta) and src.workspace:
            return src
        raise ValueError(_UNKNOWN)
    if head["history_mode"] != "paginated" or not pages.UUID.fullmatch(logical):
        raise ValueError(_UNKNOWN)
    # Enumerate names only for older pages. Never read unrelated file headers.
    files = {}
    path = tip
    while path:
        physical = path.stem[-36:]
        if physical in files or not pages.UUID.fullmatch(physical):
            raise ValueError(_UNKNOWN)
        files[physical] = (path, meta)
        if "history_base" not in meta:
            break
        prev = meta["history_base"]
        if not isinstance(prev, dict) or not isinstance(prev.get("thread_id"), str):
            raise ValueError(_UNKNOWN)
        if names is None:
            names = _locations(sessions)
        path = names.get(prev["thread_id"])
        if not path:
            raise ValueError(_UNKNOWN)
        meta = codex._header(path)
    src = pages.resolve(logical, "wsl", files, head, desktop_created=head["thread_source"] == "agent_created_thread")
    if sid not in files or not src or any(not codex.header_matches(src, p, files[p.path.stem[-36:]][1]) for p in src.pages):
        raise ValueError(_UNKNOWN)
    return src


def _locations(sessions):
    names = {}
    for log in codex._logs(sessions):
        physical = log.stem[-36:]
        names[physical] = log if physical not in names else None
    return names


def _antigravity(home, sid):
    root = home / ".gemini/antigravity"
    src = antigravity.selected(home, "wsl", sid)
    if src is None or src.path.name != "transcript_full.jsonl":
        raise ValueError(_UNKNOWN)
    with metadata_copy(root / "conversation_summaries.db") as db:
        if db is None:
            raise ValueError(_UNKNOWN)
        rows = db.execute("""SELECT workspace_uris,step_count,project_id FROM conversation_summaries
            WHERE conversation_id=? AND nesting_depth=0 AND killed=0
            AND coalesce(parent_conversation_id,'')='' LIMIT 2""", (sid,)).fetchall()
        if len(rows) != 1:
            raise ValueError(_UNKNOWN)
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='conversation_parents'").fetchone():
            if db.execute("SELECT 1 FROM conversation_parents WHERE conversation_id=? AND "
                          "coalesce(parent_id,'')<>''", (sid,)).fetchone():
                raise ValueError(_UNKNOWN)
        raw, count, project_id = rows[0]
        paths = antigravity._workspace_uris(raw)
        if (type(count) is not int or count < 0 or len(paths) > 1 or "" in paths
                or (not paths and project_id not in ("outside-of-project", None, ""))):
            raise ValueError(_UNKNOWN)
        return replace(src, workspace=next(iter(paths), ""), step_count=count)


def resolve(home, provider, sid):
    if (home != Path.home().resolve() or not isinstance(sid, str)
            or not re.fullmatch(r"[\w.-]{1,160}", sid, re.ASCII) or sid in (".", "..")):
        raise ValueError(_UNKNOWN)
    try:
        return {"codex": _codex, "antigravity": _antigravity}[provider](home, sid)
    except (sqlite3.Error, OSError, KeyError, TypeError) as exc:
        raise ValueError(_UNKNOWN) from exc
