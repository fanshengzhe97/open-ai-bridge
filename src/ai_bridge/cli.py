"""CLI for a single local operator. Settings never come from the current checkout."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys

from . import __version__, binding, bookmarks, doctor, documents, index, links, profiles, rules, scope, store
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
    commands = profiles.configure(sub.add_parser("project", help="项目、授权和规则"))
    for module in (links, documents, bookmarks):
        module.configure(commands)
    commands.add_parser("plan", help="预览授权来源计数")
    s = commands.add_parser("sync", help="刷新可丢弃的历史缓存", allow_abbrev=False)
    s.add_argument("--rebuild", action="store_true")
    rule = commands.add_parser("rule", allow_abbrev=False, help="只读预览或分页核对单条规则")
    rule.add_argument("name")
    rule.add_argument("--page", help="0 从头阅读，续页传入 next_page，文件变更后需重新读取")
    b = sub.add_parser("bind", allow_abbrev=False, help="绑定当前聊天。普通新绑定允许历史和各级子任务检索和最多 5 轮回填，仅显式同步")
    b.add_argument("name", nargs="?", metavar="PROJECT", help="按名绑定，首次自动登记，不授权目录历史")
    action = b.add_mutually_exclusive_group()
    action.add_argument("--replace", action="store_true", help="替换本端，沿用对端的原共享范围")
    action.add_argument("--restart", action="store_true", help="从本轮重新设置同一聊天的共享起点")
    action.add_argument("--remove", choices=_CLIENTS, help="撤销该端绑定和附带的历史授权，保留独立授权")
    b.add_argument("--history", action=argparse.BooleanOptionalAction,
                   help="绑定期间允许检索本端完整可见历史，不影响已有独立授权")
    b.add_argument("--workers", action=argparse.BooleanOptionalAction,
                   help="授权或撤销本端各级子任务的可见答复与汇报检索。新的整段历史绑定默认开启，复绑保留选择")
    start = b.add_mutually_exclusive_group()
    start.add_argument("--future-only", action="store_true", help="不附带历史授权、不回填。独立历史授权仍有效")
    start.add_argument("--include-current", action="store_true", help="明确要求共享本次请求及后续答复")
    start.add_argument("--backfill", type=int, choices=range(21), metavar="N", help="回填最近 0–20 轮，新建整段历史绑定默认 5 轮，重设或受限绑定默认 0 轮")
    r = sub.add_parser("resume", allow_abbrev=False, help="读取对端新增答复")
    r.add_argument("--turns", type=int, choices=range(1, 21), metavar="1..20")
    view = r.add_mutually_exclusive_group()
    view.add_argument("--replay", action="store_true", help="重看最近内容，不动读取进度")
    view.add_argument("--reset", action="store_true", help="从最近一轮恢复增量进度")
    view.add_argument("--fill", action="store_true", help="补读略过的问答和截断的部分，不消费新问答")
    r.add_argument("--all", dest="all_gaps", nargs="?", const=True, metavar="RANGE",
                   help="仅配合 --fill，按当前缺口核对全部内容。大批量只读，"
                        f"每页最多 {binding.PAGE_BYTES // 1024} KiB。用 --all=下一页的 next_range 继续")
    view.add_argument("--dismiss-gap", action="store_true", help="仅取消本方向的省略提醒，保留同步进度")
    recovery = sub.add_parser("recover", allow_abbrev=False, help="只读恢复绑定范围内近期原文")
    recovery.add_argument("target", nargs="?", default="peer", choices=("local", "peer", "last"),
                          help="last 只重读上次同步的问答，不消费之后的新增内容")
    recovery.add_argument("--turns", type=int, choices=range(1, 21), metavar="1..20")
    recovery.add_argument("--offset", type=int, default=0, help="从最新完整问答向前跳过指定轮数")
    recovery.add_argument("--before-compact", action="store_true", help="仅本端，要求已核实的压缩边界")
    s = sub.add_parser("search", allow_abbrev=False, help="按字面搜索已授权的可见原文")
    s.add_argument("query", nargs="?", help="优先原短语，可空格分词。仅查看近期交接或压缩摘要可省略")
    s.add_argument("--from", dest="provider", choices=_CLIENTS, default="")
    target = s.add_mutually_exclusive_group()
    target.add_argument("--peer", action="store_true", help="仅检索当前绑定对端的整段授权，未授权时拒绝")
    target.add_argument("--session", metavar="ID", help="按 WSL 主聊天完整来源 ID 实时查找，允许未绑定会话")
    target.add_argument("--project", dest="lookup_project", metavar="NAME", help="实时查指定项目的 WSL 主聊天，可跨项目")
    target.add_argument("--all", dest="all_chats", action="store_true", help="显式扫描全部可查的 WSL 主聊天，含未绑定，可能较慢")
    s.add_argument("--trace", choices=("all", "progress", "call", "result", "tools", "summary", "handoff"),
                   help="实时查工作过程。all 合并问答、进度和工具，tools 合并调用和结果。summary 和 handoff 单独查压缩摘要和已收到的 Codex 委托")
    tree = s.add_mutually_exclusive_group()
    tree.add_argument("--workers", action="store_true",
                      help="仅查本端已授权各级子任务，配合 --peer 查对端。每页最多 2 条，不写索引")
    tree.add_argument("--include-workers", action="store_true",
                      help="配合 --trace 一次查绑定主聊天和已授权子任务，分别分页")
    s.add_argument("--prior", action="store_true", help="配合 --peer 只查首批回填之前的授权历史")
    s.add_argument("--or", dest="terms", action="append", default=[], metavar="TERM", help="增加备选查询，共最多 8 个")
    s.add_argument("--around", type=int, choices=range(4), help="前后各 N 轮，0 关闭。--peer 默认只补同一问答")
    x = sub.add_parser("export", allow_abbrev=False, help="向本地管道输出一条已授权会话的可见消息，每行一个 JSON 对象")
    target = x.add_mutually_exclusive_group(required=True)
    target.add_argument("--peer", action="store_true", help="仅限已整段授权的当前对端")
    target.add_argument("--source", metavar="ID", help="指定独立整段授权的 WSL 主聊天，须使用完整来源 ID")
    for cmd in (s, x):
        cmd.add_argument("--since", help="起始时间（含），UTC 日期或带时区的 ISO 时间")
        cmd.add_argument("--until", help="截止时间（不含），UTC 日期或带时区的 ISO 时间")
    s.add_argument("--limit", type=int, choices=(1, 2, 3), help="默认 3 条，各级子任务默认 2 条")
    s.add_argument("--offset", type=int, default=0, help="跳过已去重的有效命中，续页用 next_offset")
    s.add_argument("--compact", action="store_true", help="合并相同来源标记")
    s.add_argument("--documents", action="store_true", help="只查指定文档")
    e = sub.add_parser("expand", allow_abbrev=False, help="核对来源后展开引用")
    e.add_argument("refs", nargs="+", metavar="REF")
    e.add_argument("--batch", action="store_true", help="合并补读最多 8 个引用，共用 12 KiB 正文上限。多个引用自动启用")
    e.add_argument("--tail", action="store_true", help="直接核对长消息的末尾，不能用于 earlier_ref")
    for cmd in (s, e):
        cmd.add_argument("--cached", action="store_true", help="只查有效历史缓存")
    sub.add_parser("status", help="查看绑定关系和上次交付时间")
    d = sub.add_parser("doctor", allow_abbrev=False, help="诊断来源、版本和索引")
    d.add_argument("--probe", action="store_true", help="在内存中复核授权历史，可能较慢")
    return ap


def _expand(args, project):
    """Validate the whole request before emitting any excerpt. Never acknowledge a handoff."""
    if len(args.refs) > 8:
        raise ValueError("单次最多补读 8 个引用")
    refs = list(dict.fromkeys(args.refs))
    batch = args.batch or len(args.refs) > 1
    pair = None if args.config or not project else binding.Pair(project)
    indexed, snapshots = None, {}

    def read(ref, budget):
        nonlocal indexed
        if ref.startswith(("xc.", "xa.", "tc.", "ta.")):
            if args.config or args.cached:
                raise ValueError("跨会话引用只支持在本机实时核验")
            from . import lookup
            item = lookup.expand(args.registry, ref, budget, args.tail, snapshots, refs)
            if not batch:
                return {"kind": "[AI-BRIDGE-RECALL]", **item}
        elif ref.startswith(("wc.", "wa.", "uc.", "ua.")):
            if not pair or args.cached:
                raise ValueError("子任务引用仅可在绑定主聊天内实时核验")
            from . import workers
            item = workers.expand(pair, binding.actor(args.actor), ref, budget=budget, tail=args.tail, snapshots=snapshots, refs=refs)
        elif pair and ref.startswith("b") and ref.count(".") == 1:
            item = pair.expand(binding.actor(args.actor), ref, budget=budget, tail=args.tail, snapshots=snapshots)
        elif ref.startswith("xm"):
            if args.tail:
                raise ValueError("--tail 不能用于图片引用")
            if indexed is None:
                indexed = pair.search_project() if pair else project
            item = index.expand_media(indexed, ref, refresh=not args.cached)
        else:
            if indexed is None:
                indexed = pair.search_project() if pair else project
            item = index.expand(indexed, ref, refresh=not args.cached, budget=budget, tail=args.tail)
        return {"ref": ref, **item.get("result", item)} if batch else item

    def size(part):
        return len(part.get("text", part.get("excerpt", "")).encode()) + sum(
            binding._shown_size(m) for row in part.get("turns", ()) for m in (row["request"], *row["answers"]))

    if not batch:
        return read(refs[0], None)
    # Measure each item once within the overall cap. Give unused space back
    # to longer items, re-rendering only clipped ones so references stay exact.
    parts = [read(ref, binding.PAGE_BYTES) for ref in refs]
    # Body budgets alone miss JSON escaping and ranges with many citations.
    # Rebalance all references together and never silently lose the last one.
    remaining = binding.PAGE_BYTES
    while True:
        cap = remaining
        for rank, (length, i) in enumerate(sorted((size(part), i) for i, part in enumerate(parts))):
            budget = remaining // (len(parts) - rank)
            if length > budget:
                parts[i] = read(refs[i], budget)
                length = size(parts[i])
            remaining -= length
        if len(store.json_line(parts).encode()) <= 16 * 1024 - 256:
            break
        remaining = cap // 2
        if remaining < 256 * len(parts):
            raise ValueError("引用过多或格式过长，未推进进度，请分成更小批次核对")
    result = {"kind": "[AI-BRIDGE-RECALL]"}
    # Expanding an earlier range can itself clip a question or an answer.
    # Name those parts without echoing their references or marking them read.
    partial = [i for i, part in enumerate(parts, 1)
               if part.get("next_ref") or part.get("previous_ref") or part.get("earlier_ref")
               or part.get("skipped_chars") or part.get("earlier_answers")
               or any("expand_ref" in m for row in part.get("turns", ())
                      for m in (row["request"], *row["answers"]))]
    if partial:
        result["partial_parts"] = partial
    # A missing final counter signals tool-level clipping even if the first
    # excerpt had no continuation. It does not acknowledge the gap queue.
    return dict(result, parts=parts, emitted_parts=len(parts))


def _history(args, project, emit=None):
    command = args.project_action if args.action == "project" else args.action
    if command == "search" and args.workers:
        if args.config or args.cached or args.documents or args.provider or args.prior or args.around:
            raise ValueError("子任务只查已绑定主聊天，不支持独立配置、缓存、文档、来源筛选、回填前或相邻轮次")
        from . import workers
        return workers.search(binding.Pair(project), binding.actor(args.actor), args)
    if not args.config and command in ("search", "export", "sync", "plan"):
        pair = binding.Pair(project)
        project = pair.search_project()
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
        return _expand(args, project)
    if command in ("search", "export"):
        peer = None
        if args.peer:
            if args.config or (command == "search" and (args.documents or args.provider)):
                raise ValueError("--peer 只适用于已绑定项目，不与 --config、--documents、--from 混用")
            peer = pair.peer(binding.actor(args.actor))
            if not project.accepts(peer):
                raise ValueError("未授权对端整段历史，可用 recover peer 回看绑定范围")
        if command == "export":
            if args.source is not None:
                provider, sep, sid = args.source.partition("@wsl:")
                if not sep or not sid or provider not in _CLIENTS:
                    raise ValueError("请指定一个完整的 WSL 会话来源")
                peer = pair.source(provider, sid)
                if scope.key(peer) != args.source or peer.desktop_created or not pair.project.accepts(peer):
                    raise ValueError("指定来源需要独立的整段授权")
            rows = index.export(project, peer, since=args.since, until=args.until)
            if emit is None:
                return list(rows)
            for row in rows:
                emit(row)
            return
        if args.prior and not peer:
            raise ValueError("--prior 仅可用于 search --peer")
        out = index.search(project, args.query, peer.provider if peer else args.provider, args.limit or 3,
                           refresh=not args.cached, documents=args.documents, peer=peer, offset=args.offset,
                           terms=args.terms, around=args.around, since=args.since, until=args.until,
                           before=pair.before_backfill(peer) if args.prior else None)
        return index.format_results(out, args.compact)
    raise ValueError("此操作需要在登记的项目中运行")


def _choose(entries, args, who):
    projects = [p for _, p in entries]
    bound = []
    cwd = scope.canonical(str(Path.cwd().resolve()))
    workspace = scope.workspace_matches(projects, cwd)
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
    removing = getattr(args, "project_action", None) == "migrate" and not args.link
    if bound and not removing and args.action not in ("doctor", "status", "bind", "resume", "recover") and getattr(
            args, "project_action", None) not in ("unbookmark", "unlink", "detach"):
        binding.Pair(project).verified(*who)
    return project


@metadata_request()
@guarded
def _run(args, emit=None):
    action, op = args.action, getattr(args, "project_action", None)
    if action == "bind" and args.name is not None:
        if args.project is not None or args.here or args.config or not args.name:
            raise ValueError("只指定一次项目，例如 bind demo")
        args = argparse.Namespace(**(vars(args) | {"project": args.name}))
    if op == "rule":
        return rules.lookup(Path.home(), args.name, page=args.page)
    directory = scope.home() / "config"
    live = action == "search" and (args.session is not None or args.lookup_project is not None or args.all_chats)
    if live and (args.config or args.project is not None or args.here or args.workers or args.prior
                 or args.documents or args.cached or args.around):
        raise ValueError("实时主聊天检索请单独指定 --session、--project 或 --all，不混用项目、缓存、文档、子任务或上下文选项")
    trace = action == "search" and args.trace
    special = trace in ("handoff", "summary")
    if action == "search" and args.query is None and (not special or args.terms or args.offset < 0):
        raise ValueError("请输入检索词。仅单独查询近期交接或压缩摘要时可省略，偏移量须非负")
    if action == "search" and args.include_workers and (
            not trace or live or args.provider or args.limit == 3 or special):
        raise ValueError("合并子任务只支持绑定会话的工作过程，单页各 1–2 条")
    if trace:
        if args.config or args.cached or args.documents or args.around or args.prior:
            raise ValueError("工作过程仅支持实时查询，不混用独立配置、缓存、文档、回填前或相邻轮次")
        if special and (args.workers or not (args.peer or args.session)):
            raise ValueError("交接和压缩摘要仅限 --peer 或 --session 指定的整段绑定主聊天")
    if op in ("list", "add"):
        if args.project is not None:
            raise ValueError("登记项目前请去掉 -p")
        return profiles.run(args, directory, Path.cwd())
    if args.config:
        if action == "export":
            raise ValueError("导出仅限已登记项目")
        path = args.config.expanduser().resolve(strict=True)
        if path.parent == directory:
            with scope.registry_lock(directory):
                return _history(args, scope.named(directory, path))
        return _history(args, scope.Project.load(path))
    register = (action == "bind" and args.project and not (args.remove or args.replace or args.restart))
    cross_refs = action == "expand" and all(ref.startswith(("xc.", "xa.", "tc.", "ta.")) for ref in args.refs)
    if not directory.exists():
        if live or cross_refs:
            binding.actor(args.actor)
            if live:
                from . import lookup
                return lookup.search([], args)
            args.registry = []
            return _expand(args, None)
        if not register:
            raise ValueError("尚未登记项目，请使用 bind 项目名 或 project add")
        scope.private_dir(directory)
    write = action in ("bind", "resume") or getattr(args, "apply", False)
    with scope.registry_lock(directory, write=write):
        entries = list(scope.profiles(directory))
        who = binding.actor(args.actor)
        if live:
            from . import lookup
            return lookup.search(entries, args)
        if action == "expand":
            args.registry = entries
            if cross_refs:
                return _expand(args, None)
        draft = None
        if register and not any(p.name == args.project for _, p in entries):
            draft = profiles.draft_binding(args.project, directory, entries)
        p = _choose(entries, args, who)
        if trace and not args.workers:
            from . import lookup
            if args.peer or args.include_workers:
                if args.provider:
                    raise ValueError("--peer 不能与 --from 混用")
                if not who:
                    raise ValueError("需要当前绑定会话身份")
                pair = binding.Pair(p)
                peer = pair.peer(who) if args.peer else pair.verified(*who)
                pair._check_grant(peer)
                target = dict(session=scope.key(peer))
            else:
                target = dict(lookup_project=p.name)
            if args.include_workers:
                from . import workers
                target["limit"] = args.limit or 2
                branch = workers.search(pair, who, args)
            result = lookup.search(entries, argparse.Namespace(**(vars(args) | target)))
            if args.include_workers:
                result["workers"] = branch
            return result
        path, = [file for file, project in entries if project == p]
        if action == "project" and op not in ("plan", "sync"):
            if op in ("link", "messages", "bookmark"):
                targets = {args.id} if op != "bookmark" else {r.partition("/")[0] for r in args.refs}
                binding.check_other_bindings(entries, p.name, targets)
            if op in ("documents", "attach", "detach"):
                return documents.run(args, p, path, entries)
            if op in ("messages", "bookmarks", "bookmark", "unbookmark"):
                return bookmarks.run(args, p, path, entries)
            return links.run(args, p, path, entries)
        if action not in ("bind", "resume", "status", "recover"):
            return _history(args, p, emit)
        pair = binding.Pair(p)
        if action == "status":
            return doctor.status(pair)
        if action == "bind":
            result = pair.change(who, entries, remove=args.remove, include=args.include_current,
                                 replace=args.replace, restart=args.restart,
                                 backfill=args.backfill,
                                 history=args.history, future_only=args.future_only, workers=args.workers)
            if not result.get("unchanged") or pair._migrated_origin:
                profiles.save_binding(pair, path, draft)
            if not args.remove:
                result.update(project=p.name, created_project=draft is not None,
                              paired=len(pair.ends) == 2, next_step=pair.next_step())
                if draft is not None:
                    result["notice"] += f"已新建项目 {p.name}，请核对拼写。未授权目录历史。"
            return result
        from . import delivery
        if who:
            src = pair.verified(*who)
        if action == "recover":
            if who:
                delivery.settle(pair, src)
            if args.target == "last":
                if args.turns or args.offset or args.before_compact:
                    raise ValueError("重读上批范围固定，不能指定轮数、偏移或压缩边界")
                return pair.last_delivery(who)
            return pair.recover(who, args.target, args.turns, before_compact=args.before_compact, offset=args.offset)
        if args.all_gaps is not None and (not args.fill or not args.all_gaps):
            raise ValueError("--all 仅用于 resume --fill，范围标记不能为空")
        desktop = who and not (args.actor or args.replay or args.reset or args.dismiss_gap)
        active = delivery.fallback(pair, src) if desktop else None
        evidence, cmd = active or (None, None)
        refresh = evidence if who and who[0] == "antigravity" and cmd and cmd.action == "sync" and not args.fill else None
        carry = delivery.settle(pair, src, refresh) if who else None
        if evidence and delivery.offered(pair, who[0], evidence):
            # A plain fallback must not repeat a successful fill. Keep
            # explicitly requested pages and targeted follow-ups accessible.
            same_fill = (cmd and cmd.action == "fill" and
                         (args.all_gaps is True if cmd.target == "all" else
                          not args.all_gaps and args.turns in (None, cmd.count or 10)))
            if not args.fill or same_fill:
                return dict(status="delivered", notice="本次已有预读或补取，不重复读取。")
            evidence = None
        preview = delivery.Preview(pair, src, carry) if active else None
        target = preview.draft if preview else pair
        if args.fill or args.dismiss_gap:
            if args.dismiss_gap and args.turns is not None:
                raise ValueError("忽略省略范围不能指定轮数")
            result = target.fill(who, count=args.turns, dismiss=args.dismiss_gap, bulk=args.all_gaps)
            if result.get("read_only"):
                return result
        else:
            result = target.resume(who, args.turns, replay=args.replay, reset=args.reset)
            if args.replay or result.get("superseded") or result.get("read_only"):
                return result
            if coverage := binding.preview_range(result):
                result = {"coverage": coverage, **result}
        if emit is None:
            return result  # Programmatic previews do not acknowledge delivery.
        if preview:
            if not evidence or not cmd or cmd.action != ("fill" if args.fill else "sync"):
                result.update(read_only=True, notice="仅供回看，本次工具调用保留同步进度。")
                return result
            if not preview.refresh(result):
                if (cmd.action == "sync" and (not cmd.pure or preview.waiting)
                        and delivery.confirm_preview(result, delivery.confirmation())):
                    result["confirmation"] = delivery.instruction(result["receipt"], result.get("mode"))
                preview.stage(evidence, result)
            if cmd.action == "sync" or result["status"] in ("ok", "no_gap"):
                pair.state.setdefault("requests", {})[who[0]] = dict(user=evidence["user"])
        else:
            if args.reset or result.get("turns") or result.get("status") == "dismissed":
                pair.state.get("offers", {}).pop(who[0], None)
        emit(result)
        pair.save()


def _emit(result):
    line = store.json_line(result)
    # A compatibility notice can be added after validating the original range.
    if (isinstance(result, dict) and result.get("mode") == "fill" and result.get("read_only")
            and len(line.encode()) + 1 > binding.PAGE_BYTES):
        raise ValueError("包含兼容性提示后超出补读上限，进度不变，请用 #tb 补读 分批核对")
    print(line, flush=True)


def main(argv=None):
    args = _parser().parse_args(argv)
    mask = os.umask(0o077)
    try:
        result = _run(args, _emit)
        if result is not None:
            _emit(result)
        return 0
    except BrokenPipeError:
        # Prevent a second flush on shutdown when a downstream filter stops early.
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        return 1
    except (OSError, ValueError, sqlite3.Error, TypeError, RuntimeError) as error:
        reason = type(error).__name__
        msg = str(error)
        if type(error) is binding.LegacyBinding:
            reason = binding.LegacyBinding.message
        elif type(error) is ValueError and msg and any(ord(ch) > 127 for ch in msg) and "\n" not in msg and "\r" not in msg:
            reason = msg
        print(f"操作未完成，{reason}。", file=sys.stderr)
        return 2
    finally:
        os.umask(mask)
