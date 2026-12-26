# Delegate a task to Codex

[简体中文](dispatch.zh-CN.md) · [Install](../README.md) · [Privacy](privacy.md) · [Costs](performance.md)

Dispatch lets Antigravity run a separate Codex task, send a correction while it runs and collect a report. It works without a Bridge project, chat binding or prompt hook. The Python runner starts a local Codex App Server over stdio for each attempt and accepts control requests over a local Unix socket. There is no always-on relay. It never posts to a paired desktop chat.

## Before you run it

- Use a trusted checkout and Python 3.11+. The default installer includes the Antigravity skill. To install just that skill, use `./install.sh --dispatch-only`, then reload skills in Antigravity. The script also works directly from the checkout.
- Check the local executable with `codex --version` and `codex app-server --help`. Dispatch needs the stdio transport, thread and turn methods, sandbox options and structured output used by the [runner](../src/ai_bridge/dispatch/runner.py). CLI versions can differ. Help output alone cannot prove compatibility. Set `AI_BRIDGE_CODEX_BIN` to a trusted executable path if needed. On macOS the runner also checks common app bundle and Homebrew locations.
- Use an account authorized for this work. Dispatch links `~/.codex/auth.json`, when present, into the attempt's private `CODEX_HOME`. Set `AI_BRIDGE_CODEX_AUTH` to an absolute credential **file path** for another supported file. A keychain-only login may be unavailable to the worker. The isolated home still uses your credentials and quota. Review [how records and credentials are handled](privacy.md#dispatch).
- A real `run` or `resume` sends a prompt and potentially workspace content to the provider. Model traffic can incur charges even with tool networking disabled. Start with a small, non-sensitive workspace. No desktop session, its history or its current model selection is needed.

## First review

In Antigravity, try “Use Codex Dispatch to review the README in this directory read-only. Check the first command for a missing prerequisite. Return the relevant line and the result path.”

For the equivalent CLI workflow, run from a directory with a non-sensitive `README.md`. Inspect help first. These two commands start no worker. Substitute the actual reviewed checkout path below, especially for extracted archives or side-by-side versions.

```bash
D="$HOME/.ai-shared/ai-bridge/scripts/dispatch.py"
"$D" run --help
```

The next command **starts a model task**. Use a fresh task ID for independent work. `--reuse-thread` preserves the option to ask a follow-up after completion.

```bash
"$D" run --project demo --owner reviewer --task-id demo-readme --attempt-id a1 \
  --cwd "$PWD" --reuse-thread \
  --goal 'Review the first command in README.md for missing prerequisites.' \
  --acceptance 'Cite the relevant line and explain whether the command can run.'
```

For automation, use `run --spec-file FILE` or `run --spec-file -` with a single JSON object instead of inline task options. Required keys are `project`, `owner`, `task_id`, `attempt_id`, `cwd` and `goal`. The list keys are `deliverables`, `input_files` and `extra_writable_roots`. Unknown or duplicate keys are rejected. See [TaskSpec](../src/ai_bridge/dispatch/protocol.py).

## Read the result

A new attempt emits a `started` JSON line. This acknowledges launch, so wait for the terminal receipt before drawing conclusions. Normal completion writes `result.json` before the terminal state and the short stdout receipt. If **either `summary_truncated` or `receipt_truncated` is true**, open `result_path` locally. The summary can be shortened even when the rest of the receipt fits. A client may surface command completion while it is listening. If that event is missed, use `status` below. There is no automatic desktop wake or guaranteed delivery.

**Check both `status` and `worker_verdict`.** A finished worker can report `PASS`, `FAIL`, `BLOCKED` or `INCOMPLETE`. Review the evidence and actual changes before accepting even a pass. Invalid structured output or a required file that cannot be verified can make the verdict incomplete.

| Run or resume exit | Meaning |
| --- | --- |
| 0 | Execution completed, including negative or incomplete verdicts |
| 2 | Invalid arguments, specification or setup |
| 10 | Blocked, including an approval request the runner declined |
| 11 / 12 / 13 | Failed / timed out / cancelled |
| 20 | Duplicate attempt or another attempt already active on this task |
| 21 | Conflict, including a reused attempt ID with a different specification digest or uncertain state |

### Model, effort and parallel work

For new tasks, `--model` or the JSON `model` field wins over `AI_BRIDGE_DISPATCH_MODEL`. When neither is set, Dispatch omits the model override and the isolated App Server chooses. Effort defaults to `low`. Specify both settings when reproducibility matters.

- The controller can run independent tasks in parallel. For a single worker doing in-depth analysis or blind review, consider `--effort max` if supported.
- Add `--allow-subagents` when the worker needs to split the work as it goes. You can combine it with `--effort ultra` if supported. Dispatch forwards effort unchanged. Any fallback depends on the server. The `ultra` setting alone grants no delegation permission.
- Omit `--allow-subagents` for blind review. Combining it with `--blind-review` returns exit code `2` before launch at any effort.

In `result.json`, compare the request with `observed_model` and `resolved_effort` under `model_info`. Treat missing or `unknown` values as unverified. Check `model_info.spawned_subagent_count` and `subagent_threads` for evidence of delegation. Inspect `root_usage`, `subagent_usage`, `total_usage` and `usage_incomplete`. Missing usage is never proof of zero cost.

## Controls and recovery

Keep task IDs unique across a Dispatch home. Owner and project are filters. For the same attempted submission, keep the same task and attempt IDs. Check the existing record before creating any new attempt. For each control operation choose a unique `--op-id` and reuse it if retrying that exact operation.

`--timeout-s` defaults to 600 seconds for the wait for turn completion. Setup, separate RPC waits and cleanup can add elapsed time. The [duplicate check](../src/ai_bridge/dispatch/protocol.py) excludes `timeout_s`, `max_steer_wait_s` and `summary_max_bytes`. Changing only the timeout and submitting the same IDs again can return exit 20. It will neither extend an active turn nor restart a finished one.

```bash
"$D" status --task-id demo-readme --attempt-id a1
"$D" status --owner reviewer --in-flight
"$D" recover --owner reviewer
```

`status` and `recover` can reconcile saved state and clean up a dead runner's resources. Neither starts model work. If the runner died and a valid result exists, the terminal state can be rebuilt. Otherwise inspect `interrupted_unverified`, files, logs and side effects before proceeding. Check both `in_flight_count` and `unknown_liveness_count` before retiring a controller.

During an active attempt, choose the relevant operation from another shell with the same `D`. A late steer cannot start a new turn. A cancellation can race with completion. Check `process_cleanup` and the saved result afterward. Cancellation leaves prior side effects in place.

```bash
"$D" steer --task-id demo-readme --attempt-id a1 --op-id clarify1 \
  --message 'Check Bash compatibility too.'
"$D" cancel --task-id demo-readme --attempt-id a1 --op-id stop1 \
  --reason 'The input changed.'
```

To ask a follow-up on a retained thread, specify the previous attempt and a fresh attempt ID. This **starts another model turn**. A completed one-shot task without `--reuse-thread` cannot resume. Interrupted attempts also require intact thread state.

```bash
"$D" resume --task-id demo-readme --from-attempt a1 --new-attempt-id a2 \
  --extra-instruction 'Explain the first finding in one paragraph.' --no-deliverables
```

A resume keeps the original model override and ignores changes to `AI_BRIDGE_DISPATCH_MODEL`. If there was no override, the server can still choose. Start a new task to change the model. The `resume` command inherits the original effort. With `run --spec-file` and `resume_from_attempt`, an omitted `effort` defaults to `low`. Repeat any other desired effort in the JSON.

A resume inherits the prior scope, including write access. `--no-deliverables` clears file requirements and, unless overridden, the old acceptance criteria. It does not revoke write access. Use a fresh read-only task when needed. A resume cannot add writable roots. Previous artifacts remain separate.

Mark a task with `--destructive` if you need to review its effects before each follow-up. Once marked, the task's thread keeps that flag, including when resuming an older attempt. Check the effects each time and confirm that one resume with `--force-resume` or JSON `"force_resume": true`. JSON resumes inherit an omitted `destructive` field. Trying to clear the flag with `false` is rejected even with confirmation.

On a non-blind resume, Dispatch can add Git status, changed filenames and diff statistics from `--cwd` and its subdirectories to the worker prompt. It limits both Git commands to that directory and disables rename detection. This limits the automatic summary only. The worker's read access depends on its environment. Use a separate checkout for sensitive work.

## Permissions and evidence

| Option | Scope |
| --- | --- |
| Default | Read-only worker, approval policy `never`, tool network and web search disabled, subagents disabled, timeout 600 seconds. Server requests for approval are declined. The runner still writes local state and saves a parsed read-only report as `artifacts/worker_report.md`. |
| `--sandbox workspace-write` | Allows workspace and attempt artifact writes. Use a dedicated worktree. `--deliverable report.md` requires a new nonempty file under this attempt's `artifacts/`. For a workspace file give its absolute path. Read-only tasks cannot declare files. |
| `--writable-root DIR` | Explicitly grant an additional directory. An absolute deliverable outside the workspace and this attempt's artifacts needs a covering root. A filename alone never grants its parent. The whole granted directory can be writable. Avoid broad roots. |
| `--allow-network` | Enables tool networking and defaults web search to live. Use `--web-search disabled` to keep search off. Non-disabled search requires network permission. |
| `--allow-subagents` | Allows the worker to delegate further. More model usage is possible. Check actual child records and incomplete usage flags. |
| `--extra-toml-file PATH` | Adds trusted Codex configuration, potentially including external tools. The runner checks selected protected keys and verifies the path and digest on resume. Inspect every setting before granting this. |

The `workspace-write` request leaves Codex's temporary-directory defaults in place. On Unix, the sandbox may also allow writes to `/tmp` or `$TMPDIR`. Dispatch accepts deliverables there only if the resolved path is inside the workspace, this attempt's artifacts or an explicitly granted root.

Do not rely on deliverable checks for mutual exclusion. Concurrent edits can leave ambiguous evidence. Check `missing_deliverables`, `stale_deliverables`, `unstable_deliverables`, `ambiguous_deliverables` and `unresolved_evidence`. Keep writers in separate worktrees.

### Blind review

`--blind-review` builds a filtered snapshot, sets a separate home and requires a read-only worker. Network access, enabled web search, subagents, writable roots and extra TOML are incompatible. Use repeated `--input-file` to select material under `--cwd`. A pinned `--git-commit` reads Git objects. Check `snapshot_manifest.json` and `excluded_input_files`. Missing or changed snapshot evidence can prevent a resume.

The filter skips known instruction files, repository metadata, symlinks and many environment files. Other files, prompts and inherited environment variables may still reveal sensitive information or earlier conclusions. Inspect inputs first. This helps independent review within a trusted account. OS-level isolation requires a separate security boundary.

### Optional compute limits

Dispatch reads a single explicitly marked block from a user-owned, regular `~/.codex/AGENTS.md` file that is not group- or world-writable. Each bullet occupies one line, up to 2 KiB total. Use only limits appropriate for **every** worker, including blind reviews.

```markdown
<!-- ai-bridge:compute -->
- Use only the compute resources explicitly authorized for this task.
<!-- /ai-bridge:compute -->
```

The block becomes `developer_instructions` on each new or resumed attempt. Old instructions can remain in resumed history. A malformed marked block can prevent launch. `rollout_audit.compute_rules_seen_in` reports `attempt`, `history` or null. This records visibility. It grants no resources and cannot enforce a runtime budget.

## Storage and cleanup

The default state root is `~/.ai-shared/dispatch`. Override it with `AI_BRIDGE_DISPATCH_HOME` or `"$D" --home PATH COMMAND`. Inspect `tasks/<task_id>/attempts/<attempt_id>/` privately. The runner attempts to unlink the attempt's credential entry on exit. Check `auth_scrub` after failures.

Completed one-shot attempts normally discard the temporary Codex home and blind workspace. Run `"$D" gc` to prune eligible retained homes and snapshots after 72 hours by default. This removes the ability to resume those threads. Task records, results, logs and artifacts may remain. Review [cleanup](privacy.md#revoke-or-clean-up) separately. On macOS, process cleanup can remain `cleanup_unverified` even when no child is visible. See [platform limits](architecture.md#compatibility).
