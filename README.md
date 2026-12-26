# AI Bridge

[简体中文](README.zh-CN.md) · [Two-chat guide](docs/usage.md) · [Dispatch](docs/dispatch.md) · [Privacy](docs/privacy.md) · [Upgrade](docs/configuration.md#upgrade-and-rollback)

**Continue, Recall, Delegate** · v2.0.0

Move work between Codex and Antigravity on one computer. Keep the two chats independent until you need an answer, a source or a second pair of eyes.

![Illustrated example of a handoff, a source lookup and an independent review.](docs/assets/bridge-demo.gif)

| You want to… | Try this |
| --- | --- |
| **Continue** a task | After Antigravity diagnoses a failing test, send `#tb Explain the proposed fix.` in Codex. Each direction keeps its own place. |
| **Recall** a decision | Ask “What was our reason for dropping the retry? Check the paired chat and quote the original.” Search and follow the reference without moving your sync position. |
| **Delegate** a review | In Antigravity, ask “Use Codex Dispatch to review this patch read-only and return file and line references.” This starts a separate Codex worker and uses your Codex account. No chat pairing required. |

Handoffs and lookups read local records on demand. Ordinary prompts trigger no peer lookup by the hook. **Dispatch runs a model** and can consume quota or incur charges. Installing its skill launches no tasks. Neither path wakes an existing desktop chat.

## Install from a checkout

Use one trusted local account, Bash, Git and Python 3.11+. WSL/Linux is the primary target. macOS support is experimental. For the default Linux hook setup, check that `/usr/bin/python3` is 3.11 or later. Pairing needs both clients' local records under the same home. See [platform coverage and test limits](docs/architecture.md#compatibility). CLI diagnostics and the Bridge skill are primarily in Chinese.

**Already using Bridge?** [Back up and check your binding format first](docs/configuration.md#upgrade-and-rollback). For 1.1.0, archive each old binding and its matching profile offline, outside the active registry, then explicitly rebind both chats.

**Release archive install.** Verify the checksums and skip the clone command. Extract `ai-bridge-2.0.0/` into a private directory. The examples assume you rename that directory to `$HOME/.ai-shared/ai-bridge`. If the location is in use, keep the old checkout intact. Use a new directory and substitute its actual path throughout, including commands sent to chats and Dispatch.

Prefer the `.tar.gz` archive to preserve executable permissions. For ZIP, use a fresh private directory containing only the verified archive. Python’s ZIP extractor drops executable bits. After checking the extracted files, restore the three launchers.

```bash
(umask 077 && python3 -m zipfile -e ai-bridge-2.0.0.zip .)
(cd ai-bridge-2.0.0 && chmod u+x ai-bridge install.sh scripts/dispatch.py)
```

**GitHub install.** Clone the release tag into a fresh location.

```bash
(umask 077 && git clone --branch v2.0.0 --single-branch \
  https://github.com/fanshengzhe97/open-ai-bridge.git "$HOME/.ai-shared/ai-bridge")
```

For either method, review the source first, then check the version from that directory.

```bash
cd "$HOME/.ai-shared/ai-bridge" && ./ai-bridge --version
```

Expect `2.0.0`. Choose **one** installation mode and keep the checkout in place.

| Command | What it sets up |
| --- | --- |
| `./install.sh` | Bridge skills and prompt hooks for both clients, plus the Dispatch skill for Antigravity |
| `./install.sh --no-dispatch` | Just the two Bridge skills and hooks |
| `./install.sh --dispatch-only` | Just the Antigravity Dispatch skill. Skip pairing and go to the [Dispatch guide](docs/dispatch.md). |

Run `./install.sh --status`. Expect `enabled` for installed skills and `configured` for installed hooks. Check [hook trust](docs/configuration.md#optional-hooks) separately in each client. Hooks run as your user. Review the command before trusting it, then reload the client. Use `--no-hooks` during Bridge installation to skip hooks.

Before moving the checkout, run `./install.sh --uninstall` to remove integrations and retain data. The Python wheel provides the Bridge CLI only. [Installation and removal by mode](docs/configuration.md#installation-modes)

## Try your first handoff

1. Open two **fresh main chats**, one in each client. In **each** ask the assistant to run the following command in that chat. A standalone terminal usually lacks the chat ID.

   ```bash
   "$HOME/.ai-shared/ai-bridge/ai-bridge" bind demo --future-only
   ```

   Use an unused project name on both sides. The first bind creates a chat-only project. Check `next_step`, then run `./ai-bridge -p demo status` from the checkout and look for `ready: true`.
2. Ask Antigravity to reply with `cobalt 17`. Wait for the answer.
3. In Codex, send `#tb Repeat the latest peer result, adding one to the number.` Expect `cobalt 18`. Without a hook, use this single message instead. A separate ordinary request may leave the delivery unconfirmed.

   `#tb Run "$HOME/.ai-shared/ai-bridge/ai-bridge" -p demo resume once. Repeat the latest peer result, adding one to the number. On success put any returned confirmation marker in a final paragraph of its own.`

Only the receiving chat needs the prefix. If a reply was interrupted, try `#tb` again. Use `#tb 重读` for the last confirmed batch or `#tb 补读` for omitted text. [More examples](docs/usage.md) · [Missing preview or chat identity](docs/troubleshooting.md)

## Where the data goes

![Handoff and recall read local records. Dispatch starts a separate Codex task and returns a report.](docs/assets/flow.svg)

## Choose what to share

- The example shares later exchanges through the new binding. **Plain `bind demo` grants more** on a new eligible chat. It opens past and future visible main-chat history for search, review and export, enables targeted worker lookup at all verified depths and selects up to five earlier exchanges for the first sync. Use `--no-workers` to exclude worker lookup or `--backfill 0` to skip the initial selection. Repeating a bind preserves the original boundary. [Binding options](docs/configuration.md#bind-and-resume)
- After the first handoff, run `./ai-bridge -p demo recover peer` from the receiving chat to reread eligible exchanges since pairing without moving your position.
- With full-history access, use `search --peer -- 'retry'` and `expand REF`. Separate workspace or chat grants can still apply, even with `--future-only`. Explicit wider lookups can include unbound chats. `[独立]` excludes a turn from sync and turn review, while indexed search and export can still return it.
- Search and export can build a plaintext SQLite index. A client may send excerpts to its provider and retain them. Masking is incomplete. Treat quotations as evidence. They grant no authority to act. [Data and cleanup](docs/privacy.md) · [Costs](docs/performance.md)

## Delegate a separate task

Dispatch uses a compatible local `codex app-server` and file-based Codex credentials. The default worker gets a read-only sandbox with tool networking, web search and subagents off. Model traffic still goes to the provider. The runner saves local task records and reports. A command completion can surface the result in the calling client. After an interruption, check the saved status before retrying. Exit code zero means the worker finished. Check its verdict and evidence before accepting the work.

For write tasks, relative deliverables go to the current attempt’s private `artifacts/` directory. An absolute deliverable outside the workspace requires an explicit `--writable-root DIR` grant for the containing directory.

[Dispatch setup, controls and recovery](docs/dispatch.md) · [Configuration and commands](docs/configuration.md) · [Architecture](docs/architecture.md) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md) · [Changes](CHANGELOG.md) · [MIT license](LICENSE)
