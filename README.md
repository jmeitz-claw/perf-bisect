# PerfBisect Lite

Find the exact git commit that made your program slower, with statistics that ignore noise and a revert check that proves it.

Free and MIT licensed. Runs locally on your computer with Python 3.9+ and no dependencies. No account, no telemetry.

## Quickstart

```bash
pip install perf-bisect
perf-bisect demo
perf-bisect bisect --repo . --good-ref v1.0 --bad-ref HEAD --bench-cmd "python bench.py" --allow-commands
```

## What's included

- `perf-bisect bisect --good-ref A --bench-cmd ... --allow-commands` finds the first slow commit and proves it by reverting it.
- `perf-bisect measure --bench-cmd ... --allow-commands` measures one ref.
- Terminal and JSON output (`--json`).
- `perf-bisect demo` builds a 5-commit repo with a planted slowdown and finds it.

## Upgrade

The paid edition adds the MCP server, CI triage with PR comments, the GitHub Actions template, SARIF output and cross-run regression history: [PerfBisect on Gumroad](https://meitzcraft7.gumroad.com/l/twbzdv).

Source and docs: [https://github.com/jmeitz-claw/perf-bisect](https://github.com/jmeitz-claw/perf-bisect)

## Multiple regressions (1.1.1)

When a range contains more than one slowdown, PerfBisect checks for regressions both before and after
the commit found by the initial bisect. `first_bad_commit` is the earliest culprit it finds.
The additive JSON fields `regressions` and `regression_count` list every detected step in commit order.
Each step contains `sha`, `short_sha`, `subject`, `previous_sha`, `median`, `previous_median`,
`delta_abs` and `delta_pct`. The text summary lists the commit IDs when there is more than one step.
`commits_measured` and `commits_in_sequence` show how many commits were measured out of the range.
JSON output from 1.1.0 remains compatible: 1.1.1 keeps the existing fields and value types and only adds fields.

## Fallback proof

If reverting the culprit on top of `bad_ref` conflicts, but reverting it on the culprit commit itself
restores performance, `status` remains `proven`, as in 1.1.0, and the result adds
`proof_method`: `fallback`. `status_detail` explains why. The text output prints
`status: proven (confirmed via fallback proof)`, so consumers that check for `proven` continue to work.

## CI exit codes (`--exit-codes ci`)

`bisect` accepts `--exit-codes legacy|ci`. The paid edition's `ci-triage` command accepts it too.

The default `legacy` keeps the old behavior:
0 when the result is proven or no regression, 1 for any other status, 2 for invalid input.

| Code | `--exit-codes ci` meaning |
|---|---|
| 0 | no regression (`noisy_or_no_regression`) |
| 1 | regression proven, including fallback proofs (`proven`) |
| 2 | input error (bad refs, not a git repo, commands not allowed, invalid options) |
| 3 | inconclusive (ambiguous range, endpoint unmeasurable, shallow clone, range too large) |
| 130 | interrupted with Ctrl-C |

## Output options (1.1.1)

- `--github-annotations` adds GitHub Actions workflow commands to `bisect` output: `::error` for the first
  regression step and `::warning` for each later step, escaped so commit text cannot start a new command.
  Annotation lines follow the main output on stdout, so save JSON from a separate run when parsing it.
- `--fail-on-regression` makes `bisect` exit 1 when a regression is proven. With the default legacy exit codes,
  a proven regression exits 0. `--exit-codes ci`, when selected, determines the exit code.
- `--format sarif` is available only in the paid edition.

Text output and GitHub annotations shorten commit subjects longer than 200 characters to the first
200 characters followed by `…`. JSON retains the complete subject.

See [CHANGELOG.md](lite/CHANGELOG.md) for release notes.
