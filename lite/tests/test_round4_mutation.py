"""Final mutation hardening: exact output and behavior checks."""
import contextlib
import io
import json
import os
import subprocess
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    import perf_bisect as E
    import cli as CLI
    PAID = True
except ImportError:
    from perf_bisect_lite import engine as E, cli as CLI
    PAID = False


def capture(fn, *args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = fn(*args, **kwargs)
    return rc, out.getvalue(), err.getvalue()


def seq_of(n):
    return ["%02x" % i + "0123456789abcdef" * 2 + "012345" for i in range(n)]


def record(sha, value, **kw):
    rec = {"sha": sha, "short_sha": sha[:10], "subject": "change " + sha[:2], "measurable": True,
           "timed_out": False}
    rec.update(E.summarize_samples([value, value, value]))
    rec.update(kw)
    return rec


def bisect_values(values, missing=(), timeouts=()):
    seq = seq_of(len(values))

    def measure(wt, sha, overlay, spec, label=""):
        i = seq.index(sha)
        base = {"sha": sha, "short_sha": sha[:10], "subject": "change %d" % i, "label": label}
        if i in missing:
            base.update(measurable=False, skip_reason="unavailable", exit_code=125)
            return base
        if i in timeouts:
            return E._timed_out_record(base, spec)
        return record(sha, values[i], subject="change %d" % i, label=label, extra_samples_taken=0)

    result = {"measurements": {}, "bisect_steps": [], "skipped_commits": [], "first_bad_commit": None}
    spec = E.BenchSpec("bench", mode="metric_json", warmup=0, samples=3, extra_samples=0)
    git = lambda *a, **k: subprocess.CompletedProcess(a, 0, "", "")
    with contextlib.ExitStack() as st:
        st.enter_context(mock.patch.object(E, "measure_checkout", side_effect=measure))
        st.enter_context(mock.patch.object(E, "commit_subject", side_effect=lambda repo, sha: "subject " + sha[:2]))
        st.enter_context(mock.patch.object(E, "commit_changed_files", return_value=["src/app.py"]))
        st.enter_context(mock.patch.object(E, "commit_parents", side_effect=lambda repo, sha: [seq[seq.index(sha) - 1]] if seq.index(sha) else []))
        st.enter_context(mock.patch.object(E, "commit_info", side_effect=lambda repo, sha: {"sha": sha, "short_sha": sha[:10], "subject": "change " + sha[:2]}))
        st.enter_context(mock.patch.object(E, "_git", side_effect=git))
        E._bisect_in_worktree("/repo", "/wt", seq, "good", "bad", seq[-1], spec, [], result,
                              20.0, 0.0, True, False, {"interleaved_ab": False})
    return seq, result


class ExactOutput(unittest.TestCase):
    def test_json_is_sorted_and_indented_by_two(self):
        rc, out, err = capture(CLI._emit, {"z": {"b": [1, 2]}, "a": "x"}, True)
        self.assertEqual(out, '{\n  "a": "x",\n  "z": {\n    "b": [\n      1,\n      2\n    ]\n  }\n}\n')
        self.assertEqual(err, "")

    def test_text_output_exact(self):
        result = {"status": "proven", "proof_method": "fallback", "summary": "slower",
                  "first_bad_commit": {"short_sha": "0123456789", "subject": "add cache"},
                  "revert_proof": {"status": "confirmed", "summary": "restored"},
                  "ab_verification": {"summary": "5/5"},
                  "worktree_removed": True, "target_repo_unchanged": True}
        self.assertEqual(capture(CLI._emit, result, False)[1],
                         "status: proven (confirmed via fallback proof)\n"
                         "slower\n"
                         "first_bad_commit: 0123456789 add cache\n"
                         "changed_files: _none_\n"
                         "revert_proof: confirmed - restored\n"
                         "ab_verification: 5/5\n"
                         "worktree_removed: True  target_repo_unchanged: True\n")
        del result["proof_method"]
        result["first_bad_commit"]["changed_files"] = ["a.py", "b.py"]
        self.assertIn("changed_files: a.py, b.py\n", capture(CLI._emit, result, False)[1])
        self.assertEqual(capture(CLI._emit, {"status": "measured"}, False)[1], "status: measured\n")

    def test_cli_benchmark_defaults_forwarded_exactly(self):
        with mock.patch.object(CLI, "measure_ref", return_value={"status": "measured"}) as m:
            rc, out, err = capture(CLI.main, ["measure", "--bench-cmd", "bench", "--json"])
        self.assertEqual((rc, err), (0, ""))
        m.assert_called_once_with(".", "HEAD", "bench", mode="wall_ms", metric_key="metric", metric_regex=None,
                                  direction="higher_is_worse", warmup=1, samples=5, setup_cmd=None,
                                  overlay_paths=None, skip_exit_codes="125", timeout=120.0,
                                  timeout_as_bad=True, allow_commands=False)
        self.assertEqual(out, '{\n  "status": "measured"\n}\n')
        with mock.patch.object(CLI, "probe_perf_bisect", return_value={"status": "noisy_or_no_regression"}) as p:
            rc, _, _ = capture(CLI.main, ["bisect", "--bench-cmd", "bench", "--good-ref", "base", "--json"])
        self.assertEqual(rc, 0)
        args, kw = p.call_args
        self.assertEqual(args, (".", "bench"))
        expected = dict(good_ref="base", bad_ref="HEAD", mode="wall_ms", metric_key="metric", metric_regex=None,
                        direction="higher_is_worse", warmup=1, samples=5, setup_cmd=None, overlay_paths=None,
                        skip_exit_codes="125", timeout=120.0, timeout_as_bad=True, allow_commands=False,
                        extra_samples=3, threshold_pct=20.0, threshold_abs=0.0, noise_guard=True, max_commits=30,
                        verify_revert=True, min_abs_delta=0.0, max_samples=None, interleaved_ab=True, ab_pairs=None)
        if PAID:
            expected["memory_dir"] = None
        self.assertEqual(kw, expected)

    def test_cli_missing_file_errors_are_distinguished(self):
        argv = ["measure", "--bench-cmd", "bench"]
        cases = [
            (FileNotFoundError(2, "No such file or directory", "git"),
             "error: git was not found on PATH; PerfBisect needs git to read the repository history\n"),
            (FileNotFoundError(2, "No such file or directory", "bench"),
             "error: file system error: [Errno 2] No such file or directory: 'bench'\n"),
            (PermissionError(13, "Permission denied", "out"),
             "error: file system error: [Errno 13] Permission denied: 'out'\n"),
            (E.PerfBisectError("bad input"), "error: bad input\n"),
        ]
        for exc, message in cases:
            with self.subTest(exc=str(exc)), mock.patch.object(CLI, "measure_ref", side_effect=exc):
                self.assertEqual(capture(CLI.main, argv), (2, "", message))
        with mock.patch.object(CLI, "measure_ref", side_effect=KeyboardInterrupt):
            self.assertEqual(capture(CLI.main, argv), (130, "", "error: interrupted\n"))

    def test_annotation_files_fall_back_only_for_first_step(self):
        result = {"status": "proven",
                  "first_bad_commit": {"sha": "a" * 40, "changed_files": ["first.py", "second,x:y.py"]},
                  "regressions": [
                      {"sha": "a" * 40, "subject": "one", "delta_pct": 25},
                      {"sha": "b" * 40, "subject": "two"},
                      {"sha": "c" * 40, "subject": "three", "changed_files": []},
                      {"sha": "d" * 40, "short_sha": "custom", "subject": "four", "changed_files": ["last.py"],
                       "delta_pct": -5},
                  ]}
        self.assertEqual(CLI.github_annotations(result), [
            "::error file=first.py,title=perf-bisect regression step 1::Performance regression introduced by aaaaaaaaaa (one): +25.0%25 versus its parent",
            "::error file=second%2Cx%3Ay.py,title=perf-bisect regression step 1::Performance regression introduced by aaaaaaaaaa (one): +25.0%25 versus its parent",
            "::warning title=perf-bisect regression step 2::Performance regression introduced by bbbbbbbbbb (two)",
            "::warning title=perf-bisect regression step 3::Performance regression introduced by cccccccccc (three)",
            "::warning file=last.py,title=perf-bisect regression step 4::Performance regression introduced by custom (four): -5.0%25 versus its parent",
        ])
        self.assertEqual(CLI.github_annotations({"status": "noisy_or_no_regression"}), [])
        self.assertEqual(CLI.github_annotations({"status": "proven"}), [])
        self.assertEqual(CLI.github_annotations({"status": "proven", "first_bad_commit": {"sha": "e" * 40, "subject": None}}),
                         ["::error title=perf-bisect regression step 1::Performance regression introduced by eeeeeeeeee ()"])

    def test_cli_bisect_exit_codes(self):
        for status in ("proven", "noisy_or_no_regression", "inconclusive", "unknown_ref"):
            for flags in ([], ["--fail-on-regression"], ["--exit-codes", "ci"]):
                with self.subTest(status=status, flags=flags):
                    with mock.patch.object(CLI, "probe_perf_bisect", return_value={"status": status}):
                        rc, out, err = capture(CLI.main, ["bisect", "--bench-cmd", "b", "--good-ref", "g"] + flags)
                    if flags == ["--exit-codes", "ci"]:
                        want = {"proven": 1, "noisy_or_no_regression": 0, "inconclusive": 3, "unknown_ref": 2}[status]
                    elif flags and status == "proven":
                        want = 1
                    else:
                        want = 0 if status in ("proven", "noisy_or_no_regression") else 1
                    self.assertEqual((rc, out, err), (want, "status: %s\n" % status, ""))

    def test_cli_handles_no_command(self):
        rc, out, err = capture(CLI.main, [])
        self.assertEqual((rc, err), (0, ""))
        self.assertTrue(out.startswith("usage: perf-bisect"))

    def test_measure_failure_exits_one(self):
        with mock.patch.object(CLI, "measure_ref", return_value={"status": "unknown_ref"}):
            self.assertEqual(capture(CLI.main, ["measure", "--bench-cmd", "b"]), (1, "status: unknown_ref\n", ""))
        with mock.patch.object(CLI, "probe_perf_bisect", return_value={"status": "proven", "first_bad_commit": {"sha": "f" * 40, "changed_files": []}}):
            rc, out, err = capture(CLI.main, ["bisect", "--bench-cmd", "b", "--good-ref", "g", "--github-annotations"])
        self.assertEqual(rc, 0)
        self.assertEqual(out.splitlines()[-1], "::error title=perf-bisect regression step 1::Performance regression introduced by ffffffffff ()")


class GitAndProbeBehavior(unittest.TestCase):
    def test_git_error_reports_subcommand_and_truncates_stderr(self):
        p = subprocess.CompletedProcess(["git"], 3, b"ignored", (" " + "x" * 310 + " ").encode())
        with mock.patch.object(E.subprocess, "run", return_value=p) as run:
            with self.assertRaises(E.PerfBisectError) as cm:
                E._git("/repo", ["rev-list", "--count", "a..b"])
        self.assertEqual(str(cm.exception), "git rev-list --count failed: " + "x" * 300)
        self.assertEqual(run.call_args[0][0], ["git", "--no-pager", "-C", "/repo", "rev-list", "--count", "a..b"])
        with mock.patch.object(E.subprocess, "run", return_value=p):
            self.assertEqual(E._git("/repo", ["status"], check=False).returncode, 3)
            self.assertEqual(E._git("/repo", ["show"], check=False, binary=True).stdout, b"ignored")

    def test_history_first_parent_and_merged_branches(self):
        def fake(count_rc=0, full="bad side base\n", first="bad other base2\n"):
            calls = []
            def git(repo, args, check=True, **kw):
                calls.append(list(args))
                if args == ["rev-list", "--first-parent", "bad"]:
                    return subprocess.CompletedProcess(args, 0, first, "")
                if args[:2] == ["rev-list", "--count"]:
                    return subprocess.CompletedProcess(args, count_rc, "2\n", "")
                if args == ["rev-list", "bad"]:
                    return subprocess.CompletedProcess(args, 0, full, "")
                self.assertEqual(args, ["rev-list", "--first-parent", "--reverse", git.good + "..bad"])
                return subprocess.CompletedProcess(args, 0, "mid bad\n", "")
            return git, calls

        for count_rc, full, good, want, ncalls in [
            (0, "bad side base\n", "side", ["mid", "bad"], 4),
            (1, "bad side base\n", "side", None, 2),
            (128, "bad side base\n", "side", None, 2),
            (0, "bad other\n", "side", None, 3),
            (0, "", "other", ["mid", "bad"], 2),
        ]:
            with self.subTest(count_rc=count_rc, full=full, good=good):
                git, calls = fake(count_rc, full)
                git.good = good
                with mock.patch.object(E, "_git", side_effect=git):
                    self.assertEqual(E._history("/repo", good, "bad"), want)
                self.assertEqual(len(calls), ncalls)

    def probe(self, **kw):
        with contextlib.ExitStack() as st:
            for name, value in [("_is_git_repo", True), ("_is_shallow", False),
                                ("_worktrees", ["/repo"]), ("repo_fingerprint", {"head": "b"})]:
                st.enter_context(mock.patch.object(E, name, return_value=value))
            st.enter_context(mock.patch.object(E, "_resolve", side_effect=lambda repo, ref: {"good": "a", "HEAD": "b"}.get(ref)))
            st.enter_context(mock.patch.object(E, "_history", return_value=["m", "b"]))
            wt = st.enter_context(mock.patch.object(E, "_Worktree"))
            wt.return_value.path = "/wt"
            wt.return_value.removed.return_value = True
            inner = st.enter_context(mock.patch.object(E, "_bisect_in_worktree"))
            result = E.probe_perf_bisect("/repo", "bench", good_ref="good", allow_commands=True, **kw)
        return result, inner

    def test_probe_defaults_and_optional_ab_pairs(self):
        for value, want in [(None, None), (0, None), (1, 1), (4, 4), ("3", 3)]:
            with self.subTest(value=value):
                result, inner = self.probe(ab_pairs=value)
                opts = inner.call_args[0][-1]
                self.assertEqual(opts, {"min_abs_delta": 0.0, "interleaved_ab": True, "ab_pairs": want, "memory_dir": None})
                self.assertEqual(result["cleanup"], {"worktree_removed": True, "target_repo_unchanged": True,
                                 "worktrees_before": ["/repo"], "worktrees_after": ["/repo"],
                                 "head_before": "b", "head_after": "b"})
                self.assertEqual(result["total_commits_in_range"], 2)
                self.assertEqual((result["good_sha"], result["bad_sha"]), ("a", "b"))
        for value in (-1, "many"):
            with self.subTest(value=value), self.assertRaises(E.PerfBisectError):
                self.probe(ab_pairs=value)

    def test_probe_range_limit_boundary(self):
        result, inner = self.probe(max_commits=2, cmd_timeout=7)
        self.assertEqual(inner.call_count, 1)
        self.assertEqual(inner.call_args[0][2], ["a", "m", "b"])
        self.assertEqual(inner.call_args[0][6].timeout, 7)
        result, inner = self.probe(max_commits=1)
        self.assertEqual(inner.call_count, 0)
        self.assertEqual(result["status"], "range_exceeds_max_commits")
        with self.assertRaises(E.PerfBisectError) as cm:
            self.probe(max_commits=0)
        self.assertEqual(str(cm.exception), "max_commits must be 1 or more (got 0)")


class BisectBehavior(unittest.TestCase):
    def test_timeout_record_exact(self):
        spec = E.BenchSpec("bench", timeout=2.5)
        rec = {"sha": "abc"}
        self.assertIs(E._timed_out_record(rec, spec), rec)
        self.assertEqual(rec, {"sha": "abc", "measurable": True, "timed_out": True, "median": None,
                               "samples": [], "n": 0, "extra_samples_taken": 0,
                               "timeout_note": "bench_cmd timed out after 2.5s; treated as regressed (timeout_as_bad)"})

    def test_bisect_steps_exact_with_skipped_middle(self):
        seq, r = bisect_values([100, 100, 100, 300, 300, 300, 300], missing=(3,))
        self.assertEqual(r["status"], "ambiguous_range")
        steps = [{k: s[k] for k in ("short_sha", "subject", "result")} for s in r["bisect_steps"]]
        self.assertEqual(steps, [
            {"short_sha": seq[3][:10], "subject": "change 3", "result": "skipped"},
            {"short_sha": seq[4][:10], "subject": "change 4", "result": "regressed"},
            {"short_sha": seq[2][:10], "subject": "change 2", "result": "fast"},
        ])
        self.assertEqual(r["bisect_steps"][0], {"sha": seq[3], "short_sha": seq[3][:10], "subject": "change 3",
                                                "result": "skipped", "reason": "unavailable"})
        self.assertEqual(r["cutoff"], 200.0)
        self.assertEqual(r["ambiguous_band"], [170.0, 230.0])
        self.assertEqual(list(r["measurements"]), [seq[i] for i in (0, 2, 3, 4, 6)])

    def test_bisect_single_regression_and_no_regression(self):
        seq, r = bisect_values([100, 100, 100, 300, 300, 300, 300])
        self.assertEqual([(s["sha"], s["short_sha"], s["result"], s["median"], s["samples"]) for s in r["bisect_steps"]],
                         [(seq[i], seq[i][:10], "regressed" if i >= 3 else "fast",
                           300.0 if i >= 3 else 100.0, 3) for i in (3, 1, 2)])
        self.assertEqual(r["first_bad_commit"]["sha"], seq[3])
        _, same = bisect_values([100, 100, 100])
        self.assertEqual(same["status"], "noisy_or_no_regression")
        self.assertEqual(same["bisect_steps"], [])

    def test_bisect_endpoint_failures(self):
        seq, r = bisect_values([100, 200, 300], missing=(0,))
        self.assertEqual((r["status"], r["summary"]),
                         ("endpoint_unmeasurable", "good_ref (%s) could not be measured: unavailable" % seq[0][:10]))
        seq, r = bisect_values([100, 200, 300], missing=(2,))
        self.assertEqual((r["status"], r["summary"]),
                         ("endpoint_unmeasurable", "bad_ref (%s) could not be measured: unavailable" % seq[2][:10]))
        seq, r = bisect_values([100, 200, 300], timeouts=(0,))
        self.assertEqual((r["status"], r["summary"]),
                         ("endpoint_unmeasurable", "good_ref (%s) timed out after 120.0s; no fast baseline to compare against." % seq[0][:10]))
        seq, r = bisect_values([100, 100, 300, 300], timeouts=(3,))
        self.assertEqual(r["cutoff"], 120.0)
        self.assertEqual(r["ambiguous_band"], [114.0, 126.0])

    def later(self, values, start=0):
        seq = seq_of(len(values))
        calls = []
        def measure(i, label):
            self.assertTrue(0 <= i < len(seq), "measured outside the range: %r" % i)
            self.assertEqual(label, "multi_regression_scan")
            calls.append(i)
            v = values[i]
            if v is None:
                return {"measurable": False}
            if v == "timeout":
                return {"measurable": True, "timed_out": True, "median": None}
            return record(seq[i], v)
        found = E._later_regression_steps(measure, seq, start, {}, "higher_is_worse", 20.0, 0.0, True, 0.0)
        return found, calls

    def test_later_regressions_with_unmeasurable_runs(self):
        self.assertEqual(self.later([100, 200, 300])[0], [1, 2])
        found, calls = self.later([None, None, None, None])
        self.assertEqual(found, [])
        self.assertEqual(calls, [0, 1, 2, 3])
        found, calls = self.later([100, None, None]) 
        self.assertEqual((found, set(calls)), ([], {0, 1, 2}))
        found, _ = self.later([None, 100, None, 200, None])
        self.assertEqual(found, [3])
        self.assertEqual(self.later([100, 100, 200], start=2), ([], []))
        self.assertEqual(self.later([100, "timeout", "timeout"])[0], [1])
        self.assertEqual(self.later(["timeout", 100, 200])[0], [])


class StatisticsAndReverts(unittest.TestCase):
    def test_mann_whitney_exact_distributions(self):
        self.assertEqual(E._exact_mwu_counts(0, 0), [1])
        self.assertEqual(E._exact_mwu_counts(1, 1), [1, 1])
        self.assertEqual(E._exact_mwu_counts(2, 2), [1, 1, 2, 1, 1])
        self.assertEqual(E._exact_mwu_counts(2, 3), [1, 1, 2, 2, 2, 1, 1])
        self.assertEqual(E._exact_mwu_counts(0, 3), [1])

    def revert(self, returncode, stdout, stderr, unmerged="", parents=("p",), bad="bad"):
        calls = []
        def git(wt, args, check=True, **kw):
            calls.append(list(args))
            self.assertIs(check, False, "revert probing must not raise on git failure: %r" % (args,))
            if args[:2] == ["revert", "--no-commit"]:
                return subprocess.CompletedProcess(args, returncode, stdout, stderr)
            if args[0] == "diff":
                return subprocess.CompletedProcess(args, 0, unmerged, "")
            return subprocess.CompletedProcess(args, 0, "", "")
        spec = E.BenchSpec("bench", mode="metric_json", warmup=0, samples=3)
        first = "0123456789abcdef"
        with mock.patch.object(E, "_git", side_effect=git), \
             mock.patch.object(E, "_reset_worktree"), \
             mock.patch.object(E, "commit_parents", return_value=list(parents)), \
             mock.patch.object(E, "_revert_on_culprit", return_value={"status": "not_confirmed", "summary": "no change"}) as fallback:
            res = E._counterfactual_revert("/wt", first, bad if bad != "same" else first, "bad_ref", spec, [],
                                           200.0, (170.0, 230.0), 100.0, record("bad", 300))
        return res, calls, fallback

    def test_revert_failure_preserves_stdout_diagnostics(self):
        res, calls, fallback = self.revert(1, "CONFLICT on output", None, parents=("p1", "p2"))
        self.assertEqual(res, {
            "reverted_sha": "0123456789abcdef", "is_merge_commit": True, "mainline_parent": 1,
            "status": "conflict", "conflicting_files": [], "revert_stderr": "CONFLICT on output",
            "summary": "Reverting 0123456789 on bad_ref conflicted on unknown files; revert proof inconclusive. "
                       "Fallback on the culprit commit: no change",
            "culprit_revert": {"status": "not_confirmed", "summary": "no change"}})
        self.assertEqual(calls, [
            ["revert", "--no-commit", "-m", "1", "0123456789abcdef"],
            ["diff", "--name-only", "--diff-filter=U"],
            ["revert", "--abort"],
            ["reset", "--hard", "--quiet", "bad"],
            ["clean", "-ffdxq"]])
        self.assertEqual(fallback.call_count, 1)

        res, _, fallback = self.revert(1, "stdout text", "stderr text; ", bad="same")
        self.assertEqual(res, {"reverted_sha": "0123456789abcdef", "is_merge_commit": False,
                               "status": "revert_failed", "conflicting_files": [],
                               "revert_stderr": "stderr text; stdout text",
                               "summary": "Reverting 0123456789 on bad_ref could not be applied: stderr text; stdout text"})
        fallback.assert_not_called()
        res, _, _ = self.revert(0, "", "", unmerged=" a.py\n\n b.py\n", bad="same")
        self.assertEqual((res["status"], res["conflicting_files"], res["revert_stderr"]),
                         ("conflict", ["a.py", "b.py"], ""))

    def test_later_scan_stops_when_adjacent_commits_bracket_step(self):
        # Two neighboring commits need no further inner measurements after locating them.
        found, calls = BisectBehavior.later(self, [100, 300])
        self.assertEqual(found, [1])
        self.assertEqual(calls, [0, 0, 1, 1, 1, 1])


class SetupBehavior(unittest.TestCase):
    def test_setup_failure_reports_last_nonempty_error_line(self):
        from types import SimpleNamespace
        spec = E.BenchSpec("bench", setup_cmd="setup", timeout=9)
        rr = SimpleNamespace(code=4, err="first line\nsecond line\n  last error  \n \n", timed_out=False)
        with mock.patch.object(E, "_reset_worktree") as reset, \
             mock.patch.object(E, "_apply_overlay") as apply, \
             mock.patch.object(E, "_run_once", return_value=rr) as run:
            self.assertEqual(E._prepare("/wt", "sha", [], spec),
                             (False, "setup_cmd failed (exit 4): last error", 4))
            reset.assert_called_once_with("/wt", "sha")
            apply.assert_not_called()
            run.assert_called_once_with("/wt", ["setup"], 9.0)
            rr.err = "x" * 205
            rr.timed_out = True
            self.assertEqual(E._prepare("/wt", "sha", [{"path": "b"}], spec),
                             (False, "setup_cmd timed out: " + "x" * 200, 4))
            apply.assert_called_once_with("/wt", [{"path": "b"}])
            rr.err = ""
            rr.timed_out = False
            self.assertEqual(E._prepare("/wt", "sha", [], spec), (False, "setup_cmd failed (exit 4)", 4))
            rr.code = 0
            self.assertEqual(E._prepare("/wt", "sha", [], spec), (True, "", 0))


class CollectionBehavior(unittest.TestCase):
    def run_result(self, code=0, out='{"metric": 5}', err="", wall=12.5, timed_out=False, rss=100):
        from types import SimpleNamespace
        return SimpleNamespace(code=code, out=out, err=err, wall_ms=wall, timed_out=timed_out, max_rss_kb=rss)

    def test_collection_modes_and_failures(self):
        r = self.run_result
        cases = [
            ("wall_ms", [r(wall=2.0), r(wall=3.0)], ([2.0, 3.0], None)),
            ("max_rss_kb", [r(rss=100), r(rss=120)], ([100.0, 120.0], None)),
            ("max_rss_kb", [r(rss=None)], ([], {"reason": "peak RSS unavailable from wait4", "exit_code": 0, "skip_code": False})),
            ("metric_json", [r(), r(out='{"metric": "7.5"}')], ([5.0, 7.5], None)),
            ("metric_json", [r(out='{"metric": "nan"}')], ([], {"reason": "metric extraction failed: non-finite metric", "exit_code": 0, "skip_code": False})),
            ("metric_json", [r(out="nothing")], ([], {"reason": "metric extraction failed: no JSON object line found in stdout", "exit_code": 0, "skip_code": False})),
            ("wall_ms", [r(code=125, err="first\n second \n last \n")], ([], {"reason": "bench_cmd exit 125 (skip exit code): last", "exit_code": 125, "skip_code": True})),
            ("wall_ms", [r(), r(code=2, out="a\n" + "z" * 210)], ([12.5], {"reason": "bench_cmd exit 2: " + "z" * 200, "exit_code": 2, "skip_code": False})),
            ("wall_ms", [r(timed_out=True)], ([], {"reason": "bench_cmd timed out after 3.0s", "exit_code": None, "skip_code": False, "timed_out": True})),
        ]
        for mode, runs, expected in cases:
            with self.subTest(mode=mode, expected=expected):
                spec = E.BenchSpec("bench", mode=mode, timeout=3)
                with mock.patch.object(E, "_run_once", side_effect=runs) as m:
                    self.assertEqual(E._collect("/wt", spec, len(runs), True), expected)
                self.assertEqual(m.call_args_list, [mock.call("/wt", ["bench"], 3.0)] * len(runs))
        with mock.patch.object(E, "_run_once", return_value=r()) as m:
            self.assertEqual(E._collect("/wt", E.BenchSpec("bench"), 2, False), ([], None))
            self.assertEqual(m.call_count, 2)

    def checkout(self, collected, **kw):
        sha = "0123456789abcdef0123"
        spec = E.BenchSpec("bench", mode="metric_json", timeout=3, **kw)
        with mock.patch.object(E, "commit_subject", return_value="subject"), \
             mock.patch.object(E, "_prepare", return_value=(True, "", 0)), \
             mock.patch.object(E, "_collect", side_effect=collected) as collect:
            rec = E.measure_checkout("/wt", sha, [], spec, "label")
        return rec, collect, spec

    def test_checkout_warmup_and_additional_samples(self):
        rec, collect, spec = self.checkout([([], None), ([10.0, 20.0, 30.0, 40.0], None)])
        self.assertEqual(collect.call_args_list, [
            mock.call("/wt", spec, 1, record=False), mock.call("/wt", spec, 5, record=True)])
        self.assertEqual(rec, {"sha": "0123456789abcdef0123", "short_sha": "0123456789", "label": "label",
                               "subject": "subject", "median": 25.0, "mean": 25.0, "min": 10.0, "max": 40.0,
                               "iqr": 15.0, "p25": 17.5, "p75": 32.5, "mad": 10.0,
                               "samples": [10.0, 20.0, 30.0, 40.0], "n": 4,
                               "measurable": True, "extra_samples_taken": 0, "timed_out": False})
        with mock.patch.object(E, "_collect", return_value=([50.0], None)) as c:
            self.assertIsNone(E.add_samples("/wt", rec, spec, 0))
            self.assertIsNone(E.add_samples("/wt", rec, spec, -1))
            c.assert_not_called()
            self.assertIsNone(E.add_samples("/wt", rec, spec, 1))
            c.assert_called_once_with("/wt", spec, 1, record=True)
        self.assertEqual((rec["samples"], rec["n"], rec["median"], rec["extra_samples_taken"]),
                         ([10.0, 20.0, 30.0, 40.0, 50.0], 5, 30.0, 1))
        with mock.patch.object(E, "_collect", return_value=([], {"reason": "failed"})):
            before = dict(rec)
            self.assertEqual(E.add_samples("/wt", rec, spec, 1), "failed")
            self.assertEqual(rec, before)
        with mock.patch.object(E, "_collect", return_value=([], {"reason": "timeout", "timed_out": True})) as c:
            self.assertIsNone(E.add_samples("/wt", rec, spec, 1))
            self.assertEqual((rec["timed_out"], rec["median"]), (True, None))
            c.reset_mock()
            self.assertIsNone(E.add_samples("/wt", rec, spec, 1))
            c.assert_not_called()

    def test_checkout_warmup_and_sample_failures(self):
        timeout = {"reason": "timeout", "exit_code": None, "skip_code": False, "timed_out": True}
        failure = {"reason": "bad exit", "exit_code": 7, "skip_code": False}
        for as_bad in (True, False):
            for phase in ("warmup", "samples"):
                for fail in (timeout, failure):
                    with self.subTest(as_bad=as_bad, phase=phase, fail=fail["reason"]):
                        collected = [([], fail)] if phase == "warmup" else [([], None), ([], fail)]
                        rec, c, spec = self.checkout(collected, timeout_as_bad=as_bad)
                        self.assertEqual(c.call_count, len(collected))
                        if fail is timeout and as_bad:
                            self.assertEqual((rec["measurable"], rec["timed_out"], rec["median"]), (True, True, None))
                        else:
                            self.assertEqual((rec["measurable"], rec["skip_reason"], rec["exit_code"], rec["timed_out"]),
                                             (False, ("warmup: " if phase == "warmup" else "") + fail["reason"],
                                              fail["exit_code"], fail is timeout))

    def test_overlay_loading_and_application(self):
        import tempfile
        def load(stdout, rc=0, data=b"content"):
            responses = [subprocess.CompletedProcess([], rc, stdout, ""), subprocess.CompletedProcess([], 0, data, b"")]
            with mock.patch.object(E, "_git", side_effect=responses) as g:
                out = E._load_overlay("/repo", "0123456789abcdef", ["dir/bench"])
            return out, g.call_args_list
        out, calls = load("100755 blob abc\tdir/bench\x00")
        self.assertEqual(out, [{"path": "dir/bench", "mode": "100755", "data": b"content"}])
        self.assertEqual(calls, [
            mock.call("/repo", ["ls-tree", "-z", "0123456789abcdef", "--", "dir/bench"], check=False),
            mock.call("/repo", ["show", "0123456789abcdef:dir/bench"], binary=True)])
        for stdout, rc in [("", 0), ("100644 blob abc\tdir/bench\x00", 1)]:
            with self.assertRaisesRegex(E.PerfBisectError, "does not exist in bad_ref 0123456789$"):
                load(stdout, rc)
        for meta in ("040000 tree abc", "100664 blob abc", "bad"):
            with self.assertRaisesRegex(E.PerfBisectError, "is not a regular file"):
                load(meta + "\tdir/bench\x00")
        with tempfile.TemporaryDirectory() as wt:
            files = [out[0], {"path": "link", "mode": "120000", "data": b"dir/bench"},
                     {"path": "plain", "mode": "100644", "data": b"plain"}]
            os.mkdir(os.path.join(wt, "plain"))
            self.assertEqual(E._apply_overlay(wt, files, only=[]), [])
            self.assertEqual(E._apply_overlay(wt, files), ["dir/bench", "link", "plain"])
            self.assertEqual(os.stat(os.path.join(wt, "dir/bench")).st_mode & 0o777, 0o755)
            self.assertEqual(os.stat(os.path.join(wt, "plain")).st_mode & 0o777, 0o644)
            self.assertEqual(os.readlink(os.path.join(wt, "link")), "dir/bench")
            self.assertEqual(E._apply_overlay(wt, [{"path": "link", "mode": "100644", "data": b"new"}]), ["link"])
            self.assertFalse(os.path.islink(os.path.join(wt, "link")))
            with open(os.path.join(wt, "dir/bench"), "rb") as f:
                self.assertEqual(f.read(), b"content")

    def test_exact_statistical_values(self):
        self.assertEqual(E.mann_whitney_u([], [1]), {"u": None, "p_value": None, "method": "insufficient_samples", "n1": 0, "n2": 1})
        self.assertEqual(E.mann_whitney_u([1, 2, 3], [4, 5, 6]),
                         {"u": 0.0, "u1": 0.0, "p_value": 0.1, "method": "exact", "n1": 3, "n2": 3, "ties": False})
        self.assertEqual(E.mann_whitney_u([1, 3, 5], [2, 4, 6])["p_value"], 0.7)
        self.assertEqual(E.mann_whitney_u([2, 2], [2, 2])["p_value"], 1.0)
        tied = E.mann_whitney_u([1, 1, 2], [2, 3, 3])
        self.assertEqual(tied["method"], "normal_tie_corrected")
        self.assertEqual(tied["u1"], 0.5)
        import math
        var = 9 / 12.0 * (7 - 18 / 30.0)
        self.assertAlmostEqual(tied["p_value"], math.erfc((3.5 / math.sqrt(var)) / math.sqrt(2.0)), places=12)
        self.assertIsNone(E.cliffs_delta([], [1]))
        self.assertEqual(E.cliffs_delta([1, 2], [1, 2, 3, 4]), 0.5)
        self.assertEqual(E.compare_samples([3, 4], [1, 2], "lower_is_worse")["cliffs_delta_b_worse"], 1.0)
        self.assertFalse(E.compare_samples([], [1], "higher_is_worse")["significant_0_05"])

    def test_overlap_and_classification_boundaries(self):
        self.assertTrue(E._overlap(1, 2, 2, 3))
        self.assertTrue(E._overlap(2, 3, 1, 2))
        self.assertFalse(E._overlap(1, 2, 3, 4))
        self.assertFalse(E._overlap(3, 4, 1, 2))
        for direction, values in [("higher_is_worse", ["fast", "regressed", "regressed"]),
                                  ("lower_is_worse", ["regressed", "regressed", "fast"])]:
            self.assertEqual([E.classify(x, 10, direction) for x in (9, 10, 11)], values)
        self.assertEqual(E._json_safe({"a": (float("inf"), float("-inf"), float("nan"), 2.5), "b": "x"}),
                         {"a": ["inf", "-inf", None, 2.5], "b": "x"})
        good = E.summarize_samples([100, 100, 100])
        bad = E.summarize_samples([120, 120, 120])
        s = E.separation_check(good, bad, "higher_is_worse", 20.0, 20.0, True, 20.0)
        self.assertTrue(s["separated"])
        self.assertEqual((s["delta_abs"], s["delta_pct"], s["reasons"]), (20.0, 20.0, []))
        s = E.separation_check(good, E.summarize_samples([119, 119, 119]), "higher_is_worse", 20.0, 20.0, True, 20.0)
        self.assertFalse(s["separated"])
        self.assertEqual(s["reasons"], [
            "regression 19.00% is below threshold_pct 20.00%",
            "regression 19 is below threshold_abs 20",
            "regression 19 is below min_abs_delta 20 (absolute floor)"])


class SignalBehavior(unittest.TestCase):
    def test_signal_cleanup_chains_previous_handlers(self):
        import signal
        for previous in (signal.SIG_DFL, signal.SIG_IGN, "custom"):
            with self.subTest(previous=str(previous)):
                custom = mock.Mock()
                prev = custom if previous == "custom" else previous
                installed = {}
                def install(sig, handler):
                    installed[sig] = handler
                with mock.patch.object(E, "_SIGNALS_INSTALLED", False), \
                     mock.patch.object(E.signal, "getsignal", return_value=prev), \
                     mock.patch.object(E.signal, "signal", side_effect=install), \
                     mock.patch.object(E.os, "kill") as kill, \
                     mock.patch.object(E, "_cleanup_live_worktrees") as cleanup:
                    E._install_signal_cleanup()
                    handler = installed[signal.SIGTERM]
                    handler(signal.SIGTERM, None)
                    cleanup.assert_called_once_with()
                    if previous == "custom":
                        custom.assert_called_once_with(signal.SIGTERM, None)
                        kill.assert_not_called()
                    else:
                        self.assertEqual(installed[signal.SIGTERM], signal.SIG_DFL)
                        kill.assert_called_once_with(os.getpid(), signal.SIGTERM)


class WorktreeBehavior(unittest.TestCase):
    def test_worktree_removed_even_when_creation_fails(self):
        calls = []
        def git(repo, args, check=True, **kw):
            calls.append(list(args))
            if args[:2] == ["worktree", "add"]:
                os.mkdir(args[-2])
                raise E.PerfBisectError("cannot add")
            return subprocess.CompletedProcess(args, 0, "", "")
        with mock.patch.object(E, "_install_signal_cleanup"), \
             mock.patch.object(E, "_git", side_effect=git), \
             mock.patch.object(E, "_worktrees", return_value=[]):
            w = E._Worktree("/repo", "sha")
            with self.assertRaisesRegex(E.PerfBisectError, "cannot add"):
                w.__enter__()
            self.assertTrue(w.removed())
            self.assertNotIn(w, E._LIVE_WORKTREES)
        self.assertEqual(calls[-1], ["worktree", "prune"])

    def test_worktree_success_removes_registered_worktree(self):
        with mock.patch.object(E, "_install_signal_cleanup"), \
             mock.patch.object(E, "_git") as git, \
             mock.patch.object(E, "_worktrees", return_value=[]):
            with E._Worktree("/repo", "sha") as w:
                os.mkdir(w.path)
                self.assertIn(w, E._LIVE_WORKTREES)
                self.assertFalse(w.removed())
            self.assertTrue(w.removed())
            self.assertEqual(git.call_args_list, [
                mock.call("/repo", ["worktree", "add", "--detach", "--quiet", w.path, "sha"]),
                mock.call("/repo", ["worktree", "remove", "--force", w.path], check=False),
                mock.call("/repo", ["worktree", "prune"], check=False)])


class ValidationBoundaries(unittest.TestCase):
    def test_numeric_and_path_validation(self):
        self.assertEqual(E._check_count("samples", "1", 1), 1)
        self.assertEqual(E._check_count("samples", E.MAX_RUNS_PER_COMMIT, 1), E.MAX_RUNS_PER_COMMIT)
        for value, message in [
            (0, "samples must be 1 or more (got 0)"),
            (None, "samples must be an integer, got None"),
            (float("inf"), "samples must be an integer, got inf"),
            (E.MAX_RUNS_PER_COMMIT + 1, "samples must be at most %d (got %d)" % (E.MAX_RUNS_PER_COMMIT, E.MAX_RUNS_PER_COMMIT + 1)),
        ]:
            with self.subTest(value=value), self.assertRaises(E.PerfBisectError) as cm:
                E._check_count("samples", value, 1)
            self.assertEqual(str(cm.exception), message)
        self.assertEqual([E._check_finite_nonneg("t", x) for x in (None, 0, "2.5")], [0.0, 0.0, 2.5])
        for bad in (-0.1, float("nan"), float("inf"), "bad"):
            with self.subTest(bad=bad), self.assertRaises(E.PerfBisectError):
                E._check_finite_nonneg("t", bad)
        self.assertEqual(E.normalize_overlay_paths(" ./a//b.py, a\\b.py, ,c.py "), ["a/b.py", "c.py"])
        for bad in ("/a", "C:/a", "../a", ".", ".git/config", "a\x00b"):
            with self.subTest(bad=bad), self.assertRaises(E.PerfBisectError):
                E.normalize_overlay_paths([bad])

    def test_metric_extraction_uses_last_complete_record(self):
        import re
        self.assertEqual(E._extract_metric("metric_json", '{"metric": 1}\n{"metric": 9}\n{bad}\n[]', "metric", None), (9.0, ""))
        self.assertEqual(E._extract_metric("metric_json", '{"other": 1}', "metric", None),
                         (None, "JSON object has no key 'metric'"))
        self.assertEqual(E._extract_metric("metric_json", '{"metric": []}', "metric", None),
                         (None, "metric 'metric' is not numeric: []"))
        rx = re.compile(r"M=(\S+)")
        self.assertEqual(E._extract_metric("metric_regex", "M=1 M=3.5", "metric", rx), (3.5, ""))
        self.assertEqual(E._extract_metric("metric_regex", "M=bad", "metric", rx), (None, "metric_regex group 1 is not a number"))
        self.assertEqual(E._extract_metric("metric_regex", "", "metric", rx), (None, "metric_regex did not match stdout"))
        self.assertEqual(E._percentile([4], 0.9), 4.0)
        self.assertEqual([E._percentile([0, 10, 30], q) for q in (0, 0.25, 0.75, 1)], [0.0, 5.0, 20.0, 30.0])
        with self.assertRaisesRegex(ValueError, "empty"):
            E._percentile([], 0.5)



class MultiRegressionExact(unittest.TestCase):
    def test_earlier_smaller_regression_has_exact_fields(self):
        seq, r = bisect_values([100, 130, 130, 130, 1000, 1000, 1000, 1000])
        self.assertEqual(r["first_bad_commit"]["sha"], seq[1])
        self.assertEqual(r["multi_regression"]["bisect_culprit_sha"], seq[4])
        self.assertEqual([x["sha"] for x in r["regressions"]], [seq[1], seq[4]])
        first = r["measurements"][seq[1]]
        self.assertEqual((first["classification"], first["in_ambiguous_band"]), ("regressed", False))
        self.assertEqual(r["regressions"][0], {
            "sha": seq[1], "short_sha": seq[1][:10], "subject": "subject 01", "previous_sha": seq[0],
            "median": 130.0, "previous_median": 100.0, "delta_abs": 30.0, "delta_pct": 30.0})
        self.assertEqual(r["regression_count"], 2)
        self.assertEqual(r["commits_in_sequence"], 8)

    def test_earlier_regression_found_by_scan_inside_ambiguous_band(self):
        for value, ambiguous in [(700, True), (150, False)]:
            def scanned(repo, measure, seq_, good, bad_idx, skipped, *args):
                measure(0, "multi_regression_scan")
                measure(2, "multi_regression_scan")
                measure(1, "multi_regression_scan")
                cache_record = measure(2, "multi_regression_scan")
                cache_record.update(E.summarize_samples([value, value, value]))
                cache_record.pop("classification", None)
                cache_record.pop("in_ambiguous_band", None)
                return 2, []
            with self.subTest(value=value), mock.patch.object(E, "_multi_regression_scan", side_effect=scanned) as scan:
                seq, r = bisect_values([100, 100, 100, 1300, 1300, 1300, 1300])
                scan.assert_called_once()
                self.assertEqual(r["first_bad_commit"]["sha"], seq[2])
                self.assertEqual(r["measurements"][seq[2]]["in_ambiguous_band"], ambiguous)
                self.assertEqual(r["measurements"][seq[2]]["classification"], "regressed")

    def test_ambiguous_boundary_lists_all_candidates(self):
        seq, r = bisect_values([100, 100, 100, 300, 300, 300, 300], missing=(3,))
        self.assertEqual(r["status"], "ambiguous_range")
        self.assertEqual(r["candidates"], seq[3:5])
        self.assertEqual(r["last_good_sha"], seq[2])
        self.assertEqual(r["skipped_commits"], [{"sha": seq[3], "short_sha": seq[3][:10],
                         "subject": "subject 03", "reason": "unavailable"}])
        self.assertIsNone(r["first_bad_commit"])

    def test_single_regression_exact_summary(self):
        seq, r = bisect_values([100, 300])
        self.assertEqual(r["status"], "proven")
        self.assertEqual(r["parent_sha"], seq[0])
        self.assertEqual(r["first_bad_delta"], {"delta_abs": 200.0, "delta_pct": 200.0})
        self.assertEqual(r["summary"], "First regressed commit %s (change 01): median 300 vs good 100 (+200.0%%)." % seq[1][:10])
        self.assertEqual(r["bisect_step_count"], 0)
        self.assertEqual((r["commits_measured"], r["commits_in_sequence"]), (2, 2))

    def test_later_scan_searches_right_when_left_side_is_unmeasurable(self):
        helper = BisectBehavior()
        found, calls = helper.later([100, None, None, 200, 200])
        self.assertEqual(found, [3])
        found, calls = helper.later([100, None, 200])
        self.assertEqual(found, [2])
        found, calls = helper.later([100, None, None, None, 200])
        self.assertEqual(found, [4])


class ResamplingAndABExact(unittest.TestCase):
    def run_borderline(self, extra):
        seq = seq_of(3)
        calls = []
        def measure(wt, sha, overlay, spec, label=""):
            i = seq.index(sha)
            return record(sha, [100, 200, 300][i], extra_samples_taken=0)
        def add(wt, rec, spec, count):
            calls.append(count)
            rec.update(E.summarize_samples([300] * (rec["n"] + count)))
            rec["extra_samples_taken"] = rec.get("extra_samples_taken", 0) + count
            return None
        result = {"measurements": {}, "bisect_steps": [], "skipped_commits": [], "first_bad_commit": None}
        spec = E.BenchSpec("bench", mode="metric_json", warmup=0, samples=3, extra_samples=extra)
        with mock.patch.object(E, "measure_checkout", side_effect=measure), \
             mock.patch.object(E, "add_samples", side_effect=add), \
             mock.patch.object(E, "commit_subject", return_value="subject"), \
             mock.patch.object(E, "commit_info", side_effect=lambda repo, sha: {"sha": sha, "subject": "subject"}):
            E._bisect_in_worktree("/repo", "/wt", seq, "good", "bad", seq[-1], spec, [], result,
                                  20.0, 0.0, True, False, {"interleaved_ab": False})
        return seq, result, calls

    def test_borderline_commit_is_resampled_only_when_enabled(self):
        seq, r, calls = self.run_borderline(2)
        self.assertEqual(calls, [2])
        step = r["bisect_steps"][0]
        self.assertEqual((step["sha"], step["result"], step["median"], step["samples"], step["resampled"]),
                         (seq[1], "regressed", 300.0, 5, 2))
        seq, r, calls = self.run_borderline(0)
        self.assertEqual(calls, [])
        step = r["bisect_steps"][0]
        self.assertEqual((step["sha"], step["result"], step["median"], step["samples"]), (seq[1], "regressed", 200.0, 3))
        self.assertNotIn("resampled", step)

    def test_ab_summary_formats_zero_and_missing_probability(self):
        for probability, shown in [(0.0, "0"), (0.0125, "0.0125"), (None, "n/a")]:
            original = E.compare_samples([100, 100, 100], [200, 200, 200], "higher_is_worse")
            original["p_value"] = probability
            with self.subTest(probability=probability), mock.patch.object(E, "compare_samples", return_value=original):
                result = E._ab_stats([100, 100, 100], [200, 200, 200], "higher_is_worse", 0.0, "parent", "child")
                self.assertIn("Mann-Whitney p=%s (" % shown, result["summary"])
                self.assertEqual(result["verdict"], "confirmed")
        result = E._ab_stats([], [200], "higher_is_worse", 0.0, "parent", "child")
        self.assertEqual((result["confirmed"], result["verdict"], result["pairs"]), (False, "unmeasurable", 0))


class AdditionalExactBehavior(unittest.TestCase):
    def test_summary_shortens_only_first_occurrence_of_subject(self):
        subject = "x" * 201
        text = "start " + subject + " repeat " + subject
        result = {"first_bad_commit": {"subject": subject}}
        self.assertEqual(CLI._display_summary(result, text),
                         "start " + "x" * 200 + "\u2026 repeat " + subject)
        self.assertEqual(CLI._display_summary(result, None), None)
        self.assertEqual(CLI._display_summary({}, text), text)

    def test_changed_files_ignore_blank_and_duplicate_lines(self):
        p = subprocess.CompletedProcess([], 0, "\n a.py \nb.py\n\na.py\n  \nc.py\n", "")
        with mock.patch.object(E, "_git", return_value=p) as g:
            self.assertEqual(E.commit_changed_files("/repo", "sha"), ["a.py", "b.py", "c.py"])
        g.assert_called_once_with("/repo", ["show", "--first-parent", "-m", "--name-only", "--format=", "sha"], check=False)

    def test_demo_cleans_up_by_default_and_can_keep_repository(self):
        import shutil
        import tempfile
        if PAID:
            import perf_demo as D
            import perf_ci as C
        else:
            from perf_bisect_lite import demo as D
        with tempfile.TemporaryDirectory() as output:
            for keep in (None, True):
                kwargs = {} if keep is None else {"keep_repo": True}
                if PAID:
                    kwargs["out_dir"] = output
                shas = {"c1": "first", "slowdown": "second"}
                owner, name = (C, "run_ci_perf_triage") if PAID else (E, "probe_perf_bisect")
                with self.subTest(keep=keep), \
                     mock.patch.object(D, "create_demo_repo", return_value=shas), \
                     mock.patch.object(owner, name, side_effect=lambda *a, **k: {"status": "proven"}) as probe:
                    report = D.run_demo(**kwargs)
                    repo = report["demo"]["repo"]
                    base = os.path.dirname(repo)
                    try:
                        self.assertEqual(os.path.isdir(base), bool(keep))
                        self.assertEqual(report["demo"]["expected_first_bad"], "second")
                        self.assertEqual(report["demo"]["mode"], "metric")
                        self.assertEqual(probe.call_count, 1)
                    finally:
                        shutil.rmtree(base, ignore_errors=True)

    def test_preparation_of_each_side_runs_unrecorded_warmup(self):
        from types import SimpleNamespace
        holder = SimpleNamespace(path="/wt")
        spec = E.BenchSpec("bench", warmup=2)
        with mock.patch.object(E, "_prepare", return_value=(True, "", 0)) as prep, \
             mock.patch.object(E, "_collect", return_value=([], None)) as collect:
            self.assertIsNone(E._prepare_side(holder, "sha", [], spec))
            collect.assert_called_once_with("/wt", spec, 2, record=False)
            collect.return_value = ([], {"reason": "broken"})
            self.assertEqual(E._prepare_side(holder, "sha", [], spec), "warmup: broken")
            collect.reset_mock()
            prep.return_value = (False, "cannot checkout", 1)
            self.assertEqual(E._prepare_side(holder, "sha", [], spec), "cannot checkout")
            collect.assert_not_called()

    def test_interleaved_runs_alternate_single_samples(self):
        class Holder:
            def __init__(self, path):
                self.path = path
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return None
        holders = [Holder("/a"), Holder("/b")]
        spec = E.BenchSpec("bench", mode="metric_json", samples=3)
        values = iter([100.0, 200.0, 101.0, 201.0, 102.0, 202.0])
        with mock.patch.object(E, "_Worktree", side_effect=holders), \
             mock.patch.object(E, "_collect", side_effect=lambda *a, **k: ([next(values)], None)) as collect:
            r = E._interleaved_run("/repo", lambda h: None, lambda h: None, spec, 2, "parent", "child", 0.0, "sha")
        self.assertEqual(collect.call_args_list, [
            mock.call("/a", spec, 1, record=True), mock.call("/b", spec, 1, record=True),
            mock.call("/a", spec, 1, record=True), mock.call("/b", spec, 1, record=True)])
        self.assertEqual((r["pairs"], r["a"]["samples"], r["b"]["samples"]), (2, [100.0, 101.0], [200.0, 201.0]))

    def test_ambiguous_range_summary_is_exact(self):
        seq, r = bisect_values([100, 100, 100, 300, 300, 300, 300], missing=(3,))
        self.assertEqual(r["summary"],
                         "Unmeasurable/skipped commits sit on the good/bad boundary; the first regressed "
                         "commit is one of %s, %s. No single commit blamed." % (seq[3][:10], seq[4][:10]))

    def test_engine_default_arguments(self):
        result, inner = GitAndProbeBehavior.probe(self)
        args = inner.call_args[0]
        spec = args[6]
        self.assertEqual((spec.warmup, spec.samples, spec.extra_samples, spec.timeout, spec.timeout_as_bad),
                         (1, 5, 3, 120.0, True))
        self.assertEqual(args[9:], (20.0, 0.0, True, True,
                         {"min_abs_delta": 0.0, "interleaved_ab": True, "ab_pairs": None, "memory_dir": None}))

    def test_cliffs_delta_zero_is_printed_as_zero(self):
        original = E.compare_samples([100, 100, 100], [200, 200, 200], "higher_is_worse")
        for value, shown in [(0.0, "0.00"), (None, "0.00"), (0.75, "0.75")]:
            data = dict(original, cliffs_delta_b_worse=value)
            with self.subTest(value=value), mock.patch.object(E, "compare_samples", return_value=data):
                r = E._ab_stats([100, 100, 100], [200, 200, 200], "higher_is_worse", 0.0, "parent", "child")
                self.assertIn("Cliff's delta %s," % shown, r["summary"])

    def test_repository_fingerprint_tolerates_git_failures(self):
        responses = [subprocess.CompletedProcess([], 0, value, "") for value in
                     (" head\n", " main\n", " M a.py\n", "refs\n")]
        with mock.patch.object(E, "_git", side_effect=responses) as g, \
             mock.patch.object(E, "_git_dir", return_value="/nonexistent-perfbisect-git"):
            self.assertEqual(E.repo_fingerprint("/repo"),
                             {"head": "head", "branch": "main", "status": " M a.py\n", "refs": "refs\n", "index_sha256": ""})
        self.assertEqual(g.call_args_list, [
            mock.call("/repo", ["rev-parse", "--verify", "--quiet", "HEAD"], check=False),
            mock.call("/repo", ["rev-parse", "--abbrev-ref", "HEAD"], check=False),
            mock.call("/repo", ["status", "--porcelain", "--untracked-files=all"], check=False),
            mock.call("/repo", ["show-ref"], check=False)])





    def test_earlier_culprit_parent_skips_only_unmeasurable_commits(self):
        def scanned(repo, measure, seq_, good, bad_idx, skipped, *args):
            measure(3, "multi_regression_scan")
            measure(4, "multi_regression_scan")
            return 4, []
        with mock.patch.object(E, "_multi_regression_scan", side_effect=scanned):
            seq, r = bisect_values([100, 100, 100, 130, 300, 300, 300, 300, 300, 300, 300])
        self.assertEqual(r["first_bad_commit"]["sha"], seq[4])
        self.assertEqual(r["parent_sha"], seq[3])


class FinalRegressionDetails(unittest.TestCase):
    def run_custom(self, values, opts=None, add=None, later=None):
        seq = seq_of(len(values))
        def measure(wt, sha, overlay, spec, label=""):
            return record(sha, values[seq.index(sha)], extra_samples_taken=0)
        result = {"measurements": {}, "bisect_steps": [], "skipped_commits": [], "first_bad_commit": None}
        spec = E.BenchSpec("bench", mode="metric_json", warmup=0, samples=3, extra_samples=1 if add else 0)
        with contextlib.ExitStack() as st:
            st.enter_context(mock.patch.object(E, "measure_checkout", side_effect=measure))
            st.enter_context(mock.patch.object(E, "commit_subject", return_value="subject"))
            st.enter_context(mock.patch.object(E, "commit_info", side_effect=lambda repo, sha: {"sha": sha, "subject": "subject"}))
            if add:
                st.enter_context(mock.patch.object(E, "add_samples", side_effect=add))
            if later:
                st.enter_context(mock.patch.object(E, "_later_regression_steps", side_effect=later))
            E._bisect_in_worktree("/repo", "/wt", seq, "good", "bad", seq[-1], spec, [], result,
                                  20.0, 0.0, True, False, dict({"interleaved_ab": False}, **(opts or {})))
        return seq, result

    def test_minimum_absolute_delta_marks_inner_commit_fast(self):
        seq, r = self.run_custom([100, 600, 600, 1000], opts={"min_abs_delta": 700.0})
        self.assertEqual(len(r["bisect_steps"]), 2)
        for step in r["bisect_steps"]:
            self.assertEqual(step["result"], "fast")
            self.assertIs(step["min_abs_delta_applied"], True)

    def test_failed_resampling_stops_after_one_attempt(self):
        calls = []
        def add(wt, rec, spec, count):
            calls.append(count)
            return "sample failed"
        seq, r = self.run_custom([100, 200, 300], add=add)
        self.assertEqual(calls, [1])
        self.assertEqual((r["status"], r["bisect_steps"][0]["result"], r["bisect_steps"][0]["reason"],
                          r["bisect_steps"][0]["resampled"]),
                         ("ambiguous_range", "skipped", "extra sampling failed: sample failed", 0))



