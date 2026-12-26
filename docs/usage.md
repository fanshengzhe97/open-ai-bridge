# Using two chats on one project

[简体中文](usage.zh-CN.md) · [Setup](../README.md) · [Commands](configuration.md) · [Privacy](privacy.md)

**Pair each main chat once. Send `#tb` only in the chat that needs the other side’s work.** These examples assume two desktop main chats in the same local account with both skill entries and prompt hooks enabled. Ask each assistant to run CLI commands inside its own chat.

## Start a handoff

The [first handoff](../README.md#try-your-first-handoff) uses `--future-only` in two new chats. The example below assumes you want **full visible history** for search, review and export, as well as targeted worker lookup at every verified depth. Use `--no-workers` to opt out of the latter. If you only need a new Codex worker, see [Dispatch](dispatch.md).

1. In Antigravity, ask “Use AI Bridge to bind this chat to demo.”
2. Repeat in Codex. Either side can go first. The first successful bind registers a missing project without granting a directory tree. The second joins it. Check `ready` in `status`. Two existing main chats can pair.
3. To have Codex take over, send `#tb Check the proposed fix against the code.` in Codex. Antigravity need not send a matching prompt. When you switch back, send `#tb` in Antigravity if it needs the update.
4. For independent reviews, ask each side for its own assessment before syncing. Use a clean chat for a blind review. Stopping sync cannot remove material already in context.

Start the message with `#tb`, alone or followed by whitespace, a comma or a colon. Bracketed forms include `[同步]`, `【同步】`, `[接续]` and `【接续】`. Bare words and mid-message examples do not trigger previews.

**Without a hook**, keep the prefix, task and CLI request in one message in the receiving chat. For example, send `#tb Check the proposed fix against the code. If there is no preview, run "$HOME/.ai-shared/ai-bridge/ai-bridge" -p demo resume once.` Even an `empty` preview counts. A separate plain request to run `resume` can return `read_only`, leaving the same work for the next sync.

If `resume` supplies a marker in `confirmation`, the assistant should end a successful sync reply with a blank line followed by the exact marker. Skip it for a read-only review or a failed sync. The next sync checks the reply.

## What if both sides sync at once?

Both can send `【同步】`. The bridge takes turns updating the pair, with separate progress for each recipient. An interrupted delivery on one side can be retried there. Each read sees the log at that moment. If the other chat is still working, sync again after it finishes. The bridge does not coordinate file edits. Pick one writer when both chats work on the same files.

When you send `#tb` alone, Bridge skips recognized short acknowledgments such as “No changes received yet.” in reverse sync and turn reviews. Substantive replies and unrecognized wording can appear under `[同步]`. A task sent with the prefix and its answer can also appear on the other side.

## Why bind and then sync?

Binding selects which records can be delivered. Sync brings their text into the receiving chat. Suppose Antigravity has 12 eligible exchanges and completes two more after binding. The default selection covers 8–12. The first Codex sync can receive those five together with 13 and 14, budget permitting. Ordinary prompts do not pull anything.

| Case | Effect |
| --- | --- |
| Ordinary first bind | Each end selects up to five eligible completed exchanges. The active binding request, incomplete work, recognized sync acknowledgments, review commands without a task and independent turns do not count. |
| `backfilled: 0` | No earlier exchanges were selected. Check eligibility and the endpoint’s `backfilled` and `binding_history` values in `status`. |
| Initial `--backfill 0` | Skip the selection and retain any whole-chat search grant. Explicit values range from 0 to 20. |
| Initial `--future-only` | The binding grants only subsequent work from that end. Independent grants still apply. Set it on each side that needs this restriction. |
| Repeat `bind demo` | Preserve the boundary, selected turns, progress and skipped ranges. Adding `--backfill` alone does not reselect history. Use a recent review for a temporary look back. |
| Another chat on the same side | Each project has one main chat per client. Replacing it requires `--replace`. The new recipient may see the peer’s existing range. |
| Reestablish the boundary | Use `--restart` only when intended. It defaults to zero backfill. Restarting, replacing or unbinding clears both directions’ positions and reminders. Previously sent copies remain. |

A chat-only binding can follow a selected project folder into subdirectories and verified worktrees of the same Git repository. This does not enroll other chats. A home or missing workspace grants no directory tree. See [workspace registration](configuration.md).

## Choose the operation in the receiving chat

| Goal | Prompt | CLI | Effect |
| --- | --- | --- | --- |
| Take over | `#tb Verify the tests` | `resume` | Advance this direction on confirmation |
| Check the last confirmed sync | `#tb 重读` | `recover last` | Review a nonempty delivery while preserving new work |
| Continue clipped text or fill skipped exchanges | `#tb 补读` | `resume --fill` | Shrinks the pending ranges. New work stays unread. |
| Check every recorded gap | `#tb 补读全部` | `resume --fill --all` | A small preview clears covered gaps. Large reads preserve them. New work stays unread. |
| Check recent peer work | `#tb 最近5轮，review the decision` | `recover peer --turns 5` | Review 1–20 turns without advancing. Page further with `--offset` |
| Review this side | Ask to review the last five exchanges here | `recover local --turns 5` | Read local exchanges only |
| Read pre-compaction originals | Ask for the original wording before local compaction | `recover local --before-compact` | Requires a Codex compaction record or a recognized, completed Antigravity resume marker |
| Find specific evidence | Ask to search the bound peer for “plan B” | `search --peer --or 'option two' -- 'plan B'` | Search authorized visible history without advancing |

After a stop, use `#tb` again. New work remains eligible until the next sync verifies the previous answer. A partial preview may omit some earlier work.

Free text gets the current increment. The assistant decides whether the question concerns recent conversation, earlier decisions or training rounds. It uses any sufficient evidence directly and omits the receipt when only reviewing history or holding progress. This depends on the assistant interpreting the request correctly. For an exact read-only range, use `#tb 最近5轮`. A comma can introduce a task, as in `#tb 最近五轮，compare the two decisions`.

## When a sync skips earlier work

Initial and catch-up syncs pack up to ten recent batches. The preview starts at 8 KiB including labels and references. It can grow to 12 and then 16 KiB for the latest question and final reply. Once those fit, up to 1.5 KiB of additional input can buy the whole increment within the 16 KiB ceiling. A long answer can still fill it alone. Multiple asynchronous answers to one request can span batches.

The assistant can check missing details using the preview references. A routine sync does not post a separate Codex banner or ask the assistant to report batch counts. If missing evidence still affects the conclusion, the assistant should explain what remains uncertain. Ask for the delivered range if needed. The CLI also includes `coverage` on partial increments.

With 25 new short exchanges and no previous omissions, the following sequence illustrates the two independent operations.

| Request | Returned | Still skipped |
| --- | --- | --- |
| `#tb` | 16–25 | 1–15 |
| `#tb 补读` | 6–15 | 1–5 |
| `#tb 补读` | 1–5 | None |
| `#tb` after 26 completes | 26 | None |

Even if 26 arrives while filling a gap, it waits for normal sync. For multiple omissions the preview tries to include a numbered directory with quotations from the latest 72 skipped batches. Identical answers may leave just the questions. Tight budgets may leave only a sample. Excerpts can miss a qualification or a later change. Subsequent syncs carry a short reminder. The preview prioritizes a complete latest exchange over a larger directory. Gaps stay separate. If `held` appears, send `#tb 补读` to free space and then retry the sync.

- To check a particular change, take the `earlier_ref` value as `REF`. Use `expand REF:8` to open the eighth skipped batch, or `expand --batch REF:8 REF:14` for the decision and a later correction. Use `expand REF:1+` for a directory starting at the first batch and follow `next_ref`. Numbers are local to that reference. Review leaves the gap intact.
- For entirely skipped batches see `omitted_earlier` and `earlier_ref`. Use `#tb 补读` for up to ten batches by default, or `#tb 补读5轮` (also `#tb 补读上次省略的五轮`) for at most five. Choose 1–20 with `resume --fill --turns N`. When only exchanges 3, 44 and 55 were skipped and all three fit, a single fill can return just those three.
- `#tb 补读全部` checks just the missing passages in this direction. If the preview is too small, the assistant can run `resume --fill --all=RANGE` with the range in the current preview. A read-only result preserves the reminder. For each `next_range`, substitute its value in the same command. On each read-only page of up to 12 KiB check the row count `parts` and matching `page_end`. Check consecutive page numbers and the final `complete: true`. A missing or clipped page means the read is partial. New work alone does not invalidate an unchanged set of individually verified gaps. When the gaps change, request a fresh range.
- For a clipped reply, `text` and `tail` each use about half its available UTF-8 bytes. The passages are separated by `omitted_middle_chars` characters. Read them separately. `#tb 补读` returns pages in order. Insert each `middle` passage before the saved ending. Omit the separate `middle_quote` from reconstruction because the fill includes those characters.
- A clipped question or an older prefix preview continues at the first unseen character. A `suffix` row continues the earlier exchange. Match the question hint and the one-based `part` number. For read-only checks, use `expand --batch REF` for a gap, `expand REF` to read from the beginning or `expand --tail REF` for the ending.
- To stop reminders explicitly ask the receiving assistant to run `resume --dismiss-gap`. This leaves originals and new work untouched.
- Read-only expansion, review and search leave reminders intact. An exact phrase takes priority over a match of all its keywords within one message. In a dispersed match, `also` separates additional passages. Search returns up to three hits per page and refreshes its index incrementally when possible. It can match older material unless you restrict dates. Version 1.4.3 recorded entirely skipped batches. Older omissions and clips without saved offsets can be checked with `#tb 重读`, `#tb 最近5轮` or the original references.

## Sync during work

A desktop may queue a request while its main chat waits for a worker. If one answer covers both the original task and an intervening request, check each claim against its source when you see the interleaving warning. When the log leads the desktop metadata, Bridge can recognize result slots from a confirmed tool dispatch. Unverified inputs, unsupported tools and gaps keep the old progress, so a later sync may repeat the material.

If the parent is waiting for a stage leader, keep using the usual command in the receiving chat. After `/compact`, send `【同步】` as a separate message. Putting it inside the compaction request does not ask Bridge to sync.

For example, after `/compact Keep plan A and check X` in Antigravity, the next sync to Codex pairs `[压缩时用户补充要求] Keep plan A and check X` with the visible reply once Bridge verifies the resumption. A later question within the same turn is labeled `[追加提问]`. Without a visible reply, the note cannot carry over to a separate task. Usual scope, redaction and size limits apply. The command and the client's internal summary stay out of sync.

**Peer compaction keeps the confirmed position.** As long as the original session and log positions can be verified, unread visible answers from before compaction remain available. The summary stays with the peer. If work is still in progress, sync again after the final answer arrives. If the log keeps changing during verification, Bridge keeps the previous position.

Suppose Antigravity received Codex replies A and B, then dispatched a worker. Another sync during that wait can show just reply C or a waiting notice if there is nothing new. Bridge verifies the original request, recorded preview, dispatch and active direct worker. The worker can itself be waiting on more work. A background task the parent started on this request can also keep the wait open if the client confirms unfinished work. The position stays tentative until a matching parent reply confirms it. A cancellation, unrelated question or missing evidence can make earlier replies appear again.

If a worker returns between a sync request with a task and the parent's final answer, Bridge checks the dispatch, the parent link and the receipt on the visible parent reply. A confirmed batch stays delivered. If the evidence is incomplete, the batch remains eligible for the next sync. Worker logs stay out of the preview.

- **The peer is busy.** Use `#tb`. A verified unfinished request can appear as `in_progress` with a recent visible Codex update. It excludes tool output, reasoning and worker logs. It leaves the final answer available for the next sync. `progress` marks a batch whose last response has signs of further work. `pending` means some work may still be unfinished. These flags can appear together. Their absence cannot prove that a task succeeded. A later `continuation` carries just the new replies with the original question when its owner can be verified.
- **The receiving chat is busy.** A new message can steer the task. An Antigravity queue or **Send now** can run the hook before the latest input is visible. A later invocation may deliver a missing sync, recent review or replay once if the parent, explicit input and intervening steps can be verified. Delayed callbacks cannot fill gaps. An answer, a shell command, a new input, an unattributed worker notification or an unknown event closes that window. Without a suitable later callback, the preview may still be missing. Check the evidence before changing settings or starting experiments.
- **Which steps allow a retry?** The bridge can cross file and directory reads, progress updates, repeated standalone waits, a verified worker listing, a matched direct worker return or a recognized context reminder. Input between parallel read operations and their results requires an exact match for the entire batch. The check starts with 64 KiB and can cover the final 48 steps within 1 MiB. Worker termination, a new prompt, unknown operations or incomplete tool results stop the retry. The original explicit request must still match when the preview is ready.
- **No preview for this request.** The skill asks the assistant to run the matching command once. Use `resume` for new work, `resume --fill --turns 5` for a fill or `recover peer --turns 5` for review. Do not repeat an existing preview, including an empty or error result. This fallback depends on the assistant following the skill.
- **Interrupted work.** A missing final response or expected receipt keeps the previous increment eligible. Use `#tb` again. `interleaved` flags sync input during work or a background command returning during another question. Check the task and final reply together.
- **Phone.** An Android Remote submission to a WSL project triggered the Codex prompt hook in a local smoke test. The host must receive the event and have access to both logs. A phone message sent elsewhere does not connect separate hosts.

For example, a preview with seven batches, two complete, one excerpted and four skipped, delivered parts of three batches. It cannot establish that the assistant later read every missing line. Read-only expansion leaves a neutral history notice. Fill only relevant gaps. `partial_parts` lists one-based positions in the deduplicated batch where an excerpt still has a gap. Check for further `expand_ref`, `earlier_ref` and `next_ref` values inside the result.

When a parent reports completion, Bridge looks for a matching launch, direct parent and native return. The parent's visible conclusion can follow the original question even after another question. A cancelled, excluded or out-of-range task cannot become a public answer through a notification. Missing evidence can leave a result unavailable. Check the original parent chat before acting on a critical result.

If several workers return across other questions, each visible stage keeps the original question and its progress label. When the parent has reported one result and cancels only a single wait, previously dispatched siblings can still report through their verified parent. Cancelling the parent, cancelling a batch of tools, or an ambiguous cancellation closes all return paths for that request.

A missing preview and a preview saying `empty` require different actions. The skill calls for exactly one matching read only in the first case. This depends on the assistant receiving the request and following the skill. There is no second hook policing its tools. If delivery is uncertain, inspect `#tb 重读` before asking for another increment.

If you see `子任务归属待核实`, a worker launch and return match a visible parent reply, but the client's direct parent record is still unverified. Earlier confirmed replies can arrive first. The next `#tb` checks again. If the record stays missing, incremental sync pauses before the affected reply. Use `#tb 最近5轮` to review later visible exchanges without advancing.

A recognized Antigravity restart notice keeps a pending question open. Only a notice confirming automatic worker recovery keeps existing child links active. A notice cannot by itself reopen a closed question or prove that work finished.

When a previous question was already complete, a later reply may have no verified owner. Under an active Antigravity history grant, the next sync can include `after_restart` with a count and up to three recent references. Use `expand REF` to check the text. Keep its attribution as unassigned. An `empty` status still means there are no new paired answers. Pure commands, private turns and unrelated external messages cannot supply these references.

Search pairs a late Antigravity parent reply with its original question. If the link is unclear, the hit appears without a guessed pairing. Default search excludes worker transcripts.

## Search scope

Ask for the fact you need. If a preview already answers the question, stop there. For a cross-client question without a named source, start with the paired peer, then check this project if necessary. Matching is literal. A miss can mean the discussion used different words.

| Scope | Example request |
| --- | --- |
| Paired peer | Find the original reason the peer rejected the third option. |
| Another registered project | Look for “rollback” in the demo project. |
| One unbound local main chat | Check this main chat for “rollback” and supply its full chat ID. |
| Uncertain location | Find “rollback” in all eligible local main chats on this host. |

The last three requests explicitly choose a wider scope. They leave pairings, receipts and the normal project index untouched. See [limits and excluded sources](configuration.md#explicit-wsl-lookup).

If an earlier delivery contained replies 1 and 3, replay still checks that delivery. When a reader update recovers reply 2, ask for its original wording by keyword. A new sync continues from the existing position. Missing records and withdrawn grants can prevent retrieval.

An authorized peer search can find a reply even if its original question is unclear. Explicit local lookups require a verified turn or continuation. An `after_compact` result resumes after compaction with the original question unconfirmed. A focus note describes only the user's instructions at compaction. An `after_child_error` result comes from the parent after a worker error. Check the outcome separately.

### Visibility of an independent turn

Start the request with `【独立】` or `[独立]`. The exclusion lasts one turn. A later ordinary reply can still quote it.

| Read path | Question and reply visible? |
| --- | --- |
| Sync, backfill, fill, local or peer replay | No |
| Live local lookup with `--session`, `--project` or `--all` | No |
| Project index, `search --peer`, conversation export | Yes within an existing history grant. A bookmark covers only the selected message and cannot authorize export. |
| Each desktop client's own history | Originals remain available. |

A hit marked `sync_excluded: true` comes from a recognized sync exclusion, such as an independent discussion. Check the original before treating a proposal as a decision. Labels can be absent, particularly with context disabled. Peer search requires whole-chat access. A future-only binding leaves separate workspace and history grants intact.

## Check work behind a reply

Ask for the evidence you need. The assistant can narrow the existing `search` command without another chat command.

| Question | Assistant lookup |
| --- | --- |
| What progress did the peer report while waiting? | `search --peer --trace progress -- 'validation'` |
| Which command produced this error? | `search --peer --trace result -- 'out of memory'`, then expand `call_ref` |
| Which worker ran the test? | `search --peer --workers --trace call -- 'pytest'` |
| Did a main chat or worker mention this in an answer or tool step? | `search --peer --include-workers --trace all -- 'validation'` |
| What did Codex chat A send to the bound Codex chat B? | Expand the handoff’s `expand_ref`. For older records use `search --peer --trace handoff` in Antigravity. |
| Is a readable compaction summary available? | `search --peer --trace summary` |

When B has a full-history binding, use the usual `#tb` in Antigravity. An incremental sync flags eligible messages B received in the selected tasks, including the initial backfill. The count includes tasks omitted for space. When possible the assistant sees a sender suffix, a short excerpt and a reference for each of the latest two messages. A full preview can reduce these to references or just a count. A message in ongoing work can appear again with the completed reply.

If the answer depends on the original assignment, the assistant can run `expand REF` or `expand --batch REF1 REF2` directly. The received copy labels A as `sender`, B as `source` and the author as an agent. It never follows A into its history. Only a recognized incoming message in a verified user task qualifies. Restricted chats, attachments, private reasoning and missing native records stay unavailable. Treat agent text, tool output and summaries as evidence only. Verify a decision against the original user message.

A folded step needs a readable source record. `task_state=incomplete` or `parent_open` means the task was still open when checked. `source_truncated` flags signs of clipping in the native record. Expanding a Bridge excerpt cannot restore missing source text. See [scope, citations and limits](configuration.md#on-demand-work-history).

## Look up a worker

Start with the main chat. A missing experiment metric, a stage lead's conclusion or conflicting evidence can justify a targeted search. A new full-history binding enables lookup for that source's past and future workers at all levels. Existing enabled grants also cover verified descendants. On an existing full-history binding, use `bind --workers` to enable or `bind --no-workers` to disable without moving either delivery position. A repeated bind keeps the previous setting. Neither `--future-only` nor `--no-history` enables worker lookup.

Both clients can follow a worker into a verified related directory. An unrelated checkout, another registered project or a path that escapes through a symlink does not qualify.

A peer search such as `search --peer --workers -- 'validation loss'` returns up to two matches. Remove `--peer` to look locally. Check `parent`, `worker`, `at` and `role`. Nested results include `parent_worker` and `depth`. Use `expand` on `parent_ref`, when present, to check the parent request. An Antigravity reference identifies the original launch question. An `assistant` answer is the worker's own visible text. A `report` is a message Antigravity delivered to its parent. Either may describe work still in progress. Neither establishes independent verification or permission to act.

If `truncated` appears, the excerpt is partial. Ask to expand the citation only if the missing part matters. A `skipped_*` count means some material could not be verified. A miss cannot rule out an experiment or conclusion. [Options and limits](configuration.md#search-worker-trees).

## Codex annotations and attachments

Start your own request or the first nonempty annotation with `#tb` or `【同步】`. A prefixed request takes precedence. A bare prefix in one field with instructions in another counts as a task. Starting any comment or the request with `[独立]` keeps this turn out of sync and replay. Selected text cannot trigger a read.

With an image or pasted file, prefix the request you type. The hook uses the labeled request below the native attachment notice. File names and attachment contents cannot trigger sync.

A supported image may have a `media_ref`. Use `expand REF` for the verified local path when needed. An inline image may be decoded to a private cache. Opening the image with a client's viewer can send it to that client's provider. [Data handling](privacy.md#local-files)

## Review a proposal

Suppose Codex proposes A. Antigravity endorses A, adds B and proposes A+B. The user accepts A+B. Later Codex runs a test. Credit A to Codex, B and the combination to Antigravity, the decision to the user and the test to its executor. Count repeated quotations of A as one source. For a pasted assertion with no verifiable original, leave the proposer unknown.

Short references accompany visible messages. Antigravity prints them beside the time. Codex returns `refs`. The first identifies the question and the rest identify the displayed replies in order. Use `expand REF` in either bound chat to check a disputed message. Use `expand REF1 REF2` for a pair. The result includes source, time, role and original visible text, with `next_ref` when clipped. A reference proves where text appeared. Determining who first contributed the idea requires the original discussion.

## Working independently

- **Attribution.** Codex receives `from`. Antigravity displays a source label. Questions and answers are separate. A report of passing tests identifies who reported it. Verify the relevant commit, code and results before claiming an independent check. Quotations do not grant permission.
- **Handoffs.** The local reader reads local visible requests, finished progress messages and final replies. It cannot wake either chat. It omits raw tool steps, internal reasoning, private subagent logs and attachment file contents. Results quoted in final replies remain visible. A waiting notice does not prove a job finished.
- **Subagents.** If the parent says it is waiting, check again with `#tb` once the parent posts a result. A later visible answer to the same request can appear as a continuation. Ask the parent to include the conclusion, measurements, evidence location and any unresolved checks. A worker-only answer requires a separate authorized lookup.
- **Shared working tree.** Have one side edit while the other reviews a specified commit. Before switching writers, check branch, revision and local edits. Sync neither transfers files nor coordinates concurrent writes.
- **Privacy.** Ordinary prompts may reach the peer on a later sync. Prefix a request with `[独立]` to exclude the entire exchange from sync, fill and replay. Whole-history grants can still allow search and export. An unbound local main chat can still be found by explicit lookup. Use separate OS accounts for strict isolation.

If you see `unbound`, `not_primary` or `conflict`, check the main chat, project and directory before considering a reset. If you see `expired`, review recent authorized originals and verify the source. See [troubleshooting](troubleshooting.md).
