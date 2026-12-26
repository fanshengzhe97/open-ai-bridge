"""Resolve a paginated Codex thread from the native head, never by file age."""
from pathlib import Path
import re
import sqlite3

from ..model import Page, Source
from .snapshot import lookup_boundary, metadata_copy

UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
OWNER = ("creator_user_id", "creator_account_id")
STATE_VERSION = 5


def newer_state(root):
    """An old, still-readable head DB is not authoritative after a format change."""
    if not root.is_dir() or root.resolve() != root:
        return False
    return any(int(m[1]) > STATE_VERSION for path in root.iterdir()
               if (m := re.fullmatch(r"state_([0-9]+)\.sqlite", path.name)))


@lookup_boundary()
def heads(root: Path, sessions, *, strict=False):
    """Copy only the state DB and WAL. Never use metadata paths as file inputs."""
    result = {}
    try:
        if newer_state(root):
            raise ValueError("检测到更新的 Codex 状态库，已暂停依赖旧库的分页读取，请运行 doctor")
        with metadata_copy(root / "state_5.sqlite") as db:
            if db is None:
                if strict:
                    raise ValueError("缺少 Codex 分页状态库，无法核实历史边界，未刷新")
                return result
            db.row_factory = sqlite3.Row
            query = """SELECT id, rollout_path, cwd, creator_user_id, creator_account_id, thread_source
                       FROM threads WHERE id=? AND thread_source='user'
                       AND history_mode='paginated' AND agent_path IS NULL LIMIT 2"""
            columns = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
            for field in ("attached_thread_parent_id", "parent_thread_id", "forked_from_id"):
                if field in columns:
                    query = query.replace(" LIMIT 2", f" AND {field} IS NULL LIMIT 2")
            for sid in sessions:
                rows = db.execute(query, (sid,)).fetchall()
                if len(rows) == 1:
                    result[sid] = dict(rows[0])
    except (OSError, sqlite3.Error) as error:
        raise ValueError("Codex 分页状态暂不可读或格式未知，无法确认当前页") from error
    return result


def _drive_path(value):
    if value.startswith("\\\\?\\") and re.match(r"^[a-zA-Z]:[\\/]", value[4:]):
        return value[4:]
    return value


def workspace(value, host):
    if not isinstance(value, str):
        return ""
    if host == "windows":
        value = _drive_path(value)
        if re.match(r"^[a-zA-Z]:[\\/]", value):
            return value.replace("\\", "/").casefold()
    return value


def same_path(path, value, host):
    if not isinstance(value, str):
        return False
    if host == "windows":
        value = _drive_path(value)
    if host == "windows" and re.match(r"^[a-zA-Z]:[\\/]", value):
        return str(path).casefold() == ("/mnt/" + value[0] + value[2:].replace("\\", "/")).casefold()
    return str(path) == value


def resolve(sid, host, files, head, *, desktop_created=False):
    """Follow the active chain from the native pointer. An invalid link invalidates all pages."""
    origin = "agent_created_thread" if desktop_created else "user"
    if (not head or head.get("thread_source", "user") != origin
            or not all(isinstance(head[k], str) and head[k] for k in (*OWNER, "cwd"))):
        return None
    candidates = [k for k, pair in files.items() if pair and same_path(pair[0], head["rollout_path"], host)]
    if len(candidates) != 1 or files[candidates[0]][0].suffix == ".zst":
        return None
    cwd = workspace(head["cwd"], host)
    owner = tuple(head[k] for k in OWNER)
    current = candidates[0]
    pages, seen = [], set()
    end = ordinal = None
    while current not in seen:
        seen.add(current)
        pair = files.get(current)
        if not pair:
            return None
        path, meta = pair
        if (meta.get("id") != sid or meta.get("session_id") != sid
                or meta.get("history_mode") != "paginated" or meta.get("thread_source") != origin
                or workspace(meta.get("cwd"), host) != cwd or any(meta.get(k) != head[k] for k in OWNER)):
            return None
        if "history_base" not in meta:
            if current != sid:
                return None
            pages.append(Page(path, end, ordinal, owner))
            return Source("codex", host, sid, pages[0].path, cwd, pages=tuple(reversed(pages)),
                          desktop_created=desktop_created)
        link = meta["history_base"]
        if not isinstance(link, dict) or current == sid:
            return None
        previous = link.get("thread_id")
        stop, count = link.get("end_byte_offset"), link.get("end_ordinal_exclusive")
        if (not isinstance(previous, str) or not UUID.fullmatch(previous)
                or type(stop) is not int or type(count) is not int or min(stop, count) <= 0
                or (ordinal is not None and count >= ordinal)):
            return None
        pages.append(Page(path, end, ordinal - count if ordinal is not None else None, owner))
        current, end, ordinal = previous, stop, count
    return None
