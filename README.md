# AI Bridge

[简体中文](README.zh-CN.md) · [Setup and commands](docs/configuration.md) · [Troubleshooting](docs/troubleshooting.md) · [Privacy](docs/privacy.md)

Pick up a task in **Codex** or **Antigravity** without pasting the previous chat. Pair one desktop chat from each client per project. On the next switch, ask for the other chat's latest completed turn. Both clients keep their own histories.

> **Example** · Antigravity finishes investigating a failing import. Switch to Codex and ask, “Use AI Bridge to resume demo. Fix the import and run the test.” After Codex finishes, ask Antigravity to resume and review the change. Only work after each binding boundary is available through the pair.

- Runs under one trusted WSL user. No daemon, polling, model calls or third-party runtime packages.
- Reads local client files on demand. A handoff works without a search index.
- Optional history search and shared Markdown have separate permissions. No automatic memory merge.

**Privacy first.** Registering a workspace authorizes history search across eligible main chats rooted exactly there, including past and future messages. A binding alone shares future visible exchanges from the chosen chat. Text delivered into a chat may reach its model provider and stay in the chat. Read the [data boundaries](docs/privacy.md) before using real work.

## First handoff

Use a WSL Linux filesystem, Python 3.11+ and two desktop clients that write to the same WSL home. This is an independent tool built against local client formats. CLI help, diagnostic messages and the bundled skill are currently in Chinese. See [compatibility](docs/architecture.md) for tested paths and limitations.

### 1. Get a trusted checkout

Copy the HTTPS clone URL from **Code** on this repository. Run in Bash in WSL. Review the scripts before enabling them. Keep the checkout in place while the skill or hooks are installed.

```bash
read -rp 'Repository HTTPS URL: ' url
(umask 077 && git clone -- "$url" "$HOME/.ai-shared/ai-bridge")
cd "$HOME/.ai-shared/ai-bridge"
./ai-bridge --version
python3 -IB scripts/skill.py status
```

Check the version, review the skill and enable it if the entries are free.

```bash
python3 -IB scripts/skill.py enable
```

Expect version `1.1.0` and `enabled` for both clients. The last command links the same skill into both clients for this WSL user. Reload skill discovery in each client if needed. The CLI also works without the skill.

### 2. Register a dedicated workspace

Use an empty demo directory first. The first command with `project add` previews the scope. Check the root before applying it. Never use your entire home.

```bash
B="$HOME/.ai-shared/ai-bridge/ai-bridge"
mkdir "$HOME/bridge-demo" && cd "$HOME/bridge-demo" && "$B" project add demo
```

If the preview shows the intended directory, run this in the same shell.

```bash
"$B" project add demo --apply
```

### 3. Pair the chats

Open that workspace in both clients. In **each** target chat, ask the assistant to run the following command in its own WSL session. A separate shell usually lacks the chat identity.

```bash
"$HOME/.ai-shared/ai-bridge/ai-bridge" -p demo bind
```

Check `"$B" -p demo status` in the setup shell. Both identities must be listed and `ready` must be `true`. If the clients use the home directory or No Project, [check the identity](docs/troubleshooting.md) before binding.

### 4. Verify with a harmless exchange

1. **Antigravity** · After binding, send a new message asking it to reply with `cobalt 17`. Wait for its final answer.
2. **Codex** · Ask it to run `"$HOME/.ai-shared/ai-bridge/ai-bridge" -p demo resume` and report the color and number plus one. Expect `cobalt 18`.
3. **Antigravity** · Ask it to run the same `resume` command and report the latest result from Codex. Expect `cobalt 18`.

A second pull in the same direction with no new answer normally returns `empty`. The first pull starts with the latest completed turn. Use `resume --turns 3` for up to three. Use `resume --replay` to inspect the latest result without moving the normal cursor.

## Optional prefetch

After manual handoff works, [install the optional hooks](docs/configuration.md#optional-hooks) to preview one turn before inference. Start a message with the literal marker `[接续]`, for example `[接续] Check the fix and run the tests.` Ordinary prompts do not fetch the peer chat. An explicit preview adds at most 4 KiB of context text. Client history and tool calls can still increase [token usage](docs/performance.md).

Prefetch was verified in both directions with paired WSL desktop chats. In Codex, a manually submitted prompt received the correct peer answer before inference, with no tool calls. Put the marker first, without surrounding backticks or quotes. Delegated prompts can behave differently. Use `resume` if the preview is missing.

## Next steps

| Goal | Guide |
| --- | --- |
| Understand pairing, data flow and supported environments | [Architecture](docs/architecture.md) |
| Change chats, search history, manage memory, upgrade or uninstall | [Configuration](docs/configuration.md) |
| Diagnose missing hooks, empty results or incompatible layouts | [Troubleshooting](docs/troubleshooting.md) |
| Check what is shared, stored or sent to a model | [Privacy](docs/privacy.md) |
| Run the offline test suite | [Contributing](CONTRIBUTING.md) |

[Changes](CHANGELOG.md) · [Security](SECURITY.md) · [MIT license](LICENSE)
