"""Opt-in, read-only release check of bound conversations. No live data in CI."""
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from functools import partial
import json
from unittest.mock import patch

from ai_bridge import binding, delivery, lookup, scope, store, turns
from ai_bridge.adapters import rollout
from ai_bridge.adapters.snapshot import metadata_request
from scripts import handoff


def context(client, fields):
    packet, shown = handoff.payload(client, fields)
    assert packet, "missing preview"
    text = (packet["hookSpecificOutput"]["additionalContext"] if client == "codex"
            else packet["injectSteps"][0]["userMessage"])
    limit = fields.get("_preview_bytes", 8192)
    assert limit in (8192, 12288, 16384)
    if fields.get("handoffs"):
        assert client == "antigravity" and shown["handoff_count"] == fields["handoff_count"]
        raw, prior = handoff.payload(client, {k: v for k, v in fields.items() if k != "handoffs"})
        assert all(shown.get(k) == v for k, v in prior.items())
        size = len(raw["injectSteps"][0]["userMessage"].encode())
        assert size <= limit
        limit = min(16384, size + 640)
        for hint in shown["handoffs"]:
            assert hint["expand_ref"] in text and hint["sender"][-6:] in text
    assert not any(k in shown for k in ("_preview_bytes",))
    assert 0 < len(text.encode()) <= limit
    if fields.get("mode") in ("initial", "incremental", "catch_up") and shown.get("turns"):
        # Coverage stays available for follow-up without a separate UI message.
        assert "systemMessage" not in packet
        missing = shown.get("omitted_earlier", 0)
        rows = shown["turns"]
        clipped = [i for i, row in enumerate(rows) if row.get("earlier_answers")
                   or any("expand_ref" in part for part in [row["request"], *row["answers"]])]
        assert clipped in ([], [0])
        if client == "codex":
            assert set(packet) == {"hookSpecificOutput"}
            header, body = text.split("\n", 1)
            assert "首句" not in header
            payload = json.loads(body)
            assert payload.get("omitted_earlier", 0) == missing
            assert payload.get("earlier_ref") == shown.get("earlier_ref")
            assert payload["turns"] == rows
        else:
            assert "批" not in text.splitlines()[0] and "首句" not in text.splitlines()[1]
            if missing:
                assert f"omitted_earlier={missing}" in text.splitlines()[-1]
                assert shown["earlier_ref"] in text.splitlines()[-1]
            for row in rows:
                for part in [row["request"], *row["answers"]]:
                    if "expand_ref" in part:
                        assert part["expand_ref"] in text
    return len(text.encode()), shown


def minimum(pair, batches, client, fields):
    """An independent witness of feasibility, built from original events.

    Retain the question, final answer, delivery receipt and all required
    references. Do not call the packer, clipper or its budget estimator.
    """
    last = batches[-1]
    q, a = last.request, last.answers[-1]
    row = dict(at=a.at, request=dict(text=q.text), answers=[dict(text=a.text)],
               refs=[pair._cite(last, q), pair._cite(last, a)])
    for key in ("interleaved", "backfilled", "continuation"):
        if getattr(last, key):
            row[key] = True
    if q.compacted:
        row["after_compact"] = True
    if any(part.after_failure for part in last.answers):
        row["after_child_error"] = True
    candidate = dict(fields, turns=[row])
    render = handoff._message if client == "codex" else handoff._display
    def size(packet):
        return len(render(handoff._fields(packet)).encode())

    if len(batches) > 1:
        candidate.update(omitted_earlier=len(batches)-1, earlier_ref=pair._range_ref(batches[:-1]),
                         gap_hint=binding.GAP_HINT)
    prior = last.answers[:-1]
    if not prior:
        return size(candidate)
    # A very short stage can cost less than a reference plus a gap notice.
    whole = dict(row, answers=[dict(text=e.text, at=e.at) for e in last.answers],
                 refs=[pair._cite(last, e) for e in (q, *last.answers)])
    row.update(earlier_answers=len(prior), earlier_answer_refs=[pair._cite(last, e) for e in prior])
    return min(size(dict(candidate, turns=[whole])),
               size(dict(candidate, omitted_answers=len(prior), gap_hint=binding.GAP_HINT)))


def check_window(pair, batches, client, totals):
    sender = "antigravity" if client == "codex" else "codex"
    fields = dict(source=sender, mode="catch_up" if len(batches) > 3 else "incremental",
                  status="ok", receipt="abcd1234")
    out = dict(fields, turns=[])
    count = 10 if len(batches) > 3 else 3
    fits = handoff._budget(client=client, receipt=fields["receipt"])
    positions = pair._pack_delta(batches, out, count, fits)
    gap = pair._remaining(batches, out, positions)
    size, shown = context(client, out)
    assert shown["from"] == sender
    omitted = shown.get("omitted_earlier", 0)
    assert omitted + len(shown["turns"]) == len(batches)
    if omitted:
        assert shown["earlier_ref"] == pair._range_ref(batches[:omitted])
    assert bool(gap) == bool(omitted or positions)
    if gap:
        assert gap["ref"] == pair._range_ref(batches[:omitted + bool(positions)])
    for i, (g, row) in enumerate(zip(batches[omitted:], shown["turns"], strict=True)):
        prior = row.get("earlier_answers", 0)
        assert row.get("earlier_answer_refs", []) == [pair._cite(g, e) for e in g.answers[:prior]]
        pieces = [row["request"], *([{"text": ""}] * prior), *row["answers"]]
        refs = [row["refs"][0], *row.get("earlier_answer_refs", []), *row["refs"][1:]]
        for j, (e, part, ref) in enumerate(zip([g.request, *g.answers], pieces, refs, strict=True)):
            assert ref == pair._cite(g, e)
            start, stop = len(e.text), 0
            if not i and positions:
                start = positions["offsets"][j]
                if "stops" in positions:
                    stop = positions["stops"][j]
            assert part["text"] == e.text[:start]
            assert part.get("tail", "") == (e.text[stop:] if stop else "")
    row = shown["turns"][-1]
    last = batches[-1]
    full = row["request"]["text"] == last.request.text and row["answers"][-1]["text"] == last.answers[-1].text
    limit = out.get("_preview_bytes", 8192)
    if not last.answers[-1].progress:
        needed = minimum(pair, batches, client, fields)
        expected = next((b for b in (8192, 12288, 16384) if needed <= b), 16384)
        if limit != expected:
            # A second step may buy the entire delta, never just more fragments.
            assert limit == expected + 4096 and not gap and len(batches) <= count
            smaller = dict(fields, turns=[], _preview_bytes=expected)
            offsets = pair._pack_window(batches, smaller, count, partial(fits, limit=expected),
                                        limit=max(binding.PAGE_BYTES, expected))
            assert pair._remaining(batches, smaller, offsets), "unnecessary preview growth"
            previous, _ = context(client, smaller)
            assert size <= previous + 1536, "whole-delta premium too high"
            totals["completed_delta"] += 1
        assert full or needed > 16384, "avoidable truncation"
    totals[f"tier_{limit}"] += 1
    totals["windows"] += 1
    totals["full_question_final"] += int(full)
    totals["max_bytes"] = max(totals["max_bytes"], size)


def verify_interruption(pair, peer, groups, result, totals):
    """Accept real interrupted Codex turns only with independent evidence from native intervals."""
    assert peer == "codex" and result["status"] in ("ok", "gap")
    src = pair.verified(peer)
    pages = turns._pages(src)
    observed = Counter()
    event_map = {
        ("task_started",): "上轮中断",
        ("task_started", "turn_aborted"): "对端错误或中断",
        ("task_started", "error"): "对端错误或中断",
        ("task_started", "error", "turn_aborted"): "对端错误或中断",
        ("task_started", "turn_aborted", "error"): "对端错误或中断",
        ("task_started", "task_complete"): "任务结束但缺少可见终答",
    }
    for i, g in enumerate(groups):
        if not g.issue or g.issue == turns.WAITING_CHILD:
            continue
        assert g.task_start and not g.answers
        start = g.task_start
        if i + 1 < len(groups):
            following = groups[i + 1]
            assert following.task_start
            stop = following.task_start
        else:
            following = None
            stop = [len(pages) - 1, pages[-1].end]
        assert stop[1] is not None and start[:2] < stop[:2]
        events = []
        started = None
        for page_num in range(start[0], stop[0] + 1):
            page = pages[page_num]
            with rollout.open_log(page.path) as fd:
                fd.seek(start[1] if page_num == start[0] else 0)
                end = stop[1] if page_num == stop[0] else page.end
                assert end is not None
                while fd.tell() < end:
                    record = json.loads(fd.readline(end - fd.tell()))
                    data = record.get("payload") or {}
                    if record.get("type") == "event_msg":
                        ev = data.get("type")
                        if ev in ("task_started", "turn_aborted", "task_complete", "error"):
                            events.append(ev)
                            if ev == "task_started":
                                assert started is None
                                started = data["turn_id"]
                            elif ev == "task_complete":
                                assert not data.get("last_agent_message")
                    elif record.get("type") == "response_item" and data.get("role") == "assistant":
                        assert data.get("phase") == "commentary"
        assert started and started == g.questions[0].turn
        if following is not None:
            assert started != following.questions[0].turn
        expected_issue = event_map[tuple(events)]
        assert expected_issue == g.issue
        observed[expected_issue] += 1
    assert observed and set(result["gaps"]) <= set(observed)
    if result["status"] == "ok":
        batches = list(binding._batches(groups))
        assert 0 < len(result["turns"]) <= len(batches)
        for g, row in zip(reversed(batches), reversed(result["turns"]), strict=False):
            assert pair._cite(g, g.answers[-1]) in row["refs"]
    totals["verified_interruptions"] += sum(observed.values())


def check_current(pair, who, peer, groups, totals):
    """Try the current delivery on a copy and compare every fill to native slices."""
    client, _ = who
    src = pair.verified(*who)
    delivery.settle(pair, src)
    result = pair.resume(who, fits=handoff._budget(client=client, receipt="abcd1234"))
    assert result["status"] in ("ok", "empty", "pending", "gap")
    if result.get("gaps"):
        verify_interruption(pair, peer, groups, result, totals)
    if result.get("turns"):
        result["receipt"] = "abcd1234"
    _, shown = context(client, result)
    if shown.get("turns"):
        assert shown["from"] == peer
    repeat = deepcopy(pair).resume(who)
    assert not repeat.get("turns") and repeat["status"] in ("empty", "pending")
    cursor = deepcopy(pair.read.get(peer, {}))
    if cursor.get("batch"):
        assert pair.last_delivery(who)["status"] == "ok"
    if not cursor.get("gap"):
        return
    expected = []
    for span in cursor["gap"]["spans"]:
        if isinstance(span, dict):
            selected = pair._checked_range(peer, groups, span["ref"])
        else:
            selected = pair._between(peer, groups, *span)
            span = {}
        for g in selected:
            totals["fill_batches"] += 1
            for n, e in enumerate([g.request, *g.answers]):
                start, stop = 0, None
                if g is selected[-1] and "offsets" in span:
                    start = span["offsets"][n]
                    if "stops" in span:
                        stop = span["stops"][n] or None
                if text := e.text[start:stop]:
                    expected.append((pair._cite(g, e), text))
    seen = pos = pages = 0
    token = True
    while token:
        page = pair.fill(who, bulk=token)
        pages += 1
        assert page["source"] == peer and page["turns"]
        assert len(store.json_line(page).encode()) + 1 <= 12288
        assert page.get("page", 1) == pages == page.get("page_end", 1)
        assert page.get("complete", True) == (pages == page.get("pages", 1))
        assert page.get("complete", True) == ("next_range" not in page)
        for row in page["turns"]:
            for ref, part in zip(row["refs"], [row["request"], *row["answers"]], strict=True):
                if text := part["text"]:
                    key, body = expected[seen]
                    assert key == ref and part.get("offset", 0) == pos and body.startswith(text, pos)
                    pos += len(text)
                    if pos == len(body):
                        pos = 0
                        seen += 1
        assert pair.read[peer]["answer"] == cursor["answer"]
        if page.get("read_only"):
            assert pair.read[peer] == cursor
        token = page.get("next_range")
    assert pos == 0 and seen == len(expected)
    totals.update(fill_pages=pages, fill_slices=seen)


def check_received(pair, src, groups, totals):
    """Check a real receiving task even if the live cursor has already passed it."""
    owners = [g for g in groups if g.recoverable and g.handoffs]
    if not owners:
        return
    hints = lookup.handoff_hints(pair, src, owners)
    if not hints:
        return  # The receiver or every sender may be restricted.
    entries = list(scope.profiles(scope.home() / "config"))
    refs = [h["expand_ref"] for h in hints["handoffs"]]
    snapshots = {}
    for h in hints["handoffs"]:
        hit = lookup.expand(entries, h["expand_ref"], 4096, False, snapshots, refs)
        assert (hit["role"], hit["author"]) == ("handoff", "agent")
        assert (hit["source"], hit["sender"]) == (scope.key(src), h["sender"])
        assert h["question_ref"] in {pair._cite(g, g.request) for g in owners}
        assert len(h["excerpt"].encode()) <= 96
        if not hit.get("next_ref"):
            assert " ".join(hit["text"].split()).startswith(h["excerpt"].removesuffix("…"))
        totals["handoffs_expanded"] += 1
    totals["handoffs_seen"] += hints["handoff_count"]


def replay():
    totals = Counter()
    for _, project in scope.profiles(scope.home() / "config"):
        pair = binding.Pair(project)
        if len(pair.ends) != 2:
            continue
        for client, entry in pair.ends.items():
            with metadata_request():
                src = pair.peer((client, entry["session"]))
                groups, _ = turns.read(src, project, pair.ends[src.provider], incremental=src.provider == "codex")
                check_received(pair, src, groups, totals)
                check_current(deepcopy(pair), (client, entry["session"]), src.provider, groups, totals)
            ready = list(binding._batches(groups))
            totals["directions"] += 1
            totals["batches"] += len(ready)
            for end in range(max(1, len(ready)-63), len(ready)+1):
                for width in (1, 3, 20):
                    if end >= width:
                        check_window(pair, ready[end-width:end], client, totals)
                # Change the reporting order and final length only in RAM.
                g = ready[end-1]
                if len(g.answers) > 1 and not g.answers[-1].progress:
                    final = replace(g.answers[-1], text=g.answers[-1].text[:2200])
                    probe = replace(g, answers=[*reversed(g.answers[:-1]), final], end=final)
                    check_window(pair, [probe], client, totals)
                    totals["variants"] += 1
        assert pair.raw == store.read_private(pair.path), "binding changed during replay"
    assert totals["windows"], "no eligible data"
    return totals


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run with assertions enabled")
    with patch.object(store, "atomic_write", side_effect=AssertionError), \
            patch.object(binding.Pair, "save", side_effect=AssertionError):
        try:
            print(json.dumps(replay(), sort_keys=True))
        except Exception as error:
            # CLI output must not contain native messages, paths, IDs or references.
            raise SystemExit("Replay failed: " + type(error).__name__) from None
