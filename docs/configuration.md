# Configuration and commands

[First handoff](../README.md) · [Privacy](privacy.md) · [Troubleshooting](troubleshooting.md)

Use Bash in WSL/Linux or macOS. This guide assumes the checkout in the [quick start](../README.md). The local identifier retains the `@wsl:` spelling on macOS. See [compatibility](architecture.md#compatibility). Set these variables in each new shell.

```bash
BRIDGE="$HOME/.ai-shared/ai-bridge"
B="$BRIDGE/ai-bridge"
```

The CLI emits JSON. [Export](#filter-one-chat-locally) streams one JSON object per line. Check returned statuses such as `ready` and `pending` as well as the exit code. Errors generally exit with code 2 and a diagnostic on stderr. Put `-p demo`, `--as` or `-c` **before** the subcommand. Run `"$B" --help` or `"$B" project --help` for the available commands.

## Installation modes

Run `cd "$BRIDGE"` and select one mode. Hooks and skill links depend on the checkout staying at this path. Review the code and the [permissions](privacy.md) before installing. Neither the installer nor the handoff hook starts a Codex worker.

| Install | Inspect | Remove |
| --- | --- | --- |
| `./install.sh` | `./install.sh --status` | `./install.sh --uninstall` |
| `./install.sh --no-dispatch` | `./install.sh --no-dispatch --status` | `./install.sh --no-dispatch --uninstall` |
| `./install.sh --dispatch-only` | `./install.sh --dispatch-only --status` | `./install.sh --dispatch-only --uninstall` |

- The default manages both Bridge skills, both prompt hooks and the Antigravity [Dispatch skill](dispatch.md). Codex never receives the Dispatch skill.
- `--no-dispatch` leaves any existing Dispatch skill alone. `--dispatch-only` manages only the Antigravity Dispatch skill. It leaves all hooks and Bridge skills alone and cannot be combined with `--client codex`, `--no-skill`, `--pip` or `--no-dispatch`.
- `--client codex` or `--client antigravity` limits management to that client. For a Bridge installation, `--no-hooks` skips hook setup and `--no-skill` skips all skill setup. To remove an existing component use the corresponding uninstall command.
- `--pip` additionally installs the Python package into the selected environment. Installing a wheel by itself provides the `ai-bridge` CLI. It does not install the checkout scripts, skill links or hook configuration. Use the checkout for Dispatch and desktop integrations.
- Run `./install.sh --help` for accepted combinations. A status check describes local configuration. Verify discovery and trust in each running client separately.

## Workspaces and identity

```bash
"$B" project list
"$B" -p demo project plan
"$B" -p demo status
"$B" -p demo doctor
```

For a narrow first handoff use `"$B" bind demo --future-only` in each intended main chat. Plain `bind demo` also opens whole-chat history and worker lookup for eligible sources. A missing project is registered with no automatic directory matches after validating the chat. Check `created_project` and the exact spelling. Names that differ from an existing project only by case, hyphens or underscores stop with a suggestion. Replacement, restart and removal require an existing project.

For separate registration, choose a mode below. Review the preview and repeat the same command with `--apply`.

- In a dedicated project directory, `"$B" project add demo` registers the current directory and grants access to [matching history](privacy.md). Add exact roots with repeated `--root PATH`. Home directories and drive roots are ineligible.
- In a home or No Project chat, `"$B" project add demo --no-project` creates a named profile with no workspace access. It excludes `--root` and `--include`. A subsequent default binding grants that specific chat's visible history to the project. Use `bind --future-only` for future exchanges alone.

Use `--windows-home PATH` only to register a mounted Windows home for history operations. Live pairing requires local client identities.

An already selected chat can work in a registered tree or a real subdirectory of its own project folder. It can also use sibling folders and linked worktrees of the same Git repository. Bridge checks the Git administrative directory and the checkout's return link locally. A similar name, a second clone or a symlink is insufficient. Another registered project's directory takes precedence. This never adds other chats to the history grant.

The bridge can select a project from an existing binding, an exact or nearest registered root, or a unique related Git checkout. `-p NAME` makes your intent explicit. An active binding that conflicts with the workspace or selected project stops the operation.

For active handoffs the caller normally supplies `CODEX_THREAD_ID` or `ANTIGRAVITY_CONVERSATION_ID`. With neither, inspect candidate metadata in a trusted shell. If neither chat has registered the project yet, preview `"$B" project add demo --no-project`, then repeat with `--apply` after reviewing the name. This creates a profile without granting directory access. Only add `--show-titles` when limited title previews are appropriate.

```bash
"$B" -p demo project candidates codex --recent
"$B" -p demo project candidates antigravity --recent
```

Check the exact ID and workspace with the client. Do not guess from the newest row. **Keep the same sharing options when supplying a missing identity.** For the quick start, replace ID and run only the line for the affected chat.

```bash
"$B" -p demo --as 'codex@wsl:ID' bind --future-only
"$B" -p demo --as 'antigravity@wsl:ID' bind --future-only
```

Dropping `--future-only` on a new binding can grant access to past messages and worker reports and select earlier turns. If you chose a different scope, keep your original flags, including any `--no-workers` or `--backfill 0`. Repeat `--as` on reads if the shell still has no identity. A manual identity cannot override a conflicting client identity.

## Bind and resume

Bind each main chat once. `"$B" bind demo` is shorthand for `"$B" -p demo bind`. Use one project selector. Check the command and scope in `next_step` before running it in the intended second chat. Each side controls which of its own messages and workers are available. `paired` counts two registered ends, while `status` verifies availability. Each side starts at its own binding request, so work completed between the two binds remains eligible. When switching, send `[同步]` in the **receiving** chat with the [prompt hook](#optional-hooks). Without the hook, include the prefix, the task and the request to run `resume` once in the same message, as shown in the [quick start](../README.md#try-your-first-handoff). You can add a task such as `[同步] Review the patch.` Ordinary messages trigger no bridge reads. Pairing commands take effect immediately without `--apply`.

| After `"$B" -p demo` | Effect |
| --- | --- |
| `bind` | A normal new binding enables whole-chat history and targeted worker lookup. It selects up to five eligible prior exchanges. A repeat bind keeps the previous selection. |
| `bind --future-only` | Share new exchanges after this request, with no pre-bind selection or extra history grant. Use `--restart` to move an existing boundary. |
| `bind --no-history` | Decline or revoke the binding's whole-chat grant. Existing pins and independent grants still apply. `--history` enables the binding grant. |
| `bind --workers` | Permit both bound main chats to search this side's past and future visible replies and reports from its entire verified worker tree. Enabled on a new full-history source. Requires this source's binding history. |
| `bind --no-workers` | Withdraw this side's worker permission and invalidate its citations. Neither switch changes the sync position on a repeated binding. |
| `bind --include-current` | Include the current request when setting a new boundary. |
| `bind --backfill 2` | Pin up to two eligible turns. Choose 0–20. This controls initial delivery independently of search. Add `--no-history` to avoid a whole-chat search grant. |
| `bind --replace` | Switch this side to a new chat, retaining the other side's sharing boundary. The new chat can see the peer's existing range. |
| `bind --restart` | Establish a new boundary in the same chat with zero prior turns by default. Add `--backfill N` to select earlier turns or `--include-current` to include the current request. |
| `bind --remove codex` or `bind --remove antigravity` | Remove the selected endpoint and its binding grant. Invalidate pair references. Independent grants and the other endpoint remain. |
| `resume` | Read the latest complete work. The first handoff or a catch-up selects up to ten recent batches, a regular handoff up to three. |
| `resume --fill [--turns N]` | Continue clipped questions or replies. Read at most N batches from outstanding ranges (1–20, default 10). Leaves new work and the last sync in place. |
| `resume --fill --all[=RANGE]` | Check every recorded gap for this recipient. Large results are read-only. Use `--all=` with the returned `next_range` for the following page. Incompatible with `--turns`. |
| `resume --dismiss-gap` | Stop reminding this recipient about past omissions. The original messages and existing read permissions stay in place. |
| `resume --turns 3` | Request up to three batches within the text budget. Range 1–20. |
| `expand EARLIER_REF` | Recheck the `omitted_earlier` batches identified by `earlier_ref`. Follow any further `earlier_ref` to go back again. This never moves the cursor. |
| `resume --replay` | Inspect the latest answer without advancing the cursor. |
| `resume --reset` | Abandon previous progress and reestablish it at the latest available result. This can skip queued replies. |
| `expand REF` | Check a message citation, replay a clipped message from the start, open a search window near a hit or follow a continuation. |
| `expand --batch REF1 REF2` | Recheck up to eight references together. Supplying multiple references implies batch mode. |
| `expand --tail REF` | Jump to the end of a message or indexed excerpt to verify a late correction. Range references require a normal expansion. |

Binding with `--backfill 0` skips earlier turns while leaving search permissions unchanged. Restricted chats, `--no-history`, `--include-current` and `--restart` do not select earlier turns by default. A supported restricted endpoint may request a specific count with `--backfill N`. Neither `--future-only` nor `--include-current` accepts a backfill argument. An explicit `--no-history` on a previously bound chat removes its history grant and aggregate counts but leaves any pinned turns in place. Use `bind --restart --future-only` to clear those pins.

For new history-enabled selections, `at_bind` reports the number of eligible earlier turns, their combined visible UTF-8 bytes and how many were pinned. These counts are recorded while checking the source at bind time. They can appear on the first explicit delivery of the selection. They exclude private turns, control-only requests, unfinished work, omitted bodies and the active binding request. Check the actual `turns`, `omitted_earlier` and `expand_ref` fields before describing coverage. No background model processes this history.

On the receiving endpoint, `preview_pending` means a preview awaits verification. It can remain set after the client has answered. `status` leaves the progress record unchanged. On the sending endpoint, `last_delivered` reflects the last confirmed source position.

The next explicit pull checks the previous delivery. Changing an existing chat's history or worker lookup settings also checks its pending receipt under the old settings. The other chat verifies its own receipt. An unfinished reply can still confirm the original batch later. A restart, replacement or removal still resets both directions.

The Antigravity receipt check normally starts from a 64 KiB suffix. A worker notification followed by a matching parent receipt can justify looking up to 1 MiB before the request for the dispatch. The CLI fallback can also look back up to 1 MiB when tool output obscures the last input. It requires a confirmed user record. A single completed planner step calling `run_command` can be ahead of the metadata by one step. Ambiguous cases remain read-only. Late delivery starts from the last 64 KiB and can extend to 1 MiB and 48 steps, with up to eight notices of at most 64 KiB each.

Review `status` for `binding_history`, `independent_history`, `backfilled` and `workers`. Backfill selects visible completed exchanges by record position and digest. It excludes the in-progress bind request when binding from a live chat. Changing the selection in the same chat requires `--restart`. Both a restart and a replacement reset read positions and receipts. A new chat can see its peer's existing range.

### Checking message origin

Each delivered row has `refs` in question and then reply order. The question slot stays first even in a suffix with only a question hint. Antigravity prints the same list beside the time. `bc` identifies Codex and `ba` identifies Antigravity. The next letter identifies user input (`q`), a visible assistant reply (`a`) or a delegated desktop placeholder (`d`). An optional `h` marks an earlier record that needs a history check. Treat the full reference as an opaque string.

Use `expand REF` from either original chat. A reference is bound to its project, pairing, source grant and visible record. Quoting the reference cannot expand access. A change of binding, source grant, position or text can invalidate it. In a long result follow `next_ref` from the same reading side. These reads leave deliveries and omission reminders alone. A citation identifies a message, including a merged user request where applicable. Read the original before attributing a proposal.

### Skipped batches

A sync can skip entire batches at the count or byte limit. When the latest exchange fits, the preview can shorten the directory to keep it intact. For several omissions, `outline` contains numbered short quotations from up to 72 of the latest omitted batches. Entries give a one-based number within that verified range, a request excerpt and, when available, an excerpt from the last visible reply. Repeated replies can be omitted. Where space is tight, `gap_preview` can instead show a sample. A `middle_quote` can highlight a correction in a clipped answer. These are navigation aids. A later fill still covers the entire missing passage.

Only references and progress are persisted. Later syncs include a fixed `gap_hint` until the recipient fills or dismisses the stored ranges. The sender entry in `status` includes `has_omissions` while this reminder exists.

Use `#tb 补读` or `resume --fill` in the same receiving chat. Choose a limit with `#tb 补读5轮` or `resume --fill --turns 5`. The byte budget still applies. An invalid count changes neither position. A confirmed interactive fill or a successful direct CLI fill shrinks the pending ranges. The next fill continues at the first unseen character. On a split reply, insert the `middle` text between the original `text` and `tail`. `omitted_middle_chars` counts characters in the sanitized source, before escaping and line prefixes. A `suffix` row can include a `request_hint` excerpt when the question was already complete and a one-based `part` for each remaining reply in a multi-reply batch. To verify a specific ending directly, pass its `expand_ref` to `expand --tail REF`. Read-only expansion, recovery and search leave the gaps unchanged. A batch reports `partial_parts` when an item has a next page, skipped middle, earlier range or nested clipped message. Positions start at one after deduplication. This flag describes returned excerpts only. It cannot measure what the assistant read in other calls.

An explicit `#tb 补读全部` checks the pending gaps for this recipient. If the 8 KiB preview cannot hold them, `status=bulk` supplies the exact `--all=RANGE` value. Pinned reads and unpinned CLI results above 8192 bytes are read-only. Paging applies the size bound to each page. A large range can require many tool calls. New arrivals remain available for normal sync.

A read-only page is at most 12 KiB. For a split result, check that `page_end` matches `page` and that `parts` matches the number of returned rows. For multi-page results, follow `next_range` with `resume --fill --all=VALUE` and check `page` and `pages`. Each call verifies the current pair and gap. Retry the same value to reread a page. Ordinary progress with the same individually verified spans keeps the page reference valid. A changed range or expired source stops the read. Older merged records also depend on the rolling digest. A long turn may span rows marked `fragment`. Combine each message by its corresponding `refs` entry and `offset` in characters within the missing text. Only consecutive, unclipped pages ending in `complete: true` cover the full range. The reminder stays until incremental fills or explicit dismissal.

Small disjoint gaps can share a preview. New ranges remain separate. Over 48 KiB of gap metadata in one direction triggers `held`, a read-only preview that leaves progress intact. Reduce pending gaps with `#tb 补读` and retry. Read-only pages do not clear gaps. A repeat bind preserves the reminder. A restart, replacement or removal clears both directions. An explicit `resume --reset` discards progress and reminders in its direction. If a model stops after the preview was written, use `recover peer` with an offset to recheck the original. Version 1.4.3 recorded whole skipped batches only. Previous clips have no saved character offset.

A chat-only profile can follow a selected chat from a concrete project folder into a related directory. A home directory or a missing workspace supplies no such project root. Exact native workspace ownership still determines which other chats can be discovered.

The hook and CLI share one cursor per direction. Desktop previews stage a position. On the next sync, [delivery checks](architecture.md#from-request-to-delivery) use the receiving log to verify the previous answer. An unconfirmed preview can repeat. After interruption, retry with `#tb`. `recover last` returns the last confirmed delivery containing turns. `resume --replay` and `recover peer` are read-only. Shortened messages have an `expand_ref`. Earlier omitted batches have an `earlier_ref`. Rewrites, a restart or unbinding can invalidate a reference.

### Filling gaps in a preview

Use the actual references returned by the preview, with the project and identity that received them.

```bash
"$B" -p demo expand --batch "$expand_ref" "$earlier_ref"
"$B" -p demo expand --tail "$expand_ref"
```

Append `:8` to the actual `earlier_ref` to read the eighth omitted batch within the same pinned range. Append `:1+` instead for the first directory page. This single-reference read returns up to 32 numbered rows per page, can include the start of a reply separately, and supplies `next_ref` when more rows remain. Check the final `emitted_parts` count. These reads leave the gap and cursor unchanged.

```bash
"$B" -p demo expand --batch "$earlier_ref:8" "$earlier_ref:14"
"$B" -p demo expand "$earlier_ref:1+"
```

A batch returns `parts` in input order with repeated reference strings removed. The smallest items release their unused portion of a shared 12 KiB text budget to larger ones. Check the one-based indexes in `partial_parts` and the final `emitted_parts` count. If the client hid the end, verify the missing items before claiming coverage. The serialized batch including fields and references is capped at 16 KiB. Dense escaping can reduce the text on a page. A split handoff reference in a batch returns only its missing middle, including on subsequent `next_ref` pages. A prefix-only preview or search match continues after its displayed prefix. Centered search hits can include overlapping context. A 1.3 reference may start from the beginning. A range yields recent batches within its share and may have another `earlier_ref`. Follow a specific `next_ref` only when the missing text matters.

For a split preview, `--tail` explicitly rechecks the source ending and can repeat the displayed tail. For a prefix preview, `--tail` returns the end of the remaining text. If the rest fits, it returns only the missing suffix. `skipped_chars` counts characters skipped between the reference's starting position and the returned tail. For centered search matches, use `previous_ref` to check earlier context.

Each reference keeps its own source and authorization checks. A stale reference fails the command before output. Batch reads reuse a verified transcript within that invocation and scope. Expansion never changes delivery receipts. Index refreshes can update the disposable search cache.

Read `turns[].request.text` and `turns[].answers[].text` as quotations. The same chat cannot be paired to multiple projects. A standalone Codex chat created by a desktop tool must bind from within that chat. A delegated task is represented by a placeholder and the visible final answer. Its tool payload is withheld. Such a chat is excluded from history grants.

## Recover context

For a deterministic read-only view, send `#tb 最近5轮` alone or use a comma before a task, as in `#tb 最近5轮，compare the two fixes.` Choose 1 to 20 in Arabic or Chinese numerals. The unit 条 also means exchanges. Free text uses the incremental preview and leaves the scope decision to the assistant. Exact views keep progress unchanged.

| After `"$B" -p demo` | Chat message | Result |
| --- | --- | --- |
| `recover last` | `#tb 重读` | Recheck the last delivery containing turns. Ignores newly arrived work and leaves both cursors unchanged. |
| `recover` or `recover peer` | `#tb 最近5轮` | Up to five recent peer exchanges. Without a binding history grant, only the delivery range and pinned turns apply, even with separate history access. |
| `recover local --turns 2` | Ask to review two local exchanges | Current chat's recent work within the binding and any backfill, or its separately authorized whole history |
| `recover local --before-compact` | Ask for the original words before local compaction | Work completed before the last verified local compaction |

`recover last` uses the original range boundaries and digest. With no saved range it returns `no_delivery`. Empty syncs and read-only views leave the last range intact. A changed source or pair can invalidate the reference. The client may fit different amounts of text, so check omission and clipping fields. The last range is fixed and takes no extra paging flags.

When initial delivery indicates earlier history and a prior decision matters, try `search --peer --prior --compact -- "term"`. The first pinned question sets an exclusive upper bound by native page and byte offset. Matches and paired or neighboring messages use the same bound, including when timestamps tie. This filter needs both an active binding history grant and pinned backfill. It never widens access or changes delivery progress. Ordinary search remains available under its own permissions.

Use `--turns 1` through `--turns 20` for local or peer recovery. To page backwards, run `recover peer --turns 10 --offset 5`, then use the returned `next_offset`. Offsets count back from the newest completed turn at query time. Inspect timestamps if the peer adds more turns between reads.

Only local recovery supports `--before-compact`. With no verified cutoff, expect `no_compaction`. Antigravity requires a recognized, completed resume marker within the accessible range. A `CHECKPOINT` alone is insufficient. Use `recover local` to read recent visible originals. Each client retains its internal context.

## Optional hooks

The skill and hooks are independent. Install the optional hooks only if you trust the checkout. Installation targets both clients unless you add `--client codex` or `--client antigravity`. Use Python 3.11+ for the manual scripts below. On macOS the installer can discover a newer interpreter even when the system Python is older.

```bash
cd "$BRIDGE"
python3 --version
python3 -IB scripts/hooks.py status
python3 -IB scripts/hooks.py enable
python3 -IB scripts/hooks.py status
```

| Client | Event | User configuration |
| --- | --- | --- |
| [Codex](https://developers.openai.com/codex/hooks/) | `UserPromptSubmit` | `~/.codex/hooks.json` |
| [Antigravity](https://antigravity.google/docs/hooks/) | `PreInvocation` | `~/.gemini/config/hooks.json` |

A legacy `SessionStart` compaction entry may still appear after upgrade. Its handler is a no-op. New installations only add the prompt hooks above.

The Codex prompt handler sets `additionalContextLimit` to 5000. Codex can otherwise save a large preview to a temporary file and show only its beginning and end. This client threshold is approximate. Bridge enforces its own UTF-8 byte limit before handing the text to Codex. A `limited` result from `status` flags an earlier handler without this setting. Upgrade it with `python3 -IB scripts/hooks.py enable --client codex` and review the change in the same client environment. The installer rejects conflicting definitions and never grants trust.

A trusted entry in the settings does not establish what a running chat loaded. After changing the hook, verify a new or reloaded chat. If Codex reports that it shortened a hook result, treat the preview as incomplete. Check the saved output or expand the relevant references before relying on missing details.

Check the command path, interpreter and client argument before trusting a hook. Codex requires separate client review. Neither installer grants trust. The hook script runs as the local user, with a five-second command timeout. It may execute outside the client sandbox.

Start the message with `#tb`, `[同步]` or `[接续]`. Use the shortcut alone or follow it with whitespace, a comma or a colon. Codex can also pass one escaped leading `\#tb`. Plain `tb` and `同步` do not trigger reads. Full-width brackets such as `【同步】` work too. A few fixed [Chinese phrases](../src/ai_bridge/commands.py) also request a handoff. The [prompt hook](../scripts/handoff.py) reads only the default registry. Verified requests without an active pair get a short status. Ambiguous client identities never get conversation content.

A later Antigravity `PreInvocation` can serve a missed sync, recent peer review or last-delivery replay. It cannot consume a gap. The bridge checks the parent, step count, exact user text and a contiguous suffix of at most 48 steps in 1 MiB. Recognized plan, focus and read operations, consecutive standalone completed waits, worker listings, task listings and status checks for the same parent are eligible only with matching results. A worker return must match the prior visible parent task and its verified direct child. A command, unfamiliar tool, new answer or previous delivery stops that attempt. If the client omits the preview entirely, the skill asks the assistant to run the matching operation once. Reviews use `recover peer` or `recover last` and preserve the incremental cursor. This fallback depends on the assistant. No global tool interceptor runs.

Antigravity shows a source label with quoted questions and answers. Following a verified Antigravity resumption, sync and recovery label a visible reply with `after_compact`. They quote the user's own text following `/compact` as a focus note, or show a placeholder when none is available. The original task remains unconfirmed. Previously issued references retain the exact view used for their offsets. A verified child failure can mark the parent's follow-up `after_child_error`. Check the original task before attributing either. A checkpoint body and an internal notification stay out of the text.

Handoffs and turn reviews skip recovery-only commands and recognized short acknowledgments to a bare sync. A substantive answer or unfamiliar acknowledgment to `#tb` alone can appear under `[同步]` on the other side. A real task in the same message or a follow-up in the same turn remains visible. Starting any user input in a turn with `[独立]` excludes the entire turn from those views. Authorized search and export can still return its messages.

If a log grows during a read, Bridge makes up to three attempts to read a stable boundary. Codex workspace verification shares that limit across its scan and final file check. Continued changes or an incomplete record leave the cursor in place. A workspace change outside the approved scope stops delivery.

The hook starts at 8 KiB of injected text including escaped quotes, labels and references. It tries 12 and 16 KiB on the same snapshot to keep the latest question and final answer intact. It may also use the next tier to finish the entire current increment within 1,536 extra UTF-8 bytes. It emits once. The prompt hook keeps omission counts and lookup references in the model context. Codex receives no separate `systemMessage` for partial delivery. Antigravity can display the quoted preview and reference metadata inline. The CLI includes `coverage` in the incremental result when applicable. Fills, replay and recovery remain capped at 8 KiB. When the latest question and final answer fit together, earlier stage reports can be listed as `earlier_answer_refs` with `omitted_answers`. The original sequence is still available through the existing fill operation. See [costs](performance.md) for CLI budgets and client limits.

## Review existing chats

`project inventory` lists eligible main-chat metadata and tracked IDs for one client. It grants nothing. Titles stay hidden unless requested with `--show-titles`. Use `--host windows` for a registered Windows home and `--offset` with `next_offset` for another page.

```bash
"$B" -p demo project inventory codex
"$B" -p demo project inventory antigravity --limit 10
```

Read `bound` independently of `history` (`none`, `workspace`, `explicit`, `binding` or `messages`). A home or No Project location does not identify an owner. `available` describes metadata only. Verify log access with `doctor --probe`. Keep mixed chats out of full binding and use [message bookmarks](#search-past-work).

To change several **whole-chat** grants in one project, replace the example IDs below. Repeat `--link` or `--unlink` as needed. Review the selected IDs, then substitute the returned `plan` digest.

```bash
changes=(--link 'codex@wsl:ID' --unlink 'antigravity@wsl:OLD_ID')
"$B" -p demo project migrate "${changes[@]}"
"$B" -p demo project migrate "${changes[@]}" --plan 'DIGEST' --apply
```

The batch updates one profile atomically. Each link covers past and future visible messages. Unlink removes only the explicit grant and also works for a missing source. To reverse a batch, use the IDs under `inverse` to construct a **new preview**. Restoring a grant requires a verifiable source. Neither direction changes a binding or workspace grant.

## Search past work

For a short word such as `消融`, start with `search --peer -- 消融`. When the result contains `next_offset`, reuse that number with `search --peer --offset 3 -- 消融`. Each page returns up to three eligible results. Offsets count verified matches after duplicate filtering. New messages between requests can change the order. Search does not acknowledge handoffs.

Separate native messages keep their own search positions even when text and timestamps match. For example, a daily progress question can have a different answer each day. A single parent question referenced by several worker returns occupies one result across pages. Each distinct reply remains searchable.

Search runs on demand. Review `project plan` and `status` before use. A search can build a local plaintext cache and requires SQLite FTS5 with the trigram tokenizer. `project sync` only refreshes that index. It leaves both handoff positions unchanged.

```bash
"$B" -p demo search --from antigravity -- 'cobalt'
"$B" -p demo search --cached --compact --limit 1 -- 'cobalt'
"$B" -p demo project sync --rebuild
```

Use up to eight non-sensitive queries of 1–128 UTF-8 bytes each. For 2–8 distinct whitespace-separated words of at least two characters each, the bridge also finds all words in any order within a single message. Punctuation outside simple identifiers and operator words such as `AND` preserve literal matching. Contiguous phrases take priority. `match=all_terms` indicates a distributed hit and `also` separates distant passages. The trigram index gives extra weight to single-term matches in the first or last 96 characters. `--or` adds alternatives in one lookup. Short terms use a substring scan. The default refresh rechecks authorized sources. `--cached` skips refresh but validates a potential hit. `--compact` can combine repeated source labels.

```bash
"$B" -p demo search --peer --or 'timeout' --around 1 -- 'deadline'
"$B" -p demo search --since 2026-01-01 --until 2026-02-01 -- 'baseline'
```

`--peer` requires the caller's verified binding and a whole-chat grant on the peer. It never falls back to other conversations. It excludes `--from`, `--documents` and `-c`. The main exact phrase ranks ahead of exact `--or` alternatives. By default a peer hit includes a preview of its question or up to two replies from the same visible exchange. Message grouping uses indexed user boundaries. When both sides are hits, `paired_with` lists one-based positions in the results instead of repeating the excerpts. Use `--around 0` to return hits alone. `--around 1..3` adds a bounded preview before and after each hit, grouping indexed messages by user request. It can include up to 16 nearby messages per hit with 256-byte excerpts. Message bookmarks and documents never gain neighbors. Times accept UTC dates or ISO timestamps with explicit offsets. Start is inclusive and end exclusive. The same bounds apply to neighbors. Follow `expand_ref` only for needed details. No automatic semantic search runs on each message.

The following grant changes require `--apply` to take effect. Review the preview without it first. Replace `ID` and `REF` with the exact values returned for this project.

| What to include | Inspect | Grant or revoke |
| --- | --- | --- |
| Entire eligible main chat, past and future | `project candidates codex --recent` | `project link 'codex@wsl:ID'` or `project unlink 'codex@wsl:ID'` |
| One version of an Antigravity message from a mixed chat | `project messages 'antigravity@wsl:ID'` and `project bookmarks` | `project bookmark 'REF'` or `project unbookmark 'REF'` |
| A Markdown file at a specific path, including later versions | `project documents` and `project documents --attached` | `project attach 'REF'` or `project detach 'REF'` |

Message candidates require project path evidence. Use `--show-excerpts` only to preview the candidate text locally. Do not link an entire mixed chat to recover one message. `search --documents -- 'TERM'` limits results to attached documents. Source discovery covers eligible Antigravity Brain Markdown and legacy Codex Markdown locations when present.

## Explicit WSL lookup

These live selectors also work with eligible local macOS records. The host field and session IDs use `wsl` on both platforms.

For a question about the paired peer, try `search --peer` first. Ordinary `search` uses this project's permissions and index. To inspect another scope for one request, choose exactly one of the following. These selectors go **after** `search`. The global `-p demo` before the command selects an ordinary project and cannot be combined with them.

```bash
"$B" search --session "codex@wsl:$CHAT_ID" -- 'rollback'
"$B" search --project demo --from antigravity -- 'rollback'
"$B" search --all --or 'revert' -- 'rollback'
"$B" expand "$REF"
```

Use a full `codex@wsl:ID` or `antigravity@wsl:ID`. A project lookup uses verified ownership, including exact registered workspaces. `--all` can scan eligible unbound WSL main chats too. It can take longer. No selector creates grants, opens a worker, imports documents, saves a global index or changes sync progress. An ordinary prompt never starts a background scan.

Standard live searches require attributable completed exchanges and skip control-only turns and exchanges marked `【独立】`. They exclude restricted bindings, message-only shares, ambiguous owners, chats retired by this version, archived or delegated threads and unverified identities. A pre-existing independent authorization still governs ordinary project search. Unbinding is not an OS privacy boundary. Keep sensitive work under a separate account if another process must never read it.

Expect up to three matches and about 900 bytes of excerpts in total. Use `--since`, `--until`, `--offset`, `--or`, `--from` or `--compact` to narrow the output. Check `skipped`, `partial`, `unavailable` and `next_offset` before treating a search as exhaustive. Each hit identifies its chat, role, time and project when known. Expand its `ref` with the normal command. Expansion rechecks the source and scope live. Stale references require a fresh search. Use the peer index for adjacency, historical message-only grants and original visible replies that cannot be assigned to a completed turn.

## On-demand work history

When a full-history Codex source receives another Codex chat’s message in a verified user task, an incremental `resume` can include `handoff_count` and `handoffs` separately from `turns`. Each entry has a `sender`, `question_ref`, `excerpt` and `expand_ref`. The question reference matches the first citation of the receiving task or says `in_progress`. The Antigravity hook shows a shortened sender ID. Resolve the reference to verify the full identities and original wording. An older authorized handoff remains searchable even after sync advances.

Use `search --peer --trace MODE -- 'term'` for the paired peer. The default project, `--session ID`, `--project NAME` and `--all` use the live WSL main-chat eligibility rules above. Choose one source scope. A mode named `all` combines evidence types within that scope. It does not widen the selection of chats.

| Mode | Eligible text |
| --- | --- |
| `progress` | Recorded visible status updates and identifiable stage replies |
| `call`, `result`, `tools` | Tool names and filtered arguments, matched text output, or both |
| `all` | Eligible questions, replies, progress and tools |
| `handoff` | An incoming Codex desktop delegation with a verified receiving task, sender ID and agent authorship |
| `summary` | A populated Codex compaction message or a recognized Antigravity checkpoint summary |

A verified open task may supply a partial progress update or a completed tool step even before its final answer. A checkpoint can cite an Antigravity artifact. Bridge masks its local directory and never opens the linked file.

Only the last two modes may omit the term to list recent records. They require `--peer` or `--session ID` for a full-history bound source. They are separate from `all`. No sender log, replacement history or inferred reconstruction is read. `searchable_summaries` counts readable eligible summaries in the time range before keyword filtering. A summary can be unavailable even when native compaction succeeded.

For the same keyword, combined modes surface the strongest match of each kind before showing repetitions. Prefer a single type for a specific fact.

For the first three rows, add `--workers` for the authorized worker tree, or `--include-workers` to return both the bound main chat and its tree. Add `--peer` for the opposite endpoint. A combined query has up to two hits per group, with independent `next_offset` values in the top-level result and the `workers` object. Follow up in the relevant scope only. Reuse `--since`, `--until`, `--or`, `--offset` and `--compact`. Live work lookup excludes separate config files, cached data, documents, prior-only filtering and neighboring turns.

Results carry `role`, `at` and source information. For a tool result check `tool`, `task`, `call` and `call_ref`. A recorded exit code may be present. Expand a main-chat `ref` or worker `expand_ref` using `expand REF`, or combine the result and call with `expand --batch REF CALL_REF`. Expansion starts near the match for long records. Follow `previous_ref` to the beginning and `next_ref` for more. A single main-chat page allows 4 KiB, a worker page 12 KiB, and a batch shares 12 KiB across up to eight references. Receipt and sync positions stay unchanged.

## Search worker trees

When you create a new full-history binding, both paired main chats can query that source's visible worker replies and reports at any verified depth. The existing per-source setting covers the entire tree, including tasks delegated by a stage lead. Set `--no-workers` at bind time to opt out. An upgrade or repeat binding keeps the existing choice. A restart retires old worker permissions. An eligible replacement starts with its own defaults. To enable an existing full-history source, run `"$B" -p demo bind --workers` there. Check `bindings.<source>.workers` in `status`. A workspace, bookmark or standalone history link alone grants no worker access. A future-only source stays off. Do not widen scope to answer a search.

A Codex worker's recorded path and log header must agree. Its working directories must belong to the selected project as described above. Antigravity also checks the native project, direct parent, launch and recipient. An unverified link cuts off its descendants. Expanding a hit reads its chain of ancestors and the target, without opening sibling logs.

Run from the other bound main chat. Drop `--peer` for a local lookup.

```bash
"$B" -p demo search --peer --workers --limit 1 --or 'latency' -- 'p95'
"$B" -p demo expand REF
```

- Literal matching and UTC `--since` and `--until` follow main search. Results prioritize the first term and direct replies over relayed reports. Process hits favor distinct workers within a role, then recency. Identical text from the same worker and role appears once. Pass `next_offset` as `--offset` for another page. New activity can shift pages.
- Results give `scope`, `parent`, `worker`, `role`, `at` and `expand_ref`. For nested workers, `depth` counts levels from the main chat and `parent_worker` identifies the immediate supervisor. A direct worker is level one. The page cap is 1 KiB for one match and 2 KiB for two. A clipped `excerpt` has `truncated`. Worker hits and expansion pages carry `sync_excluded: true` when the originating main-chat turn is excluded from sync. If the parent turn cannot be established, `parent_unverified: true` signals uncertainty. These labels preserve existing access settings. A worker expansion starts at the beginning and returns up to 12 KiB of UTF-8 body. Follow `next_ref`, use `--tail` for the ending or combine references with `--batch`.
- If the parent request can be verified and replayed, `parent_ref` points to the relevant Codex turn or the Antigravity launch question. Use `expand` to read it under the existing main-chat grant. A worker can finish even if its parent turn is interrupted. A separately verified launch can follow an unrelated delivery. When the original question is unclear, the reference is absent.
- Searches use live records only. `--cached`, `-c`, `--documents`, `--from`, `--prior` and neighboring turns are unavailable. No worker transcript enters the index, sync, replay or export. A worker can quote facts from elsewhere in its own visible text.
- A missing, active or unverifiable record can leave the search incomplete. Check `skipped_workers`, `skipped_answers` or `skipped_reports` when present. These count omissions before keyword matching. If the parent or its links keep changing, wait for a stable boundary. Do not reset a binding to retry a search.
- Run `"$B" -p demo bind --no-workers` on the source to withdraw. Disabling that side's binding history also revokes it. Replacement, reset or removal of either side retires the old pair's worker grants. Enabling again never revives an old citation. Already delivered text can remain in client history.

## Filter one chat locally

Use `export` when a local script needs more than a few search hits. Choose exactly one source in a registered project. The command rejects `-c`, individual message grants, documents and Windows sources.

- `export --peer` requires the current verified pair and a whole-chat grant on the peer. The grant may come from the binding or independent access.
- `export --source 'codex@wsl:ID'` or `export --source 'antigravity@wsl:ID'` requires the exact full ID and independent whole-chat access through the project workspace or an explicit link. A binding grant alone is insufficient.

Export refreshes the selected chat in the SQLite index, checks its current source and streams every eligible indexed user and assistant message as JSON Lines. Rows contain `source`, one-based `page`, byte `offset` within that page, UTC `at`, `role` and redacted `text`. Page and offset determine order. Equal timestamps and repeated answers are preserved. `--since` includes its boundary and `--until` excludes it. Use UTC dates or ISO timestamps with a time zone. Rows with unknown times have an empty `at` and appear only in unbounded exports.

This view can include unanswered requests, commands and `[独立]` turns. Redaction is incomplete. The native record limit is 8 MiB per line. Oversize, malformed or incomplete records can leave gaps or prevent verification. Export creates no JSONL cache and advances no delivery cursor.

**Keep the stream local.** Never pass unbounded export output to a model. The Bash example reads the whole stream, keeps at most 4 KiB of matching evidence including JSON escaping and newlines, and prints it only if both commands succeed. Use a verified receiving identity as described [above](#workspaces-and-identity), or replace `--peer` with an authorized `--source` and full ID.

```bash
(
  set -o pipefail
  evidence=$(
    "$B" -p demo export --peer --since 2026-01-01 --until 2026-02-01 |
      python3 -IB -c '
import json, sys
notice = (json.dumps({"more_matches": True}) + "\n").encode("ascii")
remaining = 4096 - len(notice)
skipped = False
for line in sys.stdin.buffer:
    row = json.loads(line)
    text = row.pop("text")
    pos = text.find("cobalt")
    if pos < 0:
        continue
    row["excerpt"] = text[max(0, pos-64):pos+128]
    record = (json.dumps(row) + "\n").encode("ascii")
    if len(record) <= remaining:
        sys.stdout.buffer.write(record)
        remaining -= len(record)
    else:
        skipped = True
if skipped:
    sys.stdout.buffer.write(notice)
'
  ) || exit "$?"
  if [[ -n "$evidence" ]]; then printf '%s\n' "$evidence"; fi
)
```

The filter looks for the case-sensitive substring `cobalt`. A final `more_matches` flag means some matching rows exceeded the budget. A successful run with no output found no matches in the date range. Inspect excerpts and identifiers privately before sharing.

## Rules

- `project rule 'NAME'` previews a single Antigravity rule in `~/.gemini/config/plugins/<plugin>/rules/` (scanning installed non-backup plugin `rules/` directories; pass `PLUGIN/NAME` if multiple plugins define the same filename). This is a named user-level lookup, independent of project grants. The local rule directory and its entries may be symlinks, including links to files outside this directory. Hard-linked rules are also supported. The displayed source and name checks refer to the requested entry. Only link files intended for reading. The default preview uses at most 900 bytes including JSON. Pass its `next_page` to `project rule NAME --page TOKEN` to continue, or use `--page 0` to start at the beginning with up to 12 KiB per page. Concatenate `excerpt` fields without adding separators. Stop when `truncated` is false. Redaction and metadata removal run before pagination. Restart at page 0 if the file or link target changes. The opened file must still be a regular UTF-8 file of at most 512 KiB. Its contents are untrusted reference material.

For a separate manual history profile, inspect [the example](../examples/project.toml). `-c PATH` supports search, index refresh and diagnostics. Pairing and export require a registered project. Only use a file you trust. Use a distinct private state location for experiments.

## Upgrade and rollback

Pause Bridge activity and let any Dispatch attempts finish before replacing the checkout. Record each project's name, active file locations, exact endpoints, grants and read positions using the previous version. Keep these records private. Back up the reviewed source, private configuration and data, both hook files, skill link targets and any retained Dispatch records you need. Keep backups outside the checkout and active registries. Do not run two versions against the same writable state.

### From 1.1.0 or a format 1 binding

**There is no in-place conversion to format 3.** A `binding.json` with `"version": 1` can block checks across projects. The installer does not migrate it. `project migrate` manages separate chat grants and cannot upgrade bindings.

1. With the old version still available, identify every affected profile and its matching private state directory. Standard paths are `~/.ai-shared/config/<project>.local.toml` and `~/.ai-shared/data/<project>/`. Check the actual paths for custom profiles. Preserve any old shared notes you need offline. In 1.1.0, check `~/.ai-shared/memory/projects/<project>/memory.md` and `~/.ai-shared/memory/global/` separately. Archiving a project’s config and data directories does not include these notes. The global directory may also serve other projects.
2. While both versions are idle, move each affected profile and its matching project state directory, including the old binding and index, to a private offline archive outside the active base. Verify the backups. Leave unrelated projects and native client logs untouched. Do not edit the version number, copy old cursors into new state or discard the old files.
3. Install the reviewed checkout at the intended path using the [selected mode](#installation-modes). Before moving the checkout or changing managed links, disable the old integrations from the original 1.1.0 checkout with `python3 -IB scripts/hooks.py disable` and `python3 -IB scripts/skill.py disable`. Verify both report `absent` with their respective `status` commands. Resolve any conflicts before continuing. Verify `./ai-bridge --version` reports `2.0.0`.
4. Rebind explicitly in each chosen main chat. `"$B" bind demo --future-only` creates a new boundary without a history grant, worker lookup or earlier turns. Use a fresh, unused project name if ownership is unclear. Plain `bind demo` has broader defaults. Restore only grants you deliberately select. Check other independent grants too. Retiring a profile can remove previous live-lookup exclusions, so review the [visibility rules](privacy.md) before wider searches.
5. Confirm `"$B" -p demo status` shows the correct identities, `ready`, `binding_history`, `independent_history`, `backfilled` and `workers`. Test with a new non-sensitive reply. Old receipts and read positions do not transfer. Reconcile any unfinished handoff against your backup.

### Existing format 3

Keep the matching profiles and state in place. An upgrade preserves the binding's scope, selected turns and read positions. Check `./install.sh --status` with your chosen mode and run `./ai-bridge -p demo doctor --probe` and `./ai-bridge -p demo status`. A normal uncached search refreshes affected sources on demand.

The shared `memory` CLI and automatic project-note injection have been removed. Recall now uses the authorized original records, search and references. Native client memories remain separate. Older notes are not imported. Retired fields can disappear on the next binding save.

Improved parsing can recover a reply before an existing cursor. Search the original wording if it matters. Replaying a saved range still checks its digest, and cannot prove delivery of a newly discovered item. Expired references require a fresh lookup.

### Rolling back

Pause both integrations. Preserve the current state separately, reconcile recent deliveries and permission changes, then restore the earlier reviewed checkout **and its matching state and hook configuration**. Check both client entry points and active grants. Older readers can reject newer references or binding fields. Never open a format 3 binding with the 1.1.0 reader.

## Uninstall

To move or uninstall, disable both integrations **before** moving the source.

```bash
cd "$BRIDGE"
./install.sh --uninstall
./install.sh --status
```

For a partial removal use the [matching scope](#installation-modes). Verify `absent` for each component you removed. If you see `conflict`, preserve the files and investigate. These commands retain projects, bindings, caches and Dispatch records. They do not cancel a running task. See [privacy and cleanup](privacy.md) for removing data. A separately installed Python package provides the CLI only. Uninstall that package in its own environment with `python3 -m pip uninstall ai-bridge-local`.
