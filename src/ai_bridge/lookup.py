"""Read-only WSL lookup and revocable received-handoff references."""
from pathlib import Path
import re
import sys

from . import binding, index, links, scope, turns
from .adapters import current, trace
from .model import Message
from .path_identity import same_alias_path

_REF = re.compile(r"x([ca])\.([\w.-]{1,160})\.([a-f0-9]{24})\.([a-f0-9]{1,12})", re.ASCII)
_TRACE_REF = re.compile(r"t([ca])\.([\w.-]{1,160})\.([psh][0-9a-f-]{5,36})\.([a-f0-9]{24})\.([0-9a-f]{1,12})", re.ASCII)
_STALE = "该主聊天不可查、来源已变化或引用已失效"


def _process(source, records, groups, stamp, key, project, reader, *, pending, limited, retired):
    items = []
    for owner, item in records:
        if item.sender and (item.sender == source.session or "codex@wsl:" + item.sender in limited
                            or binding._hash("codex", item.sender) in retired):
            continue
        if item.role == "summary":
            # A checkpoint can summarize every earlier turn. Do not try to
            # subtract an excluded exchange from generated prose.
            if any((g.excluded or not g.intact or any(q.delegated for q in g.questions))
                   and g.questions[0].point[:2] <= item.point[:2] for g in groups):
                continue
            task = "checkpoint"
        elif (not owner or (pending and not owner.recoverable) or not owner.shareable or owner.request.compacted
              or any(q.delegated for q in owner.questions)):
            continue
        else:
            task = binding._hash(key, owner.questions[0].point, owner.request.body_hash)[:12]
        items.append((index._stamp(item), (owner, task), item))

    def read(point):
        return turns.verified_record(source, point, full=True)

    for at, (owner, task), item in reader.select(items, read):
        def ref(part):
            digest = binding._hash(stamp, task, trace.identity(part))[:24]
            tag = {"summary": "s", "handoff": "h"}.get(part.role, "p")
            return f"t{source.provider[0]}.{source.session}.{tag}{part.pos}.{digest}"

        row = dict(source=key, project=project, role=item.role, at=at, task=task,
                   ref=ref(item), **trace.label(item))
        if item.invocation:
            row["call_ref"] = ref(item.invocation) + ".0"
        if item.role != "summary" and not owner.complete:
            row["task_state"] = "incomplete"
        yield row, item, owner


def _sources(entries, stats, *, session=None, project=None, provider="", bound=False):
    """Choose by registered identities and exact workspaces, never by title or current directory."""
    home = Path.home().resolve()
    local = scope.Project("", scope.home(), {"wsl": home}, frozenset(), frozenset(), (), "")
    registered = [p for _, p in entries]
    projects = [scope._resolve(registered, [p]) for p in registered]
    if project is not None and not any(p.name == project for p in projects):
        raise ValueError("未找到指定项目")
    if session is not None:
        kind, _, sid = session.partition("@wsl:")
        if (kind not in scope.READERS or links._identity(kind, "wsl", sid) != session
                or provider and kind != provider):
            raise ValueError("请提供与来源一致的完整 WSL 主聊天 ID")
        provider = kind
    active, retired, limited = {}, set(), set()
    for p in projects:
        pair = binding.Pair(p)
        retired.update(pair.state.get("retired", ()))
        limited.update(p.bookmarked)
        for kind, end in pair.ends.items():
            key = f"{kind}@wsl:{end['session']}"
            if key in active or not end["history"]:
                limited.add(key)
            active[key] = pair
    for kind in ([provider] if provider else scope.READERS):
        try:
            candidates = list(links._sessions(local, kind, "wsl", titles=False))
        except (ValueError, OSError):
            if provider:
                raise
            stats.setdefault("unavailable", []).append(kind)
            continue
        for key, _, workspace in candidates:
            if session is not None and session != key or key in limited:
                continue
            sid = key.partition(":")[2]
            pair = active.get(key)
            if not pair and binding._hash(kind, sid) in retired:
                continue
            owners = [p for p in projects if key in p.selected or p.owns_root(workspace)
                      or pair and p == pair.project]
            if len(owners) > 1:
                stats["skipped"] += 1
                continue
            route = owners[0] if owners else local
            if project is not None and route.name != project:
                continue
            try:
                if route.homes.get("wsl") != home or route.conflicts(workspace):
                    raise ValueError(_STALE)
                source = pair.verified(kind) if pair else current.resolve(home, kind, sid)
                src_ws = scope.canonical(source.workspace)
                same_ws = src_ws == workspace or (
                    bool(src_ws) and bool(workspace) and same_alias_path(Path(src_ws), Path(workspace))
                )
                if (source.parent or source.desktop_created or scope.key(source) != key
                        or not same_ws):
                    raise ValueError(_STALE)
                if pair:
                    pair._check_grant(source)
                elif owners and not route.accepts(source):
                    raise ValueError(_STALE)
                grant = pair.ends[kind] if pair else {}
                stamp = binding._hash(key, binding._origin(source), route.route_policy,
                                      grant.get("generation"), grant.get("grant"))
                if bound and not pair:
                    raise ValueError(_STALE)
            except (ValueError, OSError):
                stats["skipped"] += 1
                continue
            yield source, route, stamp, limited, retired


def handoff_hints(pair, src, groups):
    """Mint the same revocable references as explicit lookup, from the verified delta only."""
    entries = list(scope.profiles(scope.home() / "config"))
    key = scope.key(src)
    eligible = _sources(entries, {"skipped": 0}, session=key, bound=True)
    for source, route, stamp, limited, retired in eligible:
        if source != src or route.name != pair.project.name:
            continue
        records = ((g, part) for g in groups for part in g.handoffs)
        hits = _process(source, records, groups, stamp, key, route.name, trace.Reader("handoff"),
                        pending=False, limited=limited, retired=retired)
        hints = []
        count = 0
        for row, item, owner in hits:
            count += 1
            if len(hints) < 2:
                hints.append(dict(sender=row["sender"], question_ref=pair._cite(owner, owner.request)
                                  if owner.complete else "in_progress", excerpt=item.text,
                                  expand_ref=row["ref"] + ".0"))
        if hints:
            return dict(handoff_count=count, handoffs=hints[::-1])
    return {}


def _routes(entries, stats, *, session=None, project=None, provider="", reader=None):
    sources = _sources(entries, stats, session=session, project=project, provider=provider,
                       bound=reader and reader.mode in ("summary", "handoff"))
    for source, route, stamp, limited, retired in sources:
        kind, key, sid = source.provider, scope.key(source), source.session
        try:
            observed = {} if reader else None
            events, pending = turns.scan(source, route, trace=reader, observed=observed)
            groups = turns.group(events, kind == "antigravity")
        except turns.GrowingLog:
            if session:
                raise
            stats["skipped"] += 1
            continue
        except (ValueError, OSError):
            stats["skipped"] += 1
            continue
        stats["scanned"] += 1
        if pending:
            stats["partial"] = stats.get("partial", 0) + 1
        if reader:
            try:
                marks = [ev for ev in events if ev.kind == "trace"]
                hits = _process(source, trace.joined(marks), groups, stamp, key, route.name or None, reader,
                                pending=pending, limited=limited, retired=retired)
                for row, item, _ in hits:
                    yield row, item
                # The selected row may still match if a steering input or
                # rollback arrived while we were redacting its contents.
                if binding._version(source) != binding._version(source, observed=observed):
                    raise turns.Superseded
            except (turns.Superseded, OSError) as exc:
                raise turns.GrowingLog("核验期间记录发生变化，本次未返回内容，请稍后重试") from exc
            if reader.mode not in ("all", "progress"):
                continue
        seen = set()
        for turn in groups:
            if not turn.recoverable:
                continue
            for event in (turn.request, *turn.answers):
                if event.compacted or not event.text:
                    continue
                role = "user" if event is turn.request else "assistant"
                if reader and reader.mode == "progress" and not event.progress:
                    continue
                at = index._stamp(Message(role, "", event.at))
                digest = binding._hash(stamp, role, event.point, event.body_hash)[:24]
                # Late worker replies can reopen one parent request several
                # times. Count its citation only once, before ranking/paging.
                if digest in seen:
                    continue
                seen.add(digest)
                row = dict(source=key, project=route.name or None, role=role, at=at,
                           ref=f"x{kind[0]}.{sid}.{digest}")
                if event.progress:
                    row["progress"] = True
                if reader:
                    row["task"] = binding._hash(key, turn.questions[0].point, turn.request.body_hash)[:12]
                    if event.progress:
                        row["role"] = "progress"
                if turn.request.compacted or event.after_failure:
                    index._Origin.for_event(turn, event).label(row)
                yield row, event
    if session is not None and not stats["scanned"]:
        raise ValueError(_STALE)


def search(entries, args):
    limit = args.limit or 3
    words = index.query_words(args.query, args.terms, limit, args.offset) if args.query is not None else [""]
    low, high = index._time_range(args.since, args.until)
    find = index.matcher(words)
    out = dict(kind="[AI-BRIDGE-RECALL]",
               scope="session" if args.session else "project" if args.lookup_project else "all",
               scanned=0, skipped=0)

    end = args.offset + limit
    reader = trace.Reader(args.trace, find, window=(low, high, end+1)) if args.trace else None
    if reader:
        out["trace"] = args.trace
        if args.trace == "summary":
            out["searchable_summaries"] = 0

    def hits():
        for row, event in _routes(entries, out, session=args.session, project=args.lookup_project,
                                  provider=args.provider, reader=reader):
            if row["at"] < low or high and (not row["at"] or row["at"] >= high):
                continue
            if row["role"] == "summary":
                out["searchable_summaries"] += 1
            if hit := find(event.text):
                start, text = hit.excerpt(event.text, 900 // limit, row)
                if isinstance(event, trace.Piece):
                    start += event.offset
                if text != event.text or isinstance(event, trace.Piece) and event.clipped:
                    row["truncated"] = True
                row.update(ref=row["ref"] + f".{start:x}", excerpt=text)
                priority = trace.priority(row["role"]) if reader else 0
                yield (-hit.rank, priority, row["at"], row["source"], event.point), row

    best = trace.ranked(hits(), end + 1, args.trace)
    if len(best) > end:
        out["next_offset"] = end
    out["results"] = [row for _, row in best[args.offset:end]]
    return index.format_results(out, args.compact)


def expand(entries, ref, budget, tail, snapshots, refs=()):
    work = _TRACE_REF.fullmatch(ref)
    match = work or _REF.fullmatch(ref)
    if not match:
        raise ValueError(_STALE)
    provider = "codex" if match[1] == "c" else "antigravity"
    target = f"{provider}@wsl:{match[2]}"
    mode = {"s": "summary", "h": "handoff"}.get(work[3][0], "all") if work else ""
    key = ("lookup", target, mode)
    if key not in snapshots:
        stats = dict(scanned=0, skipped=0)
        targets = {m[3][1:] for value in refs or [ref] if (m := _TRACE_REF.fullmatch(value))}
        reader = trace.Reader(mode, targets=targets) if work else None
        snapshots[key] = {row["ref"]: (row, event.text)
                          for row, event in _routes(entries, stats, session=target, reader=reader)
                          if not reader or row["ref"].startswith("t")}
    prefix = ref.rpartition(".")[0]
    if prefix not in snapshots[key]:
        raise ValueError(_STALE)
    row, body = snapshots[key][prefix]
    start, size = int(match[5 if work else 4], 16), budget or 4096
    if start >= len(body):
        raise ValueError(_STALE)
    if len(body.encode()) <= size:
        start = 0
    if tail:
        text = body.encode()[-size:].decode(errors="ignore")
        start = len(body) - len(text)
    else:
        text = body[start:].encode()[:size].decode(errors="ignore")
    item = dict(row, ref=ref, text=text)
    if start:
        item["skipped_chars"] = start
        item["previous_ref"] = prefix + ".0"
    if (stop := start + len(text)) < len(body):
        item["next_ref"] = f"{prefix}.{stop:x}"
    return item
