"""Metadata-only candidate discovery and whole-session authorization. No chat body reads."""
from dataclasses import replace
import json
import re
import sqlite3
import tomllib

from .adapters import antigravity, pages
from .adapters.snapshot import metadata_copy

from .privacy import safe_text
from .store import atomic_write
from .scope import HOSTS, READERS, Project, canonical, key


def configure(commands):
    find = commands.add_parser("candidates", aliases=["find"], allow_abbrev=False, help="按标题查找当前项目可选的会话，不读聊天正文")
    find.add_argument("provider", choices=list(READERS))
    find.add_argument("--host", choices=HOSTS, default="wsl")
    group = find.add_mutually_exclusive_group(required=True)
    group.add_argument("--title", help="标题中包含的字词")
    group.add_argument("--recent", action="store_true", help="只取最近的会话")
    find.add_argument("--show-titles", action="store_true", help="显式显示有限的标题预览")
    find.add_argument("--limit", type=int, default=5)
    find.add_argument("--offset", type=int, default=0, help="跳过指定数量的合格候选，默认 0")
    for action, label in (("link", "关联"), ("unlink", "解除显式关联")):
        command = commands.add_parser(action, allow_abbrev=False, help="预览" + label + "指定会话")
        command.add_argument("id", help="完整的来源 ID，按当前工作区选择项目")
        command.add_argument("--apply", action="store_true", help="确认修改私有配置")


def _identity(provider, host, sid):
    if (not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", sid)
            or sid in {".", ".."} or safe_text(sid) != sid):
        return None
    return f"{provider}@{host}:{sid}"


def _rows(db, provider):
    """Read a fixed list of metadata fields, even when new client columns appear."""
    db.row_factory = sqlite3.Row
    if provider == "codex":
        table, sid, updated = "threads", "id", "updated_at"
        required = {"id", "title", "cwd", "thread_source", "agent_path", "archived"}
        parents = {"attached_thread_parent_id", "parent_thread_id", "forked_from_id"}
        optional = parents | {"history_mode"}
    else:
        table, sid, updated = "conversation_summaries", "conversation_id", "last_user_input_time"
        required = {"conversation_id", "title"}
        optional = {"nesting_depth", "killed", "project_id"}
        workspaces, parents = antigravity._read_tables(db, strict=True)
    columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
    if not required <= columns:
        raise ValueError("缺少会话元数据列")
    fields = sorted(required | (optional & columns))
    order = f"{updated} DESC, {sid}" if updated in columns else sid
    # Duplicate identities cannot establish ownership, even if one row looks valid.
    sql = (f"SELECT {','.join(fields)}, count(*) AS copies FROM {table} "
           f"GROUP BY {sid} ORDER BY {order}")
    for row in db.execute(sql):
        identity = row[sid]
        disabled = row["copies"] != 1
        if provider == "codex":
            if (row["thread_source"] != "user" or row["agent_path"] is not None
                    or any(row[p] for p in parents & columns)):
                continue
            if row["archived"] != 0 or ("history_mode" in columns and
                                        row["history_mode"] not in ("legacy", "single_file", "paginated")):
                disabled = True
            paths = set() if row["cwd"] in (None, "") else {row["cwd"]}
        else:
            if identity in parents or ("nesting_depth" in columns and row["nesting_depth"] != 0):
                continue
            paths = workspaces.get(identity, set())
            if "killed" in columns and row["killed"] != 0:
                disabled = True
            if (not paths and "project_id" in columns
                    and row["project_id"] not in (None, "", "outside-of-project")):
                disabled = True
        yield identity, row["title"], paths, disabled


def _titles(args, project):
    if args.host not in project.homes:
        raise ValueError("该项目未登记这个主机")
    term = args.title.strip() if args.title is not None else ""
    if (not 1 <= args.limit <= 20 or args.offset < 0 or (not args.recent and not term)
            or len(term.encode()) > 128 or safe_text(term) != term):
        raise ValueError("请指定非敏感的短标题、非负偏移和 1–20 的条数")
    home = project.homes[args.host]
    path = home / (".codex/state_5.sqlite" if args.provider == "codex"
                   else ".gemini/antigravity/conversation_summaries.db")
    remaining = args.offset
    next_offset = None
    if path.resolve() != path:
        raise ValueError("不读取链接指向的会话目录")
    entries = []
    try:
        with metadata_copy(path) as db:
            if db is None:
                raise ValueError("未找到会话元数据，无法按标题查找")
            for sid, title, raw, disabled in _rows(db, args.provider):
                identity = _identity(args.provider, args.host, sid)
                title = safe_text(title)
                if disabled or not identity or not title or term.casefold() not in title.casefold():
                    continue
                paths = tuple(canonical(pages.workspace(v, args.host)) for v in raw)
                if (identity in project.excluded or project.limited(identity) or len(paths) > 1
                        or paths and (not paths[0] or project.conflicts(paths[0]))):
                    continue
                if remaining:
                    remaining -= 1
                    continue
                if len(entries) == args.limit:
                    next_offset = args.offset + args.limit
                    break
                item = {"id": identity, "pinned": identity in project.selected, "workspace": paths[0] if paths else ""}
                if args.show_titles:
                    item["title"] = " ".join(title.split())[:72]
                entries.append(item)
    except (sqlite3.Error, OSError) as error:
        raise ValueError("会话元数据格式不兼容或正在变化，无法查找") from error
    return {"project": project.name, "candidates": entries, "next_offset": next_offset,
            "notice": "仅标题匹配，未授权或导入正文"}


def _edit(text, identity, remove):
    """Keep verified grants distinct from legacy, manually selected archives."""
    raw = tomllib.loads(text)
    field = "include" if remove and identity in raw.get("include", []) else "verified_sessions"
    original = raw.get(field, [])
    if remove:
        updated = [item for item in original if item != identity]
    else:
        updated = original + [identity]
    return _edit_list(text, field, updated)


def _edit_list(text, field, updated):
    raw = tomllib.loads(text)
    literal = json.dumps(updated, ensure_ascii=False)
    expected = {**raw, field: updated}
    if field not in raw:
        eol = "\r\n" if "\r\n" in text else "\n"
        changed = field + " = " + literal + eol + text
    else:
        line = re.compile(rf"^([ \t]*{field}[ \t]*=[ \t]*)\[[^\]\r\n]*\]([ \t]*(?:#[^\r\n]*)?)(\r?\n|$)", re.M)
        if not updated and field in ("verified_sessions", "bookmarks"):
            del expected[field]
            changed, n = line.subn(lambda m: m[2] + m[3] if m[2].strip() else "", text)
        else:
            changed, n = line.subn(lambda m: m[1] + literal + m[2] + m[3], text)
        if n != 1:
            raise ValueError("仅支持单行的会话数组，保留现有配置")
    if tomllib.loads(changed) != expected:
        raise ValueError("不能安全修改该配置，未写入")
    return changed


def _check_link(candidate, identity, existing, path):
    origin, sid = identity.split(":", 1)
    provider, host = origin.split("@", 1)
    if provider == "antigravity":
        # Verify ancestry and every workspace from the same snapshot, even
        # when several URIs prevent choosing one automatic workspace.
        home = candidate.homes[host]
        source = antigravity.selected(home, host, sid)
        if source is None:
            raise ValueError("未找到可核实的主会话，不会扩大范围")
        root = home / ".gemini/antigravity"
        with metadata_copy(root / "conversation_summaries.db") as db:
            if db is None:
                raise ValueError("无法确认 Antigravity 主会话，未关联")
            workspaces, parents = antigravity._read_tables(db, strict=True)
            if (sid in parents or db.execute("SELECT count(*) FROM conversation_summaries "
                                             "WHERE conversation_id=?", (sid,)).fetchone()[0] != 1):
                raise ValueError("无法确认 Antigravity 主会话，未关联")
            lineage = antigravity._lineage(sid, workspaces, parents, conflicts=candidate.conflicts)
            if lineage is None:
                raise ValueError("该会话与其他项目工作区冲突，或无法验证主会话归属")
            source = replace(source, workspace=lineage[0])
    else:
        source = next((s for s in candidate.sources(provider) if key(s) == identity), None)
        if source is None or source.parent or not canonical(source.workspace) or source.path.suffix != ".jsonl":
            raise ValueError("未找到可核实的主会话，或与其他项目冲突，不会扩大范围")
    if canonical(source.workspace) in candidate.roots:
        raise ValueError("该会话已经按工作区纳入，无须重复关联")
    for other_path, other in existing:
        if other_path != path and other.accepts(source):
            raise ValueError("该会话已被其他项目选中，不能重复关联")


def run(args, current, path, entries):
    apply = getattr(args, "apply", False)
    if args.project_action in ("find", "candidates"):
        return _titles(args, current)
    before = path.read_bytes()
    text = before.decode("utf-8")
    if Project.parse(text) != current:
        raise ValueError("项目配置发生变化，请重试")
    remove = args.project_action == "unlink"
    if not remove and current.limited(args.id):
        raise ValueError("该会话只按指定消息共享，不能整段关联")
    if (args.id in current.selected) != remove:
        raise ValueError("该会话未显式关联" if remove else "该会话已经显式关联")
    changed = _edit(text, args.id, remove)
    candidate = Project.parse(changed)
    if not remove:
        _check_link(replace(candidate, foreign_roots=current.foreign_roots), args.id, entries, path)
    if apply:
        atomic_write(path, changed.encode(), before)
    return {"project": current.name, "action": args.project_action, "applied": apply,
            "id": args.id, "included_ids": len(candidate.selected),
            "notice": ("只解除 ID 关联，工作区规则仍有效。" if remove else
                       "将允许检索该会话的可见历史及后续追加内容。") +
                      "授权变更后旧索引停止返回，下次刷新重建。"}
