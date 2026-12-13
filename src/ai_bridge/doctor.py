"""Local diagnostics. Never include titles, questions or answers."""
from datetime import datetime, timezone
import json
import sqlite3

from . import bookmarks, compatibility, index, scope, skill_links, turns
from .binding import Pair


def _last_event(src):
    """Report the last observed lifecycle event, never infer current liveness."""
    with src.path.open("rb") as stream:
        stream.seek(max(0, src.path.stat().st_size - 65536))
        for line in reversed(stream.read().split(b"\n")[:-1]):
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            if src.provider == "codex":
                p = row.get("payload")
                if row.get("type") == "event_msg" and isinstance(p, dict) and p.get("type") in (
                        "task_started", "task_complete", "turn_aborted", "thread_rolled_back"):
                    return p["type"]
            elif (type(row.get("step_index")) is int and row["step_index"] < src.step_count
                  and row.get("type") in ("USER_INPUT", "PLANNER_RESPONSE", "ERROR_MESSAGE", "SYSTEM_MESSAGE")):
                return row["type"]
    return "unknown"


def status(pair):
    result = {}
    for provider, item in pair.ends.items():
        row = dict(id=item["session"], since=item["at"], include_current=item["include"],
                   last_delivered=pair.read.get(provider, {}).get("at"))
        try:
            src = pair.verified(provider)
            row["history_including_future"] = pair.project.accepts(src)
            row["last_event"] = _last_event(src)
            row["log_updated"] = datetime.fromtimestamp(src.path.stat().st_mtime, timezone.utc).isoformat()
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            row["unavailable"] = True
        result[provider] = row
    return dict(project=pair.project.name, bindings=result, ready=len(result) == 2
                and not any(s.get("unavailable") for s in result.values()))


def check(project, repository, home, *, probe=False):
    reports = compatibility.layouts(project)
    errors = [k for k, v in reports.items() if v["status"] in ("incompatible", "newer_state", "unknown_history_mode")
              or v.get("unsafe_routing")]
    try:
        pair = Pair(project)
        state = status(pair)
        if probe and state["ready"]:
            for provider, endpoint in pair.ends.items():
                try:
                    turns.read(pair.verified(provider), project.roots, endpoint, pair.read.get(provider))
                except (OSError, ValueError, RuntimeError, sqlite3.Error):
                    errors.append("binding_" + provider)
    except (OSError, ValueError, RuntimeError):
        state = dict(ready=False)
        errors.append("binding.json")
    if any(x.get("unavailable") for x in state.get("bindings", {}).values()):
        errors.append("unavailable_binding")
    cache = "absent"
    if (project.directory / "index.sqlite3").exists():
        try:
            with index._open(project):
                cache = "current_policy"
        except (OSError, ValueError, sqlite3.Error):
            cache = "needs_refresh"
    marks = {"granted": len(project.bookmarks)}
    probes = {}
    if probe:
        probes = {p: compatibility.probe(project, p) for p in scope.READERS}
        errors.extend(k for k, v in probes.items() if v["status"] not in ("ok", "empty", "review"))
        try:
            marks["verified"] = sum(len(bookmarks.records(
                project, b, bookmarks.refs(project, sid))[1]) for sid, b in bookmarks.resolve(project).items())
            if marks["verified"] != marks["granted"]:
                errors.append("inactive_bookmarks")
        except (OSError, ValueError, sqlite3.Error):
            errors.append("bookmarks")
    skill = repository / "skills/ai-bridge/SKILL.md"
    skills = {k: skill_links.entry_state(k, home / root / "ai-bridge", skill)
              for k, root in skill_links.ROOTS.items()}
    review = (cache == "needs_refresh" or any(v["status"] == "review" for v in probes.values())
              or any(v["status"] != "ok" for v in reports.values()))
    return dict(status="error" if errors else "review" if review else "ok", errors=errors,
                compatibility=reports, parser_probe=probes, bookmarks=marks, cache=cache,
                skills=skills, **state)
