"""CLI for a single local operator. Settings never come from the current checkout."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys

from . import __version__, binding, bookmarks, doctor, documents, index, links, notes, profiles, rules, scope
from .adapters.snapshot import metadata_request
from .preflight import guarded

_CLIENTS = tuple(scope.READERS)
_CHECKOUT = Path(__file__).resolve().parents[2]


def _parser():
    ap = argparse.ArgumentParser(prog="ai-bridge", allow_abbrev=False,
                                 description="按需接续和检索，只读两端原生数据")
    ap.add_argument("--version", action="version", version=__version__)
    select = ap.add_mutually_exclusive_group()
    select.add_argument("-p", "--project", help="指定已登记的项目")
    select.add_argument("--here", action="store_true", help="使用当前绑定或登记的工作区")
    select.add_argument("-c", "--config", type=Path, help="独立配置仅用于历史查询和诊断")
    ap.add_argument("--as", dest="actor", help="缺少客户端身份时，显式指定已核实的客户端@wsl:ID")
    sub = ap.add_subparsers(dest="action", required=True)
    commands = profiles.configure(sub.add_parser("project", help="项目、授权、记忆和规则"))
    for module in (links, documents, bookmarks):
        module.configure(commands)
    commands.add_parser("plan", help="预览授权来源计数")
    s = commands.add_parser("sync", help="刷新可丢弃的历史缓存", allow_abbrev=False)
    s.add_argument("--rebuild", action="store_true")
    commands.add_parser("rule", help="预览指定的单条用户规则").add_argument("name")
    m = commands.add_parser("memory", allow_abbrev=False, help="按需查看或明确更新共享 Markdown")
    m.add_argument("--scope", choices=("project", "preferences", "rules"), default="project")
    m.add_argument("--term")
    m.add_argument("--offset", type=int, default=0)
    edit = m.add_mutually_exclusive_group()
    edit.add_argument("--append", action="store_true", help="从标准输入追加已确认的内容")
    edit.add_argument("--replace", metavar="VERSION", help="用标准输入替换指定版本，需明确确认")
    edit.add_argument("--native", metavar="ID", help="只读已独立授权的单条 Codex 主会话原生记忆")
    m.add_argument("--apply", action="store_true", help="确认写入")
    b = sub.add_parser("bind", allow_abbrev=False, help="绑定当前聊天，默认从下次提问开始")
    action = b.add_mutually_exclusive_group()
    action.add_argument("--replace", action="store_true", help="替换本端，沿用对端的原共享范围")
    action.add_argument("--restart", action="store_true", help="从本轮重新设置同一聊天的共享起点")
    action.add_argument("--remove", choices=_CLIENTS, help="解除指定端的绑定，不改变历史授权")
    b.add_argument("--include-current", action="store_true", help="明确要求共享本次请求及后续答复")
    r = sub.add_parser("resume", allow_abbrev=False, help="读取对端新增答复")
    r.add_argument("--turns", type=int, choices=(1, 2, 3), default=1)
    view = r.add_mutually_exclusive_group()
    view.add_argument("--replay", action="store_true", help="重看最近内容，不动读取进度")
    view.add_argument("--reset", action="store_true", help="从最近一轮恢复增量进度")
    s = sub.add_parser("search", allow_abbrev=False, help="按字面搜索独立授权的原文")
    s.add_argument("query")
    s.add_argument("--from", dest="provider", choices=_CLIENTS, default="")
    s.add_argument("--limit", type=int, choices=(1, 2, 3), default=3)
    s.add_argument("--compact", action="store_true", help="合并相同来源标记")
    s.add_argument("--documents", action="store_true", help="只查指定文档")
    e = sub.add_parser("expand", allow_abbrev=False, help="核对来源后展开引用")
    e.add_argument("ref")
    for cmd in (s, e):
        cmd.add_argument("--cached", action="store_true", help="只查有效历史缓存")
    sub.add_parser("status", help="查看绑定关系和上次交付时间")
    d = sub.add_parser("doctor", allow_abbrev=False, help="诊断来源、版本和索引")
    d.add_argument("--probe", action="store_true", help="在内存中复核授权历史，可能较慢")
    return ap


def _history(args, project):
    command = args.project_action if args.action == "project" else args.action
    if command == "doctor":
        return doctor.check(project, _CHECKOUT, Path.home(), probe=args.probe)
    if command == "plan":
        sources = list(project.sources())
        return dict(project=project.name, missing_ids=len(project.selected - {scope.key(s) for s in sources}),
                    granted_bookmarks=len(project.bookmarks),
                    sources={p: sum(s.provider == p and s.path.is_file() for s in sources) for p in _CLIENTS},
                    missing_documents=sum(d not in sources or not d.path.is_file() for d in project.docs))
    if command == "sync":
        return index.sync(project, args.rebuild)
    if command == "expand":
        return index.expand(project, args.ref, refresh=not args.cached)
    if command == "search":
        out = index.search(project, args.query, args.provider, args.limit,
                           refresh=not args.cached, documents=args.documents)
        if args.compact and len(out["results"]) > 1 and len({r["source"] for r in out["results"]}) == 1:
            for hit in out["results"]:
                out["source"] = hit.pop("source")
        return out
    raise ValueError("此操作需要在登记的项目中运行")


def _choose(entries, args, who):
    projects = [p for _, p in entries]
    bound = []
    cwd = scope.canonical(str(Path.cwd().resolve()))
    workspace = [p for p in projects if cwd in p.roots]
    if who and not (args.action == "doctor" and (args.project or workspace)):
        provider, sid = who
        owners = [(p, binding.Pair(p).ends.get(provider)) for p in projects]
        active = [(p, end) for p, end in owners if end]
        if provider == "codex" and active and not any(s["session"] == sid for _, s in active):
            try:
                sid = binding.current.resolve(Path.home(), provider, sid).session
            except ValueError:
                pass
        bound = [p for p, item in active if item["session"] == sid]
    if bound and (args.project and bound[0].name != args.project or workspace and workspace != bound):
        raise ValueError("当前绑定与指定项目或工作目录冲突，请核对项目")
    matches = [p for p in projects if p.name == args.project] if args.project else bound or workspace
    if not matches:
        raise ValueError("当前聊天或目录未登记，请用 project list 和 -p 指明项目")
    project = scope._resolve(projects, matches)
    if bound and args.action not in ("doctor", "status", "bind", "resume", "expand") and getattr(
            args, "project_action", None) not in ("unbookmark", "unlink", "detach"):
        binding.Pair(project).verified(*who)
    return project


@metadata_request()
@guarded
def _run(args, emit=None):
    action, op = args.action, getattr(args, "project_action", None)
    if op == "rule":
        return rules.lookup(Path.home(), args.name)
    directory = scope.home() / "config"
    if args.config:
        path = args.config.expanduser().resolve(strict=True)
        if path.parent == directory:
            with scope.registry_lock(directory):
                return _history(args, scope.named(directory, path))
        return _history(args, scope.Project.load(path))
    if op in ("list", "add"):
        if args.project:
            raise ValueError("登记项目前请去掉 -p")
        if op == "add" and args.apply:
            scope.private_dir(directory)
        elif not directory.exists():
            if op == "list":
                return {"projects": []}
            p, _ = profiles._draft(args, directory, Path.cwd())
            return dict(project=p.name, roots=sorted(p.roots), applied=False)
        return profiles.run(args, directory, Path.cwd())
    if not directory.exists():
        raise ValueError("尚未登记项目，请在项目目录执行 project add")
    write = action in ("bind", "resume") or getattr(args, "apply", False)
    with scope.registry_lock(directory, write=write):
        entries = list(scope.profiles(directory))
        who = binding.actor(args.actor)
        p = _choose(entries, args, who)
        path, = [file for file, project in entries if project == p]
        if action == "project" and op not in ("plan", "sync"):
            if op == "memory":
                return notes.run(p, args)
            if op in ("link", "messages", "bookmark"):
                targets = {args.id} if op != "bookmark" else {r.partition("/")[0] for r in args.refs}
                binding.check_other_bindings(entries, p.name, targets)
            if op in ("documents", "attach", "detach"):
                return documents.run(args, p, path, entries)
            if op in ("messages", "bookmarks", "bookmark", "unbookmark"):
                return bookmarks.run(args, p, path, entries)
            return links.run(args, p, path, entries)
        if action == "expand" and args.ref.startswith("b") and args.ref.count(".") == 1:
            return binding.Pair(p).expand(who, args.ref)
        if action not in ("bind", "resume", "status"):
            return _history(args, p)
        pair = binding.Pair(p)
        if action == "status":
            return doctor.status(pair)
        if action == "bind":
            if args.remove and args.include_current:
                raise ValueError("解绑不能指定共享起点")
            return pair.change(who, entries, remove=args.remove, include=args.include_current,
                               replace=args.replace, restart=args.restart)
        result = pair.resume(who, args.turns, replay=args.replay, reset=args.reset)
        if args.replay or result.get("superseded"):
            return result
        notes.notify(pair, who[0], result)
        if emit is None:
            return result  # Programmatic previews do not acknowledge delivery.
        emit(result)
        pair.save()


def _emit(result):
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")), flush=True)


def main(argv=None):
    args = _parser().parse_args(argv)
    mask = os.umask(0o077)
    try:
        if args.action == "project" and args.project_action == "memory" and (args.append or args.replace is not None):
            args.input = sys.stdin.read(16385)
            if len(args.input.encode()) > 16384:
                raise ValueError("单次最多写入 16 KiB")
        result = _run(args, _emit)
        if result is not None:
            _emit(result)
        return 0
    except (OSError, ValueError, sqlite3.Error, TypeError, RuntimeError) as error:
        reason = type(error).__name__
        if type(error) is ValueError and str(error) and ord(str(error)[0]) > 127:
            reason = str(error)
        print(f"操作未完成，{reason}。", file=sys.stderr)
        return 2
    finally:
        os.umask(mask)
