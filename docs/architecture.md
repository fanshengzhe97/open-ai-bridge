# How a handoff works

[Quick start](../README.md) · [Configuration](configuration.md) · [Data boundaries](privacy.md)

An explicit handoff answers one question. What has my paired chat reported since the last pull? [Dispatch](dispatch.md) is a separate path for executing work. It has its own command, state and per-attempt App Server. Handoff and recall do not import the Dispatch runner.

```mermaid
flowchart LR
  CX["Codex logs and metadata"] -->|read only| A["Client adapters"]
  AG["Antigravity logs and metadata"] -->|read only| A
  A --> B["Verify chat, workspace and turn boundaries"]
  B --> C["Select visible text and mask common secrets"]
  C --> D["Return a bounded excerpt to the caller"]
  P["Local pair and read positions"] -->|verify prior reply on next pull| B
  D -->|stage positions| P
```

Run `resume` or send `[同步]` to the optional prompt hook in the receiving chat. Neither operation posts to the peer or calls its model. Both clients keep their own session state, account, tools and model configuration. Check the working tree before editing in parallel. The bridge does not compare concurrent changes.

## From request to delivery

The prompt hook checks the event and [command](../src/ai_bridge/commands.py) first. Ordinary messages return without opening the binding or peer logs. This also applies to 1.2.2 bindings that once enabled automatic receipt. Switching windows triggers no read.

1. **Choose the project.** Match the explicit project, existing chat binding or exact registered working directory. Conflicting ownership stops the operation. Never infer a chat from its modification time.
2. **Verify both ends.** The [current-session adapter](../src/ai_bridge/adapters/current.py) checks native metadata and log paths. A Codex recipient can also require a log check for workspace changes since binding. SQLite reads use a private [snapshot](../src/ai_bridge/adapters/snapshot.py) of the database and its write-ahead log, when present. If a copy changes mid-read, the bridge retries or stops.
3. **Read eligible turns.** [Turn parsing](../src/ai_bridge/turns.py) uses Codex page boundaries and completed final answers, or explicit Antigravity questions and completed model responses without tool calls. A finished desktop reply remains eligible even if a tool runs afterward. A successful empty wait with only accounting fields contributes no reply. Multiple answers can belong to one question. A later answer may arrive as `continuation`. A recognized incoming Antigravity system delivery ends attribution until the next explicit user input. The index retains this boundary across incremental refreshes. See [source limits](privacy.md). No tool output, attachment file contents or internal reasoning is intentionally forwarded.
4. **Select a bounded batch.** [Pairing](../src/ai_bridge/binding.py) sets a separate starting point at each end. A new history-enabled endpoint selects up to five completed prior exchanges by default. During the same scan it records only aggregate eligible bytes and turns plus the selected pins. A restricted endpoint or restart starts without prior turns unless explicitly selected. An explicit `--backfill N` pins up to 20 eligible prior turns independently of history access. The bridge packs newest first and displays in source order. When space is tight, [excerpt selection](../src/ai_bridge/excerpts.py) can reserve room for numbered quotes from the omitted batches. It uses only visible text in the verified increment. Exact offsets still determine fills. A shortened message has an `expand_ref`. Skipped older batches have an `earlier_ref` tied to the active pair and original records.
5. **Confirm the prior response.** The [hook](../scripts/handoff.py) and `resume` share a lock and one position per direction. [Delivery](../src/ai_bridge/delivery.py) packs against a copy. After output succeeds, it saves one tentative range per recipient. The next explicit pull verifies the request digest, native position, both binding generations and previous confirmed cursor. It reuses native turn grouping to match the visible answer. Codex also needs the corresponding task completion. A task following the prefix requires the matching terminal receipt. For a bare sync the native completion suffices. A retry, tool result, worker notification or unrelated answer cannot acknowledge that task. Codex reuses the task boundary from the complete workspace check. Its separate receipt scan can finish at that task’s completion even after log rotation. A marker in a separate final block requires visible text from the same task. An empty or pending preview also blocks a second pull from that request. Multiple submissions to one active Codex turn can share a tentative prefix. Cancellation leaves the entire range eligible.
6. **Keep review independent.** The natural-language question belongs to the receiving assistant. The parser recognizes prefixes and a small set of exact selectors. For a history-only question the assistant leaves the receipt out. A missed or malformed marker can repeat the increment. An assistant that misclassifies a task can still attach one incorrectly. The marker proves neither comprehension nor intent. Exact review selectors and `recover` preserve both cursors. CLI reads from an idle shell or an explicit `--as` actor commit after output.

The preview measures the actual width of the range address and reserves a fixed-width digest. If a complete question and its latest non-provisional reply fit together, a same-question stage can move to an earlier-answer reference. The gap stores offsets against the original ordered answers. A later fill can therefore reconstruct the stages without replaying the final.

On a retry the reader hashes every line again. For a small list of Codex bookkeeping types it can reuse two fixed type labels after matching the full SHA-256 digest of the filename and record bytes. This is limited to records of at least 4 KiB and up to 8,192 entries in the request-local header cache. Workspace changes, rollbacks, visible messages, task boundaries and unknown types are decoded afresh. This optimization creates no files.

An Antigravity parent can acknowledge a handoff before a child returns. A later unsigned answer keeps that receipt only on an intact, unambiguous parent turn with a matching dispatch and verified return. An intervening request, interruption or uncertain attribution makes the earlier delivery retryable. The later parent answer remains eligible in the reverse direction.

During an Antigravity wait, a new explicit sync may temporarily start after an unconfirmed preview. This requires the native SDK record with the matching marker, an uninterrupted chain of sync requests, and work still open on that request. A verified direct child may be running or idle with `not_fully_idle=1`. A native background task also qualifies if its launch matches the parent session and step, it has no completion notice and the parent still reports unfinished work. A busy flag alone never qualifies. A killed, fully idle or unrecognized child cannot justify skipping the previous batch. The temporary cursor and note stay on a copy. Newer material can replace the tentative offer while retaining the original request fingerprint. Only a matching completion can commit it. Inputs that interrupt the chain leave the original confirmed position in force.

Grouping keeps raw message positions for binding and reference checks. Recovery-only turns and recognized short acknowledgments to a bare sync stay out of delivery. A substantive answer or unrecognized acknowledgment to `#tb` alone can be delivered under `[同步]`. A command followed by a real question in the same turn contributes only the real question and its answer. A task appended to the command itself keeps its original wording. A user input beginning with `[独立]` excludes the entire turn from delivery and turn reviews.

For an Antigravity worker, the reader matches a completed `invoke_subagent` receipt to a direct child in the native metadata, then checks the sender of the return notification. Only the parent's visible reply is deliverable. If another question intervenes, a new answer row preserves the original question while keeping completions in log order. A return without a matching launch cannot establish ownership. The reader can revisit the authorized delivery window when the launch predates the last question. This handoff path never opens the worker transcript. A reported provider error blocks returns until a successful visible retry in that same request. Cancellation retires the worker link. A background command that finishes during a different question cannot take ownership of the new question.

Two verified Antigravity service restart messages keep the pending user request intact. The notice that resumes interrupted workers retains confirmed dispatches. The notice that stops workers retires those dispatches. A restart cannot itself reopen a finished request. Other out-of-band requests still break attribution.

A new full-history source permits on-demand worker searches at every verified depth by default. Repeated binds preserve the setting. An opt-out, disabling history or changing the pair retires the applicable permission. Codex worker paths must match a verified native task and stay within the project's working directory rules.

Explicit worker search checks the active binding, a per-source permission and native ownership before reading an eligible branch. Metadata is walked in parent-first order. Each log must establish the next edge. Codex requires a verified spawn edge, matching session header and a parent turn. For a copied prefix, the native start ordinal and the worker's own settings record must agree. A final reply must match its completion record. Antigravity checks parentage, launch receipts, senders and the published step boundary. A verified nested launch can stand on its own after an unrelated delivery, without a citation to an uncertain original question. An expansion reads only its ancestry and target logs. `report` comes only from a valid parent-side delivery. New permissions use a fresh random value, so old references cannot become valid again after revocation.

A large read-only gap check derives bounded pages from the verified range. The opaque cursor identifies both binding generations, direction and exact remaining spans. Pagination persists no text or additional cursor. It never marks the range delivered. The reader streams fragments to count pages, retaining the requested page only. It reserves both mutable activity labels when sizing a row so a later continuation cannot shift a page boundary.

On explicit sync only, `in_progress` may include the unfinished parent request and a visible Codex commentary update from that same turn. The update lasts for that preview. It cannot advance the answer position or enter the historical index.

A delivery stores the answer position and, if needed, up to 20 progress bits for replay. `progress` describes the last answer in a batch. It does not establish the live state of a worker. Review of an older range must reproduce the original digest even when it was issued by the previous parser. No upgrade rewinds either cursor.

Message references are generated from the pair generation, source grant, role, native positions and visible text digests. They carry no authority or message bodies. Resolvers check the live pair, select the applicable range and recompute the reference. Recent and pinned messages do not require a pre-binding history scan. No reference database or per-message acknowledgement is stored.

## Recovery and history

Each direction keeps the last delivery reference in its existing cursor. It records a digest of the source range and the displayed batch count. No new database or copy of the conversation is needed. `recover last` revalidates that range against the current binding. A newer turn never substitutes for a missing delivery.

The same cursor retains separate source ranges per direction and one rolling digest. The last batch of each range may contain a clipped question or replies. The bridge stores character offsets into their sanitized text, including a separate offset for each of up to eight answers. For split replies an optional parallel `stops` list gives each unseen range an exclusive character end. Zero runs to the end of the message. The original question keeps its prefix. Further fills advance through the gap in source order and stop before the displayed ending. A batch expansion authenticates both bounds on every page. No excerpt text enters the cursor. Each direction budgets 48 KiB for serialized gap metadata, leaving space for concurrent tentative receipts and the rest of the 256 KiB state file. If adding a gap would exceed this budget, the handoff returns a read-only preview with `held`. The prior cursor and all its gaps remain intact.

An explicit fill rechecks the pair and binding boundary, then verifies each pending range against its own source digest. An unrelated failure in another exchange cannot change that reference. Older position-only and merged ranges require the rolling digest through the delivery cursor. Normal sync extends this digest using only newly eligible answers. Small gaps share one preview. A stale range stays pending and the reader can return newer, already verified ranges with a warning. Each `earlier_ref` covers one contiguous range. New work and the last delivery reference remain untouched.

[Recovery](configuration.md#recover-context) reads visible originals without advancing delivery. `[同步] 最近5轮` requests up to five recent peer turns even when followed by a task. A verified binding history grant permits earlier peer exchanges. Otherwise only the current boundary and pinned turns apply. Local recovery can also use an independent grant.

The clients compact independently. A verified local boundary in either client can locate original turns before compaction. Use `recover local --before-compact` to request that range. Antigravity requires a completed resume marker. An arbitrary checkpoint cannot establish the cutoff. Automatic project-note injection has been retired.

A verified post-compaction continuation can be shown with an unresolved question. A failure notice can reopen a task only if the reader verifies both its child and an outstanding launch. A reply with no safe attribution can still be available through an independently authorized whole-chat index. Newly recognized replies do not move a cursor backwards or silently change the members of a saved batch.

[Explicit local lookup](../src/ai_bridge/lookup.py) enumerates eligible main chats on demand. Scope comes from the request. The assistant chooses when to ask for peer, project or wider evidence. The lookup only reads completed, attributable exchanges, revalidates citations on expansion and leaves the normal index and both cursors alone.

[Inventory and grant changes](../src/ai_bridge/links.py) run on request. A `--no-project` profile has no automatic workspace matches. Binding grants are evaluated at read time and leave independent permissions unchanged. Revocation changes the applicable cache policy. Search builds a disposable SQLite FTS5 index on demand. Cached hits and their neighbors still require current source checks. The hook itself never runs a history search.

[Export](configuration.md#filter-one-chat-locally) refreshes a single verified local chat in that same [index](../src/ai_bridge/index.py). It streams eligible visible messages in numeric page and byte-offset order, including messages that turn-based views omit. Time bounds filter individual messages. This path creates no JSONL cache and leaves both cursors untouched.

## Live evidence

During incremental sync, the Codex reader recognizes incoming desktop messages inside the existing scan of the receiving chat. It retains a digest of the cleaned copy and a bounded excerpt. Task identity, later user inputs and the current binding determine eligibility. The same lookup rules mint a revocable expansion reference. No code follows the sender ID into another transcript.

The receiving task owns delivery. An unconfirmed preview can repeat, and an open task can be shown again with its final answer. A confirmed closed turn leaves the incremental window. The bridge keeps no separate inbox, handoff watermark or message archive. Reviewing and filling old gaps leave these hints out.

An explicit work lookup runs the [trace reader](../src/ai_bridge/adapters/trace.py). The main reader attaches native positions to the same turn objects used for rewind and steering. The worker reader checks assignment boundaries at every depth. A Codex result requires a unique preceding call ID in the same task. Antigravity requires an ordered run of completed result steps in the matching slots. Changes to a referenced invocation invalidate the result citation.

Keyword candidates keep positions in memory. Selected rows are checked again and filtered before excerpting. A rollback, late exclusion or changed permission can invalidate a citation. Expanding a batch reuses the verified read for references from the same source and mode. Each page is checked against the version actually read, so an append before the reader reaches a live tail is included. A change to an already read page invalidates that result. The delivery cursor and SQLite search index never receive process records.

## Compatibility

WSL/Linux and macOS are supported targets. The [test suite](../tests/) includes isolated fixtures, simulated client events, [macOS compatibility tests](../tests/test_macos_compat.py) and a [simulated App Server](../tests/fake_codex_app_server.py). Passing fixture tests cannot establish native macOS desktop operation, a live authenticated Dispatch run or support for every client build. The [desktop comparison](performance.md#desktop-comparison) describes earlier versions. Verify delivery in your installed clients before relying on the hook.

| Path | Evidence and limits |
| --- | --- |
| WSL, Linux filesystem, Python 3.11–3.14 | Use a private Linux filesystem for the checkout, state and client records. Hook commands default to `/usr/bin/python3`. |
| macOS (experimental), Python 3.11+ | The installer discovers a compatible interpreter. Local identifiers keep `@wsl:`. The macOS process tracker lacks Linux subreaper support, so Dispatch can report `cleanup_unverified` even after visible children exit. No end-to-end macOS desktop test is claimed for this RC. |
| Codex desktop | Local main sessions with `.codex/state_5.sqlite` and local rollouts, including verified page chains. An unknown newer state database can stop reads. |
| Antigravity desktop | Local main chats with `conversation_summaries.db` and `brain/<id>/.system_generated/logs/transcript_full.jsonl`. Home and No Project chats need explicit binding or grants. |
| Codex prefetch | The prompt hook expects `UserPromptSubmit`. Desktop-tool delegations can skip this event. Use `resume` if the preview is missing. |
| Windows home mounted in WSL | Optional history input with `--windows-home`. A native Windows chat cannot serve as a live WSL binding. |
| Other systems or storage layouts | Native Windows execution and remote-only records are outside this release's coverage. |

Codex can compress older rollout pages as `.jsonl.zst` while the active page remains `.jsonl`. Bridge streams these pages in memory using Python 3.14's `compression.zstd` or a compatible `libzstd` on older interpreters (`libzstd.so.1` on Linux, a zstd dylib on macOS). On macOS, Homebrew's `zstd` supplies the library. A page keeps its original JSONL name for binding and record identifiers. The client's byte and line cutoffs apply to decompressed records. Index freshness checks use the on-disk file. Missing or ambiguous pages stop the active binding check. No rollout is rewritten or unpacked to disk.

These are client implementation details. Run `doctor` after upgrading a client and inspect `compatibility` before relying on a changed layout. See [troubleshooting](troubleshooting.md) for recovery.
