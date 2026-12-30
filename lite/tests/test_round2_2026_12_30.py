"""Round 2 regression tests (2026-12-30): noise-robust multi-regression, sublinear later scan,
SARIF and GitHub annotations, --fail-on-regression, 1.1.0 compatibility."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if os.path.basename(HERE) == "tests":
    HERE = os.path.dirname(HERE)
try:
    import perf_bisect as engine
    import cli as climod
    PAID = True
    CMD = [sys.executable, os.path.join(HERE, "cli.py")]
except ImportError:
    from perf_bisect_lite import engine
    from perf_bisect_lite import cli as climod
    PAID = False
    CMD = [sys.executable, "-m", "perf_bisect_lite"]

BENCH = '''import json, os
lv = float(open("level.txt").read().split()[0])
noise = float(open("noise.txt").read().split()[0]) if os.path.exists("noise.txt") else 0.0
c = os.environ.get("PB_COUNT")
if c:
    with open(c, "a") as fh:
        fh.write("x\\n")
c = ".pbcnt"
n = int(open(c).read()) if os.path.exists(c) else 0
open(c, "w").write(str(n + 1))
x = (n * 1103515245 + 12345) % 2147483648
j = ((x >> 8) % 10000) / 10000.0 - 0.5
print(json.dumps({"metric": lv * 100 + noise * 100 * j}))
'''
ENVG = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e.invalid", GIT_COMMITTER_NAME="t",
            GIT_COMMITTER_EMAIL="t@e.invalid")


def g(repo, *a, inp=None):
    return subprocess.run(["git", "-C", repo] + list(a), capture_output=True, text=True, env=ENVG,
                          check=True, input=inp).stdout.strip()


def make_repo(path, levels, noise=0.0, names=None):
    os.makedirs(path)
    g(path, "init", "-q", "-b", "main")
    shas = []
    for i, lv in enumerate(levels):
        with open(os.path.join(path, "bench.py"), "w") as fh:
            fh.write(BENCH)
        with open(os.path.join(path, "level.txt"), "w") as fh:
            fh.write("%s\n" % lv)
        if noise:
            with open(os.path.join(path, "noise.txt"), "w") as fh:
                fh.write("%s\n" % noise)
        fname = names[i] if names else "data.txt"
        mode = "a" if fname == "data.txt" else "w"
        with open(os.path.join(path, fname), mode) as fh:
            fh.write("c%d\n" % i)
        g(path, "add", "-A")
        g(path, "commit", "-qm", "c%d" % i)
        shas.append(g(path, "rev-parse", "HEAD"))
    return shas


def big_repo(path, n, culprit, second=None):
    os.makedirs(path)
    g(path, "init", "-q", "-b", "main")
    parts = []
    for i in range(n):
        lv = 1 if i < culprit else (3 if second is None or i < second else 6)
        msg = "c%d\n" % i
        parts.append("commit refs/heads/main\nmark :%d\ncommitter t <t@e.invalid> %d +0000\ndata %d\n%s" % (
            i + 1, 1700000000 + i, len(msg), msg))
        if i:
            parts.append("from :%d\n" % i)
        if i == 0:
            parts.append("M 100644 inline bench.py\ndata %d\n%s\n" % (len(BENCH.encode()), BENCH))
        data = "%d\n" % lv
        parts.append("M 100644 inline level.txt\ndata %d\n%s\n" % (len(data), data))
    subprocess.run(["git", "-C", path, "fast-import", "--quiet"], input="".join(parts).encode(), check=True, env=ENVG)
    return g(path, "rev-list", "--reverse", "HEAD").split()


def run(args, env=None):
    return subprocess.run(CMD + args, capture_output=True, text=True, timeout=600, env=env)


class Round2(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pbr2-")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def bisect(self, name, levels, noise=0.0, extra=(), names=None):
        repo = os.path.join(self.tmp, name)
        shas = make_repo(repo, levels, noise=noise, names=names)
        p = run(["bisect", "--repo", repo, "--bench-cmd", sys.executable + " bench.py", "--allow-commands",
                 "--good-ref", shas[0], "--mode", "metric_json", "--samples", "7", "--json"] + list(extra))
        return shas, p, json.loads(p.stdout) if p.stdout.strip().startswith("{") else {}

    def idx(self, shas, j):
        return [shas.index(r["sha"]) for r in j.get("regressions", [])]

    def test_three_regressions_all_reported_in_order(self):
        shas, p, j = self.bisect("three", [1, 2, 2, 4, 4, 8, 8])
        self.assertIn(j.get("status"), ("proven", "proven_via_fallback"), p.stderr)
        self.assertEqual(self.idx(shas, j), [1, 3, 5])

    def test_step_between_earlier_culprit_and_bisect_culprit_not_skipped(self):
        shas, p, j = self.bisect("mid", [1, 1, 3, 3, 3.6, 3.6, 9, 9])
        self.assertEqual(self.idx(shas, j), [2, 4, 6], p.stdout[-500:])

    def test_small_then_large_regression(self):
        shas, p, j = self.bisect("sl", [1, 1, 1.35, 1.35, 1.35, 8, 8])
        fb = (j.get("first_bad_commit") or {}).get("sha")
        self.assertEqual(shas.index(fb), 2)
        self.assertEqual(self.idx(shas, j), [2, 5])

    def test_heavy_noise_clean_repo_no_false_positive(self):
        for k, noise in enumerate((1.5, 3.0)):
            shas, p, j = self.bisect("clean%d" % k, [1] * 8, noise=noise)
            self.assertEqual(j.get("status"), "noisy_or_no_regression", p.stdout[-400:])
            self.assertFalse(j.get("regressions"))

    def test_later_scan_is_not_linear(self):
        repo = os.path.join(self.tmp, "big")
        shas = big_repo(repo, 400, 100, 300)
        p = run(["bisect", "--repo", repo, "--bench-cmd", sys.executable + " bench.py", "--allow-commands",
                 "--good-ref", shas[0], "--mode", "metric_json", "--samples", "3", "--warmup", "0",
                 "--max-commits", "500", "--json"])
        j = json.loads(p.stdout)
        self.assertEqual([shas.index(r["sha"]) for r in j["regressions"]], [100, 300])
        self.assertLess(j["commits_measured"], 120, "measured %s of 400 commits" % j.get("commits_measured"))

    @unittest.skipUnless(PAID, "SARIF output is a paid-edition feature")
    def test_sarif_structure(self):
        shas, p, j = self.bisect("sarif", [1, 1, 3, 3, 6, 6], extra=["--format", "sarif"])
        self.assertEqual(p.returncode, 0, p.stderr)
        doc = json.loads(p.stdout)
        self.assertEqual(doc["version"], "2.1.0")
        self.assertIsInstance(doc["runs"], list)
        self.assertEqual(len(doc["runs"]), 1)
        run_ = doc["runs"][0]
        self.assertIsInstance(run_["tool"]["driver"]["name"], str)
        rules = {r["id"] for r in run_["tool"]["driver"]["rules"]}
        self.assertEqual(len(run_["results"]), 2)
        for res in run_["results"]:
            self.assertIn(res["ruleId"], rules)
            self.assertIn(res["level"], ("none", "note", "warning", "error"))
            self.assertIsInstance(res["message"]["text"], str)
            for loc in res["locations"]:
                self.assertIsInstance(loc["physicalLocation"]["artifactLocation"]["uri"], str)

    def test_github_annotation_escaping(self):
        res = {"status": "proven", "regressions": [{
            "sha": "a" * 40, "short_sha": "a" * 10, "subject": "slow 100%\nnext::line",
            "changed_files": ["dir:name/a,b%c.txt", "we::ird\npath.py"]}]}
        lines = climod.github_annotations(res)
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertEqual(line.count("\n"), 0)
            head, msg = line[2:].split("::", 1)
            self.assertNotIn("%\n", msg)
            self.assertIn("%0A", msg)
            self.assertIn("%25", msg)
        self.assertIn("file=dir%3Aname/a%2Cb%25c.txt", lines[0])
        self.assertIn("file=we%3A%3Aird%0Apath.py", lines[1])

    def test_fail_on_regression_distinct_from_legacy(self):
        shas, p, j = self.bisect("fail", [1, 1, 3, 3])
        self.assertEqual(p.returncode, 0)
        shas, p2, j2 = self.bisect("fail2", [1, 1, 3, 3], extra=["--fail-on-regression"])
        self.assertEqual(p2.returncode, 1)
        shas, p3, j3 = self.bisect("failclean", [1, 1, 1, 1], extra=["--fail-on-regression"])
        self.assertEqual(j3.get("status"), "noisy_or_no_regression")
        self.assertEqual(p3.returncode, 0)

    def test_json_keeps_legacy_fields(self):
        shas, p, j = self.bisect("compat", [1, 1, 3, 3])
        for key in ("status", "summary", "first_bad_commit", "revert_proof", "measurements", "bisect_steps"):
            self.assertIn(key, j)


if __name__ == "__main__":
    unittest.main()
