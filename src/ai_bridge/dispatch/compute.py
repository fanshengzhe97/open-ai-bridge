"""Export only the host user's explicitly marked compute limits to Dispatch."""
from __future__ import annotations

import os
from pathlib import Path
import stat


START = "<!-- ai-bridge:compute -->"
END = "<!-- /ai-bridge:compute -->"
HEADER = "[Research compute limits, including subagents. No permission grant.]"


def read_compute_rules() -> str:
    """Read once per attempt, before switching HOME for the isolated server."""
    path = Path.home() / ".codex" / "AGENTS.md"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return ""
    if not stat.S_ISREG(info.st_mode):
        return ""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Invalid host compute rules source")
        data = stream.read()
    if not any(line in (START.encode(), END.encode()) for line in data.splitlines()):
        return ""
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("Compute rules must be user-owned and not writable by group or others")
    lines = data.decode("utf-8").splitlines()
    if lines.count(START) != 1 or lines.count(END) != 1:
        raise ValueError("Expected one complete ai-bridge:compute block in ~/.codex/AGENTS.md")
    bullets = lines[lines.index(START) + 1 : lines.index(END)]
    body = "\n".join(bullets)
    if (
        not body or len(body.encode()) > 2048
        or any(not line.startswith("- ") or not line[2:].strip() for line in bullets)
    ):
        raise ValueError("Compute rules must be a short list of single-line bullets (max 2 KiB)")
    return HEADER + "\n" + body
