# Changelog

## 2.0.0

First stable public release since 1.1.0. Python package version `2.0.0`.

- **Continue, Recall, Delegate.** Dedicated chat pairing with on-demand `#tb` handoff, verified `/compact` follow-up preservation, full-history & worker lookup, and optional isolated Codex Dispatch (`--no-dispatch` / `--dispatch-only` / full install).
- **Safety & scoping.** Least-privilege read-only Dispatch defaults, explicit `--writable-root` grants for external deliverables, persistent destructive-task confirmation across JSON/CLI follow-ups, working-directory-scoped Git summaries, and preserved `--future-only` pairing scopes.
- **Packaging & compatibility.** Experimental macOS support, reproducible `tar.gz` / `zip` / `whl` builds, ZIP executable-bit recovery guidance, explicit 1.1.0 upgrade/rollback paths, and bilingual illustrated documentation.

## 2.0.0-rc.3

Python package version `2.0.0rc3`.

- Keep the destructive-task check across JSON and CLI follow-ups. A forced resume covers one attempt. Limit Git summaries sent on follow-up to the selected working directory.
- Preserve the quick start’s future-only scope when supplying a chat ID manually. Show the second chat’s scope in pairing guidance and list explicit history sources before applying a first registration.
- Recognize additional short sync receipts. Explain how to confirm delivery without a hook and when substantive replies to a bare sync can return.
- Document ZIP extraction, older binding diagnostics and note locations, worker output truncation, timeouts and temporary directory permissions.

## 2.0.0-rc.2

Python package version `2.0.0rc2`.

- Preserve explicit Antigravity instructions attached to `/compact` and the matching visible reply when the source record can be verified. Distinguish a later question from that instruction and keep earlier recovery references usable. Internal summaries stay out of ordinary handoffs.
- Explain how model selection, effort and subagent permissions interact on new tasks, follow-ups and independent reviews.
- Use the same future-only example after installation and in the quick start. Show hook review instructions only for selected clients.
- Add a short illustrated walkthrough, a local data-flow diagram and contribution templates with private-data reminders.

## 2.0.0-rc.1

Candidate for the first public update since 1.1.0. Python package version `2.0.0rc1`.

- **Continue.** Pair dedicated chats, sync on demand with `#tb` and recover skipped ranges. Images are referenced on demand. No ordinary-prompt polling.
- **Recall.** Search visible history and verified worker replies. New full-history bindings grant broader access than 1.1.0. Read the [scope guide](docs/privacy.md) before pairing.
- **Delegate.** Antigravity can start isolated Codex tasks, steer, cancel, resume and check results. Model calls use the operator's account. Use `--no-dispatch` to omit the skill or `--dispatch-only` to install it alone.
- **Breaking upgrade.** Retire format 1 bindings offline and pair again explicitly. Shared memory commands were removed. Preserve previous state separately. See [upgrade and rollback](docs/configuration.md#upgrade-and-rollback).
- **Since 1.8.6.** Add macOS path and process support, installer isolation and rollback checks, opt-in compute constraints, explicit write grants for external outputs and model selection without a site-specific default.

## 1.8.6

- Simplify Dispatch deliverables to single-location `attempts/<id>/artifacts/` resolution (removing workspace fallback and multi-hop automatic historical carry-over), expose static read-only `prior_verified_deliverables` pointers with strict `<= 4 KiB` receipt capping (including `dict`/non-string errors and `clip_utf8` 1–2 B edges), and support `resume --deliverable`.
- Replace `git archive` blind-review snapshots with literal `git ls-tree -r -z` + `git cat-file --batch` (immune to globbing and `.gitattributes` `export-ignore`/`export-subst`), and block FIFO/socket non-regular files in worktree snapshots.
- Harden Dispatch process-tree cleanup against PID reuse (`_resolve_verified_pgid`, never falling back to `expected_start=None`, single idempotent `_teardown_server`, `attempt_tag` orphan cleanup when `server_pid=None`, preserved early-cancel cleanup reports, and `terminal_written`-gated `codex_home` cleanup), move Step 2 control-socket setup into the outer `try/finally`, reconcile dead foreign writable attempts before Step 1, reject resuming non-resumable completed attempts, preserve `cancel --reason`, and enforce `StdioRpcClient.close()` `_write_lock` + `_fail_all_pending`.
- Harden Bridge sync/media/bookmarks: track explicit `receipt_source` in `turns.group` so sealed public answers are never retroactively erased by foreign/private/unknown/restart errors; block `%00` after URL `unquote()` and enforce nearest-ancestor `foreign_roots` isolation in `media.py`; add metadata-only `:mwatch:` caching for unchanged invalid bookmark images (0 B reads on unrelated queries) and per-item refill-cap filtering that preserves valid sibling bookmarks with refreshed references.

## 1.8.5

- Enforce writable-root overlap detection across concurrent attempts, content-hash deliverable verification, unified turn segmentation for interleaved subagents, and lazy per-hit media verification (0 B reads on hot text-only searches).

## 1.8.4

- Fix Codex R5 audit findings across deliverable provenance, blind-review snapshot/thread pinning, multi-subagent turn attribution, and bookmark image revocation.

## 1.8.3

- Harden Dispatch sandbox/signal/isolation/resume paths, `op_id` conflict enforcement, and Bridge sync/media/rules boundaries.

## 1.8.1 – 1.8.2

- Address Codex R1 and R3 cross-review findings across Dispatch `cwd`/cancel/deliverable/recovery semantics, bare-sync substantive detection, and media content hashing.

## 1.8.0

- Add decoupled stdlib-only `ai_bridge.dispatch` package and standalone `scripts/dispatch.py` CLI (`run`, `resume`, `steer`, `cancel`, `status`, `recover`, `gc`) driving per-task temporary `stdio://` Codex App Server instances with zero imports from Bridge sync/memory/hook paths.
- Implement per-task re-entrant `flock` idempotency (`rc=20`) & spec-conflict rejection (`rc=21`), immediate stdout `started` identity emission, short-path `AF_UNIX` control socket with bounded startup-window `steer` wait + `op_id` deduplication, strict `(thread_id, turn_id)` attribution, approval/interactive-request immediate `blocked` reporting, scoped process-tree termination (zombie/starttime-safe), `outputSchema` + `worker_verdict` separation, blind-review snapshot isolation (blocking symlink/traversal/`git archive` option injection), mandatory `lstat()` `auth.json` scrubbing on every exit/reconciliation, Linux `(pid, pid_starttime)` crash reconciliation with orphan `server_pid` cleanup, `SIGKILL`-safe `thread/resume` with per-attempt `spec.json` & artifact carry-over, and 72h `codex_home` GC.
- Harden 1.7.3 media/index/bare-sync paths: clear `media_meta` on `sync --rebuild`, enforce `O_NOFOLLOW` + `fstat` + streaming read cap in `media.py`, and preserve `bare_sync_substantive` across answer slicing and `replace()`.

## 1.7.3

- Sync, recover, and search substantive replies to standalone bare sync commands (`【同步】`/`#tb` with `>=160` UTF-8 bytes or `>=3` non-empty lines & `>=80` bytes) under a clean `[同步]` request label while keeping short acks, `【独立】`, `【记住】`, `/compact`, pure lookbacks (`最近N轮`/`重读`/`补读`), and wait-interleaving bare syncs excluded.
- Add on-demand image attachment references (`media_ref`: `bm...` for bound sync/recover and `xm...` for indexed search) supporting Antigravity `USER_INPUT.media` (and legacy `images`), Codex `input_image`/`local_image`, image-only user prompts, zero-copy local file resolution, and `0600` magic-byte-verified lazy decoding cache (`media_cache/`, 72h/200 MiB GC) via `ai-bridge expand <media_ref>`.

## 1.7.2

- Make Hook automatic memory, review, and post-compaction injection (`_inspect_watch` on ordinary prompts and `codex-compact` `SessionStart`) opt-in via `AI_BRIDGE_MEMORY_PUSH=1` (default off). When both `AI_BRIDGE_MEMORY_PUSH` and `AI_BRIDGE_AUTO_CURATE` are unset, ordinary prompts and compaction hooks return `{}` immediately with zero file opens under `$HOME` and no `ai_bridge` import, while explicit sync (`#tb`/`【同步】`), `[记住]`, `recover`, and manual `project memory` CLI remain intact.

## 1.7.1

- Make Hook background auto-curation opt-in (`AI_BRIDGE_AUTO_CURATE=1`, default off) so ordinary prompts never spawn background curation or rewrite `memory.md` unless explicitly enabled, while keeping manual `project memory --curate` / `--review` / `--rollback` and one-shot `memory.md` / post-compaction Hook delivery intact.
- Add a bounded flush-race retry (up to 6 × 50 ms) in `scripts/handoff.py` for fresh Antigravity `PreInvocation` (`invocationNum=0`) hooks so explicit sync/remember commands still resolve cleanly when the client flushes `USER_INPUT` slightly after firing the hook.

## 1.7.0

- Deliver unseen or post-compaction shared project notes (`memory.md`, up to 2 KiB) automatically once on the next ordinary prompt via a pure-stdlib watch index (`memory-watch.json`), while keeping ordinary prompts free of peer chat turns and zero-overhead when unchanged.
- Add standalone cross-end shared-memory curation (`project memory --pending`, `--apply-patch`, `--curate`, `--snapshots`, `--rollback`) with five deterministic guardrails (CAS versioning, live citation verification, single-client leak detection, 2 KiB budget + `memory.archive.md` archival, and `--confirm-decided` gating) plus pluggable headless runners (`agy-cli` default, `codex-exec`, `command`).
- Add non-blocking Hook background auto-curation (`--curate --background`) using a lock-free 3-phase LLM execution path, per-project `flock` exclusion, raw-log growth + cooldown gating, and a persistent pending review inbox (`memory_pending.json`, managed via `--review`, `--approve`, `--dismiss`) so `decided` patches and client-exclusive suggestions never evaporate.

## 1.6.13

- Flag verified incoming Codex handoffs on explicit incremental sync, including eligible pinned turns and work in progress. Reuse the receiving chat's existing access checks, delivery position and live expansion references.
- Preserve the existing question, answer, receipt and memory budgets. Attach up to two short source excerpts when space permits. Keep a count when even the latest citation cannot fit.
- Read Codex paginated rollout files compressed to `.jsonl.zst` transparently in memory using Python 3.14 `compression.zstd` or system `libzstd.so.1`, preserving existing bindings and sync cursors.

## 1.6.12

- Add opt-in, live search for recorded progress, tool calls and text results. Query a main chat, authorized workers, or both. Recheck citations against the source and link each result to its invocation.
- Allow a separate lookup of incoming Codex handoffs and readable compaction summaries in a fully bound chat. Keep them out of ordinary search, sync and exports.
- Recheck worker attribution after a concurrent parent append. Reject unstable results. Distinguish a provably interrupted native turn from a lost answer in private replay tests.

## 1.6.11

- Remove the Codex batch-count banner and the detailed Antigravity preview heading. Keep the model's lookup references and the CLI `coverage` field.
- Drop mandatory opening summaries of delivered batches. The assistant should explain missing evidence when it still affects the answer or the user asks about coverage.

## 1.6.10

- After preserving the latest question and final reply, deliver the entire current increment if the next tier can complete it within 1,536 extra UTF-8 bytes. Keep the 16 KiB ceiling and reuse the same local read.
- Identify which batches were omitted, excerpted or sent in full on partial deliveries. Antigravity gets a preview header, Codex a hook notice, and the CLI a `coverage` field.
- Check stage coverage, formatted byte costs, and the exact one-byte boundaries in delivery tests and the optional local replay.

## 1.6.9

- Keep a matching Antigravity receipt when a verified child later returns to the same parent, including when an intervening sync finished during the wait. Handle a one-step metadata delay only when the next request accounts for that exact step. Ambiguous, failed and interrupted deliveries remain eligible for retry.
- Start incremental previews at 8 KiB. Try 12 and 16 KiB only when the latest question and final answer would be clipped. Preserve references, correction hints and an explicit stopping point when the full directory cannot fit.
- Raise the Codex prompt handler’s additional context limit on explicit installation. Recheck trust in the WSL client when upgrading. The separate compact handler keeps its existing limit.
- Specify that the first task sync also needs a receipt. An unanswered preview or a missing receipt leaves that batch available for retry.
- Mark excluded or unverifiable parent turns on worker search hits and report pages at every depth. Expand a selected report up to 12 KiB at a time. Ordinary sync still reads only the main chat.
- Keep rule previews short and provide checked continuation pages for named rules, including linked files. Recheck the target and the full screened content on each page.

## 1.6.8

- Extend enabled worker lookup to verified descendants at every depth. Existing opt-outs stay off. Search and expansion recheck each parent and show the direct supervisor on deeper hits. Ordinary sync still reads the main chat only.
- Allow a full WSL history binding to cover an explicit read of that Codex chat's current native summary. No automatic import or write occurs. Independent grants and host boundaries remain separate.
- Follow a selected chat into its own subdirectories and related Git checkouts. Recheck workspace membership for cached results and references. A related directory does not enroll other chats.
- Preserve a complete latest question and final when adding an outline to a backlog, even if an intermediate answer was clipped. The 8 KiB limit is unchanged.

## 1.6.7

- Keep an explicit Antigravity sync eligible for confirmation while known parallel tool results are ahead of desktop metadata. Keep pending inputs and unknown tool events read-only. Retry a changing metadata snapshot within a fixed limit and discard stale copies before retrying.
- Detect unrecognized reply formats before a later answer advances the cursor. Use the same checks for live delivery and client diagnostics.
- Flag interleaved replies in Codex previews, count omitted stage reports as partial coverage, and point directly to numbered expansions when an earlier amendment needs verification.
- Label recognized sync exclusions in indexed search results and document how independent turns appear across sync, live lookup, the project index and export. Existing access settings stay in effect.

## 1.6.6

- Keep identical questions and answers from different messages searchable, including across native pages and tied timestamps. Count a parent request only once when several worker replies refer to it.
- Keep both directions' sync progress when changing history, worker or memory options for a bound chat. Check the local receipt before changing settings and keep unfinished replies eligible for later verification.
- Exercise option changes between replies and pulls in the randomized delivery checks. Cover repeated questions, late worker returns, paging and memory changes in the regression suite.

## 1.6.5

- Keep the latest question and final answer together when earlier stage reports would force a clip. Preserve the reports as citations with exact fill positions. Size range references and the shared memory header at their actual width.
- During a verified Antigravity worker or background task wait, show only new peer replies on another sync. Do not confirm a tentative range until the matching parent response arrives. Keep cancelled or uncertain work eligible for a retry.
- Use up to three attempts on a growing log, including Codex workspace checks and paged fills. Reuse the type of unchanged, large bookkeeping records within a request. Withhold delivery if the recipient still cannot be verified.
- Retry an out-of-space database snapshot once in a private temporary directory under the user's home. Discard the entire failed copy, including its WAL.
- Compare both desktop previews with the previous checkout in CI and run 10,000 deterministic workflows. Keep real-session replay local and opt-in.

## 1.6.4

- Allow read-only paging through large gaps beyond the former 256-batch and 256 KiB totals. Keep the 12 KiB page bound. Reopen pending page references after upgrading.
- Keep separate gaps exact above 128 ranges and preserve progress if the metadata budget fills up. Already merged ranges may still contain repeats.
- Keep page boundaries stable when an answer becomes provisional or interleaved. Preserve page references across unrelated syncs when the same signed ranges remain.
- Recognize the documented `#tb 补读上次省略的五轮` as a fill. New updates stay available for normal sync.
- Prefer a complete latest exchange over a longer directory within the existing 8 KiB preview.
- Test simultaneous two-way handoffs, interrupted delivery, long gaps and documented shortcuts.

## 1.6.3

- Report a log growing during both diagnostic reads as an incomplete check. Preserve errors for unverifiable bindings and positions.
- Label a verified request still in progress and the latest visible Codex update separately from completed replies. Keep the reply eligible for the next sync.
- Accept more verified Antigravity waits and direct child returns within a bounded log suffix. Keep the existing explicit sync shortcuts.
- Fit numbered source excerpts, including possible corrections, into the existing 8 KiB preview. Expand individual batches or page the earlier directory without moving progress.
- Find multiple keywords within a single message and prioritize exact phrases. Give more weight to matching openings and endings in the local index.
- Bound escaped batch output and page sizes. Check the last part and page counters before reporting complete coverage.
- Identify the quoted material in a shorter notice. Use a Markdown reference definition for a conditional receipt, which may still be visible in plain text.
- Add reproducible offline two-client workflows with an independent expected-message ledger and failure reduction.

## 1.6.2

- Keep a bare Codex sync pending if the user redirects the same turn. Show a fixed diagnostic when a binding origin or the last delivered position changes.
- Deduplicate escaped Codex shortcuts, annotated requests and repeated fills. Preserve explicitly paged reads.
- Verify a marked Antigravity parent reply across a direct worker return. A large tool result or a one-step delay for a single shell call can still allow a verified fallback.
- Recognize the user’s request next to an attachment, honor a private annotation anywhere in the submission and keep mixed requests conditional on confirmation.
- Keep new arrivals for the next request after empty or pending previews. Retry an unconfirmed restart notice. Check receipts across large messages, split final blocks and log rotation.
- Let the receiving assistant interpret free-form sync tasks. Keep exact read-only selectors and the 8 KiB preview limit.
- Stage desktop progress until a matching native response can be checked. Missing confirmations can lead to a repeat. After a stop, send `#tb` again.
- Share receipt checks with the fallback path, keep real reviews attributable and filter receipt markers from forwarded text. Allow one verified standalone Antigravity wait in the bounded late-callback window.

## 1.6.1

- Recognize conversational lookbacks and a separate instruction to leave progress unchanged. Requests about training rounds still sync new work.
- Let a verified late Antigravity callback deliver a recent review or replay. Check each result when a sync interrupts a parallel status or read operation.
- Keep dense short notes recoverable within the existing preview budget. Preserve blank paragraphs and make room for more omitted question samples when a note returns after compaction.

## 1.6.0

- Recover verified parent continuations after Antigravity compaction and child failures. Accept more safe waiting states for a delayed sync and one escaped Codex shortcut.
- Mark those continuations in peer search context and explicit WSL lookup. Keep the compaction command out of paired questions.
- Allow explicit WSL main-chat searches by session, project or all eligible chats. Preserve normal sync recipients, restricted scopes and direct worker permissions.
- Re-offer short project notes after verified compaction and share receipts across the Codex hook and explicit sync. Retire the standalone recovery chat prefix. The assistant can still use the recovery CLI.
- Reallocate unused batch space to longer excerpts. Report partial items and a final item count. Keep earlier delivery digests and check for unexpected client record shapes with `doctor --probe`.

## 1.5.2

- Detect a sync or review prefix in a Codex request or its first nonempty annotation. Ignore quoted selections and do not capture notes through an annotation.
- Allow on-demand searches of visible direct worker replies and reports by default on a new full-history binding. Use `--no-workers` to opt out. Restricted sources stay off. Upgrades and repeat binds preserve existing permissions.
- Check Codex worker directories against registered project roots, foreign roots and native task records. Sync and ordinary search continue to read main chats only.
- Split large read-only fills into pages of at most 24 KiB. Each page verifies the pending ranges again. The ordinary hook budget remains 8 KiB.

## 1.5.1

- Pair Codex follow-up messages with the original question and answer when their native turn identifiers agree. Mark omitted middle messages.
- Keep recent-turn questions such as `【同步】最近5轮说了什么？` read-only. Skip spurious note-change notices for empty projects and explain when a short note could not fit.
- Expose earlier answer references when one reviewed turn contains more than twelve replies.
- Support `#tb 补读全部` for explicitly requested gaps. Long reads use a range-checked CLI request and keep reminders intact. Ordinary previews stay within 8 KiB.
- Report unassigned replies after recognized Antigravity restarts separately from the previous completed question. Require the source chat's history permission to inspect these references.

## 1.5.0

- Keep a pending question across two known Antigravity service restart notices. Do not reopen a finished question or treat an external request as a restart. Earlier search caches refresh on demand.
- Restore question pairing in registered Windows Antigravity history. Keep short Chinese inline commands readable without merging neighboring code spans.
- Add opt-in search of verified direct workers. Enable on the source main chat with `bind --workers`. Use `search --peer --workers` from its partner or `search --workers` locally. Existing and new bindings default to off.
- Distinguish a worker's completed answer from a report received by the parent. Exclude inherited parent history, nested chats, tool records and private reasoning. Recheck each citation against the original records and current permission.
- Keep worker text out of sync, replay, project indexing and export. No new service, storage migration or hook installation is needed.

## 1.4.10

- Pair Antigravity search hits with the question that launched the work, even when another question or a sync receipt intervened. Omit the pairing if the evidence is incomplete.
- Keep the incremental position before a delayed parent reply when the launch and notification match but the direct parent record is still missing. The next explicit sync rechecks it.
- Recognize punctuation on read-only requests such as `【同步】最近5轮？` and `#tb 重读？`. A review leaves the incremental position and project note receipt unchanged.
- Keep existing bindings, index format, hook entries and permissions. No worker conversation is added to search.

## 1.4.9

- Preserve the original question and stage labels across interleaved worker returns. When the parent cancels only a single wait after reporting progress, separately verified siblings can still return. A parent cancellation closes all returns for that request.
- Allow a missed incremental preview to pass verified directory reads, progress updates, worker listing and a recognized context reminder. Recheck the request before delivery, including a delayed first callback. Commands, worker termination, unknown operations and new input stop the preview.
- Existing bindings, bookmarks and sync positions need no migration. No hook installation or new command is required.

## 1.4.8

- Fit more complete replies into the 8 KiB hook preview by keeping short paired inline code compact. Tags, code fences and unmatched backticks stay escaped.
- If a reply still needs clipping, show the start and ending separately and count omitted characters. The hook, fallback `resume` and recent review use the same selection rule.
- Fill only the missing middle with `#tb 补读` or `resume --fill`. A read-only `expand --batch REF` follows the same bounds across pages. Existing prefix references and recorded follow-up positions continue to work.

## 1.4.7

- Deliver finished Antigravity stage replies once even when tools or another question follow. Preserve the original question across a verified worker return after a successful retry. Skip empty wait records without discarding a later visible answer.
- Let an existing Antigravity pre-invocation hook deliver a missed incremental preview on a verified later call. No new hook, command, service or forced response is required.
- Fit more useful material in the existing 8 KiB preview. Keep exact suffix offsets, sample up to four skipped questions and replay the previous stage labels.
- Separate missing bookmark sources from an unavailable catalog or invalid content. Keep the references for revalidation and never return stale cached text.

## 1.4.6

- Match an Antigravity parent's later visible reply to its original question across a sync receipt or a different question. Require a verified direct child, matching launch receipt and native return notification. Keep private tasks, tool output and worker transcripts out of delivery.
- Include stable question and reply references in handoffs, fills and reviews. Either bound endpoint can check an original with `expand REF`. The skill keeps proposal, amendment, adoption and independent checks distinct.
- When an explicit request has no preview, the receiving assistant should run the corresponding command once, even during a wait. No new command, tool interceptor, listener or extra model call on a normal preview.
- Report recognized layout and author failures as `unverified` without advancing delivery. Refresh authorized history on demand under `visible-v7`. Existing grants and delivery positions stay in place.

## 1.4.5

- Distinguish consecutive Codex submissions in a single task from duplicate hook calls. Retain an Antigravity task across sync commands, including a matching background completion after a control receipt. Flag interleaved work.
- Ignore blank planner steps when selecting the latest completed reply. Preserve follow-up text after pasted request envelopes. The next authorized index refresh uses `visible-v6`.
- Accept `#tb 补读5轮` and `resume --fill --turns 5`. The default stays at ten batches. Describe partial coverage and label continued questions. Report partial batch expansions, including clips nested in older ranges. Read-only expansion leaves a short history notice without another call to fill.
- Document the busy Antigravity queue, the single matching CLI fallback and the scope of the Android Remote check. No additional hooks or background services.

## 1.4.4

- Use `#tb 补读` to continue clipped requests and replies as well as skipped batches. Preserve separate offsets for multiple visible answers from the parent chat. Never read a child transcript.
- Combine small disjoint gaps in one fill. Keep up to 128 source ranges per direction with a single fixed-size reminder. At capacity the oldest two ranges merge, so that portion can include previously delivered text.
- Recognize common forms such as `#tb 补读一下` and `#tb 重读下`. An ambiguous fill leaves the normal cursor alone.
- Report a changed backfill before the first sync. Check each new gap independently so a later failure in another turn cannot invalidate it.
- Existing bindings, receipts and 1.4.3 skipped ranges remain valid. Older previews have no saved character offsets. Use the original references or review recent turns to check them.

## 1.4.3

- Keep bounded reminders for fully skipped batches. Use `#tb 补读` or `resume --fill` for older work while preserving new arrivals and last-sync recovery. Use `resume --dismiss-gap` to dismiss outstanding reminders.
- Count actual Antigravity quotation overhead for multiline notes. Recognize a visible answer after an in-turn retry and skip focused compaction commands.
- Distinguish an unbound chat, a branch and a workspace conflict. Keep paginated Codex identities valid. Clarify repeated binding and read-only prompt intent.
- Preserve technical vocabulary and quoted tag examples. The next history refresh uses the `visible-v5` parser policy. Existing grants, selections and positions stay in place.

## 1.4.2

- Bind an explicitly named chat-only project in one step. Existing projects keep their grants. Similar names stop for correction.
- Send `#tb` at the start of a message or keep either bracket style. Task text about recent experiments no longer changes the handoff range.
- Display labeled quotations in Antigravity. Ignore standalone `/compact` for delivery. Read long prompts, retry a concurrent Codex append and verify a previously delivered range even after a later desktop error.
- Preserve inline markup examples, artifact comments and ordinary tokenizer terminology. Continue excluding tool steps, system injections and structured truncation. Keep generated attribution on disk and offer up to 2 KiB of note text within the existing 8 KiB preview.
- Show concise delivery failures and keep bounded local exception metadata. Follow verified subdirectories within a chat, page through search hits with `--offset`, and use either client's skill entry independently.
- Existing binding positions stay in place. The next history lookup refreshes the disposable cache under the `visible-v4` policy.

## 1.4.1

- Read Chinese counts and common review phrases without consuming unread work. A task can follow a recovery command after a comma.
- Use `[同步] 重读` or `recover last` after an interrupted response. Revalidate the last nonempty range in that direction. Later arrivals remain unread.
- Report pending work when Antigravity calls a tool after a delivered reply. The previous reply remains available until the next delivery.
- Use `search --peer --prior` to check an earlier decision without repeating matches from the initial selection or later work. Both hits and neighboring context respect the cutoff.
- Pair with `bind PROJECT` in each intended chat. The result explains the next step and whether history permissions cover `[独立]` turns. Diagnostics count affected sources when bookmarks cannot be verified.
- Existing bindings, index format and permissions remain in place. A prior delivery made before this upgrade has no saved range for `recover last`.

## 1.4.0

- A new history-enabled binding selects up to five eligible completed turns for the first explicit sync. Existing selections stay intact. Use `--backfill 0` to skip the selection or `--future-only` to decline both backfill and the binding history grant. The first handoff can include an aggregate count measured at binding.
- Expand several references in one read-only request. Use `expand --batch` for missing text and `expand --tail` to check the end of a message. Original single-reference and 1.3 reads remain available.
- Rank the main literal ahead of fallback terms and pair questions with answers by default for `search --peer`. Explicit `--around 0` keeps just the hits.
- Keep ordinary prompts independent, explicit previews at 8 KiB and the existing index and binding formats. No automatic summaries or new services. [Upgrade and rollback](docs/configuration.md#upgrade-and-rollback).

## 1.3.0

- Keep replies to recognized Antigravity system deliveries out of user exchanges, history exports, search and new bookmark candidates. Preserve existing point grants only after exact revalidation. Ordinary system updates still allow late answers.
- **Explicit sync.** Ordinary prompts no longer inspect the pair or pull updates. Use `[同步]` or `[接续]` for new work and `[同步] 最近5轮` for review without moving either cursor. The review prefix accepts a task.
- New bindings still enable eligible history search and short project notes. Backfill now defaults to zero. Use `--backfill N` on the source for an initial handoff. Removed automatic switches and divergence hints. [Back up before upgrading](docs/configuration.md#upgrade-and-rollback).
- Share real follow-up questions alongside control prompts. Keep private and memory-capture turns out of handoff and replay. Check for workspace changes on the receiving side.
- Stream filtered JSONL from the existing SQLite index with `export --peer` or `export --source ID`. History refresh rebuilds older indexes on demand to include long chat messages that fit the native record limit.

## 1.2.2

- **Binding format changed.** [Back up existing pairs before switching](docs/configuration.md#upgrade-and-rollback). All delivery modes now share one cursor per direction. Existing project profiles and notes remain usable.
- Receive project note changes without waiting for a peer answer. Deletion, clearing and delayed short notes have separate delivery checks.
- Previews label quoted work by client and fit within 8 KiB after escaping. Use `expand REF` with `earlier_ref` to review omitted batches or `expand_ref` for a message. The retained queue and `resume --backlog` were removed.
- `doctor --probe` separates busy, unavailable and inactive bookmarks. Cross-review guidance covers evidence, concurrency and attribution.

## 1.2.1

- **New binding defaults changed.** Eligible new endpoints grant project search of visible chat history while bound, select up to ten completed exchanges and enable automatic receipt and short project notes. Existing bindings keep their permissions. Review [the options](docs/configuration.md#bind-and-resume), including `--future-only`, before pairing a mixed chat.
- Automatic and explicit delivery on new default pairs share progress. A quiet ordinary prompt contributes no preview. `[独立]` skips a turn while preserving history grants.
- Recent work takes priority. Earlier unconsumed batches can be read with `resume --backlog`. A potential divergence is flagged for review.
- Recovery supports up to 20 turns and offsets. Peer-only history can match multiple literal alternatives with time bounds and neighboring turns.
- See [deployment and rollback](docs/configuration.md#upgrade-and-rollback), [privacy](docs/privacy.md) and the [desktop comparison](docs/performance.md#desktop-comparison). Upgraded binding state requires a compatible reader.

## 1.2.0

- Added an optional rootless space, a metadata inventory, and batch history grants with preview and revalidation.
- Added explicit one-to-three-turn backfill for an existing conversation. Only the selected exchanges and future work join the pair.
- Added local and peer recovery without consuming the handoff queue. A confirmed compaction boundary can restrict local recovery to earlier original messages.
- Added opt-in delivery of short project notes, verified single-line capture, and version-checked withdrawal. Native Codex memory remains read-only and requires a separate history grant.
- Reduced repeated Antigravity hook work and kept a deliverable reply when memory exceeds the wire limit. A separate Codex compaction hook is opt-in.
- See [upgrade and rollback](docs/configuration.md#upgrade-and-rollback) before switching versions. No shared rules or real project grants are installed by the package.

## 1.1.0

- Added optional, explicitly triggered previews for Codex and Antigravity. A preview carries one bounded turn and uses separate progress so normal handoffs remain available.
- Added hook installation, inspection and removal for one or both clients. The installer preserves unrelated entries and leaves trust decisions to the client.
- Added a quick-start integration test, Linux CI across four Python versions, bilingual setup guides and notes on privacy, performance and recovery.

**Upgrade.** Existing 1.0 users can keep their profiles, bindings, memory and skill links when updating in place. Hooks are opt-in. Follow the [upgrade steps](docs/configuration.md#upgrade-and-rollback) and review new commands before trusting them.

**Post-release verification.** Live previews worked in both directions in paired WSL desktop chats. A manually submitted Codex prompt returned the correct peer result without invoking a tool. The manual `resume` cursor stayed unchanged. See [the compatibility table](docs/architecture.md#compatibility).

## 1.0.0

- Introduced one active pair per project with explicit start boundaries, incremental handoff, replay and expansion.
- Kept scoped history, individual Antigravity bookmarks, document access and shared Markdown separate from active handoffs.
- Added read-only adapters for local desktop data, layout checks, diagnostics and optional skill links.
