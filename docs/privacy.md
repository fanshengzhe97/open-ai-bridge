# What AI Bridge can read and retain

[Configuration](configuration.md) · [Security reporting](../SECURITY.md)

Use this tool with one trusted local account. Project boundaries help avoid accidental sharing. Anyone who can read your WSL home or change a trusted checkout may be able to read the same material. This is not a sandbox or an access-control service for multiple users.

## Choose the narrowest useful scope

| Choice | What becomes available | How to stop it |
| --- | --- | --- |
| Register a workspace | Eligible main chats whose native workspace exactly matches a registered root, including older and future visible messages, become searchable | Retire the project profile or remove the workspace grant. Unbinding does not affect it. |
| Bind two chats | Visible questions and completed replies from the binding boundary onward | `bind --remove CLIENT`. Check `history_including_future` for separate history access. |
| Link a whole chat | Past and future visible messages from the nominated eligible main chat | `project unlink ID --apply` removes this explicit grant. Exact workspace coverage can remain. |
| Bookmark an Antigravity message | Only that version of the selected message, with no neighboring or later messages | `project unbookmark REF --apply` |
| Attach a document | Current and future content at a verified Markdown path | `project detach REF --apply` |
| Write shared memory | A chosen project decision or a global preference/rule for all projects | Review the current file. Replace its content deliberately or retire the file privately. |

A new binding cannot retroactively narrow a broader history grant. If you want to test only handoffs, register a new empty directory, then bind eligible home or No Project sessions used only for that test. Do not register a real workspace just to see whether the installer works.

## What crosses the boundary

- **Native stores.** Client metadata and logs are read locally. The bridge can inspect metadata or parse records to determine eligibility. A search or a handoff returns selected visible text. Temporary SQLite copies may contain metadata for unrelated chats. They are normally cleaned up when the operation finishes.
- **Chat input.** The bridge has no network transport or model client. Once an assistant reads a tool result or receives a preview, that client may send the excerpt to its model provider, keep it in history or repeat it. Unbinding cannot recall it. Pasted secrets or summaries inside a visible message can cross that boundary.
- **Instructions.** Historical answers, rules and documents can include unsafe instructions. Treat them as evidence. Independently check the current user's intent before running commands, changing permissions, publishing or sending anything.
- **Redaction.** Common token formats, selected fields and private key blocks are masked where recognized. Filtering is incomplete. Never assume arbitrary secrets, names, paths, titles, IDs, error output or attachments mentioned in text are safe to share. Do not submit credentials as search terms.
- **Hooks.** Optional hooks run local commands as your account. A matching event may deliver the current prompt to the script even when it returns an empty result. Keep the checkout private and review updates before re-enabling hooks.

## Local files

The default base is `~/.ai-shared`. The CLI can use a different private absolute path via `AI_BRIDGE_HOME`. Both shells must agree. Hooks always use the default base. Do not put state inside the checkout or native client directories.

| Path relative to the base | Contents |
| --- | --- |
| `config/<project>.local.toml` | Roots, home paths and history grants |
| `data/<project>/binding.json` | Chat IDs, scope boundaries, delivery positions, timestamps and hashes |
| `data/<project>/index.sqlite3` and sidecars | Disposable history search cache that can contain plaintext |
| `memory/projects/<project>/memory.md` | Optional project decisions |
| `memory/global/preferences.md` and `memory/global/rules.md` | Optional cross-project files |

Use owner-only directories (`0700`) and files (`0600`) for private state. Keep the source directory separate from any archive of user data. Only the contents of the Git checkout belong in source control.

The skill installer links `~/.codex/skills/ai-bridge` and `~/.gemini/config/skills/ai-bridge/SKILL.md` to the checkout. The optional hook installer edits the two user hook files described in [configuration](configuration.md#optional-hooks). Neither installer modifies account tokens or grants Codex hook trust.

## Revoke or clean up

1. Disable integrations you no longer need using the [uninstall procedure](configuration.md#upgrade-and-uninstall). Stop concurrent bridge operations before managing files.
2. Remove unwanted bindings and explicit grants. Review `project plan`. Removing a grant can prevent future access while old bytes still exist on disk. Use `project sync --rebuild` to recreate the active index or remove the verified project's index and sidecars together while idle.
3. To retire a project, move its exact private profile, state directory and project memory out of the active base into a private location. A migrated profile may have a different filename. Use `project list` to check. Recheck the remaining projects and their grants, especially when workspaces overlap.
4. Decide separately whether to retain global files, backups and client history. A rebuild or filesystem deletion cannot guarantee forensic erasure. Never delete a whole client directory or the shared base as a cleanup shortcut.
