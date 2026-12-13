"""One read-only definition of the skill entries managed by the WSL installer."""
import os
from pathlib import Path
from stat import S_ISREG


ROOTS = {"codex": ".codex/skills", "antigravity": ".gemini/config/skills"}


def valid_source(source: Path) -> bool:
    """A directory link must expose only the intended, regular skill document."""
    try:
        st = source.lstat()
        if (source.name != "SKILL.md" or source.resolve() != source or not S_ISREG(st.st_mode)
                or st.st_uid != os.getuid() or st.st_mode & 0o022 or st.st_size > 65536
                or st.st_nlink != 1 or list(source.parent.iterdir()) != [source]):
            return False
        text = source.read_text(encoding="utf-8")
        head, sep, body = text.partition("\n---\n")
        lines = head.splitlines()
        return bool(sep and body.strip() and lines[:1] == ["---"] and "name: ai-bridge" in lines
                    and any(s.startswith("description:") and s[12:].strip() for s in lines))
    except (OSError, ValueError, RuntimeError):
        return False


def entry_state(client: str, entry: Path, source: Path) -> str:
    """Classify by the link itself. Never follow an unknown link to its contents."""
    if entry.parent.resolve() != entry.parent:
        return "conflict"
    if entry.is_symlink():
        if client != "codex" or entry.readlink() != source.parent:
            return "conflict"
        if not source.is_file():
            return "broken"
        # Discovery follows skill directories, but skips a symlink named SKILL.md.
        return "enabled" if not source.is_symlink() and source.resolve() == source else "conflict"
    if not entry.exists():
        return "absent"
    if not entry.is_dir():
        return "conflict"
    link = entry / "SKILL.md"
    if not link.is_symlink() or link.readlink() != source:
        return "conflict"
    if client == "codex" and list(entry.iterdir()) != [link]:
        return "conflict"
    if not source.is_file():
        return "broken"
    return "legacy" if client == "codex" else "enabled"
