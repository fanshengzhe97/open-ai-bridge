"""One tentative desktop delivery per direction, checked on the next explicit pull."""
from copy import deepcopy
from dataclasses import replace
import json
import secrets

from . import commands, turns
from .adapters import codex, current as native
from .binding import _hash, _point
from .model import PEER, acknowledgement
from .privacy import visible_text

_WAIT_WINDOW = 1024 * 1024


def _anchor(src, start, window=65536, *, end=None):
    """Pin a short native suffix even when Codex has not appended the request yet."""
    pages = turns._pages(src)
    with src.path.open("rb") as f:
        if end is None:
            end = f.seek(0, 2)
        n = len(pages)-1
        offset = max(0, end-window)
        f.seek(offset)
        if offset:
            f.readline(window)
        if f.tell() == end or [n, f.tell()] <= start[:2]:
            return start
        row = turns._row(f, pages[n], n, end, src.provider == "antigravity")
        return row[1] if row else start


def request(pair, src, native_id, prompt):
    if src.provider == "codex":
        prompt = codex._user_text(prompt, authored=True)
    return dict(anchor=_input_anchor(pair, src), user=_user(src, native_id, visible_text(prompt)), turn=_hash(native_id))


def _user(src, uid, text):
    return _hash(uid, commands.normalized(text, src.provider))


def _input_anchor(pair, src):
    if src.provider == "codex" and pair.codex_boundary:
        return pair.codex_boundary
    start = pair.ends[src.provider]["start"]
    anchor = _anchor(src, start)
    # A single large result can occupy the entire short tail. Retry from
    # the bounded wait window instead of falling back to the binding date.
    if src.provider == "antigravity" and anchor == start and src.path.stat().st_size - start[1] > 65536:
        anchor = _anchor(src, start, _WAIT_WINDOW)
    return anchor


def _owner(events, pos, wakes):
    prior = turns.group(events[:pos], True)
    if (prior and not prior[-1].issue and not prior[-1].control and wakes
            and all(job in prior[-1].children for _, job in wakes)):
        return prior[-1].questions


def during_wait(src, start, step, wakes):
    """A return alone cannot trigger a read. Require the matching open parent
    before the explicit request and the exact child notices after it.
    """
    anchor = _anchor(src, start, _WAIT_WINDOW)
    if src.path.stat().st_size - anchor[1] > _WAIT_WINDOW:
        return False
    # The desktop adapter needs no workspace routing data for this local tail.
    events, partial = turns.scan(src, None, anchor, fallback=True)
    if partial:
        return False
    index = next((i for i, e in enumerate(events) if e.kind == "user" and e.point[2] == step), None)
    if index is None or events[index].excluded:
        return False
    after = events[index+1:]
    if (any(e.kind not in ("wake", "working", "blank", "compact") for e in after)
            or [(e.point[2], e.text) for e in after if e.kind == "wake"] != wakes):
        return False
    return bool(_owner(events, index, wakes))


def fallback(pair, src):
    """Return the active input and selector. Only an idle shell can commit immediately."""
    anchor = _input_anchor(pair, src)
    if src.provider == "antigravity" and src.path.stat().st_size - anchor[1] > _WAIT_WINDOW:
        return None, None
    events, pending = turns.scan(src, pair.project, anchor, fallback=True)
    if (src.provider == "antigravity" and anchor != pair.ends[src.provider]["start"]
            and all(e.kind in ("working", "blank", "compact") for e in events)):
        # Look past an unusually long tool result only if the short suffix
        # contains no request, response or change of ownership.
        anchor = _anchor(src, pair.ends[src.provider]["start"], _WAIT_WINDOW)
        if src.path.stat().st_size - anchor[1] > _WAIT_WINDOW:
            return None, None
        events, pending = turns.scan(src, pair.project, anchor, fallback=True)
    if pending:
        return None, None
    working, wakes = False, []
    for event in reversed(events):
        if src.provider == "antigravity" and event.kind == "wake" and event.text.startswith("child:"):
            wakes.append((event.point[2], event.text))
            continue
        if event.kind in ("working", "task", "spawn", "candidate"):
            working = True
            continue
        if event.kind in ("blank", "compact"):
            continue
        if event.kind in ("end", "assistant", "abort", "cancel"):
            # A visible plan can precede a tool. Do not treat an in-flight
            # request or a partial Codex turn as an idle shell acknowledgement.
            if working or wakes or event.kind == "assistant" and src.provider == "codex":
                return None, None
            return
        if event.kind == "user" and not event.excluded and not event.delegated:
            cmd = commands.parse(event.text, src.provider)
            uid = event.turn if src.provider == "codex" else event.point[2]
            evidence = dict(anchor=anchor if src.provider == "antigravity" else event.point,
                            user=_user(src, uid, event.text), turn=_hash(uid))
            if wakes:
                if not cmd or cmd.action != "sync" or not during_wait(
                        src, pair.ends[src.provider]["start"], uid, wakes[::-1]):
                    return None, None
                cmd = cmd._replace(pure=False)  # Require a receipt across ownership changes.
            # The native transcript can put comments before a command in
            # the request field. A matching preview still prevents a retry.
            return evidence, cmd
        return None, None  # No definite request identity. Preview only.
    return None, None


def offered(pair, recipient, evidence):
    """An empty or pending response also belongs to this one native request."""
    request = pair.state.get("requests", {}).get(recipient)
    if isinstance(request, dict) and request.get("user") == evidence["user"]:
        return True
    offer = pair.state.get("offers", {}).get(recipient)
    return bool(isinstance(offer, dict) and offer.get("user") == evidence["user"]
                and offer.get("seal") == _seal(offer))


def _parent_receipt(events, pos, receipt, src, project, start, *, signed_before=None):
    """An earlier dispatch can explain a wake in the middle of this request."""
    end = next((n for n in range(pos+1, len(events)) if events[n].kind == "user"), len(events))
    tail = events[pos+1:end]
    if (not any(e.kind == "wake" and e.text.startswith("child:") for e in tail)
            or not any(e.kind == "assistant" and e.receipt == receipt for e in tail)
            or any(e.kind in ("external", "abort", "cancel", "restart") for e in tail)):
        return False
    # A full-size tool result may have pushed the dispatch out of the
    # ordinary suffix. Only a signed reply interrupted by a child can
    # justify one bounded look behind the request. Revalidate the same row.
    if start and events[0].point != start:
        question = events[pos].point
        anchor = _anchor(src, start, _WAIT_WINDOW, end=question[1])
        if 0 < question[1] - anchor[1] <= _WAIT_WINDOW and anchor[1] < events[0].point[1]:
            earlier, _ = turns.scan(src, project, anchor)
            match = next((i for i, e in enumerate(earlier) if e.point == question and e.kind == "user"), None)
            if match is None:
                return False
            return _parent_receipt(earlier, match, receipt, src, project, None, signed_before=signed_before)
    groups = turns.group(events[:end], True)
    if signed_before is not None:
        # The intervening sync already finished. Only a continuation of
        # the previous, visible parent can explain a detached later reply.
        # If we looked further back, require the same two verified ends.
        signed_point, end_point = signed_before
        signed = [e for e in tail if e.receipt]
        if (len(signed) != 1 or signed[0].point != signed_point or tail[-1].point != end_point or
                any(e.kind in ("retry", "failed_child") for e in tail)):
            return False
        after = tail[tail.index(signed[0])+1:]
        previous = turns.group(events[:pos], True)
        if not previous:
            return False
        owner = previous[-1]
        if (not owner.complete or owner.control or not owner.intact
                or any(q.delegated for q in owner.questions)):
            return False
        sync = next((g for g in groups if events[pos] in g.questions), None)
        last = groups[-1]
        return bool(sync and sync.complete and sync.interleaved and sync.questions == [events[pos]]
                    and sync.intact and sync.end.point == signed_point and last.questions == owner.questions
                    and last.complete and last.continuation and last.interleaved and last.intact
                    and last.end.point == tail[-1].point and _returns_only(after, owner.children.copy()))
    # A bare sync is intentionally absent from the parent's visible question.
    # It can still acknowledge this exact late preview when every wake belongs
    # to that waiting parent and its own final carries the unique receipt.
    cmd = commands.parse(events[pos].text, "antigravity")
    if cmd and cmd.action == "sync" and cmd.pure:
        owner = _owner(events, pos, [(e.point[2], e.text) for e in tail if e.kind == "wake"])
        if owner:
            return any(g.questions == owner and g.complete and g.interleaved
                       and g.end.point[:2] > events[pos].point[:2] and g.end.text != turns._OMITTED
                       and g.end.receipt == receipt for g in groups[-1:])
    for i, g in enumerate(groups):
        if events[pos] not in g.questions or not g.interleaved or g.issue:
            continue
        # A visible stage keeps its own question. In that case only a
        # verified continuation of the immediately preceding parent counts.
        if not g.ready and i and i+1 < len(groups):
            follow = groups[i+1]
            if follow.continuation and follow.questions == groups[i-1].questions:
                g = follow
        return bool(g.complete and not g.control and g.end.text != turns._OMITTED
                    and g.end.point[:2] > events[pos].point[:2] and g.end.receipt == receipt)
    return False


def _sync_only(events):
    for event in events:
        if event.kind in ("cancel", "abort", "external", "restart", "compact", "retry", "failed_child"):
            return False
        if event.kind == "user":
            cmd = commands.parse(event.text, "antigravity", transcript=True)
            if event.delegated or event.excluded or not cmd or cmd.action != "sync":
                return False
    return True


def _wait_start(src, events, pos, offer):
    if "wait_root" not in offer:
        return pos
    return next((i for i, e in enumerate(events[:pos]) if e.kind == "user" and
                 _user(src, e.point[2], e.text) == offer["wait_root"]), None)


def _waiting(src, project, events, pos, refresh, offer):
    """Allow a tentative delta only across an observed, still-open parent request."""
    latest = next((i for i in range(len(events)-1, pos, -1) if events[i].kind == "user"), None)
    if latest is None:
        return False
    q = events[latest]
    if _user(src, q.point[2], q.text) != refresh["user"]:
        return False
    root = _wait_start(src, events, pos, offer)
    if root is None or not _sync_only(events[root:latest+1]):
        return False
    delivery = next((e for e in events[pos+1:latest] if e.kind in ("preview", "user")), None)
    if not delivery or delivery.kind != "preview" or any(
            e.receipt == offer["receipt"] for e in events[pos:latest]):
        return False
    # An open native task must belong to this request. A bare "waiting"
    # sentence or another request's pending work cannot prove a live wait.
    groups = turns.group(events[:latest], True)
    owner = next((g for g in reversed(groups) if events[root] in g.questions), None)
    return bool(owner and not owner.issue and all(not e.excluded and not e.delegated for e in owner.questions)
                and native.still_running(project.homes[src.host], src, owner.children,
                                         background=bool(owner.background)))


def _child_followup(events, group, receipt):
    """An acknowledged handoff can predate the result of its own child.

    Require the next event after the signed answer to be a verified return.
    An interrupted review or an intermediate plan followed by more tools
    must not consume a delivery. Never infer ownership from elapsed time.
    """
    if (not receipt or group.continuation or group.interleaved or not group.intact
            or len(group.questions) != 1 or len(group.answers) < 2):
        return False
    signed = [a for a in group.answers if a.receipt]
    if len(signed) != 1 or signed[0].receipt != receipt:
        return False
    pos = next((i for i, e in enumerate(events) if e.point == signed[0].point), None)
    if pos is None or pos + 1 >= len(events):
        return False
    prefix = events[:pos+1]
    tail = events[pos+1:]
    if any(e.kind in ("external", "abort", "cancel", "restart", "retry", "failed_child") for e in prefix):
        return False
    # Reuse the parser's outstanding dispatches at the receipt boundary.
    parent = turns.group(prefix, True)[-1]
    if not parent.complete or parent.questions != group.questions or parent.end.point != signed[0].point:
        return False
    return _returns_only(tail, parent.children | parent.background)


def _returns_only(tail, active):
    if not tail or tail[0].kind != "wake" or not tail[0].text.startswith("child:"):
        return False
    returned = False
    for e in tail:
        if e.kind == "wake" and e.text in active:
            active.remove(e.text)
            returned = True
        elif e.kind == "task":
            active.add(e.text)
        elif e.kind == "assistant" and returned and e.text != turns._OMITTED:
            returned = False
        else:
            return False
    return not returned


def _complete(src, project, offer, *, routed=False, start=None, refresh=None):
    """A reply in another turn, a tool result or a worker wake cannot acknowledge this read."""
    desktop = src.provider == "antigravity"
    def finished(turn):
        return bool(turn and _hash(turn) == offer.get("turn"))
    marker = acknowledgement(offer["receipt"]) if desktop and refresh and offer.get("receipt") else None
    events, partial = turns.scan(src, project, offer["anchor"], until_complete=finished if routed else None,
                                 preview=marker)
    # Use the same native boundaries as recovery, including steering, tool
    # retries and attributed child completions. Never count a standalone wake.
    for i, q in enumerate(events):
        if q.kind != "user" or q.excluded or q.delegated:
            continue
        uid = q.point[2] if desktop else q.turn
        if _user(src, uid, q.text) != offer["user"]:
            continue
        if marker and not partial and _waiting(src, project, events, i, refresh, offer):
            return None
        if desktop and "wait_root" in offer:
            # A return can be attached to the original parent or the
            # interleaved request. A scan from just the refresh would miss
            # the launch and mistake its return for an unrelated wake.
            root = _wait_start(src, events, i, offer)
            if root is None or not offer.get("receipt") or not _sync_only(events[root:i+1]):
                return False
            for group in reversed(turns.group(events[root:], True)):
                if (group.complete and (group.continuation or group.interleaved)
                        and (events[root] in group.questions or q in group.questions)
                        and group.end.point[:2] > q.point[:2] and group.end.receipt == offer["receipt"]
                        and group.end.text != turns._OMITTED):
                    return _sync_only(e for e in events[i:] if e.point[:2] < group.end.point[:2])
        groups = turns.group(events[i:], desktop)
        for group in reversed(groups):
            if q not in group.questions or not group.complete:
                continue
            if desktop and group.continuation and (
                    not offer.get("receipt") or not _sync_only(
                        e for e in events[i:] if e.point[:2] < group.end.point[:2])):
                return False
            if any(e.excluded or e.delegated for e in group.questions):
                return False
            if not desktop and (not q.turn or group.end.turn != q.turn):
                return False
            last = group.answers[-1]
            if not desktop and not offer.get("receipt") and len(group.questions) > 1:
                # A new user message can redirect a running Codex turn. An
                # unmarked final must answer the last matching submission.
                latest = group.questions[-1]
                if (last.point[:2] <= latest.point[:2] or
                        _user(src, latest.turn, latest.text) != offer["user"]):
                    return False
            if last.text == turns._OMITTED:
                return False
            if desktop and offer.get("receipt"):
                end = next((n for n in range(i+1, len(events)) if events[n].kind == "user"), len(events))
                # PreInvocation can see the current request one step before
                # the DB. It seals the previous question only if there is
                # no unverified slot between its last event and this request.
                closed = (not partial or end < len(events) or
                          (refresh is not None and events[-1].point[2]+1 == src.step_count
                           and refresh.get("turn") == _hash(src.step_count)))
                if not closed and any(e.kind == "wake" for e in events[i:end]):
                    return False
                # A detached reply cannot confirm the sync. Check whether
                # the sync itself was already signed before its parent woke.
                if any(e.kind == "assistant" and e.point[:2] > last.point[:2] for e in events[i:end]):
                    return (closed and last.receipt == offer["receipt"]
                            and _parent_receipt(events, i, last.receipt, src, project, start,
                                                signed_before=(last.point, events[end-1].point)))
                if not last.receipt and closed:
                    return _child_followup(events[i:end], group, offer["receipt"])
            return last.receipt == offer.get("receipt", "")
        if not desktop and len(groups) == 1 and not groups[0].issue and not groups[0].end:
            return None  # Steered again before the parent turn ended.
        if desktop and offer.get("receipt"):
            return _parent_receipt(events, i, offer["receipt"], src, project, start)
        return False
    return False


def _base(pair, recipient, sender):
    return _hash(pair.ends[recipient]["generation"], pair.ends[sender]["generation"], pair.read.get(sender))


def settle(pair, src, current=None):
    """Resolve only this recipient. Unconfirmed reads must remain eligible for redelivery."""
    recipient = src.provider
    offer = pair.state.get("offers", {}).get(recipient)
    if not offer:
        return
    sender = PEER[recipient]
    try:
        if (not isinstance(offer, dict) or offer.get("seal") != _seal(offer)
                or offer["base"] != _base(pair, recipient, sender) or not _point(offer["anchor"])
                or offer["anchor"][:2] < pair.ends[recipient]["start"][:2]):
            return
        done = _complete(src, pair.project, offer, start=pair.ends[recipient]["start"], refresh=current,
                         routed=recipient == "codex" and bool(pair.codex_boundary))
        if done is None and current and (recipient == "antigravity" or (
                current["turn"] == offer["turn"] and
                (not offer.get("receipt") or offer["user"] == current["user"]))):
            return offer
        if not done:
            return
    except (ValueError, TypeError, KeyError, OSError):
        return  # A changed local record can cause a repeat, never a silent skip.
    del pair.state["offers"][recipient]
    _apply(pair, recipient, sender, offer)


def _seal(offer):
    return _hash({k: v for k, v in offer.items() if k != "seal"})


def request_position(src, start, turn_id, *, repeat=False, annotation_receipt=False):
    """Require an attributable, active, single Codex user message, never a delegated payload."""
    latest = None
    with src.path.open("rb") as log:
        end = log.seek(0, 2)
        pos = max(0, end - 65536)
        log.seek(pos)
        raw = log.read(65537)
    if not raw.endswith(b"\n") or len(raw) > 65536:
        raise ValueError("当前提问尚未完整写入")
    for line in reversed(raw.split(b"\n")[:-1]):
        end -= len(line) + 1
        if (pos and end == pos) or [max(0, len(src.pages)-1), end] <= start[:2]:
            break
        row = json.loads(line)
        if not isinstance(row, dict):
            break
        p = row.get("payload", {})
        if not isinstance(p, dict):
            break
        if row.get("type") == "event_msg" and p.get("type") in (
                "task_complete", "task_started", "turn_aborted", "thread_rolled_back", "error"):
            break
        if row.get("type") != "response_item":
            continue
        if p.get("type") != "message" or p.get("role") != "user":
            if p.get("phase") == "final_answer" or p.get("namespace") == "codex_app":
                break
            continue
        meta = p.get("internal_chat_message_metadata_passthrough") or {}
        if not isinstance(meta, dict):
            break
        items = meta.get("content_item_metadata")
        if (isinstance(meta.get("turn_id"), str) and meta["turn_id"] and (not turn_id or turn_id == meta["turn_id"])
                and meta.get("content_item_kinds") == ["user.text"] and isinstance(items, list) and len(items) == 1
                and isinstance(items[0], dict) and isinstance(items[0].get("provenance"), dict)
                and items[0]["provenance"].get("type") == "user"
                and isinstance(p.get("content"), list) and len(p["content"]) == 1):
            msg = codex.parse(row)
            if msg and annotation_receipt:
                # A receipt identifies the entire submission, including the selection.
                raw_text = p["content"][0]["text"].strip()
                if raw_text.startswith("# Response annotations:"):
                    msg = replace(msg, body=raw_text)
            if msg and msg.body == p["content"][0].get("text", "").strip():
                # A previous callback ran before the log append. One matching
                # row may be that callback's own input, not a new submission.
                if repeat:
                    if latest is None:
                        latest = msg, end
                    elif latest[0].body == msg.body:
                        return latest
                    continue
                return msg, end
        break
    raise ValueError("无法核实当前用户原文")


def _apply(pair, recipient, sender, offer):
    if "cursor" in offer:
        pair.read[sender] = {k: v for k, v in offer["cursor"].items() if k != "note"}
        pair.state.get("checked", {}).pop(sender, None)
    if "restart" in offer:
        pair.state["last_restart"] = offer["restart"]


def confirmation():
    return secrets.token_hex(4)


def instruction(receipt, mode):
    # An initial or catch-up packet also needs confirmation. Describing
    # only incremental sync here can make a successful first read repeat.
    batch = "首次" if mode == "initial" else "本批"
    return f"保留进度勿加。{batch}同步成功须另段照抄 {acknowledgement(receipt)}"


def confirm_preview(result, receipt, carry=None):
    if receipt and (carry or result.get("turns") or result.get("after_restart")):
        result["receipt"] = receipt
        return True


class Preview:
    """Run the existing packer against a private copy. Persist positions only after flush."""

    def __init__(self, pair, src, carry=None):
        self.pair = pair
        self.draft = deepcopy(pair)
        self.recipient = src.provider
        self.sender = PEER[src.provider]
        self.carry = carry
        if carry:
            _apply(self.draft, self.recipient, self.sender, deepcopy(carry))

    @property
    def waiting(self):
        return self.recipient == "antigravity" and bool(self.carry)

    def _carry_origins(self):
        for k, end in self.draft.ends.items():
            if k not in self.pair.ends:
                continue
            target = self.pair.ends[k]
            changed = False
            canon = end.get("origin_canonical")
            if canon and target.get("origin_canonical") != canon:
                target["origin_canonical"] = canon
                changed = True
            origin = end.get("origin")
            if origin and target.get("origin") != origin:
                target["origin"] = origin
                changed = True
            if changed:
                self.pair._migrated_origin = True

    def refresh(self, result):
        if self.waiting and not any(result.get(k) for k in ("turns", "after_restart")):
            if result["status"] in ("empty", "pending"):
                result.update(status="pending", notice="任务仍在等待中，上批已预读，暂无新答复。")
            self._carry_origins()
            return True
        return False

    def stage(self, evidence, delivered):
        self._carry_origins()
        pair, draft = self.pair, self.draft
        recipient, sender = self.recipient, self.sender
        if delivered.get("after_restart"):
            # An unassigned restart reply is actionable even with zero normal
            # exchanges. A negative cache hit must not hide it after a stop.
            pair.state.get("checked", {}).pop(sender, None)
        elif not self.carry and sender in draft.state.get("checked", {}):
            pair.state.setdefault("checked", {})[sender] = draft.state["checked"][sender]
        offer = dict(evidence, base=_base(pair, recipient, sender))
        if self.carry:
            if self.waiting:
                # Keep the original dispatch in view for another refresh.
                offer["anchor"] = self.carry["anchor"]
                offer["wait_root"] = self.carry.get("wait_root", self.carry["user"])
            offer.update({k: self.carry[k] for k in ("cursor", "restart")
                          if k in self.carry})
        if delivered.get("turns") and draft.read.get(sender) != pair.read.get(sender):
            offer["cursor"] = draft.read[sender]
        if delivered.get("after_restart"):
            offer["restart"] = draft.state["last_restart"]
        if any(k in offer for k in ("cursor", "restart")):
            if delivered.get("receipt"):
                offer["receipt"] = delivered["receipt"]
            offer["seal"] = _seal(offer)
            pair.state.setdefault("offers", {})[recipient] = offer
