"""Metadata-only candidate discovery and whole-session authorization. No chat body reads."""
from collections import Counter
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
import tomllib

from . import binding
from .adapters import antigravity, pages
from .adapters.snapshot import metadata_copy
from .path_identity import same_alias_path, same_existing_path
from .privacy import safe_text
from .store import atomic_write
from .scope import HOSTS, READERS, Project, canonical, key


def configure(commands):
    find = commands.add_parser("candidates", aliases=["find"], allow_abbrev=False, help="按标题查找当前项目可选的会话，不读聊天正文")
    inventory = commands.add_parser("inventory", allow_abbrev=False, help="按客户端盘点主聊天元数据、授权和绑定")
    for cmd in (find, inventory):
        cmd.add_argument("provider", choices=list(READERS))
        cmd.add_argument("--host", choices=HOSTS, default="wsl")
        cmd.add_argument("--show-titles", action="store_true", help="显式显示有限的标题预览")
        cmd.add_argument("--limit", type=int, default=5 if cmd is find else 20)
        cmd.add_argument("--offset", type=int, default=0, help="跳过指定数量的合格候选，默认 0")
    group = find.add_mutually_exclusive_group(required=True)
    group.add_argument("--title", help="标题中包含的字词")
    group.add_argument("--recent", action="store_true", help="只取最近的会话")
    batch = commands.add_parser("migrate", allow_abbrev=False, help="按完整 ID 批量预览或变更本项目整段历史关联")
    batch.add_argument("--link", metavar="ID", action="append", default=[], help="授权过去和未来的可见问答，可重复")
    batch.add_argument("--unlink", metavar="ID", action="append", default=[], help="取消显式关联，可重复")
    batch.add_argument("--plan", help="本次预览返回的摘要")
    batch.add_argument("--apply", action="store_true", help="核验 --plan 并一次性提交本项目配置")
    for action, label in (("link", "关联"), ("unlink", "解除显式关联")):
        command = commands.add_parser(action, allow_abbrev=False, help="预览" + label + "指定会话")
        command.add_argument("id", help="完整的来源 ID，按当前工作区选择项目")
        command.add_argument("--apply", action="store_true", help="确认修改私有配置")


def _identity(provider, host, sid):
    if (not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", sid)
            or sid in {".", ".."} or safe_text(sid) != sid):
        return None
    return f"{provider}@{host}:{sid}"


def _rows(db, provider, *, titles=True):
    """Read a fixed list of metadata fields, even when new client columns appear."""
    db.row_factory = sqlite3.Row
    if provider == "codex":
        table, sid, updated = "threads", "id", "updated_at"
        required = {"id", "cwd", "thread_source", "agent_path", "archived"}
        parents = {"attached_thread_parent_id", "parent_thread_id", "forked_from_id"}
        optional = parents | {"history_mode"}
    else:
        table, sid, updated = "conversation_summaries", "conversation_id", "last_user_input_time"
        required = {"conversation_id"}
        optional = {"nesting_depth", "killed", "project_id"}
        workspaces, parents = antigravity._read_tables(db, strict=True)
    columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
    if not required <= columns:
        raise ValueError("缺少会话元数据列")
    if titles and "title" in columns:
        required.add("title")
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
                    or any(row[p] is not None for p in parents & columns)):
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
        yield identity, row["title"] if "title" in required else "", paths, disabled


def _sessions(project, provider, host, *, titles=True):
    """Only eligible main-chat metadata. Titles stay private unless explicitly requested."""
    if host not in project.homes:
        raise ValueError("该项目未登记这个主机")
    path = project.homes[host] / (".codex/state_5.sqlite" if provider == "codex"
                                  else ".gemini/antigravity/conversation_summaries.db")
    if path.resolve() != path:
        raise ValueError("不读取链接指向的会话目录")
    try:
        with metadata_copy(path) as db:
            if db is None:
                raise ValueError("未找到会话元数据，无法核对主会话")
            for sid, title, raw, disabled in _rows(db, provider, titles=titles):
                identity = _identity(provider, host, sid)
                if disabled or not identity or identity in project.excluded or len(raw) > 1:
                    continue
                workspace = canonical(pages.workspace(next(iter(raw)), host)) if raw else ""
                if raw and (not workspace or project.conflicts(workspace)):
                    continue
                yield identity, title, workspace
    except (sqlite3.Error, OSError) as error:
        raise ValueError("会话元数据格式不兼容或正在变化，无法查找") from error


def _titles(args, project):
    term = args.title.strip() if args.title is not None else ""
    if (not 1 <= args.limit <= 20 or args.offset < 0 or (not args.recent and not term)
            or len(term.encode()) > 128 or safe_text(term) != term):
        raise ValueError("请指定非敏感的短标题、非负偏移和 1–20 的条数")
    remaining = args.offset
    next_offset = None
    entries = []
    for identity, title, workspace in _sessions(project, args.provider, args.host):
        title = safe_text(title)
        if project.limited(identity) or not title or term.casefold() not in title.casefold():
            continue
        if remaining:
            remaining -= 1
            continue
        if len(entries) == args.limit:
            next_offset = args.offset + args.limit
            break
        item = {"id": identity, "pinned": identity in project.selected, "workspace": workspace}
        if args.show_titles:
            item["title"] = " ".join(title.split())[:72]
        entries.append(item)
    return {"project": project.name, "candidates": entries, "next_offset": next_offset,
            "notice": "仅标题匹配，未授权或导入正文"}


def _inventory(args, project, entries):
    if not 1 <= args.limit <= 20 or args.offset < 0:
        raise ValueError("请指定非负偏移和 1–20 的条数")
    prefix = f"{args.provider}@{args.host}:"
    own, foreign, attached = set(), set(), set()
    if args.host == "wsl":
        for _, other in entries:
            endpoint = binding.Pair(other).ends.get(args.provider)
            if endpoint:
                target = own if other.name == project.name else foreign
                target.add(prefix + endpoint["session"])
                if target is own and endpoint.get("history"):
                    attached.add(prefix + endpoint["session"])
    tracked = {i for i in project.selected | project.bookmarked | own if i.startswith(prefix)}

    def rows():
        for identity, title, workspace in _sessions(project, args.provider, args.host, titles=args.show_titles):
            if identity in foreign or (identity in project.other_bookmarks and identity not in project.bookmarked):
                continue
            home_ws = canonical(str(project.homes[args.host]))
            is_home = workspace == home_ws or (
                sys.platform == "darwin" and bool(workspace)
                and same_existing_path(Path(workspace), Path(home_ws))
            )
            location = ("no_project" if not workspace else "project" if project.owns_root(workspace) else
                        "home" if is_home else "other")
            tracked.discard(identity)
            yield identity, title, location
        # A stale ID is never a candidate for automatic removal.
        for identity in sorted(tracked):
            if safe_text(identity) == identity:
                yield identity, "", "unknown"

    counts, locations, items = Counter(), Counter(), []
    stop = args.offset + args.limit
    for pos, (identity, title, location) in enumerate(rows()):
        history = ("messages" if identity in project.bookmarked else "explicit" if identity in project.selected
                   else "workspace" if location == "project" else "binding" if identity in attached else "none")
        counts[history] += 1
        locations[location] += 1
        if args.offset <= pos < stop:
            item = dict(id=identity, location=location, history=history, bound=identity in own,
                        available=location != "unknown")
            if args.show_titles and history != "messages" and title:
                item["title"] = " ".join(safe_text(title).split())[:72]
            items.append(item)
    return dict(project=project.name, total=counts.total(), history=counts, locations=locations, sessions=items,
                next_offset=stop if stop < counts.total() else None,
                notice="只盘点主聊天元数据。binding 表示随绑定撤销的历史授权，可用性请用 doctor --probe 核实。")


def _edit(text, add, remove):
    """Remove explicit IDs from either grant type. New grants always require verification."""
    raw = tomllib.loads(text)
    for field in ("include", "verified_sessions"):
        old = raw.get(field, [])
        updated = [item for item in old if item not in remove]
        if field == "verified_sessions":
            updated.extend(add)
        if updated != old:
            text = _edit_list(text, field, updated)
    return text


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


def _check_link(candidate, identity, existing, path, codex_sources):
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
        source = codex_sources.get(identity)
        if source is None or source.parent or not canonical(source.workspace) or source.path.suffix != ".jsonl":
            raise ValueError("未找到可核实的主会话，或与其他项目冲突，不会扩大范围")
    if candidate.owns_root(source.workspace):
        raise ValueError("该会话已经按工作区纳入，无须重复关联")
    for other_path, other in existing:
        if other_path != path and other.accepts(source):
            raise ValueError("该会话已被其他项目选中，不能重复关联")
    return source


def _plan(project, path, before, add, remove, sources):
    """Tie a preview to one registry file, exact IDs and their current native ownership."""
    metadata = {}
    for route in sorted({(s.provider, s.host) for s in sources.values()}):
        for identity, title, workspace in _sessions(project, *route):
            if identity in sources:
                metadata[identity] = (str(title), workspace)
    proof = []
    for identity, source in sources.items():
        src_ws = canonical(source.workspace)
        meta_ws = metadata[identity][1] if identity in metadata else ""
        same_ws = meta_ws == src_ws or (
            bool(meta_ws) and bool(src_ws) and same_alias_path(Path(meta_ws), Path(src_ws))
        )
        if identity not in metadata or not same_ws:
            raise ValueError("主会话元数据缺失或归属不一致，请重新盘点")
        # A grant includes future appends. Bind to the original file and owner, not its growing length.
        first = source.pages[0].path if source.pages else source.path
        st = first.stat()
        proof.append((identity, metadata[identity], binding._origin(source), st.st_dev, st.st_ino))
    token = hashlib.sha256(before)
    token.update(json.dumps([str(path), add, sorted(remove), proof], sort_keys=True).encode())
    return token.hexdigest()


def run(args, current, path, entries):
    op = args.project_action
    if op in ("find", "candidates"):
        return _titles(args, current)
    if op == "inventory":
        return _inventory(args, current, entries)
    batch = op == "migrate"
    if batch:
        add, remove = sorted(args.link), set(args.unlink)
        if not (add or remove) or len(set(add) | remove) != len(add) + len(args.unlink):
            raise ValueError("请提供至少一个完整会话 ID，不能重复或同时关联及解除")
    else:
        add, remove = ([args.id], set()) if op == "link" else ([], {args.id})
    before = path.read_bytes()
    text = before.decode("utf-8")
    if Project.parse(text) != current:
        raise ValueError("项目配置发生变化，请重试")
    if any(current.limited(i) for i in add):
        raise ValueError("该会话只按指定消息共享，不能整段关联")
    if current.excluded.intersection(add):
        raise ValueError("该会话已被其他项目选中，不能重复关联")
    if current.selected.intersection(add):
        raise ValueError("该会话已经显式关联")
    if not remove <= current.selected:
        raise ValueError("该会话未显式关联")
    if batch and add:
        binding.check_other_bindings(entries, current.name, add)
    changed = _edit(text, add, remove)
    if len(changed.encode()) > 256 * 1024:
        raise ValueError("配置超过 256 KiB，请缩减本次授权范围")
    candidate = replace(Project.parse(changed), foreign_roots=current.foreign_roots)
    codex_ids = {i for i in add if i.startswith("codex@")}
    codex_sources = {}
    if codex_ids:
        codex_sources = {key(s): s for s in candidate.sources("codex") if key(s) in codex_ids}
    sources = {i: _check_link(candidate, i, entries, path, codex_sources) for i in add}
    result = dict(project=current.name, action=op, applied=args.apply, included_ids=len(candidate.selected))
    if batch:
        plan = _plan(candidate, path, before, add, remove, sources)
        if (args.apply or args.plan is not None) and args.plan != plan:
            raise ValueError("需要匹配的 --plan，预览后配置或会话可能已变化，请重新预览")
        result.update(plan=plan, link=add, unlink=sorted(remove), inverse=dict(unlink=add, link=sorted(remove)))
    else:
        result["id"] = args.id
    result["notice"] = (("将允许检索该会话的可见历史及后续追加内容。" if add else "") +
                        ("只解除 ID 关联，工作区规则和绑定仍有效。" if remove else "") +
                        ("反向操作须重新预览核验，失效来源无法重新授权。" if batch else "") +
                        "授权变更后旧索引停止返回，下次刷新重建。")
    if args.apply:
        atomic_write(path, changed.encode(), before)
    return result
