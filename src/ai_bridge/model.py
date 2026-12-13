"""Stable interface between the readers, local index, and CLI."""
from dataclasses import dataclass
from pathlib import Path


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


@dataclass(frozen=True)
class Message:
    role: str  # user, assistant
    body: str
    timestamp: str = ""  # ISO 8601 when available
