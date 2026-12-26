"""On-demand readers for verified worker trees. Never part of ordinary discovery."""
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field, replace
import json
import os
from pathlib import Path
import re
from stat import S_ISREG

from . import antigravity, codex, pages, step_order
from .snapshot import metadata_copy
from ..compatibility import _columns
from ..model import Message, Page
from ..scope import canonical


@dataclass(frozen=True)
class Child:
    path: Path
    parent: str
    depth: int
    agent: str = ""
    workspace: str = ""
    steps: int | None = None
    returns: frozenset[str] = frozenset()


@dataclass
class Branch:
    # Codex turn or Antigravity child -> original job on the main chat.
    jobs: dict[str, str | None] = field(default_factory=dict)
    reports: dict = field(default_factory=lambda: defaultdict(list))
    skipped: int = 0
    marks: list = field(default_factory=list)


def _in_scope(project, root, cwd):
    if cwd == root.workspace:
        return True
    path = canonical(cwd)
    try:
        return bool(path and project.permits_context(root.workspace, path) and Path(path).is_dir())
    except (OSError, RuntimeError):
        return False


def _walk(rows, root, check):
    """Build the verified tree in parent-first order, without recursive Python calls."""
    edges = defaultdict(list)
    for parent, cid, *data in rows:
        if isinstance(cid, str) and pages.UUID.fullmatch(cid) and cid != root.session:
            edges[parent].append((cid, data))
    out = {}
    todo = deque([(root.session, 0, "/root")])
    while todo:
        parent, level, agent = todo.popleft()
        children = set()
        for cid, data in edges[parent]:
            if cid in out:
                continue
            child = check(parent, cid, level + 1, agent, *data)
            out[cid] = child
            if child:
                children.add(cid)
                todo.append((cid, child.depth, child.agent))
        if parent != root.session and children:
            out[parent] = replace(out[parent], returns=frozenset(children))
    return out


def roster(project, root):
    """Inspect only descendants of the authorized parent. UNION also breaks cycles."""
    home = project.homes["wsl"]
    if root.provider == "antigravity":
        base = home / ".gemini/antigravity"

        def desktop(parent, cid, depth, agent, actual, limit, workspace, same):
            paths = antigravity._workspace_uris(workspace)
            if (actual != depth or not same or type(limit) is not int or limit <= 0
                    or len(paths) > 1 or "" in paths):
                return None
            cwd = next(iter(paths), "")
            if not _in_scope(project, root, cwd):
                return None
            path = base / "brain" / cid / ".system_generated/logs/transcript_full.jsonl"
            return Child(path, parent, depth, workspace=cwd, steps=limit)

        with metadata_copy(base / "conversation_summaries.db") as db:
            if db is None or not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' "
                                            "AND name='conversation_parents'").fetchone():
                raise ValueError("无法核实 Antigravity 子任务关系")
            rows = db.execute("""WITH RECURSIVE tree(id) AS (
                  VALUES(?) UNION SELECT t.conversation_id FROM conversation_summaries t
                  JOIN tree ON t.parent_conversation_id=tree.id)
                SELECT t.parent_conversation_id,t.conversation_id,t.nesting_depth,t.step_count,
                       t.workspace_uris,t.project_id IS p.project_id
                FROM tree JOIN conversation_summaries t ON t.parent_conversation_id=tree.id
                JOIN conversation_summaries p ON p.conversation_id=tree.id
                WHERE NOT EXISTS (SELECT 1 FROM conversation_parents x
                    WHERE x.conversation_id=t.conversation_id AND x.parent_id IS NOT tree.id)
                  AND (SELECT count(*) FROM conversation_summaries s
                       WHERE s.conversation_id=t.conversation_id)=1""", (root.session,))
            return _walk((r for r in rows if r[0] != root.session or r[1] in root.children), root, desktop)

    folder = home / ".codex/sessions"

    def thread(parent, cid, depth, parent_agent, raw, cwd, agent, user, account, links):
        path = Path(raw) if isinstance(raw, str) else Path()
        if (links == 1 and isinstance(agent, str) and agent.rpartition("/")[0] == parent_agent
                and agent.rpartition("/")[2] and (user, account) == root.pages[0].owner
                and path.is_relative_to(folder) and "remote" not in path.relative_to(folder).parts
                and path.name.startswith("rollout-") and path.name.endswith(cid + ".jsonl")
                and _in_scope(project, root, cwd)):
            return Child(path, parent, depth, agent, cwd)
        return None

    with metadata_copy(home / ".codex/state_5.sqlite") as db:
        edges = _columns(db, "thread_spawn_edges") if db is not None else None
        if (not root.pages or not edges or
                not {"parent_thread_id", "child_thread_id", "status"} <= {name for name, _ in edges}):
            raise ValueError("无法核实 Codex 子任务关系")
        rows = db.execute("""WITH RECURSIVE tree(id) AS (
                  VALUES(?) UNION SELECT e.child_thread_id FROM thread_spawn_edges e
                  JOIN tree ON e.parent_thread_id=tree.id WHERE e.status='open')
            SELECT e.parent_thread_id,t.id,t.rollout_path,t.cwd,t.agent_path,t.creator_user_id,t.creator_account_id,
                   (SELECT count(*) FROM thread_spawn_edges x WHERE x.child_thread_id=t.id)
            FROM tree JOIN thread_spawn_edges e ON e.parent_thread_id=tree.id
            JOIN threads t ON t.id=e.child_thread_id
            WHERE e.status='open' AND t.thread_source='subagent'
            AND t.history_mode='paginated' AND t.attached_thread_parent_id IS NULL AND t.archived=0""",
                          (root.session,))
        return _walk(rows, root, thread)


def _check(condition):
    if not condition:
        raise ValueError("无法核实子任务的消息边界")


def _records(fd, skip=0):
    """Skip copied history by physical ordinal without decoding any inherited body."""
    limit = 8 * 1024 * 1024
    for i, line in enumerate(iter(lambda: fd.readline(limit + 1), b"")):
        _check(line.endswith(b"\n") and len(line) <= limit)
        if i < skip:
            continue
        record = json.loads(line)
        _check(isinstance(record, dict))
        yield record


def _positions(fd, rows):
    start = fd.tell()
    for row in rows:
        yield start, row
        start = fd.tell()


def _codex(fd, child, cid, root, parents, project, branch, trace=None):
    rows = _records(fd)
    first = next(rows, {})
    meta = first.get("payload")
    _check(first.get("type") == "session_meta" and isinstance(meta, dict))
    source = meta.get("source")
    _check(isinstance(source, dict) and isinstance(source.get("subagent"), dict))
    spawn = source["subagent"].get("thread_spawn")
    _check(isinstance(spawn, dict) and type(spawn.get("depth")) is int and spawn["depth"] == child.depth
           and meta.get("id") == cid and meta.get("thread_source") == "subagent"
           and meta.get("history_mode") == "paginated" and "history_base" not in meta
           and meta.get("attached_thread_parent_id") is None and meta.get("cwd") == child.workspace
           and spawn.get("agent_path") == meta.get("agent_path") == child.agent
           and spawn.get("parent_thread_id") == meta.get("parent_thread_id") == child.parent
           and meta.get("session_id") == root.session
           and tuple(meta.get(k) for k in pages.OWNER) == root.pages[0].owner)
    if any(k in meta for k in ("forked_from_id", "forked_from_ordinal_exclusive", "subagent_history_start_ordinal")):
        start = meta.get("subagent_history_start_ordinal")
        _check(type(start) is int and start > 1 and meta.get("forked_from_id") == child.parent)
        inherited = next(rows, {})
        parent = inherited.get("payload")
        _check(inherited.get("type") == "session_meta" and isinstance(parent, dict)
               and parent.get("id") == child.parent and parent.get("session_id") == root.session
               and parent.get("thread_source") == ("user" if child.depth == 1 else "subagent")
               and (child.depth == 1 or parent.get("agent_path") == child.agent.rpartition("/")[0]))
        rows = _records(fd, start - 2)
        marker = next(rows, {})
        data = marker.get("payload")
        _check(marker.get("type") == "event_msg" and isinstance(data, dict)
               and data.get("type") == "thread_settings_applied" and data.get("thread_id") == cid)

    current = final = None
    context = False
    for n, (offset, row) in enumerate(_positions(fd, rows)):
        kind, p = row.get("type"), row.get("payload")
        _check(kind != "session_meta" and not codex.rollback(row))
        if kind not in ("event_msg", "response_item", "turn_context"):
            _check(n != 0)
            continue
        _check(isinstance(p, dict))
        event = p.get("type") if kind == "event_msg" else ""
        _check(n or event == "task_started")
        if event == "task_started":
            parent = p.get("turn_attribution")
            current = p.get("turn_id")
            _check(isinstance(current, str) and current and current not in branch.jobs
                   and current not in parents.jobs
                   and isinstance(parent, dict) and parent.get("turn_id") == current
                   and parent.get("initiating_agent_path") == child.agent.rpartition("/")[0]
                   and parent.get("parent_turn_id") in parents.jobs
                   and p.get("root_turn_id") == parent.get("root_turn_id") == parents.jobs[parent["parent_turn_id"]])
            branch.jobs[current] = p["root_turn_id"]
            assignment = (parent["parent_turn_id"], current)
            context, final = False, None
        elif kind == "turn_context":
            _check(current and p.get("turn_id") == current and _in_scope(project, root, p.get("cwd")))
            context = True
        elif kind == "response_item" and p.get("role") == "assistant" and p.get("phase") == "final_answer":
            origin = p.get("internal_chat_message_metadata_passthrough")
            if current and context and isinstance(origin, dict) and origin.get("turn_id") == current:
                final = codex.parse(row)
            else:
                final = None
        elif trace and current and context and kind == "response_item":
            mark = trace(row, [0, offset, -1])
            if mark and mark.turn == current:
                mark.owner = assignment
                branch.marks.append(mark)
        elif event in ("turn_aborted", "task_aborted", "turn_failed", "task_failed", "error", "task_complete"):
            # The lifecycle copy confirms completion. Never return it as a message.
            result = p.get("last_agent_message")
            if (event == "task_complete" and current and current == p.get("turn_id") and final
                    and isinstance(result, str) and result.strip() == final.body):
                yield final, parent["parent_turn_id"]
            current = final = None


def _sender(row):
    if (row.get("type") == "SYSTEM_MESSAGE" and row.get("source") == "SYSTEM" and row.get("status") == "DONE"
            and not row.get("error") and not row.get("truncated_fields") and isinstance(row.get("content"), str)):
        content = row["content"]
        match = antigravity._CHILD_REPLY.search(content[:512])
        if match and "[Message]" not in content[:match.start()] and "<SYSTEM_MESSAGE>\n" not in content[:match.start()]:
            return match


def _antigravity(fd, child, cid, parents, branch, trace=None):
    order = step_order.Order(child.steps)
    own_job = re.compile(r"\[Message\] timestamp=\S+ sender=" + re.escape(cid) + r"/task-[0-9]{1,16} priority=")
    launches, started = set(), set()
    last = -1
    # An unrelated delivery breaks attribution to the main question. A later
    # verified launch still belongs to the worker tree, but has no main citation.
    # A new human request or a stop also ends delegation until the parent returns.
    assigned = allowed = False
    previous = None
    for n, (offset, row) in enumerate(_positions(fd, _records(fd))):
        include = order.include(row)
        sender = _sender(row)
        if not n:
            _check(include and row["step_index"] == 0 and sender and sender[1] == child.parent
                   and row["content"].rstrip().endswith("</SYSTEM_MESSAGE>"))
        if not include:
            continue
        step = row["step_index"]
        if step != last + 1 or row.get("type") != "GENERIC":
            launches.clear()
        last = step
        event = antigravity.child_event(row, child.returns, step, launches) if assigned else None
        if event and event[0] == "spawn":
            nested = event[1].removeprefix("child:")
            started.add(nested)
            branch.jobs[nested] = parents.jobs[cid] if allowed else None
        if previous:
            msg, raw, pos, owner = previous
            if sender and sender[1] == child.parent or antigravity.request_origin(row):
                yield msg, cid
                previous = None
            elif (row.get("type") == "PLANNER_RESPONSE" and row.get("source") == "MODEL"
                  and row.get("status") == "DONE"):
                if mark := trace(raw, pos, stage=True):
                    mark.owner = owner
                    branch.marks.append(mark)
                previous = None
        if sender and sender[1] == child.parent:
            assignment = (cid, step)
            assigned = allowed = row["content"].rstrip().endswith("</SYSTEM_MESSAGE>")
        elif sender:
            valid = assigned and sender[1] in started
            allowed = allowed and valid
            if valid:
                report = _report(row, sender[1])
                if report:
                    branch.reports[sender[1]].append(report)
                else:
                    branch.skipped += 1
        elif antigravity.request_origin(row):
            allowed = False
            if row["type"] == "USER_INPUT":
                assigned = False
        elif row.get("type") == "SYSTEM_MESSAGE":
            # Automatic recovery preserves an existing assignment, never
            # starts one. A stopped worker needs a fresh parent message.
            restart = antigravity.restart_notice(row)
            if restart == "background":
                continue
            if restart == "all":
                assigned = allowed = False
                continue
            body = row.get("content")
            if isinstance(body, str) and "[Message] timestamp=" in body[:512]:
                # Native background jobs address their owner as <worker>/task-N.
                # Unknown senders cannot continue an earlier assignment.
                if not (row.get("status") == "DONE" and row.get("source") == "SYSTEM"
                        and own_job.match(body, body.index("[Message]"))):
                    allowed = False
        elif row.get("type") == "PLANNER_RESPONSE" and row.get("source") == "MODEL":
            if msg := antigravity.parse(row):
                # Count unassigned answers without retaining their bodies.
                if allowed and trace and trace.mode in ("all", "progress"):
                    previous = msg, row, [0, offset, step], assignment
                else:
                    yield (msg if allowed else None), cid
        if trace and allowed and (mark := trace(row, [0, offset, step])):
            mark.owner = assignment
            branch.marks.append(mark)
    if previous:
        yield previous[0], cid
    _check(order.last != "start")


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_nlink


def unchanged(path, version):
    try:
        return path.resolve() == path and _stamp(path.lstat()) == version
    except (OSError, RuntimeError):
        return False


def at(path, version, point):
    """Read a candidate from the same verified worker file, never a sibling."""
    _check(unchanged(path, version))
    with path.open("rb") as fd:
        _check(_stamp(os.fstat(fd.fileno())) == version)
        fd.seek(point[1])
        row = next(_records(fd), None)
        _check(row is not None and _stamp(os.fstat(fd.fileno())) == version)
        return row, point


def read(child, cid, root, parents, project, *, trace=None):
    """Release no partial result from a changed file or an unsupported lineage."""
    branch = Branch()
    path = child.path
    before = path.lstat()
    _check(S_ISREG(before.st_mode) and before.st_nlink == 1 and path.resolve() == path)
    with path.open("rb") as fd:
        _check(os.path.samestat(before, os.fstat(fd.fileno())))
        rows = list(_codex(fd, child, cid, root, parents, project, branch, trace) if root.provider == "codex"
                    else _antigravity(fd, child, cid, parents, branch, trace))
        _check(_stamp(before) == _stamp(os.fstat(fd.fileno())))
    return rows, _stamp(before), branch


def _report(row, cid):
    # Take only the delivery the parent received. Never inspect send_message arguments.
    sender = _sender(row)
    if not sender or sender[1] != cid:
        return None
    body, end, suffix = row["content"][sender.end():].partition("</SYSTEM_MESSAGE>")
    if (end and not suffix.strip() and "<SYSTEM_MESSAGE>" not in body
            and isinstance(row.get("created_at"), str)):
        return Message("report", body, row["created_at"]), cid
    return None


def routes(root, pair, include_open=False, observed=None):
    """Corroborate child records against the active parent history only."""
    from .. import turns
    events, pending = turns.scan(root, pair.project, observed=observed)
    launches = {}
    groups = turns.group(events, root.provider == "antigravity", launches=launches)

    def origin(group):
        # An excluded question has no expandable parent citation. Distinguish
        # it from a launch whose original question cannot be verified.
        if group and group.excluded:
            return "", True
        if group and group.recoverable:
            return pair._cite(group, group.request), False
        if include_open and not pending and group and group.previewable:
            # An open, attributable request has no durable answer citation yet.
            return "", False
        return "", None

    if root.provider == "codex":
        if pending:
            raise ValueError("主聊天仍在写入，暂时无法核对子任务")
        starts = [e for e in events if e.kind == "start" and isinstance(e.turn, str) and e.turn]
        counts = Counter(e.turn for e in starts)
        owners = {tuple(g.task_start): g for g in groups if g.task_start}
        return {e.turn: origin(owners.get(tuple(e.point)) if counts[e.turn] == 1 else None)
                for e in starts}, {}, 0
    # A verified child can return after a new user request. Its first
    # deliverable parent answer may live in a continuation of the launch.
    answered = {tuple(g.questions[0].point): g for g in groups if g.recoverable}
    parents, reports, skipped = {}, defaultdict(list), 0
    with root.path.open("rb") as fd:
        limit = os.fstat(fd.fileno()).st_size
        for event in events:
            if event.kind not in ("spawn", "wake"):
                continue
            prefix, _, cid = event.text.partition(":")
            if prefix != "child" or cid not in root.children:
                continue
            if event.kind == "spawn":
                launch = launches.get(cid)
                if launch and not launch.excluded:
                    launch = answered.get(tuple(launch.questions[0].point), launch if include_open else None)
                parents[cid] = origin(launch)
            elif cid in parents:
                fd.seek(event.point[1])
                item = turns._row(fd, Page(root.path), 0, limit, True)
                _check(item and item[1] == event.point)
                report = _report(item[0], cid)
                if report:
                    reports[cid].append(report)
                else:
                    skipped += 1
    return parents, reports, skipped
