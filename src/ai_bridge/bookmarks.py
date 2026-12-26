"""Point grants for individual Antigravity messages. Never grant the thread or future text."""
from dataclasses import dataclass, replace
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
from stat import S_ISREG
import sys
import unicodedata

from . import media as media_mod
from .adapters import antigravity, step_order
from .adapters.snapshot import metadata_copy
from .links import _identity, _edit_list
from .path_identity import same_alias_path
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
        return f"bookmarks-v2:{self.binding}:{self.steps}"


def _origin(project, identity):
    prefix, _, sid = identity.partition(":")
    provider, _, host = prefix.partition("@")
    if (provider != "antigravity" or host not in project.homes
            or _identity(provider, host, sid) != identity
            or identity in project.selected or identity in project.excluded):
        raise ValueError("只能按完整 ID 指定未整段关联的 Antigravity 主会话")
    return host, sid


def resolve(project, identities=None, *, diagnostics=None):
    """Check authority independently of the conversation index and title. No messages read."""
    reasons = diagnostics if diagnostics is not None else {}
    groups = {}
    for identity in (project.bookmarked if identities is None else identities):
        host, sid = _origin(project, identity)
        groups.setdefault(host, []).append(sid)
        reasons[identity] = "unavailable"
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
                identity = f"antigravity@{host}:{sid}"
                if sid in spaces:
                    reasons[identity] = "inactive"
                elif not db.execute("SELECT 1 FROM conversation_summaries WHERE conversation_id=? LIMIT 1",
                                    (sid,)).fetchone():
                    # Only diagnose an absent source with a readable catalog
                    # and log store. A detached mount or linked path is not proof.
                    brain = root / "brain"
                    if brain.is_dir() and not brain.is_symlink():
                        try:
                            (brain / sid).lstat()
                        except FileNotFoundError:
                            reasons[identity] = "missing"
                        except OSError:
                            pass
                    continue
                lineage = antigravity._lineage(sid, spaces, parents, conflicts=project.conflicts)
                if not lineage or lineage[1] or sid in parents:
                    continue
                rows = db.execute("""SELECT project_id, step_count, status, not_fully_idle FROM conversation_summaries
                    WHERE conversation_id=? AND nesting_depth=0 AND killed=0
                      AND (parent_conversation_id IS NULL OR parent_conversation_id='')
                      LIMIT 2""", (sid,)).fetchall()
                if len(rows) != 1:
                    continue
                pid, steps, status, active = rows[0]
                blank = not spaces[sid] and pid == "outside-of-project"
                home_ws = canonical(lineage[0])
                is_home = home_ws == canonical(str(home)) or (
                    bool(home_ws) and same_alias_path(Path(home_ws), home)
                )
                personal = (len(spaces[sid]) == 1 and is_home
                            and isinstance(pid, str) and bool(pid))
                if not (blank or personal) or type(steps) is not int or steps <= 0:
                    continue
                if status != "CASCADE_RUN_STATUS_IDLE" or active != 0:
                    reasons[identity] = "busy" if antigravity.busy(status, active) else "unavailable"
                    continue
                reasons[identity] = "unavailable"
                source = antigravity.selected(home, host, sid)
                if source is None or source.path.name != "transcript_full.jsonl":
                    continue
                binding = _digest([key(source), str(source.path), lineage[0], pid,
                                   project.name, sorted(project.roots)])
                result[key(source)] = Bound(source, binding, steps)
                reasons.pop(identity)
    return result


# Ambiguous research paths, sensitive exchanges and discussion of logins are
# intentionally unsuitable for automatic suggestions. No topic clustering.
_SENSITIVE = re.compile(r"(?:密码|授权码|账号|账户|登录|邮箱|验证码|api[-_ ]?key|oauth|password|"
                        r"credential|cookie|access[_ -]?token|private key|\.env\b|"
                        r"[\w.+-]+@[\w.-]+\.\w+|(?:^|/)\.\.(?:/|$))", re.I)


_PATH_CONT_CHAR = r"[\w.\-+@~#\[]"
_SPACE_PATH_CONT = re.compile(r"(?: +[^\s/\"'`,;:()\[\]{}]+/| *\([^/\n)]+\)/)")


def _quoted_component_mismatch(
    path_body: str,
    match_start: int,
    matched_parent: str,
    tail: str,
    allowed_names: list[str],
    project=None,
) -> bool:
    if match_start <= 0 or path_body[match_start - 1] not in "\"'`":
        return False
    quote_ch = path_body[match_start - 1]
    line = tail.split("\n", 1)[0].rstrip("\r")
    q_pos = line.find(quote_ch)
    seg = line[:q_pos] if q_pos >= 0 else line
    comp = seg.split("/", 1)[0]
    if comp in allowed_names:
        return False
    if sys.platform == "darwin" and project is not None and comp:
        return not project.owns_root(matched_parent + "/" + comp)
    return True


def _existing_longer_sibling(
    parent: str,
    rname: str,
    tail: str,
    allowed_names: list[str] | None = None,
    project=None,
) -> bool:
    # A complete component cannot also name a longer sibling.
    if len(tail) <= len(rname) or tail[len(rname)] in "/\x00":
        return False
    try:
        p = Path(parent)
        if not p.is_dir():
            return False
        darwin = sys.platform == "darwin"
        flags = re.IGNORECASE if darwin else 0
        r_cmp = rname.casefold() if darwin else rname
        allowed_set = {a.casefold() if darwin else a for a in (allowed_names or ())}
        for child in p.iterdir():
            cname = unicodedata.normalize("NFD", child.name) if darwin else child.name
            c_cmp = cname.casefold() if darwin else cname
            if len(cname) <= len(rname) or not c_cmp.startswith(r_cmp) or c_cmp in allowed_set:
                continue
            if not re.match(re.escape(cname) + r"(?!" + _PATH_CONT_CHAR + r")", tail, flags):
                continue
            if darwin and project is not None and project.owns_root(parent + "/" + cname):
                continue
            return True
    except OSError:
        return False
    return False


def eligible(project, host, body):
    """A direct project path is necessary but never sufficient for a grant."""
    if not body or visible_text(body) != body:
        return False
    text = unicodedata.normalize("NFKC", body)
    if not visible_text(text) or _SENSITIVE.search(text):
        return False
    flat = re.sub(r"[\s_-]+", "", text.casefold())
    home_raw = str(project.homes[host])
    raw_body = body
    for alias in ("~", "$HOME"):
        raw_body = re.sub(r"(?<![\w./-])" + re.escape(alias) + r"(?=/)", lambda _: home_raw, raw_body)
    darwin = sys.platform == "darwin"
    path_body = unicodedata.normalize("NFD", raw_body) if darwin else raw_body
    path_fold = path_body.casefold() if darwin else ""
    for root in project.foreign_roots:
        droot = unicodedata.normalize("NFD", root) if darwin else root
        label = root.rsplit("/", 1)[-1]
        names = (label, re.split(r"[-_]", label, maxsplit=1)[0])
        matched_root = (droot.casefold() in path_fold) if darwin else (droot in path_body)
        if matched_root or any(len(name) >= 6 and re.sub(r"[-_]", "", name.casefold()) in flat
                               for name in names):
            return False
    flags = re.IGNORECASE if darwin else 0
    roots_view = [unicodedata.normalize("NFD", root) if darwin else root for root in project.roots]
    by_parent: dict[str, list[str]] = {}
    for root in roots_view:
        parent, sep, rname = root.rpartition("/")
        if sep and parent and rname:
            by_parent.setdefault(parent, []).append(rname)
    for names in by_parent.values():
        names.sort(key=len, reverse=True)
    found = False
    for root in roots_view:
        parent, sep, rname = root.rpartition("/")
        allowed = by_parent.get(parent, [rname]) if sep and parent else [rname]
        for m in re.finditer(r"(?<![\w./-])(?:file://)?(" + re.escape(root) + r")(?!" + _PATH_CONT_CHAR + r")", path_body, flags):
            matched_full = m.group(1)
            if darwin and not project.owns_root(matched_full):
                continue
            rest = path_body[m.end() :]
            if _SPACE_PATH_CONT.match(rest):
                continue
            if sep and parent:
                matched_parent = matched_full.rpartition("/")[0]
                parent_start = m.start(1)
                tail = path_body[m.end() - len(rname) :]
                if _quoted_component_mismatch(path_body, parent_start, matched_parent, tail, allowed, project):
                    continue
                if _existing_longer_sibling(matched_parent, rname, tail, allowed, project):
                    continue
            found = True
            break
    for parent, allowed_names in by_parent.items():
        for m in re.finditer(r"(" + re.escape(parent) + r")/", path_body, flags):
            matched_parent = m.group(1)
            tail = path_body[m.end() :]
            if _quoted_component_mismatch(path_body, m.start(1), matched_parent, tail, allowed_names, project):
                return False
            matched = False
            for rname in allowed_names:
                rm = re.match(r"(" + re.escape(rname) + r")(?!" + _PATH_CONT_CHAR + r")", tail, flags)
                if not rm:
                    continue
                if darwin and not project.owns_root(matched_parent + "/" + rm.group(1)):
                    continue
                if _SPACE_PATH_CONT.match(tail[rm.end() :]):
                    continue
                if _existing_longer_sibling(matched_parent, rname, tail, allowed_names, project):
                    continue
                matched = True
                break
            if matched:
                continue
            if re.match(_PATH_CONT_CHAR + r"+", tail):
                return False
    return found


def _text_ref(bound, offset, step, msg):
    tag = _digest([bound.binding, offset, step, msg.timestamp, msg.role, msg.body])
    return f"{key(bound.source)}/{offset:x}.{tag}"


def _ref(bound, offset, step, msg):
    if not msg.media:
        return _text_ref(bound, offset, step, msg)
    media_sig = [[m.index, m.mime, m.fingerprint, m.content_sha256 or ""] for m in msg.media]
    tag = _digest([bound.binding, offset, step, msg.timestamp, msg.role, msg.body, media_sig])
    return f"{key(bound.source)}/{offset:x}.{tag}"


def refs(project, identity):
    return {s for s in project.bookmarks if s.startswith(identity + "/")}


def unverified(project, reasons, verified):
    """Count only reasons checked for this snapshot. A content mismatch stays inactive."""
    counts = {}
    for sid, reason in reasons.items():
        if reason != "inactive":
            counts[reason] = counts.get(reason, 0) + len(refs(project, sid))
    invalid = len(project.bookmarks) - verified - sum(counts.values())
    if invalid:
        counts["inactive"] = invalid
    return counts


def records(project, bound, wanted=None, *, failed_media=None, sha_cache=None):
    """Stream one changed log. Never stage neighboring text in FTS, even temporarily."""
    from . import index
    source = bound.source
    positions = None if wanted is None else {int(r.partition("/")[2].partition(".")[0], 16) for r in wanted}
    path = source.path
    seen, repeats, candidates = set(), set(), []
    # A pinned message is authorized by its own content and position, independently
    # of the question that preceded it. Suppress only new unattributed candidates.
    approved = refs(project, key(source))
    boundaries = [(-1, "user")]  # Remember only attribution changes across step rewinds.
    stats = index._counters()
    media_roots = None
    roots_key = None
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
            while boundaries[-1][0] >= step:
                boundaries.pop()
            origin = antigravity.request_origin(obj)
            if origin and origin != boundaries[-1][1]:
                boundaries.append((step, origin))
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
            raw_atts = ()
            msg_tokens: dict[tuple[str, str], str] = {}
            if msg.media:
                if media_roots is None:
                    media_roots = media_mod.allowed_roots(
                        project.homes[source.host],
                        source.provider,
                        source.session,
                        project.roots,
                        foreign_roots=project.foreign_roots,
                    )
                    roots_key = media_mod.roots_cache_key(media_roots)
                raw_atts = antigravity.extract_media(obj)
                enriched_list = []
                for m in msg.media:
                    if 1 <= m.index <= len(raw_atts) and raw_atts[m.index - 1].get("kind") == "file":
                        att = raw_atts[m.index - 1]
                        uri = str(att.get("uri") or "")
                        mime = media_mod.normalize_mime(att.get("mime"))
                        ck = (uri, mime, roots_key)
                        if sha_cache is not None and ck in sha_cache:
                            sha, tok = sha_cache[ck]
                        else:
                            tok = media_mod.file_stat_token(att, roots=media_roots) if failed_media is not None else ""
                            sha = media_mod.safe_file_sha256(att, roots=media_roots) or ""
                            if sha_cache is not None:
                                sha_cache[ck] = (sha, tok)
                        if failed_media is not None:
                            msg_tokens[(uri, mime)] = tok
                        enriched_list.append(replace(m, content_sha256=sha))
                    else:
                        enriched_list.append(m)
                msg = replace(msg, media=tuple(enriched_list))
            ref = _ref(bound, pos, step, msg)
            tref = _text_ref(bound, pos, step, msg) if msg.media else ref
            if boundaries[-1][1] == "external" and ref not in approved and tref not in approved:
                if wanted is not None and failed_media is not None and msg_tokens:
                    failed_media.update(msg_tokens)
                continue
            if wanted is None:
                candidates.append((ref, pos, step, msg))
            elif ref in wanted:
                candidates.append((ref, pos, step, msg))
            elif msg.media and tref in wanted:
                candidates.append((tref, pos, step, replace(msg, media=())))
            elif failed_media is not None and msg_tokens:
                failed_media.update(msg_tokens)
        if (path.resolve() != path or index._stat(path.lstat()) != index._stat(st)
                or index._stat(os.fstat(fd.fileno())) != index._stat(st)):
            raise ValueError("书签源文件发生变化，请重试")
    if limit != st.st_size or stats["malformed"] or stats["oversize"]:
        return st, []
    return st, [(r, pos, msg) for r, pos, step, msg in candidates if step not in repeats]


def import_selected(db, project, bound, old, stats, *, sha_cache=None):
    from . import index
    src, guard = bound.source, bound.guard
    sid = key(src)
    wanted = refs(project, sid)
    if old and old["path"] == str(src.path) and index._fresh(old):
        base_guard, marker, watch_raw = old["guard"].partition(":mwatch:")
        if base_guard == guard:
            if old["total"] == len(wanted) and not marker:
                stats["unchanged"] += 1
                return
            if marker:
                try:
                    watched = json.loads(watch_raw)
                except ValueError:
                    watched = None
                if isinstance(watched, list):
                    roots = media_mod.allowed_roots(
                        project.homes[src.host],
                        src.provider,
                        src.session,
                        project.roots,
                        foreign_roots=project.foreign_roots,
                    )
                    if all(
                        isinstance(entry, list) and len(entry) == 3
                        and media_mod.file_stat_token(
                            {"kind": "file", "uri": entry[0], "mime": entry[1]}, roots=roots
                        ) == entry[2]
                        for entry in watched
                    ):
                        stats["unchanged"] += 1
                        return
    failed_media: dict[tuple[str, str], str] = {}
    st, rows = records(project, bound, wanted, failed_media=failed_media, sha_cache=sha_cache)
    if old:
        index._remove(db, [sid])
        stats["replaced"] += 1
    stats["bytes_considered"] += st.st_size
    before = stats["added"]
    for _, pos, msg in rows:
        index._put(db, sid, pos, msg, stats)
    added = stats["added"] - before
    stored_guard = guard
    if added < len(wanted) and len(failed_media) <= 64:
        watched_list = [[uri, mime, tok] for (uri, mime), tok in sorted(failed_media.items())]
        stored_guard = f"{guard}:mwatch:{json.dumps(watched_list, separators=(',', ':'))}"
    db.execute("INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               (sid, src.provider, src.host, src.session, str(src.path), *index._stat(st),
                0, stored_guard, added))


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
            st, items = records(current, bound, refs(candidate, sid) & change)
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
