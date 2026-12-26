"""Stable interface between the readers, local index, and CLI."""
from dataclasses import dataclass
from pathlib import Path
import re

PEER = {"codex": "antigravity", "antigravity": "codex"}

# A non-linking Markdown reference definition. Existing transcripts still
# contain the older HTML line and must retain their original visible digests.
_ACK = re.compile(r"\[同步-([0-9a-f]{8})\]: #|<!--tb:([0-9a-f]{8})-->")


def acknowledgement(receipt):
    return f"[同步-{receipt}]: #"


@dataclass(frozen=True)
class Page:
    """A rollout file or a confirmed prefix of an older file."""
    path: Path
    end: int | None = None
    lines: int | None = None
    owner: tuple[str, ...] = ()


@dataclass(frozen=True)
class Source:
    provider: str  # antigravity, codex
    host: str  # wsl, windows
    session: str  # client thread identifier
    path: Path  # absolute path to one JSONL file
    workspace: str = ""  # local path or file URI; empty when unknown/ambiguous
    parent: str = ""  # empty for a root or unknown parent
    pages: tuple[Page, ...] = ()  # paginated history, oldest to current
    step_count: int | None = None  # Antigravity summary's current exclusive boundary
    desktop_created: bool = False  # Standalone Codex desktop chat, binding only.
    children: frozenset[str] = frozenset()  # Correlation only. Worker reads require a separate grant.


@dataclass(frozen=True)
class MediaRefMeta:
    index: int
    mime: str
    kind: str  # "file" or "data_url"
    bytes_est: int = 0
    fingerprint: str = ""
    content_sha256: str = ""


@dataclass(frozen=True)
class Message:
    role: str  # user, assistant or a verified worker report
    body: str
    timestamp: str = ""  # ISO 8601 when available
    receipt: str = ""  # Local delivery control, never part of shared text.
    media: tuple[MediaRefMeta, ...] = ()

    @classmethod
    def visible(cls, role, body, timestamp, *, keep_trailer=False, media=()):
        if role == "assistant":
            text, _, last = body.rstrip().rpartition("\n")
            if match := _ACK.fullmatch(last):
                body = text.rstrip()
                return cls(role, body, timestamp, match[1] or match[2], media) if body or keep_trailer else None
        return cls(role, body, timestamp, "", media)
