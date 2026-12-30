"""Round 1 regression tests (2026-12-29): multi-regression detection, proven_via_fallback, CI exit codes."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    import perf_bisect as engine
    PAID = True
    CMD = [sys.executable, os.path.join(HERE, "cli.py")]
except ImportError:
    from perf_bisect_lite import engine
    PAID = False
    CMD = [sys.executable, "-m", "perf_bisect_lite"]

BENCH = '''import json
lv = float(open("level.txt").read().split()[0])
print(json.dumps({"metric": lv * 100}))
'''
ENVG = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e.invalid", GIT_COMMITTER_NAME="t",
            GIT_COMMITTER_EMAIL="t@e.invalid")


def g(repo, *a):
    return subprocess.run(["git", "-C", repo] + list(a), capture_output=True, text=True, env=ENVG,
                          check=True).stdout.strip()


def make_repo(path, levels, touch_after=False):
    os.makedirs(path)
    g(path, "init", "-q", "-b", "main")
    shas = []
    for i, lv in enumerate(levels):
        with open(os.path.join(path, "bench.py"), "w") as fh:
            fh.write(BENCH)
        with open(os.path.join(path, "level.txt"), "w") as fh:
            fh.write("%s\n" % lv)
        with open(os.path.join(path, "data.txt"), "a") as fh:
            fh.write("c%d\n" % i)
        g(path, "add", "-A")
        g(path, "commit", "-qm", "c%d" % i)
        shas.append(g(path, "rev-parse", "HEAD"))
    return shas


def run(args):
    return subprocess.run(CMD + args, capture_output=True, text=True, timeout=300)


class Round1(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pbr1-")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def bis(self, repo, good, *extra):
        return ["bisect", "--repo", repo, "--bench-cmd", sys.executable + " bench.py", "--allow-commands",
                "--good-ref", good, "--mode", "metric_json", "--samples", "4", "--warmup", "0", "--json"] + list(extra)

    def result(self, repo, good, *extra):
        p = run(self.bis(repo, good, *extra))
        return p, json.loads(p.stdout)

    def test_two_regressions_reports_first(self):
        repo = os.path.join(self.tmp, "two")
        s = make_repo(repo, [1, 1, 3, 3, 6, 6])
        p, j = self.result(repo, s[0])
        self.assertEqual(j["first_bad_commit"]["sha"], s[2], j.get("summary"))
        self.assertEqual([r["sha"] for r in j["regressions"]], [s[2], s[4]])
        self.assertEqual(j["regression_count"], 2)
        self.assertTrue(j["multi_regression"]["detected"])
        self.assertEqual(j["multi_regression"]["bisect_culprit_sha"], s[4])

    def test_three_regressions_in_order(self):
        repo = os.path.join(self.tmp, "three")
        s = make_repo(repo, [1, 2, 2, 4, 4, 8])
        p, j = self.result(repo, s[0])
        self.assertEqual(j["first_bad_commit"]["sha"], s[1])
        self.assertEqual([r["sha"] for r in j["regressions"]], [s[1], s[3], s[5]])

    def test_single_regression_unchanged(self):
        repo = os.path.join(self.tmp, "single")
        s = make_repo(repo, [1, 1, 3, 3])
        p, j = self.result(repo, s[0])
        self.assertEqual(p.returncode, 0)
        self.assertEqual(j["first_bad_commit"]["sha"], s[2])
        self.assertEqual(j["regression_count"], 1)
        self.assertNotIn("multi_regression", j)
        self.assertIn(j["revert_proof"]["status"], ("proven_speedup", "conflict"))
        self.assertIn(j["status"], ("proven", "proven_via_fallback"))

    def test_revert_conflict_fallback_status(self):
        repo = os.path.join(self.tmp, "two_conflict")
        s = make_repo(repo, [1, 1, 3, 3, 6, 6])
        p, j = self.result(repo, s[0])
        self.assertEqual(j["revert_proof"]["status"], "conflict")
        self.assertEqual(j["status"], "proven"); self.assertEqual(j.get("proof_method"), "fallback")
        self.assertIn("status_detail", j)
        self.assertEqual(p.returncode, 0, "legacy exit code must stay 0 for a proven result")

    def test_ci_exit_codes(self):
        repo = os.path.join(self.tmp, "ci")
        s = make_repo(repo, [1, 1, 3, 3])
        self.assertEqual(run(self.bis(repo, s[0], "--exit-codes", "ci")).returncode, 1)
        self.assertEqual(run(self.bis(repo, s[0], "--exit-codes", "legacy")).returncode, 0)
        repo2 = os.path.join(self.tmp, "ci_none")
        s2 = make_repo(repo2, [1, 1, 1, 1])
        self.assertEqual(run(self.bis(repo2, s2[0], "--exit-codes", "ci")).returncode, 0)
        self.assertEqual(run(self.bis(repo2, s2[0])).returncode, 0)
        self.assertEqual(run(self.bis(repo2, "no-such-ref", "--exit-codes", "ci")).returncode, 2)
        self.assertEqual(run(self.bis(repo2, "no-such-ref")).returncode, 1)

    def test_ci_exit_code_mapping(self):
        mod = __import__("cli") if PAID else __import__("perf_bisect_lite.cli", fromlist=["cli"])
        self.assertEqual(mod.ci_exit_code("proven"), 1)
        self.assertEqual(mod.ci_exit_code("proven_via_fallback"), 1)
        self.assertEqual(mod.ci_exit_code("noisy_or_no_regression"), 0)
        self.assertEqual(mod.ci_exit_code("unknown_ref"), 2)
        self.assertEqual(mod.ci_exit_code("ambiguous_range"), 3)
        self.assertEqual(mod.ci_exit_code("endpoint_unmeasurable"), 3)


if __name__ == "__main__":
    unittest.main()
