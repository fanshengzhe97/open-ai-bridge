# Troubleshooting

[Quick start](../README.md) · [Configuration](configuration.md) · [Privacy](privacy.md)

Start with the manual handoff. Run the following in the local client environment, substituting your registered project name for `demo`. Keep raw output private. It can include home paths and chat IDs.

```bash
cd "$HOME/.ai-shared/ai-bridge"
python3 --version
./ai-bridge --version
./install.sh --status
./ai-bridge project list
./ai-bridge -p demo status
./ai-bridge -p demo doctor
```

## Installation or upgrade

- If `python3` is older than 3.11 on macOS, the installer and launcher can still discover a compatible interpreter. Use a verified Python 3.11+ interpreter for direct Python commands.
- For Bridge-only or Dispatch-only installations, inspect only the intended components with `./install.sh --no-dispatch --status` or `./install.sh --dispatch-only --status`. Installation alone never starts a worker.
- A legacy 1.1.0 binding must be archived offline and explicitly rebound. [Check the upgrade procedure](configuration.md#upgrade-and-rollback) before operating on any project. Changing a version number can lose or misapply access boundaries.
- If an older script calls `memory`, switch to authorized search and original references. A legacy compaction hook no longer injects a project note.

## Dispatch

- **Worker missing or failed.** Check the executable, its App Server support and the availability of file-based credentials in the launching environment. A configured skill alone cannot verify a live login. Keep credential contents private.
- **No completion event.** Use `scripts/dispatch.py status --task-id TASK --attempt-id ATTEMPT` from the checkout. Inspect the saved receipt and [recover the attempt](dispatch.md#controls-and-recovery) before considering a new run. A status check can reconcile state.
- **Write or approval denied.** Check the sandbox and authorized directories. A read-only review cannot declare a deliverable. External paths for write tasks require an explicit directory grant. A retry or resume cannot silently enlarge permission.
- **Cleanup uncertain.** Check `process_cleanup`, `auth_scrub` and any surviving processes. On macOS, `cleanup_unverified` can remain even when no child is visible.

## Sync and lookup checks

- **An annotation produced no preview.** Use a prefix in the request or first nonempty comment. Selected text, file names and attachment contents are ignored. With attachments, a read needs the recognized request field below the client notice. Check the current local chat and its hook. Use a direct message if the client sent an unfamiliar wrapper.
- **A large fill looks incomplete.** Check consecutive page numbers, `next_range` and the trailing `complete` field. A clipped page cannot confirm full coverage. Retry that page or use smaller fills. An expired range requires a fresh check.
- **A worker is missing.** Check `bindings.<source>.workers`. Upgrades preserve earlier choices. Direct lookup requires the source's full binding history and a verifiable parent. Chat-only registration grants no new directories. A missing match or a `skipped_*` count leaves the result inconclusive.

## The skill or chat is missing

- **No skill found.** Expect `enabled` for each client. Verify that the checkout still exists, the launcher is executable and the skill file is owned by you and cannot be written by the group or others. Check that the client uses the same local home and, on WSL, the same distribution. Reload skill discovery. A fresh shell will not inherit the earlier shell's `B` variable.
- **Conflict or broken link.** Inspect the exact path, including the old checkout location. Disable a previously installed copy from its own checkout first. Do not overwrite another plugin. The installer only manages its own entries.
- **Missing identity.** Keep all original sharing flags when supplying an ID. For the quick start, use `bind --future-only` in the actual main chat. An unrelated terminal, a Windows-local chat and a WSL chat can use different stores. For an eligible chat without an environment identity, use [candidate inspection](configuration.md#workspaces-and-identity). Avoid child chats and forks. If multiple projects claim the same source, resolve the ownership first.
- **No matching directory.** For home or No Project chats, use a named profile created with `project add demo --no-project`. Select it explicitly with `-p demo` when binding. An empty history inventory for the project does not block pairing.
- **Not ready.** `status` needs a verified binding for each client. Check whether both chats were bound to the same project, whether their workspaces moved, and whether either became archived. `ready` alone does not guarantee a new completed reply.

## Hooks page is empty or no preview arrives

- Send `#tb` at the start of the receiving message. Use `#tb 最近五轮` for review. Counts inside a task such as `#tb 分析最近十条实验记录` leave the command in incremental mode.
- Check `unbound` or `unpaired` with `status`. A `busy` preview leaves the work unread. For `expired`, use a recent-turn review. A malformed count returns `invalid`.
- For an unexpected failure during an explicit preview, inspect `~/.ai-shared/log/hook-errors.log` if present. It retains up to 100 timestamps and exception classes, without request text, IDs or paths. Ordinary messages skip this code.


1. On Linux/WSL, verify `/usr/bin/python3 --version` is 3.11 or newer. On macOS, `install.sh` writes a verified Python 3.11+ path into `hooks.json` (if you later upgrade or move that Python, re-run `./install.sh` to migrate `outdated` entries cleanly; install `brew install zstd` if reading `.jsonl.zst` logs on Python 3.11–3.13; keep Finder `.DS_Store` out of `skills/*/`). Hook commands read the default registry even if a terminal overrides `AI_BRIDGE_HOME`.
2. `configured` confirms a configuration entry only. Make sure the settings page belongs to the same client environment. A Windows-local page can show a different hook list. For Codex, review `UserPromptSubmit` in the matching client. In a WSL CLI session, the [documented `/hooks` command](https://developers.openai.com/codex/hooks/) can show pending review. Inspect the command ending in `scripts/handoff.py codex` before trusting that individual entry. Never edit trust hashes by hand.
3. On Antigravity, a queued prompt or **Send now** can run after the hook has received the previous input. If the current request lacks a preview, follow the [busy chat instructions](usage.md#sync-during-work). A visible `pending`, `busy`, `unbound` or `empty` is already a result. Do not request the same delivery again.
4. Ordinary prompts trigger no bridge reads, even with an old 1.2.2 binding. Have the peer finish a new answer after binding. Send `[同步] Report the last result.` in the receiving chat without quotes or backticks. `[接续]` remains an alias. A Codex desktop delegation can skip the submit event. [Antigravity](https://antigravity.google/docs/hooks/) can deliver a missed incremental preview on a verified later invocation. A successful delivery is deduplicated by the original user step.
5. A missing preview can also mean the identity, workspace, path or log could not be verified. Check for a workspace change in the receiving chat and wait for incomplete writes. Use `resume --replay` to inspect the latest result without advancing delivery, or `resume` for an incremental read. Both the CLI and hook use the same cursor for that direction.

To verify delivery, have the peer reply with a fresh random value. In the receiving chat, manually submit the following as plain text without including the value. Check that the answer matches and that the assistant made no tool calls.

```text
[同步] Return only the latest peer result from this preview. Use no tools. If no preview arrived, reply MISSING.
```

A successful simulated event or a trust record alone cannot confirm delivery in your client.

## Recovery

- **Interrupted sync.** Send `#tb` again to include unconfirmed work. `recover last` returns the previous confirmed nonempty delivery, which can be older than the interrupted request.
- **Repeated work.** A missing or altered receipt, a restricted answer format or a changed local record can cause a repeat. For an explicit increment without a task, send `#tb` alone. Check the native completion in the receiving chat. A fallback reporting `delivered` means the same request already received a preview. A `read_only` fallback leaves progress unchanged. Do not issue a reset to address a repeated preview.
- **Earlier turns missing.** A new history-enabled pair can select up to five prior turns. Existing selections, restricted bindings and restarts can still have zero. Preview limits can leave some selected turns outside the first response. Check `backfilled` and `binding_history` in `status`. Use `[同步] 最近5轮` for a read-only review, or `recover peer --turns 10 --offset 5` to go further back. Without binding history, peer review stays within the delivery range and pinned turns. An independent search grant does not change that range.
- **The same turns appeared again.** A recent-turn request stays read-only even with a task appended. To consume updates, send `[同步]` without a recent-turn count. Without a hook, keep the prefix and your task in the same message asking the assistant to run `resume` once. A plain request may return `read_only: true`. See the [worked example](../README.md#try-your-first-handoff). For a review, use an Arabic or Chinese count from 1 to 20 with `轮` or `条`.
- **A turn never appears in sync.** Bridge skips recovery-only commands and recognized short sync receipts. A substantive or unrecognized reply to a bare `#tb` can still appear on the other side. A real task in the same turn remains eligible unless a user input starts with `[独立]`. Whole-chat search and export can still find the messages.
- **No compaction found.** `recover local --before-compact` returns `no_compaction` when the accessible log lacks a verified cutoff. Antigravity checkpoints alone do not qualify. Try `recover local` or `recover peer` for recent visible excerpts. None restores the model's internal state.
- **An old answer appeared in search but never in sync.** The reader can find replies that lacked a safe parent or were missed before your current position. Check the answer's time, source and wording. A sync never rewinds just because the reader changed. If a citation expired, search the authorized chat for a distinctive phrase. Use `doctor --probe` to check for unfamiliar record shapes after client updates.
- **A batch stops halfway.** If `emitted_parts` is missing, the host may have clipped the command output. Check which items actually arrived. Use the relevant citations alone to verify any missing section.

## Understand a handoff result

| Field or status | Meaning and next step |
| --- | --- |
| `probe_busy` | The same log grew during both reads by `doctor --probe`. This check is incomplete. Retry once the log settles. A changed binding or an invalid saved position still reports an error. |
| `empty` | No new completed work in this range. Review older authorized turns if needed. |
| `pending` | A final answer or log write appears incomplete. Its absence does not prove a background task finished. Check the parent chat's reported result. |
| `unverified` | A recognized identity or format check failed without advancing delivery. Run `doctor --probe` for this project. Keep the original logs and binding intact while checking a client update. |
| `refs` | Message references for the question and visible answers. Use `expand REF` from either bound endpoint. Check the pairing and original grant if a citation no longer resolves. |
| `in_progress` | A provisional request or visible update. The final answer is still eligible. Sync after completion to see it. |
| `outline` or `middle_quote` | Quoted excerpts only. Use the numbered `earlier_ref` range or the clipped answer’s `expand_ref` to check details. |
| `continuation` | A later visible answer belongs to an earlier request. A waiting notice may have arrived first. A later tool call can signal pending work. A later sync can deliver the result without repeating the notice. |
| `earlier` / `next_offset` | More completed work precedes the replay. Use `recover peer --offset N` with the returned offset. |
| `gap_hint` | Send `#tb 补读` to continue clipped text or fetch skipped work. Use `resume --dismiss-gap` only when you intend to dismiss remaining reminders. |
| `no_gap` | No outstanding range was recorded. Older versions did not track clipped suffixes. Use `#tb 重读`, `#tb 最近5轮` or a saved reference for a read-only check. |
| `omitted_middle_chars` / `tail` | The preview has two distinct passages. Insert pages labeled `middle` between them in order. A middle may contain evidence or qualifications. |
| `suffix` / `request_hint` | A fill is continuing a clipped message. Match the question excerpt and time with the earlier preview. For multiple replies, `part` is the original one-based answer number. |
| `bulk` on an all-gaps request | Follow the read-only pages for this range. Check page numbers, parts and the completion flag before reporting full coverage. The reminder stays. |
| `held` | This direction ran out of space for separate gap records. Progress is unchanged. Use `#tb 补读` to reduce the pending gaps, then retry sync. |
| `after_restart` with `empty` | No new paired answer was found. Look up the separate reference with `expand REF` only if relevant. It cannot establish who requested that answer. |
| A fill warns that older content has changed | Use only the verified items returned. The older range stays pending. Review the source before dismissing reminders. |
| `not_primary` / `conflict` | Use the bound main chat and check that its workspace belongs to the expected project. |
| `omitted_earlier` / `earlier_ref` | The latest handoff skipped earlier batches. Use `expand REF` on that range while the binding remains valid. New work normally arrives independently of skipped batches. See `held` above. |
| `expand_ref` / `next_ref` | Use `expand --batch REF` for missing middle or suffix text, `expand REF` for a full replay window, or `expand --tail REF` for the end of a message. A stale reference stops an entire batch. Recheck the source before retrying. |
| `from` | The source of the quoted turns. Confirm version and evidence before acting on a peer review. |
| `backfilled` on a turn | This exact turn was selected at binding time. It grants no access to nearby turns. |
| `omitted_answers` | One of the displayed turns has more than 12 answers. Its `earlier_answers` count and `earlier_answer_refs` locate the preceding answers. Use `expand --batch` with the references. If more than eight are missing, follow the earliest answer's own list. `next_offset` still counts questions. |
| `gaps` | An interruption or missing record broke continuity. Check the source before relying on the excerpt. |
| `superseded` | A rollback or rewrite invalidated the position. Inspect `resume --replay`. Use `resume --reset` only to discard old progress. If the starting point is invalid, reestablish it in the original chat with `bind --restart`. |
| Invalid `expand_ref` | The source, grant or binding changed. Search or resume again within the current scope. |

## Search and storage

- **Bookmark checks.** In `doctor --probe`, `busy` defers verification of an active source. `missing` means the readable Antigravity catalog and log store both lack the original session. This calls for review. Check `ready` separately for the active pair. Restore the original chat and full log to revalidate its references. `unavailable` indicates a source that cannot be verified, and `inactive` indicates failed eligibility or content checks. All four categories are excluded from results. Fresh search and sync report the same categories with a `_bookmarks` suffix. Cached search reports the unindexed count.
- **Unavailable ID.** Inventory metadata can outlive the log. Check `doctor --probe` and review individual grants before changing them.
- **Batch rejected.** Check for duplicate IDs, mixed chats restricted to individual messages, other projects' grants and conflicting bindings. A profile change or replaced source can invalidate a plan. Review a fresh preview before applying. A rejected batch leaves the profile intact.
- **No search hits.** Check the peer’s binding history switch and independent grants. Future-only pairing grants no additional search scope. Check `project plan`, `empty_reason`, `stale_matches` and `skipped`. A registered parent directory does not automatically cover descendant workspaces.
- **Old cache rejected.** Run a search without `--cached` or use `project sync` to refresh authorized rows. This leaves delivery positions intact. For a downgrade to 1.2.2, restore the [matching snapshot](configuration.md#upgrade-and-rollback). The old reader requires a field removed on the next binding save.
- **Export denied.** `--peer` requires an active verified pair and whole-chat access. `--source` requires the complete WSL ID from inventory and an independent workspace or explicit whole-chat grant. A binding grant alone cannot authorize a named export. Bookmarks cannot be exported as a chat.
- **Missing export rows.** Check the pipeline exit code with [the local filter](configuration.md#filter-one-chat-locally). Discard partial output on failure. Date bounds exclude unknown timestamps and the end instant. A native line over 8 MiB, a malformed or incomplete record, or an unverifiable page or step can cause missing rows or a rejected export. Check the original chat privately.
- **Missing FTS5 or trigram.** Check your Python build with the in-memory test below. Use a Python build with the required SQLite features for search.
- **Permission error.** Use a private local directory you own. Check the exact state path, parent permissions, links and file modes. Avoid broad permission changes to a whole home directory.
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


### Deep diagnostics on an active chat

A `doctor --probe` check that sees a growing log discards tentative counts and verifies the source again once. `review` with `active_append` means the log grew again. Retry after the turn finishes. The diagnostic writes no index and does not report a partial count as complete.
