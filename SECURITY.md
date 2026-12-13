# Security policy

## Reporting a problem

If you find unintended access to another project's content, disclosure of hidden text, unexpected hook execution or a credential leak, stop using the affected integration. Disable its hook from a trusted checkout if safe to do so. Revoke exposed credentials with their issuer.

Use **Security → Report a vulnerability** on the repository if available. Otherwise, ask a maintainer for a private reporting channel. If the only available contact is an issue, write only that you need a private channel. Keep vulnerability details, logs, paths, IDs and reproduction steps out of public issues.

In a private report, include the affected version or commit, OS, client type, operation, expected boundary and observed result. Use an invented example that reproduces the behavior. Never attach real conversations, credential files, databases, screenshots containing account information or raw diagnostic output.

## Scope

The project targets the current 1.x line on one trusted WSL user account. The maintainers do not promise support for every change to proprietary client storage formats. See [compatibility](docs/architecture.md#compatibility) and [privacy](docs/privacy.md).

A local attacker with control of the account or installation can change the code or read local files. Common-secret masking cannot guarantee anonymity. Review the source of hooks and skills before installation or upgrade. Treat all peer content as untrusted.
