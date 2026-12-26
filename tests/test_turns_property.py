"""Randomized property-based invariant tests for turns.group() desktop interleavings."""
from __future__ import annotations

import random
import unittest

from ai_bridge.turns import Event, group


def _ev(step: int, kind: str, text: str = "", *, excluded: bool = False) -> Event:
    return Event(
        point=[1, step * 100, step, f"h{step:04d}"],
        kind=kind,
        text=text,
        at=f"2026-12-21T00:{(step // 60) % 60:02d}:{step % 60:02d}Z",
        excluded=excluded,
    )


class TurnsPropertyTests(unittest.TestCase):
    def test_5000_randomized_desktop_workflows_preserve_core_invariants(self):
        rng = random.Random(20261221)
        for case_idx in range(5000):
            events: list[Event] = []
            step = 0
            spawned_children: list[str] = []
            candidate_children: list[str] = []
            bg_tasks: list[str] = []
            private_markers: set[str] = set()
            n_ops = rng.randint(5, 22)

            # Seed with an initial user turn so every stream exercises real transitions
            init_priv = rng.random() < 0.25
            if init_priv:
                mk = f"PRIV_MARK_{case_idx}_0"
                private_markers.add(mk)
                events.append(_ev(step, "user", f"【独立】{mk}", excluded=True))
            else:
                events.append(_ev(step, "user", f"PUB_Q_{case_idx}_0"))
            step += 1

            for op_i in range(n_ops):
                r = rng.random()
                if r < 0.14:
                    events.append(_ev(step, "user", f"PUB_Q_{case_idx}_{op_i}"))
                elif r < 0.22:
                    mk = f"PRIV_MARK_{case_idx}_{op_i}"
                    private_markers.add(mk)
                    events.append(_ev(step, "user", f"【独立】{mk}", excluded=True))
                elif r < 0.27:
                    events.append(_ev(step, "user", rng.choice(["#tb", "【同步】", "【同步】最近3轮"])))
                elif r < 0.30:
                    events.append(_ev(step, "user", "/compact"))
                    step += 1
                    events.append(_ev(step, "compact", ""))
                elif r < 0.45:
                    # Assistant visible reply (short or substantive)
                    is_long = rng.random() < 0.4
                    body = f"ANS_{case_idx}_{op_i} " + ("实质性结论内容。" * 25 if is_long else "ok")
                    events.append(_ev(step, "assistant", body))
                elif r < 0.54:
                    cid = f"child:c_{case_idx}_{op_i}"
                    spawned_children.append(cid)
                    events.append(_ev(step, "spawn", cid))
                elif r < 0.60:
                    uid = f"unverified:u_{case_idx}_{op_i}"
                    candidate_children.append(uid)
                    events.append(_ev(step, "candidate", uid))
                elif r < 0.65:
                    tid = f"task:bg_{case_idx}_{op_i}"
                    bg_tasks.append(tid)
                    events.append(_ev(step, "task", tid))
                elif r < 0.77:
                    pool: list[str] = []
                    if spawned_children:
                        pool.append(rng.choice(spawned_children))
                    if candidate_children:
                        pool.append(rng.choice(candidate_children))
                    if bg_tasks:
                        pool.append(rng.choice(bg_tasks))
                    pool.append(f"child:unknown_{case_idx}_{op_i}")
                    events.append(_ev(step, "wake", rng.choice(pool)))
                elif r < 0.81:
                    target = rng.choice(spawned_children) if spawned_children else f"child:unknown_fail_{case_idx}_{op_i}"
                    events.append(_ev(step, "failed_child", target))
                elif r < 0.87:
                    events.append(_ev(step, "cancel", rng.choice(["", "wait"])))
                elif r < 0.92:
                    events.append(_ev(step, "retry", "provider error"))
                elif r < 0.95:
                    events.append(_ev(step, "abort", "aborted"))
                elif r < 0.98:
                    events.append(_ev(step, "restart", rng.choice(["all", "commands"])))
                else:
                    events.append(_ev(step, "external", "ext"))
                step += 1

            for use_hold in (False, True):
                hold_fn = (lambda owner, cid, ev: True) if use_hold else None
                grouped = group(events, True, hold=hold_fn)
                for g in grouped:
                    # Invariant 1: Every Turn has non-empty questions
                    self.assertTrue(g.questions, f"case={case_idx} hold={use_hold}: empty questions")
                    # Invariant 2: Excluded or errored turns NEVER marked bare_sync_substantive
                    if g.excluded or g.issue:
                        self.assertFalse(
                            g.bare_sync_substantive,
                            f"case={case_idx} hold={use_hold}: excluded/errored turn marked bare_sync_substantive",
                        )
                    # Invariant 3: Zero private leakage into deliverable public turns
                    if g.deliverable and not g.control:
                        self.assertFalse(g.excluded, f"case={case_idx}: excluded turn marked deliverable")
                        combined_q = " ".join(q.text for q in g.questions)
                        for pm in private_markers:
                            self.assertNotIn(
                                pm,
                                combined_q,
                                f"case={case_idx} hold={use_hold}: private marker {pm} leaked into deliverable turn",
                            )

    def test_1000_randomized_sealed_public_immutability_under_foreign_interrupts(self):
        """A sealed public answer must NEVER be retroactively erased by later restart, private, unknown, or unverified errors."""
        rng = random.Random(20261222)
        for case_idx in range(1000):
            events: list[Event] = []
            step = 0
            sentinel = f"PUBLIC_VERDICT_VETO_{case_idx}"
            # Build a public turn that produces a visible answer (with or without pending child/candidate)
            events.append(_ev(step, "user", f"公开评审_{case_idx}"))
            step += 1
            c1 = f"child:pub_{case_idx}"
            u1 = f"unverified:u_{case_idx}"
            mode = rng.choice(["completed_clean", "stage1_with_child", "stage1_with_unverified"])
            if mode == "stage1_with_child":
                events.append(_ev(step, "spawn", c1))
                step += 1
            elif mode == "stage1_with_unverified":
                events.append(_ev(step, "candidate", u1))
                step += 1
            events.append(_ev(step, "assistant", sentinel))
            step += 1

            # Inject 1-3 foreign/disruptive tails that must NOT destroy `sentinel`
            for j in range(rng.randint(1, 3)):
                disrupt = rng.choice([
                    "restart_then_err",
                    "unknown_wake_then_err",
                    "private_turn_then_child_err",
                    "public_t2_then_unverified_err",
                ])
                err_kind = rng.choice(["retry", "abort", "cancel"])
                if disrupt == "restart_then_err" and mode == "completed_clean":
                    events.append(_ev(step, "restart", rng.choice(["all", "commands"])))
                    step += 1
                    events.append(_ev(step, err_kind, "wait" if err_kind == "cancel" else "err"))
                    step += 1
                elif disrupt == "unknown_wake_then_err":
                    events.append(_ev(step, "wake", f"child:stray_{case_idx}_{j}"))
                    step += 1
                    events.append(_ev(step, err_kind, "wait" if err_kind == "cancel" else "err"))
                    step += 1
                elif disrupt == "private_turn_then_child_err":
                    events.append(_ev(step, "user", f"【独立】私有_{case_idx}_{j}", excluded=True))
                    step += 1
                    events.append(_ev(step, "assistant", f"私有回复_{case_idx}_{j}"))
                    step += 1
                    wake_id = c1 if mode == "stage1_with_child" else f"child:stray_priv_{case_idx}_{j}"
                    events.append(_ev(step, "wake", wake_id))
                    step += 1
                    events.append(_ev(step, err_kind, "wait" if err_kind == "cancel" else "err"))
                    step += 1
                else:
                    events.append(_ev(step, "user", f"公开后续T2_{case_idx}_{j}"))
                    step += 1
                    events.append(_ev(step, "assistant", f"T2答复_{case_idx}_{j}"))
                    step += 1
                    wake_id = u1 if mode == "stage1_with_unverified" else f"child:stray_t2_{case_idx}_{j}"
                    events.append(_ev(step, "wake", wake_id))
                    step += 1
                    events.append(_ev(step, err_kind, "wait" if err_kind == "cancel" else "err"))
                    step += 1

            for use_hold in (False, True):
                hold_fn = (lambda owner, cid, ev: True) if use_hold else None
                grouped = group(events, True, hold=hold_fn)
                deliverable_answers = [
                    a.text for g in grouped if g.deliverable and not g.control for a in g.answers
                ]
                self.assertIn(
                    sentinel,
                    deliverable_answers,
                    f"case={case_idx} mode={mode} hold={use_hold}: sealed public answer lost! "
                    f"turns={[(g.issue, g.excluded, [a.text for a in g.answers]) for g in grouped]}",
                )


if __name__ == "__main__":
    unittest.main()
