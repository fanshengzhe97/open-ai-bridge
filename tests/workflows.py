"""Deterministic desktop workflows with a separate ledger of *authored* messages.

Run with PYTHONPATH=src python3 -B -m tests.workflows --cases 10000 --jobs 3.
No live client, private fixtures, network, index or text-derived expectations.
"""
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
import json
import random
import sys
import uuid

from scripts import handoff
from tests import test_handoff, test_wait_receipts
from tests.test_delivery import marker
from tests.test_automatic import decoded
from tests.test_lifecycle import CP
from tests.test_restarts import notice


def require(ok, reason):
    if not ok:
        raise AssertionError(reason)


def run(actions):
    hook = test_handoff.HandoffTests()
    stats = Counter()
    path = sys.path.copy()
    try:
        hook.setUp()
        f = hook.f
        f.link("--future-only")
        jobs = test_wait_receipts.WaitReceipts()
        jobs.f = f
        # Only appending an authored answer adds a ledger entry. No Bridge
        # parser, cursor, observed result or timestamp determines ownership.
        ledger = {"codex": [], "antigravity": []}
        history = {f.a: False, f.c: False}

        def pull(source, expected=None):
            actor = f.c if source == "antigravity" else f.a
            out = f.pull(actor=actor)
            require("NO_OUTPUT" not in str(out) and "NEVER_SHARE" not in str(out), "non-shareable body")
            require(out["source"] == (f.c if actor == f.a else f.a), "wrong side")
            want = ledger[source] if expected is None else expected
            got = [(row["request"]["text"], answer["text"]) for row in out["turns"]
                   for answer in row["answers"]]
            require(got == want, ("delivery", source, got, want))
            stats["verified_answers"] += len(want)
            if expected is None:
                want.clear()
            return out

        def review(side, label, kind, editor=None):
            source = "codex" if side == "antigravity" else "antigravity"
            pull(side)
            pull(source)
            q, a = "check-" + label, "evidence-" + label
            if source == "antigravity":
                f.ag("question", q)
                f.ag("reply", a)
            else:
                f.turn(q, a)
            ledger[source].append((q, a))
            prompt = "【同步】 review-" + label
            if side == "codex":
                e = hook.cx_event(prompt, log=True) | dict(transcript_path=str(f.cpath))
            else:
                e = hook.ag_input(prompt)
            data = []
            handoff.deliver(side, e, prompt, data.append)
            require(len(data) == 1 and a in str(data[0]), "missing preview")
            require(decoded(data[0])["from"] == source, "wrong provenance")
            handoff.deliver(side, e, prompt, data.append)
            require(len(data) == 1, "duplicate callback")
            if kind == "abort":
                if side == "codex":
                    f.cx("event_msg", type="turn_aborted", turn_id=e["turn_id"])
                else:
                    f.ag("reply", "", status="CANCELED")
            else:
                reply = "judgement-" + label
                if kind == "split":
                    for block in (reply, marker(data[0])):
                        f.message("assistant", block, "final_answer", e["turn_id"])
                    f.cx("event_msg", type="task_complete", turn_id=e["turn_id"])
                else:
                    hook.finish(e, data[0], logged=True, answer=reply, confirm=kind == "review")
                ledger[side].append((prompt, reply))
                if kind in ("review", "split"):
                    ledger[source].clear()
            if editor:
                # An option change on either side must leave the receipt
                # decision to the native reply, including failed deliveries.
                flag = "--no-history" if history[editor] else "--history"
                require(not f.cli("bind", flag, actor=editor)["unchanged"], "unchanged option")
                history[editor] = not history[editor]
                stats["rebind"] += 1
            pull(source)
            pull(side)

        for idx, (action, side, n) in enumerate(actions):
            stats[action] += 1
            label = str(idx) + "-" + str(n)
            q, a = "q" + label, "a" + label
            if action == "split":
                review("codex", label, action)
            elif action == "roundtrip":
                review("antigravity", label + "a", "review")
                review("codex", label + "c", "review")
            elif action in ("review", "abort", "unconfirmed"):
                review(side, label, action, (f.c, f.a, None, None)[n % 4])
            elif action == "steer":
                tid = str(uuid.uuid4())
                f.cx("event_msg", type="task_started", turn_id=tid)
                f.message("user", q, tid=tid)
                f.message("assistant", "status-" + label, "commentary", tid)
                live = pull("codex").get("in_progress", {})
                require((live.get("request"), live.get("update")) == (q, "status-" + label), "live stage")
                f.message("user", "extra-" + label, tid=tid)
                f.message("assistant", a, "final_answer", tid)
                pull("codex")
                f.cx("event_msg", type="task_complete", turn_id=tid)
                ledger["codex"].append((q + "\nextra-" + label, a))
            elif action == "worker":
                pull("antigravity")
                jobs.worker = jobs.add_child()
                other = jobs.add_child()
                jobs.start(q, other=other)
                ledger["antigravity"].append((q, "waiting"))
                if n % 2:
                    pull("antigravity")
                if n % 4 == 0:
                    pull("codex")
                    f.turn("from-desktop", "delta-" + label)
                    e = hook.ag_input("【同步】")
                    f.ag("SYSTEM_MESSAGE", "Client.\n<SYSTEM_MESSAGE>\n[Message] timestamp=now "
                         f"sender={jobs.worker} priority=MESSAGE_PRIORITY_HIGH content=NO_OUTPUT\n</SYSTEM_MESSAGE>")
                    e.update(initialNumSteps=f.step, invocationNum=2)
                    received = []
                    for _ in range(2):
                        handoff.deliver("antigravity", e, e["lastUserInput"], received.append)
                    require(len(received) == 1 and "delta-" + label in str(received)
                            and "NO_OUTPUT" not in str(received), "busy delivery")
                    hook.finish(e, received[0], answer=a+"0")
                    ledger["antigravity"].append((q, a+"0"))
                    pull("codex")
                    jobs.wake(other, a+"1")
                    ledger["antigravity"].append((q, a+"1"))
                    pull("antigravity")
                    stats["busy_delivery"] += 1
                    continue
                jobs.receipt("【同步】")
                f.ag("question", "beside-" + label)
                f.ag("reply", "separate-" + label)
                ledger["antigravity"].append(("beside-" + label, "separate-" + label))
                for j, worker in enumerate([jobs.worker, other][::1 if n % 3 else -1]):
                    if (n >> j) & 1:
                        pull("antigravity")
                    jobs.wake(worker, a + str(j))
                    ledger["antigravity"].append((q, a + str(j)))
                pull("antigravity")
            elif action == "restart":
                f.ag("question", q)
                f.ag("SYSTEM_MESSAGE", notice())
                f.ag("reply", a)
                ledger["antigravity"].append((q, a))
                f.ag("SYSTEM_MESSAGE", notice())
                f.ag("reply", "detached-" + label)
            elif action == "page":
                f.turn(q, a)
                ledger["codex"].append((q, a))
                f.page()
            elif action == "compact":
                f.cx("event_msg", type="context_compacted")
                f.cx("compacted", message="NO_OUTPUT")
                f.ag("CHECKPOINT", CP)
            elif action == "private":
                f.turn("【独立】NO_OUTPUT", "NO_OUTPUT")
                f.ag("question", "[独立] NO_OUTPUT")
                f.ag("reply", "NO_OUTPUT")
            elif action == "view":
                before = hook.state.read_bytes()
                view = f.cli("recover", "peer", "--turns", "2", actor=f.a if side == "codex" else f.c)
                require(hook.state.read_bytes() == before, "view changed a cursor")
                require("NO_OUTPUT" not in str(view), "leak on lookback")
            elif action == "fill":
                pull(side)
                actor = f.a if side == "codex" else f.c
                body = a + "论据🙂" * (2050 + n % 1600) + "end"
                if side == "codex":
                    f.turn(q, body)
                else:
                    f.ag("question", q)
                    f.ag("reply", body)
                item = f.pull(actor=actor)["turns"][0]["answers"][0]
                require(item.get("expand_ref"), "missing truncation ref")
                chunks = [item["text"]]
                for _ in range(8):
                    out = f.pull("--fill", actor=actor)
                    if out["status"] == "no_gap":
                        break
                    chunks.extend(p["text"] for t in out["turns"] for p in t["answers"])
                require("".join(chunks) + item.get("tail", "") == body, "incomplete reconstruction")
                pull(side)
            elif action == "write":
                if side == "codex":
                    f.turn(q, a)
                else:
                    f.ag("question", q)
                    f.ag("reply", a)
                ledger[side].append((q, a))
            else:
                raise AssertionError(action)
            if n % 4 == 0 or len(ledger[side]) > 5:
                pull(side)
        for side in ledger:
            pull(side)
            pull(side)
        return stats
    finally:
        sys.path[:] = path
        hook.doCleanups()


def case(seed):
    rng = random.Random(seed)
    actions = [(rng.choice(("write", "write", "review", "unconfirmed", "abort", "steer", "worker",
                             "restart", "compact", "page", "fill", "view", "private", "split", "roundtrip")),
                rng.choice(("codex", "antigravity")), rng.randrange(10**6))
               for _ in range(rng.randint(4, 10))]
    try:
        return run(actions)
    except Exception as exc:
        # Reduce a failing sequence, retaining the original invariant failure.
        def signature(error):
            reason = error.args[0] if error.args else ""
            return type(error), reason[0] if isinstance(reason, tuple) else str(reason)
        i = 0
        while i < len(actions):
            reduced = actions[:i] + actions[i+1:]
            try:
                run(reduced)
            except Exception as other:
                if signature(other) == signature(exc):
                    actions, i = reduced, 0
                    continue
            i += 1
        raise AssertionError(f"seed={seed} minimal={actions!r}") from exc


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", type=int, default=10000)
    parser.add_argument("--seed", type=int, default=163000)
    parser.add_argument("--jobs", type=int, default=2)
    args = parser.parse_args()
    stats = Counter()
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        for first in range(0, args.cases, 100):
            seeds = range(args.seed + first, args.seed + min(first + 100, args.cases))
            for sample in pool.map(case, seeds, chunksize=4):
                stats.update(sample)
            if (first + 100) % 500 == 0 and first + 100 <= args.cases:
                print(first + 100, flush=True)
    print(json.dumps(dict(cases=args.cases, seed=args.seed, **stats), sort_keys=True))
