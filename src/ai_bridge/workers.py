"""Opt-in, worker-tree lookup. No on-disk index and no ordinary hook path."""
from dataclasses import dataclass
import json
import re

from . import binding, index, scope, store
from .adapters import step_order, trace, worker_logs
from .privacy import clip, visible_text


_REF = re.compile(r"w([ca])\.([a-f0-9]{12})\.([a-f0-9]{24})\.([0-9a-f]{1,8})")
_TRACE_REF = re.compile(r"u([ca])\.([a-f0-9]{12})\.([0-9a-f-]{5,36})\.([a-f0-9]{24})\.([0-9a-f]{1,8})")
_EXPIRED = "无法核验子任务引用，原文、授权或配对可能已变化"


@dataclass(frozen=True)
class Reply:
    worker: str
    role: str
    at: str
    text: str
    ref: str
    parent_ref: str = ""
    depth: int = 1
    parent_worker: str = ""
    sync_excluded: bool | None = None
    details: dict | None = None
    offset: int = 0
    clipped: bool = False
    position: tuple = ()

    def item(self):
        data = dict(worker=self.worker, role=self.role, at=self.at, expand_ref=self.ref + ".0")
        if self.details:
            data.update(self.details)
        if self.depth > 1:
            data.update(depth=self.depth, parent_worker=self.parent_worker)
        if self.parent_ref:
            data["parent_ref"] = self.parent_ref
        if self.sync_excluded is None:
            data["parent_unverified"] = True
        elif self.sync_excluded:
            data["sync_excluded"] = True
        return data


def _authorized(pair, who, peer):
    if not who:
        raise ValueError("仅限已绑定的主聊天查询子任务")
    src = pair.peer(who) if peer else pair.verified(*who)
    grant = pair.ends[src.provider].get("worker_grant")
    if not grant:
        raise ValueError("来源主聊天未授权子任务检索。经确认后可在来源端用 bind --workers 开启")
    pair._check_grant(src)
    return src, grant


def _catalog(pair, who, peer, include_open):
    root, grant = _authorized(pair, who, peer)
    children = worker_logs.roster(pair.project, root)
    observed = {} if children else None
    parents, reports, omitted = worker_logs.routes(root, pair, include_open, observed) if children else ({}, {}, 0)
    version = binding._version(root, observed=observed)
    return root, grant, children, parents, reports, omitted, version


def _path(children, tag):
    # Resolve the tag in metadata first. Never open sibling transcripts to expand a hit.
    if not tag:
        return children
    needed = set()
    for cid in children:
        if binding._hash(cid)[:12] == tag:
            while cid in children and cid not in needed:
                needed.add(cid)
                if not children[cid]:
                    break
                cid = children[cid].parent
    return needed


def _lookup(pair, who, peer, *, target=None, snapshots=None, reader=None):
    cache = {} if snapshots is None else snapshots
    key = ("workers", peer, bool(reader))
    if key not in cache:
        cache[key] = _catalog(pair, who, peer, bool(reader))
    root, grant, children, parents, reports, omitted, version = cache[key]
    source = scope.key(root)
    result = {"kind": "[AI-BRIDGE-RECALL]", "scope": "peer_workers" if peer else "local_workers",
              "parent": source}
    root_omitted = omitted
    branches = {root.session: worker_logs.Branch({job: job for job in parents}, reports)}
    lineage = {root.session: source}
    needed = _path(children, target)
    skipped = 0
    records, versions = [], {}
    for cid, child in children.items():
        if cid not in needed:
            continue
        identity = f"{root.provider}@wsl:{cid}"
        origin = branches.get(child.parent) if child else None
        if (not origin or identity in pair.project.excluded or pair.project.limited(identity)
                or root.provider == "antigravity" and cid not in origin.jobs):
            skipped += 1
            continue
        try:
            options = dict(trace=reader) if reader and (not target or target == binding._hash(cid)[:12]) else {}
            rows, versions[cid], branch = worker_logs.read(child, cid, root, origin, pair.project, **options)
        except (OSError, ValueError, TypeError, RuntimeError, step_order.Rewind, step_order.Uncertain):
            skipped += 1
            continue
        if child.returns:
            branches[cid] = branch
            lineage[cid] = binding._hash(lineage[child.parent], cid)
        omitted += branch.skipped
        tag = binding._hash(cid)[:12]
        if target and target != tag:
            continue
        if reader:
            items = []
            for (job, task), part in trace.joined(branch.marks):
                citation, excluded = parents.get(origin.jobs[job], ("", None))
                if excluded is False:
                    items.append((index._stamp(part), (job, task, citation), part))

            def read(point):
                return worker_logs.at(child.path, versions[cid], point)

            try:
                matches = list(reader.select(items, read))
            except (OSError, ValueError):
                skipped += 1
                continue
            for at, (job, task, citation), part in matches:
                def reference(item):
                    digest = binding._hash(grant, lineage[child.parent], cid, job,
                                           task, citation, trace.identity(item))[:24]
                    return f"u{root.provider[0]}.{tag}.{item.pos}.{digest}"

                attrs = dict(trace.label(part), task=binding._hash(cid, task)[:12])
                if not citation:
                    attrs["parent_open"] = True
                if part.invocation:
                    attrs["call_ref"] = reference(part.invocation) + ".0"
                records.append(Reply(cid, part.role, at, part.text, reference(part), citation, child.depth,
                                     child.parent if child.depth > 1 else "", False, attrs, part.offset,
                                     part.clipped, tuple(part.point)))
            if reader.mode != "all" or target:
                continue
        for msg, job in (*origin.reports.get(cid, ()), *rows):
            if msg is None:
                result["skipped_answers"] = result.get("skipped_answers", 0) + 1
                continue
            at = index._stamp(msg)
            text = visible_text(msg.body)
            if not text or not at:
                continue
            citation, excluded = parents.get(origin.jobs[job], ("", None))
            if reader and excluded is not False:
                continue
            digest = binding._hash(grant, lineage[child.parent], cid, job, msg.role, at, text)[:24]
            records.append(Reply(cid, msg.role, at, text, f"w{root.provider[0]}.{tag}.{digest}",
                                 citation, child.depth, child.parent if child.depth > 1 else "", excluded))
    if omitted:
        result["skipped_reports"] = omitted
    # A report is attributable only while the current pair and metadata still
    # agree. Changes in unrelated desktop conversations need not invalidate it.
    # A parent can append again during verification. Retry only the parent
    # check once, never the worker scan. A changed grant or route is final.
    invalid = "子任务归属或记录正在变化，本次未返回内容，请稍后再试"
    for _ in range(2):
        latest, active = _authorized(pair, who, peer)
        if active != grant or scope.key(latest) != source:
            raise ValueError(invalid)
        current = binding._version(latest)
        if current != version:
            observed = {}
            confirmed, recent, dropped = worker_logs.routes(latest, pair, bool(reader), observed)
            if not parents.items() <= confirmed.items() or recent != reports or dropped != root_omitted:
                raise ValueError(invalid)
            current = binding._version(latest, observed=observed)
        roster = worker_logs.roster(pair.project, latest)
        if children.keys() != roster.keys() or store.read_private(pair.path) != pair.raw:
            raise ValueError(invalid)
        if binding._version(latest) == current:
            break
    else:
        raise ValueError(invalid)
    # Parents were visited first. A moving ancestor retires its whole branch,
    # without hiding a stable branch belonging to another stage leader.
    changed = set()
    for cid, stamp in versions.items():
        child = children[cid]
        if (child.parent in changed or child != roster[cid]
                or not worker_logs.unchanged(child.path, stamp)):
            changed.add(cid)
    if skipped or changed:
        result["skipped_workers"] = skipped + len(changed)
        records = [r for r in records if r.worker not in changed]
    return result, records


def _size(value):
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return len(raw.encode()) + 1 + sum(raw.count(c) * (6 - len(c.encode())) for c in "\x85\u2028\u2029")


def search(pair, who, args):
    limit = args.limit or 2
    if limit > 2:
        raise ValueError("子任务单页只返回 1–2 条")
    words = index.query_words(args.query, args.terms, limit, args.offset)
    low, high = index._time_range(args.since, args.until)
    find = index.matcher(words)
    reader = trace.Reader(args.trace, find, window=(low, high, args.offset+limit+1)) if args.trace else None
    result, replies = _lookup(pair, who, args.peer, reader=reader)
    if reader:
        result["trace"] = args.trace
    matches, seen, workers = [], set(), set()
    for row in sorted(replies, key=lambda e: (e.at, e.worker, e.position, e.ref), reverse=True):
        key = row.ref if row.details else (row.worker, row.role, row.text, row.sync_excluded)
        if row.at < low or high and row.at >= high or key in seen:
            continue
        if hit := find(row.text):
            # One worker can produce the same log many times. Prefer a second
            # independent source over a repeat, keeping every reference pageable.
            slot = (hit.rank, row.role, row.worker)
            rank = (-hit.rank, trace.priority(row.role), row.role != "report", not row.details or slot not in workers)
            matches.append((rank, (hit, row)))
            if row.details:
                workers.add(slot)
            seen.add(key)
    matches = trace.ranked(matches, args.offset + limit + 1, args.trace)
    page = [item for _, item in matches[args.offset:args.offset + limit]]
    if len(matches) > args.offset + limit:
        result["next_offset"] = args.offset + limit
    result["results"] = [dict(row.item(), excerpt="", truncated=True) for _, row in page]
    # Count JSON quoting and provenance in the same 1/2 KiB output budget.
    # Reserve the largest post-query compatibility hint (both native DBs)
    # and use the longer scope label for identical excerpts in both directions.
    cap = 1024 * max(1, len(page)) - 128 - int(args.peer)
    for i, (hit, row) in enumerate(page):
        item = result["results"][i]
        room = (cap - _size(result)) // (len(page) - i)
        minimum = sum(len(m[0].encode()) for m in hit.positions)
        budget = min(850, room)
        while budget >= minimum:
            extra = {}
            start, text = hit.excerpt(row.text, budget, extra)
            if row.details:
                extra["expand_ref"] = row.ref + f".{row.offset + start:x}"
            cost = _size(dict(item, excerpt=text, **extra)) - _size(item)
            if cost <= room:
                item.update(excerpt=text, **extra)
                if text == row.text and not row.clipped:
                    del item["truncated"]
                break
            budget = max(minimum, budget * room // cost) if budget > minimum else 0
        else:
            raise ValueError("查询词转义后超出片段预算，请缩短查询词")
    return result


def expand(pair, who, ref, *, budget, tail, snapshots, refs=()):
    work = _TRACE_REF.fullmatch(ref)
    match = work or _REF.fullmatch(ref)
    if not match or not who:
        raise ValueError(_EXPIRED)
    peer = who[0][0] != match[1]
    key = ("worker_page", peer, match[2], bool(work))
    if key not in snapshots:
        targets = {m[3] for value in refs or [ref] if (m := _TRACE_REF.fullmatch(value)) and m[2] == match[2]}
        reader = trace.Reader("all", targets=targets) if work else None
        snapshots[key] = _lookup(pair, who, peer, target=match[2], snapshots=snapshots, reader=reader)
    result, rows = snapshots[key]
    result = result.copy()
    start = int(match[5 if work else 4], 16)
    for row in rows:
        if row.ref != ref.rpartition(".")[0] or start >= len(row.text):
            continue
        size = min(binding.PAGE_BYTES, budget or binding.PAGE_BYTES)
        if work and len(row.text.encode()) <= size:
            start = 0
        if tail:
            text = row.text.encode()[-size:].decode(errors="ignore")
            start = len(row.text) - len(text)
        else:
            text = clip(row.text[start:], size)
        result.update(row.item(), text=text)
        if start:
            result["skipped_chars"] = start
            if work:
                result["previous_ref"] = row.ref + ".0"
        if (stop := start + len(text)) < len(row.text):
            result["next_ref"] = row.ref + f".{stop:x}"
        return result
    raise ValueError(_EXPIRED)
