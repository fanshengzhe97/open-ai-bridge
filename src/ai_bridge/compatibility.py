"""Check actual local storage contracts, without invoking either client."""
from contextlib import closing
import hashlib
import json
import sqlite3

from . import index
from .adapters import antigravity, answer_shape, pages
from .adapters.snapshot import IncompatibleLayout, check_metadata, metadata_copy
from .scope import READERS, key


# Verified layouts (SQLite user_version and sorted column name/type pairs).
# A new fingerprint prompts review, not an automatic permission change.
_LAYOUT = {
    "codex": (".codex/state_5.sqlite", "threads", 0, "6d1e4741ced72267",
              {"id", "thread_source", "agent_path", "history_mode", "rollout_path",
               "cwd", *pages.OWNER}),
    "antigravity": (".gemini/antigravity/conversation_summaries.db", "conversation_summaries",
                    3, "35d30eca26ddf353",
                    {"conversation_id", "parent_conversation_id", "workspace_uris"}),
}
_PROVIDERS = {spec[0].rsplit("/", 1)[-1]: name for name, spec in _LAYOUT.items()}
_CACHE = object()
_ERRORS = (OSError, RuntimeError, ValueError, sqlite3.Error)


def _columns(db, table):
    """Only an ordinary table can supply ownership and history boundaries."""
    row = db.execute("SELECT type, rootpage FROM sqlite_schema WHERE name=? COLLATE NOCASE",
                     (table,)).fetchone()
    if row is None:
        return None
    if row[0] != "table" or not row[1]:
        return []
    # Table names are fixed by the bridge, never read from a client.
    return sorted((r[1], r[2]) for r in db.execute(f"PRAGMA table_info({table})"))


def layout(db, provider, *, metadata_only=False, history=False):
    """Check a private copy. Only explicit diagnostics may scan native rows."""
    _, table, baseline, fingerprint, required = _LAYOUT[provider]
    columns = _columns(db, table) or []
    fields = {name for name, _ in columns}
    if provider == "codex" and metadata_only:
        # Activity and title discovery also support pre-pagination databases.
        # pages.heads independently requires all page ownership columns.
        required = {"id", "thread_source", "agent_path", "cwd"}
    missing = required - fields
    if missing:
        return {"status": "incompatible", "missing_fields": sorted(missing)}
    signature = hashlib.sha256(json.dumps(columns).encode()).hexdigest()[:16]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    same = (baseline, fingerprint) == (version, signature)
    report = {"status": "ok" if same else "changed", "user_version": version,
              "layout": signature}
    if provider == "antigravity":
        # A newer schema must not silently lose step or parent checks by
        # falling back to the legacy offline format. v3 is the first verified
        # desktop layout. An older archive may lack both the edge table and
        # step counts, but an edge table that exists must be interpretable.
        parents = _columns(db, "conversation_parents")
        modern = version >= baseline
        guards = {"step_count", "nesting_depth", "project_id", "killed", "status", "not_fully_idle"}
        if ((modern and (not guards <= fields or parents is None)) or
                (parents is not None and
                 not {"conversation_id", "parent_id"} <= {name for name, _ in parents})):
            report.update(status="changed", unsafe_routing=True)
    elif history and db.execute(
            "SELECT 1 FROM threads WHERE thread_source='user' AND "
            "(history_mode IS NULL OR history_mode NOT IN ('single_file','legacy','paginated')) "
            "LIMIT 1").fetchone():
        return {"status": "unknown_history_mode"}
    return report


def validate(path, db, *, action="doctor", changed=None):
    """Check the active private copy before decoding ownership or messages."""
    provider = _PROVIDERS.get(path.name)
    if provider is None:
        return
    metadata_only = action in ("find", "candidates", "inventory", "status")
    # The routing dictionary lasts only as long as the same verified copy.
    # Native replacement and WAL changes invalidate it together.
    slot = (_CACHE, provider, metadata_only)
    try:
        if slot not in db.routing:
            if metadata_only and provider == "codex" and pages.newer_state(path.parent):
                db.routing[slot] = {"status": "newer_state"}
            else:
                db.routing[slot] = layout(db, provider, metadata_only=metadata_only)
        report = db.routing[slot]
    except _ERRORS:
        report = {"status": "unavailable"}
    if report["status"] == "ok":
        return
    if changed is not None:
        changed.add(provider)
    if report["status"] == "changed" and not report.get("unsafe_routing"):
        return
    # Diagnostics and status isolate unavailable hosts. A sync or grant
    # must abort before an adapter treats this as an empty archive.
    if action in ("doctor", "status"):
        raise ValueError("原生库结构无法核验")
    raise IncompatibleLayout(provider)


@check_metadata(None)
def inspect(home, provider):
    """Read the layout itself, even when it prevents ordinary metadata access."""
    path = home / _LAYOUT[provider][0]
    try:
        if provider == "codex" and pages.newer_state(path.parent):
            return {"status": "newer_state"}
        with metadata_copy(path) as db:
            if db is None:
                return {"status": "missing"}
            return layout(db, provider, history=True)
    except _ERRORS:
        return {"status": "unavailable"}


def layouts(project):
    reports = {}
    for host, home in project.homes.items():
        for provider in READERS:
            prefix = f"{provider}@{host}"
            # Offline, explicit-only and document-only archives can operate
            # without a database. Don't inspect unrelated client installations.
            if project.roots or any(k.startswith(prefix + ":") for k in
                                    project.verified_sessions | project.verified_docs):
                reports[prefix] = inspect(home, provider)
    return reports


@check_metadata(validate)
def probe(project, provider):
    """Decode authorized logs with the production parser, one thread at a time.

    No native writes, existing index access, model calls or content in output.
    Empty/new, filtered, held, and unparseable streams must not imply success.
    """
    for attempt in range(2):
        try:
            return _probe_once(project, provider)
        except index._LogGrew:
            # Drop all tentative counts and recheck scope and paging, just as sync does.
            if attempt:
                return {"status": "review", "reason": "active_append"}
        except _ERRORS:
            return {"status": "failed"}


def _observe(stats, record, desktop):
    """Inspect the wire shape before filtering. Never copy a role, text or client ID to the report."""
    if desktop:
        kind = record.get("type")
        if kind == "CHECKPOINT" and record.get("status") not in ("RUNNING", "CANCELED", "ERROR"):
            stats["compactions" if antigravity.compaction(record) else "unknown_checkpoints"] += 1
    else:
        payload = record.get("payload")
        if (record.get("type") == "compacted" or record.get("type") == "event_msg"
                and isinstance(payload, dict) and payload.get("type") == "context_compacted"):
            stats["compactions" if isinstance(payload, dict) else "unknown_checkpoints"] += 1
    known = answer_shape(record, desktop)
    if known is not None:
        stats["native_answers" if known else "unknown_answers"] += 1


def _probe_once(project, provider):
    report = dict(sessions=0, visible=0, empty=0, malformed=0, pending=0,
                  filtered=0, oversize=0, workspace_conflicts=0, legacy_rollbacks=0,
                  desktop_rewinds=0, unverified_steps=0, native_answers=0,
                  unknown_answers=0, compactions=0, unknown_checkpoints=0)
    seen = set()
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA temp_store=MEMORY")
        db.executescript(index._SCHEMA)
        for src in project.sources(provider):
            if src.path.suffix != ".jsonl":
                continue
            identity = key(src)
            if identity in seen:
                return {"status": "ambiguous"}
            seen.add(identity)
            stats = index._counters()
            stats.update(_observe=_observe, native_answers=0, unknown_answers=0, compactions=0,
                         unknown_checkpoints=0)
            index._import_thread(db, project, src, {}, stats)
            count, conflicts, rollbacks, uncertain = index._totals(db)
            report["sessions"] += 1
            report["visible"] += count
            report["empty"] += int(not count)
            report["workspace_conflicts"] += conflicts
            report["legacy_rollbacks"] += rollbacks
            report["unverified_steps"] += uncertain
            for name in ("malformed", "pending", "filtered", "oversize", "desktop_rewinds",
                         "native_answers", "unknown_answers", "compactions", "unknown_checkpoints"):
                report[name] += stats[name]
            db.rollback()
    if any(s.startswith(provider + "@") and s not in seen for s in project.selected):
        return {"status": "missing_source"}
    flags = ("empty", "malformed", "oversize", "pending", "workspace_conflicts", "legacy_rollbacks",
             "unverified_steps", "unknown_answers", "unknown_checkpoints")
    status = "review" if any(report[k] for k in flags) else "ok"
    return dict(report, status=status if seen else "empty")
