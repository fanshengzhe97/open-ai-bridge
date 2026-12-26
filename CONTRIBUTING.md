# Contributing

Small changes that improve reliable handoffs, make the data boundary clearer or reduce repeated work are welcome. Keep the normal path local and on demand. Aim for zero third-party runtime dependencies.

## Run the suite

Use a Linux or macOS checkout on a filesystem with POSIX permissions. You need Python 3.11+ and SQLite FTS5 with trigram support (on Linux, `/usr/bin/python3` at 3.11+ is used by prompt hooks; on macOS, install `brew install zstd` for `.jsonl.zst` tests on Python 3.11–3.13, and resolve `TMPDIR` / `HOME` because `/var` symlinks to `/private/var`). The application uses the standard library. Test clients, account credentials and model access are unnecessary.

```bash
./ai-bridge --version
PYTHONPATH=src python3 -B -m unittest discover -s tests -t .
# On macOS (resolve /var -> /private/var before running the suite):
# TMPDIR="$(realpath "${TMPDIR:-/tmp}")" HOME="$(realpath "$(mktemp -d)")" PYTHONPATH=src python3 -B -m unittest discover -s tests -t .
```

The tests construct synthetic client stores and temporary homes. The CI workflow runs the suite on Python 3.11, 3.12, 3.13 and 3.14. It also installs the Python CLI outside the checkout. The checkout contains the optional desktop scripts and skill, which are separate from the wheel.

For a focused change, run individual modules, for example `PYTHONPATH=src python3 -B -m unittest tests.test_quickstart tests.test_handoff`. A mock event checks a parser or response contract. Describe live desktop behavior only when separately verified with permission and dedicated test chats.

### Handoff acceptance checks

CI checks a proposed change against the PR base or the previous push to main. Manual runs use the first parent. The initial commit runs the absolute checks alone. Use a clean export of the prior version as the second checkout.

```bash
previous=$(mktemp -d)
git archive HEAD^1 | tar -xf - -C "$previous"
python3 -IB tests/compare_delivery.py "$previous"
```

The comparison runs identical invented messages through each checkout's actual hook. For an uncommitted patch, use `HEAD` as the baseline. Reproduce every fixed failure on the affected release, then require the new check to pass. Use the same texts and vary the split points, order and timing.

| Property | Failure condition |
| --- | --- |
| Complete question and final | Either inline stages or references fit in 8 KiB with the question and final, yet the hook clips that pair. Include exact fit and one byte either side. |
| Delivery cost | An earlier complete answer needs expansion, fewer final bytes arrive, or a preview grows without additional coverage on a matched scenario. Compare UTF-8 bytes and required follow-up reads. Only a separate tokenizer or client measurement establishes token counts. |
| Verified wait | Refresh repeats the previous batch or note, advances a pending position, or loses new work. Cancellation, invalid evidence and stale acknowledgements must leave unconfirmed work available. |
| Integrity | Another chat can confirm a request, a changing workspace can receive data before validation, or a clipped passage fails to reconstruct with its original reference. |
| Peer compaction | An unread answer disappears, a confirmed answer is repeated, a summary replaces a user message, or an open task advances as complete. Exercise both directions. |
| State transitions | Authored text, ordering, source, visibility or cursor position differs from the expected result at any checked step. |
| Option changes | Changing an option on either side causes a confirmed batch to repeat or a cancelled or unconfirmed batch to disappear. |
| Search identity | Equal text from different positions disappears, or repeated references to the same parent request consume multiple result slots across pages. |

Run the fixed CI seed and a fresh seed when changing delivery behavior.

```bash
PYTHONPATH=src python3 -B -m tests.workflows --cases 10000 --jobs 2 --seed 165000
```

The runner writes synthetic client records in temporary homes. A separate ledger records the expected source, request and replies as each action is authored. It checks both directions, including interruptions, split replies, worker returns, restarted or compacted sessions, missing ranges and repeated callbacks. A failure reports the seed and a reduced sequence. Reproduce that case with `--seed N --cases 1 --jobs 1`. This exercises the log readers and handoff code without starting a desktop or a model.

### Local release replay

On a host with explicit access to the paired chats, run `PYTHONPATH=src python3 -B -m tests.replay_local`. Keep this opt-in check off shared runners. The unit suite exercises it with a disposable fixture. It reads the bound ranges, verifies both directions, simulates a second pull on a copy, and compares outstanding fill pages to original slices and source references. It also checks windows of 1, 3 and 20 batches at up to 64 recent end points per direction, varying stage order and final length in memory. The check can reread large native logs to verify each page.

Record aggregate counts only. A missing data set, a concurrent binding change or an unstable source is inconclusive and exits unsuccessfully. Retry on a stable copy or during a quiet interval. Verify the local state is unchanged. Check real exposure, expansion need and token counts separately for a release. Recorded history cannot establish how a new desktop version delivers input or charges a request.

## Before submitting

- Explain the handoff or data-boundary problem and the behavior after your change.
- Use minimal invented examples. Never copy a real profile, session ID, transcript, client database, hook configuration or private path into a test, commit or screenshot.
- Add a regression test for new behavior. For changes to access checks, include a case where the result must be withheld.
- Preserve owner-only local state, read-only access to native stores and explicit permission boundaries. Never grant hook trust programmatically.
- Update both [English](README.md) and [Chinese](README.zh-CN.md) entry points for user-facing changes. Keep the [reference](docs/configuration.md) and [changelog](CHANGELOG.md) current.
- Run `git diff --check` and inspect staged files before pushing. Report suspected vulnerabilities through [SECURITY.md](SECURITY.md).

### Release candidates

Test the exact candidate tree in a clean home. A first upgrade from public 1.1.0 runs the absolute delivery checks because that release lacks the comparison fixture. Later baselines must pass the comparison. Keep the exact file list in `release-manifest.toml` synchronized with the reviewed public tree. Do not add files just to make a check pass.

Test a clean install, each skill selection, idempotence and uninstall. Check the CLI wheel separately from the full source bundle. Verify that users with old bindings receive a migration diagnostic and retain their data. Ask a reader with no project history to follow each quick start and explain the access, cost and failure boundaries. Report unsupported or untested clients explicitly. Record any public packaging or migration blockers before proposing a tag.

Run `python3 -IB scripts/build_release.py /path/to/new-output` with pip from a reviewed checkout. The builder packages committed HEAD, checks both source archives, the CLI wheel and fixture digests, then writes SHA256SUMS. Use `--offline` with build requirements preinstalled. The builder has no publishing step. Audit the frozen input separately for secrets and licensing.
