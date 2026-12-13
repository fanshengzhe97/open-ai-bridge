# How a handoff works

[Quick start](../README.md) · [Configuration](configuration.md) · [Data boundaries](privacy.md)

AI Bridge answers a narrow question on one machine. When I switch clients, what did my paired chat finish since the last pull?

```mermaid
flowchart LR
  CX["Codex logs and metadata"] -->|read only| A["Client adapters"]
  AG["Antigravity logs and metadata"] -->|read only| A
  A --> B["Verify chat, workspace and turn boundaries"]
  B --> C["Select visible text and mask common secrets"]
  C --> D["Return a bounded excerpt to the caller"]
  P["Local pair and read positions"] --> B
  D -->|update position after output| P
```

The caller is a local command or an optional client hook. AI Bridge never posts messages into the other chat. Both clients keep their own session state, account, tools and model configuration. The bridge does not coordinate concurrent file edits. Check the working tree before resuming a task that changed files.

## From request to delivery

1. **Choose the project.** Match the explicit project, existing chat binding or exact registered working directory. Conflicting ownership stops the operation. Never infer a chat from its modification time.
2. **Verify both ends.** The [current-session adapter](../src/ai_bridge/adapters/current.py) checks native metadata and log paths. SQLite reads use a private [snapshot](../src/ai_bridge/adapters/snapshot.py) of the database and its write-ahead log, when present. If a copy changes mid-read, the bridge retries or stops.
3. **Read eligible turns.** [Turn parsing](../src/ai_bridge/turns.py) uses Codex page boundaries and completed final answers, or explicit Antigravity questions and completed model responses without tool calls. Multiple answers can belong to one question. A later answer may arrive as `continuation`. No tool output, attachment file contents or internal reasoning is intentionally forwarded.
4. **Return JSON.** [Pairing](../src/ai_bridge/binding.py) handles the starting point, text budget, expansion references and delivery progress. A first pull takes the most recent completed turn by default. Later pulls return queued updates in order. Writing to stdout precedes saving the position. An interrupted save can cause a repeat.
5. **Keep recovery possible.** A [hook preview](../scripts/handoff.py) has its own cursor tied to the current manual position. It does not acknowledge a manual pull. A successful write cannot prove that a client used the result. `resume --replay` rechecks the latest turn without advancing the normal position.

History search follows a separate path. A local, rebuildable SQLite FTS5 index is created only when needed. Source checks still apply to cached hits. Shared decisions live in ordinary Markdown. Neither source is automatically injected into a handoff. A project memory change can add a version hint.

## Compatibility

| Path | Evidence and limits |
| --- | --- |
| WSL, Linux filesystem, Python 3.11–3.14 | Target environment. Tests use isolated client data on Linux. Hook commands use `/usr/bin/python3` even if the CLI uses a virtual environment. |
| Codex desktop | Main WSL sessions with `.codex/state_5.sqlite` and local rollouts, including verified page chains. Manual handoff tested live. An unknown newer state database can stop reads. |
| Antigravity desktop | Main WSL chats with `conversation_summaries.db` and `brain/<id>/.system_generated/logs/transcript_full.jsonl`. Home and No Project chats need explicit binding or grants. Manual handoff and prefetch tested live. |
| Codex prefetch | Verified with a trusted `UserPromptSubmit` hook and a manually submitted prompt in a paired WSL desktop chat. The peer result arrived before the answer without a tool call. Only the preview cursor advanced. Delegated prompts can follow a different event path. |
| Windows home mounted in WSL | Optional history input with `--windows-home`. A native Windows chat cannot serve as a live WSL binding. |
| Other systems or storage layouts | No claim of support for macOS, native Windows execution, remote-only logs or other client releases. |

These are client implementation details. Run `doctor` after upgrading a client and inspect `compatibility` before relying on a changed layout. See [troubleshooting](troubleshooting.md) for recovery.
