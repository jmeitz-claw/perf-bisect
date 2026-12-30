"""Round 1 mutation hardening, part 2: direct unit tests of engine internals."""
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
    import perf_demo as DEMO
except ImportError:
    from perf_bisect_lite import engine as E, cli as CLI, demo as DEMO
    PAID = False


def summ(vals):
    return E.summarize_samples(vals)


class Internals(unittest.TestCase):
    def test_ci_exit_code_table(self):
        self.assertEqual(CLI.CI_EXIT_CODES, {"regression": 1, "no_regression": 0, "inconclusive": 3, "input_error": 2})
        self.assertEqual(CLI.ci_exit_code("shallow_clone"), 3)
        self.assertEqual(CLI.ci_exit_code("not_a_git_repo"), 2)
        self.assertEqual(CLI.ci_exit_code(None), 3)

    def test_borderline(self):
        good = summ([100, 101, 99, 100])
        bad = summ([300, 301, 299, 300])
        self.assertFalse(E._borderline({"timed_out": True}, 200, (170, 230), good, bad))
        self.assertFalse(E._borderline({"median": None}, 200, (170, 230), good, bad))
        self.assertTrue(E._borderline(summ([200, 201, 199]), 200, (170, 230), good, bad))
        self.assertTrue(E._borderline({"median": 250, "p25": 190, "p75": 260}, 200, (170, 230), good, bad))
        self.assertFalse(E._borderline(summ([120, 121, 119]), 200, (170, 230), good, bad))
        wide = {"median": 150, "p25": 95, "p75": 305}
        self.assertTrue(E._borderline(wide, 200, (170, 230), good, bad))

    def test_pick_candidate(self):
        self.assertEqual(E._pick_candidate(0, 5, set()), 2)
        self.assertEqual(E._pick_candidate(0, 5, {2}), 3)
        self.assertEqual(E._pick_candidate(0, 5, {2, 3}), 1)
        self.assertEqual(E._pick_candidate(0, 5, {1, 2, 3}), 4)
        self.assertIsNone(E._pick_candidate(0, 5, {1, 2, 3, 4}))
        self.assertIsNone(E._pick_candidate(2, 3, set()))
        self.assertEqual(E._pick_candidate(1, 4, set()), 2)

    def test_separation_reasons(self):
        good = summ([100, 100, 100])
        bad = summ([110, 110, 110])
        s = E.separation_check(good, bad, "higher_is_worse", 20.0, 0.0, True)
        self.assertFalse(s["separated"])
        self.assertEqual(len(s["reasons"]), 1)
        s = E.separation_check(good, summ([150, 150, 150]), "higher_is_worse", 20.0, 60.0, True)
        self.assertFalse(s["separated"])
        self.assertIn("threshold_abs", s["reasons"][0])
        s = E.separation_check(good, summ([150, 150, 150]), "higher_is_worse", 20.0, 0.0, True, 60.0)
        self.assertFalse(s["separated"])
        self.assertIn("min_abs_delta", s["reasons"][0])
        s = E.separation_check(good, summ([150, 150, 150]), "higher_is_worse", 20.0, 0.0, True, 10.0)
        self.assertTrue(s["separated"])
        s = E.separation_check(good, summ([150, 150, 150]), "lower_is_worse", 20.0, 0.0, True)
        self.assertFalse(s["separated"])
        s = E.separation_check(good, {"timed_out": True}, "higher_is_worse", 20.0, 0.0, True)
        self.assertTrue(s["separated"])
        self.assertTrue(s["bad_timed_out"])
        noisy_good = summ([100, 130, 80, 120])
        noisy_bad = summ([125, 90, 140, 110])
        s = E.separation_check(noisy_good, noisy_bad, "higher_is_worse", 0.0, 0.0, True)
        self.assertTrue(s["noisy"])
        s = E.separation_check(noisy_good, noisy_bad, "higher_is_worse", 0.0, 0.0, False)
        self.assertFalse(s["noisy"])

    def test_ab_stats(self):
        out = E._ab_stats([100, 101, 99, 100, 100], [200, 201, 199, 200, 200], "higher_is_worse", 0.0, "a", "b")
        self.assertEqual(out["pairs_b_worse"], 5)
        self.assertTrue(out["confirmed"])
        self.assertEqual(out["verdict"], "confirmed")
        self.assertEqual(out["delta_abs"], 100.0)
        out = E._ab_stats([200, 201, 199], [100, 101, 99], "higher_is_worse", 0.0, "a", "b")
        self.assertEqual(out["pairs_b_worse"], 0)
        self.assertFalse(out["confirmed"])
        out = E._ab_stats([100, 101, 99], [102, 103, 101], "higher_is_worse", 50.0, "a", "b")
        self.assertFalse(out["confirmed"])
        out = E._ab_stats([], [1], "higher_is_worse", 0.0, "a", "b")
        self.assertEqual(out["verdict"], "unmeasurable")

    def test_recovery_pct(self):
        bad = summ([300, 300, 300])
        self.assertAlmostEqual(E._recovery_pct(100.0, bad, 100.0, "higher_is_worse"), 100.0)
        self.assertAlmostEqual(E._recovery_pct(100.0, bad, 200.0, "higher_is_worse"), 50.0)
        self.assertAlmostEqual(E._recovery_pct(100.0, bad, 300.0, "higher_is_worse"), 0.0)
        self.assertIsNone(E._recovery_pct(100.0, None, 100.0, "higher_is_worse"))

    def test_timed_out_record(self):
        spec = E.BenchSpec("x", timeout=2.5)
        rec = E._timed_out_record({}, spec)
        self.assertEqual((rec["measurable"], rec["timed_out"], rec["median"], rec["n"]), (True, True, None, 0))
        self.assertIn("2.5s", rec["timeout_note"])


class WorktreeInternals(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="pbmut2-")
        cls.repo = os.path.join(cls.base, "demo")
        cls.shas = DEMO.create_demo_repo(cls.repo)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base, ignore_errors=True)

    def test_collect_failures(self):
        holder = E._Worktree(self.repo, self.shas["c1"])
        holder.__enter__()
        try:
            wt = holder.path
            spec = E.BenchSpec([sys.executable, "-c", "import sys; print('boom', file=sys.stderr); sys.exit(125)"])
            vals, fail = E._collect(wt, spec, 2, True)
            self.assertEqual(vals, [])
            self.assertTrue(fail["skip_code"])
            self.assertIn("(skip exit code)", fail["reason"])
            self.assertIn("boom", fail["reason"])
            spec = E.BenchSpec([sys.executable, "-c", "import sys; sys.exit(3)"])
            vals, fail = E._collect(wt, spec, 2, True)
            self.assertFalse(fail["skip_code"])
            self.assertNotIn("skip exit code", fail["reason"])
            spec = E.BenchSpec([sys.executable, "bench.py"], mode="metric_json", warmup=1)
            vals, fail = E._collect(wt, spec, 2, False)
            self.assertEqual((vals, fail), ([], None))
            vals, fail = E._collect(wt, spec, 3, True)
            self.assertEqual(vals, [1200.0, 1200.0, 1200.0])
            spec = E.BenchSpec([sys.executable, "-c", "print('no metric here')"], mode="metric_json")
            vals, fail = E._collect(wt, spec, 1, True)
            self.assertIn("metric extraction failed", fail["reason"])
            spec = E.BenchSpec([sys.executable, "-c", "print('{\"metric\": NaN}')"], mode="metric_json")
            vals, fail = E._collect(wt, spec, 1, True)
            self.assertIn("non-finite", fail["reason"])
            spec = E.BenchSpec([sys.executable, "bench.py"], setup_cmd=[sys.executable, "-c", "import sys; sys.exit(4)"])
            ok, why, code = E._prepare(wt, self.shas["c1"], [], spec)
            self.assertFalse(ok)
            self.assertEqual(code, 4)
            self.assertIn("setup_cmd failed (exit 4)", why)
            ok, why, code = E._prepare(wt, self.shas["c1"], [], E.BenchSpec([sys.executable, "bench.py"]))
            self.assertEqual((ok, why, code), (True, "", 0))
            rec = E.measure_checkout(wt, self.shas["c2"], [], E.BenchSpec([sys.executable, "bench.py"],
                                                                          mode="metric_json", samples=2, warmup=0), "t")
            self.assertEqual(rec["median"], 719400.0)
            self.assertEqual(rec["sha"], self.shas["c2"])
        finally:
            holder.__exit__(None, None, None)
        self.assertTrue(holder.removed())
        self.assertEqual(E._worktrees(self.repo), [os.path.realpath(self.repo)])

    def test_overlay_only_filter(self):
        holder = E._Worktree(self.repo, self.shas["c1"])
        holder.__enter__()
        try:
            files = [{"path": "a.txt", "mode": "100644", "data": b"A"}, {"path": "sub/b.txt", "mode": "100755", "data": b"B"}]
            written = E._apply_overlay(holder.path, files, only={"sub/b.txt"})
            self.assertEqual(written, ["sub/b.txt"])
            self.assertFalse(os.path.exists(os.path.join(holder.path, "a.txt")))
            self.assertTrue(os.access(os.path.join(holder.path, "sub", "b.txt"), os.X_OK))
            written = E._apply_overlay(holder.path, files)
            self.assertEqual(written, ["a.txt", "sub/b.txt"])
        finally:
            holder.__exit__(None, None, None)

    def test_overlay_errors(self):
        with self.assertRaises(E.PerfBisectError) as cm:
            E._load_overlay(self.repo, self.shas["c5"], ["missing.txt"])
        self.assertIn("does not exist", str(cm.exception))
        files = E._load_overlay(self.repo, self.shas["c5"], ["bench.py"])
        self.assertEqual(files[0]["path"], "bench.py")
        self.assertIn(b"Benchmark", files[0]["data"])

    def test_worktree_enter_failure_cleans_up(self):
        before = set(os.listdir(tempfile.gettempdir()))
        holder = E._Worktree(self.repo, "0" * 40)
        with self.assertRaises(E.PerfBisectError):
            holder.__enter__()
        self.assertFalse(os.path.exists(holder.tmp_parent))
        self.assertNotIn(holder, E._LIVE_WORKTREES)


if __name__ == "__main__":
    unittest.main()
