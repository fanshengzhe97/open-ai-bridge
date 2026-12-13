# Contributing

Small changes that improve reliable handoffs, make the data boundary clearer or reduce repeated work are welcome. Keep the normal path local and on demand. Aim for zero third-party runtime dependencies.

## Run the suite

Use a Linux checkout on a filesystem with POSIX permissions. You need Python 3.11+, SQLite FTS5 with trigram support, and `/usr/bin/python3` at 3.11+ for the installed-hook tests. The application uses the standard library. Test clients, account credentials and model access are unnecessary.

```bash
./ai-bridge --version
PYTHONPATH=src python3 -B -m unittest discover -s tests -t .
```

The tests construct synthetic client stores and temporary homes. The CI workflow runs the suite on Python 3.11, 3.12, 3.13 and 3.14. It also installs the Python CLI outside the checkout. The checkout contains the optional desktop scripts and skill, which are separate from the wheel.

For a focused change, run individual modules, for example `PYTHONPATH=src python3 -B -m unittest tests.test_quickstart tests.test_handoff`. A mock event checks a parser or response contract. Describe live desktop behavior only when separately verified with permission and dedicated test chats.

## Before submitting

- Explain the handoff or data-boundary problem and the behavior after your change.
- Use minimal invented examples. Never copy a real profile, session ID, transcript, client database, hook configuration or private path into a test, commit or screenshot.
- Add a regression test for new behavior. For changes to access checks, include a case where the result must be withheld.
- Preserve owner-only local state, read-only access to native stores and explicit permission boundaries. Never grant hook trust programmatically.
- Update both [English](README.md) and [Chinese](README.zh-CN.md) entry points for user-facing changes. Keep the [reference](docs/configuration.md) and [changelog](CHANGELOG.md) current.
- Run `git diff --check` and inspect staged files before pushing. Report suspected vulnerabilities through [SECURITY.md](SECURITY.md).
