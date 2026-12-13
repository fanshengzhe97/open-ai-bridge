# Changelog

## 1.1.0

- Added optional, explicitly triggered previews for Codex and Antigravity. A preview carries one bounded turn and uses separate progress so normal handoffs remain available.
- Added hook installation, inspection and removal for one or both clients. The installer preserves unrelated entries and leaves trust decisions to the client.
- Added a quick-start integration test, Linux CI across four Python versions, bilingual setup guides and notes on privacy, performance and recovery.

**Upgrade.** Existing 1.0 users can keep their profiles, bindings, memory and skill links when updating in place. Hooks are opt-in. Follow the [upgrade steps](docs/configuration.md#upgrade-and-uninstall) and review new commands before trusting them.

**Post-release verification.** Live previews worked in both directions in paired WSL desktop chats. A manually submitted Codex prompt returned the correct peer result without invoking a tool. The manual `resume` cursor stayed unchanged. See [the compatibility table](docs/architecture.md#compatibility).

## 1.0.0

- Introduced one active pair per project with explicit start boundaries, incremental handoff, replay and expansion.
- Kept scoped history, individual Antigravity bookmarks, document access and shared Markdown separate from active handoffs.
- Added read-only adapters for local desktop data, layout checks, diagnostics and optional skill links.
