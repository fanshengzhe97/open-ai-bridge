"""Local diagnostics. Never include titles, questions or answers."""
from datetime import datetime, timezone
import json
import sqlite3

from . import bookmarks, compatibility, index, scope, skill_links, turns
from .binding import LegacyBinding, Pair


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
                        "task_started", "task_complete", "turn_aborted", "thread_rolled_back", "context_compacted"):
                    return p["type"]
            elif (type(row.get("step_index")) is int and row["step_index"] < src.step_count
                  and row.get("type") in ("USER_INPUT", "PLANNER_RESPONSE", "ERROR_MESSAGE", "SYSTEM_MESSAGE", "CHECKPOINT")):
                return row["type"]
    return "unknown"


def status(pair):
    result = {}
    for provider, item in pair.ends.items():
        row = dict(id=item["session"], since=item["at"], include_current=item["include"],
                   backfilled=len(item.get("backfill", [])),
                   binding_history=item.get("history", False),
                   workers=bool(item.get("worker_grant")),
                   last_delivered=pair.read.get(provider, {}).get("at"))
        if provider in pair.state.get("offers", {}):
            row["preview_pending"] = True
        if pair.read.get(provider, {}).get("gap"):
            row["has_omissions"] = True
        try:
            src = pair.verified(provider)
            row["independent_history"] = pair.project.accepts(src)
            row["history_including_future"] = row["binding_history"] or row["independent_history"]
            row["last_event"] = _last_event(src)
            row["log_updated"] = datetime.fromtimestamp(src.path.stat().st_mtime, timezone.utc).isoformat()
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            row["unavailable"] = True
        result[provider] = row
    unavailable = any(s.get("unavailable") for s in result.values())
    return dict(project=pair.project.name, bindings=result, ready=len(result) == 2 and not unavailable,
                next_step="有绑定不可用，请先核对 doctor --probe。" if unavailable else pair.next_step())


def check(project, repository, home, *, probe=False):
    active = project
    if probe:
        try:
            active = Pair(project).search_project()
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            active = None
    reports = compatibility.layouts(active or project)
    busy = False
    errors = [k for k, v in reports.items() if v["status"] in ("incompatible", "newer_state", "unknown_history_mode")
              or v.get("unsafe_routing")]
    try:
        pair = Pair(project)
        state = status(pair)
        if probe and state["ready"]:
            for provider, endpoint in pair.ends.items():
                try:
                    turns.read(pair.verified(provider), project, endpoint, pair.read.get(provider))
                except turns.GrowingLog:
                    busy = True
                    state["bindings"][provider]["probe_busy"] = True
                except (OSError, ValueError, RuntimeError, sqlite3.Error):
                    errors.append("binding_" + provider)
    except LegacyBinding as exc:
        state = dict(ready=False, next_step=str(exc))
        errors.append("legacy_binding")
    except (OSError, ValueError, RuntimeError):
        state = dict(ready=False)
        errors.append("binding.json")
    if any(x.get("unavailable") for x in state.get("bindings", {}).values()):
        errors.append("unavailable_binding")
    cache = "absent"
    if (project.directory / "index.sqlite3").exists():
        try:
            with index._open(Pair(project).search_project()):
                cache = "current_policy"
        except (OSError, ValueError, sqlite3.Error):
            cache = "needs_refresh"
    marks = {"granted": len(project.bookmarks)}
    probes = {}
    if probe:
        if active is None:
            errors.append("binding_history")
        probes = {p: compatibility.probe(active or project, p) for p in scope.READERS}
        errors.extend(k for k, v in probes.items() if v["status"] not in ("ok", "empty", "review"))
        reasons = {}
        marks["verified"] = 0
        try:
            for sid, bound in bookmarks.resolve(project, diagnostics=reasons).items():
                try:
                    marks["verified"] += len(bookmarks.records(project, bound, bookmarks.refs(project, sid))[1])
                except (OSError, ValueError):
                    reasons[sid] = "unavailable"
        except (OSError, ValueError, sqlite3.Error):
            reasons = dict.fromkeys(project.bookmarked, "unavailable")
        marks.update(bookmarks.unverified(project, reasons, marks["verified"]))
        errors.extend(k + "_bookmarks" for k in ("inactive", "unavailable") if k in marks)
    skill = repository / "skills/ai-bridge/SKILL.md"
    skills = {k: skill_links.entry_state(k, home / root / "ai-bridge", skill)
              for k, root in skill_links.ROOTS.items()}
    dispatch_skill = repository / "skills/codex-dispatch/SKILL.md"
    dispatch_state = skill_links.entry_state(
        "antigravity", home / skill_links.ROOTS["antigravity"] / "codex-dispatch", dispatch_skill
    )
    if dispatch_skill.exists() or dispatch_state != "absent":
        skills["codex-dispatch"] = dispatch_state
    if busy and not errors:
        state["next_step"] = "日志正在写入，本次核验未完成。请稍后重试 doctor --probe。"
    review = (busy or marks.get("busy") or marks.get("missing") or cache == "needs_refresh"
              or any(v["status"] == "review" for v in probes.values())
              or any(v["status"] != "ok" for v in reports.values()))
    notices = []
    if marks.get("missing"):
        n = sum(v == "missing" for v in reasons.values())
        notices.append(f"{marks['missing']} 条历史引用缺少原会话，涉及 {n} 个来源。"
                       "已排除出检索，保留引用。恢复原会话和完整日志后可重新核验。")
    if marks.get("unavailable"):
        n = sum(v == "unavailable" for v in reasons.values())
        notices.append(f"{marks['unavailable']} 条历史引用暂不可用，涉及 {n} 个来源。"
                       "请核对原聊天、摘要库及完整日志是否仍在。已保留授权。")
    if notices:
        state["bookmark_notice"] = "".join(notices) + "配对状态见 ready。"
    return dict(status="error" if errors else "review" if review else "ok", errors=errors,
                compatibility=reports, parser_probe=probes, bookmarks=marks, cache=cache,
                skills=skills, **state)
