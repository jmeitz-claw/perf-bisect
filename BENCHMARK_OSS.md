# PerfBisect real-world benchmark: pallets/markupsafe `striptags` regression

## What the regression is

- Repository: https://github.com/pallets/markupsafe (pure-Python fallback path; no compiled C extension needed)
- Issue #521, "Performance regression in striptags" (opened 2026-04-07): https://github.com/pallets/markupsafe/issues/521
  The issue reports that `Markup.striptags` became much slower for larger inputs after PR #413.
- Introducing change: PR #413, "improve striptags performance", merge `a24df39e1bb01c1ca69363a97520719d2d307793`
  (on the 2.1.x branch). It reached `main` through the first-parent merge commit
  `084c62a289540e360904e998332a8bcd3edd969b` "Merge branch '2.1.x'".
- Upstream fix: `ff06d77e1ee8cfe62d9e289ccc5bf1f49e4a0873` "fix performance regression in striptags (#522)", released in 3.0.4.

## Benchmark

`bench_markupsafe.py` imports `markupsafe` from the checked-out worktree (`src/markupsafe`) and calls the real
`Markup.striptags` 20 times on an HTML string with 1,500 `<b>` tags and 300 comments. Nothing is mocked.
The script lives outside the repository and is passed by absolute path, so no overlay is needed.

## Command

```bash
python3 cli.py ci-triage \
  --repo /workspace/perf-bisect-kit/benchmark-oss/clones/markupsafe \
  --good-ref 79ed7854c151c82dd4d78d57bbc06fb23980ec9d \
  --bad-ref 2d34515b41ac45136fdd93b42fc8972276fd0839 \
  --bench-cmd "python3 /workspace/perf-bisect-kit/benchmark-oss/bench_markupsafe.py" \
  --mode wall_ms --allow-commands --max-commits 50 --samples 7 \
  --memory-dir run-output/history --out-dir run-output/final
```

## Result (final run, `run-output/result.json`)

| Item | Value |
| --- | --- |
| Range | `79ed7854c1..2d34515b41`, 39 first-parent commits |
| Bisect steps | 6 |
| Wall time of the whole triage | 4.78 s |
| Status | `proven` |
| Culprit | `084c62a289540e360904e998332a8bcd3edd969b` "Merge branch '2.1.x'" (merge commit) |
| Changed files vs first parent | `.github/workflows/publish.yaml`, `CHANGES.rst`, `src/markupsafe/__init__.py` |
| good_ref median | 33.48 ms |
| parent `c7a412f253` median | 31.80 ms |
| culprit median | 81.18 ms (+142.5% vs good) |
| bad_ref median | 74.94 ms (+123.8% vs good) |
| Endpoint significance | Mann-Whitney p = 5.83e-04 (exact), Cliff's delta 1.00 |
| Interleaved A/B (parent vs culprit) | parent 35.56 ms vs culprit 82.97 ms (+133.3%), 7/7 pairs worse, p = 5.83e-04 (exact), Cliff's delta 1.00, **confirmed** |
| Revert on bad_ref | `conflict` on `.github/workflows/publish.yaml`, `src/markupsafe/__init__.py` |
| Fallback: culprit reverted on itself | `proven_speedup_at_culprit`, median 31.50 ms, cutoff 54.21 ms, reverted tree equals first parent: true |
| Upstream fix `ff06d77` (separate `measure`) | median 39.66 ms |
| Pre-fix `b74f397` (separate `measure`) | median 68.81 ms |
| Cleanup | worktree removed: true; target repo unchanged: true; `git worktree list` shows only the clone |

The culprit is the mainline merge that brought PR #413 into `main`. `a24df39` itself is on the merged-in
branch, not on the first-parent history, so naming the merge commit is the correct first-parent answer.

## Real-world problems found and fixed

1. **Revert conflict on the real culprit.** Reverting `084c62a289` on `bad_ref` conflicts because the very next
   commit, `e1b29340f4` "simplify using assignment expressions", rewrote the same `striptags` lines (and a later
   workflow edit conflicts too). Before the fix the proof simply ended as `conflict`. Now, when the revert on
   `bad_ref` conflicts, PerfBisect also reverts the culprit on the culprit commit itself. Here that reproduced
   the first-parent tree exactly and measured 31.50 ms, on the fast side of the 54.21 ms cutoff. The report says
   plainly that this isolates the culprit's own change but does not show the revert would apply cleanly on
   `bad_ref`. Covered by `test_conflict_falls_back_to_revert_on_culprit`.
2. **`measure` crashed after the new timeout flags were added.** `measure_ref()` did not accept
   `timeout_as_bad`, which the CLI now passes. Fixed by adding `timeout_as_bad` and `cmd_timeout` to `measure_ref`.

Other observations: `src/` layout worked because the benchmark script adds `src` to `sys.path` itself.
Merge-commit changed files were listed against the first parent. Timings were stable enough that no bisect
midpoint needed adaptive resampling. Peak RSS (`max_rss_kb`) does not separate this regression: the interpreter's
baseline RSS (about 18-19 MB) hides the small allocation difference, so wall-clock mode is the right choice here.

Earlier runs are kept in `run-output/first` (5 samples, before the fallback existed) and `run-output/second`
(7 samples, after the fallback).
