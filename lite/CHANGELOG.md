# Changelog

## v1.1.1 - 2026-12-30

- Report multiple performance regressions in one range, in commit order, through the additive JSON fields `regressions` and `regression_count`; name the earliest culprit as `first_bad_commit`. Search long histories with segment bisection.
- When the culprit is confirmed by reverting it on the culprit commit itself, `status` remains `proven` (as in 1.1.0), with the added field `proof_method` set to `fallback`.
- Add `--exit-codes ci`: 0 no regression, 1 proven regression, 2 input error, 3 inconclusive.
- Add `--github-annotations` for GitHub Actions workflow-command annotations.
- `--format sarif` remains available only in the paid edition.
- Add `--fail-on-regression` to exit 1 when a regression is proven.
- Shorten commit subjects longer than 200 characters in displayed output and annotations; JSON keeps the full subject.
- Reject non-finite numeric options, and handle file-system errors, Ctrl-C and SIGTERM cleanly while removing disposable worktrees.

## v1.1.0

- Initial release of PerfBisect Lite: local performance regression bisect in disposable git worktrees, noise gate, counterfactual revert proof, text and JSON output, and a built-in demo.
