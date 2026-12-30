"""Round 3 regression tests: bounded displayed subjects, history warnings, documentation."""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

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

ENVG = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e.invalid",
            GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e.invalid")
LONG = "\u03bb" * 200 + "TAIL" + "Z" * 476
SHORT = "\u03bb" * 200 + "\u2026"


class Round3(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pbr3-")
        cls.repo = os.path.join(cls.tmp, "repo")
        os.mkdir(cls.repo)
        cls.git("init", "-q", "-b", "main")
        with open(os.path.join(cls.repo, "bench.py"), "w") as fh:
            fh.write('import json\nprint(json.dumps({"metric": float(open("level.txt").read())}))\n')
        cls.shas = []
        for i, (level, subject) in enumerate(((100, "start"), (100, "same"), (300, LONG), (600, "B" * 300))):
            with open(os.path.join(cls.repo, "level.txt"), "w") as fh:
                fh.write(str(level))
            with open(os.path.join(cls.repo, "data.txt"), "a") as fh:
                fh.write("%d\n" % i)
            cls.git("add", "-A")
            msg = os.path.join(cls.tmp, "message")
            with open(msg, "w", encoding="utf-8") as fh:
                fh.write(subject + "\n")
            cls.git("commit", "-q", "-F", msg)
            cls.shas.append(cls.git("rev-parse", "HEAD"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def git(cls, *args):
        return subprocess.run(["git", "-C", cls.repo] + list(args), env=ENVG, check=True,
                              capture_output=True, text=True, encoding="utf-8").stdout.strip()

    def run_cli(self, *extra, command="bisect", end=None):
        args = [command, "--repo", self.repo, "--bench-cmd", sys.executable + " bench.py",
                "--allow-commands", "--good-ref", self.shas[0], "--bad-ref", self.shas[end if end is not None else len(self.shas)-1],
                "--mode", "metric_json", "--samples", "3", "--warmup", "0"] + list(extra)
        return subprocess.run(CMD + args, capture_output=True, text=True, encoding="utf-8", timeout=120,
                              env=dict(os.environ, PYTHONPATH=HERE, PYTHONIOENCODING="utf-8"))

    def test_text_truncates_long_subject_and_json_keeps_it(self):
        p = self.run_cli()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("first_bad_commit: %s %s\n" % (self.shas[2][:10], SHORT), p.stdout)
        self.assertIn("First regressed commit %s (%s)" % (self.shas[2][:10], SHORT), p.stdout)
        self.assertNotIn("TAIL", p.stdout)
        j = self.run_cli("--json")
        self.assertEqual(j.returncode, 0, j.stderr)
        data = json.loads(j.stdout)
        self.assertEqual(data["first_bad_commit"]["subject"], LONG)
        self.assertIn(LONG, data["summary"])

    def test_annotations_truncate_every_long_subject(self):
        p = self.run_cli("--github-annotations")
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = [line for line in p.stdout.splitlines() if line.startswith("::")]
        self.assertTrue(lines)
        text = "\n".join(lines)
        self.assertIn("(" + SHORT + ")", text)
        self.assertIn("(" + "B" * 200 + "\u2026)", text)
        self.assertNotIn("TAIL", text)
        self.assertNotIn("B" * 201, text)

    def test_subject_boundary_and_sarif(self):
        def render(subject, sarif=False):
            res = {"status": "proven", "summary": "First regressed commit abc (%s): done." % subject,
                   "first_bad_commit": {"sha": "a" * 40, "short_sha": "abc", "subject": subject}}
            if sarif:
                return climod.sarif_report(res)["runs"][0]["results"][0]["message"]["text"]
            out = io.StringIO()
            with redirect_stdout(out):
                climod._emit(res, False)
            return out.getvalue()

        exact = render("x" * 200)
        self.assertIn("first_bad_commit: abc " + "x" * 200 + "\n", exact)
        self.assertNotIn("\u2026", exact)
        over = render("x" * 201)
        self.assertIn("abc (" + "x" * 200 + "\u2026): done.", over)
        # Annotations escape percent signs after truncating the original characters.
        ann = climod.github_annotations({"status": "proven", "regressions": [
            {"sha": "a" * 40, "subject": "%" * 201}]})
        self.assertIn("(" + "%25" * 200 + "\u2026)", ann[0])
        if PAID:
            self.assertEqual(render(LONG, sarif=True),
                             "Performance regression introduced by abc (%s)" % SHORT)
            self.assertIn("(" + "x" * 200 + ")", render("x" * 200, sarif=True))

    @unittest.skipUnless(PAID, "SARIF and PR comments are paid-only")
    def test_sarif_and_pr_comment_truncate_subjects(self):
        p = self.run_cli("--format", "sarif")
        self.assertEqual(p.returncode, 0, p.stderr)
        results = json.loads(p.stdout)["runs"][0]["results"]
        self.assertEqual(len(results), 2)
        self.assertIn("(" + SHORT + ")", results[0]["message"]["text"])
        self.assertIn("(" + "B" * 200 + "\u2026)", results[1]["message"]["text"])
        out = tempfile.mkdtemp(dir=self.tmp)
        c = self.run_cli("--out-dir", out, command="ci-triage")
        self.assertEqual(c.returncode, 0, c.stderr)
        self.assertIn(SHORT, c.stdout)
        self.assertNotIn("TAIL", c.stdout)

    @unittest.skipUnless(PAID, "history is paid-only")
    def test_unwritable_history_warns_and_keeps_exit_code(self):
        for end in (2, 3):
            with self.subTest(end=end):
                mem = tempfile.mkdtemp(dir=self.tmp)
                os.chmod(mem, 0o555)
                try:
                    if not os.access(mem, os.W_OK):
                        p = self.run_cli("--memory-dir", mem, "--json", end=end)
                        self.assertEqual(p.returncode, 2, p.stderr)
                        self.assertIn("warning: could not save regression history to " + mem, p.stderr)
                        self.assertIn("--memory-dir", p.stderr)
                        self.assertNotIn("Traceback", p.stderr)
                        self.assertEqual(os.listdir(mem), [])
                finally:
                    os.chmod(mem, 0o755)

    @unittest.skipUnless(PAID, "history is paid-only")
    def test_history_warning_independent_of_user_permissions(self):
        import perf_memory
        mem = tempfile.mkdtemp(dir=self.tmp)
        err = io.StringIO()
        with mock.patch.object(perf_memory, "_save", side_effect=PermissionError(13, "Permission denied")):
            with mock.patch.object(sys, "stderr", err):
                with self.assertRaises(PermissionError):
                    engine.probe_perf_bisect(self.repo, [sys.executable, "bench.py"], good_ref=self.shas[0],
                                             bad_ref=self.shas[2], mode="metric_json", samples=3, warmup=0,
                                             allow_commands=True, memory_dir=mem)
        self.assertIn("warning: could not save regression history to " + mem, err.getvalue())
        ok = self.run_cli("--memory-dir", mem, "--json", end=2)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertNotIn("warning:", ok.stderr)
        self.assertEqual(json.loads(ok.stdout)["history"]["record"]["status"], "recorded")

    def test_earlier_regression_keeps_legacy_measurement_fields(self):
        repo = os.path.join(self.tmp, "multi-contract")
        os.mkdir(repo)
        for name in ("bench.py",):
            shutil.copy(os.path.join(self.repo, name), os.path.join(repo, name))

        def git(*args):
            return subprocess.run(["git", "-C", repo] + list(args), env=ENVG, check=True,
                                  capture_output=True, text=True).stdout.strip()
        git("init", "-q", "-b", "main")
        shas = []
        for level in (100, 200, 200, 400, 400, 800, 800):
            with open(os.path.join(repo, "level.txt"), "w") as fh:
                fh.write(str(level))
            git("add", "-A")
            git("commit", "--allow-empty", "-qm", "level %d" % level)
            shas.append(git("rev-parse", "HEAD"))
        res = engine.probe_perf_bisect(repo, [sys.executable, "bench.py"], good_ref=shas[0],
                                       mode="metric_json", samples=3, warmup=0, allow_commands=True)
        self.assertEqual(res["status"], "proven")
        self.assertEqual(res["first_bad_commit"]["sha"], shas[1])
        m = res["first_bad_commit"]["measurement"]
        self.assertEqual(m.get("classification"), "regressed")
        self.assertIs(m.get("in_ambiguous_band"), False)

    def test_documentation_describes_current_behavior(self):
        tick = chr(96)
        for name in ("README.md", "CHANGELOG.md"):
            with self.subTest(file=name):
                path = os.path.join(HERE, name)
                self.assertTrue(os.path.isfile(path), name)
                with open(path, encoding="utf-8") as fh:
                    text = fh.read()
                self.assertNotIn("proven_via_fallback", text)
                for term in ("proven", "proof_method", "fallback", "regressions", "--exit-codes ci",
                             "--github-annotations", "--fail-on-regression", "--format sarif"):
                    self.assertIn(term, text, "%s missing %s" % (name, term))
                if not PAID:
                    self.assertTrue("paid edition" in text or "paid only" in text or name == "CHANGELOG.md")


if __name__ == "__main__":
    unittest.main()
