"""Regression tests for the 2026-12-29 pass-1 fixes. Each fails on the 1.1.0 originals."""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    import perf_bisect as engine
    PAID = True
    CMD = [sys.executable, os.path.join(HERE, "cli.py")]
    import perf_demo
except ImportError:  # lite
    from perf_bisect_lite import engine, demo as perf_demo
    PAID = False
    CMD = [sys.executable, "-m", "perf_bisect_lite"]


def run(args, env=None, timeout=120):
    e = dict(os.environ)
    if env:
        e.update(env)
    return subprocess.run(CMD + args, capture_output=True, text=True, timeout=timeout, env=e, cwd=HERE if PAID else None)


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pbreg-")
        cls.repo = os.path.join(cls.tmp, "repo")
        cls.shas = perf_demo.create_demo_repo(cls.repo)

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def bis(self, *extra):
        return ["bisect", "--repo", self.repo, "--bench-cmd", sys.executable + " bench.py", "--allow-commands",
                "--good-ref", self.shas["c1"], "--mode", "metric_json", "--samples", "3", "--json"] + list(extra)


class TestNumericValidation(Base):
    def assertRejected(self, *extra):
        p = run(self.bis(*extra))
        self.assertEqual(p.returncode, 2, p.stdout[-300:] + p.stderr[-300:])
        self.assertNotIn("Traceback", p.stderr)
        self.assertTrue(p.stderr.startswith("error:"), p.stderr)

    def test_negative_samples_rejected(self):
        self.assertRejected("--samples", "-2")

    def test_zero_samples_rejected(self):
        self.assertRejected("--samples", "0")

    def test_negative_warmup_rejected(self):
        self.assertRejected("--warmup", "-1")

    def test_huge_samples_rejected_quickly(self):
        t0 = time.time()
        self.assertRejected("--samples", "99999999999")
        self.assertLess(time.time() - t0, 10)

    def test_huge_warmup_rejected(self):
        self.assertRejected("--warmup", "99999999999")

    def test_negative_ab_pairs_rejected(self):
        self.assertRejected("--ab-pairs", "-1")

    def test_nan_threshold_pct_rejected(self):
        self.assertRejected("--threshold-pct", "nan")

    def test_nan_threshold_abs_rejected(self):
        self.assertRejected("--threshold-abs", "nan")

    def test_nan_min_abs_delta_rejected(self):
        self.assertRejected("--min-abs-delta", "nan")

    def test_inf_threshold_pct_rejected(self):
        self.assertRejected("--threshold-pct", "inf")

    def test_inf_timeout_rejected(self):
        self.assertRejected("--timeout", "inf")

    def test_zero_max_commits_rejected(self):
        self.assertRejected("--max-commits", "0")

    def test_valid_run_still_proven(self):
        p = run(self.bis())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["status"], "proven")

    def test_engine_rejects_nan_threshold(self):
        with self.assertRaises(engine.PerfBisectError):
            engine.probe_perf_bisect(self.repo, [sys.executable, "bench.py"], good_ref=self.shas["c1"],
                                     allow_commands=True, threshold_pct=float("nan"))


class TestSignals(Base):
    def _interrupt(self, sig):
        td = tempfile.mkdtemp(prefix="pbreg-tmp-")
        p = subprocess.Popen(CMD + self.bis("--samples", "40"), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=dict(os.environ, TMPDIR=td), cwd=HERE if PAID else None,
                             # nohup/background launchers ignore SIGINT; start the child with the default handler.
                             preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        # Deterministic wait: signal only once the disposable worktree exists, i.e. the run is in progress.
        deadline = time.time() + 60
        while time.time() < deadline and p.poll() is None and not any(
                d.startswith("perf-bisect-") for d in os.listdir(td)):
            time.sleep(0.02)
        time.sleep(0.2)
        if p.poll() is not None:
            raise AssertionError("run finished before it could be interrupted")
        p.send_signal(sig)
        try:
            out, err = p.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            p.kill()
            out, err = p.communicate()
        # Under heavy load cleanup can lag the process exit; poll instead of a fixed sleep.
        deadline = time.time() + 10
        while time.time() < deadline and os.listdir(td):
            time.sleep(0.05)
        left = os.listdir(td)
        wts = subprocess.run(["git", "-C", self.repo, "worktree", "list"], capture_output=True, text=True).stdout
        return p.returncode, left, wts, err.decode("utf-8", "replace")

    def test_sigterm_cleans_temp_worktree(self):
        rc, left, wts, err = self._interrupt(signal.SIGTERM)
        self.assertEqual(left, [], "temp worktree left behind after SIGTERM")
        self.assertEqual(len(wts.strip().splitlines()), 1, wts)

    def test_ctrl_c_has_no_traceback(self):
        rc, left, wts, err = self._interrupt(signal.SIGINT)
        self.assertNotIn("Traceback", err)
        self.assertEqual(rc, 130)
        self.assertEqual(left, [])


@unittest.skipUnless(PAID, "paid-only output dirs, history and MCP")
class TestPaidErrors(Base):
    def test_ci_out_dir_is_file(self):
        f = os.path.join(self.tmp, "afile")
        with open(f, "w") as fh:
            fh.write("x")
        p = run(["ci-triage", "--repo", self.repo, "--bench-cmd", sys.executable + " bench.py", "--allow-commands",
                 "--good-ref", self.shas["c1"], "--mode", "metric_json", "--samples", "3", "--out-dir", f])
        self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(p.returncode, 2)

    def test_ci_out_dir_empty(self):
        p = run(["ci-triage", "--repo", self.repo, "--bench-cmd", sys.executable + " bench.py", "--allow-commands",
                 "--good-ref", self.shas["c1"], "--mode", "metric_json", "--samples", "3", "--out-dir", ""])
        self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(p.returncode, 2)

    def test_demo_out_dir_is_file(self):
        f = os.path.join(self.tmp, "bfile")
        with open(f, "w") as fh:
            fh.write("x")
        p = run(["demo", "--out-dir", f])
        self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(p.returncode, 2)

    def test_memory_dir_is_file(self):
        f = os.path.join(self.tmp, "cfile")
        with open(f, "w") as fh:
            fh.write("x")
        p = run(self.bis("--memory-dir", f))
        self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(p.returncode, 2)

    def test_mcp_deep_nesting_parse_error(self):
        p = subprocess.run(CMD + ["mcp"], input=b"[" * 100000 + b"]" * 100000 + b"\n", capture_output=True,
                           timeout=60, cwd=HERE)
        self.assertNotIn(b"Traceback", p.stderr)
        self.assertEqual(p.returncode, 0)
        self.assertIn(b"parse error", p.stdout)


if __name__ == "__main__":
    unittest.main()
