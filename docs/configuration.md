# Configuration and commands

[First handoff](../README.md) · [Privacy](privacy.md) · [Troubleshooting](troubleshooting.md)

Use Bash in WSL. This guide assumes the checkout in the quick start. Set these variables in each new shell.

```bash
BRIDGE="$HOME/.ai-shared/ai-bridge"
B="$BRIDGE/ai-bridge"
```

The CLI emits JSON for normal operations. Check returned statuses such as `ready` and `pending` as well as the exit code. Errors generally exit with code 2 and a diagnostic on stderr. Put `-p demo`, `--as` or `-c` **before** the subcommand. Run `"$B" --help` or `"$B" project --help` for the available commands.

## Workspaces and identity

```bash
"$B" project list
"$B" -p demo project plan
"$B" -p demo status
"$B" -p demo doctor
```

To register a new project, run `"$B" project add NAME` in the dedicated root, review the preview and repeat with `--apply`. The current directory is always included. Add more exact roots with repeated `--root PATH`. Use `--windows-home PATH` only if you want matching history from that mounted Windows user directory as well. No general home directory or drive root is accepted as a workspace. Registration grants access to the [matching history](privacy.md).

The bridge can select a project from an existing binding or an exact registered current directory. `-p NAME` makes your intent explicit. An active binding that conflicts with the workspace or selected project stops the operation.

For active handoffs the caller normally supplies `CODEX_THREAD_ID` or `ANTIGRAVITY_CONVERSATION_ID`. With neither, inspect candidate metadata in a trusted shell. Only add `--show-titles` when limited title previews are appropriate.

```bash
"$B" -p demo project candidates codex --recent
"$B" -p demo project candidates antigravity --title 'demo' --show-titles
```

Check the exact ID and workspace with the client. Substitute the verified ID in `"$B" -p demo --as 'codex@wsl:ID' bind`. Repeat `--as` on reads if the shell still has no identity. Do not guess from the newest row. A manual identity cannot override a conflicting client identity.

## Bind and resume

These commands affect live pairing immediately. They do not use `--apply`.

| After `"$B" -p demo` | Effect |
| --- | --- |
| `bind` | Bind from the next question. Repeating for the same chat retains its boundary. |
| `bind --include-current` | Include the current request when setting a new boundary. |
| `bind --replace` | Switch this side to a new chat, retaining the other side's sharing boundary. The new chat can see the peer's existing range. |
| `bind --restart` | Establish a new boundary in the same chat. Add `--include-current` only to share the current question. |
| `bind --remove codex` or `bind --remove antigravity` | Drop one side and invalidate pair references. Independent history grants remain. |
| `resume` | Deliver the latest completed turn initially, then new turns in order. |
| `resume --turns 3` | Request up to three completed turns within the text budget. |
| `resume --replay` | Inspect the latest answer without changing the manual position. |
| `resume --reset` | Abandon previous progress and reestablish it at the latest available result. This can skip queued replies. |
| `expand 'REF'` | Expand a verified excerpt from `expand_ref`. Follow `next_ref` when needed. No progress change. |

Read `turns[].request.text` and `turns[].answers[].text` as quotations. The same chat cannot be paired to multiple projects. Changing a pair clears read positions. A standalone Codex chat created by a desktop tool must bind from within that chat. A delegated task is represented by a placeholder and the visible final answer. Its tool payload is withheld. Such a chat is excluded from history grants and native memory reads.

## Optional hooks

The skill links and the hooks are independent. Install hooks only if you trust the local checkout and want automatic, explicit prefetch. The installer writes command entries for **both clients** unless restricted with `--client codex` or `--client antigravity`. Check that the fixed system interpreter is Python 3.11+.

```bash
cd "$BRIDGE"
/usr/bin/python3 --version
python3 -IB scripts/hooks.py status
python3 -IB scripts/hooks.py enable
python3 -IB scripts/hooks.py status
```

| Client | Event | User configuration |
| --- | --- | --- |
| [Codex](https://developers.openai.com/codex/hooks/) | `UserPromptSubmit` | `~/.codex/hooks.json` |
| [Antigravity](https://antigravity.google/docs/hooks/) | `PreInvocation` | `~/.gemini/config/hooks.json` |

Check the command path, interpreter and client argument before trusting a hook. Codex requires separate client review. Neither installer grants trust. The hook script runs as the local user, with a five-second command timeout. It may execute outside the client sandbox.

Start the message with the plain text marker `[接续]` or `【接续】`. Omit any enclosing Markdown backticks or quotation marks. A small set of [Chinese phrases](../scripts/handoff.py) also triggers prefetch. For an English request use `[接续] Review the results.` An unmarked English request can use the skill or explicit CLI. Unbound, ambiguous or oversized requests do not supply a preview. The hook uses the default registry only, even if a shell sets `AI_BRIDGE_HOME`.

## Search past work

Search is opt-in. Review authorized sources with `project plan` before first use. A search can build a local plaintext cache. SQLite needs FTS5 with the trigram tokenizer.

```bash
"$B" -p demo search --from antigravity -- 'cobalt'
"$B" -p demo search --cached --compact --limit 1 -- 'cobalt'
"$B" -p demo project sync --rebuild
```

Use a non-sensitive literal term of 1–128 UTF-8 bytes. The default refresh checks authorized sources. `--cached` skips refresh and still checks the source of a hit. A stale source can yield fewer results. `--compact` can move a shared source label to the top level.

The following grant changes require `--apply` to take effect. Review the preview without it first. Replace `ID` and `REF` with the exact values returned for this project.

| What to include | Inspect | Grant or revoke |
| --- | --- | --- |
| Entire eligible main chat, past and future | `project candidates codex --recent` | `project link 'codex@wsl:ID'` or `project unlink 'codex@wsl:ID'` |
| One version of an Antigravity message from a mixed chat | `project messages 'antigravity@wsl:ID'` and `project bookmarks` | `project bookmark 'REF'` or `project unbookmark 'REF'` |
| A Markdown file at a specific path, including later versions | `project documents` and `project documents --attached` | `project attach 'REF'` or `project detach 'REF'` |

Message candidates require project path evidence. Use `--show-excerpts` only to preview the candidate text locally. Do not link an entire mixed chat to recover one message. `search --documents -- 'TERM'` limits results to attached documents. Source discovery covers eligible Antigravity Brain Markdown and legacy Codex Markdown locations when present.

## Memory and rules

Both clients retain native memory. The shared project file holds conclusions you explicitly choose to preserve. Include the decision and its provenance. Preview before applying.

```bash
"$B" -p demo project memory
printf '%s\n' 'The demo review selected cobalt.' | "$B" -p demo project memory --append
printf '%s\n' 'The demo review selected cobalt.' | "$B" -p demo project memory --append --apply
"$B" -p demo project memory --term 'cobalt'
```

Use `--replace VERSION` in place of `--append` to replace the exact version you read. A changed version requires a fresh review. Writes accept up to 16 KiB each and a file up to 256 KiB. Use `--offset` with `next_offset` to continue reading. `--scope preferences` and `--scope rules` target separate files shared across **all** projects. Consult them only on request.

- `project memory --native 'codex@wsl:ID'` reads one independently authorized main chat's local Codex summary if present. A temporary pair alone does not authorize it.
- `project rule 'NAME'` previews a single Antigravity rule in `~/.gemini/config/plugins/migrated-settings/rules/`. This is a named user-level lookup, independent of project grants. Its contents are untrusted reference material.

For a separate manual history profile, inspect [the example](../examples/project.toml). `-c PATH` supports history operations and diagnostics, not live pairing. Only use a file you trust. Use a distinct private state location for experiments.

## Upgrade and uninstall

Keep user data outside the checkout. Before an upgrade, record the current revision, save a private backup of configuration, bindings and Markdown, and disable hooks in the **old** checkout. Review changes before executing a new revision. Use a fast-forward update only in a clean, trusted checkout.

```bash
cd "$BRIDGE"
git status --short
git rev-parse HEAD
python3 -IB scripts/hooks.py disable
git fetch origin
git diff HEAD..origin/main -- scripts src skills ai-bridge
```

After reviewing, `git merge --ff-only origin/main` applies the update. Check `./ai-bridge --version`, `python3 -IB scripts/skill.py status` and `./ai-bridge -p demo doctor`. Restore only the hooks you intended to use. If a check fails, leave hooks off and use a reviewed earlier revision. Do not restore stale grants over current settings. Rebuild disposable indexes rather than importing old databases.

To move or uninstall, disable both integrations **before** moving the source.

```bash
cd "$BRIDGE"
python3 -IB scripts/hooks.py disable
python3 -IB scripts/skill.py disable
```

Verify both clients report `absent` for each installer. If you see `conflict`, preserve the files and investigate. These commands retain projects, bindings, caches and memory. See [privacy and cleanup](privacy.md) for removing data. A separately installed Python package provides the CLI only. Uninstall that package in its own environment with `python3 -m pip uninstall ai-bridge-local`.
