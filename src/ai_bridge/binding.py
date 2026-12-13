"""One active pair per project. Native logs and static grants never change here."""
from datetime import datetime, timezone
from dataclasses import replace
import hashlib
import json
import os
import re
import secrets

from . import scope, store, turns
from .adapters import current
from .privacy import clip

_ENV = {"codex": "CODEX_THREAD_ID", "antigravity": "ANTIGRAVITY_CONVERSATION_ID"}
_INVALID = "绑定记录无效，请用 doctor 核对本机状态和备份"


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


def _hash(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def _origin(src):
    return _hash(scope.key(src), src.workspace, src.desktop_created, src.pages[0].owner if src.pages else [],
                 str(src.pages[0].path if src.pages else src.path))


def _version(src):
    """Only memoize a negative result, never a body or a delivered position."""
    def version(path, stop=None):
        st = path.lstat()
        return str(path), stop, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
    return _hash(src.step_count, [version(p.path, p.end) for p in src.pages] or [version(src.path)])


def check_other_bindings(entries, project, targets):
    for _, other in entries:
        if other.name != project:
            for provider, item in Pair(other).ends.items():
                if f"{provider}@wsl:{item['session']}" in targets:
                    raise ValueError("此会话已绑定其他项目，请先解绑")


class Pair:
    def __init__(self, project):
        self.project = project
        self.path = project.directory / "binding.json"
        self.raw = store.read_private(self.path)
        self.state = (json.loads(self.raw) if self.raw is not None else
                      dict(version=1, project=project.name, ends={}, read={}, seen={}))
        try:
            self.ends, self.read = self.state["ends"], self.state["read"]
            if (self.state["version"] != 1 or self.state["project"] != project.name
                    or not isinstance(self.state["seen"], dict) or not isinstance(self.state.get("checked", {}), dict)
                    or not self.ends.keys() <= _ENV.keys() or not self.read.keys() <= self.ends.keys()):
                raise ValueError(_INVALID)
            for provider, endpoint in self.ends.items():
                if (not _point(endpoint["start"]) or type(endpoint["include"]) is not bool
                        or not all(isinstance(endpoint[k], str) and endpoint[k]
                                   for k in ("session", "generation", "origin", "at"))):
                    raise ValueError(_INVALID)
                if provider in self.read:
                    row = self.read[provider]
                    if (len(self.ends) != 2 or not all(_point(row[k]) for k in ("question", "answer", "end"))
                            or not row["question"][:2] < row["answer"][:2] <= row["end"][:2]
                            or not isinstance(row["at"], str)):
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
                or (path and path not in p.roots and path != scope.canonical(str(p.homes["wsl"]))
                    and name not in p.selected and not any(path.startswith(r + "/") for r in p.roots))):
            raise ValueError("会话不属于此项目、与其他项目冲突或仅授权了单条消息")
        return src

    def verified(self, provider, active=None):
        if provider not in self.ends:
            raise ValueError("请先为项目绑定两端当前聊天")
        src = self.source(provider, active)
        end = self.ends[provider]
        if src.session != end["session"] or end["origin"] != _origin(src):
            raise ValueError("当前会话与绑定身份不符或工作区已变化，请核对绑定")
        return src

    def change(self, who, others, *, replace=False, include=False, remove=None, restart=False):
        if remove:
            old = self.ends.pop(remove, None)
            if not old:
                raise ValueError("本项目没有该端绑定")
            try:
                history = self.project.accepts(self.source(remove, old["session"]))
            except (ValueError, OSError):
                history = "unknown"
            result = dict(unbound=remove, history_including_future=history,
                          notice="只停止绑定读取。独立的工作区或整段授权仍生效，已交付副本不回收。")
        else:
            if not who:
                raise ValueError("无法自动识别当前会话，用 project candidates 选择后指定 --as")
            provider, sid = who
            src = self.source(provider, sid)
            if src.desktop_created and os.environ.get(_ENV[provider]) != sid:
                raise ValueError("由桌面工具创建的独立聊天只能从本聊天发起绑定")
            check_other_bindings(others, self.project.name, {scope.key(src)})
            old = self.ends.get(provider)
            same = old and old["session"] == src.session
            result = dict(bound=scope.key(src), history_including_future=self.project.accepts(src),
                          notice="绑定持续共享后续可见问答。独立历史授权另行生效。")
            if src.desktop_created:
                result["notice"] = "独立桌面聊天。分享用户提问与终答，桌面委托仅标记轮次，工具正文不共享。"
            if same and not restart:
                self.verified(provider, sid)
                return dict(result, unchanged=True, include_current=old["include"], since=old["at"])
            if (old and not same and not replace) or (restart and not same):
                raise ValueError("替换需 --replace，新聊天可接对端原有范围。重设同一聊天起点用 --restart")
            self.ends[provider] = dict(session=src.session, generation=secrets.token_hex(12),
                                       origin=_origin(src), start=turns.anchor(src, self.project.roots),
                                       include=include, at=datetime.now(timezone.utc).isoformat())
            result.update(start="current_request" if include else "next_request", replaced=bool(old))
        self.read.clear()
        self.state["seen"].clear()
        self.state.pop("checked", None)
        self.state.pop("previews", None)
        self.save()
        return result

    def _reference(self, turn, item, pos=0):
        tag = _hash(self.project.name, self.ends, turn.questions[0].point,
                    item.point, item.kind, item.text, pos)
        return f"b{pos:x}.{tag[:24]}"

    def _excerpt(self, turn, item, budget):
        text = clip(item.text, budget)
        result = {"text": text}
        if text != item.text:
            result.update(bytes=len(item.text.encode()), expand_ref=self._reference(turn, item))
        return result

    def _render(self, turn, budget):
        """Reserve room for the latest update and the longest analysis."""
        first = turn.questions[0]
        query = turns.Event(first.point, "request", "\n".join(q.text for q in turn.questions), first.at)
        answers = turn.answers
        total = sum(len(a.text.encode()) for a in answers)
        allowance = min(300, max(80, budget - total)) if total <= budget else 300
        result = dict(at=answers[-1].at, request=self._excerpt(turn, query, allowance), answers=[])
        if turn.continuation:
            result["continuation"] = True
        rest = budget - len(result["request"]["text"].encode())
        sizes = [len(a.text.encode()) for a in answers]
        limits = [min(80, n) for n in sizes]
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
        for a, n in zip(answers, limits):
            entry = self._excerpt(turn, a, n)
            if len(answers) > 1:
                entry["at"] = a.at
            result["answers"].append(entry)
        return result

    def _load(self, who, replay):
        if not who:
            raise ValueError("缺少接收端身份，请核对绑定")
        self.verified(*who)
        other = "codex" if who[0] == "antigravity" else "antigravity"
        src = self.verified(other)
        if not replay:
            checked = self.state.setdefault("checked", {})
            version = _version(src)
            if checked.get(other) in ([version, False], [version, True]):
                return other, [], checked[other][1]
            checked.pop(other, None)
        groups, pending = turns.read(src, self.project.roots, self.ends[other],
                                     None if replay else self.read.get(other))
        pending = bool(pending or groups and not groups[-1].ready and not groups[-1].issue)
        if not replay and not any(g.ready or g.issue for g in groups):
            checked[other] = [version, pending]
        return other, groups, pending

    def resume(self, who, count=1, *, replay=False, reset=False):
        # The CLI commits the cursor only after a successful stdout flush.
        try:
            other, groups, pending = self._load(who, replay or reset)
        except turns.Superseded:
            return dict(status="superseded", superseded=True,
                        notice="交付位置或绑定起点失效。先用 --replay 核对，再用 --reset 恢复。起点失效时需在原端 bind --restart。")
        initial = replay or reset or other not in self.read
        ready = [g for g in groups if g.ready]
        selected = ready[-count:] if initial else ready[:count]
        out = dict(source=f"{other}@wsl:{self.ends[other]['session']}", turns=[])
        gaps = [g.issue for g in groups if g.issue]
        if gaps:
            out["gaps"] = list(dict.fromkeys(gaps))
        if pending:
            out["pending"] = True
        if reset:
            self.state.pop("checked", None)
            self.state.get("previews", {}).pop(who[0], None)
        budget = 3072 if count == 1 else 6144
        for g in selected:
            # Bound both text and reference overhead. Extra asynchronous
            # answers stay behind the cursor for the next incremental pull.
            spill = len(g.answers) > 12 and other == "antigravity"
            if spill:
                g = replace(g, answers=g.answers[:12], end=g.answers[11])
            cost = min(300, len("\n".join(q.text for q in g.questions).encode()))
            cost += sum(len(a.text.encode()) for a in g.answers)
            if out["turns"] and cost > budget:
                break
            rendered = self._render(g, budget)
            budget -= sum(len(a["text"].encode()) for a in [rendered["request"], *rendered["answers"]])
            out["turns"].append(rendered)
            if not replay:
                self.read[other] = dict(question=g.questions[0].point, answer=g.answers[-1].point,
                                        end=g.end.point, at=datetime.now(timezone.utc).isoformat())
            if spill:
                out["more"] = True
                break
        if reset and not out["turns"]:
            self.read.pop(other, None)
        if initial and len(ready) > len(selected):
            out["earlier"] = True
        if len(out["turns"]) < (len(selected) if initial else len(ready)):
            out["more"] = True
        out["status"] = "ok" if out["turns"] else "gap" if gaps else "pending" if out.get("pending") else "empty"
        return out

    def expand(self, who, ref):
        match = re.fullmatch(r"b([0-9a-f]{1,8})\.[0-9a-f]{24}", ref)
        if not match:
            raise ValueError("绑定引用无效")
        offset = int(match[1], 16)
        other, groups, _ = self._load(who, True)
        for g in groups:
            if not g.ready:
                continue
            q = g.questions[0]
            request = turns.Event(q.point, "request", "\n".join(i.text for i in g.questions), q.at)
            for item in [request, *g.answers]:
                if self._reference(g, item, offset) != ref:
                    continue
                body = clip(item.text[offset:], 3072)
                out = dict(source=other, at=item.at, role=item.kind, text=body)
                if offset + len(body) < len(item.text):
                    out["next_ref"] = self._reference(g, item, offset + len(body))
                return out
        raise ValueError("引用已失效、已换绑或原文发生变化")
