"""perf-bisect command line interface (free Lite edition)."""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, List, Optional

from .engine import PerfBisectError, __version__, measure_ref, probe_perf_bisect


def _add_bench_opts(p: argparse.ArgumentParser, bisect: bool = True) -> None:
    p.add_argument("--repo", default=".", help="path to the git repository (default: .)")
    p.add_argument("--bench-cmd", required=True, help="benchmark command (run without a shell)")
    p.add_argument("--mode", choices=["wall_ms", "max_rss_kb", "metric_json", "metric_regex"], default="wall_ms",
                   help="wall_ms (latency), max_rss_kb (peak memory), metric_json or metric_regex")
    p.add_argument("--metric-key", default="metric")
    p.add_argument("--metric-regex", default=None, help="regex with one capture group, e.g. 'METRIC=([0-9.]+)'")
    p.add_argument("--direction", choices=["higher_is_worse", "lower_is_worse"], default="higher_is_worse")
    p.add_argument("--warmup", type=int, default=1)
    p.add_argument("--samples", type=int, default=5)
    p.add_argument("--setup-cmd", default=None, help="optional per-worktree setup command (failure skips commit)")
    p.add_argument("--overlay-paths", default=None,
                   help="comma-separated benchmark files copied from bad_ref into older worktrees")
    p.add_argument("--skip-exit-codes", default="125", help="comma-separated exit codes treated as skip (default 125)")
    p.add_argument("--timeout", "--cmd-timeout", dest="timeout", type=float, default=120.0,
                   help="per-run timeout in seconds; the whole process group is killed on timeout")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--timeout-as-bad", dest="timeout_as_bad", action="store_true", default=True,
                   help="treat a timed-out benchmark as regressed (default)")
    g.add_argument("--timeout-as-skip", dest="timeout_as_bad", action="store_false",
                   help="treat a timed-out benchmark as an unmeasurable/skipped commit")
    p.add_argument("--allow-commands", action="store_true", help="opt in to executing bench_cmd/setup_cmd")
    if bisect:
        p.add_argument("--good-ref", required=True, help="known-good (fast) baseline ref")
        p.add_argument("--bad-ref", default="HEAD")
        p.add_argument("--extra-samples", type=int, default=3)
        p.add_argument("--threshold-pct", type=float, default=20.0)
        p.add_argument("--threshold-abs", type=float, default=0.0)
        p.add_argument("--no-noise-guard", action="store_true")
        p.add_argument("--max-commits", type=int, default=30)
        p.add_argument("--no-verify-revert", action="store_true", help="skip the counterfactual revert proof")
        p.add_argument("--min-abs-delta", type=float, default=0.0,
                       help="minimum absolute regression (metric units) required to count as a regression")
        p.add_argument("--max-samples", type=int, default=None,
                       help="cap on recorded samples per commit during adaptive resampling (default samples*2)")
        p.add_argument("--no-interleaved-ab", action="store_true",
                       help="skip the interleaved A/B confirmation of parent vs first-bad and revert")
        p.add_argument("--ab-pairs", type=int, default=None, help="A/B pairs for interleaved verification (default samples)")


def _bench_kwargs(a: argparse.Namespace) -> dict:
    return {"mode": a.mode, "metric_key": a.metric_key, "metric_regex": a.metric_regex, "direction": a.direction,
            "warmup": a.warmup, "samples": a.samples, "setup_cmd": a.setup_cmd,
            "overlay_paths": a.overlay_paths, "skip_exit_codes": a.skip_exit_codes, "timeout": a.timeout,
            "timeout_as_bad": a.timeout_as_bad,
            "allow_commands": a.allow_commands}


def _bisect_kwargs(a: argparse.Namespace) -> dict:
    kw = _bench_kwargs(a)
    kw.update({"extra_samples": a.extra_samples, "threshold_pct": a.threshold_pct,
               "threshold_abs": a.threshold_abs, "noise_guard": not a.no_noise_guard,
               "max_commits": a.max_commits, "verify_revert": not a.no_verify_revert,
               "min_abs_delta": a.min_abs_delta, "max_samples": a.max_samples,
               "interleaved_ab": not a.no_interleaved_ab  , "ab_pairs": a.ab_pairs})
    return kw


def _emit(result: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return
    print("status: %s" % result.get("status"))
    if result.get("summary"):
        print(result["summary"])
    fb = result.get("first_bad_commit")
    if fb:
        print("first_bad_commit: %s %s" % (fb.get("short_sha"), fb.get("subject")))
        print("changed_files: %s" % (", ".join(fb.get("changed_files") or []) or "_none_"))
    rp = result.get("revert_proof")
    if rp:
        print("revert_proof: %s - %s" % (rp.get("status"), rp.get("summary")))
    ab = result.get("ab_verification")
    if ab and ab.get("summary"):
        print("ab_verification: %s" % ab["summary"])
    if "worktree_removed" in result:
        print("worktree_removed: %s  target_repo_unchanged: %s" % (result.get("worktree_removed"),
                                                                 result.get("target_repo_unchanged")))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="perf-bisect",
                                 description="Local-first performance regression bisect hunter")
    ap.add_argument("--version", action="version", version="perf-bisect %s" % __version__)
    ap.epilog = UPGRADE
    sub = ap.add_subparsers(dest="command")

    b = sub.add_parser("bisect", help="statistical performance regression bisect + counterfactual revert proof")
    _add_bench_opts(b)
    b.add_argument("--json", action="store_true", help="print the full JSON result")

    m = sub.add_parser("measure", help="measure one ref in a disposable worktree")
    _add_bench_opts(m, bisect=False)
    m.add_argument("--ref", default="HEAD")
    m.add_argument("--json", action="store_true")

    d = sub.add_parser("demo", help="run the built-in 5-commit deterministic demo")
    d.add_argument("--mode", choices=["wall", "metric", "memory"], default="metric")

    return ap


UPGRADE = ("PerfBisect Lite is free and MIT licensed. Team features (MCP server, CI triage with PR comments, "
           "GitHub Actions template, regression history): https://meitzcraft7.gumroad.com/l/twbzdv")
PAID_COMMANDS = {
    "ci-triage": "CI triage with PR comments",
    "history": "cross-run regression history",
    "mcp": "the MCP server",
}


def main(argv: Optional[List[str]] = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] in PAID_COMMANDS:
        print("'%s' (%s) is part of the paid PerfBisect edition: https://meitzcraft7.gumroad.com/l/twbzdv"
              % (args_list[0], PAID_COMMANDS[args_list[0]]), file=sys.stderr)
        return 2
    ap = build_parser()
    a = ap.parse_args(args_list)
    if not a.command:
        ap.print_help()
        return 0
    for opt in ("samples", "warmup"):
        val = getattr(a, opt, None)
        if val is not None and val < (1 if opt == "samples" else 0):
            print("error: --%s must be %s (got %d)" % (opt, "1 or more" if opt == "samples" else "0 or more", val),
                  file=sys.stderr)
            return 2
    try:
        if a.command == "demo":
            from .demo import run_demo
            rep = run_demo(mode=a.mode)
            _emit(rep, False)
            demo = rep.get("demo", {})
            fb = (rep.get("first_bad_commit") or {}).get("sha")
            ok = rep.get("status") == "proven" and fb == demo.get("expected_first_bad")
            print("demo: %s" % ("PASSED - found the planted slowdown commit" if ok else "FAILED"))
            return 0 if ok else 1
        if a.command == "measure":
            kw = _bench_kwargs(a)
            res = measure_ref(a.repo, a.ref, a.bench_cmd, **kw)
            _emit(res, a.json)
            return 0 if res.get("status") == "measured" else 1
        if a.command == "bisect":
            res = probe_perf_bisect(a.repo, a.bench_cmd, good_ref=a.good_ref, bad_ref=a.bad_ref, **_bisect_kwargs(a))
            _emit(res, a.json)
            return 0 if res.get("status") in ("proven", "noisy_or_no_regression") else 1
    except PerfBisectError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        if exc.filename == "git":
            print("error: git was not found on PATH; PerfBisect needs git to read the repository history",
                  file=sys.stderr)
        else:
            print("error: %s" % exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
