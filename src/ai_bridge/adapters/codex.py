"""Read local Codex rollout headers and visible conversation text only."""
from collections.abc import Iterable
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
from stat import S_ISREG

from .. import media as media_mod
from ..model import MediaRefMeta, Message, Page, Source
from . import PRIVATE_ENVELOPE, answer_shape, pages, rollout
from .snapshot import header_cache


_REQUEST = re.compile(r"^## My request(?: for Codex)?:[ \t]*", re.M)
_IMAGE = re.compile(r"</?image\s*>", re.I)
SINGLE_FILE_MODES = ("legacy", "single_file")
_ROUTING = ("id", "session_id", "cwd", "history_mode", "thread_source", "source",
            "history_base", "parent_thread_id", "forked_from_id", "forked_from_ordinal_exclusive",
            "subagent_history_start_ordinal", "agent_path", "agent_nickname", *pages.OWNER)


def rollback(record: dict) -> bool:
    """Legacy on-disk turn removal. A malformed count cannot prove a no-op."""
    payload = record.get("payload")
    if (record.get("type") != "event_msg" or not isinstance(payload, dict)
            or payload.get("type") != "thread_rolled_back"):
        return False
    count = payload.get("num_turns")
    return type(count) is not int or count != 0


def _answers(text, tag, field):
    try:
        raw = text.split(f"<{tag}>", 1)[1].lstrip()
        entries, end = json.JSONDecoder().raw_decode(raw)
        if isinstance(entries, list) and raw[end:].lstrip().startswith(f"</{tag}>"):
            return [v[field].strip() for v in entries if isinstance(v, dict)
                    and isinstance(v.get(field), str) and v[field].strip()]
    except (IndexError, ValueError, RecursionError):
        pass
    return []


def _user_text(text: str, authored=False) -> str:
    text = _IMAGE.sub("", text).strip()
    # A selection may quote a pre-binding message. Only return the user's
    # own contribution, never the quoted text, form prompt or client IDs.
    if text.startswith("<send_user_message_question_reply>"):
        if not authored:
            return ""
        return "\n".join(_answers(text, "send_user_message_question_reply", "answer"))
    if text.startswith("# Response annotations:"):
        comments = _answers(text, "response-annotations", "annotation") if authored else []
        rest = text.partition("</response-annotations>")[2]
        if request := _REQUEST.search(rest):
            comments.append(rest[request.end():].strip())
        return "\n".join(comments)
    # Desktop and IDE clients prepend attachments or editor context to requests.
    if text.startswith("#"):
        if header := _REQUEST.search(text):
            query = text[header.end():].strip()
            if authored and not query and text.startswith(("# Files mentioned by the user:", "# Files pasted by the user:")):
                return "[用户通过附件提问，未读取附件]"
            return query
        if text.startswith(("# Files mentioned by the user:", "# Files pasted by the user:", "# Context from my IDE setup:")):
            return ""
    return text


def extract_media(record: dict) -> list[dict]:
    """Return user image attachment descriptors ({kind, mime, uri, bytes_est}) without decoding base64."""
    if not isinstance(record, dict) or record.get("type") != "response_item":
        return []
    p = record.get("payload")
    if not isinstance(p, dict) or p.get("type") != "message" or p.get("role") != "user":
        return []
    content = p.get("content")
    if p.get("status", "completed") != "completed" or not isinstance(content, list) or p.get("tool_calls"):
        return []
    metadata = p.get("internal_chat_message_metadata_passthrough")
    if metadata is not None and not isinstance(metadata, dict):
        return []
    kinds = metadata.get("content_item_kinds") if metadata else None
    fields = (metadata or {}).get("content_item_metadata")
    found: list[dict] = []
    for i, item in enumerate(content):
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype not in ("input_image", "local_image"):
            continue
        if kinds is not None and (not isinstance(kinds, list) or i >= len(kinds)
                                  or kinds[i] not in ("user.image", "input_image", "local_image", "user.text")):
            continue
        origin = (fields[i].get("provenance") if isinstance(fields, list) and i < len(fields)
                  and isinstance(fields[i], dict) else None)
        if origin is not None and (not isinstance(origin, dict) or origin.get("type") != "user"):
            continue
        uri = item.get("image_url") if itype == "input_image" else (item.get("path") or item.get("uri") or "")
        if not isinstance(uri, str) or not uri.strip():
            continue
        uri = uri.strip()
        if uri.startswith("data:"):
            parsed = media_mod.parse_data_url_header(uri)
            if not parsed:
                continue
            mime, _, est = parsed
            found.append({"kind": "data_url", "mime": mime, "uri": uri, "bytes_est": est})
        else:
            raw_mime = item.get("mime_type") or item.get("mime") or ""
            mime = media_mod.normalize_mime(raw_mime) or media_mod.mime_from_path(uri)
            if not mime:
                continue
            found.append({"kind": "file", "mime": mime, "uri": uri, "bytes_est": 0})
    return found


def parse(record: dict, *, keep_trailer=False, commentary=False) -> Message | None:
    if not isinstance(record, dict) or record.get("type") != "response_item":
        return None
    p = record.get("payload")
    if not isinstance(p, dict) or p.get("type") != "message":
        return None
    role, content = p.get("role"), p.get("content")
    if (p.get("status", "completed") != "completed" or not isinstance(content, list)
            or p.get("tool_calls")):
        return None
    if role == "user":
        kind = "input_text"
    elif role == "assistant" and p.get("phase") == ("commentary" if commentary else "final_answer"):
        if not commentary and answer_shape(record, False) is False:
            return None
        kind = "output_text"
    else:
        return None

    metadata = p.get("internal_chat_message_metadata_passthrough")
    if metadata is not None and not isinstance(metadata, dict):
        return None
    kinds = metadata.get("content_item_kinds") if metadata else None
    parts = []
    for i, item in enumerate(content):
        if not isinstance(item, dict) or item.get("type") != kind:
            continue
        text = item.get("text")
        if not isinstance(text, str):
            continue
        if role == "user":
            if kinds is not None and (not isinstance(kinds, list) or i >= len(kinds)
                                      or kinds[i] != "user.text"):
                continue
            fields = (metadata or {}).get("content_item_metadata")
            origin = (fields[i].get("provenance") if isinstance(fields, list) and i < len(fields)
                      and isinstance(fields[i], dict) else None)
            if origin is not None and (not isinstance(origin, dict) or origin.get("type") != "user"):
                continue
            text = _user_text(text, authored=bool(origin) and kinds is not None)
        text = text.strip()
        if PRIVATE_ENVELOPE.search(text):
            if role == "assistant":
                return None
        elif text:
            parts.append(text)
    media_meta: tuple[MediaRefMeta, ...] = ()
    if role == "user":
        raw_media = extract_media(record)
        if raw_media:
            media_meta = tuple(
                MediaRefMeta(i, m["mime"], m["kind"], m["bytes_est"], media_mod.attachment_fingerprint(m))
                for i, m in enumerate(raw_media, 1)
            )
            if not parts:
                parts.append("[用户通过图片提问]")
    if not parts:
        return None
    stamp = record.get("timestamp")
    try:
        datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        stamp = ""
    return Message.visible(role, "\n".join(parts), stamp, keep_trailer=keep_trailer, media=media_meta)


def _header(path: Path) -> dict:
    # A fork may replay the ancestor's metadata later in this same file.
    with rollout.open_log(path) as f:
        if os.fstat(f.fileno()).st_nlink != 1:
            return {}
        for _ in range(8):
            line = f.readline(8 * 1024 * 1024 + 1)
            if not line or len(line) > 8 * 1024 * 1024:
                break
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                break
            if isinstance(row, dict) and row.get("type") == "session_meta":
                data = row.get("payload")
                return data if isinstance(data, dict) else {}
            break
    return {}


def _discovery_header(path, host):
    # Re-enumerate the directory on every check for duplicates and moved files.
    # On local Linux filesystems the same generation can reuse just the routing
    # fields between sync and collection. No prompt, messages or raw header.
    cache = header_cache()
    if cache is None or host != "wsl" or path.parts[1:2] == ("mnt",):
        return _header(path)

    def generation():
        st = path.lstat()
        if not S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise OSError("Invalid rollout")
        hasher = hashlib.blake2b(digest_size=16)
        with path.open("rb") as fh:
            for _ in range(8):
                line = fh.readline(65537)
                if not line:
                    break
                if len(line) > 65536:
                    return None  # Oversize header line: bypass in-request cache to avoid prefix blind spot.
                hasher.update(line)
                if line.strip():
                    break
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, hasher.digest()

    version = generation()
    if version is None:
        return _header(path)
    hit = cache.get(path)
    if hit is not None and hit[0] == version:
        return hit[1].copy()
    meta = _header(path)
    if meta and generation() == version:
        cache[path] = version, {k: meta[k] for k in _ROUTING if k in meta}
    return meta


def _id(value: object) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.-]+", value) else ""


def _lineage(meta: dict, session: str, host="wsl") -> tuple[str, str]:
    source = meta.get("source", "")
    spawn = source
    for key in ("subagent", "thread_spawn", "parent_thread_id"):
        spawn = spawn.get(key) if isinstance(spawn, dict) else None
    parent = (_id(meta.get("parent_thread_id")) or _id(spawn)
              or _id(meta.get("forked_from_id")))
    # Broken or incomplete ancestry must never make a child eligible as a root.
    markers = ("history_base", "parent_thread_id", "forked_from_id", "forked_from_ordinal_exclusive",
               "subagent_history_start_ordinal", "agent_path", "agent_nickname")
    branch = ("subagent", "sub_agent", "fork", "forked")
    origins = source, meta.get("thread_source", "")
    branch_hint = (any(not isinstance(v, str) or v in branch for v in origins)
                   or any(k in meta for k in markers) or meta.get("session_id", session) != session)
    if parent == session or (branch_hint and not parent):
        return "", ""
    cwd = meta.get("cwd")
    if host == "windows" and isinstance(cwd, str):
        cwd = pages._drive_path(cwd)
    if not isinstance(cwd, str) or not re.match(r"^(?:/|[A-Za-z]:[\\/]|file:///)", cwd):
        cwd = ""
    return cwd, parent


def header_matches(src: Source, page: Page | None, meta) -> bool:
    """Check the header on the descriptor being indexed, after discovery."""
    if not isinstance(meta, dict) or meta.get("id", meta.get("session_id")) != src.session:
        return False
    if page is None:
        return (meta.get("thread_source") != "agent_created_thread"
                and meta.get("history_mode", "legacy") in SINGLE_FILE_MODES and "history_base" not in meta
                and _lineage(meta, src.session, src.host) == (src.workspace, src.parent))
    origin = "agent_created_thread" if src.desktop_created else "user"
    if (meta.get("history_mode") != "paginated" or meta.get("thread_source") != origin
            or (src.desktop_created and (meta.get("source") != "vscode" or meta.get("originator") != "Codex Desktop"))
            or meta.get("attached_thread_parent_id") is not None
            or meta.get("session_id") != src.session
            or tuple(meta.get(k) for k in pages.OWNER) != page.owner):
        return False
    meta = meta.copy()
    has_base = "history_base" in meta
    link = meta.pop("history_base", None)
    meta["cwd"] = pages.workspace(meta.get("cwd"), src.host)
    if _lineage(meta, src.session) != (src.workspace, ""):
        return False
    number = src.pages.index(page)
    if not number:
        return not has_base
    previous = src.pages[number - 1]
    return (isinstance(link, dict) and link.get("thread_id") == rollout.page_id(previous.path)
            and type(link.get("end_byte_offset")) is int and type(link.get("end_ordinal_exclusive")) is int
            and link.get("end_byte_offset") == previous.end
            and link.get("end_ordinal_exclusive") == sum(p.lines for p in src.pages[:number]))


def _logs(root: Path):
    # Avoid multiple stat calls per log on Windows mounts.
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.name == "remote" or entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
                elif (entry.name.startswith("rollout-") and entry.name.endswith((".jsonl", ".jsonl.zst"))
                      and entry.is_file(follow_symlinks=False)):
                    yield Path(entry.path)


def discover(home: Path, host: str, *, accept=None) -> Iterable[Source]:
    root = home.absolute() / ".codex" / "sessions"
    if not root.is_dir() or root.is_symlink() or root.parent.is_symlink():
        return
    found: dict[str, Source | None] = {}
    groups = {}
    for path in sorted(_logs(root)):
        try:
            meta = _discovery_header(path, host)
        except OSError:
            continue
        # session_id can be shared by a whole family of threads.
        session = _id(meta.get("id", meta.get("session_id")))
        if meta.get("thread_source") == "agent_created_thread":
            continue
        if path.suffix == ".zst" and meta.get("history_mode") != "paginated":
            continue
        filename_id = pages.UUID.fullmatch(rollout.page_id(path))
        # A broken or unsupported continuation cannot make its original rollout
        # a complete standalone file. It might contain a discarded suffix.
        if (meta.get("history_mode") != "paginated" and
                ("history_base" in meta or meta.get("history_mode", "legacy") not in SINGLE_FILE_MODES)):
            if session:
                found[session] = None
            continue
        if meta.get("history_mode") == "paginated":
            if not session or not filename_id:
                continue
            if meta.get("thread_source") == "subagent":
                # Inventory only. User-thread metadata cannot verify child cutoffs.
                cwd, parent = _lineage(meta, session, host)
                if accept is None and parent and filename_id[0] == session:
                    found[session] = Source("codex", host, session, path, cwd, parent)
                continue
            if meta.get("thread_source") != "user" or meta.get("session_id") != session:
                continue
            # Paginated continuations repeat the root header. Reject child/fork markers
            # even on pages claiming to be part of a known user thread.
            meta["cwd"] = pages.workspace(meta.get("cwd"), host)
            cwd, parent = _lineage({k: v for k, v in meta.items() if k != "history_base"}, session)
            group = groups.setdefault(session, {})
            physical = filename_id[0]
            if physical in group or not cwd or parent:
                group[physical] = None
            else:
                group[physical] = (path, {k: meta[k] for k in (
                    "id", "session_id", "thread_source", "history_mode", "cwd",
                    "history_base", *pages.OWNER) if k in meta})
            continue
        if not session or (filename_id and filename_id[0].lower() != session.lower()):
            # A replay file may contain only the ancestor's header.
            continue
        cwd, parent = _lineage(meta, session, host)
        item = Source("codex", host, session, path, cwd, parent)
        previous = found.get(session)
        if session not in found:
            found[session] = item
        elif accept is not None or (previous and (previous.workspace, previous.parent) != (cwd, parent)):
            # Inventory can collapse identical headers, but a content request
            # cannot pick one of two files by pathname or discovery order.
            found[session] = None
    if groups:
        relevant = [sid for sid, group in groups.items()
                    if accept is None or any(pair and accept(Source(
                        "codex", host, sid, pair[0], pair[1]["cwd"])) for pair in group.values())]
        active = pages.heads(root.parent, relevant, strict=accept is not None) if relevant else {}
        for sid, group in groups.items():
            found[sid] = (pages.resolve(sid, host, group, active.get(sid))
                          if sid not in found else None)
    yield from (item for item in found.values() if item is not None)
