"""Discover Markdown by metadata and grant or revoke one local file at a time."""
import hashlib
from collections import Counter
import json
import os
from pathlib import Path
import re
import sqlite3
from stat import S_ISREG
import sys
import tomllib

from .adapters import antigravity
from .adapters.snapshot import metadata_copy
from .links import _identity
from .path_identity import same_existing_path
from .store import atomic_write
from .privacy import safe_text
from .scope import HOSTS, READERS, Project, canonical, key


_ROOTS = {"codex": (".codex/memories", ".codex/memories_v2"),
          "antigravity": (".gemini/antigravity/brain",)}
_SKIP = {"node_modules", "vendor", "venv", "__pycache__", "site-packages", "build",
         "dist", "cache", "tmp", "logs", "backup", "backups", "private", "secrets",
         "credentials", "subagents", "subtasks", "sessions", "plugins", "skills"}


def configure(commands):
    p = commands.add_parser("documents", allow_abbrev=False, help="按相对路径发现可选记忆和 Brain 文档")
    p.add_argument("--host", choices=HOSTS)
    p.add_argument("--provider", "--from", choices=list(READERS))
    p.add_argument("--term", default="", help="匹配路径或引用，不搜索正文")
    p.add_argument("--kind", choices=("memory", "artifact", "scratch"), help="按文件位置区分来源")
    p.add_argument("--attached", action="store_true", help="只查当前配置，含离线文档")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--offset", type=int, default=0)
    for name, label in (("attach", "关联"), ("detach", "撤回")):
        p = commands.add_parser(name, allow_abbrev=False, help=f"预览{label}单个文档")
        p.add_argument("ref", metavar="REF", help="当前项目 documents 返回的引用")
        p.add_argument("--apply", action="store_true", help="确认修改本项目配置")


def _brain(project, host, cache):
    """Accept only independently verified root sessions for new Brain grants."""
    slot = ("brain-documents", host)
    if slot not in cache:
        home = project.homes[host]
        path = home / ".gemini/antigravity/conversation_summaries.db"
        cache[slot] = set()
        try:
            if path.resolve() != path:
                return cache[slot]
            with metadata_copy(path) as db:
                if db is None:
                    return cache[slot]
                spaces, parents = antigravity._read_tables(db, strict=True)
                columns = {r[1] for r in db.execute("PRAGMA table_info(conversation_summaries)")}
                sql = ("SELECT conversation_id FROM conversation_summaries "
                       "GROUP BY conversation_id HAVING count(*)=1")
                if "nesting_depth" in columns:
                    sql += " AND nesting_depth=0"
                if "killed" in columns:
                    sql += " AND killed=0"
                for sid, in db.execute(sql):
                    identity = _identity("antigravity", host, sid)
                    if not identity or sid in parents or identity in project.excluded:
                        continue
                    paths = {canonical(v) for v in spaces[sid]}
                    if len(paths) > 1 or "" in paths:
                        continue
                    workspace = next(iter(paths), "")
                    if project.conflicts(workspace):
                        continue
                    same_home = workspace == canonical(str(home)) or (
                        sys.platform == "darwin" and bool(workspace)
                        and same_existing_path(Path(workspace), home)
                    )
                    if (workspace == "" or same_home or identity in project.selected or
                            project.inside_root(workspace)):
                        cache[slot].add(sid)
        except (sqlite3.Error, OSError, RuntimeError, ValueError):
            cache[slot] = set()
    return cache[slot]


def _safe(name):
    return (name.isprintable() and not name.startswith((".", "~")) and name.casefold() not in _SKIP
            and ":" not in name and "\\" not in name and safe_text(name) == name)


def permitted(project, source, cache):
    """Recheck a configured document at refresh and cached retrieval time."""
    if key(source) in project.excluded:
        return False
    home = project.homes[source.host]
    for prefix in _ROOTS[source.provider]:
        root = home / prefix
        if source.path.is_relative_to(root):
            break
    else:
        return False
    parts = source.path.relative_to(root).parts
    if source.path.suffix != ".md" or not all(map(_safe, parts)):
        return False
    if source.provider == "codex":
        return True
    if len(parts) < 2 or f"antigravity@{source.host}:{parts[0]}" in project.excluded:
        return False
    # Legacy standalone profiles can point at an offline archive. Grants
    # created through attach always require proof, even after DB removal.
    if (not project.foreign_roots and key(source) not in project.verified_docs
            and not os.path.lexists(home / ".gemini/antigravity/conversation_summaries.db")):
        return True
    return parts[0] in _brain(project, source.host, cache)


def item(project, provider, host, path):
    rel = path.relative_to(project.homes[host]).as_posix()
    identity = [str(project.directory), provider, host, str(path)]
    ref = "d-" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:20]
    kind = ("memory" if provider == "codex" else
            "scratch" if "scratch" in Path(rel).parts[4:-1] else "artifact")
    return dict(ref=ref, provider=provider, host=host, path=rel, kind=kind)


def _scan(project, args, reserved):
    from .index import MAX_BODY

    cache = {}
    for host, home in project.homes.items():
        for provider, prefixes in _ROOTS.items():
            if (getattr(args, "host", None) not in (None, host) or
                    getattr(args, "provider", None) not in (None, provider)):
                continue
            for prefix in prefixes:
                root = home / prefix
                if root.resolve() != root or not root.is_dir():
                    continue
                allowed = _brain(project, host, cache) if provider == "antigravity" else None
                for base, dirs, files, fd in os.fwalk(root, follow_symlinks=False):
                    folder = Path(base)
                    dirs[:] = [d for d in dirs if _safe(d)]
                    if provider == "antigravity" and folder == root:
                        dirs[:] = [d for d in dirs if allowed and d in allowed]
                        continue
                    for name in files:
                        path = folder / name
                        if path.suffix != ".md" or not _safe(name) or canonical(str(path)) in reserved:
                            continue
                        try:
                            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        if (S_ISREG(st.st_mode) and st.st_nlink == 1 and 0 < st.st_size <= MAX_BODY
                                and os.access(name, os.R_OK, dir_fd=fd, follow_symlinks=False)):
                            yield item(project, provider, host, path)


def _listing(args, project, attached, reserved):
    term = args.term.strip()
    if args.host and args.host not in project.homes:
        raise ValueError("该项目未登记这个主机")
    if (not 1 <= args.limit <= 20 or args.offset < 0 or len(term.encode()) > 128
            or safe_text(term) != term or not term.isprintable()):
        raise ValueError("请使用非敏感短关键词、非负偏移和 1–20 的条数")
    refs = {item["ref"] for item in attached}
    rows = []
    for item in attached if args.attached else _scan(project, args, reserved):
        if args.provider and item["provider"] != args.provider or args.host and item["host"] != args.host:
            continue
        if args.kind and args.kind != item["kind"]:
            continue
        path = item["path"]
        if not path.isprintable() or safe_text(path) != path:
            path = ""
        if term.casefold() in path.casefold() or term.casefold() in item["ref"]:
            rows.append({**item, "path": path, "attached": item["ref"] in refs})
    rows.sort(key=lambda row: (row["kind"] == "scratch", row["host"], row["provider"], row["path"]))
    return dict(project=project.name, total=len(rows), attached=len(attached),
                by_kind=dict(Counter(row["kind"] for row in rows)),
                candidates=rows[args.offset:args.offset + args.limit],
                notice="只列 Markdown 路径和引用。")


_HEADER = re.compile(r"[ \t]*\[\[[ \t]*documents[ \t]*\]\][ \t]*(#.*)?")
_REQUIRE = re.compile(r"[ \t]*require_summary[ \t]*=[ \t]*true[ \t]*(#.*)?")
_FIELD = re.compile(r"""[ \t]*(?:provider|host|path)[ \t]*=[ \t]*(?:"(?:[^"\\]|\\.)*"|'[^']*')[ \t]*(#.*)?""")


def _edit(text, item, remove: int | None):
    raw = tomllib.loads(text)
    docs = raw.get("documents", [])
    lines = text.splitlines(keepends=True)
    headers = [i for i, line in enumerate(lines) if _HEADER.fullmatch(line.rstrip("\r\n"))]
    error = "仅支持可无损编辑的 [[documents]] 单行字段，原配置已保留"
    if len(headers) != len(docs) or not headers and "documents" in raw:
        raise ValueError(error)
    end = "\r\n" if "\r\n" in text else "\n"
    if remove is not None:
        start = headers[remove]
        remaining = 1 + len(docs.pop(remove))
        if not docs:
            del raw["documents"]
        for i in range(start, len(lines)):
            line = lines[i].rstrip("\r\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            match = (_HEADER if i == start else _FIELD).fullmatch(line)
            if i != start and not match:
                match = _REQUIRE.fullmatch(line)
            if not match:
                raise ValueError(error)
            lines[i] = line[match.start(1):] + lines[i][len(line):] if match[1] else ""
            remaining -= 1
            if not remaining:
                break
        changed = "".join(lines)
        if not text.endswith("\n") and not any(lines[start:]):
            changed = changed.removesuffix(end)
    else:
        raw["documents"] = [*docs, item]
        fields = [f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in item.items()]
        block = end.join(["[[documents]]", *fields])
        changed = text + (block + end if text.endswith("\n") else end + block)
    if tomllib.loads(changed) != raw:
        raise ValueError(error)
    return changed


def run(args, project, path, entries):
    apply = getattr(args, "apply", False)
    reserved = {canonical(str(doc.path)) for p, other in entries if p != path for doc in other.docs}
    attached = [item(project, s.provider, s.host, s.path) for s in project.docs]
    if args.project_action == "documents":
        return _listing(args, project, attached, reserved)
    removing = args.project_action == "detach"
    if not re.fullmatch("d-[0-9a-f]{20}", args.ref):
        raise ValueError("请使用当前项目的完整文档引用")
    if not removing and any(row["ref"] == args.ref for row in attached):
        raise ValueError("该文档已关联")
    items = attached if removing else _scan(project, args, reserved)
    matches = [(i, row) for i, row in enumerate(items) if row["ref"] == args.ref]
    if len(matches) != 1:
        raise ValueError("无法唯一核实文档，请检查引用、文件状态和项目归属")
    ordinal, selected = matches[0]
    before = path.read_bytes()
    text = before.decode()
    if Project.parse(text) != project:
        raise ValueError("项目配置发生变化，请重试")
    entry = {k: selected[k] for k in ("provider", "host", "path")}
    if entry["provider"] == "antigravity":
        entry["require_summary"] = True
    changed = _edit(text, entry, ordinal if removing else None)
    candidate = Project.parse(changed)
    if not removing:
        doc = candidate.docs[-1]
        if key(doc) in project.excluded or doc.path in {s.path for s in project.docs}:
            raise ValueError("该来源已关联，不能重复授权")
        info = doc.path.lstat()
        if not S_ISREG(info.st_mode) or info.st_nlink != 1 or doc.path.resolve() != doc.path:
            raise ValueError("文档路径发生变化，未授权")
    if apply:
        atomic_write(path, changed.encode(), before)
    return dict(project=project.name, action=args.project_action, applied=apply,
                ref=args.ref, path=safe_text(selected["path"]), documents=len(candidate.docs),
                notice=("撤回该路径授权，保留原文。" if removing else "允许检索该路径的当前和后续正文。")
                       + "授权变化后旧索引停用，下次刷新重建。")
