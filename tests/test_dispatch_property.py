"""Randomized property-based invariant tests for Dispatch protocol, receipt capping, and PID-reuse safety."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

from ai_bridge.dispatch import protocol, rpc


class DispatchPropertyTests(unittest.TestCase):
    def test_500_randomized_clip_utf8_never_exceeds_byte_budget(self):
        rng = random.Random(20261221)
        alphabet = list("abcdefXYZ0123456789 _-/\n中文字段实验报告😀🚀🧪")
        for i in range(500):
            s = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 60)))
            max_b = rng.randint(-2, 40)
            out = protocol.clip_utf8(s, max_b)
            enc = out.encode("utf-8")
            self.assertLessEqual(
                len(enc),
                max(0, max_b),
                f"case={i} max_b={max_b} len={len(enc)} out={out!r} src={s!r}",
            )

    def test_500_randomized_build_receipt_strictly_respects_budget_and_core_fields(self):
        rng = random.Random(20261221)
        statuses = ("completed", "failed", "blocked", "cancelled", "timeout", "interrupted_unverified")
        verdicts = ("PASS", "FAIL", "BLOCKED", "INCOMPLETE")
        for i in range(500):
            budget = rng.choice((1024, 2048, 4096))
            n_miss = rng.choice((0, 0, 5, 40, 150, 260))
            n_amb = rng.choice((0, 0, 3, 50, 180))
            n_ev = rng.choice((0, 2, 25))
            n_prior = rng.choice((0, 1, 20))
            err_kind = rng.choice(("none", "short_str", "huge_str", "huge_dict", "huge_list"))
            if err_kind == "none":
                err_val = None
            elif err_kind == "short_str":
                err_val = "short error"
            elif err_kind == "huge_str":
                err_val = ("错误详情E" * rng.randint(20, 400))
            elif err_kind == "huge_dict":
                err_val = {"code": "err", "msg": "D" * rng.randint(500, 4000), "nested": ["x" * 200] * 5}
            else:
                err_val = ["item-" + ("Z" * 100) for _ in range(rng.randint(5, 30))]

            st = rng.choice(statuses)
            vd = rng.choice(verdicts)
            res_path = f"/tmp/proj/dispatch/tasks/task-{i}/attempts/a01/result.json"
            result_obj = {
                "task_id": f"task-{i}",
                "attempt_id": "a01",
                "owner": f"stage-lead-{i % 7}",
                "thread_id": f"thr-{i:04d}",
                "turn_id": f"turn-{i:04d}",
                "status": st,
                "worker_verdict": vd,
                "summary": ("摘要内容S" * rng.randint(1, 300)),
                "evidence": [
                    {"path": f"/tmp/ev/{j:03d}.json", "bytes": 100 + j, "sha256": "a" * 64, "required": j % 3 == 0}
                    for j in range(n_ev)
                ],
                "missing_deliverables": [f"dir/sub/missing-{j:03d}.json" for j in range(n_miss)],
                "ambiguous_deliverables": [f"dir/sub/ambig-{j:03d}.json" for j in range(n_amb)],
                "prior_verified_deliverables": [
                    {"deliverable": f"old-{j}.md", "attempt_id": "a00", "path": f"/tmp/old/{j}.md"}
                    for j in range(n_prior)
                ],
                "result_path": res_path,
                "usage": {"input_tokens": 10000 + i, "cached_input_tokens": 5000, "output_tokens": 800},
                "steers_received": [{"op_id": f"op-{j}", "message": "M" * 80} for j in range(rng.choice((0, 5, 15)))],
                "elapsed_s": 1.23,
                "error": err_val,
                "process_cleanup": {
                    "status": "cleanup_unverified" if i % 2 else "verified_stopped",
                    "cleanup_verified": bool(i % 2 == 0),
                    "survivors": list(range(20000, 20000 + rng.choice((0, 0, 40)))),
                },
            }
            rec = protocol.build_receipt(result_obj, max_receipt_bytes=budget)
            encoded = json.dumps(rec, ensure_ascii=False).encode("utf-8")
            self.assertLessEqual(
                len(encoded),
                budget,
                f"case={i} budget={budget} err_kind={err_kind} n_miss={n_miss} n_amb={n_amb} got={len(encoded)}",
            )
            # Core fields must always survive
            self.assertEqual(rec["status"], st)
            self.assertEqual(rec["worker_verdict"], vd)
            self.assertEqual(rec["result_path"], res_path)
            if "missing_deliverables_count" in rec:
                self.assertEqual(rec["missing_deliverables_count"], n_miss)
            if "ambiguous_deliverables_count" in rec:
                self.assertEqual(rec["ambiguous_deliverables_count"], n_amb)

    def test_200_randomized_pid_reuse_matrix_never_kills_unrelated_pids_or_pgids(self):
        """Mocked OS process-table fuzzing across 200 (root state x cross_process x extras x attempt_tag) scenarios."""
        rng = random.Random(20261222)
        my_pid = os.getpid()
        for case_idx in range(200):
            root_pid = 30000 + case_idx * 10
            root_mode = rng.choice(("alive_match", "alive_reused", "zombie_match", "zombie_reused", "dead", "null_starttime"))
            expected_root_st = None if root_mode == "null_starttime" else 50000
            cross_proc = rng.choice((False, True))
            has_extra = rng.choice((False, True))
            has_tag = rng.choice((False, True))

            # Build synthetic /proc table: {pid: (state, pgrp, starttime, env_tag)}
            proc_table: dict[int, tuple[str, int, int, str]] = {}
            unrelated_pids: set[int] = set()
            genuine_pids: set[int] = set()

            if root_mode == "alive_match":
                proc_table[root_pid] = ("S", root_pid, expected_root_st, "TAG")
                genuine_pids.add(root_pid)
                # Genuine PGID child
                child_pid = root_pid + 1
                proc_table[child_pid] = ("S", root_pid, expected_root_st + 2, "TAG")
                genuine_pids.add(child_pid)
            elif root_mode == "alive_reused":
                reused_st = expected_root_st + rng.choice((-500, 500))
                proc_table[root_pid] = ("S", root_pid, reused_st, "OTHER")
                unrelated_pids.add(root_pid)
                # Unrelated process in reused PGID
                unrel_child = root_pid + 1
                proc_table[unrel_child] = ("S", root_pid, reused_st + 1, "OTHER")
                unrelated_pids.add(unrel_child)
            elif root_mode == "null_starttime":
                proc_table[root_pid] = ("S", root_pid, 50000, "OTHER")
                if cross_proc:
                    unrelated_pids.add(root_pid)
                else:
                    genuine_pids.add(root_pid)
            elif root_mode == "zombie_match":
                proc_table[root_pid] = ("Z", root_pid, expected_root_st, "TAG")
                if not cross_proc:
                    # Genuine PGID orphan while unreaped zombie holds PID in-process
                    pg_orphan = root_pid + 1
                    proc_table[pg_orphan] = ("S", root_pid, expected_root_st + 3, "")
                    genuine_pids.add(pg_orphan)
            elif root_mode == "zombie_reused":
                reused_st = expected_root_st + 900
                proc_table[root_pid] = ("Z", root_pid, reused_st, "OTHER")
                unrel_child = root_pid + 1
                proc_table[unrel_child] = ("S", root_pid, reused_st + 2, "OTHER")
                unrelated_pids.add(unrel_child)
            else:
                # dead root_pid; unrelated process with unrelated pgid
                unrel = root_pid + 1
                proc_table[unrel] = ("S", unrel, 50100, "OTHER")
                unrelated_pids.add(unrel)

            base_st = 50000
            extra_pids: dict[int, int] = {}
            if has_extra:
                ep_good = root_pid + 2
                proc_table[ep_good] = ("S", ep_good, base_st + 5, "")
                extra_pids[ep_good] = base_st + 5
                genuine_pids.add(ep_good)
                # Also a reused extra PID whose starttime no longer matches!
                ep_reused = root_pid + 3
                proc_table[ep_reused] = ("S", ep_reused, base_st + 999, "OTHER")
                extra_pids[ep_reused] = base_st + 6
                unrelated_pids.add(ep_reused)

            tag_str = f"tag-{case_idx}" if has_tag else None
            if has_tag and tag_str:
                tp = root_pid + 4
                proc_table[tp] = ("S", tp, base_st + 7, tag_str)
                genuine_pids.add(tp)

            killed_single: set[int] = set()
            killed_pgids: set[int] = set()

            def _mock_stat_info(pid: int):
                row = proc_table.get(pid)
                if row is None:
                    return None
                return row[0], row[1], row[2]

            def _mock_pgid_members(pgid: int, *, min_starttime=None):
                return {
                    p: st for p, (state, pg, st, _) in proc_table.items()
                    if p != my_pid and state != "Z" and pg == pgid and (min_starttime is None or st >= min_starttime)
                }

            def _mock_env_tag(tag: str, *, min_starttime=None):
                return {
                    p: st for p, (state, _, st, t) in proc_table.items()
                    if p != my_pid and state != "Z" and t == tag and (min_starttime is None or st >= min_starttime)
                }

            def _mock_kill(pid: int, sig: int):
                killed_single.add(pid)
                proc_table.pop(pid, None)

            def _mock_killpg(pgid: int, sig: int):
                killed_pgids.add(pgid)
                for p in [p for p, (_, pg, _, _) in list(proc_table.items()) if pg == pgid]:
                    proc_table.pop(p, None)

            with patch.object(rpc, "_pid_stat_info", side_effect=_mock_stat_info), \
                    patch.object(rpc, "_descendant_pids", return_value=set()), \
                    patch.object(rpc, "_proc_children_map", return_value={}), \
                    patch.object(rpc, "_pgid_member_pids", side_effect=_mock_pgid_members), \
                    patch.object(rpc, "_env_tag_pids", side_effect=_mock_env_tag), \
                    patch.object(rpc.os, "kill", side_effect=_mock_kill), \
                    patch.object(rpc.os, "killpg", side_effect=_mock_killpg), \
                    patch.object(rpc.time, "sleep", return_value=None):
                rpc.kill_process_tree(
                    root_pid,
                    grace_s=0.1,
                    pgid_hint=root_pid,
                    min_starttime=expected_root_st,
                    extra_pids=extra_pids or None,
                    attempt_tag=tag_str,
                    cross_process=cross_proc,
                )

            # HARD INVARIANT 1: ZERO unrelated/reused PIDs or PGIDs were EVER killed!
            self.assertTrue(
                unrelated_pids.isdisjoint(killed_single),
                f"case={case_idx} mode={root_mode} cross={cross_proc}: killed unrelated pids {unrelated_pids & killed_single}",
            )
            if cross_proc or root_mode in ("alive_reused", "zombie_reused", "dead", "null_starttime"):
                self.assertNotIn(
                    root_pid,
                    killed_pgids,
                    f"case={case_idx} mode={root_mode} cross={cross_proc}: unsafe killpg({root_pid})!",
                )
            # HARD INVARIANT 2: ALL genuine targets were terminated!
            for gp in genuine_pids:
                self.assertNotIn(
                    gp,
                    proc_table,
                    f"case={case_idx} mode={root_mode} cross={cross_proc}: genuine target {gp} survived!",
                )

    def test_200_randomized_taskspec_validation_rejects_malformed_inputs(self):
        rng = random.Random(20261223)
        with tempfile.TemporaryDirectory() as td:
            for i in range(200):
                base = {
                    "project": "p",
                    "owner": "sl",
                    "task_id": f"task-{i}",
                    "attempt_id": "a01",
                    "goal": "valid goal",
                    "cwd": td,
                }
                kind = rng.choice((
                    "nan_timeout",
                    "inf_timeout",
                    "neg_timeout",
                    "nan_steer",
                    "str_bool",
                    "int_bool",
                    "traversal_id",
                    "traversal_deliv",
                    "ro_deliv",
                ))
                if kind == "nan_timeout":
                    base["timeout_s"] = rng.choice((float("nan"), "nan", "NaN"))
                elif kind == "inf_timeout":
                    base["timeout_s"] = rng.choice((float("inf"), float("-inf"), "inf", "-inf"))
                elif kind == "neg_timeout":
                    base["timeout_s"] = rng.choice((0, -1, -0.01))
                elif kind == "nan_steer":
                    base["max_steer_wait_s"] = rng.choice((float("nan"), float("inf"), -0.5))
                elif kind == "str_bool":
                    field = rng.choice(("blind_review", "reuse_thread", "destructive", "force_resume"))
                    base[field] = rng.choice(("false", "true", "0", "1", ""))
                elif kind == "int_bool":
                    field = rng.choice(("blind_review", "reuse_thread", "destructive", "force_resume"))
                    base[field] = rng.choice((0, 1))
                elif kind == "traversal_id":
                    base[rng.choice(("task_id", "attempt_id"))] = rng.choice(("../escape", "a/b", "", ".hidden"))
                elif kind == "traversal_deliv":
                    base["sandbox"] = "workspace-write"
                    base["deliverables"] = ["../escape.md"]
                else:
                    base["sandbox"] = "read-only"
                    base["deliverables"] = ["report.md"]
                with self.assertRaises(ValueError, msg=f"case={i} kind={kind} unexpectedly accepted: {base}"):
                    protocol.TaskSpec.from_dict(base)


if __name__ == "__main__":
    unittest.main()
