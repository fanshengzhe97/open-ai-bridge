---
name: codex-dispatch
description: '通过 ai-bridge Dispatch 将独立开发、深度分析、联网调研或盲审任务委派给隔离 Codex Worker。需要派发、纠偏、取消、续跑或清理 Codex 任务时先读此技能。'
---

先核对当前技能原件所在的安装目录，可用 `python3 -c 'from pathlib import Path; print((Path.home()/".gemini/config/skills/codex-dispatch/SKILL.md").resolve(strict=True).parents[2])'`。只用该目录的 `scripts/dispatch.py` 和 `docs/dispatch.zh-CN.md`，避免误用其他版本。

## 选择模型与并行方式

- 复杂任务按模型支持情况显式传 `--model` 和 `--effort`。新任务优先用 `--model` 或 JSON 的 `model`，其次读取 `AI_BRIDGE_DISPATCH_MODEL`，都未设置时由隔离的 App Server 选择。档位默认 `low`。
- 续跑保留原模型设置，原先未指定的仍由服务端决定。`resume` 子命令继承档位。用 JSON 的 `resume_from_attempt` 续跑时须重填想保留的非默认 `effort`。
- 能独立验收的任务可由主控并行派发。模型支持时，单个 Worker 做深度分析或盲审可选 `--effort max`。需要 Worker 自行拆分时再加 `--allow-subagents`，可配合 `--effort ultra`。盲审禁止该权限。档位本身不授权派工，是否降档由服务端决定。
- 跨模型核验时，对照 Antigravity 的模型记录与 `result.json` 中 `model_info` 下的 `observed_model`、`resolved_effort`。缺失项按 `unknown` 处理。用 `model_info.spawned_subagent_count` 核对子任务记录。

## 选择最小权限

- 默认只读、断网、单 Worker。本地审阅可使用默认权限。独立盲审加 `--blind-review`，禁止联网、子 Agent 和自定义 TOML。`--input-file` 必须位于 `--cwd` 内，外部证据可单独整理成只读工作区。
- 联网调研用 `--allow-network`。只读任务由 Dispatch 保存结构化报告，不指定 `--deliverable`。
- 编码或写文件用 `--sandbox workspace-write`。优先用相对交付路径，文件写入本次尝试私有的 `artifacts/`。工作区与本次私有目录以外的绝对交付目标需在新任务显式授权的 `--writable-root DIR` 下。该参数开放整个已有目录。未授权时启动前返回 `rc=2`，续跑不能扩大可写范围。禁止把文件系统根目录或用户主目录作为可写工作区或额外可写目录。
- 并发任务使用独立输出目录。多 Worker 同时修改同一仓库时使用独立 git worktree。科研任务遵守主控和本机标记的算力限制。派工和可写权限均不授予算力使用权。

## 编排与验收

- 按完整阶段派工。阶段内可用 `--reuse-thread`，跨阶段新建独立 `task_id`。长任务按需调大 `--timeout-s`，默认 600 秒。
- 仅解释追问用 `resume --no-deliverables`。从追问切回返工时显式重传 `--deliverable`，并按需用 `--acceptance` 更新验收条件。
- 主控须结合原始日志与数据独立裁决科研结论。`worker_verdict=PASS` 是 Worker 的判断，文件哈希可用于核验文件完整性。
- 参数冲突先修正，不能据此判断额度耗尽。`error` 明确显示周期额度耗尽时停止重试，按客户端规则处理。瞬时 `429` 可先降低并发，按服务端提示等待，核对已有尝试后再决定是否重试。
- 主控结束前运行 `status --in-flight --owner <id>`，确认 `in_flight_count == 0` 且 `unknown_liveness_count == 0`。客户端重启后用 `status --owner <id>` 或 `recover` 核对在途和近期终态，不能仅依赖 `unnotified_terminal`。收尾按需运行 `dispatch.py gc` 清理过期临时目录。
