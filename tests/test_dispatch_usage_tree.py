"""Unit tests for whole-tree subagent usage attribution, model/effort resolution, and receipt caps."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from ai_bridge.dispatch.env import rollout_audit
from ai_bridge.dispatch.protocol import build_receipt
from ai_bridge.dispatch.runner import _add_usage_dicts, _extract_usage, _normalize_usage_dict, _subtract_usage_checked


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _usage(inp: int, cached: int, out: int, reas: int = 0, cw: int | None = None) -> dict:
    u = {
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "output_tokens": out,
        "reasoning_output_tokens": reas,
        "total_tokens": inp + out,
    }
    if cw is not None:
        u["cache_write_input_tokens"] = cw
    return u


class TestDispatchUsageTree(unittest.TestCase):
    def test_root_plus_forked_children_dedup_and_resolved_effort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ch = Path(tmp) / "codex_home"
            root_tid = "root-tid-1"
            turn1 = "turn-1"
            root_u = _usage(1000, 400, 200, 50, cw=0)
            _write_jsonl(
                ch / "sessions" / f"rollout-2026-12-24-{root_tid}.jsonl",
                [
                    {"type": "session_meta", "payload": {"id": root_tid, "source": "vscode", "cli_version": "0.179.0"}},
                    {"type": "event_msg", "payload": {"type": "task_started", "turn_attribution": {"turn_id": turn1, "root_turn_id": turn1, "parent_turn_id": None}}},
                    {"type": "turn_context", "payload": {"turn_id": turn1, "model": "fixture-model-a", "effort": "ultra"}},
                    {"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_id": root_tid, "thread_settings": {"model": "fixture-model-a", "reasoning_effort": "ultra"}}},
                    {"type": "response_item", "payload": {"type": "configuration_update", "reasoning": {"effort": "xhigh"}}},
                    {"type": "response_item", "payload": {"type": "function_call", "name": "spawn_agent", "call_id": "c1"}},
                    {"type": "response_item", "payload": {"type": "function_call", "name": "spawn_agent", "call_id": "c2"}},
                    {"type": "token_usage_record", "payload": {"thread_id": root_tid, "session_id": root_tid, "root_turn_id": turn1, "turn_id": turn1, "response_id": "resp-root-1", "model": "fixture-model-a", "usage": root_u, "thread_token_usage": root_u}},
                    {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": _usage(1000, 400, 200, 50)}}},
                    {"type": "event_msg", "payload": {"type": "task_complete", "root_turn_id": turn1, "turn_id": turn1}},
                ],
            )
            # Child 1 with forked parent prefix (second session_meta, copied parent turn_aborted, copied parent token_usage_record + duplicate resp_id)
            c1_tid = "child-tid-1"
            c1_u1 = _usage(500, 200, 100, 10, cw=0)
            c1_u2 = _usage(600, 500, 50, 5, cw=0)
            c1_tot = _usage(1100, 700, 150, 15, cw=0)
            _write_jsonl(
                ch / "sessions" / f"rollout-2026-12-24-{c1_tid}.jsonl",
                [
                    {"type": "session_meta", "payload": {"id": c1_tid, "source": {"subagent": {"thread_spawn": {"parent_thread_id": root_tid, "depth": 1, "agent_path": "/root/a"}}}}},
                    {"type": "session_meta", "payload": {"id": root_tid, "source": "vscode"}},
                    {"type": "event_msg", "payload": {"type": "task_started", "turn_attribution": {"turn_id": turn1, "root_turn_id": turn1, "parent_turn_id": None}}},
                    {"type": "event_msg", "payload": {"type": "turn_aborted", "root_turn_id": turn1, "turn_id": turn1, "reason": "interrupted"}},
                    {"type": "token_usage_record", "payload": {"thread_id": root_tid, "session_id": root_tid, "root_turn_id": turn1, "turn_id": turn1, "response_id": "resp-root-1", "model": "fixture-model-a", "usage": root_u}},
                    {"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_id": c1_tid, "thread_settings": {"model": "fixture-model-a", "reasoning_effort": "ultra"}}},
                    {"type": "event_msg", "payload": {"type": "task_started", "turn_attribution": {"turn_id": "c1-turn", "parent_turn_id": turn1, "root_turn_id": turn1}}},
                    {"type": "token_usage_record", "payload": {"thread_id": c1_tid, "session_id": root_tid, "root_turn_id": turn1, "turn_id": "c1-turn", "response_id": "resp-c1-1", "model": "fixture-model-a", "usage": c1_u1, "thread_token_usage": c1_u1}},
                    # Duplicate response_id must be ignored!
                    {"type": "token_usage_record", "payload": {"thread_id": c1_tid, "session_id": root_tid, "root_turn_id": turn1, "turn_id": "c1-turn", "response_id": "resp-c1-1", "model": "fixture-model-a", "usage": c1_u1, "thread_token_usage": c1_u1}},
                    {"type": "token_usage_record", "payload": {"thread_id": c1_tid, "session_id": root_tid, "root_turn_id": turn1, "turn_id": "c1-turn", "response_id": "resp-c1-2", "model": "fixture-model-a", "usage": c1_u2, "thread_token_usage": c1_tot}},
                    {"type": "event_msg", "payload": {"type": "task_complete", "root_turn_id": turn1, "turn_id": "c1-turn"}},
                ],
            )
            # Child 2 spawns a depth-2 grandchild
            c2_tid = "child-tid-2"
            c2_u = _usage(300, 100, 40, 0, cw=0)
            _write_jsonl(
                ch / "sessions" / f"rollout-2026-12-24-{c2_tid}.jsonl",
                [
                    {"type": "session_meta", "payload": {"id": c2_tid, "source": {"subagent": {"thread_spawn": {"parent_thread_id": root_tid, "depth": 1, "agent_path": "/root/b"}}}}},
                    {"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_id": c2_tid, "thread_settings": {"model": "fixture-model-a"}}},
                    {"type": "event_msg", "payload": {"type": "task_started", "turn_attribution": {"turn_id": "c2-turn", "parent_turn_id": turn1, "root_turn_id": turn1}}},
                    {"type": "response_item", "payload": {"type": "function_call", "name": "spawn_agent", "call_id": "gc1"}},
                    {"type": "token_usage_record", "payload": {"thread_id": c2_tid, "session_id": root_tid, "root_turn_id": turn1, "turn_id": "c2-turn", "response_id": "resp-c2-1", "model": "fixture-model-a", "usage": c2_u, "thread_token_usage": c2_u}},
                    {"type": "event_msg", "payload": {"type": "task_complete", "root_turn_id": turn1, "turn_id": "c2-turn"}},
                ],
            )
            gc_tid = "grandchild-tid-1"
            gc_u = _usage(200, 50, 30, 5, cw=0)
            _write_jsonl(
                ch / "sessions" / f"rollout-2026-12-24-{gc_tid}.jsonl",
                [
                    {"type": "session_meta", "payload": {"id": gc_tid, "source": {"subagent": {"thread_spawn": {"parent_thread_id": c2_tid, "depth": 2, "agent_path": "/root/b/gc"}}}}},
                    {"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_id": gc_tid, "thread_settings": {"model": "fixture-model-a"}}},
                    {"type": "event_msg", "payload": {"type": "task_started", "turn_attribution": {"turn_id": "gc-turn", "parent_turn_id": "c2-turn", "root_turn_id": turn1}}},
                    {"type": "token_usage_record", "payload": {"thread_id": gc_tid, "session_id": root_tid, "root_turn_id": turn1, "turn_id": "gc-turn", "response_id": "resp-gc-1", "model": "fixture-model-a", "usage": gc_u, "thread_token_usage": gc_u}},
                    {"type": "event_msg", "payload": {"type": "task_complete", "root_turn_id": turn1, "turn_id": "gc-turn"}},
                ],
            )

            aud = rollout_audit(ch, root_tid, expected_turn_id=turn1)
            self.assertTrue(aud["found"])
            self.assertEqual(aud["observed_model"], "fixture-model-a")
            self.assertEqual(aud["observed_effort"], "ultra")
            self.assertEqual(aud["resolved_effort"], "xhigh")
            self.assertEqual(aud["spawned_subagent_count"], 3)
            self.assertEqual(aud["attempt_spawn_agent_calls"], 3)
            self.assertFalse(aud["subagent_usage_incomplete"])
            self.assertEqual(aud["missing_subagent_count"], 0)
            # Subagent total: c1(1250) + c2(340) + gc(230) = 1820
            self.assertEqual(aud["subagent_usage"]["total_tokens"], 1820)
            self.assertEqual(aud["subagent_usage"]["input_tokens"], 1600)
            self.assertEqual(aud["subagent_usage"]["cached_input_tokens"], 850)
            self.assertEqual(aud["subagent_usage"]["output_tokens"], 220)
            self.assertEqual(aud["subagent_usage"]["reasoning_output_tokens"], 20)

            root_ex = _extract_usage(aud, [], root_tid)
            self.assertEqual(root_ex["total_tokens"], 1200)
            tot, add_inc = _add_usage_dicts(root_ex, _normalize_usage_dict(aud["subagent_usage"]))
            self.assertFalse(add_inc)
            self.assertEqual(tot["total_tokens"], 3020)

    def test_reuse_thread_resume_isolates_children_per_attempt_and_root_delta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ch = Path(tmp) / "codex_home"
            root_tid = "root-resume"
            rpath = ch / "sessions" / f"rollout-{root_tid}.jsonl"

            # Attempt 1 (turn-1): root uses 1000, spawns child C1 (500)
            a1_rows = [
                {"type": "session_meta", "payload": {"id": root_tid, "source": "vscode"}},
                {"type": "turn_context", "payload": {"turn_id": "t1", "model": "fixture-model-a", "effort": "ultra"}},
                {"type": "response_item", "payload": {"type": "configuration_update", "reasoning": {"effort": "xhigh"}}},
                {"type": "response_item", "payload": {"type": "function_call", "name": "spawn_agent", "call_id": "sp1"}},
                {"type": "token_usage_record", "payload": {"thread_id": root_tid, "session_id": root_tid, "root_turn_id": "t1", "turn_id": "t1", "response_id": "r1", "model": "fixture-model-a", "usage": _usage(800, 0, 200, 20)}},
                {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": _usage(800, 0, 200, 20)}}},
            ]
            _write_jsonl(rpath, a1_rows)
            pre_bytes = rpath.stat().st_size

            _write_jsonl(
                ch / "sessions" / "rollout-c1.jsonl",
                [
                    {"type": "session_meta", "payload": {"id": "c1", "source": {"subagent": {"thread_spawn": {"parent_thread_id": root_tid, "depth": 1}}}}},
                    {"type": "event_msg", "payload": {"type": "task_started", "turn_attribution": {"turn_id": "c1-t", "parent_turn_id": "t1", "root_turn_id": "t1"}}},
                    {"type": "token_usage_record", "payload": {"thread_id": "c1", "session_id": root_tid, "root_turn_id": "t1", "turn_id": "c1-t", "response_id": "rc1", "model": "fixture-model-a", "usage": _usage(400, 100, 100, 0)}},
                    {"type": "event_msg", "payload": {"type": "task_complete", "root_turn_id": "t1", "turn_id": "c1-t"}},
                ],
            )
            aud1 = rollout_audit(ch, root_tid, expected_turn_id="t1")
            root_cum_1 = _extract_usage(aud1, [], root_tid)
            self.assertEqual(root_cum_1["total_tokens"], 1000)
            self.assertEqual(aud1["spawned_subagent_count"], 1)
            self.assertEqual(aud1["subagent_usage"]["total_tokens"], 500)

            # Attempt 2 (turn-2): root cumulative rises to 1600 (delta 600), spawns child C2 (300)
            a2_rows = [
                {"type": "turn_context", "payload": {"turn_id": "t2", "model": "fixture-model-a", "effort": "max"}},
                {"type": "response_item", "payload": {"type": "configuration_update", "reasoning": {"effort": "max"}}},
                {"type": "response_item", "payload": {"type": "function_call", "name": "spawn_agent", "call_id": "sp2"}},
                {"type": "token_usage_record", "payload": {"thread_id": root_tid, "session_id": root_tid, "root_turn_id": "t2", "turn_id": "t2", "response_id": "r2", "model": "fixture-model-a", "usage": _usage(500, 200, 100, 10)}},
                {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": _usage(1300, 200, 300, 30)}}},
            ]
            with rpath.open("a", encoding="utf-8") as fh:
                for row in a2_rows:
                    fh.write(json.dumps(row) + "\n")
            _write_jsonl(
                ch / "sessions" / "rollout-c2.jsonl",
                [
                    {"type": "session_meta", "payload": {"id": "c2", "source": {"subagent": {"thread_spawn": {"parent_thread_id": root_tid, "depth": 1}}}}},
                    {"type": "event_msg", "payload": {"type": "task_started", "turn_attribution": {"turn_id": "c2-t", "parent_turn_id": "t2", "root_turn_id": "t2"}}},
                    {"type": "token_usage_record", "payload": {"thread_id": "c2", "session_id": root_tid, "root_turn_id": "t2", "turn_id": "c2-t", "response_id": "rc2", "model": "fixture-model-a", "usage": _usage(250, 50, 50, 0)}},
                    {"type": "event_msg", "payload": {"type": "task_complete", "root_turn_id": "t2", "turn_id": "c2-t"}},
                ],
            )
            aud2 = rollout_audit(
                ch,
                root_tid,
                since_byte_offset=pre_bytes,
                expected_rollout_file=aud1["rollout_file"],
                expected_turn_id="t2",
            )
            aud2["is_resume"] = True
            aud2["expected_turn_id"] = "t2"
            aud2["baseline_total_tokens"] = root_cum_1["total_tokens"]
            root_cum_2 = _extract_usage(aud2, [], root_tid)
            root_delta_2, sub_inc = _subtract_usage_checked(root_cum_2, root_cum_1)
            self.assertFalse(sub_inc)
            self.assertEqual(root_delta_2["total_tokens"], 600)
            self.assertEqual(aud2["spawned_subagent_count"], 1)
            self.assertEqual(aud2["subagent_threads"][0]["thread_id"], "c2")
            self.assertEqual(aud2["subagent_usage"]["total_tokens"], 300)
            self.assertEqual(aud2["resolved_effort"], "max")
            tot2, add_inc2 = _add_usage_dicts(root_delta_2, aud2["subagent_usage"])
            self.assertFalse(add_inc2)
            self.assertEqual(tot2["total_tokens"], 900)

    def test_aborted_and_missing_subagents_flag_incomplete_without_zero_fill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ch = Path(tmp) / "codex_home"
            root_tid = "root-cancel"
            _write_jsonl(
                ch / "sessions" / f"rollout-{root_tid}.jsonl",
                [
                    {"type": "session_meta", "payload": {"id": root_tid, "source": "vscode"}},
                    {"type": "response_item", "payload": {"type": "function_call", "name": "spawn_agent", "call_id": "sp1"}},
                    {"type": "response_item", "payload": {"type": "function_call", "name": "spawn_agent", "call_id": "sp2"}},
                    {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": _usage(500, 0, 100, 0)}}},
                ],
            )
            # Only 1 of 2 spawned children wrote a rollout, and that child was aborted mid-turn
            _write_jsonl(
                ch / "sessions" / "rollout-c-aborted.jsonl",
                [
                    {"type": "session_meta", "payload": {"id": "c-aborted", "source": {"subagent": {"thread_spawn": {"parent_thread_id": root_tid, "depth": 1}}}}},
                    {"type": "event_msg", "payload": {"type": "task_started", "turn_attribution": {"turn_id": "ca-t", "parent_turn_id": "t1", "root_turn_id": "t1"}}},
                    {"type": "token_usage_record", "payload": {"thread_id": "c-aborted", "session_id": root_tid, "root_turn_id": "t1", "turn_id": "ca-t", "response_id": "rca-1", "model": "fixture-model-a", "usage": _usage(150, 0, 20, 0)}},
                    {"type": "event_msg", "payload": {"type": "turn_aborted", "root_turn_id": "t1", "turn_id": "ca-t", "reason": "interrupted"}},
                ],
            )
            aud = rollout_audit(ch, root_tid, expected_turn_id="t1")
            self.assertEqual(aud["spawned_subagent_count"], 1)
            self.assertEqual(aud["missing_subagent_count"], 1)
            self.assertTrue(aud["subagent_usage_incomplete"])
            self.assertEqual(aud["incomplete_subagent_threads"], ["c-aborted"])
            # Partial observed usage is preserved (170), never overwritten with 0
            self.assertEqual(aud["subagent_usage"]["total_tokens"], 170)

    def test_receipt_model_info_and_strict_4kib_cap(self) -> None:
        # Ultra with allow_subagents=False MUST report parallel_delegated=False
        res_no_par = {
            "task_id": "t-ultra-single",
            "attempt_id": "a1",
            "owner": "lead",
            "status": "completed",
            "worker_verdict": "PASS",
            "summary": "ok",
            "usage": _usage(900, 100, 100, 20),
            "root_usage": _usage(900, 100, 100, 20),
            "subagent_usage": None,
            "usage_incomplete": False,
            "permissions": {"allow_network": False, "allow_subagents": False},
            "model_info": {
                "requested_model": "fixture-model-a",
                "requested_effort": "ultra",
                "observed_model": "fixture-model-a",
                "resolved_effort": "xhigh",
                "allow_subagents": False,
                "spawned_subagent_count": 0,
                "parallel_delegated": False,
            },
        }
        rec = build_receipt(res_no_par)
        self.assertEqual(rec["requested_model"], "fixture-model-a")
        self.assertEqual(rec["requested_effort"], "ultra")
        self.assertEqual(rec["observed_model"], "fixture-model-a")
        self.assertEqual(rec["resolved_effort"], "xhigh")
        self.assertFalse(rec["allow_subagents"])
        self.assertEqual(rec["spawned_subagent_count"], 0)
        self.assertFalse(rec["parallel_delegated"])
        self.assertNotIn("root_usage", rec)

        # Missing rollout -> explicit "unknown"
        res_unk = {
            **res_no_par,
            "model_info": {
                "requested_model": "fixture-model-b",
                "requested_effort": "low",
                "observed_model": "unknown",
                "resolved_effort": "unknown",
                "allow_subagents": False,
                "spawned_subagent_count": 0,
                "parallel_delegated": False,
            },
        }
        rec_unk = build_receipt(res_unk)
        self.assertEqual(rec_unk["observed_model"], "unknown")
        self.assertEqual(rec_unk["resolved_effort"], "unknown")

        # Huge receipt with root_usage + subagent_usage still capped <= 4096 bytes
        res_huge = {
            **res_no_par,
            "summary": "X" * 3000,
            "evidence": [{"path": f"/tmp/ev_{i}.json", "required": True, "sha256": "a" * 64} for i in range(40)],
            "root_usage": _usage(60000, 40000, 9389, 500),
            "subagent_usage": _usage(100000, 80000, 9137, 200),
            "usage": _usage(160000, 120000, 18526, 700),
            "model_info": {
                "requested_model": "fixture-model-a",
                "requested_effort": "ultra",
                "observed_model": "fixture-model-a",
                "resolved_effort": "xhigh",
                "allow_subagents": True,
                "spawned_subagent_count": 3,
                "parallel_delegated": True,
            },
        }
        rec_huge = build_receipt(res_huge, max_receipt_bytes=4096)
        raw_len = len(json.dumps(rec_huge, ensure_ascii=False).encode("utf-8"))
        self.assertLessEqual(raw_len, 4096)
        self.assertTrue(rec_huge["receipt_truncated"])

        # Normal-sized parallel receipt preserves root_usage & subagent_usage
        res_par = {**res_huge, "summary": "done", "evidence": []}
        rec_par = build_receipt(res_par, max_receipt_bytes=4096)
        self.assertTrue(rec_par["parallel_delegated"])
        self.assertEqual(rec_par["spawned_subagent_count"], 3)
        self.assertEqual(rec_par["root_usage"]["total_tokens"], 69389)
        self.assertEqual(rec_par["subagent_usage"]["total_tokens"], 109137)
        self.assertEqual(rec_par["usage"]["total_tokens"], 178526)


if __name__ == "__main__":
    unittest.main()
