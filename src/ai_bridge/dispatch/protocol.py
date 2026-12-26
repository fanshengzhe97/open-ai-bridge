"""Protocol dataclasses, validation, structured verdict parsing, and receipt formatting."""
from __future__ import annotations

from dataclasses import InitVar, asdict, dataclass, fields
import difflib
import hashlib
import json
import math
from pathlib import Path
import re
import sys
import time
from typing import Any

from ..path_identity import same_alias_path, same_existing_path, same_or_inside_path, same_target_path
from . import SCHEMA_VERSION

VALID_STATUSES = (
    "running",
    "completed",
    "failed",
    "blocked",
    "cancelled",
    "timeout",
    "interrupted_unverified",
)
TERMINAL_STATUSES = frozenset(s for s in VALID_STATUSES if s != "running")
VALID_VERDICTS = ("PASS", "FAIL", "BLOCKED", "INCOMPLETE")
VALID_SANDBOXES = ("read-only", "workspace-write")
VALID_APPROVALS = ("never", "untrusted", "on-request")
VALID_WEB_SEARCH_MODES = ("", "disabled", "cached", "indexed", "live")
REJECTED_STEER_STATUSES = (
    "rejected_rpc",
    "rejected_completed",
    "rejected_mismatch",
    "rejected_write_timeout",
)
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_FENCE_JSON_OPEN = re.compile(r"(`{3,}|~{3,})(?:[ \t]*[Jj][Ss][Oo][Nn])?\s*(?=\{)", re.S)
_VERDICT_SCHEMA_KEYS = frozenset({"worker_verdict", "summary", "evidence", "key_findings"})


def unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate decoded names before a dict silently drops a policy field."""
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key: {ascii(key[:96])}")
        obj[key] = value
    return obj


def utc_now() -> str:
    now = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now * 1000) % 1000:03d}Z"


def validate_id(value: str, name: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID.fullmatch(value):
        raise ValueError(f"Invalid {name}: must match {_SAFE_ID.pattern}")
    return value


def clip_utf8(text: str, max_bytes: int) -> str:
    if not text or max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix = "…"
    suffix_len = len(suffix.encode("utf-8"))
    if max_bytes <= suffix_len:
        return raw[:max_bytes].decode("utf-8", errors="ignore")
    budget = max_bytes - suffix_len
    clipped = raw[:budget].decode("utf-8", errors="ignore").rstrip()
    return clipped + suffix


WORKER_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "worker_verdict": {"type": "string", "enum": list(VALID_VERDICTS)},
        "summary": {"type": "string"},
        "evidence": {"type": "array", "items": {"type": "string"}},
        "key_findings": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["worker_verdict", "summary", "evidence", "key_findings"],
    "additionalProperties": False,
}


def is_broad_root_or_home(candidate: Path, *, fs_root: Path, home_root: Path) -> bool:
    if same_existing_path(candidate, fs_root) or same_target_path(candidate, home_root):
        return True
    return sys.platform == "darwin" and str(candidate).casefold() in {
        "/users", "/system/volumes/data/users", "/system/volumes/data/home",
    }


@dataclass(frozen=True)
class TaskSpec:
    project: str
    owner: str
    task_id: str
    attempt_id: str
    goal: str
    cwd: str
    sandbox: str = "read-only"
    approval: str = "never"
    model: str | None = None
    effort: str = "low"
    timeout_s: float = 600.0
    acceptance: str = ""
    deliverables: tuple[str, ...] = ()
    input_files: tuple[str, ...] = ()
    git_commit: str = ""
    blind_review: bool = False
    reuse_thread: bool = False
    max_steer_wait_s: float = 8.0
    extra_rules: str = ""
    # Only an unbound resume request can omit the flag and inherit its history.
    destructive: bool | None = None
    summary_max_bytes: int = 1536
    resume_from_attempt: str = ""
    resume_thread_id: str = ""
    extra_instruction: str = ""
    force_resume: bool = False
    allow_network: bool = False
    web_search: str = ""
    allow_subagents: bool = False
    extra_writable_roots: tuple[str, ...] = ()
    extra_toml_file: str = ""
    schema_version: str = SCHEMA_VERSION
    _resolve_cwd: InitVar[bool] = True

    def __post_init__(self, _resolve_cwd: bool = True) -> None:
        if self.destructive is None and not self.resume_from_attempt:
            object.__setattr__(self, "destructive", False)
        if _resolve_cwd:
            if isinstance(self.cwd, str) and self.cwd.strip() and "\x00" not in self.cwd:
                object.__setattr__(self, "cwd", str(Path(self.cwd).expanduser().resolve()))
            if self.extra_writable_roots:
                resolved_roots: list[str] = []
                for raw_r in self.extra_writable_roots:
                    if isinstance(raw_r, str) and raw_r.strip() and "\x00" not in raw_r:
                        cand = str(Path(raw_r).expanduser().resolve())
                        if cand not in resolved_roots:
                            resolved_roots.append(cand)
                    else:
                        resolved_roots.append(raw_r)
                object.__setattr__(self, "extra_writable_roots", tuple(resolved_roots))
            if isinstance(self.extra_toml_file, str) and self.extra_toml_file.strip() and "\x00" not in self.extra_toml_file:
                object.__setattr__(self, "extra_toml_file", str(Path(self.extra_toml_file).expanduser().resolve()))

    def validate(self, *, check_paths: bool = True) -> None:
        if not isinstance(self.schema_version, str) or self.schema_version != SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported schema_version: {self.schema_version!r} (expected {SCHEMA_VERSION!r})"
            )
        if not isinstance(self.project, str) or not self.project.strip():
            raise ValueError("project is required")
        if not isinstance(self.owner, str) or not self.owner.strip():
            raise ValueError("owner is required")
        validate_id(self.task_id, "task_id")
        validate_id(self.attempt_id, "attempt_id")
        if not isinstance(self.goal, str) or not self.goal.strip():
            raise ValueError("goal is required")
        if not isinstance(self.cwd, str) or not self.cwd.strip() or "\x00" in self.cwd:
            raise ValueError("cwd is required")
        if self.sandbox not in VALID_SANDBOXES:
            raise ValueError(f"sandbox must be one of {VALID_SANDBOXES}")
        if self.approval not in VALID_APPROVALS:
            raise ValueError(f"approval must be one of {VALID_APPROVALS}")
        if self.model is not None and (not isinstance(self.model, str) or not self.model.strip()):
            raise ValueError("model must be a non-empty string")
        if not isinstance(self.effort, str) or not self.effort.strip():
            raise ValueError("effort must be a non-empty string")
        if isinstance(self.timeout_s, bool) or not isinstance(self.timeout_s, (int, float)) or not math.isfinite(self.timeout_s) or self.timeout_s <= 0:
            raise ValueError("timeout_s must be a finite positive number")
        if isinstance(self.max_steer_wait_s, bool) or not isinstance(self.max_steer_wait_s, (int, float)) or not math.isfinite(self.max_steer_wait_s) or self.max_steer_wait_s < 0:
            raise ValueError("max_steer_wait_s must be a finite non-negative number")
        if isinstance(self.summary_max_bytes, bool) or not isinstance(self.summary_max_bytes, int) or self.summary_max_bytes <= 0:
            raise ValueError("summary_max_bytes must be a positive integer")
        if self.blind_review and self.sandbox != "read-only":
            raise ValueError("blind_review requires sandbox='read-only'")
        if self.destructive is not None and not isinstance(self.destructive, bool):
            raise ValueError("destructive must be a boolean")
        if not isinstance(self.force_resume, bool):
            raise ValueError("force_resume must be a boolean")
        if not isinstance(self.allow_network, bool):
            raise ValueError("allow_network must be a boolean")
        if not isinstance(self.allow_subagents, bool):
            raise ValueError("allow_subagents must be a boolean")
        if not isinstance(self.web_search, str) or self.web_search not in VALID_WEB_SEARCH_MODES:
            raise ValueError(f"web_search must be one of {VALID_WEB_SEARCH_MODES}")
        if not isinstance(self.extra_toml_file, str) or "\x00" in self.extra_toml_file:
            raise ValueError("extra_toml_file must be a valid path string")
        if self.blind_review:
            if self.allow_network:
                raise ValueError("blind_review cannot be combined with allow_network=True")
            if self.web_search not in ("", "disabled"):
                raise ValueError("blind_review requires web_search='disabled'")
            if self.allow_subagents:
                raise ValueError("blind_review cannot be combined with allow_subagents=True")
            if self.extra_writable_roots:
                raise ValueError("blind_review cannot specify extra_writable_roots")
            if self.extra_toml_file.strip():
                raise ValueError("blind_review cannot specify extra_toml_file")
        if not self.allow_network and self.web_search not in ("", "disabled"):
            raise ValueError("web_search other than 'disabled' requires allow_network=True")
        if self.extra_writable_roots:
            if self.sandbox != "workspace-write":
                raise ValueError("extra_writable_roots requires sandbox='workspace-write'")
            for r in self.extra_writable_roots:
                if not isinstance(r, str) or not r.strip() or "\x00" in r:
                    raise ValueError("extra_writable_roots entries must be non-empty path strings")
        if not self.blind_review:
            if self.git_commit:
                raise ValueError("git_commit requires blind_review=True")
            if self.input_files:
                raise ValueError("input_files requires blind_review=True")
        if self.sandbox == "read-only" and self.deliverables:
            raise ValueError(
                "sandbox='read-only' (including --blind-review) cannot declare --deliverable; "
                "the Codex worker has no disk write access—omit --deliverable and let dispatch save "
                "the worker's structured report to artifacts/worker_report.md"
            )
        for d in self.deliverables:
            if not isinstance(d, str) or not d.strip() or "\x00" in d:
                raise ValueError("deliverables entries must be non-empty strings")
            p = Path(d)
            if not p.is_absolute() and ".." in p.parts:
                raise ValueError(f"Relative deliverable cannot traverse parent directories ('..'): {d}")
        if check_paths and self.sandbox == "workspace-write":
            self.validate_write_scope()
        for item in self.input_files:
            if not isinstance(item, str) or not item.strip() or "\x00" in item:
                raise ValueError("input_files entries must be non-empty strings")
        if self.resume_from_attempt:
            validate_id(self.resume_from_attempt, "resume_from_attempt")
            if self.resume_from_attempt == self.attempt_id:
                raise ValueError("resume_from_attempt cannot equal attempt_id")
        if self.resume_thread_id and not self.resume_from_attempt:
            raise ValueError("resume_thread_id requires resume_from_attempt")

    def validate_write_scope(self, *, artifacts_dir: Path | None = None) -> None:
        """Validate the resolved destination, including symlinks in existing ancestors."""
        home_root = Path.home().resolve()
        roots = [Path(raw).expanduser().resolve() for raw in (self.cwd, *self.extra_writable_roots)]
        for index, root in enumerate(roots):
            if is_broad_root_or_home(root, fs_root=Path("/"), home_root=home_root):
                label = "extra_writable_roots" if index else "cwd"
                raise ValueError(f"{label} cannot grant broad root/home directory: {root}")
        # Only the runner knows the trusted state root. A spec cannot supply or
        # redirect its private artifacts directory via an existing symlink.
        if artifacts_dir is None:
            return
        if not same_alias_path(artifacts_dir, artifacts_dir.resolve()):
            raise ValueError(f"Attempt artifacts directory is redirected: {artifacts_dir}")
        roots.append(artifacts_dir)
        for raw in self.deliverables:
            path = Path(raw)
            if path.is_absolute():
                target = path.resolve()
                if not any(same_or_inside_path(target, root) for root in roots):
                    raise ValueError(
                        f"Absolute deliverable outside the workspace and this attempt’s artifacts requires an explicit "
                        f"--writable-root (extra_writable_roots) covering its target: {raw}"
                    )

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if self.model is None:
            del d["model"]
        if self.destructive is None:
            del d["destructive"]
        d["deliverables"] = list(self.deliverables)
        d["input_files"] = list(self.input_files)
        d["extra_writable_roots"] = list(self.extra_writable_roots)
        return d

    def spec_digest(self) -> str:
        canonical = {
            "project": self.project,
            "owner": self.owner,
            "task_id": self.task_id,
            "attempt_id": self.attempt_id,
            "goal": self.goal,
            "cwd": self.cwd,
            "sandbox": self.sandbox,
            "approval": self.approval,
            "model": self.model,
            "effort": self.effort,
            "acceptance": self.acceptance,
            "deliverables": list(self.deliverables),
            "input_files": list(self.input_files),
            "git_commit": self.git_commit,
            "blind_review": self.blind_review,
            "reuse_thread": self.reuse_thread,
            "extra_rules": self.extra_rules,
            "destructive": bool(self.destructive),
            "resume_from_attempt": self.resume_from_attempt,
            "extra_instruction": self.extra_instruction,
        }
        if self.allow_network:
            canonical["allow_network"] = True
        if self.web_search:
            canonical["web_search"] = self.web_search
        if self.allow_subagents:
            canonical["allow_subagents"] = True
        if self.extra_writable_roots:
            canonical["extra_writable_roots"] = list(self.extra_writable_roots)
        if self.extra_toml_file:
            canonical["extra_toml_file"] = self.extra_toml_file
        raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, resolve_cwd: bool = True) -> "TaskSpec":
        if not isinstance(data, dict):
            raise ValueError("TaskSpec payload must be a JSON object")
        if any(not isinstance(k, str) for k in data.keys()):
            raise ValueError("TaskSpec keys must be strings")
        unknown = sorted(k for k in data.keys() if k not in VALID_TASK_SPEC_FIELDS)
        if unknown:
            valid_sorted = sorted(VALID_TASK_SPEC_FIELDS)
            details: list[str] = []
            for key in unknown:
                suggestion = _TASK_SPEC_FIELD_HINTS.get(key)
                if not suggestion:
                    norm = key.replace("-", "_")
                    if norm in VALID_TASK_SPEC_FIELDS:
                        suggestion = f"'{norm}'"
                    elif norm in _TASK_SPEC_FIELD_HINTS:
                        suggestion = _TASK_SPEC_FIELD_HINTS[norm]
                    else:
                        close = difflib.get_close_matches(key, valid_sorted, n=1, cutoff=0.6)
                        if close:
                            suggestion = f"'{close[0]}'"
                if suggestion:
                    details.append(f"{key!r} (did you mean {suggestion}?)")
                else:
                    details.append(repr(key))
            raise ValueError(
                f"Unknown TaskSpec field(s): {', '.join(details)}. "
                f"Valid fields: {', '.join(valid_sorted)}"
            )
        required_keys = ("project", "owner", "task_id", "attempt_id", "goal", "cwd")
        missing = [k for k in required_keys if k not in data or data[k] is None or not isinstance(data[k], str) or not data[k].strip()]
        if missing:
            raise ValueError(f"Missing or invalid required TaskSpec field(s): {', '.join(missing)}")

        def _str_tuple(field_name: str) -> tuple[str, ...]:
            raw_val = data.get(field_name, ())
            if raw_val is None:
                return ()
            if isinstance(raw_val, (str, bytes)) or not isinstance(raw_val, (list, tuple)):
                raise ValueError(f"{field_name} must be a list of strings")
            out: list[str] = []
            for item in raw_val:
                if not isinstance(item, str):
                    raise ValueError(f"{field_name} entries must be strings")
                out.append(item)
            return tuple(out)

        def _float_val(field_name: str, default: float) -> float:
            val = data.get(field_name, default)
            if isinstance(val, bool):
                raise ValueError(f"{field_name} must be a number")
            try:
                return float(val)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{field_name} must be a number") from exc

        def _int_val(field_name: str, default: int) -> int:
            val = data.get(field_name, default)
            if isinstance(val, (bool, float)):
                raise ValueError(f"{field_name} must be an integer")
            try:
                return int(val)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{field_name} must be an integer") from exc

        def _bool_val(field_name: str, default: bool) -> bool:
            val = data.get(field_name, default)
            if val is None:
                return default
            if not isinstance(val, bool):
                raise ValueError(f"{field_name} must be a boolean")
            return val

        def _str_val(field_name: str, default: str = "") -> str:
            val = data.get(field_name, default)
            if val is None:
                return default
            if not isinstance(val, str):
                raise ValueError(f"{field_name} must be a string")
            return val

        spec = cls(
            project=data["project"],
            owner=data["owner"],
            task_id=data["task_id"],
            attempt_id=data["attempt_id"],
            goal=data["goal"],
            cwd=data["cwd"],
            sandbox=_str_val("sandbox", "read-only"),
            approval=_str_val("approval", "never"),
            model=data.get("model"),
            effort=_str_val("effort", "low"),
            timeout_s=_float_val("timeout_s", 600.0),
            acceptance=_str_val("acceptance", ""),
            deliverables=_str_tuple("deliverables"),
            input_files=_str_tuple("input_files"),
            git_commit=_str_val("git_commit", ""),
            blind_review=_bool_val("blind_review", False),
            reuse_thread=_bool_val("reuse_thread", False),
            max_steer_wait_s=_float_val("max_steer_wait_s", 8.0),
            extra_rules=_str_val("extra_rules", ""),
            destructive=_bool_val("destructive", False) if "destructive" in data else None,
            summary_max_bytes=_int_val("summary_max_bytes", 1536),
            resume_from_attempt=_str_val("resume_from_attempt", ""),
            resume_thread_id=_str_val("resume_thread_id", ""),
            extra_instruction=_str_val("extra_instruction", ""),
            force_resume=_bool_val("force_resume", False),
            allow_network=_bool_val("allow_network", False),
            web_search=_str_val("web_search", ""),
            allow_subagents=_bool_val("allow_subagents", False),
            extra_writable_roots=_str_tuple("extra_writable_roots"),
            extra_toml_file=_str_val("extra_toml_file", ""),
            schema_version=_str_val("schema_version", SCHEMA_VERSION),
            _resolve_cwd=resolve_cwd,
        )
        # Historical records keep their original digest even when paths or policy change.
        # run_task always validates the live scope again, including on resume.
        spec.validate(check_paths=resolve_cwd)
        return spec


VALID_TASK_SPEC_FIELDS: frozenset[str] = frozenset(f.name for f in fields(TaskSpec))
_TASK_SPEC_FIELD_HINTS: dict[str, str] = {
    "deliverable": "'deliverables'",
    "input_file": "'input_files'",
    "from_attempt": "'resume_from_attempt' or `dispatch resume --from-attempt`",
    "new_attempt_id": "'attempt_id' or `dispatch resume --new-attempt-id`",
    "timeout": "'timeout_s'",
    "max_steer_wait": "'max_steer_wait_s'",
    "writable_root": "'extra_writable_roots'",
    "writable_roots": "'extra_writable_roots'",
    "network": "'allow_network'",
    "subagents": "'allow_subagents'",
    "extra_toml": "'extra_toml_file'",
}


def _skip_ws_and_comments(text: str, i: int) -> int:
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
            continue
        if ch == "/" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "/":
                nl = text.find("\n", i + 2)
                i = n if nl < 0 else nl + 1
                continue
            if nxt == "*":
                end = text.find("*/", i + 2)
                i = n if end < 0 else end + 2
                continue
        break
    return i


def _scan_top_level_object_keys(
    text: str,
    start: int,
    decoder: json.JSONDecoder,
) -> tuple[set[str], str | None]:
    """Scan top-level JSON keys of a damaged/truncated object starting at text[start] == '{'."""
    keys: set[str] = set()
    n = len(text)
    if start >= n or text[start] != "{":
        return keys, None
    i = start + 1
    while i < n:
        i = _skip_ws_and_comments(text, i)
        if i >= n or text[i] == "}":
            return keys, None
        if text[i] != '"':
            return keys, None
        try:
            key, i = decoder.raw_decode(text, i)
        except json.JSONDecodeError:
            first_line = text[i + 1 :].split("\n", 1)[0].rstrip("\r")
            if '"' not in first_line:
                prefix = first_line.split("\\", 1)[0]
                return keys, prefix
            return keys, None
        if not isinstance(key, str):
            return keys, None
        keys.add(key)
        i = _skip_ws_and_comments(text, i)
        if i >= n or text[i] != ":":
            return keys, None
        i = _skip_ws_and_comments(text, i + 1)
        if i >= n:
            return keys, None
        try:
            _, i = decoder.raw_decode(text, i)
        except (json.JSONDecodeError, ValueError):
            return keys, None
        i = _skip_ws_and_comments(text, i)
        if i >= n or text[i] != ",":
            return keys, None
        i += 1
    return keys, None


def _damaged_object_has_top_level_verdict_key(text: str, start: int, decoder: json.JSONDecoder) -> bool:
    """Fallback scan for a top-level 'worker_verdict' key in a syntax-damaged JSON object."""
    n = len(text)
    if start >= n or text[start] != "{":
        return False
    brace_depth = 1
    bracket_depth = 0
    i = start + 1
    while i < n and brace_depth > 0:
        i = _skip_ws_and_comments(text, i)
        if i >= n:
            return False
        ch = text[i]
        if ch == '"':
            try:
                val, nxt = decoder.raw_decode(text, i)
            except json.JSONDecodeError:
                return False
            if brace_depth == 1 and bracket_depth == 0 and val == "worker_verdict":
                after = _skip_ws_and_comments(text, nxt)
                if after >= n or text[after] == ":":
                    return True
            i = nxt
            continue
        if ch == "{":
            brace_depth += 1
        elif ch == "}":
            brace_depth -= 1
        elif ch == "[":
            bracket_depth += 1
        elif ch == "]":
            if bracket_depth > 0:
                bracket_depth -= 1
        i += 1
    return False


def _is_verdict_like_object(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if "worker_verdict" in obj:
        return True
    return {"summary", "evidence", "key_findings"} <= set(obj.keys())


def _looks_like_damaged_verdict(keys: set[str], partial_key: str | None) -> bool:
    if "worker_verdict" in keys:
        return True
    if not keys <= _VERDICT_SCHEMA_KEYS:
        return False
    if keys & _VERDICT_SCHEMA_KEYS:
        return True
    if partial_key and any(k.startswith(partial_key) for k in _VERDICT_SCHEMA_KEYS):
        return True
    return False


def _has_trailing_verdict_revision(after_fence: str, decoder: json.JSONDecoder) -> bool:
    plain_decoder = json.JSONDecoder()
    pos = 0
    n = len(after_fence)
    while pos < n:
        brace = after_fence.find("{", pos)
        bracket = after_fence.find("[", pos)
        if brace < 0 and bracket < 0:
            return False
        if bracket >= 0 and (brace < 0 or bracket < brace):
            try:
                val, end_i = decoder.raw_decode(after_fence, bracket)
            except json.JSONDecodeError:
                pos = bracket + 1
                continue
            except ValueError:
                try:
                    val, end_i = plain_decoder.raw_decode(after_fence, bracket)
                except json.JSONDecodeError:
                    pos = bracket + 1
                    continue
            if isinstance(val, list):
                pos = end_i
                continue
            pos = bracket + 1
            continue
        try:
            obj, end_i = decoder.raw_decode(after_fence, brace)
        except json.JSONDecodeError:
            keys, partial_key = _scan_top_level_object_keys(after_fence, brace, decoder)
            if _looks_like_damaged_verdict(keys, partial_key) or _damaged_object_has_top_level_verdict_key(
                after_fence, brace, decoder
            ):
                return True
            pos = brace + 1
            continue
        except ValueError:
            try:
                plain_obj, plain_end = plain_decoder.raw_decode(after_fence, brace)
            except json.JSONDecodeError:
                return True
            if _is_verdict_like_object(plain_obj):
                return True
            pos = plain_end
            continue
        if _is_verdict_like_object(obj):
            return True
        pos = end_i
    return False


def parse_worker_structured_output(text: str) -> dict[str, Any]:
    """Strictly parse worker structured JSON against WORKER_OUTPUT_SCHEMA; never defaults to PASS on failure."""
    raw = (text or "").strip()
    decoder = json.JSONDecoder(object_pairs_hook=unique_json_object)
    candidate = None
    if raw.startswith("{") and raw.endswith("}"):
        try:
            candidate = decoder.decode(raw)
        except json.JSONDecodeError:
            pass
        except ValueError:
            candidate = {}  # Ambiguous object: do not search its contents for another verdict.
    if candidate is None:
        for m in reversed(list(_FENCE_JSON_OPEN.finditer(raw))):
            fence = m.group(1)
            try:
                obj, end_idx = decoder.raw_decode(raw, m.end())
            except json.JSONDecodeError:
                keys, partial_key = _scan_top_level_object_keys(raw, m.end(), decoder)
                if _looks_like_damaged_verdict(keys, partial_key) or _damaged_object_has_top_level_verdict_key(
                    raw, m.end(), decoder
                ):
                    break  # Damaged final verdict revision must never fall back to an earlier PASS.
                continue
            except ValueError:
                break  # Never substitute an earlier PASS for a duplicate-key result.
            if not _is_verdict_like_object(obj):
                continue
            stripped_tail = raw[end_idx:].lstrip()
            if stripped_tail.startswith(fence):
                after_fence = stripped_tail[len(fence) :]
                if _has_trailing_verdict_revision(after_fence, decoder):
                    break  # Unfenced verdict revision (valid or damaged) after an earlier fenced PASS.
                candidate = obj
            # Whether closed or unclosed, the latest verdict block is authoritative; never fall back.
            break
    expected_keys = _VERDICT_SCHEMA_KEYS
    if not isinstance(candidate, dict) or set(candidate.keys()) != expected_keys:
        return {
            "parsed": False,
            "worker_verdict": "INCOMPLETE",
            "summary": raw,
            "evidence": [],
            "key_findings": [],
        }
    raw_verdict = candidate.get("worker_verdict")
    summary = candidate.get("summary")
    raw_ev = candidate.get("evidence")
    raw_find = candidate.get("key_findings")
    valid = (
        isinstance(raw_verdict, str)
        and raw_verdict in VALID_VERDICTS
        and isinstance(summary, str)
        and bool(summary.strip())
        and isinstance(raw_ev, list)
        and all(isinstance(x, str) for x in raw_ev)
        and isinstance(raw_find, list)
        and all(isinstance(x, str) for x in raw_find)
    )
    if not valid:
        fallback_summary = summary.strip() if isinstance(summary, str) and summary.strip() else raw
        return {
            "parsed": False,
            "worker_verdict": "INCOMPLETE",
            "summary": fallback_summary,
            "evidence": [],
            "key_findings": [],
        }
    return {
        "parsed": True,
        "worker_verdict": raw_verdict,
        "summary": summary.strip(),
        "evidence": list(raw_ev),
        "key_findings": list(raw_find),
    }


def build_receipt(
    result: dict[str, Any],
    *,
    summary_max_bytes: int = 1536,
    max_receipt_bytes: int = 4096,
) -> dict[str, Any]:
    """Build compact tiered stdout receipt capped at max_receipt_bytes (full data at result_path)."""
    raw_summary = result.get("summary")
    summary_text = raw_summary if isinstance(raw_summary, str) else ""
    clipped = clip_utf8(summary_text, max(256, min(summary_max_bytes, 2048)))
    def _safe_list(key: str) -> list[Any]:
        v = result.get(key)
        return list(v) if isinstance(v, list) else []

    receipt: dict[str, Any] = {
        "event": "finished",
        "schema_version": SCHEMA_VERSION,
        "task_id": result["task_id"],
        "attempt_id": result["attempt_id"],
        "owner": result.get("owner", ""),
        "thread_id": result.get("thread_id"),
        "turn_id": result.get("turn_id"),
        "status": result["status"],
        "worker_verdict": result["worker_verdict"],
        "summary": clipped,
        "summary_truncated": len(clipped.encode("utf-8")) < len(summary_text.encode("utf-8")),
        "receipt_truncated": False,
        "evidence": _safe_list("evidence"),
        "missing_deliverables": _safe_list("missing_deliverables"),
        "ambiguous_deliverables": _safe_list("ambiguous_deliverables"),
        "prior_verified_deliverables": _safe_list("prior_verified_deliverables"),
        "result_path": result.get("result_path", ""),
        "usage": result.get("usage"),
        "usage_incomplete": bool(result.get("usage_incomplete", False)),
        "steers_received": _safe_list("steers_received"),
        "elapsed_s": result.get("elapsed_s"),
        "error": result.get("error"),
        "process_cleanup": result.get("process_cleanup"),
    }
    excluded_inputs = _safe_list("excluded_input_files")
    if excluded_inputs:
        receipt["excluded_input_files"] = excluded_inputs
    unresolved_ev = _safe_list("unresolved_evidence")
    if unresolved_ev:
        receipt["unresolved_evidence_count"] = len(unresolved_ev)
    uncertain_st = _safe_list("uncertain_steers")
    if uncertain_st:
        receipt["uncertain_steers_count"] = len(uncertain_st)
    perms = result.get("permissions")
    if isinstance(perms, dict):
        if perms.get("allow_network"):
            receipt["allow_network"] = True
        if perms.get("allow_subagents"):
            receipt["allow_subagents"] = True
    mi = result.get("model_info")
    if isinstance(mi, dict):
        if mi.get("requested_model") is not None:
            receipt["requested_model"] = mi["requested_model"]
        receipt["requested_effort"] = mi.get("requested_effort", "unknown")
        receipt["observed_model"] = mi.get("observed_model", "unknown")
        receipt["resolved_effort"] = mi.get("resolved_effort", "unknown")
        receipt["allow_subagents"] = bool(mi.get("allow_subagents", False))
        spawned_n = int(mi.get("spawned_subagent_count") or 0)
        receipt["spawned_subagent_count"] = spawned_n
        receipt["parallel_delegated"] = bool(mi.get("parallel_delegated", False))
        if spawned_n > 0:
            if result.get("root_usage") is not None:
                receipt["root_usage"] = result.get("root_usage")
            if result.get("subagent_usage") is not None:
                receipt["subagent_usage"] = result.get("subagent_usage")

    budget = max(1024, int(max_receipt_bytes))

    def _encoded_len() -> int:
        return len(json.dumps(receipt, ensure_ascii=False).encode("utf-8"))

    if _encoded_len() <= budget:
        return receipt

    receipt["receipt_truncated"] = True

    if receipt["steers_received"]:
        receipt["steers_received_count"] = len(receipt["steers_received"])
        receipt["steers_received"] = []
        if _encoded_len() <= budget:
            return receipt

    if receipt["error"] is not None:
        if not isinstance(receipt["error"], str):
            err_serialized = json.dumps(receipt["error"], ensure_ascii=False, separators=(",", ":"))
            receipt["error"] = clip_utf8(err_serialized, 256)
            if _encoded_len() <= budget:
                return receipt
        elif len(receipt["error"].encode("utf-8")) > 256:
            receipt["error"] = clip_utf8(receipt["error"], 256)
            if _encoded_len() <= budget:
                return receipt

    if receipt["evidence"]:
        total_ev = len(receipt["evidence"])
        kept_ev = [e for e in receipt["evidence"] if isinstance(e, dict) and e.get("required")]
        if len(kept_ev) < total_ev:
            receipt["evidence"] = kept_ev
            receipt["evidence_omitted_count"] = total_ev - len(kept_ev)
            if _encoded_len() <= budget:
                return receipt
        while receipt["evidence"] and _encoded_len() > budget:
            receipt["evidence"].pop()
            receipt["evidence_omitted_count"] = total_ev - len(receipt["evidence"])
        if _encoded_len() <= budget:
            return receipt

    if receipt["prior_verified_deliverables"]:
        total_prior = len(receipt["prior_verified_deliverables"])
        while receipt["prior_verified_deliverables"] and _encoded_len() > budget:
            receipt["prior_verified_deliverables"].pop()
            receipt["prior_verified_omitted_count"] = total_prior - len(receipt["prior_verified_deliverables"])
        if _encoded_len() <= budget:
            return receipt

    if len(receipt["summary"].encode("utf-8")) > 256:
        receipt["summary"] = clip_utf8(receipt["summary"], 256)
        receipt["summary_truncated"] = True
        if _encoded_len() <= budget:
            return receipt

    for field_name in ("ambiguous_deliverables", "missing_deliverables", "excluded_input_files"):
        items = receipt.get(field_name)
        if isinstance(items, list) and items and _encoded_len() > budget:
            receipt[f"{field_name}_count"] = len(items)
            while items and _encoded_len() > budget:
                items.pop()
            if _encoded_len() <= budget:
                return receipt

    if _encoded_len() > budget and isinstance(receipt.get("process_cleanup"), dict):
        pc = receipt["process_cleanup"]
        compact_pc = {k: pc[k] for k in ("status", "cleanup_verified") if k in pc}
        if compact_pc != pc:
            receipt["process_cleanup"] = compact_pc
            if _encoded_len() <= budget:
                return receipt

    if _encoded_len() > budget and receipt.get("usage") is not None:
        receipt["usage"] = None
        receipt.pop("root_usage", None)
        receipt.pop("subagent_usage", None)
        if _encoded_len() <= budget:
            return receipt

    if _encoded_len() > budget and receipt.get("error") is not None:
        if isinstance(receipt["error"], str) and receipt["error"]:
            overflow = _encoded_len() - budget
            cur_bytes = len(receipt["error"].encode("utf-8"))
            receipt["error"] = clip_utf8(receipt["error"], max(0, cur_bytes - overflow))
        if _encoded_len() > budget:
            receipt["error"] = None
        if _encoded_len() <= budget:
            return receipt

    if _encoded_len() > budget and receipt["summary"]:
        overflow = _encoded_len() - budget
        cur_bytes = len(receipt["summary"].encode("utf-8"))
        receipt["summary"] = clip_utf8(receipt["summary"], max(0, cur_bytes - overflow))
        receipt["summary_truncated"] = True
        if _encoded_len() > budget:
            receipt["summary"] = ""
        if _encoded_len() <= budget:
            return receipt

    if _encoded_len() > budget:
        for opt_key in (
            "steers_received",
            "evidence",
            "prior_verified_deliverables",
            "excluded_input_files",
            "unresolved_evidence_count",
            "ambiguous_deliverables",
            "missing_deliverables",
            "root_usage",
            "subagent_usage",
            "usage",
            "observed_model",
            "resolved_effort",
            "requested_model",
            "requested_effort",
            "spawned_subagent_count",
            "parallel_delegated",
            "allow_subagents",
            "allow_network",
            "thread_id",
            "turn_id",
            "elapsed_s",
            "error",
            "process_cleanup",
            "summary_truncated",
        ):
            if opt_key in receipt:
                receipt.pop(opt_key, None)
                if _encoded_len() <= budget:
                    return receipt

    if _encoded_len() > budget and "owner" in receipt:
        receipt.pop("owner", None)
        if _encoded_len() <= budget:
            return receipt

    if _encoded_len() > budget and isinstance(receipt.get("result_path"), str) and receipt["result_path"]:
        receipt["result_path_truncated"] = True
        overflow = _encoded_len() - budget
        cur_bytes = len(receipt["result_path"].encode("utf-8"))
        receipt["result_path"] = clip_utf8(receipt["result_path"], max(0, cur_bytes - overflow))
        while receipt["result_path"] and _encoded_len() > budget:
            cur_bytes = len(receipt["result_path"].encode("utf-8"))
            receipt["result_path"] = clip_utf8(receipt["result_path"], max(0, cur_bytes - (_encoded_len() - budget)))
        if _encoded_len() <= budget:
            return receipt

    for hard_key in ("task_id", "attempt_id"):
        if _encoded_len() > budget and isinstance(receipt.get(hard_key), str) and receipt[hard_key]:
            while receipt[hard_key] and _encoded_len() > budget:
                cur_bytes = len(receipt[hard_key].encode("utf-8"))
                receipt[hard_key] = clip_utf8(receipt[hard_key], max(0, cur_bytes - (_encoded_len() - budget)))
            if _encoded_len() <= budget:
                return receipt

    return receipt
