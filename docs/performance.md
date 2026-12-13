# Token and resource costs

[Quick start](../README.md) · [Handoff flow](architecture.md)

AI Bridge has no model API dependency and never polls. The **client** may still include the skill description in its tool list, submit excerpts to a model and retain those excerpts in later turns. A local tool call can add a full model round trip even when the result is short.

| Operation | Local work | Returned text |
| --- | --- | --- |
| Ordinary prompt, hooks disabled | No bridge hook process | No preview |
| Ordinary prompt, hooks enabled | Short Python check on each matching client event | No peer text |
| Explicit preview | Verify the pair and read one turn | Up to 4 KiB of context including the warning and inner JSON. The outer hook transport is separate. |
| `resume` | Verify the pair and read the peer log | Up to 3 KiB of visible text for one turn, 6 KiB total for two or three. Each question is capped at 300 bytes. |
| `search` | Refresh authorized sources unless `--cached` is requested | Up to three results, with a default combined excerpt budget of 900 bytes |
| `project memory` | Read a selected Markdown file | Up to 3 KiB per page |

Budgets are UTF-8 bytes. They exclude most response metadata and cannot guarantee a token count. A large or heavily escaped preview can exceed its cap and fall back to manual reading. A long log may require additional validation reads. A metadata snapshot can temporarily use disk space comparable to the original SQLite file plus its WAL. Indexing and deep diagnostics can cost more time and memory than a handoff.

## One desktop comparison

In one short Antigravity desktop task, the receiving chat used a number from a paired Codex chat. The manual replay repeated the calculation in the same chat and involved a mode transition and a tool call. Counts below are estimates from the client log, including cache reads.

| Operation | Model calls | Input | Cache read | Output | Total |
| --- | ---: | ---: | ---: | ---: | ---: |
| First preview | 1 | 3,381 | 17,534 | 543 | 21,458 |
| Manual tool replay | 3 | 8,553 | 60,738 | 2,363 | 71,654 |
| Preview with no new reply | 1 | 3,408 | 21,459 | 181 | 25,048 |
| Preview after another reply | 1 | 2,546 | 22,818 | 448 | 25,812 |

The manual replay ran later with a longer history. Client mode, caching and prompts differed. This small comparison cannot predict savings on other tasks, establish Codex prefetch costs or estimate a subscription bill. Local non-trigger checks in the same environment took about 13 ms per process at the median over 15 launches per client. Antigravity may check before multiple model calls for one prompt.

## Keep routine use light

- Pull only when changing clients. If a preview already answered the question, continue without a second pull.
- Inspect `more` before requesting another turn. Use `expand` for one missing detail. Avoid automatic history searches and repeated checks of `pending`.
- For a long session, compare client-reported **model calls, input, cache reads and output** across equivalent tasks. Include a plain-chat baseline with the same starting context. Do not publish raw transcripts.
- If the prefetch hook adds unwanted process overhead, [disable it](configuration.md#upgrade-and-uninstall) and use the command path.
