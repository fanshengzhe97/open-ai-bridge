# Troubleshooting

[Quick start](../README.md) · [Configuration](configuration.md) · [Privacy](privacy.md)

Start with the manual handoff. Run the following in WSL, substituting your registered project name for `demo`. Keep raw output private. It can include home paths and chat IDs.

```bash
cd "$HOME/.ai-shared/ai-bridge"
python3 --version
./ai-bridge --version
python3 -IB scripts/skill.py status
python3 -IB scripts/hooks.py status
./ai-bridge project list
./ai-bridge -p demo status
./ai-bridge -p demo doctor
```

## The skill or chat is missing

- **No skill found.** Expect `enabled` for each client. Verify that the checkout still exists, the launcher is executable and the skill file is owned by you and cannot be written by the group or others. Check that the client uses the same WSL distribution and home. Reload skill discovery. A fresh shell will not inherit the earlier shell's `B` variable.
- **Conflict or broken link.** Inspect the exact path, including the old checkout location. Disable a previously installed copy from its own checkout first. Do not overwrite another plugin. The installer only manages its own entries.
- **Missing identity.** Run `bind` from the actual main chat. An unrelated terminal, a Windows-local chat and a WSL chat can use different stores. For an eligible chat without an environment identity, use [candidate inspection](configuration.md#workspaces-and-identity). Avoid child chats and forks. If multiple projects claim the same source, resolve the ownership first.
- **Not ready.** `status` needs a verified binding for each client. Check whether both chats were bound to the same project, whether their workspaces moved, and whether either became archived. `ready` alone does not guarantee a new completed reply.

## Hooks page is empty or no preview arrives

1. Verify `/usr/bin/python3 --version` is 3.11 or newer. Hook commands use that exact interpreter. They read the default registry even if a terminal overrides `AI_BRIDGE_HOME`.
2. `configured` confirms a configuration entry only. Make sure the settings page belongs to the same WSL environment. A Windows-local page can show a different hook list. For Codex, review `UserPromptSubmit` in the matching client. In a WSL CLI session, the [documented `/hooks` command](https://developers.openai.com/codex/hooks/) can show pending review. Inspect the command ending in `scripts/handoff.py codex` before trusting that individual entry. Never edit trust hashes by hand.
3. Check that a **new** peer question and completed answer exist after binding. Submit `[接续] Report the last result.` manually in the paired recipient chat. The first non-whitespace character should be `[` when using this marker. A leading backtick, quote or list bullet prevents the match. A delegated message can follow a different event path. For [Antigravity](https://antigravity.google/docs/hooks/), a repeated invocation of the same prompt is intentionally suppressed.
4. No preview can also mean the identity, path or final log record could not be verified, or the preview exceeded its byte limit. Use `resume --replay` to inspect the latest result without advancing manual progress. Use `resume` to continue the ordinary queue. Avoid running both on every switch.

To verify delivery, have the peer reply with a fresh random value. In the receiving chat, manually submit the following as plain text without including the value. Check that the answer matches and that the assistant made no tool calls.

```text
[接续] Return only the latest peer result from this preview. Use no tools. If no preview arrived, reply MISSING.
```

A successful simulated event or a trust record alone cannot confirm delivery in your client.

## Understand a handoff result

| Field or status | Meaning and next step |
| --- | --- |
| `empty` | No completed update in this range. Ask a fresh question in the peer after binding. |
| `pending` | A final answer or log write is incomplete. Wait for completion before retrying. |
| `earlier` | Older turns preceded the initial selection. Try `resume --replay --turns 3` for recent context. |
| `more` | Another pull can return queued content. Fetch only if needed. |
| `continuation` | A later answer belongs to a previously seen question. |
| `gaps` | An interruption or missing record broke continuity. Check the source before relying on the excerpt. |
| `superseded` | A rollback or rewrite invalidated the position. Inspect `resume --replay`. Use `resume --reset` only to discard old progress. If the starting point is invalid, reestablish it in the original chat with `bind --restart`. |
| Invalid `expand_ref` | The source, grant or binding changed. Search or resume again within the current scope. |

## Search and storage

- **No search hits.** A binding alone does not authorize history search. Check `project plan`, `empty_reason`, `stale_matches` and `skipped`. A registered parent directory does not automatically cover descendant workspaces.
- **Missing FTS5 or trigram.** Check your Python build with the in-memory test below. Use a Python build with the required SQLite features for search.
- **Permission error.** Use a private Linux directory you own. Check the exact state path, parent permissions, links and file modes. Avoid broad permission changes to a whole home directory.
- **Changed layout or unavailable source.** Inspect `doctor` and, when appropriate, `doctor --probe`. The probe decodes authorized logs in memory and can take time. `review` flags a difference. `error` needs investigation. Preserve native databases, their WAL files and the original logs. Do not force a schema version or reassign a chat by editing its state.

```bash
python3 - <<'PY'
import sqlite3
db = sqlite3.connect(":memory:")
db.execute("CREATE VIRTUAL TABLE check_fts USING fts5(body, tokenize='trigram')")
print("FTS5 trigram available", sqlite3.sqlite_version)
db.close()
PY
```

For a reproducible report, include only sanitized versions, the operation and a minimal invented example. See [security reporting](../SECURITY.md).
