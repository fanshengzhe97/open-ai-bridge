# 把任务委派给 Codex

[English](dispatch.md) · [安装](../README.zh-CN.md) · [隐私与清理](privacy.md#dispatch) · [资源开销](performance.md)

Antigravity 可以把一项独立任务交给 Codex，在执行途中补充要求，结束后核对报告。Dispatch 无需配对聊天，也不依赖 Bridge 的项目、索引或 Hook。每次尝试都会通过标准输入输出启动独立的 Codex App Server，以本机 Unix 套接字接收控制请求。它没有常驻转发服务，不会唤醒已打开的桌面聊天。

## 首次只读审查

1. 默认安装已包含 Antigravity 的 `codex-dispatch` 技能。只需委派时，在源码目录运行 `./install.sh --dispatch-only`，然后让 Antigravity 重新加载技能。也可以直接运行源码目录下的脚本。
2. 检查 `codex --version` 和 `codex app-server --help`。需要支持 stdio、线程和轮次控制、沙箱与结构化输出的 Codex 版本。帮助页不能证明实际兼容。可用 `AI_BRIDGE_CODEX_BIN` 指定可信可执行文件。macOS 还会查找常见应用包和 Homebrew 路径。
3. 如果存在 `~/.codex/auth.json`，程序会把它链接到本次尝试专用的 `CODEX_HOME`。可用 `AI_BRIDGE_CODEX_AUTH` 指定其他凭据文件的绝对路径。只存于系统钥匙串的登录信息可能无法使用。执行和续跑都会使用你的模型账户，可能消耗额度或产生费用。即使工具禁止联网，模型请求也会向服务商发送任务与可能涉及的工作区内容。

进入一个含有非敏感 `README.md` 的目录。在 Antigravity 说「用 Codex Dispatch 只读审查当前目录的 README，检查第一条命令是否漏了前置条件，给出原文行号和结果文件路径。」

也可以在 Bash 里试用。以下命令只查看帮助，不会派工。请把下方的安装路径换成已核对的源码目录，尤其是离线解压或保留多个版本时。

```bash
D="$HOME/.ai-shared/ai-bridge/scripts/dispatch.py"
"$D" run --help
```

下条命令会**启动模型任务**。每项独立工作使用新任务 ID。`--reuse-thread` 让本轮完成后还能继续追问。

```bash
"$D" run --project demo --owner reviewer --task-id demo-readme --attempt-id a1 \
  --cwd "$PWD" --reuse-thread \
  --goal 'Review the first command in README.md for missing prerequisites.' \
  --acceptance 'Cite the relevant line and explain whether the command can run.'
```

自动化调用可单独用 `run --spec-file FILE` 或 `run --spec-file -` 读取一个 JSON 对象，不能混用命令行任务选项。必填字段为 `project`、`owner`、`task_id`、`attempt_id`、`cwd`、`goal`。列表字段用 `deliverables`、`input_files`、`extra_writable_roots`。未知键和重复键会被拒绝。详见 [TaskSpec](../src/ai_bridge/dispatch/protocol.py)。

## 如何验收

`started` 只确认本次尝试已经开始。正常结束时，程序依次写入 `result.json`、更新终态、向标准输出发送简短回执。**只要 `summary_truncated` 或 `receipt_truncated` 有一项为真**，就在本地按 `result_path` 查完整记录。即使回执的其他部分完整，摘要也可能被单独截短。调用端可通过自己收到的命令完成事件接续工作。如果客户端中断或错过事件，按下文核对状态。

**同时查看执行状态 `status` 与任务结论 `worker_verdict`。** 执行结束后可以得到 `PASS`、`FAIL`、`BLOCKED` 或 `INCOMPLETE`。结构化输出解析失败、必交文件无法核实等情况可能导致 `INCOMPLETE`。即使报告通过，也请检查证据和实际改动。

| 执行或续跑退出码 | 含义 |
| --- | --- |
| 0 | 执行完成，可能得出否定或不完整的结论 |
| 2 | 参数、规格或准备过程出错 |
| 10 | 受阻，例如遇到审批请求，派工程序会拒绝代为批准 |
| 11 / 12 / 13 | 失败 / 超时 / 已取消 |
| 20 | 重复尝试，或同一任务已有活动尝试 |
| 21 | 冲突，例如复用尝试 ID 但规格摘要值不同，或已有记录状态不明 |

### 模型、档位与并行

新任务优先采用 `--model` 或 JSON 的 `model`，其次读取 `AI_BRIDGE_DISPATCH_MODEL`。均未设置时不传模型参数，由隔离的 App Server 决定。推理档位默认 `low`。需要复现时显式指定模型和档位。

- 能独立验收的任务可由主控并行派发。模型支持时，单个执行者做深度分析或盲审可选 `--effort max`。
- 需要执行者自行拆分任务时加 `--allow-subagents`，可在模型支持时配合 `--effort ultra`。Dispatch 原样传递档位，是否降档由服务端决定。`ultra` 本身不授予派工权限。
- 盲审时省略 `--allow-subagents`。任何档位下，它与 `--blind-review` 同用都会在启动前返回 `2`。

查看 `result.json` 的 `model_info`，用 `observed_model` 和 `resolved_effort` 核对请求，缺失或 `unknown` 时无法确认。查看 `model_info.spawned_subagent_count` 和 `subagent_threads` 核对子任务记录。结合 `root_usage`、`subagent_usage`、`total_usage` 和 `usage_incomplete` 查看用量，不能把缺失值算作零。

## 纠偏、取消和恢复

同一状态目录下保持任务 ID 唯一。`owner` 和 `project` 用于筛选。重复提交同一次尝试时保留原任务和尝试 ID。收到迟到的消息或进程意外退出时，先查记录，避免重复执行。

`--timeout-s` 默认允许等待本轮完成 600 秒。准备、各次 RPC 等待及收尾会额外耗时，整个命令可能运行更久。[判重所用的规格摘要](../src/ai_bridge/dispatch/protocol.py)不包含 `timeout_s`、`max_steer_wait_s` 和 `summary_max_bytes`。只改超时后按原 ID 重投，仍可能返回退出码 20。这样既不会延长在途任务的时限，也不会重启已结束的任务。

```bash
"$D" status --task-id demo-readme --attempt-id a1
"$D" status --owner reviewer --in-flight
"$D" recover --owner reviewer
```

`status` 和 `recover` 会核对运行状态，可能更新文件、清理已退出进程的残留资源，不会自动重跑。进程已退出时，可根据有效的结果重建终态。看到 `interrupted_unverified` 请先检查文件、日志与已发生的操作。结束主控前，检查 `in_flight_count` 和 `unknown_liveness_count` 是否都为零。

在另一个设置好相同 `D` 的终端中，按需选择以下一项操作。每个控制请求用不同的 `--op-id`，重试同一请求时沿用该 ID。迟到的纠偏不会创建新一轮。取消不能撤销已发生的操作，也可能与正常结束同时发生，请核对 `process_cleanup` 和最终结果。

```bash
"$D" steer --task-id demo-readme --attempt-id a1 --op-id clarify1 \
  --message 'Check Bash compatibility too.'
"$D" cancel --task-id demo-readme --attempt-id a1 --op-id stop1 \
  --reason 'The input changed.'
```

线程仍可用时，用原尝试和新尝试 ID 明确续跑。下条命令会**启动新的模型轮次**。已完成的一次性任务只有事先启用 `--reuse-thread` 才可追问。中断后也需要完整的可恢复状态。

```bash
"$D" resume --task-id demo-readme --from-attempt a1 --new-attempt-id a2 \
  --extra-instruction 'Explain the first finding in one paragraph.' --no-deliverables
```

续跑保留原模型设置，忽略新的 `AI_BRIDGE_DISPATCH_MODEL`。原先未指定模型时，服务端仍可自行选择。要改模型请新建任务。`resume` 子命令继承原档位。用 `run --spec-file` 和 `resume_from_attempt` 续跑时，JSON 省略 `effort` 会采用 `low`，要保留其他档位请显式填写。

续跑继承原权限，不可扩大可写范围。`--no-deliverables` 清除文件要求，未另行指定时也清除旧验收条件。它不会撤销写权限。需要只读权限时，请另开只读任务。

对于每次续跑前都要复核已有影响的任务，使用 `--destructive` 标记。标记在同一任务的线程内持续生效，从较早的尝试续跑也一样。每次核实后，用 `--force-resume` 或 JSON 的 `"force_resume": true` 单独确认本次续跑。JSON 省略 `destructive` 会继承已有标记。即使已确认，显式传入 `false` 试图取消标记也会被拒绝。

非盲审续跑时，Dispatch 可能把 `--cwd` 及其子目录的 Git 状态、文件名和改动统计写入执行者提示词。两条 Git 命令都限定在此范围，并关闭重命名识别。该限制只影响自动摘要。执行者实际能读取的内容取决于运行环境。敏感项目宜放在独立检出目录。

## 权限与交付

| 选项 | 实际作用 |
| --- | --- |
| 默认 | 执行者只读。审批策略为 `never`，工具网络、网页搜索、子任务均关闭。默认超时 600 秒。外层派工程序仍会写入本地状态。只读任务完成且结构化报告解析成功后，保存到 `artifacts/worker_report.md`。 |
| `--sandbox workspace-write` | 开放工作区与本次尝试的产物目录。相对交付路径如 `--deliverable report.md` 只认本轮 `artifacts/report.md`。交付工作区文件时传绝对路径。只读任务不能使用 `--deliverable`。 |
| `--writable-root DIR` | 显式授权额外的整个目录。工作区及本次产物目录以外的绝对交付路径必须受该授权覆盖。仅声明文件不会自动开放其父目录。 |
| `--allow-network` | 允许工具联网并默认启用实时网页搜索。可加 `--web-search disabled` 关闭搜索。其他搜索模式要求允许联网。 |
| `--allow-subagents` | 允许继续派发子任务，可能增加模型用量。请核对实际子任务和用量完整性。 |
| `--extra-toml-file PATH` | 加入额外的可信 Codex 配置，可能引入外部工具。程序保护部分关键配置项，续跑时检查路径和摘要。使用前逐项审阅。 |

`workspace-write` 请求保留了 Codex 对临时目录的默认设置。在 Unix 上，沙箱还可能允许写入 `/tmp` 或 `$TMPDIR`。要把临时目录中的文件用作交付物，其解析后的路径仍须位于工作区、本次产物目录或显式授权的目录内。

每次尝试的产物目录从空目录开始。旧报告或 `prior_verified_deliverables` 只能作参考。检查本轮文件是否非空、内容是否改变，以及 `missing_deliverables`、`stale_deliverables`、`unstable_deliverables`、`ambiguous_deliverables`、`unresolved_evidence`。并发修改可能导致归属不清。让各写入任务使用不同工作树。

### 盲审

`--blind-review` 创建经过筛选的只读快照，设置单独的用户主目录，拒绝工具联网、启用网页搜索、继续派工、额外可写目录及额外 TOML。多次传入 `--input-file` 可选取 `--cwd` 内的材料。`--git-commit` 按提交读取 Git 对象。请检查 `snapshot_manifest.json` 和 `excluded_input_files`。快照缺失或内容不符可能阻止续跑。

筛选会跳过已知指令文件、仓库元数据、符号链接和许多环境文件。其他材料、提示词及继承的环境变量仍可能泄露敏感信息或先前结论。派工前检查输入。需要系统级隔离时应另设安全边界。

### 可选的科研算力纪律

在本机 `~/.codex/AGENTS.md` 用两个独占一行的标记圈定允许共享的通用约束。段内每行以 `- ` 开始，正文合计最多 2 KiB。只写适用于所有项目的算力和传输限制，保持项目名称、路径、凭据和审稿意见在段外。

```markdown
<!-- ai-bridge:compute -->
- 这里填写允许传给所有隔离任务及其子任务的通用约束。
<!-- /ai-bridge:compute -->
```

每次新建或续跑时，Dispatch 只提取这一段，写入隔离配置的顶层 `developer_instructions`。盲审也收到这段约束，继续禁用子任务和网络。未标记的文件、符号链接和工作区规则不导入。已标记的普通文件须归当前用户所有且仅本人可写，标记不全或内容格式错误会在派工前报错。修改规则后，请对需要全新上下文的任务新建线程，续跑会保留旧对话。

`result.json` 的 `rollout_audit.compute_rules_sha256` 记录配置摘要。`compute_rules_seen_in` 为 `attempt` 表示本次日志出现了匹配的指令，`history` 表示仅在继承的历史中找到，`null` 表示未观察到。`subagents_with_compute_rules` 统计在自身或继承记录中看到完整指令的子任务数。它们能证明指令进入了记录，实际执行仍须核对操作和产物。规则不会授予资源权限，也不会强制限制 CPU 时间。

## 存储与清理

默认状态目录是 `~/.ai-shared/dispatch`。可用 `AI_BRIDGE_DISPATCH_HOME` 或 `"$D" --home PATH COMMAND` 指定其他目录。`tasks/<task_id>/attempts/<attempt_id>/` 包含敏感记录，请勿公开。程序退出时会尝试移除本次尝试的凭据入口。发生异常时检查 `auth_scrub`。

一次性任务完成后通常会移除临时 Codex 主目录和盲审工作区。`"$D" gc` 按需清理符合条件的保留目录与快照，默认保留期为 72 小时。清理后对应线程将无法续跑。任务记录、结果、日志与产物可能仍然存在，请另行[检查和清理](privacy.md#revoke-or-clean-up)。macOS 上即便看不到存活子进程，仍可能记录 `cleanup_unverified`。参见[平台限制](architecture.md#compatibility)。
