# Token and resource costs

[Quick start](../README.md) · [Handoff flow](architecture.md)

Handoff and recall read local files on demand, without a peer model call or a polling loop. A desktop client can still include a skill description, call a model with excerpts or retain them in later context. An extra tool call in a long chat can add much more work than its short output suggests.

The next explicit pull checks the previous preview against the receiving chat’s own log. That local check needs no extra model turn. A free-form sync with new material reserves space within the selected preview budget for a brief instruction and asks the assistant to append a short receipt. A missing receipt can cause a repeated preview. A request about older material can still require one targeted lookup.

When a search includes paired or neighboring messages, the bridge reads each matched Antigravity main log once per query to verify which question a late reply belongs to. Use `--around 0` to skip this check and return only hits. This check adds local work only on searches that request context.

When a Codex result has consecutive user messages, the bridge checks native turn IDs at their indexed positions in the requested window. A paired result includes at most two opposite-role excerpts. If there are more, the first and last are shown and `context_truncated` is set. Use `--around 1` to see more context, or `--around 0` to skip paired results and turn-ID checks.

## Dispatch costs

[Dispatch](dispatch.md) runs a separate Codex model session. Each `run` or `resume` that starts a turn can use account quota or incur charges. Network restrictions on tools do not disable the model connection. Additional workers, corrections, resumed history, tools and the receiving client's processing can all add cost. Installing the skill or checking local status starts no model task.

Read `model_info`, `root_usage`, `subagent_usage`, `total_usage` and `usage_incomplete` in the attempt's `result.json`. Usage reflects available records and can be partial. Do not add thread cumulative totals across attempts. Consult the provider's account records for actual charges. A short receipt limits returned text, without limiting work inside the task. Retained histories, blind snapshots, reports and archived evidence also use disk space.

## Optional worker searches

The per-source grant adds only a small local setting. Ordinary messages, sync and main-chat search never scan worker logs or add worker text to the prompt. Explicit `search --workers` scans the source parent's visible history for dispatches and question references and eligible worker logs at all depths on demand. Cost grows with the number and size of those files. No worker index or new background job is created. A worker expansion rechecks the target and its ancestors without scanning sibling logs.

The search output cap includes JSON and source information. One match permits at most 1 KiB and two permit 2 KiB combined. Explicit expansion returns up to 12 KiB of body per worker citation. Batch expansion shares that budget across citations. These limits apply to the tool output. A model tool round trip can cost more, especially in a long chat. Use precise terms and expand only when needed.

## Work lookup cost

An explicit Antigravity sync can flag incoming Codex handoffs. A sync without an eligible message adds no handoff text. For a match, the hook packs the original preview first. It can add up to 640 UTF-8 bytes within the 16 KiB ceiling, including the count, at most two 96-byte excerpts and live citations. Near the ceiling it drops excerpts first, then older citations, then the last citation. CLI `resume` returns the same two bounded entries as structured data. A direct `expand` can avoid the separate search round trip. Expansion still costs a tool call and input tokens.

`--trace` scans only on request, with no persistent process index. The main-chat excerpt allowance is about 900 bytes plus provenance and controls. A combined query adds a separate worker allowance. Prefer `--trace result` for a known error and `--trace call` for a command. Expand a result and its call together when both are necessary. Broad scopes, deep result pages and active logs cost more local reads. An unstable parent can trigger one additional ownership check. No lookup starts a model on the other client.

## Default pair

A clipped reply shares its budget between the opening, ending and an optional middle quotation. A numbered directory shares the selected preview budget. A short sample can identify the batch of a possible correction when the directory would crowd out the latest answer. This can leave fewer full replies, especially with long code samples. Directory selection runs locally without a model. An optional delegated review consumes separate context and output. Short paired inline code usually fits as written. Escaping, gap markers, attribution and framing count against the same hook limit. Filling a missing middle takes an explicit request.

Each new ordinary endpoint selects up to five prior turns for the first explicit handoff. Computing the aggregate count uses the existing local scan. Set `--backfill 0` for an empty starting selection. Existing pair selections are preserved.

| Operation | Local work | Added material |
| --- | --- | --- |
| Hooks off | No hook process | None |
| Ordinary prompt or `[独立]` | The hook process checks the event and exits without reading a binding or native logs. | No bridge text |
| `[同步]` without new answers | Validate the pair and check the saved position. | A short status or omission reminder |
| `[同步]` with new work | Prioritize the latest finished message in the authorized range. | 8 KiB including source, references and quoting. Try 12 and 16 KiB for the latest question and answer or to finish the increment within 1.5 KiB extra |
| `#tb 补读` or `resume --fill` | Recheck the authorized log and pending ranges and offsets on request. | An 8 KiB hook preview. No model call from the handoff reader. |
| `#tb 补读全部` | Verify all outstanding spans on explicit request, rechecking each page locally. | Small fills use the same preview. Read-only pages carry at most 12 KiB each. Counting fragments takes work proportional to the pending text on each page request. Additional tool calls can add model turns. Targeted search is cheaper when one fact matters. |
| `resume` or `expand EARLIER_REF` | Read the verified log without the search index. | Up to 12 KiB of original text per batch response. JSON fields and references add overhead. |
| `[同步] 最近5轮` or `recover peer` | Review authorized turns without advancing delivery. | Default five exchanges for `recover`, selectable up to 20. Hook previews allow 8 KiB. CLI recovery targets 24 KiB of original text. |
| `search` | Refresh the authorized index on demand, or revalidate a cached hit. | Up to three hits. A peer hit can add its question or up to two related answers at 256 bytes each. Use `--around 0` for hits only. Optional `--around` includes at most 16 neighboring messages per hit with 256-byte previews. |
| `search --session`, `--project` or `--all` | Inspect completed local exchanges in memory. Broad scans repeat local work on each request. | Up to three excerpts sharing 900 bytes plus metadata. Prefer a specific session or the paired index. |
| `project rule` | Read a named rule with redaction applied before paging. | 900 bytes including JSON for a preview, 12 KiB with `--page`. |
| `expand` | Revalidate the source and extract a window. | Default 3 KiB for a handoff message, 1,200 bytes for an indexed reference, 4 KiB for explicit local lookup or 12 KiB for a worker reply or report. |
| `expand --batch` | Verify references, reuse transcripts when possible and let shorter items release space to larger ones. | Up to eight inputs sharing 12 KiB of text within 16 KiB of serialized output. Check `partial_parts` and the final `emitted_parts`. |
| `export` | Refresh and verify one authorized local chat, then stream visible messages through a local pipe. | No total output cap. [Filter locally](configuration.md#filter-one-chat-locally) before returning evidence to a model. |

After the latest question and final answer fit, the hook can try one larger tier on the same events. It compares both formatted previews, including quoting and receipts. It grows only if the entire current increment fits, the additional input is at most 1,536 UTF-8 bytes and the result stays within 16 KiB. This second check cannot override the batch count or pull in gaps from previous deliveries. It adds no model calls. The extra cost in tokens varies with the text.

Caps on previews measure the injected text, including the warning and client-specific formatting, before any outer transport encoding. Client limits also apply. See [Codex hook output limits](https://developers.openai.com/codex/hooks/#large-hook-output). A successful write stages the desktop preview. On the next pull, a matching completed answer and any required receipt confirm the position. That check cannot prove every quotation was read. Use `recover last` for a confirmed range or `recover peer` for recent work.

An explicit read can require a Codex workspace check from the binding point, even with a short reply. Native SQLite snapshots cost temporary disk space proportional to the database and its WAL. An uncached lookup may need to refresh older indexed sources. A narrow date range reduces export output but can still require reading the full selected log. Native lines over 8 MiB cannot enter the index. The bridge keeps no extra JSONL cache.

Antigravity can invoke the hook again after a tool call. Ordinary input exits before reading the project registry, regardless of the invocation count. A later invocation carrying an explicit incremental command can incur a local identity and log-tail check. The request key prevents repeat delivery. This check does not start another model call. A missing preview may still require a tool call by the receiving assistant.

## Historical comparisons

The following measurements describe previous versions. They do not measure this release candidate or Dispatch. The project-note feature mentioned in older tests has since been removed.

In a five-run 1.4.0–1.4.1 comparison with about 1 MiB of synthetic history per endpoint, ordinary messages contributed no preview text. A sample incremental answer used about 109 returned text tokens in both versions. The first preview with older history added about 30 tokens to explain how to check earlier decisions. `recover last` checks the original range on demand. It can reread the bound log and has the same 8 KiB cap in a hook. The estimates cover only returned text under o200k_base.

In isolated 1.4.5 hook comparisons, a 25-turn burst and a 1,000-turn burst produced the same reminder overhead on the next identical one-turn delivery. The history notice added 77 UTF-8 bytes for Codex and 72 for Antigravity. These measurements exclude the optional first and last question excerpts on the original omission. They measure injected text. Actual token usage depends on the client and model.

## Cost of checking message origin

An isolated replay used identical log fixtures and delivery positions for both versions. Each short exchange contained a Chinese question, two sentences repeated twice and a final marker. All markers survived in both versions. The numbers below count only returned text with `o200k_base`. They exclude instructions, chat history, cached inputs, responses and any fallback tool call. Antigravity can use a different tokenizer.

| Receiving chat | Ordinary message | Empty sync | One short exchange | Three | Ten |
| --- | --- | --- | --- | --- | --- |
| Codex, 1.4.5 → 1.4.6 | 0 → 0 | 69 → 69 | 161 → 204 | 359 → 457 | 1,052 → 1,344 |
| Antigravity, 1.4.5 → 1.4.6 | 0 → 0 | 69 → 69 | 148 → 188 | 328 → 422 | 958 → 1,223 |

Reference values affect tokenization. A normal preview still needs no tool call. The 8 KiB cap includes the new references, so a near-limit preview may carry less original text. A missed preview during a worker wait may need a tool call and another model pass. The bridge never wakes the peer to summarize or verify a source.

## Desktop comparison

In one isolated 1.4.6 WSL pair, six Antigravity syncs outside a worker wait each received a preview, used no tools and produced one planner response. We also tried two syncs while the parent was waiting for a real child. One was queued and the other used **Send now**. Neither received a preview. The assistant ran `resume` once per request and returned the correct peer value both times. The log contained five and three planner responses respectively through the sync answer, including planning and tool use. These were different prompts in a growing chat. They cannot establish a billing multiplier or guarantee future delivery. Codex used desktop delegation and the CLI in this test.

Across ten alternating review replies, both sides retained the two initial proposal references. We opened all 44 distinct question and answer references from each endpoint and checked the source, role and visible text. These extra checks were part of the test only. In normal reviews, expand just the claims that need checking.

An isolated 1.4 WSL pair started with six completed exchanges on each side. The Antigravity endpoint selected five by default. The restricted Codex desktop thread used explicit `--backfill 5` without granting history search. One manual Codex submission received part of the first batch and the project note in one pass without a tool call. One subsequent `expand --batch` recovered the omitted range. An Antigravity parent posted a waiting notice while its child worked. A later sync delivered the parent's result as a continuation without repeating the notice. A parent's idle status alone cannot establish task completion.

An isolated 1.3.0 WSL pair completed three round trips with short test codes. Antigravity received the requested previews without a tool call. The desktop tool delegated three corresponding prompts to Codex, which used one `resume` call each. One manually submitted Codex prompt received a preview and returned the expected code without a tool call. The manual trial also exposed an unrelated reply in the preview. We replayed that input after [correcting attribution](privacy.md) and confirmed the unrelated reply was gone. This checks delivery paths on one installation. It does not estimate typical token savings.

The historical 1.2.1 comparison used two WSL desktop pairs. One group tested Antigravity receipt on ordinary prompts and the other used `[接续]`. Codex desktop delegations used `resume`. Version 1.3.0 removed receipt on ordinary prompts. The earlier comparison cannot establish costs or hook delivery for 1.3.0.

For a fresh comparison, measure an ordinary prompt, an empty sync, a short update and a truncated update with a follow-up lookup. Separate manual submissions from tool delegations. Record input, cached input, output, model responses, tool calls and elapsed time for each client. A byte budget does not predict a token bill.

## First handoff costs

One historical local comparison used two 512-turn synthetic histories with roughly 1 MiB of material each. It alternated 1.3 and 1.4 five times. Ordinary prompts returned no injected text. With the same five short turns selected, the first 1.4 preview added about 19 text tokens for the count. A five-answer, long Chinese fixture required six batch calls to reconstruct after the initial preview, versus 23 single-reference calls in 1.3. Checking the final correction took one tail read instead of eleven forward pages. These counts describe the particular fixture, using an o200k_base estimate for preview text only. Actual client context reuse, model accounting and wall times vary.

Use the receiving chat to resolve the immediate task. For a broad review, first narrow the authorized evidence with literal queries or a local filter. A separate summary can be useful on request. History length by itself never starts another model.

## Keep routine use light

- Use an existing preview before calling a tool. Prefer one targeted lookup for a missing detail.
- Use `--peer` with literal alternatives before widening the scope. A requested history search may require a skill load and a tool call.
- Follow `earlier_ref` only when earlier work matters. Avoid polling `pending`.
- [Disable the hooks](configuration.md#uninstall) to remove the per-event process entirely. CLI handoffs remain available.
