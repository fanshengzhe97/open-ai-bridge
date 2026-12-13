"""Single-writer, rebuildable FTS index. No model calls, polling or raw log imports."""
import hashlib
import json
import os
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter_ns

from .adapters import antigravity, codex, pages, step_order
from .adapters.snapshot import IncompatibleLayout
from .model import Message
from .privacy import safe_text, visible_text
from .scope import Project, READERS, canonical, key
from .store import database, initialized

VERSION = 3
INDEX_FORMAT = "visible-v1:"
# A non-digest marker represents an entire withheld thread. A legacy
# single-file log can instead keep its digest with a trimmed-history prefix.
_CONFLICT = "workspace-conflict"
_ROLLBACK = "legacy-rollback"
_TRIMMED = _ROLLBACK + ":"
_UNVERIFIED_STEPS = "unverified-steps:"
MAX_RECORD = 8 * 1024 * 1024
MAX_BODY = 256 * 1024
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
            base = INDEX_FORMAT + project.policy
            if re.fullmatch(re.escape(base) + r"(?::bookmarks:[0-9a-f]{64})?", rows[0][0]):
                prior = [r[0] for r in db.execute("SELECT id FROM files WHERE guard GLOB 'bookmarks-v1:*'")]
                _remove(db, list(set(prior) | project.bookmarked))
                db.execute("UPDATE meta SET policy=?", (policy,))
                yield db
                return
            # A permission change invalidates even previously indexed rows.
            db.execute("DELETE FROM messages")
            db.execute("DELETE FROM files")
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


def _remove(db, ids):
    # FTS5 cannot seek by the UNINDEXED source column. Batch revocations
    # so that each dropped file does not cause a separate full index scan.
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        placeholders = ",".join("?" for _ in chunk)
        db.execute(f"DELETE FROM messages WHERE source IN ({placeholders})", chunk)
        db.execute(f"DELETE FROM files WHERE id IN ({placeholders})", chunk)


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
    if len(msg.body) > MAX_BODY or len(msg.body.encode(errors="replace")) > MAX_BODY:
        stats["oversize"] += 1
        return
    body = visible_text(msg.body)
    if not body:
        stats["filtered"] += 1
        return
    stamp = _stamp(msg)
    db.execute("INSERT INTO messages VALUES (?,?,?,?,?)",
                     (body, sid, pos, msg.role, stamp))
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
    base, marker, tail = guard.partition(":held:")
    resume = step_order.resumable(base, limit)
    if not marker:
        return resume, None
    held = re.fullmatch(r"([0-9]{1,19}):([0-9]{1,19})", tail)
    if (not resume or limit is None or not held or int(held[1]) >= cursor
            or not int(base.split(":")[1]) <= int(held[2]) < 2**63):
        return None, None
    return resume, (int(held[1]), held[2])


def _import(db, src, old, stats, *, part=None, page=None, roots=frozenset(), resolve_steps=False):
    sid, path = part or key(src), page.path if page else src.path
    if path.resolve() != path or not path.is_file():
        raise ValueError("源路径不存在或含符号链接")
    with path.open("rb") as fd:
        stat = os.fstat(fd.fileno())
        if stat.st_nlink != 1:
            raise ValueError("会话日志和记忆文档不能是硬链接")
        inode, size, mtime = _stat(stat)
        clipped = page is not None and page.end is not None
        end = page.end if clipped else size
        if end > size:
            raise ValueError("分页日志被截断，无法核实历史范围")
        same = (old and old["path"] == str(path)
                and old["inode"].rpartition(":")[0] == inode.rpartition(":")[0])
        desktop = src.provider == "antigravity" and path.suffix == ".jsonl"
        unchanged = same and old["inode"] == inode and old["size"] == size and old["mtime"] == mtime
        if unchanged and (not desktop or old["guard"].startswith(step_order.prefix(src.step_count))):
            stats["unchanged"] += 1
            return
        if (same and clipped and old["cursor"] == end and _matches(fd, end, old["guard"], stats)
                and _stat(path.stat()) == (inode, size, mtime)):
            # The writer touched only a discarded suffix. Keep row IDs and
            # expansion references for the already verified prefix.
            db.execute("UPDATE files SET inode=?,size=?,mtime=? WHERE id=?", (inode, size, mtime, sid))
            stats["unchanged"] += 1
            return
        is_doc = path.suffix == ".md"
        digest = hashlib.sha256()
        previous = old["guard"] if same else ""
        continuation, held = (None, None)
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
            db.execute("UPDATE files SET guard=? WHERE id=?", (guard, sid))
            stats["unchanged"] += 1
            stats["summary_reused"] += 1
            return
        append = stable or (same and not clipped and not is_doc and size > old["size"]
                            and (not desktop or continuation)
                            and _matches(fd, old["cursor"], expected, stats, digest=digest))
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
            # A valid prefix already contains its checked header. Recheck any
            # headers encountered while streaming new bytes, without a second read.
            need_header = src.provider == "codex" and part is not None and not cursor
            trimmed = append and previous.startswith(_TRIMMED)
            wait_for_user = trimmed and not old["total"]
            order = step_order.Order(src.step_count, last)
            active = None
            if resolve_steps:
                try:
                    active = step_order.active_offsets(_lines(fd, 0, end, _counters(), on_chunk=count_chunk))
                except step_order.Uncertain:
                    raise _WithholdThread(_UNVERIFIED_STEPS + step_order.prefix(src.step_count),
                                          (inode, size, mtime)) from None
            lines = 0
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
                            if not cwd or (cwd != canonical(src.workspace) and cwd not in roots):
                                raise _WithholdThread(_CONFLICT, (inode, size, mtime))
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
                    msg = parse(record)
                    if wait_for_user and (not msg or msg.role != "user"):
                        continue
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
            if trimmed:
                guard = _TRIMMED + guard
        after = _stat(path.stat())
        if after != (inode, size, mtime):
            if (not is_doc and not clipped and after[1] > size
                    and after[0].rpartition(":")[0] == inode.rpartition(":")[0]):
                raise _LogGrew
            raise ValueError("同步时源文件发生变化，已回退本次索引更新，请重试")
        total = (old["total"] if append else 0) + stats["added"] - added_before
        db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   (sid, src.provider, src.host, src.session, str(path),
                    inode, size, mtime, cursor, guard, total))


def _import_thread(db, project, src, old, stats):
    """A turn can be written after the prompt, or span several physical pages."""
    parts = dict(_parts(src))
    withheld = (_CONFLICT, _ROLLBACK, _UNVERIFIED_STEPS + step_order.prefix(src.step_count))
    for sid, page in parts.items():
        prior = old.get(sid)
        if (prior and prior["guard"] in withheld
                and prior["path"] == str(page.path if page else src.path) and _fresh(prior)):
            return
    before = stats.copy()
    for sid, page in parts.items():
        prior = old.get(sid)
        try:
            try:
                _import(db, src, prior, stats, part=sid, page=page, roots=project.roots)
            except step_order.Rewind:
                # The rewind may cut into an already indexed prefix. Remove
                # tentative rows too, then resolve the complete active branch.
                _remove(db, [sid])
                _reset_counts(stats, before)
                stats["desktop_rewinds"] += 1
                try:
                    _import(db, src, None, stats, part=sid, resolve_steps=True)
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
    row = db.execute("SELECT sum(total), sum(guard=?), sum(guard GLOB ?), sum(guard GLOB ?) FROM files",
                     (_CONFLICT, _ROLLBACK + "*", _UNVERIFIED_STEPS + "*")).fetchone()
    return tuple(value or 0 for value in row)


def sync(project: Project, rebuild=False, *, only="", documents=False) -> dict:
    if ((only and only not in READERS) or (rebuild and (only or documents))):
        raise ValueError("不支持指定来源的全库重建")
    stats = _counters()
    for attempt in range(2):
        try:
            return _sync_once(project, rebuild, only, documents, stats=stats)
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


def _sync_once(project, rebuild, only, documents=False, *, stats):
    with _open(project, True) as db:
        marked = project.bookmarked
        old = {r["id"]: r for r in db.execute("SELECT * FROM files")
               if (not only or r["provider"] == only) and (not documents or r["path"].endswith(".md"))}
        selected = {}
        sources = project.documents(only) if documents else project.sources(only)
        for src in sources:
            sid = key(src)
            if src.path.suffix == ".md" and not src.path.exists():
                continue
            if sid in selected:
                raise ValueError("存在重复来源，请核对项目配置")
            selected[sid] = src
        pins = {}
        include_pins = marked and not documents and only in ("", "antigravity")
        if include_pins:
            from . import bookmarks
            pins = bookmarks.resolve(project)
            if selected.keys() & pins.keys():
                raise ValueError("书签与会话授权重复")
            selected.update({sid: bound.source for sid, bound in pins.items()})
        requested = {v for v in project.selected if not only or v.startswith(only + "@")}
        absent = requested - selected.keys()
        if absent and not documents:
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
            stats["inactive_bookmarks"] = len(project.bookmarks) - stats["bookmarks"]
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


def search(project: Project, query: str, provider="", limit=3, budget=900, *, refresh=False,
           documents=False) -> dict:
    """Literal matching, not user-supplied SQL or FTS syntax. Short CJK uses instr."""
    query = query.strip()
    if not query or len(query.encode()) > 128 or not 1 <= limit <= 3:
        raise ValueError("查询须为 1–128 字节，结果数量须为 1–3")
    if provider and provider not in READERS:
        raise ValueError("来源不合法")
    if not 480 <= budget <= 1200:
        raise ValueError("片段总预算须在 480 至 1200 字节之间")
    if safe_text(query) != query:
        raise ValueError("请勿使用敏感信息查询")
    if documents and not any(not provider or s.provider == provider for s in project.docs):
        return {"kind": "[AI-BRIDGE-RECALL]", "results": [], "stale_matches": 0,
                "empty_reason": "该范围未关联记忆文档，可用 project documents 预览候选"}
    if len(query) >= 3:
        match = "messages MATCH ?"
        value = '"' + query.replace('"', '""') + '"'
        order = "rank, stamp DESC"
    else:
        match, value = "instr(lower(body), lower(?))", query
        order = "stamp DESC"
    if documents:
        match += " AND role='document'"
    return _results(project, match, (value,), order, provider, limit, budget, query,
                    documents=documents, refresh=refresh)


def _pages_fresh(db, file, active):
    """Compare the entire resolved chain, including every path and cutoff."""
    parts = list(db.execute("SELECT * FROM files WHERE provider='codex' AND host=? AND session=?",
                            (file["host"], file["session"])))
    expected = {part: str(page.path) for part, page in _parts(active)}
    if expected != {r["id"]: r["path"] for r in parts}:
        return None
    return all(_fresh(r) for r in parts)


def _results(project, match, params, order, provider, limit, budget, query, documents=False, refresh=False):
    # Do not materialize every candidate's body in SQLite's sort buffer.
    # Break timestamp ties in original order. Re-importing an old page may
    # change SQLite rowids, never the logical page number and byte offset.
    order += (", f.session DESC, f.host DESC, f.provider DESC, "
              "CAST(substr(f.id, instr(f.id, '#')+1) AS INTEGER) DESC, pos DESC")
    sql = ("SELECT messages.rowid AS mid, source AS id, pos, role, stamp "
           "FROM messages JOIN files f ON f.id=source "
           f"WHERE {match} AND (?='' OR provider=?) ORDER BY {order}")
    # A live writer can append after sync commits, before the freshness check.
    # Close the read transaction first. Re-discover the same authorized scope
    # at most once, never retry a cached request or return an outdated hit.
    if refresh:
        stats = sync(project, only=provider, documents=documents)
    result, changed = _collect(project, sql, params, provider, limit, budget, query, documents)
    if refresh and changed:
        stats = sync(project, only=provider, documents=documents)
        result, _ = _collect(project, sql, params, provider, limit, budget, query, documents)
    if refresh:
        skipped = {k: stats[k] for k in ("oversize", "malformed", "pending", "filtered") if stats[k]}
        if skipped:
            result["skipped"] = skipped
    return result


def _collect(project, sql, params, provider, limit, budget, query, documents):
    results, fresh, seen = [], {}, set()
    with _open(project) as db:
        # AG can move a conversation between projects without rewriting its log.
        # Revalidate workspace-based matches even on a cached search.
        by_host = {}
        for row in db.execute(sql, (*params, provider, provider)):
            part = row['id']
            sid = part.partition("#")[0]
            if sid not in fresh:
                fresh[sid] = _current(db, project, part, by_host)
            if not fresh[sid]:
                continue
            body = db.execute("SELECT body FROM messages WHERE rowid=?", (row["mid"],)).fetchone()[0]
            if visible_text(body) != body:
                continue
            digest = hashlib.sha256(body.encode()).digest()
            identity = (sid, row["role"], digest)
            if identity in seen and not project.limited(sid):
                continue
            seen.add(identity)
            start, excerpt = _snippet(body, query, budget // limit)
            hit = _hit(row, excerpt)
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
                hit["expand_ref"] = _reference(project, row, digest, max(0, start - 90))
            results.append(hit)
            if len(results) == limit:
                break
        response = {"kind": "[AI-BRIDGE-RECALL]", "results": results,
                    "stale_matches": sum(value is False for value in fresh.values())}
        if (not documents and project.bookmarks
                and provider in ("", "antigravity")):
            count = db.execute("SELECT coalesce(sum(total),0) FROM files WHERE guard LIKE 'bookmarks-v1:%'").fetchone()[0]
            if count < len(project.bookmarks):
                response["inactive_bookmarks"] = len(project.bookmarks) - count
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
        if not results:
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
        return response, not all(fresh.values())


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
        return True if active.guard == file["guard"] and _fresh(file) else None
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
            return _pages_fresh(db, file, active)
        return str(active.path) == file["path"] and _fresh(file)
    if sid in project.selected and not project.checks_ag_summary(host):
        # A full transcript can supersede a still-existing short one.
        src = antigravity.selected(project.homes[host], host, file["session"])
        if src is None or str(src.path) != file["path"]:
            return False
        # Only explicitly offline, ID-only profiles lack a summary boundary.
        if not project.roots:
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


def _reference(project, row, digest, point, direction="n"):
    # A consistency check, not a credential. Reused SQLite row IDs must never
    # cause an old reference to reveal a different result after a sync.
    position = f'{row["mid"]:x}.{direction}{point:x}'
    sid = row["id"].partition("#")[0]
    policy = project.index_policy if project.limited(sid) else project.policy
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


def expand(project: Project, ref: str, *, refresh=False) -> dict:
    """Expand one verified window. A CLI lookup may recheck one growing thread once."""
    match = re.fullmatch(r"([a-f0-9]{1,16})\.([pn])([a-f0-9]{1,6})\.[a-f0-9]{16}", ref)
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
    budget = 1200
    if direction == "p":
        end = point
        excerpt = body[max(0, end - budget):end].encode()[-budget:].decode(errors="ignore")
        start = end - len(excerpt)
    else:
        start = point
        excerpt = body[start:start + budget].encode()[:budget].decode(errors="ignore")
        end = start + len(excerpt)
    hit = _hit(row, excerpt)
    if project.limited(hit["source"]):
        hit["bookmark"] = True
    if start:
        hit["previous_ref"] = _reference(project, row, digest, start, "p")
    if end < len(body):
        hit["next_ref"] = _reference(project, row, digest, end)
    return {"kind": "[AI-BRIDGE-RECALL]", "result": hit}
