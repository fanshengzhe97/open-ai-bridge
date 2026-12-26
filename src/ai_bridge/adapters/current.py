"""Resolve exactly one desktop user session. Never select a chat by recency."""
from dataclasses import replace
from pathlib import Path
import re
import sqlite3

from . import antigravity, codex, pages, rollout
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
        if not rows:
            parent = [c for c in ("attached_thread_parent_id", "parent_thread_id", "forked_from_id", "agent_path")
                      if c in columns]
            if parent and db.execute("SELECT 1 FROM threads WHERE id=? AND (" +
                                     " OR ".join(c + " IS NOT NULL" for c in parent) + ")", (sid,)).fetchone():
                raise ValueError("当前是分支、附属或子任务聊天，请在独立主聊天中操作")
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
        physical = rollout.page_id(path)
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
    if sid not in files or not src or any(not codex.header_matches(src, p, files[rollout.page_id(p.path)][1]) for p in src.pages):
        raise ValueError(_UNKNOWN)
    return src


def _locations(sessions):
    names = {}
    for log in codex._logs(sessions):
        physical = rollout.page_id(log)
        names[physical] = log if physical not in names else None
    return names


def _valid_session(sid):
    return isinstance(sid, str) and sid not in (".", "..") and re.fullmatch(r"[\w.-]{1,160}", sid, re.ASCII)


def antigravity_parent(home, sid, host="wsl"):
    """Read a registered history parent. Only resolve() can select an active caller."""
    if not _valid_session(sid):
        raise ValueError(_UNKNOWN)
    root = home / ".gemini/antigravity"
    src = antigravity.selected(home, host, sid)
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
        children = frozenset()
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='conversation_parents'").fetchone():
            if db.execute("SELECT 1 FROM conversation_parents WHERE conversation_id=? AND "
                          "coalesce(parent_id,'')<>''", (sid,)).fetchone():
                raise ValueError(_UNKNOWN)
            # A completed worker can have killed=1. Use its direct parent, not its running state.
            rows_of_children = db.execute("""SELECT conversation_id FROM conversation_summaries s
                WHERE parent_conversation_id=? AND nesting_depth=1 AND conversation_id<>?
                AND NOT EXISTS (SELECT 1 FROM conversation_parents p
                    WHERE p.conversation_id=s.conversation_id AND p.parent_id<>?)
                AND (SELECT count(*) FROM conversation_summaries t
                     WHERE t.conversation_id=s.conversation_id)=1""", (sid, sid, sid))
            children = frozenset(cid for (cid,) in rows_of_children if isinstance(cid, str) and pages.UUID.fullmatch(cid))
        raw, count, project_id = rows[0]
        paths = antigravity._workspace_uris(raw)
        if (type(count) is not int or count < 0 or len(paths) > 1 or "" in paths
                or (not paths and project_id not in ("outside-of-project", None, ""))):
            raise ValueError(_UNKNOWN)
        return replace(src, workspace=next(iter(paths), ""), step_count=count, children=children)


def still_running(home, parent, jobs, *, background=False):
    """Check open dispatches from this request against current native state."""
    children = {job[6:] for job in jobs if job.startswith("child:")} & parent.children
    if not children and not background:
        return False
    with metadata_copy(home / ".gemini/antigravity/conversation_summaries.db") as db:
        if db is None:
            return False
        try:
            # RUNNING alone could just be the incoming sync prompt.
            rows = db.execute("""SELECT conversation_id, status, not_fully_idle FROM conversation_summaries
                WHERE killed=0 AND ((parent_conversation_id=? AND nesting_depth=1)
                  OR (conversation_id=? AND nesting_depth=0 AND not_fully_idle=1))""",
                              (parent.session, parent.session if background else None))
            return any((cid in children or background and cid == parent.session) and antigravity.busy(status, active)
                       for cid, status, active in rows)
        except sqlite3.Error:
            return False


def retry_child(home, parent, child):
    """Wait on a missing or just-arrived direct link, never a conflicting one."""
    if not pages.UUID.fullmatch(child):
        return False
    with metadata_copy(home / ".gemini/antigravity/conversation_summaries.db") as db:
        if db is None or not db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='conversation_parents'").fetchone():
            return False
        if db.execute("SELECT 1 FROM conversation_parents WHERE conversation_id=? AND parent_id<>?",
                      (child, parent)).fetchone():
            return False
        rows = db.execute("SELECT parent_conversation_id, nesting_depth FROM conversation_summaries "
                          "WHERE conversation_id=? LIMIT 2", (child,)).fetchall()
        # If the row arrived since the original snapshot, the next read must
        # still reverify the launch and notification against a single snapshot.
        return not rows or rows == [(parent, 1)]


def resolve(home, provider, sid):
    if home != Path.home().resolve() or not _valid_session(sid):
        raise ValueError(_UNKNOWN)
    try:
        return {"codex": _codex, "antigravity": antigravity_parent}[provider](home, sid)
    except (sqlite3.Error, OSError, KeyError, TypeError) as exc:
        raise ValueError(_UNKNOWN) from exc
