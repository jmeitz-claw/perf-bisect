import json, os, shutil, sys, tempfile, unittest
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from perf_bisect_lite.cli import main
from common_checks import LiteChecks, PaidSymbolChecks, run


class TestPerfBisectLite(PaidSymbolChecks, LiteChecks, unittest.TestCase):
    main = staticmethod(main)
    gum = "https://meitzcraft7.gumroad.com/l/twbzdv"
    paid = [["mcp"], ["ci-triage"], ["history"]]
    package = "perf_bisect_lite"
    allowed_modules = {"__init__.py", "__main__.py", "cli.py", "engine.py", "demo.py"}

    def test_demo(self):
        code, out, err = run(main, ["demo"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("status: proven", out)
        self.assertIn("revert_proof: proven_speedup", out)

    def test_demo_json_via_bisect(self):
        from perf_bisect_lite import demo
        rep = demo.run_demo(keep_repo=True)
        try:
            repo = rep["demo"]["repo"]
            code, out, err = run(main, ["bisect", "--repo", repo, "--good-ref", rep["demo"]["commits"]["c1"],
                                        "--bench-cmd", sys.executable + " bench.py", "--mode", "metric_json",
                                        "--allow-commands", "--json"])
            self.assertEqual(code, 0, out + err)
            data = json.loads(out)
            self.assertEqual(data["first_bad_commit"]["sha"], rep["demo"]["expected_first_bad"])
            code, out, err = run(main, ["measure", "--repo", repo, "--ref", "HEAD", "--bench-cmd",
                                        sys.executable + " bench.py", "--mode", "metric_json", "--allow-commands"])
            self.assertEqual(code, 0, out + err)
            self.assertIn("status: measured", out)
        finally:
            shutil.rmtree(os.path.dirname(rep["demo"]["repo"]), ignore_errors=True)

    def test_engine_never_imports_history(self):
        import perf_bisect_lite.engine as e
        with open(e.__file__) as fh:
            src = fh.read()
        self.assertNotIn("perf_memory", src)


import json
import shutil
