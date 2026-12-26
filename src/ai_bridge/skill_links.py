"""One read-only definition of the skill entries managed by the WSL installer."""
import os
from pathlib import Path
from stat import S_ISREG
import sys

from .path_identity import same_alias_path


ROOTS = {"codex": ".codex/skills", "antigravity": ".gemini/config/skills"}


def _same_link_target(target: Path, expected: Path) -> bool:
    if target == expected:
        return True
    if sys.platform == "darwin" and target.is_absolute():
        return same_alias_path(target, expected)
    return False


def valid_source(source: Path, *, expected_name: str = "ai-bridge") -> bool:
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
        return bool(sep and body.strip() and lines[:1] == ["---"] and f"name: {expected_name}" in lines
                    and any(s.startswith("description:") and s[12:].strip() for s in lines))
    except (OSError, ValueError, RuntimeError):
        return False


def entry_state(client: str, entry: Path, source: Path) -> str:
    """Classify by the link itself. Never follow an unknown link to its contents."""
    if entry.parent.resolve() != entry.parent:
        return "conflict"
    if entry.is_symlink():
        if client != "codex" or not _same_link_target(entry.readlink(), source.parent):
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
    if not link.is_symlink() or not _same_link_target(link.readlink(), source):
        return "conflict"
    if client == "codex" and list(entry.iterdir()) != [link]:
        return "conflict"
    if not source.is_file():
        return "broken"
    return "legacy" if client == "codex" else "enabled"
