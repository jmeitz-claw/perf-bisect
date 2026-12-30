"""Round 1 exact-output and behavior tests (mutation hardening)."""
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    import perf_bisect as E
    import cli as CLI
    PAID = True
    CMD = [sys.executable, os.path.join(HERE, "cli.py")]
    import perf_demo as DEMO
except ImportError:
    from perf_bisect_lite import engine as E, cli as CLI, demo as DEMO
    PAID = False
    CMD = [sys.executable, "-m", "perf_bisect_lite"]

ENVG = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e.invalid", GIT_COMMITTER_NAME="t",
            GIT_COMMITTER_EMAIL="t@e.invalid")


def g(repo, *a, check=True):
    return subprocess.run(["git", "-C", repo] + list(a), capture_output=True, text=True, env=ENVG,
                          check=check).stdout.strip()


class Stats(unittest.TestCase):
    def test_percentile_exact(self):
        self.assertEqual(E._percentile([1.0, 2.0, 3.0, 4.0], 0.25), 1.75)
        self.assertEqual(E._percentile([1.0, 2.0, 3.0, 4.0, 5.0], 0.75), 4.0)
        self.assertEqual(E._percentile([7.0], 0.3), 7.0)
        with self.assertRaises(ValueError):
            E._percentile([], 0.5)

    def test_summarize_exact(self):
        s = E.summarize_samples([5, 1, 3, 2, 4])
        self.assertEqual({k: s[k] for k in ("median", "mean", "min", "max", "p25", "p75", "iqr", "mad", "n")},
                         {"median": 3.0, "mean": 3.0, "min": 1.0, "max": 5.0, "p25": 2.0, "p75": 4.0,
                          "iqr": 2.0, "mad": 1.0, "n": 5})
        self.assertEqual(s["samples"], [5.0, 1.0, 3.0, 2.0, 4.0])

    def test_regression_delta_exact(self):
        self.assertEqual(E.regression_delta(100.0, 150.0, "higher_is_worse"), (50.0, 50.0))
        self.assertEqual(E.regression_delta(100.0, 150.0, "lower_is_worse"), (-50.0, -50.0))
        self.assertEqual(E.regression_delta(0.0, 0.0, "higher_is_worse"), (0.0, 0.0))
        self.assertEqual(E.regression_delta(0.0, 3.0, "higher_is_worse"), (3.0, math.inf))
        self.assertEqual(E.regression_delta(-50.0, -25.0, "higher_is_worse"), (25.0, 50.0))

    def test_mann_whitney_exact_values(self):
        r = E.mann_whitney_u([1, 2, 3], [4, 5, 6])
        self.assertEqual((r["u"], r["u1"], r["method"], r["ties"]), (0.0, 0.0, "exact", False))
        self.assertAlmostEqual(r["p_value"], 0.1)
        r = E.mann_whitney_u([1, 2, 3, 4], [1, 2, 3, 4])
        self.assertTrue(r["ties"])
        self.assertEqual(r["method"], "normal_tie_corrected")
        self.assertEqual(r["p_value"], 1.0)
        r = E.mann_whitney_u(list(range(25)), list(range(100, 125)))
        self.assertEqual(r["method"], "normal")
        self.assertEqual(r["u"], 0.0)

    def test_cliffs_and_compare(self):
        self.assertEqual(E.cliffs_delta([1, 2], [3, 4]), 1.0)
        self.assertEqual(E.cliffs_delta([3, 4], [1, 2]), -1.0)
        self.assertEqual(E.cliffs_delta([1, 2], [2, 1]), 0.0)
        self.assertIsNone(E.cliffs_delta([], [1]))
        c = E.compare_samples([1, 2, 3], [4, 5, 6], "lower_is_worse")
        self.assertEqual(c["cliffs_delta_b_worse"], -1.0)
        self.assertFalse(c["significant_0_05"])
        c = E.compare_samples(list(range(10)), list(range(20, 30)), "higher_is_worse")
        self.assertTrue(c["significant_0_05"])

    def test_classify_boundaries(self):
        self.assertEqual(E.classify(5.0, 5.0, "higher_is_worse"), "regressed")
        self.assertEqual(E.classify(4.9, 5.0, "higher_is_worse"), "fast")
        self.assertEqual(E.classify(5.0, 5.0, "lower_is_worse"), "regressed")
        self.assertEqual(E.classify(5.1, 5.0, "lower_is_worse"), "fast")

    def test_json_safe(self):
        self.assertEqual(E._json_safe({"a": [math.inf, -math.inf, math.nan, 1.5], "b": (1,)}),
                         {"a": ["inf", "-inf", None, 1.5], "b": [1]})

    def test_extract_metric(self):
        self.assertEqual(E._extract_metric("metric_json", 'noise\n{"metric": 4}\n{"metric": 6}\n', "metric", None),
                         (6.0, ""))
        v, why = E._extract_metric("metric_json", '{"other": 4}', "metric", None)
        self.assertIsNone(v)
        self.assertIn("no key", why)
        v, why = E._extract_metric("metric_json", '{"metric": "x"}', "metric", None)
        self.assertIsNone(v)
        import re
        self.assertEqual(E._extract_metric("metric_regex", "METRIC=1.5\nMETRIC=2.5", "metric", re.compile("METRIC=([0-9.]+)")),
                         (2.5, ""))
        self.assertIsNone(E._extract_metric("metric_regex", "nothing", "metric", re.compile("(x)"))[0])


class Validation(unittest.TestCase):
    def test_overlay_paths(self):
        self.assertEqual(E.normalize_overlay_paths("a/b.py, ./c.py,,a/b.py"), ["a/b.py", "c.py"])
        self.assertEqual(E.normalize_overlay_paths(None), [])
        for bad in ("/abs", "../x", "a/../../x", ".git/config", "C:/x"):
            with self.assertRaises(E.PerfBisectError, msg=bad):
                E.normalize_overlay_paths(bad)
        with self.assertRaises(E.PerfBisectError):
            E.normalize_overlay_paths("a\x00b")

    def test_skip_codes(self):
        self.assertEqual(E.normalize_skip_codes(None), (125,))
        self.assertEqual(E.normalize_skip_codes("125, 3"), (125, 3))
        self.assertEqual(E.normalize_skip_codes(7), (7,))
        with self.assertRaises(E.PerfBisectError):
            E.normalize_skip_codes("x")

    def test_normalize_cmd(self):
        self.assertEqual(E.normalize_cmd("python bench.py --n '2 3'"), ["python", "bench.py", "--n", "2 3"])
        self.assertEqual(E.normalize_cmd(["a", 1]), ["a", "1"])
        self.assertIsNone(E.normalize_cmd(None))
        self.assertIsNone(E.normalize_cmd(""))

    def test_benchspec_defaults_and_errors(self):
        s = E.BenchSpec("python b.py")
        self.assertEqual((s.warmup, s.samples, s.extra_samples, s.timeout, s.max_samples, s.skip_codes),
                         (1, 5, 3, 120.0, 10, (125,)))
        self.assertEqual(s.label, "python b.py")
        self.assertEqual(E.BenchSpec("x", samples=7, max_samples=3).max_samples, 7)
        self.assertEqual(E.BenchSpec("x", samples=7, max_samples=20).max_samples, 20)
        for kw in ({"mode": "nope"}, {"direction": "nope"}, {"timeout": 0}, {"timeout": -1},
                   {"mode": "metric_regex"}, {"mode": "metric_regex", "metric_regex": "("},
                   {"mode": "metric_regex", "metric_regex": "abc"}):
            with self.assertRaises(E.PerfBisectError, msg=str(kw)):
                E.BenchSpec("x", **kw)
        with self.assertRaises(E.PerfBisectError):
            E.BenchSpec("")
        d = s.to_dict()
        self.assertEqual(d["bench_cmd"], "python b.py")
        self.assertIsNone(d["setup_cmd"])

    def test_count_and_finite_checks(self):
        self.assertEqual(E._check_count("samples", 3, 1), 3)
        for v in (0, -1, 10001, "x", None):
            with self.assertRaises(E.PerfBisectError):
                E._check_count("samples", v, 1)
        self.assertEqual(E._check_finite_nonneg("t", None), 0.0)
        self.assertEqual(E._check_finite_nonneg("t", "2.5"), 2.5)
        for v in (-1, float("nan"), float("inf"), "abc"):
            with self.assertRaises(E.PerfBisectError):
                E._check_finite_nonneg("t", v)

    def test_version(self):
        self.assertEqual(E.__version__, "1.1.1")
        p = subprocess.run(CMD + ["--version"], capture_output=True, text=True)
        self.assertEqual(p.stdout.strip(), "perf-bisect 1.1.1")


class GitHelpers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pbmut-")
        cls.repo = os.path.join(cls.tmp, "repo")
        os.makedirs(cls.repo)
        g(cls.repo, "init", "-q", "-b", "main")
        cls.shas = []
        for i in range(3):
            with open(os.path.join(cls.repo, "f.txt"), "a") as fh:
                fh.write("%d\n" % i)
            g(cls.repo, "add", "-A")
            g(cls.repo, "commit", "-qm", "commit %d" % i)
            cls.shas.append(g(cls.repo, "rev-parse", "HEAD"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_commit_info(self):
        info = E.commit_info(self.repo, self.shas[1])
        self.assertEqual(info["subject"], "commit 1")
        self.assertEqual(info["parents"], [self.shas[0]])
        self.assertFalse(info["is_merge"])
        self.assertEqual(info["changed_files"], ["f.txt"])
        self.assertEqual(info["short_sha"], self.shas[1][:10])
        self.assertEqual(E.commit_parents(self.repo, self.shas[0]), [])
        self.assertEqual(E.commit_changed_files(self.repo, self.shas[0]), ["f.txt"])

    def test_repo_status_and_log(self):
        st = E.check_repo_status(self.repo)
        self.assertEqual((st["status"], st["branch"], st["clean"], st["head"]), ("ok", "main", True, self.shas[2]))
        self.assertFalse(st["is_shallow_repo"])
        lg = E.list_recent_commits(self.repo, 2)
        self.assertEqual([c["subject"] for c in lg["commits"]], ["commit 2", "commit 1"])
        self.assertEqual(E.list_recent_commits(self.repo, 0)["count"], 1)
        self.assertEqual(E.check_repo_status(self.tmp)["status"], "not_a_git_repo")
        self.assertEqual(E.list_recent_commits(self.tmp)["status"], "not_a_git_repo")
        self.assertEqual(E.list_recent_commits(self.repo, 2, "nope")["status"], "unknown_ref")

    def test_fingerprint_changes_with_state(self):
        fp = E.repo_fingerprint(self.repo)
        with open(os.path.join(self.repo, "f.txt"), "a") as fh:
            fh.write("dirty\n")
        fp2 = E.repo_fingerprint(self.repo)
        self.assertNotEqual(fp["status"], fp2["status"])
        g(self.repo, "checkout", "-q", "--", "f.txt")
        fp3 = E.repo_fingerprint(self.repo); self.assertEqual((fp["status"], fp["head"], fp["refs"]), (fp3["status"], fp3["head"], fp3["refs"]))
        self.assertFalse(E._is_shallow(self.repo))
        self.assertTrue(os.path.isabs(E._git_dir(self.repo)))

    def test_git_allowlist(self):
        with self.assertRaises(E.PerfBisectError):
            E._git(self.repo, ["push"])
        with self.assertRaises(E.PerfBisectError):
            E._git(self.repo, ["worktree", "move", "a", "b"])
        with self.assertRaises(E.PerfBisectError):
            E._git(self.repo, [])
        with self.assertRaises(E.PerfBisectError):
            E._git(self.repo, ["rev-parse", "--verify", "nope"])
        self.assertNotEqual(E._git(self.repo, ["rev-parse", "--verify", "nope"], check=False).returncode, 0)


class Runner(unittest.TestCase):
    def test_run_once_outcomes(self):
        d = tempfile.mkdtemp(prefix="pbrun-")
        try:
            r = E._run_once(d, [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr)"], 10)
            self.assertEqual((r.code, r.out.strip(), r.err.strip(), r.timed_out), (0, "out", "err", False))
            self.assertGreaterEqual(r.wall_ms, 0.0)
            r = E._run_once(d, [sys.executable, "-c", "raise SystemExit(125)"], 10)
            self.assertEqual(r.code, 125)
            r = E._run_once(d, [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"], 10)
            self.assertEqual(r.code, -15)
            r = E._run_once(d, ["/nonexistent/binary"], 10)
            self.assertEqual(r.code, 127)
            self.assertIn("could not execute", r.err)
            r = E._run_once(d, [sys.executable, "-c", "import time; time.sleep(30)"], 0.5)
            self.assertTrue(r.timed_out)
            self.assertIsNone(r.code)
            self.assertLess(r.wall_ms, 10000)
            r = E._run_once(d, [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\xff')"], 10)
            self.assertEqual(r.code, 0)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_measure_ref_statuses(self):
        base = tempfile.mkdtemp(prefix="pbmr-")
        try:
            repo = os.path.join(base, "demo")
            shas = DEMO.create_demo_repo(repo)
            r = E.measure_ref(repo, shas["c1"], [sys.executable, "bench.py"], mode="metric_json",
                              allow_commands=True, samples=3, warmup=0)
            self.assertEqual(r["status"], "measured")
            self.assertEqual(r["measurement"]["median"], 1200.0)
            self.assertEqual(r["measurement"]["n"], 3)
            self.assertTrue(r["worktree_removed"])
            self.assertTrue(r["target_repo_unchanged"])
            r2 = E.measure_ref(repo, shas["c2"], [sys.executable, "bench.py"], mode="metric_json",
                               allow_commands=True, samples=3, warmup=0)
            self.assertEqual(r2["measurement"]["median"], 719400.0)
            self.assertEqual(E.measure_ref(repo, shas["c1"], "x")["status"], "commands_not_allowed")
            self.assertEqual(E.measure_ref(repo, "nope", "x", allow_commands=True)["status"], "unknown_ref")
            self.assertEqual(E.measure_ref(base, "HEAD", "x", allow_commands=True)["status"], "not_a_git_repo")
            r3 = E.measure_ref(repo, shas["c1"], [sys.executable, "-c", "raise SystemExit(3)"], allow_commands=True)
            self.assertEqual(r3["status"], "unmeasurable")
        finally:
            shutil.rmtree(base, ignore_errors=True)


class ProbeStatuses(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="pbprobe-")
        cls.repo = os.path.join(cls.base, "demo")
        cls.shas = DEMO.create_demo_repo(cls.repo)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base, ignore_errors=True)

    def probe(self, **kw):
        args = dict(good_ref=self.shas["c1"], mode="metric_json", allow_commands=True, samples=3, warmup=0)
        args.update(kw)
        return E.probe_perf_bisect(self.repo, [sys.executable, "bench.py"], **args)

    def test_proven_exact_fields(self):
        r = self.probe()
        self.assertEqual(r["status"], "proven")
        self.assertEqual(r["first_bad_commit"]["sha"], self.shas["c2"])
        self.assertEqual(r["first_bad_commit"]["subject"], "refactor: deduplicate item lookup")
        self.assertEqual(r["parent_sha"], self.shas["c1"])
        self.assertEqual(r["first_bad_delta"], {"delta_abs": 718200.0, "delta_pct": 59850.0})
        self.assertEqual(r["total_commits_in_range"], 4)
        self.assertEqual(r["cutoff"], 360300.0)
        self.assertEqual(r["regression_count"], 1)
        self.assertEqual(r["revert_proof"]["status"], "proven_speedup")
        self.assertEqual(r["revert_proof"]["measurement"]["median"], 1200.0)
        self.assertTrue(r["target_repo_unchanged"])
        self.assertTrue(r["worktree_removed"])
        self.assertEqual(r["summary"], "First regressed commit %s (refactor: deduplicate item lookup): median 719400 "
                                       "vs good 1200 (+59850.0%%)." % self.shas["c2"][:10])

    def test_early_statuses(self):
        self.assertEqual(self.probe(allow_commands=False)["status"], "commands_not_allowed")
        self.assertEqual(self.probe(good_ref=None)["status"], "good_ref_required")
        self.assertEqual(self.probe(good_ref="nope")["status"], "unknown_ref")
        self.assertEqual(self.probe(bad_ref="nope")["status"], "unknown_ref")
        self.assertEqual(self.probe(good_ref=self.shas["c5"])["status"], "empty_range")
        self.assertEqual(self.probe(good_ref=self.shas["c3"], bad_ref=self.shas["c1"])["status"], "invalid_range")
        self.assertEqual(self.probe(max_commits=2)["status"], "range_exceeds_max_commits")
        self.assertEqual(self.probe(threshold_pct=100000)["status"], "noisy_or_no_regression")
        self.assertEqual(E.probe_perf_bisect(self.base, "x", good_ref="a", allow_commands=True)["status"],
                         "not_a_git_repo")
        with self.assertRaises(E.PerfBisectError):
            self.probe(min_abs_delta=-1)

    def test_no_verify_and_directions(self):
        r = self.probe(verify_revert=False)
        self.assertEqual(r["status"], "proven")
        self.assertNotIn("revert_proof", r)
        r = self.probe(interleaved_ab=False)
        self.assertNotIn("ab_verification", r)


class CliExact(unittest.TestCase):
    def run_cli(self, *args, cwd=None):
        return subprocess.run(CMD + list(args), capture_output=True, text=True, timeout=300, cwd=cwd)

    def test_help_and_no_command(self):
        p = self.run_cli("--help")
        self.assertEqual(p.returncode, 0)
        self.assertIn("bisect", p.stdout)
        p = self.run_cli()
        self.assertEqual(p.returncode, 0)
        self.assertIn("usage:", p.stdout)

    def test_demo_output(self):
        d = tempfile.mkdtemp(prefix="pbdemo-")
        try:
            p = self.run_cli(*(["demo", "--out-dir", d] if PAID else ["demo"]))
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertTrue(os.path.isfile(os.path.join(d, "perf_report.json")) or not PAID)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_measure_text_output(self):
        base = tempfile.mkdtemp(prefix="pbcli-")
        try:
            repo = os.path.join(base, "demo")
            shas = DEMO.create_demo_repo(repo)
            p = self.run_cli("measure", "--repo", repo, "--bench-cmd", sys.executable + " bench.py",
                             "--allow-commands", "--mode", "metric_json", "--ref", shas["c1"], "--samples", "2")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertTrue(p.stdout.startswith("status: measured\n"))
            self.assertIn("worktree_removed: True  target_repo_unchanged: True", p.stdout)
            p = self.run_cli("bisect", "--repo", repo, "--bench-cmd", sys.executable + " bench.py",
                             "--good-ref", shas["c1"])
            self.assertEqual(p.returncode, 1)
            self.assertIn("commands_not_allowed", p.stdout)
            p = self.run_cli("bisect", "--repo", repo, "--bench-cmd", sys.executable + " bench.py",
                             "--allow-commands", "--good-ref", shas["c1"], "--mode", "metric_json", "--samples", "3")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("first_bad_commit: %s refactor" % shas["c2"][:10], p.stdout)
            self.assertIn("revert_proof: proven_speedup", p.stdout)
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_usage_errors(self):
        self.assertEqual(self.run_cli("bisect").returncode, 2)
        self.assertEqual(self.run_cli("nosuch").returncode, 2)
        self.assertEqual(self.run_cli("bisect", "--bench-cmd", "x", "--good-ref", "a", "--exit-codes", "bad").returncode, 2)


if __name__ == "__main__":
    unittest.main()
