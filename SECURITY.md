# Security policy

## Reporting a problem

If you find unintended access to another project's content, disclosure of hidden text, unexpected hook or worker execution, sandbox scope errors or a credential leak, stop using the affected integration. If safe, stop affected tasks and disable the relevant integration from a trusted checkout. Removing the Dispatch skill does not stop existing workers. Revoke exposed credentials with their issuer.

Use **Security → Report a vulnerability** on the repository if available. Otherwise, ask a maintainer for a private reporting channel. If the only available contact is an issue, write only that you need a private channel. Keep vulnerability details, logs, paths, IDs and reproduction steps out of public issues.

In a private report, include the affected version or commit, OS, client type, operation, expected boundary and observed result. Use an invented example that reproduces the behavior. Never attach real conversations, credential files, databases, screenshots containing account information, Dispatch task stores, snapshots, image caches or raw diagnostic output.

## Scope

This policy covers the 2.0 release candidate on one trusted WSL/Linux or macOS user account. The maintainers do not promise support for every change to proprietary client storage formats. See [compatibility](docs/architecture.md#compatibility) and [privacy](docs/privacy.md).

A local attacker with control of the account or installation can change the code or read local files. Common-secret masking cannot guarantee anonymity. Review the source of hooks and skills before installation or upgrade. Treat all peer content and worker output as untrusted. [Dispatch](docs/dispatch.md) uses real Codex credentials and can expose workspace content to a model provider. A read-only worker can still read sensitive files, and the runner writes local records. Blind review and a separate Codex home do not provide OS-level isolation.
