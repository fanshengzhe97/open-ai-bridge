"""Optional shared Markdown. Keep ordinary files independent of chats and FTS."""
import hashlib

from . import scope, store, turns
from .adapters import current
from .adapters.snapshot import metadata_copy
from .privacy import clip, visible_text


def location(project, kind="project"):
    root = scope.home() / "memory"
    if kind == "project":
        return root / "projects" / project.name / "memory.md"
    if kind in ("preferences", "rules"):
        return root / "global" / (kind + ".md")
    raise ValueError("未知的资料范围")


def revision(data):
    return "absent" if data is None else hashlib.sha256(data).hexdigest()[:24]


def notify(pair, recipient, result):
    """Compare one small file on resume. Never inject its contents by default."""
    try:
        current = revision(store.read_private(location(pair.project)))
    except (ValueError, OSError):
        result["memory_hint"] = "项目记忆暂不可读，未附带内容。请核对路径、权限和文件大小。"
        return
    if current != pair.state["seen"].get(recipient, "absent"):
        result["memory_changed"] = current
        result["memory_hint"] = "项目决定已更新，需要时用 project memory 复核"
        pair.state["seen"][recipient] = current


def _native(project, identity):
    # Only one explicitly named, independently authorized Codex thread.
    # A temporary binding/point grant cannot authorize an entire summary.
    prefix, sep, sid = identity.partition(":")
    if prefix != "codex@wsl" or not sep:
        raise ValueError("指定完整的 codex@wsl:主会话ID，Brain 文档用 project documents")
    home = project.homes.get("wsl")
    src = current.resolve(home, "codex", sid)
    if not project.accepts(src) or src.session != sid:
        raise ValueError("原生记忆仅按独立整段授权查看")
    root = home / ".codex"
    if any(p.name != "memories_1.sqlite" for p in root.glob("memories_[0-9]*.sqlite")):
        raise ValueError("原生记忆库版本未验证")
    with metadata_copy(root / "memories_1.sqlite") as db:
        if db is None:
            return None
        rows = db.execute("SELECT raw_memory,rollout_summary FROM stage1_outputs "
                          "WHERE thread_id=? LIMIT 2", (sid,)).fetchall()
    if not rows:
        return None
    if len(rows) != 1 or any(not isinstance(v, str) for v in rows[0] if v is not None):
        raise ValueError("原生记忆格式不明确")
    # A summary covers the full thread. A valid header cannot vouch for
    # subsequent changes of workspace, rollback or an incomplete record.
    _, pending = turns.scan(src, project.roots)
    if pending:
        raise ValueError("原生日志未写完，暂不提供摘要")
    return "\n\n".join(visible_text(v) for v in rows[0] if v).encode()


def run(project, args):
    path = location(project, args.scope)
    if args.native and (args.scope != "project" or args.append or args.replace is not None):
        raise ValueError("原生资料只读")
    raw = _native(project, args.native) if args.native else store.read_private(path)
    version = revision(raw)
    source = args.native or args.scope
    if args.append or args.replace is not None:
        if args.replace is not None and version != args.replace:
            raise ValueError("决定已变化，请重读后再替换")
        content = args.input.strip()
        if (not content or visible_text(content) != content or len(content.encode()) > 16384
                or args.offset or args.term):
            raise ValueError("只接受明确授权的非空可见正文，单次最多 16 KiB")
        body = (content + "\n").encode()
        if args.append and raw:
            body = raw.rstrip() + b"\n\n" + body
        if len(body) > 256 * 1024:
            raise ValueError("项目记忆超过 256 KiB，请整理已确认的决定")
        if args.apply:
            store.atomic_write(path, body, raw)
        return dict(scope=source, applied=args.apply, before=version, after=revision(body), bytes=len(body))
    if args.apply:
        raise ValueError("请用 --append 或 --replace 明确操作")
    if raw is None:
        return dict(scope=source, version=version, status="absent")
    text = visible_text(raw.decode())
    if not text:
        return dict(scope=source, version=version, status="empty_or_hidden")
    if args.term:
        text = "\n".join(line for line in text.splitlines() if args.term.casefold() in line.casefold())
    if not 0 <= args.offset <= len(text):
        raise ValueError("偏移越界")
    result = dict(scope=source, version=version, text=clip(text[args.offset:], 3072))
    end = args.offset + len(result["text"])
    if end < len(text):
        result["next_offset"] = end
    return result
