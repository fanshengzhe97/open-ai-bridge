"""One active pair per project. Native logs and static grants never change here."""
from datetime import datetime, timezone
from dataclasses import replace
from functools import partial
import hashlib
from itertools import chain
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import sys
import unicodedata

from . import __version__, excerpts, media, scope, store, turns
from .adapters import antigravity, codex, current, rollout, snapshot
from .model import PEER
from .path_identity import _has_symlink, canonical_alias_path, same_alias_path
from .privacy import clip

_ENV = {"codex": "CODEX_THREAD_ID", "antigravity": "ANTIGRAVITY_CONVERSATION_ID"}
_INVALID = "绑定记录无效，请用 doctor 核对本机状态和备份"
_RECIPIENT_BUSY = "本端日志正在写入，暂时无法核实工作区，请重试"
_RANGE = re.compile(r"br[0-9a-f]{1,16}(?:-[0-9a-f]{1,16}){3}\.[0-9a-f]{24}")
_CITE = re.compile(r"b([ca])([qad])(h?)\.[0-9a-f]{16}")
_MEDIA_REF = re.compile(r"bm([ca])([hl]?)([0-9]{1,3})\.([0-9a-f]{24})(?:_([0-9a-f]{16}))?")
GAP_HINT = "按需发 #tb 补读，新增进度不变。"
HISTORY_HINT = "历史节选可查，可能已单独读过。"
# The 256 KiB binding file can hold two committed and two tentative
# cursors. Leave at least 64 KiB for their envelopes, binding pins and notes.
_GAP_BYTES = 48 * 1024
PAGE_BYTES = 12 * 1024  # Escaped JSON including the envelope, counted pre-emission.
SYNC_TIERS = (8192, 12288, 16384)


class _PreviewFull(ValueError):
    """Only a byte-limit failure can be retried with a smaller directory."""


def actor(manual=None):
    active = [(k, os.environ[v]) for k, v in _ENV.items() if os.environ.get(v)]
    if manual:
        kind, _, sid = manual.partition("@wsl:")
        if kind not in _ENV or not sid or active and (kind, sid) not in active:
            raise ValueError("所选会话与客户端身份不符")
        return kind, sid
    if len(active) > 1:
        raise ValueError("同时检测到两个客户端，请用 --as 明确指定当前会话")
    return active[0] if active else None


def _point(value):
    return (isinstance(value, list) and len(value) == 4 and
            all(type(n) is int and lo <= n < 2**63 for n, lo in zip(value, (0, 0, -1)))
            and isinstance(value[3], str) and re.fullmatch("[a-f0-9]{32}", value[3]))


def _pins_valid(endpoint):
    pins = endpoint.get("backfill", [])
    if not isinstance(pins, list):
        return False
    limit = endpoint.get("backfill_limit", len(pins))
    if type(limit) is not int or not len(pins) <= limit <= 20 or (limit and endpoint["include"]):
        return False
    if "at_bind" in endpoint:
        stats = endpoint["at_bind"]
        if (not endpoint["history"] or not isinstance(stats, dict)
                or stats.keys() != {"turns", "bytes", "pinned"}
                or not all(type(n) is int and 0 < n < 2**63 for n in stats.values())
                or not len(pins) == stats["pinned"] <= stats["turns"]):
            return False
    if "task_start" in endpoint:
        task = endpoint["task_start"]
        first = pins[0]["question"] if pins else endpoint["start"]
        if not _point(task) or task[2] != -1 or task[:2] >= first[:2]:
            return False
    previous = []
    for pin in pins:
        q, end = pin["question"], pin["end"]
        if (not _point(q) or not _point(end) or not re.fullmatch("[a-f0-9]{64}", pin["digest"])
                or not q[:2] < end[:2] or end[:2] <= previous):
            return False
        # Only Antigravity can deliver a later answer to an earlier task.
        # Keep Codex's non-overlapping task boundaries strict.
        if q[2] >= 0:
            if end[2] < 0 or q[:2] > endpoint["start"][:2]:
                return False
        elif (end[2] != -1 or previous >= q[:2]
              or not (end[:2] < endpoint["start"][:2] or q == endpoint["start"])):
            return False
        previous = end[:2]
    return True


def _hash(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def _page_size(row):
    # A later answer or sync can mark an earlier row provisional or
    # interleaved without changing its text. Reserve those labels up front
    # so a retry starts at the same character even across a continuation.
    return len(store.json_line(dict(row, progress=True, interleaved=True)).encode())


def _fragments(row, limit):
    """Keep whole turns together unless even one turn would overflow the tool."""
    parts = (row["request"], *row["answers"])
    if sum(len(p["text"]) for p in parts) <= limit and (size := _page_size(row)) <= limit:
        yield row, size
        return
    for i, part in enumerate(parts):
        text = part["text"]
        start = 0
        while start < len(text):
            item = dict(part, text="", offset=start)
            unit = dict(row, fragment=True, request={"text": ""} if i else item,
                        answers=[item] if i else [], refs=[row["refs"][0], row["refs"][i]] if i else row["refs"][:1])
            # Count JSON escapes as written, including line/paragraph separators.
            room = limit - _page_size(unit)
            low, high = 0, min(len(text) - start, room)
            n = high
            while low < high:
                if len(store.json_line(text[start:start+n]).encode()) - 2 <= room:
                    low = n
                else:
                    high = n - 1
                n = (low + high + 1) // 2
            if not low:
                raise ValueError("单批补读标记过长，进度不变，请分批核对")
            item["text"] = text[start:start+low]
            yield unit, _page_size(unit)
            start += low


def _bulk_page(source, rows, tag, page):
    """Count deterministic pages, retaining only the requested page's rows."""
    limit = PAGE_BYTES - 1024  # leave space for the envelope and compatibility notice
    pages, used, selected = 1, 0, []
    for row in rows:
        for part, size in _fragments(row, limit):
            if used + bool(used) + size > limit:
                pages += 1
                used = 0
            if pages == page:
                selected.append(part)
            used += bool(used) + size
    if not selected:
        raise ValueError("补读页码无效，进度不变")
    result = dict(read_only=True, status="ok", mode="fill", source=source,
                  page=page, pages=pages, parts=len(selected))
    if page < pages:
        result["next_range"] = f"{tag}.{page+1}"
    result["notice"] = "只读。逐页核对 parts 数量和 page_end，页码连续、无截断且末页 complete 为真才算读全。"
    return dict(result, turns=selected, page_end=page, complete=page == pages)


def _cursor(g):
    mark = dict(question=g.questions[0].point, answer=g.answers[-1].point, end=g.end.point,
                at=datetime.now(timezone.utc).isoformat())
    if g.interleaved or g.working or g.background or g.children or g.request.compacted or (
            g.continuation and g.end.point[2] >= 0):
        mark["revisit"] = True
    return mark


def _batches(groups):
    """Bound framing overhead without dropping late or multiple Antigravity replies."""
    for group in groups:
        if not group.deliverable or group.control:
            continue
        for i in range(0, len(group.answers), 8):
            part = group.answers[i:i+8]
            yield replace(group, answers=part, continuation=group.continuation or bool(i),
                          end=group.end if i+8 >= len(group.answers) else part[-1])


def _chain(digest, batches):
    """Fingerprint an open span incrementally. A later reply may join an earlier turn."""
    for g in batches:
        for a in g.answers:
            digest = _hash(digest, turns._pin(replace(g, answers=[a], end=a)))[:24]
    return digest


def _sample(older, *, crowded=False):
    # Divide the same space across more topics when long answers crowd out
    # entire turns. Never include reply text, tools or an unfiltered input.
    count = min(4 if crowded else 2, len(older))
    limit = min(60, 132 // count)
    indices = [i * (len(older) - 1) // max(1, count - 1) for i in range(count)]
    # When the full directory was too large, keep the number of a recent
    # correction. Use the same quotation signals, never the answer itself.
    if count >= 3:
        start = max(0, len(older) - excerpts.WINDOW)
        weight, idx = max((excerpts.anchor(g.answers[-1].text)[0], i)
                          for i, g in enumerate(older[start:], start))
        if weight > 1 and idx not in indices:
            pos = min(range(1, count-1), key=lambda p: abs(indices[p] - idx))
            indices[pos] = idx
    return [clip((f"{i+1} " if count >= 3 else "") +
                 " ".join(older[i].request.text[:60].partition("\n")[0].split()), limit)
            for i in indices]


def _activity(group):
    """Small, transient excerpts. No pending text is indexed, acknowledged or saved."""
    def excerpt(text, budget):
        flat = " ".join(text[:budget+1].split())
        if len(flat.encode()) > budget or len(text) > budget:
            return clip(flat, budget - 3) + "…"
        return flat
    question = group.questions[-1]
    if question.point[2] == -1 and not question.turn:
        return {}
    info = dict(label="进行中，非终答", at=question.at, request=excerpt(group.request.text, 216))
    if group.update:
        info.update(update_at=group.update.at, update=excerpt(group.update.text, 432))
    return info


def _bounds(ref):
    if not isinstance(ref, str) or not _RANGE.fullmatch(ref):
        raise ValueError("补读引用无效")
    bounds = [int(i, 16) for i in ref[2:].split(".")[0].split("-")]
    return [bounds[:2], bounds[2:]]


def _span_bounds(span):
    # 1.4.3 and coalesced ranges have only positions and the rolling digest.
    return _bounds(span["ref"]) if isinstance(span, dict) else span


def _clipped_pair(row):
    """A partial stage does not make the latest question and answer partial."""
    return "expand_ref" in row["request"] or "expand_ref" in row["answers"][-1]


def partial_batch(row):
    return bool(row.get("earlier_answers")) or any(
        "expand_ref" in part for part in (row["request"], *row["answers"]))


def preview_range(fields):
    """Describe only this delivery, in the same order as the numbered outline."""
    rows = fields.get("turns")
    if not rows or fields.get("mode") not in ("initial", "incremental", "catch_up"):
        return ""
    earlier = fields.get("omitted_earlier", 0)
    parts = [f"前{earlier}批未展开"] if earlier else []
    # The packer can shorten only the oldest included batch.
    first, last = earlier + 1, earlier + len(rows)
    if partial_batch(rows[0]):
        prior = rows[0].get("earlier_answers")
        parts.append(f"第{first}批略去{prior}条较早答复" if prior else f"第{first}批节选")
        first += 1
    if parts and first <= last:
        span = str(last) if first == last else f"{first}至{last}"
        parts.append(f"第{span}批完整")
    return "，".join(parts)


def _shown_size(part):
    return sum(len(part.get(k, "").encode()) for k in ("text", "tail", "middle_quote"))


def _valid_gap(gap, cursor):
    spans = gap["spans"]
    if not isinstance(spans, list) or not spans:
        return False
    previous = []
    for index, span in enumerate(spans):
        if isinstance(span, list) and (index >= 2 or index and isinstance(spans[index-1], dict)):
            return False
        bounds = _span_bounds(span)
        if not isinstance(bounds, list) or len(bounds) != 2:
            return False
        first, last = bounds
        if not all(isinstance(p, list) and len(p) == 2 and
                   all(type(n) is int and 0 <= n < 2**63 for n in p) for p in (first, last)):
            return False
        if not previous < first <= last <= cursor["answer"][:2]:
            return False
        if isinstance(span, dict) and "offsets" in span:
            offsets = span["offsets"]
            if (not isinstance(offsets, list) or not 2 <= len(offsets) <= 9
                    or not all(type(i) is int and 0 <= i < 2**63 for i in offsets)):
                return False
            if "stops" in span:
                stops = span["stops"]
                if (not isinstance(stops, list) or len(stops) != len(offsets) or stops[0] != 0
                        or not any(stops) or not all(type(i) is int and 0 <= i < 2**63 for i in stops)):
                    return False
        elif isinstance(span, dict) and "stops" in span:
            return False
        elif last == cursor["answer"][:2]:
            return False
        previous = last
    return re.fullmatch("[a-f0-9]{24}", gap["digest"])


def _origin_for(src, workspace: str) -> str:
    return _hash(scope.key(src), workspace, src.desktop_created,
                 src.pages[0].owner if src.pages else [],
                 str(rollout.logical(src.pages[0].path) if src.pages else src.path))


def _origin_workspace(workspace: str) -> str:
    if not workspace:
        return ""
    norm = scope.canonical(workspace)
    if not norm:
        return workspace
    if sys.platform == "darwin":
        return canonical_alias_path(norm)
    return norm


def _legacy_origin(src) -> str:
    return _origin_for(src, src.workspace)


def _origin(src) -> str:
    return _origin_for(src, _origin_workspace(src.workspace))


def _uri_variants(path_str: str) -> tuple[str, ...]:
    if not path_str or not path_str.startswith("/"):
        return ()
    try:
        uri = Path(path_str).as_uri()
    except ValueError:
        return ()
    out = [path_str, uri]
    if not uri.endswith("/"):
        out.append(uri + "/")
    if uri.startswith("file:///"):
        alt = "file://localhost/" + uri[len("file:///"):]
        out.append(alt)
        if not alt.endswith("/"):
            out.append(alt + "/")
    return tuple(out)


def _legacy_equivalent_origins(src) -> set[str]:
    workspaces = {src.workspace}
    if src.workspace:
        norm = scope.canonical(src.workspace)
        if norm:
            workspaces.update(_uri_variants(norm))
            if sys.platform == "darwin":
                canon = canonical_alias_path(norm)
                if canon and canon != norm:
                    workspaces.update(_uri_variants(canon))
                base = canon or norm
                if base and not _has_symlink(Path(base)):
                    base_path = Path(base)
                    for form in ("NFC", "NFD"):
                        alt = unicodedata.normalize(form, base)
                        if alt != base and same_alias_path(Path(alt), base_path):
                            workspaces.update(_uri_variants(alt))
    return {_origin_for(src, ws) for ws in workspaces}


def _version(src, *, observed=None):
    """Fingerprint the current chain, or the verified page versions a scan actually read."""
    def version(path, stop=None):
        st = path.lstat() if observed is None else observed[path]
        return str(path), stop, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
    return _hash(__version__, src.step_count, sorted(src.children),
                 [version(p.path, p.end) for p in src.pages] or [version(src.path)])


def _check_recipient(src, project, start):
    """A Codex rollout can change workspaces without changing its native head."""
    # The hook, CLI routing and final read can verify the same active chat.
    # Reuse only within this request, and only for the same files and scope.
    cache = snapshot.header_cache()
    key = (src, project.roots, project.foreign_roots, tuple(start))
    # Preserve the sealed prefix outside the bound range. For pages in
    # range, scan replaces these stamps when each page is actually opened.
    observed = {page.path: page.path.lstat() for page in turns._pages(src)}
    version = _version(src, observed=observed)
    if cache is not None and key in cache and cache[key][0] == version:
        return cache[key][1]
    try:
        # One bounded retry loop for both an append during the scan and one
        # just after it. Never accept or cache a changing workspace boundary.
        for _ in range(turns.READ_ATTEMPTS):
            try:
                boundaries, pending = turns.scan(src, project, start, routing_only=True,
                                                 compactions=False, attempts=1, observed=observed)
            except turns.GrowingLog:
                continue
            version = _version(src, observed=observed)
            if not pending and version == _version(src):
                break
        else:
            raise ValueError(_RECIPIENT_BUSY)
    except turns.Superseded:
        raise ValueError("本端绑定起点已失效，请核对后重新绑定") from None
    task = boundaries.pop().point if boundaries and boundaries[-1].kind == "checked" else None
    if cache is not None:
        cache[key] = version, task
    return task


def check_other_bindings(entries, project, targets):
    for _, other in entries:
        if other.name != project:
            for provider, item in Pair(other).ends.items():
                if f"{provider}@wsl:{item['session']}" in targets:
                    raise ValueError("此会话已绑定其他项目，请先解绑")


class LegacyBinding(ValueError):
    """The first public release used a different history and access model."""

    message = ("旧版 v1.1 绑定不能直接升级。请保留原数据，先用 -p PROJECT doctor 核对项目，再按升级指南单独重新绑定。"
               " Legacy v1 binding. Back up first and rebind per docs/configuration.md#upgrade-and-rollback")


def _bind_command(project, options):
    """Use this checkout or installed console script, even outside the current directory."""
    source = Path(__file__).resolve().parents[1]
    entry = source.parent / "ai-bridge" if source.name == "src" else Path(sys.argv[0])
    if entry.name == "ai-bridge" and entry.is_file():
        command = [str(entry.resolve())]
        if not os.access(entry, os.X_OK):
            command.insert(0, sys.executable)
    else:
        command = ["ai-bridge"]
    return shlex.join([*command, "bind", project, *options])


class Pair:
    def __init__(self, project):
        self.project = project
        self.codex_boundary = None
        self._migrated_origin = False
        self.path = project.directory / "binding.json"
        self.raw = store.read_private(self.path)
        self.state = (json.loads(self.raw) if self.raw is not None else
                      dict(version=3, project=project.name, ends={}, read={}))
        try:
            version = self.state.get("version") if isinstance(self.state, dict) else None
            if type(version) is int and version == 1:
                raise LegacyBinding(LegacyBinding.message)
            self.ends, self.read = self.state["ends"], self.state["read"]
            if (version != 3 or self.state["project"] != project.name
                    or not isinstance(self.state.get("retired", []), list)
                    or any(not re.fullmatch("[a-f0-9]{64}", value) for value in self.state.get("retired", []))
                    or any(not isinstance(self.state.get(k, {}), dict)
                           for k in ("checked", "requests", "offers"))
                    or not self.ends.keys() <= _ENV.keys() or not self.read.keys() <= self.ends.keys()):
                raise ValueError(_INVALID)
            # Retire legacy automatic-delivery and shared-memory keys without writing during read-only commands.
            for legacy_key in ("idle", "seen", "included", "compact"):
                self.state.pop(legacy_key, None)
            for provider, endpoint in self.ends.items():
                if (not _point(endpoint["start"]) or type(endpoint["include"]) is not bool
                        or type(endpoint["history"]) is not bool
                        or "worker_grant" in endpoint and (not endpoint["history"] or
                            not re.fullmatch("[a-f0-9]{24}", endpoint["worker_grant"]))
                        or not _pins_valid(endpoint)
                        or ("origin_canonical" in endpoint and not (
                            isinstance(endpoint["origin_canonical"], str)
                            and re.fullmatch("[a-f0-9]{64}", endpoint["origin_canonical"])
                        ))
                        or not all(isinstance(endpoint[k], str) and endpoint[k]
                                   for k in ("session", "generation", "origin", "at"))):
                    raise ValueError(_INVALID)
                endpoint.pop("memory", None)
                if "auto" in endpoint:
                    del endpoint["auto"]
                    # Old negative results can hide a mixed command and real question.
                    self.state.get("checked", {}).pop(provider, None)
                if provider in self.read:
                    row = self.read[provider]
                    if (len(self.ends) != 2 or not all(_point(row[k]) for k in ("question", "answer", "end"))
                            or not row["question"][:2] < row["answer"][:2] <= row["end"][:2]
                            or not isinstance(row["at"], str)):
                        raise ValueError(_INVALID)
                    if "note" in row:
                        if not isinstance(row["note"], str):
                            raise ValueError(_INVALID)
                        if not self.state.get("offers", {}).get(PEER[provider]):
                            row.pop("note", None)
                    if "gap" in row and not _valid_gap(row["gap"], row):
                        raise ValueError(_INVALID)
        except (KeyError, TypeError, AttributeError):
            raise ValueError(_INVALID) from None

    def save(self):
        data = json.dumps(self.state, sort_keys=True, separators=(",", ":")).encode()
        if data != self.raw:
            store.atomic_write(self.path, data, self.raw)
            self.raw = data

    def source(self, provider, sid=None):
        bound = self.ends.get(provider)
        if not sid:
            if not bound:
                raise ValueError("尚未绑定两端主会话，请分别运行 bind")
            sid = bound["session"]
        p = self.project
        src = current.resolve(p.homes.get("wsl"), provider, sid)
        name, path = scope.key(src), scope.canonical(src.workspace)
        if ((src.workspace and not path) or name in p.excluded or p.limited(name) or p.conflicts(src.workspace)
                or (path and not p.no_project and path != scope.canonical(str(p.homes["wsl"]))
                    and name not in p.selected and not p.permits_context("", path))):
            raise ValueError("会话不属于此项目、与其他项目冲突或仅授权了单条消息")
        return src

    def verified(self, provider, active=None, *, check_context=True):
        if provider not in self.ends:
            raise ValueError("请先为项目绑定两端当前聊天")
        src = self.source(provider, active)
        end = self.ends[provider]
        if src.session != end["session"]:
            raise ValueError("当前会话与绑定身份不符或工作区已变化，请核对绑定")
        canon_now = _origin(src)
        legacy_now = _legacy_origin(src)
        stored_canon = end.get("origin_canonical")
        if stored_canon is not None:
            matched = stored_canon == canon_now or end["origin"] == legacy_now
            if not matched and sys.platform == "darwin" and src.workspace:
                norm = scope.canonical(src.workspace)
                if norm and not _has_symlink(Path(norm)):
                    matched = stored_canon == _origin_for(src, norm)
            if not matched:
                raise ValueError("当前会话与绑定身份不符或工作区已变化，请核对绑定")
            if stored_canon != canon_now:
                end["origin_canonical"] = canon_now
                self._migrated_origin = True
        else:
            if end["origin"] not in _legacy_equivalent_origins(src):
                raise ValueError("当前会话与绑定身份不符或工作区已变化，请核对绑定")
            # Preserve legacy end["origin"] immutably; repair only canonical-only intermediate bindings.
            end["origin_canonical"] = canon_now
            if end["origin"] == canon_now and canon_now != legacy_now:
                end["origin"] = legacy_now
            self._migrated_origin = True
        if check_context and active and provider == "codex":
            self.codex_boundary = _check_recipient(src, self.project, end["start"])
        return src

    def search_project(self, *, only=""):
        """Revocable full-history grants for search."""
        grants = {}
        for provider, end in self.ends.items():
            if not end.get("history") or (only and only != f"{provider}@wsl:{end['session']}"):
                continue
            src = self.verified(provider)
            if not self.project.accepts(src):
                self._check_grant(src)
                grants[scope.key(src)] = end.get("grant", end["generation"])
        if not grants:
            return self.project
        return replace(self.project, selected=self.project.selected.union(grants),
                       verified_sessions=self.project.verified_sessions.union(grants),
                       policy=_hash(self.project.policy, grants))

    def _check_grant(self, src):
        end = self.ends[src.provider]
        if src.desktop_created or not end.get("history"):
            raise ValueError("绑定未开放该端历史")
        try:
            gate = turns._verify(src, end["start"], self.project)
        except turns.Superseded:
            gate = None
        if not gate or gate.kind != "user":
            raise ValueError("历史绑定起点失效，请核对后重新绑定")

    def peer(self, who):
        if not who:
            raise ValueError("需要当前绑定会话身份")
        self.verified(*who)
        return self.verified(PEER[who[0]])

    def before_backfill(self, src):
        """Return the native page and byte boundary, even when timestamps tie."""
        end = self.ends[src.provider]
        if not end.get("backfill") or not end["history"]:
            raise ValueError("只查更早历史需要对端已授权整段检索且有回填起点")
        self._check_grant(src)
        point = min(pin["question"] for pin in end["backfill"])
        try:
            msg = turns._verify(src, point, self.project)
        except turns.Superseded:
            msg = None
        if not msg or msg.kind != "user":
            raise ValueError("回填边界已变化，请核对绑定")
        return point[0] + 1, point[1]

    def next_step(self):
        if len(self.ends) == 2:
            return "在接收端发送 [同步] 和任务。普通消息不自动同步。"
        first = next(iter(self.ends.values()), None)
        target = "请两端助手核对后在选定的主聊天各执行一次"
        history, workers, include, limit = True, True, False, 5
        if first:
            client = "Antigravity" if "codex" in self.ends else "Codex"
            target = f"请 {client} 助手核对后在目标主聊天执行"
            history, workers, include = first["history"], bool(first.get("worker_grant")), first["include"]
            # Older bindings recorded the actual pins only. Never infer a larger selection.
            limit = first.get("backfill_limit", len(first.get("backfill", [])))
        options = []
        if not history and not include and not limit:
            options.append("--future-only")
            scope_hint = "只共享后续问答，不附加历史或子任务检索，不回填"
        else:
            if not history:
                options.append("--no-history")
            elif not workers:
                options.append("--no-workers")
            scope_hint = "允许整段历史检索" if history else "不附加历史检索"
            scope_hint += "，允许各级子任务检索" if workers else "，不允许子任务检索"
            if include:
                options.append("--include-current")
                scope_hint += "，包含本次请求，不回填"
            else:
                if not history or limit != 5:
                    options.extend(("--backfill", str(limit)))
                scope_hint += f"，最多回填 {limit} 轮" if limit else "，不回填"
        return (f"两端可独立选择范围。以下命令在符合条件的主聊天中{scope_hint}。独立授权仍有效。"
                f"{target}。\n{_bind_command(self.project.name, options)}")

    def change(self, who, others, *, replace=False, include=False, remove=None, restart=False,
               backfill=None, history=None, future_only=False, workers=None):
        if any(type(v) is not bool for v in (history, workers) if v is not None) or type(include) is not bool:
            raise ValueError("绑定范围需要明确指定")
        if backfill is not None and (type(backfill) is not int or not 0 <= backfill <= 20 or include):
            raise ValueError("回填只接受 0–20 轮，不能同时包含绑定请求")
        if remove:
            if include or future_only or any(v is not None for v in (backfill, history, workers)):
                raise ValueError("解绑时不能指定共享选项")
            old = self.ends.pop(remove, None)
            if not old:
                raise ValueError("本项目没有该端绑定")
            try:
                independent = self.project.accepts(self.source(remove, old["session"]))
            except (ValueError, OSError):
                independent = "unknown"
            result = dict(unbound=remove, history_including_future=independent,
                          notice="已停止该端绑定及附带历史授权。独立授权仍生效，已交付副本不回收。")
        else:
            if not who:
                raise ValueError("无法自动识别当前会话，用 project candidates 选择后指定 --as")
            provider, sid = who
            src = self.source(provider, sid)
            if src.desktop_created and (os.environ.get(_ENV[provider]) != sid or history):
                raise ValueError("桌面工具创建的独立聊天仅允许在本聊天绑定，不可开放整段检索")
            check_other_bindings(others, self.project.name, {scope.key(src)})
            old = self.ends.get(provider)
            same = old and old["session"] == src.session
            if (old and not same and not replace) or (restart and not same):
                raise ValueError("替换需 --replace，新聊天可接对端原有范围。重设同一聊天起点用 --restart")
            independent = self.project.accepts(src)
            if future_only:
                if history or include or backfill is not None or (same and not restart):
                    raise ValueError("仅共享未来须单独设起点，当前聊天需 --restart")
                history, backfill = False, 0
            def option(key, value, default):
                return value if value is not None else (old.get(key, False) if same else default)
            history = option("history", history, not src.desktop_created)
            if workers and (not history or src.desktop_created):
                raise ValueError("各级子任务检索要求本端主聊天已开放整段绑定历史")
            # Grant by default only on a fresh full-history binding. An older
            # binding without a grant and an explicit opt-out both stay off.
            default_workers = not same or bool(not restart and old.get("worker_grant"))
            share = history and (workers if workers is not None else default_workers)
            result = dict(bound=scope.key(src), history_including_future=history or independent,
                          independent_history=independent, binding_history=history, workers=share,
                          notice="绑定共享后续可见问答。绑定授权随该端解绑撤销，独立授权单独管理。")
            if src.desktop_created:
                result["notice"] = "独立桌面聊天。分享用户提问与终答，桌面委托仅标记轮次，工具正文不共享。"
            if independent:
                result["notice"] += "本聊天已有独立的整段历史授权，解绑后仍有效。"
            if history or independent:
                result["notice"] += "整段历史可检索，含 [独立] 问答。该标记只跳过同步与回看。"
            if share:
                result["notice"] += "已允许按需查本端各级子任务过去和今后的可见答复及汇报，不随同步发送。可用 bind --no-workers 关闭。"
            if same and not restart:
                src = self.verified(provider, sid, check_context=False)
                workers_changed = share != bool(old.get("worker_grant"))
                changed = workers_changed or history != old["history"]
                if changed and provider in self.state.get("offers", {}):
                    from . import delivery
                    delivery.settle(self, src)
                if workers_changed and share:
                    old["worker_grant"] = secrets.token_hex(12)
                elif workers_changed:
                    del old["worker_grant"]
                if backfill is not None or include:
                    result["notice"] += "复绑保留原起点和回填选择，未重新回填。"
                if old.get("history", False) != history:
                    old["history"] = history
                    if history:
                        old["grant"] = secrets.token_hex(12)
                    else:
                        old.pop("at_bind", None)
                return dict(result, unchanged=not changed, include_current=old["include"], since=old["at"],
                            backfilled=len(old.get("backfill", [])))
            if backfill is None:
                # A restart is a new boundary, not consent to replay older work.
                backfill = 5 if history and not (include or restart) else 0
            start, pins, task, prior = turns.anchor(src, self.project, backfill=backfill,
                                                   live=bool(os.environ.get(_ENV[provider])), measure=history)
            endpoint = dict(session=src.session, generation=secrets.token_hex(12),
                            origin=_legacy_origin(src), origin_canonical=_origin(src),
                            start=start, include=include, at=datetime.now(timezone.utc).isoformat(),
                            history=history, backfill_limit=backfill)
            if share:
                endpoint["worker_grant"] = secrets.token_hex(12)
            if pins:
                endpoint["backfill"] = pins
            if prior:
                result["at_bind"] = endpoint["at_bind"] = prior
            if task:
                endpoint["task_start"] = task
            self.ends[provider] = endpoint
            result.update(start="current_request" if include else "next_request", replaced=bool(old),
                          backfilled=len(pins))
        # An opt-in applies to the current pair. Adding its first peer is
        # allowed, replacing or removing either chat retires the other grant.
        if old:
            # Unbinding must not turn a restricted session into an unrestricted
            # unbound lookup. Keep only its fingerprint, never a transcript.
            if remove or not same:
                retired = set(self.state.get("retired", ()))
                retired.add(_hash(remove or provider, old["session"]))
                self.state["retired"] = sorted(retired)
            for key, side in self.ends.items():
                if (remove or key != provider) and side.pop("worker_grant", None):
                    result["notice"] += "原配对的对端子任务检索授权已撤销。"
        self.read.clear()
        for k in ("checked", "requests", "offers", "last_restart"):
            self.state.pop(k, None)
        return result

    def _reference(self, turn, item, pos=0, *, local=None, preview=False, stop=0):
        ends = [self.ends[k]["generation"] for k in sorted(self.ends)]
        grants = [self.ends[k].get("grant") for k in sorted(self.ends)] if local else None
        # An optional exclusive stop keeps every page inside the missing middle.
        # Leave prefix-only references and their signatures unchanged.
        point = f"v{pos:x}" if preview else pos
        bounds = f"{'v' if preview else ''}{pos:x}"
        if stop:
            bounds += f"-{stop:x}"
            point = bounds
        tag = _hash(self.project.name, local, ends, grants, turn.questions[0].point, item.point,
                    item.kind, item.body_hash, point)
        prefix = "bh" if local == "peer" else "bl" if local else "b"
        return f"{prefix}{bounds}.{tag[:24]}"

    def _media_ref(self, turn, src_point, orig_idx, index, mime, *, local=None, content_sha256=""):
        source = "codex" if src_point[2] == -1 else "antigravity"
        ends = [self.ends[k]["generation"] for k in sorted(self.ends)]
        grants = [self.ends[k].get("grant") for k in sorted(self.ends)] if local else None
        sha_prefix = content_sha256[:16] if content_sha256 else ""
        tag = _hash("media", self.project.name, local, ends, grants, turn.questions[0].point,
                    src_point, orig_idx, mime, sha_prefix)
        flag = "h" if local == "peer" else "l" if local else ""
        suffix = f"_{sha_prefix}" if sha_prefix else ""
        return f"bm{source[0]}{flag}{index}.{tag[:24]}{suffix}"

    def _cite(self, turn, item):
        """Identify a visible message from either side of the same pair.

        Bind to native position, body and grant. The read direction, cursor,
        display limit and any attribution claimed inside a quote are irrelevant.
        """
        source = "codex" if item.point[2] == -1 else "antigravity"
        role = "d" if item.delegated else "q" if item.kind == "request" else "a"
        end = self.ends[source]
        # Only pre-bind material outside the exact pins needs a history scan.
        # The hint is checked again when resolving, never used as a grant.
        question = turn.questions[0].point
        earlier = question[:2] < end["start"][:2] or (question == end["start"] and not end["include"])
        history = earlier and not any(pin["question"] == question and item.point[:2] <= pin["end"][:2]
                                      for pin in end.get("backfill", ()))
        tag = _hash(self.project.name, [self.ends[k]["generation"] for k in sorted(self.ends)],
                    source, end["history"], end.get("grant"), role, question, turn.request.body_hash,
                    item.point, item.body_hash)
        return f"b{source[0]}{role}{'h' if history else ''}.{tag[:16]}"

    def _excerpt(self, turn, item, budget, local, start=0, *, split=False, stop=0):
        end = stop or len(item.text)
        text = clip(item.text[start:min(end, start+budget)], budget)
        result = {"text": text}
        if stop:
            result["middle"] = True
        if start + len(text) < end:
            if split and budget >= 8:
                # Keep the two passages separate. A reader must never see a
                # fabricated sentence at their join. Offsets count characters.
                text = clip(text, budget // 2)
                rest = budget - len(text.encode())
                tail = item.text[-rest:].encode()[-rest:].decode(errors="ignore")
                stop = len(item.text) - len(tail)
                result.update(text=text, omitted_middle_chars=stop-len(text), tail=tail)
            result.update(bytes=len(item.text.encode()),
                          expand_ref=self._reference(turn, item, start + len(text), local=local,
                                                     preview=True, stop=stop))
        return result

    def _render(self, turn, budget, *, local=None, offsets=None, stops=None, split=False, anchors=None):
        """Reserve room for the latest update and the longest analysis."""
        query = turn.request
        answers = turn.answers
        starts = offsets or [0] * (1 + len(answers))
        ends = stops or [0] * len(starts)
        sizes = [len(a.text[pos:stop or None].encode()) for a, pos, stop in zip(answers, starts[1:], ends[1:])]
        total = sum(sizes)
        needed = total + len(query.text[starts[0]:].encode())
        if budget is None:  # A verified bulk row is split only at the page boundary.
            budget = needed
        allowance = min(budget // 3, max(80, budget - total)) if total <= budget else min(512, budget // 3)
        if needed <= budget:
            allowance = budget - total
        result = dict(at=answers[-1].at, request=self._excerpt(turn, query, allowance, local, starts[0]),
                      answers=[], refs=[self._cite(turn, a) for a in (query, *answers)])
        if query.media:
            result["request"]["media"] = [
                dict(index=m.index, mime=m.mime,
                     media_ref=self._media_ref(turn, pt, orig_idx, m.index, m.mime, local=local, content_sha256=m.content_sha256))
                for m, pt, orig_idx in query.media
            ]
        if query.compacted:
            result["after_compact"] = True
        if any(a.after_failure for a in answers):
            result["after_child_error"] = True
        if offsets:
            result["suffix"] = True
            if starts[0] == len(query.text):
                result["request_hint"] = _sample([turn])[0]
        if turn.interleaved:
            result["interleaved"] = True
        if answers[-1].progress:
            result["progress"] = True
        if turn.backfilled:
            result["backfilled"] = True
        if turn.continuation:
            result["continuation"] = True
        rest = budget - len(result["request"]["text"].encode())
        limits = [min(80, rest // len(sizes), n) for n in sizes]
        available = rest - sum(limits)
        longest = max(range(len(sizes)), key=sizes.__getitem__)
        latest = len(sizes) - 1
        if latest != longest:
            extra = min(sizes[latest]-limits[latest], available // 2)
            limits[latest] += extra
            available -= extra
        for i in sorted(range(len(sizes)), key=sizes.__getitem__, reverse=True):
            extra = min(sizes[i]-limits[i], available)
            limits[i] += extra
            available -= extra
        for i, (a, n, start, stop) in enumerate(zip(answers, limits, starts[1:], ends[1:])):
            entry = self._excerpt(turn, a, n, local, start, split=split and not offsets, stop=stop)
            if anchors is not None and "tail" in entry and n >= 512:
                if i not in anchors:
                    anchors[i] = excerpts.anchor(a.text)
                if quote := excerpts.middle(a.text, entry, anchors[i]):
                    smaller = n - len(quote.encode())
                    entry = self._excerpt(turn, a, smaller, local, split=True)
                    entry["middle_quote"] = quote
            if len(answers) > 1:
                entry["at"] = a.at
                if offsets:
                    entry["part"] = len(result["answers"]) + 1
            result["answers"].append(entry)
        return result

    def _load(self, who, replay, *, after_restart=None, activity=None, incoming=None):
        if not who:
            raise ValueError("缺少接收端身份，请核对绑定")
        src = self.peer(who)
        other = src.provider
        observed = None
        if not replay:
            checked = self.state.setdefault("checked", {})
            if incoming is not None and other == "codex" and self.ends[other]["history"]:
                observed = {page.path: page.path.lstat() for page in turns._pages(src)}
            version = _hash(_version(src, observed=observed), self.project.route_policy)
            if checked.get(other) in ([version, False], [version, True]):
                return other, [], checked[other][1]
            checked.pop(other, None)
        groups, pending = turns.read(src, self.project, self.ends[other],
                                     None if replay else self.read.get(other), incremental=not replay,
                                     after_restart=after_restart, observed=observed)
        if activity is not None and not replay and not pending and groups and groups[-1].previewable:
            activity.update(_activity(groups[-1]))
        if observed is not None:
            # Include omitted batches too. Do not repeat an old handoff when
            # filling gaps, reviewing history, or just polling an idle chat.
            owners = [g for g in groups if g.handoffs and (g.recoverable or (activity and g is groups[-1]))]
            if owners:
                from . import lookup
                incoming.update(lookup.handoff_hints(self, src, owners))
                if _version(src, observed=observed) != _version(src):
                    raise turns.GrowingLog("对端日志正在写入，交接未确认，进度保留")
        groups = [g for g in groups if not g.control or g.issue == turns.WAITING_CHILD]
        pending = bool(pending or groups and not groups[-1].ready and not groups[-1].issue)
        if not replay and not activity and not any(g.ready or g.issue for g in groups):
            checked[other] = [version, pending]
        return other, groups, pending

    def _result(self, provider, groups, pending):
        out = dict(source=f"{provider}@wsl:{self.ends[provider]['session']}", turns=[])
        if groups and (groups[-1].working or groups[-1].background):
            pending = True
        if groups and groups[-1].issue == turns.WAITING_CHILD:
            pending = True
            out["notice"] = turns.WAITING_CHILD
        gaps = list(dict.fromkeys(g.issue for g in groups if g.issue and g.issue != turns.WAITING_CHILD))
        if gaps:
            out["gaps"] = gaps
        if pending:
            out["pending"] = True
        out["status"] = "gap" if gaps else "pending" if pending else "empty"
        return out

    def _older_answers(self, group, count):
        """Expose one batch of earlier citations without changing question-based pagination."""
        return dict(earlier_answers=count, earlier_answer_refs=[
            self._cite(group, a) for a in group.answers[max(0, count - 8):count]])

    def _recent(self, provider, groups, pending, count, *, local=False, fits=None,
                offset=0, history=False):
        """Read-only pages are counted backwards from the latest complete turn."""
        groups = [g for g in groups if not g.control or g.issue == turns.WAITING_CHILD]
        out = self._result(provider, groups, pending)
        ready = [g for g in groups if (g.recoverable if local else g.deliverable)]
        if type(offset) is not int or offset < 0:
            raise ValueError("回溯偏移需要非负整数")
        if offset:
            ready = ready[:-offset]
        if len(ready) > count:
            out.update(earlier=True, next_offset=offset+count)
        selected = []
        for g in ready[-count:]:
            if len(g.answers) > 12:
                omitted = self._older_answers(g, len(g.answers) - 12)
                selected.append((replace(g, answers=g.answers[-12:]), omitted))
            else:
                selected.append((g, None))
        # Recovery can share a single native read across several wire-size trials.
        # Re-render excerpts from the source so every omitted suffix has a valid ref.
        limit = 24576
        while selected:
            budget = limit
            out["turns"] = []
            for i, (g, omitted) in enumerate(selected):
                ref = provider if local else "peer" if history else None
                row = self._render(g, budget // (len(selected) - i), local=ref, split=True)
                if omitted:
                    row.update(omitted)
                budget -= sum(_shown_size(a) for a in [row["request"], *row["answers"]])
                out["turns"].append(row)
            if not fits or fits(out["turns"]):
                break
            if limit > max(512, 240*len(selected)):
                limit = limit * 2 // 3
            elif len(selected) > 1:
                selected.pop(0)
                out.update(earlier=True, next_offset=offset+len(selected))
            else:
                break
        if selected:
            out["status"] = "ok"
            if any("earlier_answers" in row for row in out["turns"]):
                out["omitted_answers"] = True
        return out

    @staticmethod
    def _range_prefix(first, last):
        # Use source positions rather than offsets from a moving conversation tail.
        bounds = first.answers[0].point[:2] + last.answers[-1].point[:2]
        return "br" + "-".join(format(i, "x") for i in bounds) + "."

    def _range_ref(self, batches):
        ends = [self.ends[k]["generation"] for k in sorted(self.ends)]
        # Offsets in delivered gaps refer to the displayed question. Keep
        # native cursor pins stable while distinguishing the new rendering.
        pins = []
        for g in batches:
            pin = turns._pin(g)
            if g.request.compacted and g.request.text != turns.COMPACT_PLACEHOLDER:
                pin["focus"] = g.request.body_hash
            pins.append(pin)
        tag = _hash(self.project.name, ends, pins)
        return self._range_prefix(batches[0], batches[-1]) + tag[:24]

    @staticmethod
    def _between(provider, groups, first, last, *, reopen=False, legacy=False):
        selected = []
        for g in groups:
            part = [a for a in g.answers if first <= a.point[:2] <= last]
            if part:
                # A failed intermediate question was not part of the delivery.
                # Only the last turn can have reopened within one sync range.
                eligible = g.complete if legacy else g.deliverable
                if not eligible and part[-1].point[:2] < last and not reopen:
                    continue
                # A later tool call can reopen this request. Only the previously
                # sealed answer range below may ignore that new work-in-progress flag.
                # A later desktop failure cannot invalidate an already delivered
                # answer. The digest below still authenticates every original point.
                issue = "" if provider == "antigravity" and g.issue == "对端错误或中断" else g.issue
                selected.append(replace(g, answers=part, working=False, issue=issue,
                                        continuation=g.continuation or part[0] != g.answers[0],
                                        end=g.end if part[-1] == g.answers[-1] else part[-1]))
        return list(_batches(selected))

    def _checked_range(self, provider, groups, ref):
        first, last = _bounds(ref)
        for source, legacy in self._range_views(provider, groups):
            batches = self._between(provider, source, first, last, legacy=legacy)
            if batches and self._range_ref(batches) == ref:
                return batches
            if any(g.request.compacted for g in batches):
                old = [replace(g, compact_placeholder=True) if g.request.compacted else g for g in batches]
                if self._range_ref(old) == ref:
                    return old
        raise ValueError("补读范围已失效、尚未完成、已换绑或跨版本升级导致摘要变化，请用 recover peer --turns N 重新定位回看")

    def _range_views(self, provider, groups):
        yield groups, False
        if provider == "antigravity":
            # A checkpoint/child return may have become attributable after
            # delivery. Test direct replies from the SAME parsed records.
            # Never rescope a reference without matching its entire digest.
            if any(g.questions[0].compacted or any(a.after_failure for a in g.answers) for g in groups):
                direct = []
                for g in groups:
                    if not g.questions[0].compacted:
                        answers = [a for a in g.answers if not a.after_failure]
                        if answers:
                            direct.append(replace(g, answers=answers, end=answers[-1]))
                yield direct, False
            # Pre-1.4.7 ranges may omit intervening progress or include a
            # blank marker. Never return a fallback without the exact digest.
            old, _ = turns._window(self.verified(provider), self.project, self.ends[provider],
                                   None, False, False, legacy=True)
            yield old, True

    def _expand_range(self, provider, groups, ref, limit, *, last=None, fits=None, progress=0):
        batches = self._checked_range(provider, groups, ref)
        if last:
            # Replay the original stage labels even if work resumed or ended.
            if type(progress) is not int or not 0 <= progress < (1 << last):
                raise ValueError(_INVALID)
            for i, batch in enumerate(reversed(batches[-last:])):
                batch.answers[-1] = replace(batch.answers[-1], progress=bool(progress & (1 << i)))
        out = dict(status="ok", mode="last" if last else "earlier", source=provider, turns=[])
        if last:
            self._pack_delta(batches, out, last, fits)
        else:
            self._pack(batches, out, 10, fits, limit=limit)
        return out

    def _selection(self, provider, groups, ref, limit, snapshots):
        base, _, selector = ref.partition(":")
        if not re.fullmatch(r"[1-9][0-9]{0,8}\+?", selector):
            raise ValueError("省略批号无效")
        if base not in snapshots:
            snapshots[base] = self._checked_range(provider, groups, base)
        batches = snapshots[base]
        n = int(selector.rstrip("+"))
        if n > len(batches):
            raise ValueError("省略批号超出范围")
        if selector.endswith("+"):
            if limit is not None:
                raise ValueError("目录请按单个引用核对")
            rows = excerpts.outline(batches, n, detail=True)
            out = dict(status="ok", source=provider, mode="outline", total=len(batches), outline=rows,
                       fields=["批号", "提问节选", "末条答复节选", "同一答复开头（可选）"])
            while len(store.json_line(out).encode()) + 256 > PAGE_BYTES:
                rows.pop()
            if rows[-1][0] < len(batches):
                out["next_ref"] = f"{base}:{rows[-1][0]+1}+"
            out["emitted_parts"] = len(rows)
            return out
        out = dict(status="ok", source=provider, mode="earlier", batch=n, turns=[])
        clipped = self._pack([batches[n-1]], out, 1, limit=limit or 8192)
        out["batch_complete"] = not clipped
        if not clipped and limit is None:
            out["notice"] = "已返回此批完整原文。证据足够就停止查询，勿换词重复检索。"
        return out

    def _remaining(self, ready, out, positions):
        """Fingerprint only this gap. Later errors outside it cannot expire its reference."""
        n = out.get("omitted_earlier", 0)
        if not (n or positions):
            return
        out["gap_hint"] = GAP_HINT
        if positions:
            return dict(ref=self._range_ref(ready[:n+1]), **positions)
        return dict(ref=out["earlier_ref"])

    def _fill_range(self, other, groups, cursor, span):
        if isinstance(span, dict):
            ready = self._checked_range(other, groups, span["ref"])
            offsets, stops = span.get("offsets"), span.get("stops")
            if offsets:
                sizes = [len(e.text) for e in [ready[-1].request, *ready[-1].answers]]
                ends = [stop or size for stop, size in zip(stops or [0]*len(sizes), sizes)]
                if (len(offsets) != len(sizes) or offsets == ends
                        or any(stop and stop >= size for stop, size in zip(stops or (), sizes))
                        or any(pos > end for pos, end in zip(offsets, ends))):
                    raise ValueError("补读范围已失效，未推进进度。请核对原文")
            return ready, offsets, stops
        # Position-only ranges require a digest match across the original window.
        gap = cursor["gap"]
        for source, legacy in self._range_views(other, groups):
            for reopen in (False, True):
                def between(first, last):
                    return self._between(other, source, first, last, reopen=reopen, legacy=legacy)
                if _chain("", between(gap["spans"][0][0], cursor["answer"][:2])) == gap["digest"]:
                    ready = between(*span)
                    if ready and ready[0].answers[0].point[:2] == span[0] and ready[-1].answers[-1].point[:2] == span[1]:
                        return ready, None, None
        raise ValueError("补读范围已失效，未推进进度。请用 recover peer 核实原文")

    @staticmethod
    def _fill_parts(turn, row, starts):
        parts = [row["request"], *row["answers"]]
        if starts:
            # Do not charge already delivered parts against this page.
            # The complete vector still supplies the next offsets.
            keep = [0, *(i for i, a in enumerate(parts[1:], 1) if a["text"] or "expand_ref" in a)]
            row["answers"] = [parts[i] for i in keep[1:]]
            row["refs"] = [row["refs"][i] for i in keep]
            if len(keep) > 1 and turn.answers[keep[-1] - 1].progress:
                row["progress"] = True
        return parts

    def _bulk_rows(self, ranges):
        for batches, offsets, stops in ranges:
            for i, turn in enumerate(batches, 1):
                starts = offsets if i == len(batches) else None
                row = self._render(turn, None, offsets=starts, stops=stops if starts else None)
                self._fill_parts(turn, row, starts)
                yield row

    def _fill_all(self, other, groups, cursor, bulk, fits):
        # Validate every outstanding span, including ones after the requested
        # page. A retry cannot silently switch to a new gap or new binding.
        gap = cursor["gap"]
        # Exact spans carry their own digests. Only old position-only
        # spans depend on the rolling digest of later deliveries.
        spans = gap["spans"]
        identity = gap if isinstance(spans[0], list) else spans
        tag = _hash(self.project.name, other, [self.ends[k]["generation"] for k in sorted(self.ends)],
                    identity, PAGE_BYTES, "fixed-labels")[:24]
        page = 1
        if bulk is not True:
            token, sep, number = bulk.partition(".")
            if token != tag:
                raise ValueError("补读范围已变化或分页方式已更新，进度不变。请重新发 #tb 补读全部")
            if sep:
                if not re.fullmatch("[1-9][0-9]{0,17}", number):
                    raise ValueError("补读页码无效，进度不变")
                page = int(number)
        ranges = [self._fill_range(other, groups, cursor, span) for span in spans]
        rows = self._bulk_rows(ranges)
        if bulk is not True:
            return _bulk_page(other, rows, tag, page)

        # Both wire formats include at least 16 bytes of framing per row.
        # Short-circuit on this lower bound, then check the real encoding.
        preview = []
        remaining = 8192
        for row in rows:
            preview.append(row)
            remaining -= 16 + sum(_shown_size(p) for p in (row["request"], *row["answers"]))
            if remaining < 0:
                break
        else:
            out = dict(status="ok", mode="fill", source=other, turns=preview, notice="补读不改新增进度。")
            small = fits(out, 0) if fits else len(store.json_line(out).encode()) + 1 <= 8192
            if small:
                del cursor["gap"]
                return out
        if fits:
            count = sum(len(batches) for batches, _, _ in ranges)
            return dict(status="bulk", source=other, mode="fill",
                        notice=f"待补 {count} 批，预读未附正文。若本轮要求全部补读，"
                               f"可用 ai-bridge 技能的本地入口只读核对，参数为 resume --fill --all={tag} 。"
                               "有 next_range 时用其替换 --all= 后的值继续。"
                               "缺少末尾 complete 标记或工具截断时勿声称读全。")
        return _bulk_page(other, chain(preview, rows), tag, page)

    def fill(self, who, *, count=None, fits=None, dismiss=False, bulk=False):
        """Only the optional skipped range changes. The caller saves after output."""
        if bulk and (count is not None or dismiss):
            raise ValueError("一次补齐不能同时指定批数或忽略补读")
        if count is None:
            count = 10
        if type(count) is not int or not 1 <= count <= 20:
            raise ValueError("补读只接受 1–20 批")
        peer = self.peer(who)
        other = peer.provider
        cursor = self.read.get(other, {})
        gap = cursor.get("gap")
        if not gap:
            return dict(status="no_gap", notice="暂无已记录的补读范围。要核对上次同步，可用 #tb 重读。")
        if dismiss:
            del cursor["gap"]
            return dict(status="dismissed", notice="已取消本方向的省略提醒，同步进度不变。")
        groups, _ = turns.read(peer, self.project, self.ends[other])
        if bulk:
            return self._fill_all(other, groups, cursor, bulk, fits)
        spans = gap["spans"].copy()
        out = dict(status="ok", mode="fill", source=other, turns=[],
                   notice="补读不改新增进度。")
        if len(spans) > 1:
            out["gap_hint"] = GAP_HINT
        # Pack disjoint gaps in a single preview without signing a range
        # across the already delivered text in between them.
        while spans and len(out["turns"]) < count:
            try:
                ready, offsets, stops = self._fill_range(other, groups, cursor, spans[-1])
            except ValueError:
                if not out["turns"]:
                    raise
                # Deliver the verified portion. Keep the expired range intact.
                out["gap_hint"] = "较早原文失效，请核对。"
                break
            before = len(out["turns"])
            positions = self._pack(ready, out, count - before, fits,
                                   offsets=offsets, stops=stops)
            if len(out["turns"]) == before:
                break
            if remaining := self._remaining(ready, out, positions):
                spans[-1] = remaining
                break
            spans.pop()
        if spans:
            gap["spans"] = spans
        else:
            out.pop("gap_hint", None)
            del cursor["gap"]
        return out

    def last_delivery(self, who, *, fits=None):
        """Rebuild the last non-empty range. Later appends must stay unread."""
        if not who:
            raise ValueError("需要当前绑定会话身份")
        other = PEER[who[0]]
        cursor = self.read.get(other, {})
        if "batch" not in cursor:
            self.peer(who)
            return dict(status="no_delivery", notice="没有可核验的上批问答，可回看对端最近几轮。")
        count = cursor.get("shown")
        if type(count) is not int or not 1 <= count <= 20:
            raise ValueError(_INVALID)
        _, groups, _ = self._load(who, True)
        return self._expand_range(other, groups, cursor["batch"], 12288, last=count, fits=fits,
                                  progress=cursor.get("progress", 0))

    def recover(self, who, target, count=None, *, before_compact=False, fits=None, offset=0):
        """Explicit recovery never acknowledges the incremental queue."""
        if not who or before_compact and target != "local":
            raise ValueError("恢复需要已绑定的身份，--before-compact 仅适用于 local")
        if count is None:
            count = 5
        if type(count) is not int or not 1 <= count <= 20:
            raise ValueError("恢复只接受 1–20 轮")
        if fits is None:
            def fits(rows):
                return len(json.dumps(rows, ensure_ascii=False).encode()) <= 30 * 1024
        if target == "peer":
            result = self.peer_replay(who, count, fits=fits, offset=offset)
        elif target == "local":
            result = self.local_replay(who, count, before_compact=before_compact, fits=fits, offset=offset)
        else:
            raise ValueError("未知恢复目标")
        result["target"] = target
        return result

    def _final_only(self, turn, limit, out, accepts):
        """Keep the full question and final together when stage excerpts would split them."""
        prior = len(turn.answers) - 1
        last = turn.answers[-1]
        if not prior or last.progress or len(turn.request.text.encode()) + len(last.text.encode()) > limit:
            return
        row = self._render(replace(turn, answers=[last]), None)
        row.update(self._older_answers(turn, prior))
        if any(a.after_failure for a in turn.answers):
            row["after_child_error"] = True
        if not accepts(row, omitted_answers=prior, gap_hint=GAP_HINT):
            return
        out.update(turns=[row], omitted_answers=prior)
        # Offsets always address the original batch, never the shorter display.
        return dict(offsets=[len(turn.request.text), *([0] * prior), len(last.text)])

    def _pack(self, ready, out, count, fits=None, *, limit=12288, offsets=None, stops=None):
        """Prefer recent work. Only the oldest included row may be clipped."""
        rows = out["turns"]
        before = len(rows)
        limit -= sum(_shown_size(e) for row in rows for e in [row["request"], *row["answers"]])
        # The fallback CLI and the desktop hook should show the same parts.
        # Fills and range expansions always advance contiguously.
        split = out.get("mode") in ("initial", "incremental", "catch_up", "last")
        positions = None
        for added, turn in enumerate(reversed(ready[-count:])):
            # A short complete turn can use the last few bytes. Do not offer
            # a fragment of a previous turn unless enough room remains.
            starts = None if added else offsets
            minimum = min(600, 240 + 80 * len(turn.answers)) if rows else 32
            low, high = minimum, limit
            best = None
            budget = limit
            anchors = {}
            earlier = len(ready) - added - 1
            # Size a citation exactly, without hashing earlier turns on each trial.
            sizing = out
            if fits and earlier:
                prefix = self._range_prefix(ready[0], ready[earlier-1])
                sizing = dict(out, earlier_ref=prefix + "0"*24)

            def accepts(row, **extra):
                return not fits or fits(dict(sizing, turns=[row, *rows], **extra), earlier)

            while budget >= 32:
                row = self._render(turn, budget, offsets=starts, stops=stops if starts else None,
                                   split=split, anchors=anchors)
                parts = self._fill_parts(turn, row, starts)
                if accepts(row):
                    best = row
                    pieces = parts
                    low = budget + 1
                else:
                    high = budget - 1
                if high < low or best and high - low < 48:
                    break
                budget = (low + high) // 2
            if (not rows and split and len(turn.answers) > 1 and
                    (not best or _clipped_pair(best))):
                positions = self._final_only(turn, limit, out, accepts)
                if positions:
                    rows = out["turns"]
                    break
            if not best:
                break
            partial = any("expand_ref" in i for i in pieces)
            if partial and limit < minimum:
                break
            rows.insert(0, best)
            limit -= sum(_shown_size(i) for i in pieces)
            if partial:
                offsets_now = [pos + len(item["text"]) for pos, item in
                               zip(starts or [0]*len(pieces), pieces)]
                positions = dict(offsets=offsets_now)
                if starts and stops:
                    positions["stops"] = stops
                elif any("tail" in item for item in pieces):
                    positions["stops"] = [pos + item["omitted_middle_chars"] if "tail" in item else 0
                                          for pos, item in zip(offsets_now, pieces)]
                break
        if not rows:
            raise _PreviewFull("本次内容超出预读上限，请用 resume 获取")
        if len(rows) == before:
            return
        older = ready[:-(len(rows) - before)]
        if older:
            out.update(omitted_earlier=len(older), earlier_ref=self._range_ref(older))
        return positions

    def _pack_delta(self, ready, out, size, fits):
        # Repack only the already selected native events. No second log
        # read, note offer, receipt or cursor update between wire sizes.
        if not fits or out.get("mode") == "last":
            return self._pack_window(ready, out, size, fits)
        for i, limit in enumerate(SYNC_TIERS):
            trial = dict(out, turns=[])
            try:
                positions = self._pack_window(ready, trial, size, partial(fits, limit=limit),
                                              limit=max(PAGE_BYTES, limit))
            except _PreviewFull:
                if limit == SYNC_TIERS[-1]:
                    raise
                continue
            if limit != SYNC_TIERS[-1] and _clipped_pair(trial["turns"][-1]):
                continue
            # Try the full delta once. Never grow the preview for more
            # fragments, or bypass the requested count to fill old gaps.
            if (limit != SYNC_TIERS[-1] and len(ready) <= size
                    and (positions or trial.get("omitted_earlier"))):
                larger = SYNC_TIERS[i+1]
                if sum(len(e.text) for g in ready for e in (g.request, *g.answers)) <= larger:
                    whole = dict(out, turns=[self._render(g, None) for g in ready])
                    before = dict(trial, gap_hint=GAP_HINT, _preview_bytes=limit)
                    if fits(whole, 0, limit=larger, instead_of=before):
                        out.update(whole, _preview_bytes=larger)
                        return None
            out.update(trial, _preview_bytes=limit)
            return positions

    def _pack_window(self, ready, out, size, fits, *, limit=PAGE_BYTES):
        # Do not reserve bytes for a directory unless whole batches were
        # actually omitted. A small delta keeps the original full-text path.
        original = dict(out, turns=[])
        positions = self._pack(ready, out, size, fits, limit=limit)
        n = out.get("omitted_earlier", 0)
        if not n:
            return positions
        if n >= 3 or any(excerpts.anchor(g.answers[-1].text)[0] > 1 for g in ready[:n]):
            complete = len(out["turns"]) - bool(positions)
            for compact in (False, True):
                cache = {}

                def topics(earlier):
                    if earlier not in cache:
                        start = max(1, earlier - excerpts.WINDOW + 1)
                        cache[earlier] = excerpts.outline(ready[:earlier], start, compact=compact)
                    return cache[earlier]

                def covers(candidate, earlier):
                    return fits(dict(candidate, outline=topics(earlier)), earlier)

                if not fits or covers(out, n):
                    out["outline"] = topics(n)
                    return positions
                # Prefer a shorter directory to losing recent complete work.
                # If even that would clip the newest complete batch, keep
                # the original text and its independently pageable range.
                keep = min(complete, 1 if compact else 3)
                if keep and not covers(dict(original, turns=out["turns"][-keep:]), len(ready) - keep):
                    continue
                attempt = dict(original, turns=[])
                try:
                    smaller = self._pack(ready, attempt, size, covers, limit=limit)
                except _PreviewFull:
                    continue
                if _clipped_pair(attempt["turns"][-1]) and not _clipped_pair(out["turns"][-1]):
                    continue
                if attempt.get("omitted_earlier") and len(attempt["turns"]) - bool(smaller) >= keep:
                    out.update(attempt, outline=topics(attempt["omitted_earlier"]))
                    return smaller
        out["gap_preview"] = _sample(ready[:n], crowded=len(out["turns"]) < size)
        return positions

    def resume(self, who, count=None, *, replay=False, reset=False, fits=None):
        """Advance only in memory. The caller commits after successfully flushing output."""
        if count is not None and (type(count) is not int or not 1 <= count <= 20):
            raise ValueError("接续只接受 1–20 轮")
        detached = []
        activity = {}
        incoming = {}
        try:
            other, groups, pending = self._load(who, replay or reset,
                                                after_restart=None if replay or reset else detached,
                                                activity=activity, incoming=incoming)
        except turns.Superseded:
            return dict(status="superseded", superseded=True,
                        notice="交付位置失效。请先用 recover peer 回看，再用 --reset 重设。")
        if reset:
            self.state.get("checked", {}).pop(other, None)
            self.read.pop(other, None)
        out = self._result(other, groups, pending)
        out.update(incoming)
        if activity:
            out["in_progress"] = activity
        if detached:
            # Scanning a growing transcript can revisit the same closed turn.
            # Keep one opaque marker without moving the paired question cursor.
            previous = self.state.get("last_restart")
            for i, (notice, item) in enumerate(detached):
                if previous == self._restart_ref(notice, item, 0):
                    detached = detached[i + 1:]
                    break
        if detached:
            out["after_restart"] = dict(count=len(detached), attribution="unassigned",
                                        notice="重启后另有独立答复，归属未确认。可用 expand 核对以下引用。",
                                        latest=[self._restart_ref(note, item, 0) for note, item in detached[-3:]])
            self.state["last_restart"] = out["after_restart"]["latest"][-1]
        gap = self.read.get(other, {}).get("gap") if not replay else None
        if gap:
            out["gap_hint"] = HISTORY_HINT
        ready = list(_batches(groups))
        if not ready:
            if not replay and out["status"] == "empty":
                end = self.ends[other]
                if end["history"]:
                    out["notice"] = "对端暂无新增问答，可用 [同步] 最近5轮 回看。"
                elif end.get("backfill") or end["include"]:
                    out["notice"] = "对端暂无新增问答。仅可回看此绑定已授权的问答。"
                else:
                    out["notice"] = "对端暂无新增问答。此绑定仅共享起点之后的问答。"
                if "after_restart" in out:
                    out["notice"] = "暂无新增的配对问答。重启后的独立答复需单独核对。"
            return out
        initial = other not in self.read
        out.update(status="ok", mode="initial" if initial else "catch_up" if len(ready) > 3 else "incremental")
        if initial and not (replay or reset) and "at_bind" in self.ends[other]:
            out["at_bind"] = self.ends[other]["at_bind"]
            if out["at_bind"]["turns"] > out["at_bind"]["pinned"] and "notice" not in out:
                out["notice"] = "更早历史未回填。若需核对旧决定或排除理由，用 search --peer --prior 查原话。"
        size = count or (1 if replay or reset else 10 if initial or len(ready) > 3 else 3)
        pack = self._pack if replay or reset else self._pack_delta
        positions = pack(ready, out, size, fits)
        if not replay:
            row = dict(_cursor(ready[-1]), batch=self._range_ref(ready), shown=len(out["turns"]))
            if flags := sum(1 << i for i, part in enumerate(reversed(out["turns"])) if part.get("progress")):
                row["progress"] = flags
            if not reset and (remaining := self._remaining(ready, out, positions)):
                # Keep disjoint ranges exact. A merged span would quietly
                # reintroduce already delivered work and lose clip offsets.
                gap = gap or dict(spans=[], digest="")
                gap = dict(gap, spans=[*gap["spans"], remaining])
            if gap:
                # No rescan of earlier answers on the incremental path.
                row["gap"] = dict(gap, digest=_chain(gap["digest"], ready))
                if len(store.json_line(row["gap"]).encode()) > _GAP_BYTES:
                    return dict(out, status="held", read_only=True, gap_hint="请先 #tb 补读，进度保留。")
            self.read[other] = row
        return out

    def _local(self, who, before_compact=False, *, bound_only=False):
        if not who:
            raise ValueError("缺少本端身份，请核对绑定")
        # Local replay already walks and validates every in-scope context below.
        src = self.verified(*who, check_context=False)
        history = not bound_only and self.project.accepts(src)
        if not bound_only and not history and self.ends[src.provider].get("history"):
            self._check_grant(src)
            history = True
        groups, pending = turns.read(src, self.project, self.ends[src.provider],
                                     before_compact=before_compact, history=history)
        if pending and src.provider == "codex":
            raise ValueError(_RECIPIENT_BUSY)
        return groups, pending, "history" if history else "binding"

    def _peer_history(self, who):
        src = self.peer(who)
        end = self.ends[src.provider]
        self._check_grant(src)
        groups, pending = turns.read(src, self.project, end, history=True)
        return src.provider, [g for g in groups if g.recoverable], pending

    def peer_replay(self, who, count, *, offset=0, fits=None):
        history = self.ends.get(PEER[who[0]], {}).get("history", False)
        src, groups, pending = self._peer_history(who) if history else self._load(who, True)
        return self._recent(src, groups, pending, count, fits=fits, offset=offset,
                            history=history)

    def local_replay(self, who, count=1, *, before_compact=False, fits=None, offset=0):
        """Read the verified current chat without moving the cursor."""
        if type(count) is not int or not 1 <= count <= 20:
            raise ValueError("恢复只接受 1–20 轮")
        groups, pending, access = self._local(who, before_compact)
        out = self._recent(who[0], groups or [], pending, count, local=True, fits=fits, offset=offset)
        out.update(scope=access, mode="before_compact" if before_compact else "local")
        if groups is None:
            return dict(out, status="no_compaction", notice="授权范围内未找到可核实的压缩边界，可用 recover local 回看近期原文。")
        return out

    def _restart_ref(self, notice, item, offset):
        ends = [(v["generation"], v.get("grant")) for _, v in sorted(self.ends.items())]
        tag = _hash("restart", self.project.name, ends, notice, item.point, item.body_hash, offset)
        return f"bu{offset:x}.{tag[:24]}"

    def _expand_restart(self, who, ref, budget, tail, snapshots):
        if not who or len(self.ends) != 2:
            raise ValueError("须在原绑定主聊天核对重启后的答复")
        if "bu" not in snapshots:
            self.verified(*who)
            src = self.verified("antigravity")
            self._check_grant(src)
            messages = []
            turns.read(src, self.project, self.ends[src.provider], after_restart=messages)
            snapshots["bu"] = messages
        pos = int(ref[2:ref.index(".")], 16)
        for notice, item in snapshots["bu"]:
            if self._restart_ref(notice, item, pos) != ref:
                continue
            text = item.text[pos:]
            data = dict(source="antigravity", at=item.at, role="assistant", attribution="unassigned",
                        notice="重启后的独立答复，无法确认原提问。")
            if tail:
                data["text"] = text.encode()[-budget:].decode(errors="ignore")
                data.update(tail=True, skipped_chars=len(text)-len(data["text"]))
            else:
                data["text"] = clip(text, budget)
                if len(data["text"]) < len(text):
                    data["next_ref"] = self._restart_ref(notice, item, pos+len(data["text"]))
            return data
        raise ValueError("重启后的答复引用已失效，请核对来源和绑定")

    def _expand_media(self, who, ref, snapshots):
        match = _MEDIA_REF.fullmatch(ref)
        if not match or not who:
            raise ValueError("图片引用无效或缺少身份")
        provider = "codex" if match[1] == "c" else "antigravity"
        flag, req_idx = match[2], int(match[3])
        if provider not in self.ends:
            raise ValueError("图片引用所属会话未绑定")
        if flag == "l":
            if who[0] != provider:
                raise ValueError("本端图片引用须在原端核对")
            key, local = "bl", provider
        elif flag == "h":
            if who[0] == provider:
                raise ValueError("对端历史图片引用须在对端核对")
            key, local = "bh", "peer"
        elif who[0] == provider:
            raise ValueError("对端同步图片引用须在对端核对")
        else:
            key, local = "b", None
        if key not in snapshots:
            if key == "bh":
                other, groups, _ = self._peer_history(who)
            elif key == "bl":
                groups, _, _ = self._local(who, bound_only=False)
                other = who[0]
            else:
                other, groups, _ = self._load(who, True)
            snapshots[key] = other, groups
        other, groups = snapshots[key]
        src = (self.verified(*who, check_context=False) if key == "bl"
               else self.peer(who))
        expected_sha_prefix = match[5] or ""

        def _try_media_groups(candidate_groups):
            for g in reversed(candidate_groups):
                if not g.ready or g.control or g.excluded or (local and not g.recoverable):
                    continue
                for m, src_point, orig_idx in g.request.media:
                    if m.index != req_idx:
                        continue
                    if self._media_ref(g, src_point, orig_idx, m.index, m.mime,
                                       local=local, content_sha256=expected_sha_prefix) != ref:
                        continue
                    pages_list = turns._pages(src)
                    if not (0 <= src_point[0] < len(pages_list)):
                        raise ValueError("图片所在分页已变化")
                    page = pages_list[src_point[0]]
                    with rollout.open_log(page.path) as fd:
                        fd.seek(src_point[1])
                        line = fd.readline(turns._MAX + 1)
                    if not line or len(line) > turns._MAX or not line.endswith(b"\n"):
                        raise ValueError("图片所在日志记录不完整")
                    digest = hashlib.sha256(os.fsencode(rollout.logical(page.path).name) + b"\0" + line).digest()[:16].hex()
                    if digest != src_point[3]:
                        raise ValueError("图片所在原文已变化，引用失效")
                    record = json.loads(line)
                    extractor = codex.extract_media if src.provider == "codex" else antigravity.extract_media
                    attachments = extractor(record)
                    if not (1 <= orig_idx <= len(attachments)):
                        raise ValueError("图片附件索引已失效")
                    roots = media.allowed_roots(
                        self.project.homes[src.host],
                        src.provider,
                        src.session,
                        self.project.roots,
                        foreign_roots=self.project.foreign_roots,
                    )
                    resolved = media.resolve_attachment(
                        attachments[orig_idx - 1],
                        roots=roots,
                        cache_dir=self.project.directory.parent / "media_cache",
                    )
                    if resolved.get("status") == "ok":
                        if expected_sha_prefix and not resolved.get("sha256", "").startswith(expected_sha_prefix):
                            raise ValueError("图片文件内容已变化，引用失效")
                        if m.kind == "file" and not expected_sha_prefix:
                            raise ValueError("图片文件内容已变化，引用失效")
                    return dict(source=other, at=g.request.at, index=req_idx, **resolved)
            return None

        hit = _try_media_groups(groups)
        if hit is not None:
            return hit
        fallback = self._working_bare_sync_views(who, key, other, snapshots)
        if fallback:
            hit = _try_media_groups(fallback)
            if hit is not None:
                return hit
        raise ValueError("图片引用已失效、已换绑或原文发生变化")

    def _working_bare_sync_views(self, who, key, other, snapshots):
        """Read-only cryptographic fallback for already-delivered bare-sync answers reopened by a later tool call."""
        cache_key = ("raw_bare", key)
        if cache_key not in snapshots:
            if key == "bh":
                src = self.peer(who)
                self._check_grant(src)
                raw_groups, _ = turns.read(src, self.project, self.ends[src.provider], history=True)
            elif key in ("bl", "bound_local"):
                src = self.verified(*who, check_context=False)
                history = key == "bl" and self.project.accepts(src)
                if key == "bl" and not history and self.ends[src.provider].get("history"):
                    self._check_grant(src)
                    history = True
                raw_groups, _ = turns.read(src, self.project, self.ends[src.provider], history=history)
            else:
                src = self.peer(who)
                raw_groups, _ = turns.read(src, self.project, self.ends[src.provider])
            desktop = other == "antigravity"
            snapshots[cache_key] = [
                replace(g, bare_sync_substantive=True)
                for g in raw_groups
                if (turns._is_pure_bare_sync_turn(g, desktop) and g.ready and not g.excluded
                    and not g.issue and g.working and turns._substantive_bare_sync(g.answers))
            ]
        return snapshots[cache_key]

    def expand(self, who, ref, *, budget=None, tail=False, snapshots=None):
        """Reuse a verified read only within this invocation and access scope."""
        if re.fullmatch(r"bu[0-9a-f]{1,8}\.[0-9a-f]{24}", ref):
            return self._expand_restart(who, ref, budget or 3072, tail, {} if snapshots is None else snapshots)
        if _MEDIA_REF.fullmatch(ref):
            if tail:
                raise ValueError("--tail 不能用于图片引用")
            return self._expand_media(who, ref, {} if snapshots is None else snapshots)
        cite = _CITE.fullmatch(ref)
        match = re.fullmatch(r"(b[lh]?)(v?)([0-9a-f]{1,8})(?:-([0-9a-f]{1,8}))?\.[0-9a-f]{24}", ref)
        if not (match or cite or ref.startswith("br")):
            raise ValueError("绑定引用无效")
        key = match[1] if match else "b"
        if cite:
            provider = "codex" if cite[1] == "c" else "antigravity"
            if not who or provider not in self.ends:
                raise ValueError("出处须在原绑定聊天内核对")
            if provider == who[0]:
                key = "bl" if cite[3] else "bound_local"
            elif cite[3]:
                key = "bh"
        snapshots = {} if snapshots is None else snapshots
        if key not in snapshots:
            if key == "bh":
                other, groups, _ = self._peer_history(who)
            elif key in ("bl", "bound_local"):
                groups, _, _ = self._local(who, bound_only=key == "bound_local")
                other = who[0]
            else:
                other, groups, _ = self._load(who, True)
            snapshots[key] = other, groups
        other, groups = snapshots[key]
        if not match and not cite:
            if tail:
                raise ValueError("--tail 仅用于单条消息的引用")
            if ":" in ref:
                return self._selection(other, groups, ref, budget, snapshots)
            return self._expand_range(other, groups, ref, budget or 12288)
        local = {"bl": other, "bound_local": other, "bh": "peer"}.get(key)
        pos, preview = (int(match[3], 16), bool(match[2])) if match else (0, False)
        stop = int(match[4], 16) if match and match[4] else 0
        # Plain expand replays the original. A batch or its continuation only
        # fetches unseen characters. Explicit --tail always checks the ending.
        replay = preview and budget is None and not tail
        offset = 0 if replay else pos
        limit = budget or 3072
        def _match_ref(candidate_groups):
            for g in reversed(candidate_groups):
                if not g.ready or g.control or local and not g.recoverable:
                    continue
                for item in [g.request, *g.answers]:
                    candidate = self._cite(g, item) if cite else self._reference(
                        g, item, pos, local=local, preview=preview, stop=stop)
                    if candidate != ref:
                        continue
                    bound = 0 if replay or tail else stop
                    end = bound or len(item.text)
                    if tail:
                        body = item.text[max(offset, len(item.text)-limit):].encode()[-limit:].decode(errors="ignore")
                    else:
                        body = clip(item.text[offset:min(end, offset+limit)], limit)
                    out = dict(source=other, at=item.at, role=item.kind, text=body)
                    if bound:
                        out["middle"] = True
                    if item.progress:
                        out["progress"] = True
                    if cite:
                        out["role"] = {"q": "user", "a": "assistant", "d": "delegated"}[cite[2]]
                        if item.compacted:
                            out["role"] = "compaction"
                        if len(g.answers) > 20 and item in g.answers[1:-12]:
                            out.update(self._older_answers(g, g.answers.index(item)))
                        if g.interleaved:
                            out["interleaved"] = True
                    if tail:
                        out.update(tail=True, skipped_chars=len(item.text)-len(body)-offset)
                    elif offset + len(body) < end:
                        out["next_ref"] = self._reference(g, item, offset + len(body), local=local, stop=bound)
                    return out
            return None

        found = _match_ref(groups)
        if found is not None:
            return found
        if other == "antigravity":
            # Earlier citations signed the placeholder, even for answers.
            old = [replace(g, compact_placeholder=True) for g in groups if g.questions[0].compacted]
            found = _match_ref(old)
            if found is not None:
                return found
        fallback = self._working_bare_sync_views(who, key, other, snapshots)
        if fallback:
            found = _match_ref(fallback)
            if found is not None:
                return found
        raise ValueError("引用已失效、已换绑或原文发生变化")
