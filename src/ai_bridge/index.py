"""Single-writer, rebuildable FTS index. No model calls, polling or raw log imports."""
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter_ns
from typing import NamedTuple

from . import media as media_mod
from .adapters import antigravity, codex, current, pages, rollout, step_order
from .adapters.snapshot import IncompatibleLayout
from .commands import excludes_turn
from .model import Message, Source
from .path_identity import same_alias_path
from .privacy import safe_text, visible_text
from .scope import Project, READERS, canonical, key
from .store import database, initialized

VERSION = 3
INDEX_FORMAT = "visible-v10:"
_PAGE = "CASE WHEN instr(f.id,'#') THEN CAST(substr(f.id,instr(f.id,'#')+1) AS INTEGER) ELSE 1 END"
# A non-digest marker represents an entire withheld thread. A legacy
# single-file log can instead keep its digest with a trimmed-history prefix.
_CONFLICT = "workspace-conflict"
_ROLLBACK = "legacy-rollback"
_TRIMMED = _ROLLBACK + ":"
_UNVERIFIED_STEPS = "unverified-steps:"
MAX_RECORD = 8 * 1024 * 1024
MAX_BODY = 256 * 1024  # Documents and individual bookmarks.
MAX_MESSAGE = MAX_RECORD  # A visible chat message fits whenever its native line does.
MISSING_SELECTION = "显式选择的会话不可用，请检查路径或撤销对应授权"
MISSING_SUMMARY = "缺少 Antigravity 摘要库，无法确认原有会话归属，未刷新"
_FILE_COLUMNS = """
    id TEXT PRIMARY KEY, provider TEXT, host TEXT, session TEXT, path TEXT,
    inode TEXT, size INTEGER, mtime INTEGER, cursor INTEGER, guard TEXT"""
_FILES = f"CREATE TABLE files({_FILE_COLUMNS}, total INTEGER)"
_CORE = """
CREATE TABLE meta(policy TEXT NOT NULL);
CREATE VIRTUAL TABLE messages USING fts5(
    body, source UNINDEXED, pos UNINDEXED, role UNINDEXED, stamp UNINDEXED,
    tokenize='trigram'
);
"""
_SCHEMA = _CORE + _FILES + ";"


@contextmanager
def _open(project: Project, write=False):
    path = project.directory / "index.sqlite3"
    policy = INDEX_FORMAT + project.index_policy
    with database(path, write=write, create=write, timeout=3) as db:
        ready = db is not None and initialized(db, _SCHEMA, version=VERSION)
        if not ready and not write:
            raise ValueError("尚无本地索引，请先执行 search")
        if not ready:
            for stmt in _SCHEMA.strip().split(";"):
                if stmt.strip():
                    db.execute(stmt)
            db.execute(f"PRAGMA user_version={VERSION}")
            db.execute("INSERT INTO meta VALUES (?)", (policy,))
        rows = db.execute("SELECT policy FROM meta LIMIT 2").fetchall()
        if len(rows) != 1 or not isinstance(rows[0][0], str) or not rows[0][0]:
            raise ValueError("索引授权记录异常，请保留原文件并核对备份")
        if rows[0][0] != policy:
            if not write:
                raise ValueError("授权配置或索引格式已更改，请先执行 search")
            # Bookmark-only changes must not renumber, reparse, or invalidate
            # ordinary sessions and documents. Never reuse old bookmark rows.
            base = INDEX_FORMAT + project.route_policy
            if re.fullmatch(re.escape(base) + r"(?::bookmarks:[0-9a-f]{64})?", rows[0][0]):
                prior = [r[0] for r in db.execute("SELECT id FROM files WHERE guard GLOB 'bookmarks-v*:*'")]
                _remove(db, list(set(prior) | project.bookmarked))
                db.execute("UPDATE meta SET policy=?", (policy,))
                yield db
                return
            # A permission change invalidates even previously indexed rows.
            db.execute("DELETE FROM messages")
            db.execute("DELETE FROM files")
            if _has_media_table(db):
                db.execute("DELETE FROM media_meta")
            db.execute("UPDATE meta SET policy=?", (policy,))
        yield db


def _guard(fd, pos: int, *, digest=None, stats=None) -> str:
    # A growing file can also have had edits in the middle of older records.
    fd.seek(0)
    h = hashlib.sha256() if digest is None else digest
    if stats is not None:
        stats["bytes_verified"] += pos
    size = min(pos, 64 * 1024)
    buf = memoryview(bytearray(size))
    while pos:
        count = fd.readinto(buf if pos >= size else buf[:pos])
        if not count:
            raise ValueError("校验时源文件已被截断")
        h.update(buf if count == size else buf[:count])
        pos -= count
    return h.hexdigest()


def _matches(fd, pos, expected, stats, *, digest=None):
    started = perf_counter_ns()
    matched = _guard(fd, pos, digest=digest, stats=stats) == expected
    stats["prefix_check_ns"] += perf_counter_ns() - started
    stats["prefix_checks"] += 1
    stats["prefix_mismatches"] += int(not matched)
    return matched


def _stat(st):
    # An editor may restore mtime after rewriting a file with the same length.
    version = getattr(st, "st_ctime_ns", st.st_mtime_ns)
    return f"{st.st_dev}:{st.st_ino}:{version}", st.st_size, st.st_mtime_ns


def _has_media_table(db) -> bool:
    return bool(db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='media_meta'"
    ).fetchone())


def _ensure_media_table(db) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS media_meta(mid INTEGER PRIMARY KEY, source TEXT, items TEXT)")


def _remove(db, ids):
    # FTS5 cannot seek by the UNINDEXED source column. Batch revocations
    # so that each dropped file does not cause a separate full index scan.
    has_media = _has_media_table(db)
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        placeholders = ",".join("?" for _ in chunk)
        db.execute(f"DELETE FROM messages WHERE source IN ({placeholders})", chunk)
        db.execute(f"DELETE FROM files WHERE id IN ({placeholders})", chunk)
        if has_media:
            db.execute(f"DELETE FROM media_meta WHERE source IN ({placeholders})", chunk)


def _lines(fd, start, end, stats, *, on_chunk=None):
    """Do not consume a partially written final line. Skip oversized rows whole."""
    def read_chunk(limit):
        buf = fd.readline(limit)
        if on_chunk is not None:
            on_chunk(buf)
        return buf

    fd.seek(start)
    while (pos := fd.tell()) < end:
        buf = read_chunk(min(MAX_RECORD + 1, end - pos))
        if not buf:
            return
        if len(buf) > MAX_RECORD:
            while buf and not buf.endswith(b"\n") and fd.tell() < end:
                buf = read_chunk(min(65536, end - fd.tell()))
            if not buf.endswith(b"\n"):
                break
            stats["oversize"] += 1
            yield pos, fd.tell(), None
            continue
        if not buf.endswith(b"\n"):
            break
        try:
            record = json.loads(buf)
        except (ValueError, RecursionError):
            record = None
        if not isinstance(record, dict):
            stats["malformed"] += 1
            record = None
        yield pos, fd.tell(), record


def _stamp(msg):
    if msg.timestamp:
        try:
            dt = datetime.fromisoformat(msg.timestamp)
            if dt.tzinfo:
                return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")
        except (ValueError, OverflowError):
            pass
    return ""


def _put(db, sid, pos, msg, stats):
    if msg is None:
        return
    if len(msg.body) > MAX_MESSAGE or len(msg.body.encode(errors="replace")) > MAX_MESSAGE:
        stats["oversize"] += 1
        return
    body = visible_text(msg.body)
    if not body:
        stats["filtered"] += 1
        return
    stamp = _stamp(msg)
    cur = db.execute("INSERT INTO messages VALUES (?,?,?,?,?)",
                     (body, sid, pos, msg.role, stamp))
    if msg.media:
        _ensure_media_table(db)
        items = []
        for m in msg.media:
            entry = {"index": m.index, "mime": m.mime, "fp": m.fingerprint}
            if m.content_sha256:
                entry["content_sha256"] = m.content_sha256
            items.append(entry)
        payload = json.dumps(items, separators=(",", ":"))
        db.execute("INSERT OR REPLACE INTO media_meta VALUES (?,?,?)", (cur.lastrowid, sid, payload))
    stats["added"] += 1


def _parts(src):
    if not src.pages:
        yield key(src), None
    for number, page in enumerate(src.pages, 1):
        # Each prefix is immutable under this key. A new cutoff gets a new row.
        suffix = f"{page.end}.{page.lines}" if page.end is not None else "tip"
        yield f"{key(src)}#{number}.{suffix}", page


class _LogGrew(ValueError):
    """Only a live append may warrant one extra local attempt."""


class _WithholdThread(Exception):
    """Do not return any page of a thread with an uncertain boundary."""

    def __init__(self, reason, version):
        self.reason = reason
        self.version = version


def _continuation(guard, limit, cursor):
    """Decode an optional first-unpublished offset. Unknown markers force replay."""
    base, marker, tail = guard.removesuffix(":external").partition(":held:")
    resume = step_order.resumable(base, limit)
    if not marker:
        return resume, None
    held = re.fullmatch(r"([0-9]{1,19}):([0-9]{1,19})", tail)
    if (not resume or limit is None or not held or int(held[1]) >= cursor
            or not int(base.split(":")[1]) <= int(held[2]) < 2**63):
        return None, None
    return resume, (int(held[1]), held[2])


def _confirmed_failures(project, src):
    """Use the same launch/parent proof as handoff, even on a warm index append."""
    from . import turns
    if not project or src.step_count is None or src.parent:
        return set()
    try:
        parent = current.antigravity_parent(project.homes[src.host], src.session, src.host)
    except ValueError:
        return set()
    if parent.path != src.path or parent.step_count != src.step_count:
        return set()
    checked = set()
    events, _ = turns.scan(parent, project)
    turns.group(events, True, verified_failures=checked)
    return checked


_CWD = ":cwd:"


def _workspaces(guard):
    _, marker, data = guard.partition(_CWD)
    return json.loads(data) if marker else ()


def _still_blocked(prior, project, src):
    """A checkout can be repaired without a new message. Store only the failed offset."""
    guard = prior["guard"]
    if not guard.startswith(_CONFLICT + ":"):
        return False
    path = Path(prior["path"])
    with rollout.open_log(path) as fd:
        fd.seek(int(guard.split(":")[1]))
        line = fd.readline(MAX_RECORD + 1)
    if len(line) > MAX_RECORD or not line.endswith(b"\n"):
        return False
    row = json.loads(line)
    cwd = canonical(pages.workspace(row["payload"]["cwd"], src.host))
    return not project.permits_context(src.workspace, cwd)


def _import(db, src, old, stats, *, part=None, page=None, project=None, resolve_steps=False):
    sid, path = part or key(src), page.path if page else src.path
    if path.resolve() != path or not path.is_file():
        raise ValueError("源路径不存在或含符号链接")
    with rollout.open_log(path) as fd:
        stat = os.fstat(fd.fileno())
        if stat.st_nlink != 1:
            raise ValueError("会话日志和记忆文档不能是硬链接")
        inode, size, mtime = _stat(stat)
        clipped = page is not None and page.end is not None
        end = page.end if clipped else size
        if end > size and not rollout.compressed(path):
            raise ValueError("分页日志被截断，无法核实历史范围")
        same = (old and old["path"] == str(path)
                and old["inode"].rpartition(":")[0] == inode.rpartition(":")[0])
        desktop = src.provider == "antigravity" and path.suffix == ".jsonl"
        previous = old["guard"] if same else ""
        workspaces = set(_workspaces(previous))
        if same and (previous.startswith(_CONFLICT) or any(
                not project.permits_context(src.workspace, cwd) for cwd in workspaces)):
            same = False
            previous = ""
        previous = previous.partition(_CWD)[0]
        unchanged = same and old["inode"] == inode and old["size"] == size and old["mtime"] == mtime
        if unchanged and (not desktop or old["guard"].startswith(step_order.prefix(src.step_count))):
            stats["unchanged"] += 1
            return
        if (same and clipped and old["cursor"] == end and _matches(fd, end, previous, stats)
                and _stat(path.stat()) == (inode, size, mtime)):
            # The writer touched only a discarded suffix. Keep row IDs and
            # expansion references for the already verified prefix.
            db.execute("UPDATE files SET inode=?,size=?,mtime=? WHERE id=?", (inode, size, mtime, sid))
            stats["unchanged"] += 1
            return
        is_doc = path.suffix == ".md"
        digest = hashlib.sha256()
        continuation, held = (None, None)
        # The system delivery and its reply may land in different refreshes.
        external = desktop and previous.endswith(":external")
        if desktop and same:
            continuation, held = _continuation(previous, src.step_count, old["cursor"])
        expected = continuation[1] if continuation else previous.removeprefix(_TRIMMED)
        # Only reuse a complete digest for a stable local generation. Windows
        # mounts do not always have an independent, high-resolution ctime.
        stable = (unchanged and continuation and src.host == "wsl"
                  and path.parts[1:2] != ("mnt",) and old["cursor"] == size)
        if stable and held is None:
            # A metadata-only change which crosses no logged step. The old
            # terminal step is below BOTH visibility limits. A paused tail,
            # missing boundary or rewind past that step cannot use this path.
            guard = step_order.Order(src.step_count, continuation[0]).encode(expected)
            if external:
                guard += ":external"
            db.execute("UPDATE files SET guard=? WHERE id=?", (guard, sid))
            stats["unchanged"] += 1
            stats["summary_reused"] += 1
            return
        append = stable or (same and not clipped and not is_doc and size > old["size"]
                            and (not desktop or continuation)
                            and _matches(fd, old["cursor"], expected, stats, digest=digest))
        if not append:
            workspaces.clear()
        cursor = old["cursor"] if append else 0
        added_before = stats["added"]
        if old and not append:
            digest = hashlib.sha256()
            _remove(db, [sid])
            stats["replaced"] += 1
        if is_doc:
            if size <= MAX_BODY:
                data = fd.read(size)
                stats["bytes_considered"] += len(data)
                digest.update(data)
                text = data.decode("utf-8")
                stamp = datetime.fromtimestamp(mtime / 1e9, timezone.utc).isoformat()
                _put(db, sid, 0, Message("document", text, stamp), stats)
            else:
                stats["oversize"] += 1
            cursor = size
            # Documents are always replaced wholesale. Never stream the
            # contents of an oversized document just to compute a guard.
            guard = digest.hexdigest()
        else:
            # Stream new bytes into the verified prefix. Only a split record
            # needs a checkpoint, in case the file ends before its newline.
            checkpoint = paused = None
            can_pause = desktop and src.step_count is not None and not resolve_steps
            last = continuation[0] if append and desktop else "start"
            if append and held is not None:
                if previous.startswith(step_order.prefix(src.step_count)):
                    # Still waiting for the same summary. Check only the new
                    # steps against the previously verified terminal number.
                    paused = held[0], last
                    last = held[1]
                else:
                    cursor = held[0]
                    if stable:
                        stats["summary_resumed"] += 1
            hashed = old["cursor"] - cursor if append else 0

            def count_chunk(buf):
                stats["bytes_considered"] += len(buf)

            def hash_chunk(buf):
                nonlocal checkpoint, hashed
                count_chunk(buf)
                # Replaying unpublished lines cannot feed them twice to SHA.
                # The previous digest ends at a complete line boundary.
                if hashed:
                    hashed -= len(buf)
                    if hashed < 0:
                        raise ValueError("核验期间日志边界发生变化，请重试")
                    return
                if buf.endswith(b"\n"):
                    checkpoint = None
                elif checkpoint is None:
                    checkpoint = digest.copy()
                digest.update(buf)

            parse = READERS[src.provider].parse
            observe = stats.get("_observe")  # Only doctor --probe supplies a collector.
            # A valid prefix already contains its checked header. Recheck any
            # headers encountered while streaming new bytes, without a second read.
            need_header = src.provider == "codex" and part is not None and not cursor
            trimmed = append and previous.startswith(_TRIMMED)
            wait_for_user = trimmed and not old["total"]
            external = external and append
            failures = None
            order = step_order.Order(src.step_count, last)
            active = None
            if resolve_steps:
                try:
                    active = step_order.active_offsets(_lines(fd, 0, end, _counters(), on_chunk=count_chunk))
                except step_order.Uncertain:
                    raise _WithholdThread(_UNVERIFIED_STEPS + step_order.prefix(src.step_count),
                                          (inode, size, mtime)) from None
            lines = 0
            import_sha_cache: dict[tuple[str, str, tuple[str, ...]], str] = {}
            for pos, cursor, record in _lines(fd, cursor, end, stats, on_chunk=hash_chunk):
                lines += 1
                if desktop:
                    try:
                        if active is not None and pos not in active:
                            continue
                        last = order.last
                        if not order.include(record):
                            # The desktop may append before committing its
                            # new step count. Keep checking every later step
                            # for rewinds, retaining no unpublished message.
                            if can_pause and paused is None:
                                paused = pos, last
                            continue
                    except step_order.Uncertain:
                        raise _WithholdThread(_UNVERIFIED_STEPS + step_order.prefix(src.step_count),
                                              (inode, size, mtime)) from None
                if record is not None:
                    if observe:
                        observe(stats, record, desktop)
                    if src.provider == "codex" and record.get("type") == "session_meta":
                        if not codex.header_matches(src, page, record.get("payload")):
                            raise ValueError("Codex 日志归属或分页发生变化，已取消本次更新")
                        need_header = False
                    if need_header:
                        raise ValueError("Codex 日志缺少会话标识，已取消本次更新")
                    if src.provider == "codex" and record.get("type") == "turn_context":
                        payload = record.get("payload")
                        if isinstance(payload, dict) and "cwd" in payload:
                            cwd = canonical(pages.workspace(payload["cwd"], src.host))
                            src_ws = canonical(src.workspace)
                            same_ws = cwd == src_ws or (
                                bool(cwd) and bool(src_ws) and same_alias_path(Path(cwd), Path(src_ws))
                            )
                            if not cwd or not (project.permits_context(src.workspace, cwd)
                                               if project else same_ws):
                                raise _WithholdThread(f"{_CONFLICT}:{pos}", (inode, size, mtime))
                            if project and not same_ws and not project.owns_root(cwd):
                                workspaces.add(cwd)
                    if src.provider == "codex" and codex.rollback(record):
                        # Legacy counts refer to logical turns, including
                        # context absent from this visible-only index. Never
                        # guess a cutoff by counting FTS rows or JSON lines.
                        if page is not None:
                            raise _WithholdThread(_ROLLBACK, (inode, size, mtime))
                        _remove(db, [sid])
                        stats["added"] = added_before
                        append = False
                        trimmed = wait_for_user = True
                        continue
                    if desktop:
                        if antigravity.failed_child(record):
                            if failures is None:
                                failures = _confirmed_failures(project, src)
                            if pos in failures:
                                continue
                        if origin := antigravity.request_origin(record):
                            external = origin == "external"
                        if external:
                            continue
                    msg = parse(record)
                    if wait_for_user and (not msg or msg.role != "user"):
                        continue
                    if msg and msg.media and project is not None:
                        roots = media_mod.allowed_roots(
                            project.homes[src.host],
                            src.provider,
                            src.session,
                            project.roots,
                            foreign_roots=project.foreign_roots,
                        )
                        roots_key = media_mod.roots_cache_key(roots)
                        extractor = antigravity.extract_media if desktop else codex.extract_media
                        raw_atts = extractor(record)
                        enriched = []
                        for m in msg.media:
                            if 1 <= m.index <= len(raw_atts) and raw_atts[m.index - 1].get("kind") == "file":
                                att = raw_atts[m.index - 1]
                                ck = (str(att.get("uri") or ""), media_mod.normalize_mime(att.get("mime")), roots_key)
                                if ck not in import_sha_cache:
                                    import_sha_cache[ck] = media_mod.safe_file_sha256(att, roots=roots) or ""
                                enriched.append(replace(m, content_sha256=import_sha_cache[ck]))
                            else:
                                enriched.append(m)
                        msg = replace(msg, media=tuple(enriched))
                    _put(db, sid, pos, msg, stats)
                    if wait_for_user and stats["added"] > added_before:
                        wait_for_user = False
            if clipped and (lines != page.lines or cursor != end):
                raise ValueError("分页行数或换行位置不匹配，已取消更新")
            if hashed:
                raise ValueError("核验期间日志被截断，请重试")
            stats["pending"] += int(cursor < end)
            guard = expected if stable else (checkpoint or digest).hexdigest()
            if desktop:
                if paused is None:
                    guard = order.encode(guard)
                else:
                    # Preserve the full verified digest, and the last admitted
                    # step for the next replay. Older readers rebuild a changed
                    # file if they encounter this optional suffix.
                    pos, visible_last = paused
                    prefix = step_order.Order(src.step_count, visible_last).encode(guard)
                    guard = f"{prefix}:held:{pos}:{order.last}"
                    stats["paused_tails"] += 1
                if external:
                    guard += ":external"
            if trimmed:
                guard = _TRIMMED + guard
        after = _stat(path.stat())
        if after != (inode, size, mtime):
            if (not is_doc and not clipped and after[1] > size
                    and after[0].rpartition(":")[0] == inode.rpartition(":")[0]):
                raise _LogGrew
            raise ValueError("同步时源文件发生变化，已回退本次索引更新，请重试")
        if workspaces:
            guard += _CWD + json.dumps(sorted(workspaces))
        total = (old["total"] if append else 0) + stats["added"] - added_before
        db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   (sid, src.provider, src.host, src.session, str(path),
                    inode, size, mtime, cursor, guard, total))


def _import_thread(db, project, src, old, stats):
    """A turn can be written after the prompt, or span several physical pages."""
    parts = dict(_parts(src))
    withheld = (_ROLLBACK, _UNVERIFIED_STEPS + step_order.prefix(src.step_count))
    for sid, page in parts.items():
        prior = old.get(sid)
        if (prior and prior["path"] == str(page.path if page else src.path)
                and (prior["guard"] in withheld or prior["guard"].startswith(_CONFLICT))
                and _fresh(prior) and (prior["guard"] in withheld or _still_blocked(prior, project, src))):
            return
    before = stats.copy()
    for sid, page in parts.items():
        prior = old.get(sid)
        try:
            try:
                _import(db, src, prior, stats, part=sid, page=page, project=project)
            except step_order.Rewind:
                # The rewind may cut into an already indexed prefix. Remove
                # tentative rows too, then resolve the complete active branch.
                _remove(db, [sid])
                _reset_counts(stats, before)
                stats["desktop_rewinds"] += 1
                try:
                    _import(db, src, None, stats, part=sid, project=project, resolve_steps=True)
                except step_order.Rewind:
                    raise ValueError("核对步骤顺序时日志发生变化，请稍后重试") from None
        except _WithholdThread as change:
            # Remove previously indexed pages AND any rows inserted earlier
            # in this transaction. Never fall back to a neighboring turn.
            _remove(db, list(parts))
            db.execute("""INSERT INTO files(id,provider,host,session,path,inode,size,mtime,cursor,guard,total)
                          VALUES (?,?,?,?,?,?,?,?,0,?,0)""",
                       (sid, src.provider, src.host, src.session, str(page.path if page else src.path),
                        *change.version, change.reason))
            _reset_counts(stats, before)
            return


def _totals(db):
    """Count metadata only. No warning or count depends on a hidden keyword hit."""
    row = db.execute("SELECT sum(total), sum(guard GLOB ?), sum(guard GLOB ?), sum(guard GLOB ?) FROM files",
                     (_CONFLICT + "*", _ROLLBACK + "*", _UNVERIFIED_STEPS + "*")).fetchone()
    return tuple(value or 0 for value in row)


def sync(project: Project, rebuild=False, *, only="", documents=False, peer=None) -> dict:
    if peer and (rebuild or documents or peer.provider != only or not project.accepts(peer)):
        raise ValueError("指定的对端会话不在检索范围")
    if ((only and only not in READERS) or (rebuild and (only or documents))):
        raise ValueError("不支持指定来源的全库重建")
    stats = _counters()
    for attempt in range(2):
        try:
            return _sync_once(project, rebuild, only, documents, stats=stats, peer=peer)
        except _LogGrew:
            # Roll back first and rediscover ownership and page cutoffs.
            if attempt:
                raise ValueError("日志仍在写入，索引更新已回退，请稍后重试") from None
            _reset_counts(stats, _counters())
            stats["growth_retries"] += 1


_COSTS = ("bytes_considered", "bytes_verified", "prefix_checks", "prefix_mismatches", "prefix_check_ns")


def _reset_counts(stats, before):
    # A rollback discards tentative rows, never the work already spent.
    stats.update(before, **{key: stats[key] for key in _COSTS})


def _counters():
    return dict.fromkeys(("sources", "unchanged", "added", "removed", "replaced",
                          "pending", "malformed", "filtered", "oversize", *_COSTS,
                          "summary_reused", "summary_resumed", "paused_tails", "growth_retries",
                          "workspace_conflicts", "legacy_rollbacks", "desktop_rewinds", "unverified_steps"), 0)


def _sync_once(project, rebuild, only, documents=False, *, stats, peer=None):
    with _open(project, True) as db:
        marked = project.bookmarked
        old = {r["id"]: r for r in db.execute("SELECT * FROM files")
               if (not only or r["provider"] == only) and (not documents or r["path"].endswith(".md"))
               and (not peer or r["id"].partition("#")[0] == key(peer))}
        selected = {}
        sources = (peer,) if peer else project.documents(only) if documents else project.sources(only)
        for src in sources:
            sid = key(src)
            if src.path.suffix == ".md" and not src.path.exists():
                continue
            if sid in selected:
                raise ValueError("存在重复来源，请核对项目配置")
            selected[sid] = src
        pins = {}
        include_pins = not peer and marked and not documents and only in ("", "antigravity")
        if include_pins:
            from . import bookmarks
            reasons = {}
            pins = bookmarks.resolve(project, diagnostics=reasons)
            if selected.keys() & pins.keys():
                raise ValueError("书签与会话授权重复")
            selected.update({sid: bound.source for sid, bound in pins.items()})
        requested = {v for v in project.selected if not only or v.startswith(only + "@")}
        absent = requested - selected.keys()
        if absent and not documents and not peer:
            raise ValueError(MISSING_SELECTION)
        # A missing AG metadata file cannot prove that previously matched logs
        # have been unassigned. Keep the index and withhold these results.
        for sid, row in old.items():
            if (row["provider"] == "antigravity" and sid not in selected
                    and row["path"].endswith(".jsonl") and Path(row["path"]).is_file()
                    and not (project.homes[row["host"]] /
                             ".gemini/antigravity/conversation_summaries.db").is_file()):
                raise ValueError(MISSING_SUMMARY)
        if rebuild:
            db.execute('DELETE FROM messages')
            db.execute('DELETE FROM files')
            if _has_media_table(db):
                db.execute('DELETE FROM media_meta')
            old.clear()
        parts = {part for src in selected.values() for part, _ in _parts(src)}
        removed = list(old.keys() - parts)
        _remove(db, removed)
        stats["removed"] = len(removed)
        for sid, src in selected.items():
            if sid in pins:
                bookmarks.import_selected(db, project, pins[sid], old.get(sid), stats)
            else:
                _import_thread(db, project, src, old, stats)
        if include_pins:
            stats["bookmarks"] = sum(db.execute("SELECT total FROM files WHERE id=?", (sid,)).fetchone()[0]
                                     for sid in pins)
            stats.update({k + "_bookmarks": n for k, n in
                          bookmarks.unverified(project, reasons, stats["bookmarks"]).items()})
        stats["indexed"], conflicts, rollbacks, uncertain = _totals(db)
        if not documents and only in ("", "codex"):
            stats["workspace_conflicts"] = conflicts
            stats["legacy_rollbacks"] = rollbacks
        if not documents and only in ("", "antigravity"):
            stats["unverified_steps"] = uncertain
        stats["sources"] = len(selected)
        stats["files"] = len(parts)
    return stats


def _snippet(text: str, query: str, budget: int):
    # A late match in a short reply should not force another expand call.
    if len(text) <= budget and len(text.encode("utf-8")) <= budget:
        return 0, text
    # Case conversion can expand a code point and shift offsets in the
    # original string. Match there instead, using literal text only.
    hit = re.search(re.escape(query), text, re.IGNORECASE) if query else None
    start = 0
    if hit:
        prefix = min(22, max(0, budget - len(hit[0].encode())) // 4)
        start = max(0, hit.start() - prefix)
    excerpt = text[start:start + budget]
    return start, excerpt.encode()[:budget].decode("utf-8", errors="ignore")


def _fresh(row):
    path = Path(row["path"])
    try:
        stat = path.lstat()
        return (path.resolve() == path and stat.st_nlink == 1
                and _stat(stat) == (row["inode"], row["size"], row["mtime"]))
    except (OSError, RuntimeError):
        return False


def _time_bound(value):
    if value is None:
        return ""
    try:
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            value += "T00:00:00+00:00"
        dt = datetime.fromisoformat(value)
        if dt.tzinfo:
            return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, OverflowError):
        pass
    raise ValueError("请使用 UTC 日期或带时区的 ISO 时间")


def _time_range(since, until):
    low, high = _time_bound(since), _time_bound(until)
    if high and low >= high:
        raise ValueError("截止时间必须晚于开始时间")
    return low, high


def export(project: Project, peer: Source, *, since=None, until=None) -> Iterator[dict]:
    """Stream one verified chat's visible history in original message order."""
    if not peer or peer.host != "wsl" or peer.path.suffix != ".jsonl" or not project.accepts(peer):
        raise ValueError("未获该会话的整段授权")
    low, high = _time_range(since, until)
    sync(project, only=peer.provider, peer=peer)
    sid = key(peer)
    parts = {part: number for number, (part, _) in enumerate(_parts(peer), 1)}
    with _open(project) as db:
        # Verify the entire chain before emitting even its first message. A
        # metadata-only move, rewind or new head can invalidate a fresh log.
        first = next(iter(parts))
        file = db.execute("SELECT guard FROM files WHERE id=?", (first,)).fetchone()
        if (not file or file["guard"] == _ROLLBACK or file["guard"].startswith((_CONFLICT, _UNVERIFIED_STEPS))
                or current.resolve(project.homes.get(peer.host), peer.provider, peer.session) != peer
                or not _current(db, project, first, {})):
            raise ValueError("会话历史已变化或无法核验，已停止导出")
        # Sort only positions, never the bodies of a whole transcript. Replayed
        # pages can have newer rowids than the live tip. Timestamps may repeat.
        rows = db.execute("""SELECT messages.rowid AS mid, source, pos, role, stamp
            FROM messages JOIN files f ON f.id=source
            WHERE f.provider=? AND f.host=? AND f.session=? AND role IN ('user','assistant')
              AND stamp>=? AND (?='' OR (stamp<>'' AND stamp<?))
            ORDER BY CAST(substr(f.id,instr(f.id,'#')+1) AS INTEGER), pos""",
            (peer.provider, peer.host, peer.session, low, high, high))
        for row in rows:
            if row["source"] not in parts:
                continue
            body = db.execute("SELECT body FROM messages WHERE rowid=?", (row["mid"],)).fetchone()[0]
            if body and visible_text(body) == body:
                yield dict(source=sid, page=parts[row["source"]], offset=row["pos"],
                           at=row["stamp"], role=row["role"], text=body)


def query_words(query, terms, limit, offset):
    if type(offset) is not int or offset < 0:
        raise ValueError("搜索偏移量须为非负整数")
    words = [q.strip() for q in (query, *terms)]
    if len(words) > 8 or any(not q or len(q.encode()) > 128 for q in words) or not 1 <= limit <= 3:
        raise ValueError("最多 8 个查询词，每个须为 1–128 字节，结果数量须为 1–3")
    if any(safe_text(q) != q for q in words):
        raise ValueError("请勿使用敏感信息查询")
    return words


def _components(phrase):
    """Split only simple space-separated keywords. Operators and code stay literal."""
    words = phrase.split()
    if (2 <= len(words) <= 8 and len(set(w.casefold() for w in words)) == len(words)
            and all(len(w) >= 2 and w.upper() not in ("AND", "OR", "NOT", "NEAR")
                    and re.fullmatch(r"\w+(?:[-.]\w+)*", w) for w in words)):
        return words
    return [phrase]


class Match(NamedTuple):
    rank: int
    positions: tuple

    def excerpt(self, body, budget, hit):
        # Keep disjoint regions separate. Expansion starts at the first
        # actual occurrence, never at an offset in stitched-together text.
        first, last = self.positions[0], max(self.positions, key=lambda m: m.end())
        if len(self.positions) == 1:
            return _snippet(body, first[0], budget)
        hit["match"] = "all_terms"
        if last.end() - first.start() <= budget:
            span = body[first.start():last.end()]
            if len(span.encode()) <= budget:
                return _snippet(body, span, budget)
        extra = max(0, budget - sum(len(m[0].encode()) for m in self.positions)) // len(self.positions)
        pieces = [_snippet(body, m[0], extra + len(m[0].encode())) for m in self.positions]
        hit["also"] = [text for _, text in pieces[1:]]
        return pieces[0]


def matcher(words):
    """Shared by the local FTS hits, live session reads and worker reports."""
    exact = [re.compile(re.escape(w), re.I) for w in words]
    groups = [[re.compile(re.escape(t), re.I) for t in terms] if len(terms) > 1 else []
              for terms in map(_components, words)]

    def find(body):
        for i, pattern in enumerate(exact):
            if hit := pattern.search(body):
                return Match(i, (hit,))
        for i, group in enumerate(groups, len(exact)):
            if group and all(matches := [pattern.search(body) for pattern in group]):
                return Match(i, tuple(sorted(matches, key=lambda m: m.start())))
    return find


def format_results(out, compact):
    """Share one source label only when every returned hit has that source."""
    hits = out["results"]
    if compact and len(hits) > 1 and len({hit["source"] for hit in hits}) == 1:
        out["source"] = hits[0]["source"]
        for hit in hits:
            del hit["source"]
    return out


def search(project: Project, query: str, provider="", limit=3, budget=900, *, refresh=False,
           documents=False, peer=None, terms=(), around=None, since=None, until=None, before=None, offset=0) -> dict:
    """One refresh and one query for all literal alternatives. No inferred synonyms."""
    words = query_words(query, terms, limit, offset)
    if provider and provider not in READERS:
        raise ValueError("来源不合法")
    if not 480 <= budget <= 1200 or around is not None and not 0 <= around <= 3:
        raise ValueError("片段总预算须在 480 至 1200 字节之间，前后文最多各 3 轮")
    if peer and (documents or not project.accepts(peer) or peer.provider != provider):
        raise ValueError("未获该会话的整段授权")
    low, high = _time_range(since, until)
    if documents and not any(not provider or s.provider == provider for s in project.docs):
        return {"kind": "[AI-BRIDGE-RECALL]", "results": [], "stale_matches": 0,
                "empty_reason": "该范围未关联记忆文档，可用 project documents 预览候选"}
    groups = list(map(_components, words))
    if all(len(q) >= 3 for group in groups for q in group):
        match = "messages MATCH ?"
        def literal(q):
            return '"' + q.replace('"', '""') + '"'
        values = [" OR ".join("(" + " AND ".join(map(literal, group)) + ")" for group in groups)]
        order = "rank, stamp DESC"
    else:
        match = "(" + " OR ".join(" AND ".join("instr(lower(body), lower(?))" for _ in group)
                                 for group in groups) + ")"
        values, order = [q for group in groups for q in group], "stamp DESC"
    if documents:
        match += " AND role='document'"
    if peer:
        match += " AND f.host=? AND f.session=?"
        values.extend((peer.host, peer.session))
    if before is not None:
        if not peer:
            raise ValueError("回填边界仅适用于已绑定对端")
        match += f" AND ({_PAGE},pos)<(?,?)"
        values.extend(before)
    if low:
        match += " AND stamp>=?"
        values.append(low)
    if high:
        match += " AND stamp<>'' AND stamp<?"
        values.append(high)
    return _results(project, match, tuple(values), order, provider, limit, budget, words,
                    documents=documents, refresh=refresh, peer=peer, context=(around, low, high, before), offset=offset)


def _pages_fresh(db, file, active, project):
    """Compare the entire resolved chain, including every path and cutoff."""
    parts = list(db.execute("SELECT * FROM files WHERE provider='codex' AND host=? AND session=?",
                            (file["host"], file["session"])))
    expected = {part: str(page.path) for part, page in _parts(active)}
    if expected != {r["id"]: r["path"] for r in parts}:
        return None
    if any(not project.permits_context(active.workspace, cwd)
           for part in parts for cwd in _workspaces(part["guard"])):
        return None
    return all(_fresh(r) for r in parts)


def _refresh_hit_media(
    project: Project,
    media_hits: list[dict],
    *,
    sha_cache: dict[tuple[str, str, tuple[tuple[str, ...], tuple[str, ...]]], tuple[str, str]] | None = None,
) -> tuple[set[str], set[tuple[str, int]]]:
    """Lazily verify file-backed media only for returned search hits, deduplicated by file path."""
    by_file: dict[str, list[dict]] = {}
    for entry in media_hits:
        by_file.setdefault(entry["file"]["id"], []).append(entry)
    if sha_cache is None:
        sha_cache = {}
    updates: list[tuple[dict, list[dict], str]] = []
    stale_bookmark_sids: set[str] = set()
    stale_bookmark_keys: set[tuple[str, int]] = set()
    for part_entries in by_file.values():
        finfo = part_entries[0]["file"]
        if not _fresh(finfo):
            continue
        roots = media_mod.allowed_roots(
            project.homes[finfo["host"]],
            finfo["provider"],
            finfo["session"],
            project.roots,
            foreign_roots=project.foreign_roots,
        )
        roots_key = media_mod.roots_cache_key(roots)
        extractor = antigravity.extract_media if finfo["provider"] == "antigravity" else codex.extract_media
        limited_file = bool(part_entries[0]["limited"])
        bound = finfo["size"] if (limited_file and str(finfo["guard"]).startswith("bookmarks-v2:")) else finfo["cursor"]
        try:
            with rollout.open_log(Path(finfo["path"])) as stream:
                for entry in part_entries:
                    pos = entry["row"]["pos"]
                    if not (0 <= pos < bound):
                        continue
                    stream.seek(pos)
                    line = stream.readline(min(MAX_RECORD, bound - pos) + 1)
                    if not line.endswith(b"\n") or len(line) > MAX_RECORD:
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    raw_atts = extractor(record)
                    mitems = [dict(m) for m in entry["mitems"] if isinstance(m, dict)]
                    changed = False
                    for item in mitems:
                        idx = item.get("index")
                        if not isinstance(idx, int) or not (1 <= idx <= len(raw_atts)):
                            continue
                        att = raw_atts[idx - 1]
                        if att.get("kind") != "file":
                            continue
                        if media_mod.attachment_fingerprint(att) != item.get("fp"):
                            continue
                        ck = (str(att.get("uri") or ""), media_mod.normalize_mime(att.get("mime")), roots_key)
                        if ck not in sha_cache:
                            tok = media_mod.file_stat_token(att, roots=roots)
                            sha = media_mod.safe_file_sha256(att, roots=roots) or ""
                            sha_cache[ck] = (sha, tok)
                        live_sha, _ = sha_cache[ck]
                        old_sha = item.get("content_sha256") or ""
                        if live_sha != old_sha:
                            if entry["limited"]:
                                stale_bookmark_sids.add(entry["sid"])
                                stale_bookmark_keys.add((entry["sid"], int(entry["row"]["pos"])))
                                changed = False
                                break
                            if live_sha:
                                item["content_sha256"] = live_sha
                            else:
                                item.pop("content_sha256", None)
                            changed = True
                    if changed:
                        updates.append((entry, mitems, json.dumps(mitems, separators=(",", ":"))))
        except (OSError, ValueError):
            continue
    if updates:
        with _open(project, write=True) as db:
            if _has_media_table(db):
                for entry, mitems, payload in updates:
                    row = entry["row"]
                    cur_file = db.execute("SELECT * FROM files WHERE id=?", (row["id"],)).fetchone()
                    if not cur_file or not _fresh(cur_file):
                        continue
                    cur_msg = db.execute(
                        "SELECT source, pos FROM messages WHERE rowid=?",
                        (row["mid"],),
                    ).fetchone()
                    if not cur_msg or cur_msg["source"] != row["id"] or cur_msg["pos"] != row["pos"]:
                        continue
                    db.execute("UPDATE media_meta SET items=? WHERE mid=?", (payload, row["mid"]))
                    media_list = [
                        dict(
                            index=m["index"],
                            mime=m["mime"],
                            media_ref=_media_reference(
                                project, row, entry["digest"], m["index"], m["mime"], m["fp"], m.get("content_sha256")
                            ),
                        )
                        for m in mitems
                        if m.get("fp")
                    ]
                    if media_list:
                        entry["hit"]["media"] = media_list
    if stale_bookmark_sids:
        from . import bookmarks
        with _open(project, write=True) as db:
            pins = bookmarks.resolve(project, stale_bookmark_sids)
            for sid in stale_bookmark_sids:
                _remove(db, [sid])
                if sid in pins:
                    bookmarks.import_selected(db, project, pins[sid], None, _counters(), sha_cache=sha_cache)
    return stale_bookmark_sids, stale_bookmark_keys


def _results(project, match, params, order, provider, limit, budget, query, *,
             documents, refresh, peer, context, offset):
    params = (*params, provider, provider)
    # Exact phrases ahead of distributed words, primary before aliases.
    if len(query) > 1 or any(len(_components(q)) > 1 for q in query):
        order = ("CASE " + " ".join(f"WHEN instr(lower(body), lower(?)) THEN {i}"
                                    for i in range(len(query))) + f" ELSE {len(query)} END, " + order)
        params += tuple(query)
    # Retain FTS relevance but give some weight to both the opening and
    # closing (often a decision or correction). FTS5's best ranks are negative.
    elif len(query[0]) >= 3:
        order = ("rank * (1 + (instr(lower(substr(body,1,96)), lower(?))>0)"
                 " + (instr(lower(substr(body,-96)), lower(?))>0)), " + order)
        params += (query[0], query[0])
    # Do not materialize every candidate's body in SQLite's sort buffer.
    # Break timestamp ties in original order. Re-importing an old page may
    # change SQLite rowids, never the logical page number and byte offset.
    order += f", f.session DESC, f.host DESC, f.provider DESC, {_PAGE} DESC, pos DESC"
    sql = ("SELECT messages.rowid AS mid, source AS id, pos, role, stamp "
           "FROM messages JOIN files f ON f.id=source "
           f"WHERE {match} AND (?='' OR provider=?) ORDER BY {order}")
    # A live writer can append after sync commits, before the freshness check.
    # Close the read transaction first. Re-discover the same authorized scope
    # at most once, never retry a cached request or return an outdated hit.
    if refresh:
        stats = sync(project, only=provider, documents=documents, peer=peer)
    result, changed, media_hits = _collect(project, sql, params, provider, limit, budget, query, documents, context, peer, offset)
    if refresh and changed:
        stats = sync(project, only=provider, documents=documents, peer=peer)
        result, _, media_hits = _collect(project, sql, params, provider, limit, budget, query, documents, context, peer, offset)
    if refresh and media_hits:
        hit_sha_cache: dict[tuple[str, str, tuple[tuple[str, ...], tuple[str, ...]]], tuple[str, str]] = {}
        max_refills = limit + 3
        for attempt in range(max_refills + 1):
            if not media_hits:
                break
            evicted, stale_keys = _refresh_hit_media(project, media_hits, sha_cache=hit_sha_cache)
            if not evicted:
                break
            stats.pop("bookmarks", None)
            if attempt < max_refills:
                result, _, media_hits = _collect(
                    project, sql, params, provider, limit, budget, query, documents, context, peer, offset
                )
            else:
                kept_hits = []
                need_rebind = [
                    h for h in result["results"]
                    if h.get("bookmark") and h.get("source") in evicted
                    and (h.get("source"), h.get("offset")) not in stale_keys
                ]
                rebound_rows: dict[tuple[str, int], tuple[dict, list[dict]]] = {}
                if need_rebind:
                    with _open(project) as db:
                        has_media_tbl = _has_media_table(db)
                        for h in need_rebind:
                            row = db.execute(
                                "SELECT rowid AS mid, source AS id, pos, role, stamp, body FROM messages WHERE source=? AND pos=?",
                                (h["source"], h["offset"]),
                            ).fetchone()
                            if row is None:
                                continue
                            mitems: list[dict] = []
                            if has_media_tbl:
                                mrow = db.execute("SELECT items FROM media_meta WHERE mid=?", (row["mid"],)).fetchone()
                                if mrow:
                                    try:
                                        mitems = json.loads(mrow[0])
                                    except ValueError:
                                        mitems = []
                            rebound_rows[(h["source"], h["offset"])] = (dict(row), mitems)
                for h in result["results"]:
                    if h.get("bookmark") and (h.get("source"), h.get("offset")) in stale_keys:
                        continue
                    if h.get("bookmark") and h.get("source") in evicted:
                        rebound = rebound_rows.get((h["source"], h["offset"]))
                        if rebound is None:
                            continue
                        nrow, nmitems = rebound
                        digest = hashlib.sha256(nrow["body"].encode()).digest()
                        if "media" in h:
                            mlist = [
                                dict(
                                    index=m["index"],
                                    mime=m["mime"],
                                    media_ref=_media_reference(
                                        project, nrow, digest, m["index"], m["mime"], m["fp"], m.get("content_sha256")
                                    ),
                                )
                                for m in nmitems
                                if isinstance(m, dict) and m.get("fp")
                            ]
                            if mlist:
                                h["media"] = mlist
                            else:
                                h.pop("media", None)
                        if "expand_ref" in h:
                            em = re.fullmatch(r"[a-f0-9]{1,16}\.([pnv])([a-f0-9]{1,6})\.[a-f0-9]{16}", h["expand_ref"])
                            if em:
                                h["expand_ref"] = _reference(project, nrow, digest, int(em[2], 16), em[1])
                            else:
                                h.pop("expand_ref", None)
                    kept_hits.append(h)
                result["results"] = kept_hits
                if not result["results"]:
                    result.pop("next_offset", None)
                    result["empty_reason"] = (
                        "没有更多有效命中" if offset else "匹配记录已过期或归属已变化，请重新核对来源"
                    )
                elif "next_offset" in result:
                    result["next_offset"] = offset + len(result["results"])
                if not documents and project.bookmarks and provider in ("", "antigravity"):
                    with _open(project) as db:
                        count = db.execute(
                            "SELECT coalesce(sum(total),0) FROM files WHERE guard LIKE 'bookmarks-v2:%'"
                        ).fetchone()[0]
                    if count < len(project.bookmarks):
                        result["unindexed_bookmarks"] = len(project.bookmarks) - count
                    else:
                        result.pop("unindexed_bookmarks", None)
                break
    if refresh:
        skipped = {k: stats[k] for k in ("oversize", "malformed", "pending", "filtered") if stats[k]}
        if skipped:
            result["skipped"] = skipped
        if "bookmarks" in stats:
            result.pop("unindexed_bookmarks", None)
            result.update({k: v for k, v in stats.items() if k.endswith("_bookmarks") and v})
    return result


class _Origin(NamedTuple):
    position: int
    compacted: bool
    failed: bool
    excluded: bool = False
    bare_sync: bool = False

    @classmethod
    def for_event(cls, turn, event):
        return cls(
            turn.request.point[1],
            turn.request.compacted,
            event.after_failure,
            bare_sync=bool(turn.bare_sync_substantive),
        )

    def label(self, result):
        if self.compacted:
            result["after_compact"] = True
        if self.failed:
            result["after_child_error"] = True
        if self.excluded:
            result["sync_excluded"] = True
        if self.bare_sync:
            result["bare_sync"] = True


def _desktop_owners(db, project, sid, peer):
    """Map visible positions to their original parent question, once per matched chat."""
    from . import turns
    file = db.execute("SELECT * FROM files WHERE id=?", (sid,)).fetchone()
    try:
        host = file["host"]
        src = peer or current.antigravity_parent(project.homes[host], file["session"], host)
        if (key(src) != sid or str(src.path) != file["path"] or not project.accepts(src)
                or src.step_count is None or not file["guard"]
                or not file["guard"].startswith(step_order.prefix(src.step_count))):
            return {}
        answers = {r[0]: r[1] for r in db.execute("SELECT pos, body FROM messages WHERE source=? AND role='assistant'", (sid,))}
        events, _ = turns.scan(src, project, indexed_answers=answers)
        if not _fresh(file):
            return {}
    except (ValueError, OSError, sqlite3.Error, TypeError, KeyError):
        return {}  # A keyword hit is not proof of adjacency.
    owners = {}
    for turn in turns.group(events, True):
        anchor = turn.questions[0]
        if turn.deliverable and not turn.control:
            for event in turn.questions + turn.answers:
                owners[event.point[1]] = _Origin.for_event(turn, event)
        elif turn.excluded:
            # Keep each excluded message separate. A label is not a new adjacency grant.
            for event in turn.questions + turn.answers:
                pos = event.point[1]
                owners[pos] = _Origin(pos, False, False, True)
        elif anchor.compacted:
            # A checkpoint without a reply still should not use up a neighbor.
            owners[anchor.point[1]] = _Origin(anchor.point[1], True, False)
    return owners


def _codex_turn(db, item):
    """Check a message at its verified index position, including physical page boundaries."""
    page = db.execute("SELECT * FROM files WHERE id=?", (item["id"],)).fetchone()
    if not page or not 0 <= item["pos"] < page["cursor"] or not _fresh(page):
        raise ValueError
    with rollout.open_log(Path(page["path"])) as stream:
        stream.seek(item["pos"])
        line = stream.readline(min(MAX_RECORD, page["cursor"] - item["pos"]))
        if (not line.endswith(b"\n") or _stat(os.fstat(stream.fileno())) !=
                (page["inode"], page["size"], page["mtime"])):
            raise ValueError
    record = json.loads(line)
    payload = record.get("payload") if isinstance(record, dict) else None
    if not isinstance(payload, dict) or payload.get("role") != item["role"]:
        raise ValueError
    meta = payload.get("internal_chat_message_metadata_passthrough")
    turn = meta.get("turn_id") if isinstance(meta, dict) else None
    return turn if isinstance(turn, str) and turn.strip() else None


def _codex_groups(db, runs):
    """Split consecutive questions only in the hit window. Never join by proximity alone."""
    groups = []
    for run in runs:
        if len(run) < 2 or run[1]["role"] != "user":
            groups.append(run)
            continue
        last = None
        for i, item in enumerate(run):
            turn = _codex_turn(db, item)
            separate = turn != last if turn and last else item["role"] == "user"
            if not i or separate:
                groups.append([])
            groups[-1].append(item)
            last = turn
    return groups


def _context(db, project, row, hit, radius, low, high, before, positions, owners=None):
    """Only a revalidated whole session can expose neighbors. Keep the same time filter."""
    paired = radius is None
    radius = radius or 0
    sid = row["id"].partition("#")[0]
    ordered = db.execute(f"""SELECT messages.rowid AS mid, source AS id, pos, role, stamp, {_PAGE} AS page
        FROM messages JOIN files f ON f.id=source
        WHERE (f.id=? OR substr(f.id,1,instr(f.id,'#')-1)=?) AND role IN ('user','assistant')
        ORDER BY page, pos""", (sid, sid))
    # Antigravity can resume a much earlier question. Never let an unattributed
    # answer inherit the nearest prompt. Only indexed, in-scope rows can appear.
    if owners is not None:
        def owner(item):
            origin = owners.get(item["pos"])
            return origin.position if origin else item["pos"]
        origin = owners.get(row["pos"])
        if origin and (row["role"] == "assistant" or origin.excluded):
            origin.label(hit)
        ordered = sorted(ordered, key=owner)
    groups, center = [], None
    for item in ordered:
        if item["id"].partition("#")[0] != sid:
            continue
        # A verified /compact is a location, never the question that the
        # continuation answered. It can still be found as a direct text hit.
        if (owners and item["role"] == "user"
                and (origin := owners.get(item["pos"])) and origin.compacted):
            continue
        if before is not None and (item["page"], item["pos"]) >= before:
            if owners is None:
                break
            continue
        # Keep only the neighboring runs. A run may have multiple user
        # messages before an answer. Verify their turn IDs after selection.
        if not groups:
            separate = True
        elif owners is None:
            separate = item["role"] == "user" and groups[-1][-1]["role"] != "user"
        else:
            separate = owner(item) != owner(groups[-1][0])
        if separate:
            if center is not None and len(groups) > center + radius:
                break
            if center is None and len(groups) > radius:
                groups.pop(0)
            groups.append([])
        if item["mid"] == row["mid"]:
            center = len(groups) - 1
        groups[-1].append(item)
    if center is None:
        return
    if owners is None:
        try:
            groups = _codex_groups(db, groups)
        except (ValueError, OSError, RecursionError):
            return
        center = next(i for i, group in enumerate(groups) if any(v["mid"] == row["mid"] for v in group))
    neighbors = []
    for i in range(max(0, center - radius), min(len(groups), center + radius + 1)):
        within = [v for v in groups[i] if v["stamp"] >= low and (not high or v["stamp"] and v["stamp"] < high)]
        excluded = owners is None and any(
            excludes_turn(db.execute("SELECT substr(body,1,48) FROM messages WHERE rowid=?", (v["mid"],)).fetchone()[0])
            for v in within if v["role"] == "user")
        if excluded and i == center:
            hit["sync_excluded"] = True
        items = [v for v in within if v["mid"] != row["mid"]]
        if paired:
            items = [v for v in items if v["role"] != row["role"]]
            if len(items) > 2:
                hit["context_truncated"] = True
                items = [items[0], items[-1]]
        for item in items:
            if paired and item["mid"] in positions:
                hit.setdefault("paired_with", []).append(positions[item["mid"]])
                continue
            stamp = item["stamp"]
            if len(neighbors) >= 16:
                hit["context_truncated"] = True
                break
            body = db.execute("SELECT body FROM messages WHERE rowid=?", (item["mid"],)).fetchone()[0]
            if not body or visible_text(body) != body:
                continue
            text = body.encode()[:256].decode(errors="ignore")
            part = dict(relative_turn=i-center, role=item["role"], at=stamp, excerpt=text)
            if excluded:
                part["sync_excluded"] = True
            if owners and (origin := owners.get(item["pos"])):
                origin.label(part)
            if len(text) < len(body):
                part["expand_ref"] = _reference(project, item, hashlib.sha256(body.encode()).digest(), len(text))
            neighbors.append(part)
    if neighbors or not paired:
        hit["context"] = neighbors


def _collect(project, sql, params, provider, limit, budget, query, documents, context, peer, offset):
    skip, more = offset, False
    find = matcher(query)
    results, fresh, seen, related, media_hits, files_cache = [], {}, set(), [], [], {}
    with _open(project) as db:
        # AG can move a conversation between projects without rewriting its log.
        # Revalidate workspace-based matches even on a cached search.
        by_host = {}
        has_media = _has_media_table(db)
        for row in db.execute(sql, params):
            part = row['id']
            sid = part.partition("#")[0]
            if sid not in fresh:
                fresh[sid] = _current(db, project, part, by_host)
            if not fresh[sid]:
                continue
            body = db.execute("SELECT body FROM messages WHERE rowid=?", (row["mid"],)).fetchone()[0]
            if visible_text(body) != body:
                continue
            # A page and byte offset identify a native message. Identical
            # questions in later turns can have completely different replies.
            identity = (part, row["pos"])
            if identity in seen:
                continue
            seen.add(identity)
            # SQL OFFSET would count stale, unauthorized and duplicate rows.
            if skip:
                skip -= 1
                continue
            if len(results) == limit:
                more = True
                break
            hit = _hit(row, "")
            digest = hashlib.sha256(body.encode()).digest()
            term = find(body)
            start, excerpt = (term.excerpt(body, budget // limit, hit) if term
                              else _snippet(body, query[0], budget // limit))
            hit["excerpt"] = excerpt
            if row["role"] == "user" and excludes_turn(body):
                hit["sync_excluded"] = True
            elif has_media and row["role"] == "user":
                mrow = db.execute("SELECT items FROM media_meta WHERE mid=?", (row["mid"],)).fetchone()
                if mrow:
                    try:
                        mitems = json.loads(mrow[0])
                    except ValueError:
                        mitems = []
                    if mitems:
                        if media_hits_items := [
                            dict(index=m["index"], mime=m["mime"],
                                 media_ref=_media_reference(project, row, digest, m["index"], m["mime"], m["fp"], m.get("content_sha256")))
                            for m in mitems
                            if m.get("fp")
                        ]:
                            hit["media"] = media_hits_items
                            if part not in files_cache:
                                frow = db.execute("SELECT * FROM files WHERE id=?", (part,)).fetchone()
                                files_cache[part] = dict(frow) if frow is not None else None
                            if files_cache[part] is not None:
                                media_hits.append({
                                    "hit": hit,
                                    "row": dict(row),
                                    "digest": digest,
                                    "sid": sid,
                                    "limited": project.limited(sid),
                                    "mitems": mitems,
                                    "file": files_cache[part],
                                })
            if ((context[0] or peer and context[0] is None)
                    and not project.limited(sid) and row["role"] != "document"):
                related.append((row, hit))
            if project.limited(sid):
                hit["bookmark"] = True
            if row["role"] == "document":
                from .documents import item
                doc = next(d for d in project.docs if key(d) == sid)
                info = item(project, doc.provider, doc.host, doc.path)
                hit["document_ref"] = info["ref"]
                hit["document_kind"] = info["kind"]
                hit["revision"] = digest.hex()[:16]
            if len(excerpt) < len(body):
                hit["expand_ref"] = (_reference(project, row, digest, max(0, start - 90))
                                     if start else _reference(project, row, digest, len(excerpt), "v"))
            results.append(hit)
        positions = {row["mid"]: i for i, (row, _) in enumerate(related, 1)}
        owners = {}
        for row, hit in related:
            sid = row["id"].partition("#")[0]
            if sid.startswith("antigravity@") and sid not in owners:
                owners[sid] = _desktop_owners(db, project, sid, peer)
            _context(db, project, row, hit, *context, positions, owners.get(sid))
        response = {"kind": "[AI-BRIDGE-RECALL]", "results": results,
                    "stale_matches": sum(value is False for value in fresh.values())}
        if more:
            response["next_offset"] = offset + len(results)
        if offset and not results:
            response["empty_reason"] = "没有更多有效命中"
        if peer:
            response["scope"] = "peer"
            if context[3] is not None:
                response["before_backfill"] = True
            return response, not all(fresh.values()), media_hits
        if (not documents and project.bookmarks
                and provider in ("", "antigravity")):
            count = db.execute("SELECT coalesce(sum(total),0) FROM files WHERE guard LIKE 'bookmarks-v2:%'").fetchone()[0]
            if count < len(project.bookmarks):
                response["unindexed_bookmarks"] = len(project.bookmarks) - count
        if not documents:
            _, conflicts, rollbacks, uncertain = _totals(db)
        if not documents and provider in ("", "codex"):
            if conflicts:
                response["workspace_conflicts"] = conflicts
                response["notice"] = "部分 Codex 会话的轮次目录与授权范围不符，已整条跳过。"
            if rollbacks:
                response["legacy_rollbacks"] = rollbacks
                response["notice"] = response.get("notice", "") + "检测到旧版撤回标记，已排除无法确定边界的历史。"
        if not documents and provider in ("", "antigravity"):
            if uncertain:
                response["unverified_steps"] = uncertain
                response["notice"] = response.get("notice", "") + "部分 Antigravity 步骤顺序无法核验，已跳过。"
        if not results and not offset:
            available = db.execute(
                "SELECT 1 FROM files WHERE inode IS NOT NULL AND (?='' OR provider=?) "
                "AND (?=0 OR path LIKE '%.md') LIMIT 1",
                (provider, provider, int(documents))).fetchone()
            if response["stale_matches"]:
                response["empty_reason"] = "匹配记录已过期或归属已变化，请重新核对来源"
            elif response.get("notice"):
                response["empty_reason"] = "其余可用范围内未命中"
            elif not available:
                response["empty_reason"] = "当前项目索引中没有该范围的可用来源"
            else:
                response["empty_reason"] = "已找到来源，已索引的正文未命中关键词"
        # Retry a changed assignment too, without disclosing the number of
        # matching records that are no longer in scope.
        return response, not all(fresh.values()), media_hits


def _current(db, project, part, by_host):
    """Only count stale files (False), never out-of-scope keyword matches (None)."""
    try:
        return _check_current(db, project, part, by_host)
    except IncompatibleLayout:
        return None


def _check_current(db, project, part, by_host):
    sid, _, segment = part.partition("#")
    if sid in project.excluded:
        return None
    file = db.execute("SELECT * FROM files WHERE id=?", (part,)).fetchone()
    if not file:
        return False
    if file["path"].endswith(".md"):
        from .documents import permitted
        src = next((doc for doc in project.docs if key(doc) == sid), None)
        if (not src or str(src.path) != file["path"]
                or not permitted(project, src, by_host.setdefault("documents", {}))):
            return None
        return _fresh(file)
    if project.limited(sid):
        if sid not in project.bookmarked:
            return None
        from .bookmarks import resolve
        if "bookmarks" not in by_host:
            by_host["bookmarks"] = resolve(project)
        active = by_host["bookmarks"].get(sid)
        if not active or str(active.source.path) != file["path"]:
            return None
        return True if file["guard"].partition(":mwatch:")[0] == active.guard and _fresh(file) else None
    host = file["host"]
    if file["provider"] == "codex":
        # A second rollout can invalidate an ID without touching the indexed
        # file. Reconcile all headers once per host, never once per result.
        cache_key = ("codex", host)
        if cache_key not in by_host:
            sources = codex.discover(project.homes[host], host, accept=project.accepts)
            by_host[cache_key] = {key(s): s for s in sources}
        active = by_host[cache_key].get(sid)
        if not active:
            # Keep the missing-file diagnostic for an unpinned local rollout.
            # A conflicting ID or a transfer of ownership must reveal no hits.
            if (not segment and not project.foreign_roots and sid not in project.selected
                    and not os.path.lexists(file["path"])):
                return False
            return None
        if not project.accepts(active) or bool(segment) != bool(active.pages):
            return None
        if segment:
            return _pages_fresh(db, file, active, project)
        if any(not project.permits_context(active.workspace, cwd) for cwd in _workspaces(file["guard"])):
            return None
        return str(active.path) == file["path"] and _fresh(file)
    if sid in project.selected and not project.checks_ag_summary(host):
        # A full transcript can supersede a still-existing short one.
        src = antigravity.selected(project.homes[host], host, file["session"])
        if src is None or str(src.path) != file["path"]:
            return False
        # Only explicitly offline, ID-only profiles lack a summary boundary.
        if not project.roots:
            if not file["guard"].startswith(step_order.prefix(None)):
                return None
            return _fresh(file)
    if host not in by_host:
        by_host[host] = {key(s): s for s in project.ag_sources(host)}
    if sid not in by_host[host]:
        return None
    source = by_host[host][sid]
    if (not file["guard"] or not file["guard"].startswith(step_order.prefix(source.step_count))):
        return None
    return str(source.path) == file["path"] and _fresh(file)


def _hit(row, excerpt):
    sid, _, segment = row["id"].partition("#")
    hit = {"source": sid, "offset": row["pos"], "role": row["role"],
           "at": row["stamp"], "excerpt": excerpt}
    if segment:
        hit["page"] = int(segment.split(".")[0])
    return hit


def _media_reference(project, row, digest, index: int, mime: str, fp: str, content_sha256: str | None = None) -> str:
    if not isinstance(fp, str) or not fp:
        raise ValueError(_STALE)
    sid = row["id"].partition("#")[0]
    policy = project.index_policy if project.limited(sid) else project.route_policy
    fields = ("media", policy, row["id"], row["pos"], row["role"], row["stamp"], index, mime, fp, content_sha256 or "")
    tag = hashlib.sha256(json.dumps(fields).encode() + digest).hexdigest()[:24]
    return f"xm{row['mid']:x}.{index}.{tag}"


def expand_media(project: Project, ref: str, *, refresh=False) -> dict:
    """Resolve one indexed image attachment reference after full authorization & freshness checks."""
    match = re.fullmatch(r"xm([a-f0-9]{1,16})\.([0-9]{1,3})\.([a-f0-9]{24})", ref)
    if not match or not 0 < int(match[1], 16) < 2**63:
        raise ValueError("无效的图片引用")
    mid, index = int(match[1], 16), int(match[2])
    if index <= 0:
        raise ValueError("无效的图片引用")
    for write in (False, True):
        with _open(project, write=write) as db:
            row = db.execute(
                "SELECT rowid AS mid, source AS id, pos, role, stamp, body FROM messages WHERE rowid=?",
                (mid,),
            ).fetchone()
            if row is None or row["role"] != "user" or visible_text(row["body"]) != row["body"] or excludes_turn(row["body"]):
                raise ValueError(_STALE)
            digest = hashlib.sha256(row["body"].encode()).digest()
            if not _has_media_table(db):
                raise ValueError(_STALE)
            mrow = db.execute("SELECT items FROM media_meta WHERE mid=?", (mid,)).fetchone()
            if not mrow:
                raise ValueError(_STALE)
            mitems = json.loads(mrow[0])
            target_meta = next((m for m in mitems if m.get("index") == index), None)
            fp = target_meta.get("fp") if isinstance(target_meta, dict) else None
            csha = target_meta.get("content_sha256") if isinstance(target_meta, dict) else None
            if not target_meta or not fp or _media_reference(project, row, digest, index, target_meta["mime"], fp, csha) != ref:
                raise ValueError(_STALE)
            routes = {}
            if _current(db, project, row["id"], routes):
                file = db.execute("SELECT * FROM files WHERE id=?", (row["id"],)).fetchone()
                break
            if not refresh or not (growth := _growth(db, project, row, routes)):
                raise ValueError(_STALE)
            if not write:
                continue
            source, old = growth
            stats = _counters()
            try:
                _import_thread(db, project, source, old, stats)
            except _LogGrew:
                raise ValueError(_STALE) from None
            if any(stats[k] for k in ("replaced", "desktop_rewinds", "pending", "malformed", "oversize")):
                raise ValueError(_STALE)
            if not _current(db, project, row["id"], {}):
                raise ValueError(_STALE)
            file = db.execute("SELECT * FROM files WHERE id=?", (row["id"],)).fetchone()
            break
    sid = row["id"].partition("#")[0]
    limited = project.limited(sid)
    bound = file["size"] if file and limited and file["guard"].startswith("bookmarks-v2:") else (file["cursor"] if file else 0)
    if not file or not _fresh(file) or not (0 <= row["pos"] < bound):
        raise ValueError(_STALE)
    with rollout.open_log(Path(file["path"])) as stream:
        stream.seek(row["pos"])
        line = stream.readline(min(MAX_RECORD, bound - row["pos"]) + 1)
        if (not line.endswith(b"\n") or len(line) > MAX_RECORD
                or _stat(os.fstat(stream.fileno())) != (file["inode"], file["size"], file["mtime"])):
            raise ValueError(_STALE)
    record = json.loads(line)
    parsed_msg = READERS[file["provider"]].parse(record)
    if parsed_msg is None or parsed_msg.role != "user" or visible_text(parsed_msg.body) != row["body"]:
        raise ValueError(_STALE)
    extractor = codex.extract_media if file["provider"] == "codex" else antigravity.extract_media
    attachments = extractor(record)
    if not (1 <= index <= len(attachments)):
        raise ValueError(_STALE)
    if media_mod.attachment_fingerprint(attachments[index - 1]) != fp:
        raise ValueError(_STALE)
    roots = media_mod.allowed_roots(
        project.homes[file["host"]],
        file["provider"],
        file["session"],
        project.roots,
        foreign_roots=project.foreign_roots,
    )
    resolved = media_mod.resolve_attachment(
        attachments[index - 1],
        roots=roots,
        cache_dir=project.directory.parent / "media_cache",
    )
    if resolved.get("status") == "ok":
        if csha and resolved.get("sha256") != csha:
            raise ValueError("图片文件内容已变化，请重新检索")
        if attachments[index - 1].get("kind") == "file" and not csha:
            raise ValueError("图片文件内容已变化，请重新检索")
    result = dict(source=sid, at=row["stamp"], index=index, **resolved)
    if limited:
        result["bookmark"] = True
    return {"kind": "[AI-BRIDGE-RECALL]", "result": result}


def _reference(project, row, digest, point, direction="n"):
    # A consistency check, not a credential. Reused SQLite row IDs must never
    # cause an old reference to reveal a different result after a sync.
    position = f'{row["mid"]:x}.{direction}{point:x}'
    sid = row["id"].partition("#")[0]
    policy = project.index_policy if project.limited(sid) else project.route_policy
    fields = (policy, row["id"], row["pos"], row["role"], row["stamp"], position)
    tag = hashlib.sha256(json.dumps(fields).encode() + digest).hexdigest()[:16]
    return f"{position}.{tag}"


_STALE = "片段已过期或不属于当前项目，请重新检索"


def _referenced(db, project, ref, mid, point, direction):
    row = db.execute("""SELECT rowid AS mid, source AS id, pos, role, stamp, body
                        FROM messages WHERE rowid=?""", (mid,)).fetchone()
    if row is None or visible_text(row["body"]) != row["body"]:
        raise ValueError(_STALE)
    digest = hashlib.sha256(row["body"].encode()).digest()
    if ref != _reference(project, row, digest, point, direction):
        raise ValueError(_STALE)
    return row, digest


def _growth(db, project, row, by_host):
    """Accept only the same authorized thread with an unchanged chain and a grown tip."""
    sid = row["id"].partition("#")[0]
    if row["role"] == "document" or sid in project.excluded or project.limited(sid):
        return None
    file = db.execute("SELECT * FROM files WHERE id=?", (row["id"],)).fetchone()
    if not file:
        return None
    provider, host = file["provider"], file["host"]
    # Use the routes already checked in _current. Only offline, ID-only
    # Antigravity archives never populate the request's ownership map.
    if provider == "codex":
        source = by_host.get(("codex", host), {}).get(sid)
    elif sid in project.selected and not project.roots and not project.checks_ag_summary(host):
        source = antigravity.selected(project.homes[host], host, file["session"])
    else:
        source = by_host.get(host, {}).get(sid)
    if not source or key(source) != sid or not project.accepts(source):
        return None
    old = {r["id"]: r for r in db.execute(
        "SELECT * FROM files WHERE provider=? AND host=? AND session=?",
        (provider, host, file["session"]))}
    expected = {part: str(page.path if page else source.path) for part, page in _parts(source)}
    if {part: r["path"] for part, r in old.items()} != expected:
        return None
    tip = old[next(reversed(expected))]
    if tip["cursor"] != tip["size"] or any(not _fresh(r) for r in old.values() if r is not tip):
        return None
    if provider == "antigravity":
        if not _continuation(tip["guard"], source.step_count, tip["cursor"])[0]:
            return None
        if source.step_count is not None and int(tip["guard"].split(":")[1]) > source.step_count:
            return None
    try:
        st = source.path.lstat()
        if (st.st_nlink != 1 or st.st_size <= tip["size"] or source.path.resolve() != source.path
                or _stat(st)[0].rpartition(":")[0] != tip["inode"].rpartition(":")[0]):
            return None
    except (OSError, RuntimeError):
        return None
    return source, old


def expand(project: Project, ref: str, *, refresh=False, budget=None, tail=False) -> dict:
    """Expand one verified window. A CLI lookup may recheck one growing thread once."""
    match = re.fullmatch(r"([a-f0-9]{1,16})\.([pnv])([a-f0-9]{1,6})\.[a-f0-9]{16}", ref)
    if not match or not 0 < int(match[1], 16) < 2**63:
        raise ValueError("无效的片段引用")
    mid, direction, point = int(match[1], 16), match[2], int(match[3], 16)
    # Never take a writer lock for a fresh hit, a cached request or an
    # invalid reference. Revalidate after acquiring it and before committing.
    for write in (False, True):
        with _open(project, write=write) as db:
            row, digest = _referenced(db, project, ref, mid, point, direction)
            routes = {}
            if _current(db, project, row["id"], routes):
                break
            if not refresh or not (growth := _growth(db, project, row, routes)):
                raise ValueError(_STALE)
            if not write:
                continue
            source, old = growth
            stats = _counters()
            try:
                _import_thread(db, project, source, old, stats)
            except _LogGrew:
                raise ValueError(_STALE) from None
            if any(stats[k] for k in ("replaced", "desktop_rewinds", "pending", "malformed", "oversize")):
                raise ValueError(_STALE)
            row, digest = _referenced(db, project, ref, mid, point, direction)
            if not _current(db, project, row["id"], {}):
                raise ValueError(_STALE)
    body = row["body"]
    if direction == "v" and budget is None and not tail:
        point = 0
    budget = budget or 1200
    if tail or direction == "p":
        end = len(body) if tail else point
        floor = point if tail and direction != "p" else 0
        excerpt = body[max(floor, end - budget):end].encode()[-budget:].decode(errors="ignore")
        start = end - len(excerpt)
    else:
        start = point
        excerpt = body[start:start + budget].encode()[:budget].decode(errors="ignore")
        end = start + len(excerpt)
    hit = _hit(row, excerpt)
    if tail:
        hit.update(tail=True, skipped_chars=start-floor)
    if project.limited(hit["source"]):
        hit["bookmark"] = True
    if start:
        hit["previous_ref"] = _reference(project, row, digest, start, "p")
    if end < len(body):
        hit["next_ref"] = _reference(project, row, digest, end)
    return {"kind": "[AI-BRIDGE-RECALL]", "result": hit}
