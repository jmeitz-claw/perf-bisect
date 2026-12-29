import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from perf_bisect_lite.cli import main
from common_checks import run


class TestPerfBisectHardening(unittest.TestCase):
    def test_bad_sample_counts_rejected(self):
        for n in ("0", "-3"):
            code, out, err = run(main, ["measure", "--bench-cmd", "true", "--allow-commands", "--samples", n])
            self.assertEqual(code, 2)
            self.assertIn("--samples must be 1 or more", err)

    def test_missing_git_is_clean_error(self):
        old = os.environ.get("PATH", "")
        os.environ["PATH"] = "/nonexistent-dir-for-test"
        try:
            code, out, err = run(main, ["measure", "--bench-cmd", "true", "--allow-commands"])
        finally:
            os.environ["PATH"] = old
        self.assertEqual(code, 2)
        self.assertIn("git was not found", err)
        self.assertNotIn("Traceback", err)

    def test_not_a_repo(self):
        code, out, err = run(main, ["measure", "--repo", "/tmp", "--bench-cmd", "true", "--allow-commands"])
        self.assertNotEqual(code, 0)
        self.assertNotIn("Traceback", out + err)
