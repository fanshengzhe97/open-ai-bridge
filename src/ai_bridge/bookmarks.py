"""Point grants for individual Antigravity messages. Never grant the thread or future text."""
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
import re
from stat import S_ISREG
import unicodedata

from .adapters import antigravity, step_order
from .adapters.snapshot import metadata_copy
from .links import _identity, _edit_list
from .store import atomic_write
from .model import Source
from .privacy import visible_text
from .scope import Project, canonical, key, _resolve


def configure(commands):
    p = commands.add_parser("messages", allow_abbrev=False,
                            help="只核验点名的 Antigravity 混合主会话，列出有本项目路径的可选消息")
    p.add_argument("id", help="无项目或用户主目录的 Antigravity 主会话完整 ID")
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--limit", type=int, choices=range(1, 4), default=3)
    p.add_argument("--show-excerpts", action="store_true", help="仅在获准时预览候选短片段")
    commands.add_parser("bookmarks", allow_abbrev=False, help="列出本项目的静态消息书签，不读聊天")
    for cmd, help_text in (("bookmark", "预览新增单条消息授权"), ("unbookmark", "预览撤销指定消息授权")):
        p = commands.add_parser(cmd, allow_abbrev=False, help=help_text)
        p.add_argument("refs", nargs="+", help="一条或多条消息的完整引用")
        p.add_argument("--apply", action="store_true", help="确认后修改本项目的私有配置")


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()[:32]


@dataclass(frozen=True)
class Bound:
    source: Source
    binding: str
    steps: int

    @property
    def guard(self):
        return f"bookmarks-v1:{self.binding}:{self.steps}"


def _origin(project, identity):
    prefix, _, sid = identity.partition(":")
    provider, _, host = prefix.partition("@")
    if (provider != "antigravity" or host not in project.homes
            or _identity(provider, host, sid) != identity
            or identity in project.selected or identity in project.excluded):
        raise ValueError("只能按完整 ID 指定未整段关联的 Antigravity 主会话")
    return host, sid


def resolve(project, identities=None):
    """Check authority independently of the conversation index and title. No messages read."""
    groups = {}
    for identity in (project.bookmarked if identities is None else identities):
        host, sid = _origin(project, identity)
        groups.setdefault(host, []).append(sid)
    result = {}
    for host, ids in groups.items():
        home = project.homes[host]
        root = home / ".gemini/antigravity"
        if root.resolve() != root:
            continue
        with metadata_copy(root / "conversation_summaries.db") as db:
            if db is None:
                continue
            fields = {r[1] for r in db.execute("PRAGMA table_info(conversation_summaries)")}
            if not {"step_count", "killed", "nesting_depth", "project_id", "not_fully_idle",
                    "status", "workspace_uris", "parent_conversation_id"} <= fields:
                continue
            spaces, parents = antigravity._read_tables(db, strict=True)
            for sid in ids:
                lineage = antigravity._lineage(sid, spaces, parents, conflicts=project.conflicts)
                if not lineage or lineage[1] or sid in parents:
                    continue
                rows = db.execute("""SELECT project_id, step_count FROM conversation_summaries
                    WHERE conversation_id=? AND nesting_depth=0 AND killed=0
                      AND (parent_conversation_id IS NULL OR parent_conversation_id='')
                      AND status='CASCADE_RUN_STATUS_IDLE' AND not_fully_idle=0 LIMIT 2""", (sid,)).fetchall()
                if len(rows) != 1:
                    continue
                pid, steps = rows[0]
                blank = not spaces[sid] and pid == "outside-of-project"
                personal = (len(spaces[sid]) == 1 and canonical(lineage[0]) == canonical(str(home))
                            and isinstance(pid, str) and bool(pid))
                if not (blank or personal) or type(steps) is not int or steps <= 0:
                    continue
                source = antigravity.selected(home, host, sid)
                if source is None or source.path.name != "transcript_full.jsonl":
                    continue
                binding = _digest([key(source), str(source.path), lineage[0], pid,
                                   project.name, sorted(project.roots)])
                result[key(source)] = Bound(source, binding, steps)
    return result


# Ambiguous research paths, sensitive exchanges and discussion of logins are
# intentionally unsuitable for automatic suggestions. No topic clustering.
_SENSITIVE = re.compile(r"(?:密码|授权码|账号|账户|登录|邮箱|验证码|api[-_ ]?key|oauth|password|"
                        r"credential|cookie|access[_ -]?token|private key|\.env\b|"
                        r"[\w.+-]+@[\w.-]+\.\w+|(?:^|/)\.\.(?:/|$))", re.I)


def eligible(project, host, body):
    """A direct project path is necessary but never sufficient for a grant."""
    if not body or visible_text(body) != body:
        return False
    text = unicodedata.normalize("NFKC", body)
    if not visible_text(text) or _SENSITIVE.search(text):
        return False
    flat = re.sub(r"[\s_-]+", "", text.casefold())
    for root in project.foreign_roots:
        label = root.rsplit("/", 1)[-1]
        names = (label, re.split(r"[-_]", label, maxsplit=1)[0])
        if root in text or any(len(name) >= 6 and re.sub(r"[-_]", "", name.casefold()) in flat
                               for name in names):
            return False
    home = str(project.homes[host])
    for alias in ("~", "$HOME"):
        text = re.sub(r"(?<![\w./-])" + re.escape(alias) + r"(?=/)", lambda _: home, text)
    found = False
    for root in project.roots:
        if re.search(r"(?<![\w./-])(?:file://)?" + re.escape(root) + r"(?![A-Za-z0-9_.-])", text):
            found = True
        parent = root.rpartition("/")[0]
        for name in re.findall(re.escape(parent) + r"/([\w.-]+)", text, re.ASCII):
            if parent + "/" + name not in project.roots:
                return False
    return found


def _ref(bound, offset, step, msg):
    tag = _digest([bound.binding, offset, step, msg.timestamp, msg.role, msg.body])
    return f"{key(bound.source)}/{offset:x}.{tag}"


def refs(project, identity):
    return {s for s in project.bookmarks if s.startswith(identity + "/")}


def records(project, bound, wanted=None):
    """Stream one changed log. Never stage neighboring text in FTS, even temporarily."""
    from . import index
    source = bound.source
    positions = None if wanted is None else {int(r.partition("/")[2].partition(".")[0], 16) for r in wanted}
    path = source.path
    seen, repeats, candidates = set(), set(), []
    stats = index._counters()
    with path.open("rb") as fd:
        st = os.fstat(fd.fileno())
        if (st.st_nlink != 1 or not S_ISREG(st.st_mode) or path.resolve() != path
                or index._stat(path.lstat()) != index._stat(st)):
            raise ValueError("书签源文件不安全")
        limit = 0
        for pos, limit, obj in index._lines(fd, 0, st.st_size, stats):
            try:
                step = step_order.step(obj)
            except step_order.Uncertain:
                return st, []
            # A step rewind can supersede a whole suffix without ever
            # repeating the exact bookmarked number.
            while candidates and candidates[-1][2] >= step:
                candidates.pop()
            if step >= bound.steps:
                continue
            if step in seen:
                repeats.add(step)
            seen.add(step)
            if positions is not None and pos not in positions:
                continue
            msg = antigravity.parse(obj)
            if (not msg or not msg.timestamp or len(msg.body.encode(errors="replace")) > index.MAX_BODY
                    or not eligible(project, source.host, msg.body)):
                continue
            try:
                if datetime.fromisoformat(msg.timestamp).tzinfo is None:
                    continue
            except ValueError:
                continue
            ref = _ref(bound, pos, step, msg)
            if wanted is None or ref in wanted:
                candidates.append((ref, pos, step, msg))
        if (path.resolve() != path or index._stat(path.lstat()) != index._stat(st)
                or index._stat(os.fstat(fd.fileno())) != index._stat(st)):
            raise ValueError("书签源文件发生变化，请重试")
    if limit != st.st_size or stats["malformed"] or stats["oversize"]:
        return st, []
    return st, [(r, pos, msg) for r, pos, step, msg in candidates if step not in repeats]


def import_selected(db, project, bound, old, stats):
    from . import index
    src, guard = bound.source, bound.guard
    sid = key(src)
    if (old and old["path"] == str(src.path) and old["guard"] == guard and index._fresh(old)):
        stats["unchanged"] += 1
        return
    st, rows = records(project, bound, refs(project, sid))
    if old:
        index._remove(db, [sid])
        stats["replaced"] += 1
    stats["bytes_considered"] += st.st_size
    before = stats["added"]
    for _, pos, msg in rows:
        index._put(db, sid, pos, msg, stats)
    db.execute("INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               (sid, src.provider, src.host, src.session, str(src.path), *index._stat(st),
                0, guard, stats["added"] - before))


def _candidates(project, args):
    if args.offset < 0:
        raise ValueError("偏移须为非负数")
    bound = resolve(project, [args.id]).get(args.id)
    if not bound:
        raise ValueError("仅支持归属可核验、已空闲的无项目或主目录主会话，须有完整日志")
    _, rows = records(project, bound)
    result = []
    for ref, _, msg in rows[args.offset:args.offset + args.limit]:
        item = dict(ref=ref, role=msg.role, at=msg.timestamp, bytes=len(msg.body.encode()),
                    linked=ref in project.bookmarks)
        if args.show_excerpts:
            item["excerpt"] = msg.body.encode()[:300].decode(errors="ignore")
        result.append(item)
    return dict(project=project.name, candidates=result, total=len(rows),
                notice="路径只是候选证据。请核对整条消息归属后再授权，不含前后消息。")


def run(args, current, path, entries):
    apply = getattr(args, "apply", False)
    if args.project_action == "messages":
        return _candidates(current, args)
    if args.project_action == "bookmarks":
        return dict(project=current.name, refs=sorted(current.bookmarks))
    remove = args.project_action == "unbookmark"
    change = set(args.refs)
    if len(change) != len(args.refs) or not change or (
            not change <= current.bookmarks if remove else bool(change & current.bookmarks)):
        raise ValueError("消息引用重复、已授权或未登记")
    selected = current.bookmarks - change if remove else current.bookmarks | change
    before = path.read_bytes()
    if Project.parse(before.decode()) != current:
        raise ValueError("项目配置发生变化，请重试")
    changed = _edit_list(before.decode(), "bookmarks", sorted(selected))
    candidate = Project.parse(changed)
    candidate = _resolve([candidate] + [p for file, p in entries if file != path], [candidate])
    if not remove:
        origins = {v.partition("/")[0] for v in change}
        active = resolve(candidate, origins)
        confirmed, versions = set(), {}
        for sid, bound in active.items():
            st, items = records(candidate, bound, refs(candidate, sid) & change)
            versions[sid] = st
            confirmed.update(r for r, _, _ in items)
        if confirmed != change or resolve(candidate, origins) != active:
            raise ValueError("消息已变更、重复或不属于该项目，未授权")
        from .index import _stat
        if any(_stat(active[sid].source.path.lstat()) != _stat(st) for sid, st in versions.items()):
            raise ValueError("确认过程中消息已变化，未授权")
    if apply:
        atomic_write(path, changed.encode(), before)
    return dict(project=current.name, action=args.project_action, applied=apply,
                messages=len(change), bookmarks=len(selected),
                notice="只授权指定版本的单条消息。不会接续原会话或纳入后续消息。" if not remove
                else "只撤销指定书签，保留原文。下次刷新时清理旧索引。")
