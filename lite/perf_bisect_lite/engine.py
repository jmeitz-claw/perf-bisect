"""PerfBisect core engine: statistically gated performance-regression bisect.

Finds the first commit in a `good_ref..bad_ref` range whose benchmark is
regressed, using disposable `git worktree` checkouts so the target repository
is never modified. Every commit is measured with warmup + repeated samples;
a noise gate refuses to bisect when the good/bad endpoints are not clearly
separated, and a counterfactual revert of the first-bad commit on top of
`bad_ref` provides a two-sided proof.

Standard library only (Python 3.9+).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import sys
import threading
import statistics
import subprocess
import tempfile
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

__version__ = "1.1.1"

MODES = ("wall_ms", "max_rss_kb", "metric_json", "metric_regex")
DIRECTIONS = ("higher_is_worse", "lower_is_worse")

SHALLOW_CLONE_SUMMARY = ("Repository is a shallow clone and does not contain good_ref; increase fetch-depth "
                         "(e.g., fetch-depth: 50 or 0).")

# git subcommands the engine may run. Worktree add/remove only ever touch a
# disposable directory; checkout/reset/clean/revert only run inside that worktree.
_GIT_OK = {"rev-parse", "rev-list", "log", "show", "status", "worktree", "checkout", "reset", "clean",
           "revert", "ls-tree", "diff", "cat-file", "show-ref"}


class PerfBisectError(ValueError):
    """Invalid input (bad refs, bad overlay paths, bad mode, ...)."""


# ------------------------------------------------------------------ git ---
def _git(repo: str, args: List[str], check: bool = True, timeout: float = 120,
         extra_env: Optional[Dict[str, str]] = None, binary: bool = False) -> subprocess.CompletedProcess:
    if not args or args[0] not in _GIT_OK:
        raise PerfBisectError("git subcommand not allowed: %r" % (args[:1],))
    if args[0] == "worktree" and (len(args) < 2 or args[1] not in ("add", "remove", "list", "prune")):
        raise PerfBisectError("unsupported worktree subcommand")
    env = dict(os.environ)
    env.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_PAGER": "cat", "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"})
    if extra_env:
        env.update(extra_env)
    p = subprocess.run(["git", "--no-pager", "-C", repo] + list(args), capture_output=True,
                       timeout=timeout, env=env, shell=False)
    if not binary:
        p = subprocess.CompletedProcess(p.args, p.returncode, p.stdout.decode("utf-8", "replace"),
                                        p.stderr.decode("utf-8", "replace"))
    if check and p.returncode != 0:
        err = p.stderr if isinstance(p.stderr, str) else p.stderr.decode("utf-8", "replace")
        raise PerfBisectError("git %s failed: %s" % (" ".join(args[:2]), err.strip()[:300]))
    return p


def _is_git_repo(repo: str) -> bool:
    if not os.path.isdir(repo):
        return False
    p = _git(repo, ["rev-parse", "--git-dir"], check=False)
    return p.returncode == 0


def _resolve(repo: str, ref: str) -> Optional[str]:
    p = _git(repo, ["rev-parse", "--verify", "--quiet", "%s^{commit}" % ref], check=False)
    sha = p.stdout.strip()
    return sha if p.returncode == 0 and sha else None


def _is_shallow(repo: str) -> bool:
    p = _git(repo, ["rev-parse", "--is-shallow-repository"], check=False)
    return p.returncode == 0 and p.stdout.strip() == "true"


def _git_dir(repo: str) -> str:
    d = _git(repo, ["rev-parse", "--absolute-git-dir"]).stdout.strip()
    return d


def repo_fingerprint(repo: str) -> Dict[str, str]:
    """HEAD + branch + porcelain status + index hash + refs, to prove the target repo is unchanged."""
    head = _git(repo, ["rev-parse", "--verify", "--quiet", "HEAD"], check=False).stdout.strip()
    branch = _git(repo, ["rev-parse", "--abbrev-ref", "HEAD"], check=False).stdout.strip()
    status = _git(repo, ["status", "--porcelain", "--untracked-files=all"], check=False).stdout
    refs = _git(repo, ["show-ref"], check=False).stdout
    idx_hash = ""
    try:
        index = os.path.join(_git_dir(repo), "index")
        if os.path.isfile(index):
            with open(index, "rb") as fh:
                idx_hash = hashlib.sha256(fh.read()).hexdigest()
    except (OSError, PerfBisectError):
        idx_hash = ""
    return {"head": head, "branch": branch, "status": status, "refs": refs, "index_sha256": idx_hash}


def _worktrees(repo: str) -> List[str]:
    out = _git(repo, ["worktree", "list", "--porcelain"], check=False).stdout
    return [os.path.realpath(l.split(" ", 1)[1]) for l in out.splitlines() if l.startswith("worktree ")]


def commit_parents(repo: str, sha: str) -> List[str]:
    return _git(repo, ["rev-list", "--parents", "-n", "1", sha]).stdout.split()[1:]


def commit_changed_files(repo: str, sha: str) -> List[str]:
    """Files changed by sha relative to its first parent (works for merge and root commits)."""
    out = _git(repo, ["show", "--first-parent", "-m", "--name-only", "--format=", sha], check=False).stdout
    files: List[str] = []
    for line in out.splitlines():
        name = line.strip()
        if name and name not in files:
            files.append(name)
    return files


def commit_subject(repo: str, sha: str) -> str:
    return _git(repo, ["show", "-s", "--format=%s", sha], check=False).stdout.strip()


def commit_info(repo: str, sha: str) -> Dict[str, Any]:
    parents = commit_parents(repo, sha)
    return {"sha": sha, "short_sha": sha[:10], "subject": commit_subject(repo, sha),
            "parents": parents, "is_merge": len(parents) > 1,
            "changed_files": commit_changed_files(repo, sha)}


def check_repo_status(repo_path: str) -> Dict[str, Any]:
    """Read-only repository status: HEAD, branch, clean/dirty, shallow check."""
    repo = os.path.abspath(repo_path)
    if not _is_git_repo(repo):
        return {"status": "not_a_git_repo", "repo_path": repo}
    fp = repo_fingerprint(repo)
    dirty = [l for l in fp["status"].splitlines() if l.strip()]
    return {"status": "ok", "repo_path": repo, "head": fp["head"], "head_short": fp["head"][:10],
            "branch": fp["branch"], "clean": not dirty, "dirty_entries": dirty[:50],
            "is_shallow_repo": _is_shallow(repo), "worktrees": _worktrees(repo)}


def list_recent_commits(repo_path: str, max_commits: int = 20, ref: str = "HEAD") -> Dict[str, Any]:
    """Read-only first-parent commit log with changed files (merge commits diffed vs first parent)."""
    repo = os.path.abspath(repo_path)
    if not _is_git_repo(repo):
        return {"status": "not_a_git_repo", "repo_path": repo}
    sha = _resolve(repo, ref)
    if not sha:
        if _is_shallow(repo):
            return {"status": "shallow_clone", "repo_path": repo, "summary": SHALLOW_CLONE_SUMMARY}
        return {"status": "unknown_ref", "repo_path": repo, "ref": ref}
    n = max(1, int(max_commits))
    out = _git(repo, ["rev-list", "--first-parent", "-n", str(n), sha]).stdout
    commits = [commit_info(repo, s) for s in out.split()]
    return {"status": "ok", "repo_path": repo, "ref": ref, "sha": sha, "count": len(commits),
            "commits": commits}


# ----------------------------------------------------------- validation ---
def normalize_cmd(cmd: Any) -> Optional[List[str]]:
    if cmd is None:
        return None
    if isinstance(cmd, (list, tuple)):
        argv = [str(c) for c in cmd]
    else:
        argv = shlex.split(str(cmd))
    return argv or None


def normalize_overlay_paths(overlay_paths: Any) -> List[str]:
    """Validate overlay paths: relative, no '..' traversal, no leading '/'."""
    if overlay_paths is None:
        return []
    if isinstance(overlay_paths, str):
        overlay_paths = [p.strip() for p in overlay_paths.split(",")]
    out: List[str] = []
    for raw in overlay_paths:
        p = str(raw).strip()
        if not p:
            continue
        if "\x00" in p:
            raise PerfBisectError("invalid overlay path %r: contains NUL" % raw)
        norm = p.replace("\\", "/")
        if norm.startswith("/") or os.path.isabs(p) or re.match(r"^[A-Za-z]:", norm):
            raise PerfBisectError("invalid overlay path %r: must be a relative path (no leading '/')" % raw)
        parts = [c for c in norm.split("/") if c not in ("", ".")]
        if not parts:
            raise PerfBisectError("invalid overlay path %r: empty path" % raw)
        if ".." in parts:
            raise PerfBisectError("invalid overlay path %r: '..' traversal is not allowed" % raw)
        clean = "/".join(parts)
        if clean.split("/")[0] == ".git":
            raise PerfBisectError("invalid overlay path %r: may not point inside .git" % raw)
        if clean not in out:
            out.append(clean)
    return out


def normalize_skip_codes(skip_exit_codes: Any) -> Tuple[int, ...]:
    if skip_exit_codes is None:
        return (125,)
    if isinstance(skip_exit_codes, str):
        skip_exit_codes = [c.strip() for c in skip_exit_codes.split(",") if c.strip()]
    if isinstance(skip_exit_codes, int):
        skip_exit_codes = [skip_exit_codes]
    try:
        return tuple(int(c) for c in skip_exit_codes)
    except (TypeError, ValueError):
        raise PerfBisectError("skip_exit_codes must be integers, got %r" % (skip_exit_codes,))


def _load_overlay(repo: str, bad_sha: str, paths: List[str]) -> List[Dict[str, Any]]:
    files: List[Dict[str, Any]] = []
    for rel in paths:
        tree = _git(repo, ["ls-tree", "-z", bad_sha, "--", rel], check=False)
        entries = [e for e in tree.stdout.split("\x00") if e]
        if tree.returncode != 0 or not entries:
            raise PerfBisectError("overlay path %r does not exist in bad_ref %s" % (rel, bad_sha[:10]))
        meta, _, _name = entries[0].partition("\t")
        bits = meta.split()
        mode, otype = (bits[0], bits[1]) if len(bits) >= 2 else ("", "")
        if otype != "blob" or mode not in ("100644", "100755", "120000"):
            raise PerfBisectError("overlay path %r is not a regular file in bad_ref %s" % (rel, bad_sha[:10]))
        blob = _git(repo, ["show", "%s:%s" % (bad_sha, rel)], binary=True)
        files.append({"path": rel, "mode": mode, "data": blob.stdout})
    return files


def _apply_overlay(wt: str, files: List[Dict[str, Any]], only: Optional[Iterable[str]] = None) -> List[str]:
    written: List[str] = []
    for f in files:
        if only is not None and f["path"] not in only:
            continue
        dest = os.path.join(wt, *f["path"].split("/"))
        parent = os.path.dirname(dest)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        if os.path.isdir(dest) and not os.path.islink(dest):
            shutil.rmtree(dest)
        elif os.path.lexists(dest):
            os.remove(dest)
        if f["mode"] == "120000":
            os.symlink(os.fsdecode(f["data"]), dest)
        else:
            with open(dest, "wb") as fh:
                fh.write(f["data"])
            os.chmod(dest, 0o755 if f["mode"] == "100755" else 0o644)
        written.append(f["path"])
    return written


# ---------------------------------------------------------- measurement ---
def _percentile(sorted_vals: Sequence[float], q: float) -> float:
    """Linear-interpolation percentile (same as statistics 'inclusive' quartiles)."""
    if not sorted_vals:
        raise ValueError("empty")
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = (len(sorted_vals) - 1) * q
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return float(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac)


def summarize_samples(samples: Sequence[float]) -> Dict[str, Any]:
    vals = [float(s) for s in samples]
    srt = sorted(vals)
    med = float(statistics.median(srt))
    mad = float(statistics.median([abs(v - med) for v in srt]))
    q1 = _percentile(srt, 0.25)
    q3 = _percentile(srt, 0.75)
    return {"median": med, "mean": float(statistics.mean(vals)), "min": srt[0], "max": srt[-1],
            "iqr": q3 - q1, "p25": q1, "p75": q3, "mad": mad, "samples": vals, "n": len(vals)}


def _extract_metric(mode: str, stdout: str, metric_key: str, regex: Optional[Any]) -> Tuple[Optional[float], str]:
    if mode == "metric_json":
        for line in reversed(stdout.splitlines()):
            s = line.strip()
            if not (s.startswith("{") and s.endswith("}")):
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if isinstance(obj, dict):
                if metric_key not in obj:
                    return None, "JSON object has no key %r" % metric_key
                try:
                    return float(obj[metric_key]), ""
                except (TypeError, ValueError):
                    return None, "metric %r is not numeric: %r" % (metric_key, obj[metric_key])
        return None, "no JSON object line found in stdout"
    if mode == "metric_regex":
        matches = list(regex.finditer(stdout))
        if not matches:
            return None, "metric_regex did not match stdout"
        try:
            return float(matches[-1].group(1)), ""
        except (TypeError, ValueError, IndexError):
            return None, "metric_regex group 1 is not a number"
    return None, "unsupported mode"


class RunResult:
    """Outcome of one benchmark execution."""

    def __init__(self, code: Optional[int], out: str, err: str, wall_ms: float, timed_out: bool,
                 max_rss_kb: Optional[float]) -> None:
        self.code = code
        self.out = out
        self.err = err
        self.wall_ms = wall_ms
        self.timed_out = timed_out
        self.max_rss_kb = max_rss_kb


def _normalize_maxrss(ru_maxrss: float) -> float:
    """ru_maxrss is kilobytes on Linux, bytes on macOS/Darwin."""
    if sys.platform == "darwin":
        return float(ru_maxrss) / 1024.0
    return float(ru_maxrss)


def _kill_group(proc: "subprocess.Popen[bytes]") -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def _run_once(wt: str, argv: List[str], timeout: float) -> RunResult:
    """Run bench once in its own session/process group.

    Returns a RunResult. On timeout the whole process group is killed (so grandchildren
    spawned by shell wrappers cannot outlive the timeout). Peak RSS of the child is read
    from os.wait4() rusage and normalized to KB.
    """
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    t0 = time.perf_counter_ns()
    try:
        proc = subprocess.Popen(argv, cwd=wt, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                start_new_session=True, shell=False)
    except OSError as exc:
        return RunResult(127, "", "could not execute bench_cmd: %s" % exc, 0.0, False, None)
    bufs: Dict[str, bytes] = {"out": b"", "err": b""}

    def _drain(name: str, pipe: Any) -> None:
        try:
            bufs[name] = pipe.read() or b""
        except (OSError, ValueError):
            bufs[name] = b""

    threads = [threading.Thread(target=_drain, args=("out", proc.stdout), daemon=True),
               threading.Thread(target=_drain, args=("err", proc.stderr), daemon=True)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + max(0.0, float(timeout))
    timed_out = False
    status = 0
    rss: Optional[float] = None
    while True:
        try:
            pid, status, ru = os.wait4(proc.pid, os.WNOHANG)
        except ChildProcessError:
            pid, ru = proc.pid, None
            status = 0
        if pid == proc.pid:
            if ru is not None:
                rss = _normalize_maxrss(ru.ru_maxrss)
            break
        if time.monotonic() >= deadline:
            timed_out = True
            _kill_group(proc)
            try:
                _pid, status, ru = os.wait4(proc.pid, 0)
                rss = _normalize_maxrss(ru.ru_maxrss)
            except ChildProcessError:
                pass
            break
        time.sleep(0.002)
    t1 = time.perf_counter_ns()
    for t in threads:
        t.join(5.0)
    # If a grandchild kept the pipes open after the child exited, kill the group.
    if any(t.is_alive() for t in threads):
        _kill_group(proc)
        for t in threads:
            t.join(2.0)
    for pipe in (proc.stdout, proc.stderr):
        try:
            if pipe is not None:
                pipe.close()
        except OSError:
            pass
    if timed_out:
        code: Optional[int] = None
    elif os.WIFEXITED(status):
        code = os.WEXITSTATUS(status)
    elif os.WIFSIGNALED(status):
        code = -os.WTERMSIG(status)
    else:
        code = proc.poll()
    proc.returncode = code if code is not None else -signal.SIGKILL
    return RunResult(code, bufs["out"].decode("utf-8", "replace"), bufs["err"].decode("utf-8", "replace"),
                     (t1 - t0) / 1e6, timed_out, rss)



MAX_RUNS_PER_COMMIT = 10000


def _check_count(name: str, value: Any, minimum: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError, OverflowError):
        raise PerfBisectError("%s must be an integer, got %r" % (name, value))
    if v < minimum:
        raise PerfBisectError("%s must be %d or more (got %d)" % (name, minimum, v))
    if v > MAX_RUNS_PER_COMMIT:
        raise PerfBisectError("%s must be at most %d (got %d)" % (name, MAX_RUNS_PER_COMMIT, v))
    return v


def _check_finite_nonneg(name: str, value: Any) -> float:
    try:
        v = float(value or 0.0)
    except (TypeError, ValueError, OverflowError):
        raise PerfBisectError("%s must be a number, got %r" % (name, value))
    if not math.isfinite(v):
        raise PerfBisectError("%s must be a finite number, got %r" % (name, value))
    if v < 0:
        raise PerfBisectError("%s must be >= 0" % name)
    return v


class BenchSpec:
    def __init__(self, bench_cmd: Any, mode: str = "wall_ms", metric_key: str = "metric",
                 metric_regex: Optional[str] = None, direction: str = "higher_is_worse",
                 warmup: int = 1, samples: int = 5, extra_samples: int = 3, timeout: float = 120,
                 setup_cmd: Any = None, skip_exit_codes: Any = (125,), timeout_as_bad: bool = True,
                 max_samples: Optional[int] = None) -> None:
        self.argv = normalize_cmd(bench_cmd)
        if not self.argv:
            raise PerfBisectError("bench_cmd is required")
        if mode not in MODES:
            raise PerfBisectError("mode must be one of %s, got %r" % (", ".join(MODES), mode))
        if direction not in DIRECTIONS:
            raise PerfBisectError("direction must be one of %s, got %r" % (", ".join(DIRECTIONS), direction))
        self.mode = mode
        self.metric_key = metric_key or "metric"
        self.regex = None
        if mode == "metric_regex":
            if not metric_regex:
                raise PerfBisectError("metric_regex is required for mode='metric_regex'")
            try:
                self.regex = re.compile(metric_regex, re.MULTILINE)
            except re.error as exc:
                raise PerfBisectError("invalid metric_regex: %s" % exc)
            if self.regex.groups < 1:
                raise PerfBisectError("metric_regex must contain a capture group for the metric value")
        self.metric_regex = metric_regex
        self.direction = direction
        self.warmup = _check_count("warmup", warmup, 0)
        self.samples = _check_count("samples", samples, 1)
        self.extra_samples = _check_count("extra_samples", extra_samples, 0)
        self.timeout = float(timeout)
        if not math.isfinite(self.timeout):
            raise PerfBisectError("timeout must be a finite number of seconds, got %r" % (timeout,))
        if self.timeout <= 0:
            raise PerfBisectError("timeout must be > 0 seconds")
        self.setup_argv = normalize_cmd(setup_cmd)
        self.skip_codes = normalize_skip_codes(skip_exit_codes)
        self.timeout_as_bad = bool(timeout_as_bad)
        if max_samples:
            self.max_samples = max(self.samples, _check_count("max_samples", max_samples, 1))
        else:
            self.max_samples = self.samples * 2

    @property
    def label(self) -> str:
        return " ".join(shlex.quote(a) for a in self.argv or [])

    def to_dict(self) -> Dict[str, Any]:
        return {"bench_cmd": self.label, "mode": self.mode, "metric_key": self.metric_key,
                "metric_regex": self.metric_regex, "direction": self.direction, "warmup": self.warmup,
                "samples": self.samples, "extra_samples": self.extra_samples,
                "setup_cmd": " ".join(shlex.quote(a) for a in self.setup_argv) if self.setup_argv else None,
                "skip_exit_codes": list(self.skip_codes), "timeout": self.timeout,
                "timeout_as_bad": self.timeout_as_bad, "max_samples": self.max_samples}


def _reset_worktree(wt: str, sha: str) -> None:
    _git(wt, ["checkout", "--force", "--detach", "--quiet", sha])
    _git(wt, ["reset", "--hard", "--quiet", sha], check=False)
    _git(wt, ["clean", "-ffdxq"], check=False)


def _prepare(wt: str, sha: str, overlay: List[Dict[str, Any]], spec: BenchSpec) -> Tuple[bool, str, Optional[int]]:
    """Reset to sha, clean, overlay, setup. Returns (ok, reason, exit_code)."""
    _reset_worktree(wt, sha)
    if overlay:
        _apply_overlay(wt, overlay)
    if spec.setup_argv:
        rr = _run_once(wt, spec.setup_argv, spec.timeout)
        code, err, timed_out = rr.code, rr.err, rr.timed_out
        if code != 0:
            why = "setup_cmd timed out" if timed_out else "setup_cmd failed (exit %s)" % code
            tail = [l for l in err.splitlines() if l.strip()]
            if tail:
                why += ": " + tail[-1].strip()[:200]
            return False, why, code
    return True, "", 0


def _collect(wt: str, spec: BenchSpec, count: int, record: bool) -> Tuple[List[float], Optional[Dict[str, Any]]]:
    """Run bench count times. Returns (values, failure) where failure describes a skip/error/timeout."""
    vals: List[float] = []
    for _ in range(count):
        rr = _run_once(wt, spec.argv or [], spec.timeout)
        code, out, err, wall, timed_out = rr.code, rr.out, rr.err, rr.wall_ms, rr.timed_out
        if timed_out:
            return vals, {"reason": "bench_cmd timed out after %.1fs" % spec.timeout, "exit_code": None,
                          "skip_code": False, "timed_out": True}
        if code != 0:
            tail = [l for l in (err or out).splitlines() if l.strip()]
            reason = "bench_cmd exit %s" % code
            if code in spec.skip_codes:
                reason += " (skip exit code)"
            if tail:
                reason += ": " + tail[-1].strip()[:200]
            return vals, {"reason": reason, "exit_code": code, "skip_code": code in spec.skip_codes}
        if not record:
            continue
        if spec.mode == "wall_ms":
            vals.append(wall)
        elif spec.mode == "max_rss_kb":
            if rr.max_rss_kb is None:
                return vals, {"reason": "peak RSS unavailable from wait4", "exit_code": code, "skip_code": False}
            vals.append(float(rr.max_rss_kb))
        else:
            v, why = _extract_metric(spec.mode, out, spec.metric_key, spec.regex)
            if v is None or not math.isfinite(v):
                return vals, {"reason": "metric extraction failed: %s" % (why or "non-finite metric"),
                              "exit_code": code, "skip_code": False}
            vals.append(v)
    return vals, None


def _timed_out_record(rec: Dict[str, Any], spec: BenchSpec) -> Dict[str, Any]:
    rec.update({"measurable": True, "timed_out": True, "median": None, "samples": [], "n": 0,
                "extra_samples_taken": 0,
                "timeout_note": "bench_cmd timed out after %.1fs; treated as regressed (timeout_as_bad)"
                                % spec.timeout})
    return rec


def measure_checkout(wt: str, sha: str, overlay: List[Dict[str, Any]], spec: BenchSpec,
                     label: str = "") -> Dict[str, Any]:
    """Prepare the worktree at sha and measure it (warmup + samples)."""
    rec: Dict[str, Any] = {"sha": sha, "short_sha": sha[:10], "label": label, "subject": commit_subject(wt, sha)}
    ok, why, code = _prepare(wt, sha, overlay, spec)
    if not ok:
        rec.update({"measurable": False, "skip_reason": why, "exit_code": code})
        return rec
    _vals, fail = _collect(wt, spec, spec.warmup, record=False)
    if fail and fail.get("timed_out") and spec.timeout_as_bad:
        return _timed_out_record(rec, spec)
    if fail:
        rec.update({"measurable": False, "skip_reason": "warmup: " + fail["reason"], "exit_code": fail["exit_code"],
                    "timed_out": bool(fail.get("timed_out"))})
        return rec
    vals, fail = _collect(wt, spec, spec.samples, record=True)
    if fail and fail.get("timed_out") and spec.timeout_as_bad:
        return _timed_out_record(rec, spec)
    if fail:
        rec.update({"measurable": False, "skip_reason": fail["reason"], "exit_code": fail["exit_code"],
                    "timed_out": bool(fail.get("timed_out"))})
        return rec
    rec.update(summarize_samples(vals))
    rec.update({"measurable": True, "extra_samples_taken": 0, "timed_out": False})
    return rec


def add_samples(wt: str, rec: Dict[str, Any], spec: BenchSpec, count: int) -> Optional[str]:
    """Take additional recorded samples on the CURRENT worktree state and recompute stats."""
    if count <= 0:
        return None
    if rec.get("timed_out"):
        return None
    vals, fail = _collect(wt, spec, count, record=True)
    if fail:
        if fail.get("timed_out") and spec.timeout_as_bad:
            rec["timed_out"] = True
            rec["median"] = None
            return None
        return fail["reason"]
    merged = list(rec["samples"]) + vals
    keep = {k: rec[k] for k in ("sha", "short_sha", "label", "subject", "measurable")}
    extra = int(rec.get("extra_samples_taken", 0)) + len(vals)
    rec.clear()
    rec.update(keep)
    rec.update(summarize_samples(merged))
    rec["extra_samples_taken"] = extra
    return None


# ------------------------------------------------------------ statistics ---
def regression_delta(good_median: float, value: float, direction: str) -> Tuple[float, Optional[float]]:
    """Absolute and percent change in the regression direction (positive = worse)."""
    if direction == "higher_is_worse":
        d = value - good_median
    else:
        d = good_median - value
    if good_median == 0:
        pct: Optional[float] = 0.0 if d == 0 else (math.inf if d > 0 else -math.inf)
    else:
        pct = d / abs(good_median) * 100.0
    return d, pct


# ------------------------------------------- significance statistics ---
def _ranks(values: Sequence[float]) -> Tuple[List[float], float]:
    """Average ranks (1-based) and tie correction term sum(t^3 - t)."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    tie_term = 0.0
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        t = j - i + 1
        tie_term += t ** 3 - t
        i = j + 1
    return ranks, float(tie_term)


def _exact_mwu_counts(n1: int, n2: int) -> List[int]:
    """Number of arrangements with each U value (no ties), via the Mann-Whitney recurrence."""
    table = [[0] * (n1 * n2 + 1) for _ in range(n2 + 1)]
    for j in range(n2 + 1):
        table[j][0] = 1
    # f(i, j, u) built iteratively over i
    prev = table
    for i in range(1, n1 + 1):
        cur = [[0] * (n1 * n2 + 1) for _ in range(n2 + 1)]
        for j in range(n2 + 1):
            for u in range(i * j + 1):
                v = prev[j][u - j] if u - j >= 0 else 0
                w = cur[j - 1][u] if j >= 1 else 0
                cur[j][u] = v + w
        prev = cur
    return prev[n2][: n1 * n2 + 1]


def mann_whitney_u(a: Sequence[float], b: Sequence[float]) -> Dict[str, Any]:
    """Two-sided Mann-Whitney U test (pure stdlib).

    Exact distribution when min(n) <= 20 and there are no ties; otherwise the normal
    approximation with tie correction and continuity correction.
    """
    x = [float(v) for v in a]
    y = [float(v) for v in b]
    n1, n2 = len(x), len(y)
    if n1 == 0 or n2 == 0:
        return {"u": None, "p_value": None, "method": "insufficient_samples", "n1": n1, "n2": n2}
    ranks, tie_term = _ranks(x + y)
    r1 = sum(ranks[:n1])
    u1 = r1 - n1 * (n1 + 1) / 2.0
    u2 = n1 * n2 - u1
    u = min(u1, u2)
    ties = tie_term > 0
    if not ties and min(n1, n2) <= 20 and n1 * n2 <= 4000:
        counts = _exact_mwu_counts(n1, n2)
        total = float(sum(counts))
        k = int(math.floor(u))
        lower = sum(counts[: k + 1]) / total
        p = min(1.0, 2.0 * lower)
        method = "exact"
    else:
        n = n1 + n2
        mu = n1 * n2 / 2.0
        var = n1 * n2 / 12.0 * ((n + 1) - (tie_term / (n * (n - 1)) if n > 1 else 0.0))
        if var <= 0:
            p = 1.0
        else:
            z = (abs(u1 - mu) - 0.5) / math.sqrt(var)
            z = max(0.0, z)
            p = min(1.0, math.erfc(z / math.sqrt(2.0)))
        method = "normal_tie_corrected" if ties else "normal"
    return {"u": u, "u1": u1, "p_value": p, "method": method, "n1": n1, "n2": n2, "ties": ties}


def cliffs_delta(a: Sequence[float], b: Sequence[float]) -> Optional[float]:
    """Cliff's delta: P(b > a) - P(b < a). Positive means b tends to be larger than a."""
    if not a or not b:
        return None
    gt = lt = 0
    for vb in b:
        for va in a:
            if vb > va:
                gt += 1
            elif vb < va:
                lt += 1
    return (gt - lt) / float(len(a) * len(b))


def compare_samples(a: Sequence[float], b: Sequence[float], direction: str) -> Dict[str, Any]:
    """Significance of b vs a: Mann-Whitney p-value plus Cliff's delta oriented so positive = b worse."""
    mw = mann_whitney_u(a, b)
    cd = cliffs_delta(a, b)
    worse = None if cd is None else (cd if direction == "higher_is_worse" else -cd)
    p = mw.get("p_value")
    return {"mann_whitney": mw, "p_value": p, "cliffs_delta_b_worse": worse,
            "significant_0_05": bool(p is not None and p < 0.05)}


def _overlap(a_lo: float, a_hi: float, b_lo: float, b_hi: float) -> bool:
    return a_lo <= b_hi and b_lo <= a_hi


def separation_check(good: Dict[str, Any], bad: Dict[str, Any], direction: str, threshold_pct: float,
                     threshold_abs: float, noise_guard: bool, min_abs_delta: float = 0.0) -> Dict[str, Any]:
    if bad.get("timed_out") and not good.get("timed_out"):
        return {"separated": True, "delta_abs": None, "delta_pct": None, "reasons": [],
                "noise_guard": bool(noise_guard), "minmax_overlap": False, "iqr_overlap": False,
                "mad_sum": None, "median_gap": None, "noisy": False, "threshold_pct": threshold_pct,
                "threshold_abs": threshold_abs, "min_abs_delta": min_abs_delta, "bad_timed_out": True,
                "significance": None}
    d_abs, d_pct = regression_delta(good["median"], bad["median"], direction)
    reasons: List[str] = []
    if d_pct is None or d_pct < threshold_pct:
        reasons.append("regression %.2f%% is below threshold_pct %.2f%%" % (d_pct or 0.0, threshold_pct))
    if threshold_abs and d_abs < threshold_abs:
        reasons.append("regression %.6g is below threshold_abs %.6g" % (d_abs, threshold_abs))
    if min_abs_delta and d_abs < min_abs_delta:
        reasons.append("regression %.6g is below min_abs_delta %.6g (absolute floor)" % (d_abs, min_abs_delta))
    gap = abs(bad["median"] - good["median"])
    mad_sum = good["mad"] + bad["mad"]
    minmax_overlap = _overlap(good["min"], good["max"], bad["min"], bad["max"])
    iqr_overlap = _overlap(good["p25"], good["p75"], bad["p25"], bad["p75"])
    noisy = False
    if noise_guard and (minmax_overlap or iqr_overlap) and mad_sum > 0 and gap <= 2.0 * mad_sum:
        noisy = True
        reasons.append("sample ranges overlap and |bad_median - good_median| %.6g <= 2*(good_mad + bad_mad) %.6g"
                       % (gap, 2.0 * mad_sum))
    sig = compare_samples(good.get("samples") or [], bad.get("samples") or [], direction)
    return {"separated": not reasons, "delta_abs": d_abs, "delta_pct": d_pct, "reasons": reasons,
            "noise_guard": bool(noise_guard), "minmax_overlap": minmax_overlap, "iqr_overlap": iqr_overlap,
            "mad_sum": mad_sum, "median_gap": gap, "noisy": noisy,
            "threshold_pct": threshold_pct, "threshold_abs": threshold_abs, "min_abs_delta": min_abs_delta,
            "significance": sig}


def classify(median: float, cutoff: float, direction: str) -> str:
    if direction == "higher_is_worse":
        # A median exactly on the cutoff (e.g. the first of two equal slowdowns) counts as regressed,
        # so the earlier commit is blamed and the revert proof can expose the second slowdown.
        return "regressed" if median >= cutoff else "fast"
    return "regressed" if median <= cutoff else "fast"


def _json_safe(obj: Any) -> Any:
    if isinstance(obj, float):
        if math.isinf(obj):
            return "inf" if obj > 0 else "-inf"
        if math.isnan(obj):
            return None
        return obj
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj


# --------------------------------------------------------------- bisect ---
def _borderline(rec: Dict[str, Any], cutoff: float, band: Tuple[float, float], good: Dict[str, Any],
                bad: Dict[str, Any]) -> bool:
    """Borderline if the median is inside the ambiguous band, the IQR straddles the cutoff, or the
    commit's IQR overlaps both endpoint IQRs (high dispersion)."""
    if rec.get("timed_out") or rec.get("median") is None:
        return False
    med = rec["median"]
    if band[0] <= med <= band[1]:
        return True
    if rec["p25"] <= cutoff <= rec["p75"]:
        return True
    if good.get("median") is not None and bad.get("median") is not None and not bad.get("timed_out"):
        if (_overlap(rec["p25"], rec["p75"], good["p25"], good["p75"])
                and _overlap(rec["p25"], rec["p75"], bad["p25"], bad["p75"])):
            return True
    return False


def _pick_candidate(good_idx: int, bad_idx: int, skipped: set) -> Optional[int]:
    mid = (good_idx + bad_idx) // 2
    order = [mid]
    for d in range(1, bad_idx - good_idx + 1):
        order.append(mid + d)
        order.append(mid - d)
    for c in order:
        if good_idx < c < bad_idx and c not in skipped:
            return c
    return None


# ------------------------------------------------------- signal cleanup ---
# Disposable worktrees created by this process, removed on SIGTERM/SIGHUP so a
# killed run does not leave temp checkouts or stale worktree registrations.
_LIVE_WORKTREES: List["_Worktree"] = []
_SIGNALS_INSTALLED = False


def _cleanup_live_worktrees() -> None:
    for holder in list(_LIVE_WORKTREES):
        try:
            holder.__exit__(None, None, None)
        except Exception:
            pass


def _install_signal_cleanup() -> None:
    global _SIGNALS_INSTALLED
    if _SIGNALS_INSTALLED or threading.current_thread() is not threading.main_thread():
        return
    import atexit
    atexit.register(_cleanup_live_worktrees)
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            prev = signal.getsignal(sig)

            def handler(signum: int, frame: Any, prev: Any = prev) -> None:
                _cleanup_live_worktrees()
                if callable(prev) and prev not in (signal.SIG_DFL, signal.SIG_IGN):
                    prev(signum, frame)
                    return
                signal.signal(signum, signal.SIG_DFL)
                os.kill(os.getpid(), signum)

            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass
    _SIGNALS_INSTALLED = True


class _Worktree:
    def __init__(self, repo: str, sha: str) -> None:
        self.repo = repo
        self.sha = sha
        self.tmp_parent = ""
        self.path = ""
        self.added = False

    def __enter__(self) -> "_Worktree":
        _install_signal_cleanup()
        self.tmp_parent = tempfile.mkdtemp(prefix="perf-bisect-")
        _LIVE_WORKTREES.append(self)
        self.path = os.path.join(self.tmp_parent, "wt")
        try:
            _git(self.repo, ["worktree", "add", "--detach", "--quiet", self.path, self.sha])
        except BaseException:
            self.__exit__(None, None, None)
            raise
        self.added = True
        return self

    def __exit__(self, *exc: Any) -> None:
        if self.added:
            _git(self.repo, ["worktree", "remove", "--force", self.path], check=False)
        if self.tmp_parent:
            shutil.rmtree(self.tmp_parent, ignore_errors=True)
        _git(self.repo, ["worktree", "prune"], check=False)
        if self in _LIVE_WORKTREES:
            _LIVE_WORKTREES.remove(self)

    def removed(self) -> bool:
        return (bool(self.tmp_parent) and not os.path.exists(self.tmp_parent)
                and os.path.realpath(self.path or "/") not in _worktrees(self.repo))


def _early(result: Dict[str, Any], status: str, summary: str) -> Dict[str, Any]:
    result.update({"status": status, "summary": summary, "reason": summary})
    return _json_safe(result)


def _history(repo: str, good_sha: str, bad_sha: str) -> Optional[List[str]]:
    """First-parent commits in good..bad, oldest first. None if good is not an ancestor of bad."""
    anc = _git(repo, ["rev-list", "--first-parent", bad_sha], check=False).stdout.split()
    if good_sha not in anc:
        # good may be an ancestor through a non-first-parent path; fall back to merge-base check
        mb = _git(repo, ["rev-list", "--count", "%s..%s" % (good_sha, bad_sha)], check=False)
        if mb.returncode != 0:
            return None
        full = _git(repo, ["rev-list", bad_sha], check=False).stdout.split()
        if good_sha not in full:
            return None
    out = _git(repo, ["rev-list", "--first-parent", "--reverse", "%s..%s" % (good_sha, bad_sha)]).stdout
    return out.split()


def probe_perf_bisect(repo_path: str, bench_cmd: Any, good_ref: Optional[str] = None, bad_ref: str = "HEAD",
                      mode: str = "wall_ms", metric_key: str = "metric", metric_regex: Optional[str] = None,
                      direction: str = "higher_is_worse", warmup: int = 1, samples: int = 5,
                      extra_samples: int = 3, threshold_pct: float = 20.0, threshold_abs: float = 0.0,
                      noise_guard: bool = True, max_commits: int = 30, timeout: float = 120,
                      allow_commands: bool = False, verify_revert: bool = True,
                      overlay_paths: Optional[Any] = None, skip_exit_codes: Any = (125,),
                      setup_cmd: Optional[Any] = None, cmd_timeout: Optional[float] = None,
                      timeout_as_bad: bool = True, min_abs_delta: float = 0.0,
                      max_samples: Optional[int] = None, interleaved_ab: bool = True,
                      ab_pairs: Optional[int] = None, memory_dir: Optional[str] = None) -> Dict[str, Any]:
    """Statistically gated performance regression bisect in a disposable git worktree."""
    repo = os.path.abspath(repo_path)
    result: Dict[str, Any] = {"probe": "perf_bisect", "repo_path": repo, "good_ref": good_ref,
                              "bad_ref": bad_ref, "first_bad_commit": None, "measurements": {},
                              "bisect_steps": [], "skipped_commits": []}
    if not allow_commands:
        return _early(result, "commands_not_allowed",
                      "bench_cmd/setup_cmd execution is disabled; pass allow_commands=True (--allow-commands) to opt in.")
    if not _is_git_repo(repo):
        return _early(result, "not_a_git_repo", "repo_path is not a git repository: %s" % repo)
    if cmd_timeout is not None:
        timeout = cmd_timeout
    spec = BenchSpec(bench_cmd, mode=mode, metric_key=metric_key, metric_regex=metric_regex, direction=direction,
                     warmup=warmup, samples=samples, extra_samples=extra_samples, timeout=timeout,
                     setup_cmd=setup_cmd, skip_exit_codes=skip_exit_codes, timeout_as_bad=timeout_as_bad,
                     max_samples=max_samples)
    min_abs_delta = _check_finite_nonneg("min_abs_delta", min_abs_delta)
    threshold_pct = _check_finite_nonneg("threshold_pct", threshold_pct)
    threshold_abs = _check_finite_nonneg("threshold_abs", threshold_abs)
    if int(max_commits) < 1:
        raise PerfBisectError("max_commits must be 1 or more (got %d)" % int(max_commits))
    if ab_pairs is not None and ab_pairs:
        ab_pairs = _check_count("ab_pairs", ab_pairs, 1)
    overlay_list = normalize_overlay_paths(overlay_paths)
    result.update(spec.to_dict())
    result.update({"overlay_paths": overlay_list, "threshold_pct": float(threshold_pct),
                   "threshold_abs": float(threshold_abs), "noise_guard": bool(noise_guard),
                   "max_commits": int(max_commits), "verify_revert": bool(verify_revert),
                   "min_abs_delta": min_abs_delta, "interleaved_ab": bool(interleaved_ab)})
    opts = {"min_abs_delta": min_abs_delta, "interleaved_ab": bool(interleaved_ab),
            "ab_pairs": int(ab_pairs) if ab_pairs else None, "memory_dir": memory_dir}
    shallow = _is_shallow(repo)
    result["is_shallow_repo"] = shallow

    bad_sha = _resolve(repo, bad_ref)
    if not bad_sha:
        if shallow:
            return _early(result, "shallow_clone", SHALLOW_CLONE_SUMMARY)
        return _early(result, "unknown_ref", "bad_ref %r does not resolve to a commit" % bad_ref)
    result["bad_sha"] = bad_sha
    if not good_ref:
        return _early(result, "good_ref_required",
                      "good_ref is required: performance bisect needs a known-good baseline to measure against.")
    good_sha = _resolve(repo, good_ref)
    if not good_sha:
        if shallow:
            return _early(result, "shallow_clone", SHALLOW_CLONE_SUMMARY)
        return _early(result, "unknown_ref", "good_ref %r does not resolve to a commit" % good_ref)
    result["good_sha"] = good_sha
    if good_sha == bad_sha:
        return _early(result, "empty_range", "good_ref and bad_ref resolve to the same commit")
    revs = _history(repo, good_sha, bad_sha)
    if revs is None:
        return _early(result, "invalid_range", "good_ref %s is not an ancestor of bad_ref %s" % (good_ref, bad_ref))
    total = len(revs)
    result["total_commits_in_range"] = total
    if total == 0:
        return _early(result, "empty_range", "no commits between good_ref and bad_ref")
    if total > int(max_commits):
        return _early(result, "range_exceeds_max_commits",
                      "Range %s..%s contains %d first-parent commits, exceeding max_commits=%d; "
                      "narrow the range or raise --max-commits. No commits were dropped."
                      % (good_ref, bad_ref, total, int(max_commits)))
    overlay = _load_overlay(repo, bad_sha, overlay_list) if overlay_list else []
    seq = [good_sha] + revs

    before = repo_fingerprint(repo)
    wt_before = _worktrees(repo)
    holder = _Worktree(repo, bad_sha)
    try:
        holder.__enter__()
        wt = holder.path
        _bisect_in_worktree(repo, wt, seq, good_ref, bad_ref, bad_sha, spec, overlay, result,
                            float(threshold_pct), float(threshold_abs), bool(noise_guard), bool(verify_revert),
                            opts)
    finally:
        holder.__exit__(None, None, None)
        after = repo_fingerprint(repo)
        removed = holder.removed()
        unchanged = before == after
        result["cleanup"] = {"worktree_removed": removed, "target_repo_unchanged": unchanged,
                             "worktrees_before": wt_before, "worktrees_after": _worktrees(repo),
                             "head_before": before["head"], "head_after": after["head"]}
        result["worktree_removed"] = removed
        result["target_repo_unchanged"] = unchanged
    return _json_safe(result)


def _public_measurement(rec: Dict[str, Any]) -> Dict[str, Any]:
    keys = ("sha", "short_sha", "subject", "label", "measurable", "median", "mean", "min", "max", "iqr",
            "mad", "samples", "n", "extra_samples_taken", "skip_reason", "classification", "in_ambiguous_band",
            "timed_out", "timeout_note", "adaptive_resamples", "borderline_after_resample")
    return {k: rec[k] for k in keys if k in rec}


def _bisect_in_worktree(repo: str, wt: str, seq: List[str], good_ref: str, bad_ref: str, bad_sha: str,
                        spec: BenchSpec, overlay: List[Dict[str, Any]], result: Dict[str, Any],
                        threshold_pct: float, threshold_abs: float, noise_guard: bool,
                        verify_revert: bool, opts: Optional[Dict[str, Any]] = None) -> None:
    opts = opts or {}
    min_abs_delta = float(opts.get("min_abs_delta") or 0.0)
    cache: Dict[int, Dict[str, Any]] = {}
    skipped: Dict[int, str] = {}
    direction = spec.direction

    def measure(idx: int, label: str) -> Dict[str, Any]:
        if idx not in cache:
            cache[idx] = measure_checkout(wt, seq[idx], overlay, spec, label)
        return cache[idx]

    good = measure(0, "good_ref")
    bad = measure(len(seq) - 1, "bad_ref")
    for idx, name in ((0, "good_ref"), (len(seq) - 1, "bad_ref")):
        if not cache[idx].get("measurable"):
            result["measurements"] = {seq[i]: _public_measurement(cache[i]) for i in cache}
            result.update({"status": "endpoint_unmeasurable",
                           "summary": "%s (%s) could not be measured: %s" % (name, seq[idx][:10],
                                                                              cache[idx].get("skip_reason"))})
            return

    if good.get("timed_out"):
        result["measurements"] = {seq[i]: _public_measurement(cache[i]) for i in cache}
        result.update({"status": "endpoint_unmeasurable",
                       "summary": "good_ref (%s) timed out after %.1fs; no fast baseline to compare against."
                                  % (seq[0][:10], spec.timeout)})
        return
    sep = separation_check(good, bad, direction, threshold_pct, threshold_abs, noise_guard, min_abs_delta)
    result["separation"] = sep
    result["good_measurement"] = _public_measurement(good)
    result["bad_measurement"] = _public_measurement(bad)
    if not sep["separated"]:
        result["measurements"] = {seq[i]: _public_measurement(cache[i]) for i in cache}
        result.update({"status": "noisy_or_no_regression",
                       "summary": "No clear regression between %s and %s: %s. Bisect aborted; no commit blamed."
                                  % (good_ref, bad_ref, "; ".join(sep["reasons"]))})
        return

    if bad.get("timed_out"):
        # bad_ref never finished: a commit is regressed if it times out or is slower than good by
        # at least the regression threshold.
        gm = float(good["median"])
        frac = max(float(threshold_pct), 0.0) / 100.0
        if direction == "higher_is_worse":
            cutoff = gm + max(abs(gm) * frac, float(threshold_abs), min_abs_delta)
        else:
            cutoff = gm - max(abs(gm) * frac, float(threshold_abs), min_abs_delta)
        gap = abs(cutoff - gm) * 2.0
        result["cutoff_basis"] = "good_median_plus_threshold (bad_ref timed out)"
    else:
        cutoff = (good["median"] + bad["median"]) / 2.0
        gap = abs(bad["median"] - good["median"])
    band = (cutoff - 0.15 * gap, cutoff + 0.15 * gap)
    result["cutoff"] = cutoff
    result["ambiguous_band"] = [band[0], band[1]]
    good["classification"] = "fast"
    bad["classification"] = "regressed"

    good_idx, bad_idx = 0, len(seq) - 1
    steps: List[Dict[str, Any]] = result["bisect_steps"]
    while True:
        cand = _pick_candidate(good_idx, bad_idx, set(skipped))
        if cand is None:
            break
        rec = measure(cand, "bisect")
        step: Dict[str, Any] = {"sha": seq[cand], "short_sha": seq[cand][:10], "subject": rec.get("subject")}
        if not rec.get("measurable"):
            skipped[cand] = rec.get("skip_reason", "unmeasurable")
            step.update({"result": "skipped", "reason": skipped[cand]})
            steps.append(step)
            continue
        if rec.get("timed_out"):
            rec["classification"] = "regressed"
            step.update({"result": "regressed", "median": None, "timed_out": True, "samples": 0})
            steps.append(step)
            bad_idx = cand
            continue
        in_band = _borderline(rec, cutoff, band, good, bad)
        rec["in_ambiguous_band"] = band[0] <= rec["median"] <= band[1]
        if in_band and spec.extra_samples > 0:
            added = 0
            fail = None
            # Adaptive resampling: keep adding samples while the commit stays borderline,
            # up to max_samples total recorded samples (default samples * 2).
            while rec["n"] < spec.max_samples and _borderline(rec, cutoff, band, good, bad):
                batch = min(spec.extra_samples, spec.max_samples - rec["n"])
                fail = add_samples(wt, rec, spec, batch)
                if fail or rec.get("timed_out"):
                    break
                added += batch
            step["resampled"] = added
            step["adaptive_resamples"] = added
            rec["adaptive_resamples"] = added
            if rec.get("timed_out"):
                rec["classification"] = "regressed"
                step.update({"result": "regressed", "median": None, "timed_out": True})
                steps.append(step)
                bad_idx = cand
                continue
            if fail:
                skipped[cand] = "extra sampling failed: " + fail
                step.update({"result": "skipped", "reason": skipped[cand]})
                steps.append(step)
                continue
            rec["in_ambiguous_band_after_resample"] = band[0] <= rec["median"] <= band[1]
            rec["borderline_after_resample"] = _borderline(rec, cutoff, band, good, bad)
        cls = classify(rec["median"], cutoff, direction)
        if cls == "regressed" and min_abs_delta:
            d_abs_c, _pct_c = regression_delta(good["median"], rec["median"], direction)
            if d_abs_c < min_abs_delta:
                cls = "fast"
                step["min_abs_delta_applied"] = True
        rec["classification"] = cls
        step.update({"result": cls, "median": rec["median"], "samples": rec["n"]})
        ref = good if cls == "fast" else bad
        if ref.get("samples") and rec.get("samples"):
            step["p_value_vs_" + ("good" if cls == "fast" else "bad")] = compare_samples(
                ref["samples"], rec["samples"], direction)["p_value"]
        steps.append(step)
        if cls == "regressed":
            bad_idx = cand
        else:
            good_idx = cand

    result["measurements"] = {seq[i]: _public_measurement(cache[i]) for i in sorted(cache)}
    between = [i for i in range(good_idx + 1, bad_idx) if i in skipped]
    result["skipped_commits"] = [{"sha": seq[i], "short_sha": seq[i][:10], "subject": commit_subject(repo, seq[i]),
                                  "reason": skipped[i]} for i in sorted(skipped)]
    if between or (bad_idx - good_idx > 1):
        cands = [seq[i] for i in range(good_idx + 1, bad_idx + 1)]
        result.update({"status": "ambiguous_range", "candidates": cands,
                       "last_good_sha": seq[good_idx],
                       "summary": "Unmeasurable/skipped commits sit on the good/bad boundary; the first regressed "
                                  "commit is one of %s. No single commit blamed." % ", ".join(c[:10] for c in cands)})
        return

    bisect_first_bad_idx = bad_idx
    earlier_idx, earlier_steps = (None, [])
    if not bad.get("timed_out") and bad_idx > 1:
        earlier_idx, earlier_steps = _multi_regression_scan(
            repo, measure, seq, good, bad_idx, skipped, direction, threshold_pct, threshold_abs,
            noise_guard, min_abs_delta)
    if earlier_idx is not None:
        good_idx = earlier_idx - 1
        while good_idx > 0 and good_idx in skipped:
            good_idx -= 1
        bad_idx = earlier_idx
        result["multi_regression"] = {
            "detected": True,
            "bisect_culprit_sha": seq[bisect_first_bad_idx],
            "note": "An earlier, smaller regression was found before the commit the midpoint bisect blamed.",
        }
    if earlier_idx is not None:
        # Measurements taken only by the earlier-regression scan still need the 1.1.0 fields.
        for idx, default_cls in ((bad_idx, "regressed"), (good_idx, "fast")):
            scanned = cache.get(idx)
            if scanned is not None:
                scanned.setdefault("classification", "regressed" if scanned.get("timed_out") else default_cls)
                if not scanned.get("timed_out") and scanned.get("median") is not None:
                    scanned.setdefault("in_ambiguous_band", band[0] <= scanned["median"] <= band[1])
    first_bad = seq[bad_idx]
    parent_sha = seq[good_idx]
    info = commit_info(repo, first_bad)
    fb = cache[bad_idx]
    par = cache.get(good_idx)
    result.update({
        "status": "proven",
        "first_bad_commit": dict(info, measurement=_public_measurement(fb)),
        "parent_sha": parent_sha,
        "parent_measurement": _public_measurement(par) if par else None,
        "last_good_sha": parent_sha,
        "bisect_step_count": len(steps),
    })
    if fb.get("timed_out"):
        result["first_bad_delta"] = {"delta_abs": None, "delta_pct": None, "timed_out": True}
        result["summary"] = ("First regressed commit %s (%s): benchmark timed out after %.1fs (treated as regressed)."
                             % (first_bad[:10], info["subject"], spec.timeout))
    else:
        d_abs, d_pct = regression_delta(good["median"], fb["median"], direction)
        result["first_bad_delta"] = {"delta_abs": d_abs, "delta_pct": d_pct}
        sig = None
        if par and par.get("samples") and fb.get("samples"):
            sig = compare_samples(par["samples"], fb["samples"], direction)
        result["first_bad_significance"] = sig
        result["summary"] = ("First regressed commit %s (%s): median %.6g vs good %.6g (%+.1f%%)."
                             % (first_bad[:10], info["subject"], fb["median"], good["median"],
                                d_pct if isinstance(d_pct, float) and math.isfinite(d_pct) else 0.0))
    if opts.get("interleaved_ab", True) and not fb.get("timed_out"):
        result["ab_verification"] = _interleaved_ab(repo, parent_sha, first_bad, spec, overlay,
                                                    opts.get("ab_pairs"), "parent", "first_bad_commit",
                                                    min_abs_delta)
    if verify_revert:
        rp = _counterfactual_revert(wt, first_bad, bad_sha, bad_ref, spec, overlay,
                                    cutoff, band, good["median"], bad)
        if (opts.get("interleaved_ab", True) and rp.get("status") in ("proven_speedup", "still_slow")):
            rp["ab_verification"] = _interleaved_revert_ab(repo, bad_sha, first_bad, spec, overlay,
                                                           opts.get("ab_pairs"), min_abs_delta)
        result["revert_proof"] = rp
        if rp.get("status") == "conflict" and (rp.get("culprit_revert") or {}).get("status") == "proven_speedup_at_culprit":
            # Compatibility: status stays "proven" (the 1.1.0 contract); the fallback is reported separately.
            result["proof_method"] = "fallback"
            result["status_detail"] = ("Reverting the culprit on top of bad_ref conflicted; the proof comes from "
                                       "reverting it on the culprit commit itself.")
            result["summary"] = result.get("summary", "") + " Confirmed via fallback proof (revert on the culprit commit)."
    if earlier_idx is not None or True:
        regs = []
        prev_idx = 0
        scan_steps = list(earlier_steps) + [{"index": bisect_first_bad_idx, "sha": seq[bisect_first_bad_idx]}]
        for st in scan_steps:
            i = st["index"]
            rec_i = cache.get(i) or {}
            p_i = i - 1
            while p_i > 0 and p_i in skipped:
                p_i -= 1
            base_rec = cache.get(p_i) or good
            d_abs_i, d_pct_i = (None, None)
            if rec_i.get("median") is not None and base_rec.get("median") is not None:
                d_abs_i, d_pct_i = regression_delta(base_rec["median"], rec_i["median"], direction)
            regs.append({"sha": seq[i], "short_sha": seq[i][:10], "subject": commit_subject(repo, seq[i]),
                         "previous_sha": seq[p_i], "median": rec_i.get("median"),
                         "previous_median": base_rec.get("median"), "delta_abs": d_abs_i, "delta_pct": d_pct_i})
            prev_idx = i
        # later regressions after the bisect culprit, found by segment bisection (not a linear scan)
        # Start from the earliest reported step so regressions between an earlier culprit and the
        # bisect culprit are not skipped; steps already reported are not repeated.
        scan_from = min([bisect_first_bad_idx] + [st["index"] for st in earlier_steps])
        known = {st["index"] for st in scan_steps}
        for i in _later_regression_steps(measure, seq, scan_from, skipped, direction, threshold_pct,
                                         threshold_abs, noise_guard, min_abs_delta):
            if i in known or i <= scan_from:
                continue
            rec_i = cache.get(i) or {}
            p_i = i - 1
            while p_i > 0 and (p_i in skipped or not (cache.get(p_i) or {}).get("measurable", True)):
                p_i -= 1
            base_rec = cache.get(p_i) or {}
            d_abs_i, d_pct_i = (None, None)
            if rec_i.get("median") is not None and base_rec.get("median") is not None:
                d_abs_i, d_pct_i = regression_delta(base_rec["median"], rec_i["median"], direction)
            regs.append({"sha": seq[i], "short_sha": seq[i][:10], "subject": commit_subject(repo, seq[i]),
                         "previous_sha": seq[p_i], "median": rec_i.get("median"),
                         "previous_median": base_rec.get("median"), "delta_abs": d_abs_i, "delta_pct": d_pct_i})
        order = {sha: i for i, sha in enumerate(seq)}
        regs.sort(key=lambda r: order.get(r["sha"], 0))
        result["regressions"] = regs
        result["regression_count"] = len(regs)
        if len(regs) > 1:
            result["summary"] += (" %d regression steps in this range: %s."
                                  % (len(regs), ", ".join(r["short_sha"] for r in regs)))
        result["measurements"] = {seq[i]: _public_measurement(cache[i]) for i in sorted(cache)}
    if cache:
        result["commits_measured"] = len(cache)
        result["commits_in_sequence"] = len(seq)


def _multi_regression_scan(repo: str, measure: Any, seq: List[str], good: Dict[str, Any], bad_idx: int,
                           skipped: Dict[int, str], direction: str, threshold_pct: float, threshold_abs: float,
                           noise_guard: bool, min_abs_delta: float) -> Tuple[Optional[int], List[Dict[str, Any]]]:
    """Look for an earlier, smaller regression that the midpoint cutoff classified as fast.

    The segment good_ref..commit-before-culprit is re-bisected against its own endpoint: if that
    endpoint is still clearly regressed versus good_ref, the earlier segment is searched the same
    way, recursively. Returns (earlier culprit index or None, ordered list of regression steps)."""
    steps: List[Dict[str, Any]] = []
    earliest: Optional[int] = None
    hi = bad_idx
    guard = 0
    while guard < len(seq) + 1:
        guard += 1
        # endpoint of the segment before the current culprit: nearest measurable commit before hi
        e = hi - 1
        while e > 0 and (e in skipped or not measure(e, "multi_regression_scan").get("measurable")):
            e -= 1
        if e <= 0:
            break
        end = measure(e, "multi_regression_scan")
        if end.get("timed_out"):
            sep_ok = True
        else:
            sep_ok = separation_check(good, end, direction, threshold_pct, threshold_abs, noise_guard,
                                      min_abs_delta)["separated"]
        if not sep_ok:
            break
        # bisect (0, e] with cutoff between good and the segment endpoint
        if end.get("timed_out"):
            gm = float(good["median"])
            frac = max(float(threshold_pct), 0.0) / 100.0
            if direction == "higher_is_worse":
                cut = gm + max(abs(gm) * frac, float(threshold_abs), min_abs_delta)
            else:
                cut = gm - max(abs(gm) * frac, float(threshold_abs), min_abs_delta)
        else:
            cut = (good["median"] + end["median"]) / 2.0
        lo, hi2 = 0, e
        local_skip = set(skipped)
        while True:
            cand = _pick_candidate(lo, hi2, local_skip)
            if cand is None:
                break
            rec = measure(cand, "multi_regression_scan")
            if not rec.get("measurable"):
                local_skip.add(cand)
                continue
            if rec.get("timed_out") or classify(rec["median"], cut, direction) == "regressed":
                hi2 = cand
            else:
                lo = cand
        if hi2 - lo > 1:
            break  # skipped commits on the boundary: cannot name a single earlier culprit
        found = hi2
        steps.append({"index": found, "sha": seq[found], "segment_end_sha": seq[e]})
        earliest = found
        hi = found
    steps.reverse()
    return earliest, steps


def _later_regression_steps(measure: Any, seq: List[str], start: int, skipped: Dict[int, str], direction: str,
                            threshold_pct: float, threshold_abs: float, noise_guard: bool,
                            min_abs_delta: float) -> List[int]:
    """Find regression steps after index start by segment bisection (logarithmic per step).

    A segment (lo, end] holds a further slowdown only if its end is clearly separated (worse) from
    its start level. The leftmost commit in the segment that is itself clearly separated from the
    start level is the next step (a midpoint cutoff would skip a small step that a later, larger
    step dwarfs). The search then continues after that step."""
    found: List[int] = []
    n = len(seq)

    def ok(i: int) -> bool:
        if i in skipped:
            return False
        rec = measure(i, "multi_regression_scan")
        return bool(rec.get("measurable"))

    def separated(base: Dict[str, Any], i: int) -> bool:
        rec = measure(i, "multi_regression_scan")
        if rec.get("timed_out"):
            return not base.get("timed_out")
        if base.get("timed_out") or rec.get("median") is None or base.get("median") is None:
            return False
        return bool(separation_check(base, rec, direction, threshold_pct, threshold_abs, noise_guard,
                                     min_abs_delta)["separated"])

    lo = start
    guard = 0
    while lo < n - 1 and guard < 4 * n + 10:
        guard += 1
        if not ok(lo):
            nxt = lo + 1
            while nxt < n and not ok(nxt):
                nxt += 1
            if nxt >= n:
                break
            lo = nxt
            continue
        base = measure(lo, "multi_regression_scan")
        end = n - 1
        while end > lo and not ok(end):
            end -= 1
        if end <= lo or not separated(base, end):
            break
        a, b = lo, end  # a is not separated (the baseline), b is separated
        inner = 0
        while b - a > 1 and inner < 4 * n + 10:
            inner += 1
            mid = (a + b) // 2
            m = mid
            while m > a and not ok(m):
                m -= 1
            if m <= a:
                m = mid
                while m < b and not ok(m):
                    m += 1
                if m >= b:
                    break
            if separated(base, m):
                b = m
            else:
                a = m
        step = b
        if step <= lo or not ok(step) or not separated(base, step):
            break
        found.append(step)
        lo = step
    return found


def _counterfactual_revert(wt: str, first_bad: str, bad_sha: str, bad_ref: str, spec: BenchSpec,
                           overlay: List[Dict[str, Any]], cutoff: float, band: Tuple[float, float],
                           good_median: float, bad_rec: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    short = first_bad[:10]
    editor = {"GIT_EDITOR": "true"}
    _reset_worktree(wt, bad_sha)
    parents = commit_parents(wt, first_bad)
    is_merge = len(parents) > 1
    info: Dict[str, Any] = {"reverted_sha": first_bad, "is_merge_commit": is_merge}
    if is_merge:
        info["mainline_parent"] = 1
    merge_note = " (merge commit reverted with -m 1)" if is_merge else ""
    args = ["revert", "--no-commit"] + (["-m", "1"] if is_merge else []) + [first_bad]
    rv = _git(wt, args, check=False, extra_env=editor)
    unmerged = [l.strip() for l in _git(wt, ["diff", "--name-only", "--diff-filter=U"], check=False).stdout.splitlines()
                if l.strip()]
    if rv.returncode != 0 or unmerged:
        stderr = (rv.stderr or "") + (rv.stdout or "")
        _git(wt, ["revert", "--abort"], check=False, extra_env=editor)
        _git(wt, ["reset", "--hard", "--quiet", bad_sha], check=False)
        _git(wt, ["clean", "-ffdxq"], check=False)
        if unmerged or "conflict" in stderr.lower():
            res = dict(info, status="conflict", conflicting_files=unmerged,
                       revert_stderr=stderr.strip()[:400],
                       summary="Reverting %s on %s conflicted on %s; revert proof inconclusive."
                               % (short, bad_ref, ", ".join(unmerged) or "unknown files"))
            if bad_sha != first_bad:
                fb = _revert_on_culprit(wt, first_bad, spec, overlay, cutoff, good_median, bad_rec)
                res["culprit_revert"] = fb
                if fb.get("status") == "proven_speedup_at_culprit":
                    res["summary"] += (" Fallback: reverting %s on the culprit commit itself restores the fast side "
                                       "(median %.6g, cutoff %.6g); this proves the culprit's own change caused the "
                                       "slowdown, but not that undoing it on top of %s would apply cleanly."
                                       % (short, fb["measurement"]["median"], cutoff, bad_ref))
                elif fb.get("summary"):
                    res["summary"] += " Fallback on the culprit commit: " + fb["summary"]
            return res
        return dict(info, status="revert_failed", conflicting_files=[], revert_stderr=stderr.strip()[:400],
                    summary="Reverting %s on %s could not be applied: %s" % (short, bad_ref, stderr.strip()[:200]))
    # keep injected benchmark files if the revert touched them
    if overlay:
        changed = set(l.strip() for l in _git(wt, ["diff", "--name-only", bad_sha], check=False).stdout.splitlines())
        changed |= set(l.strip() for l in _git(wt, ["diff", "--cached", "--name-only", bad_sha],
                                               check=False).stdout.splitlines())
        touched = [f["path"] for f in overlay if f["path"] in changed]
        info["overlay_reapplied"] = _apply_overlay(wt, overlay, only=set(touched)) if touched else []
    _git(wt, ["clean", "-ffdxq"], check=False)
    if overlay:
        # clean only removes untracked files; re-apply overlays that were untracked at bad_sha? They are tracked
        # at bad_sha by definition (loaded from bad_sha tree), so reset/clean keeps them unless reverted.
        pass
    if spec.setup_argv:
        rr = _run_once(wt, spec.setup_argv, spec.timeout)
        code = rr.code
        info["setup_exit_code"] = code
        if code != 0:
            return dict(info, status="setup_failed",
                        summary="setup_cmd failed (exit %s) after reverting %s on %s; revert proof inconclusive."
                                % (code, short, bad_ref))
    _v, fail = _collect(wt, spec, spec.warmup, record=False)
    vals: List[float] = []
    if not fail:
        vals, fail = _collect(wt, spec, spec.samples, record=True)
    if fail and fail.get("timed_out") and spec.timeout_as_bad:
        return dict(info, status="still_slow", timed_out=True, revert_recovery_pct=0.0,
                    summary="Reverting %s on %s applied cleanly but the benchmark still timed out after %.1fs; "
                            "the revert did not restore performance." % (short, bad_ref, spec.timeout))
    if fail:
        return dict(info, status="revert_unmeasurable", reason=fail["reason"],
                    summary="Reverting %s applied cleanly but the benchmark could not be measured: %s"
                            % (short, fail["reason"]))
    rec = summarize_samples(vals)
    if band[0] <= rec["median"] <= band[1] and spec.extra_samples > 0:
        more, fail = _collect(wt, spec, spec.extra_samples, record=True)
        if not fail:
            rec = summarize_samples(vals + more)
            info["extra_samples_taken"] = len(more)
    cls = classify(rec["median"], cutoff, spec.direction)
    d_abs, d_pct = regression_delta(good_median, rec["median"], spec.direction)
    info.update({"measurement": rec, "classification": cls, "delta_vs_good_abs": d_abs, "delta_vs_good_pct": d_pct,
                 "cutoff": cutoff})
    if cls == "fast":
        info.update({"status": "proven_speedup",
                     "summary": "Two-sided proof: reverting %s on %s restores the fast side of the cutoff "
                                "(median %.6g, cutoff %.6g)%s." % (short, bad_ref, rec["median"], cutoff, merge_note)})
    else:
        info.update({"status": "still_slow",
                     "summary": "Reverting %s on %s applied cleanly but the benchmark is still regressed "
                                "(median %.6g, cutoff %.6g)%s; a second interacting slowdown is likely."
                                % (short, bad_ref, rec["median"], cutoff, merge_note)})
    recov = _recovery_pct(good_median, bad_rec, rec["median"], spec.direction)
    if recov is not None:
        info["revert_recovery_pct"] = recov
        if info["status"] == "still_slow":
            info["summary"] += (" Reverting recovered %.0f%% of the slowdown - likely a multi-commit/gradual "
                                "regression." % recov)
        else:
            info["summary"] += " Reverting recovered %.0f%% of the slowdown." % recov
    if bad_rec and bad_rec.get("samples") and rec.get("samples"):
        info["significance_vs_bad_ref"] = compare_samples(rec["samples"], bad_rec["samples"], spec.direction)
    return info


def _recovery_pct(good_median: float, bad_rec: Optional[Dict[str, Any]], reverted_median: float,
                  direction: str) -> Optional[float]:
    """Percent of the good->bad slowdown that reverting removed (100 = fully restored, 0 = no change)."""
    if not bad_rec or bad_rec.get("timed_out") or bad_rec.get("median") is None:
        return None
    slow_abs, _ = regression_delta(good_median, bad_rec["median"], direction)
    if slow_abs <= 0:
        return None
    remaining, _ = regression_delta(good_median, reverted_median, direction)
    return (slow_abs - remaining) / slow_abs * 100.0



def _prepare_side(holder: "_Worktree", sha: str, overlay: List[Dict[str, Any]], spec: BenchSpec) -> Optional[str]:
    ok, why, _code = _prepare(holder.path, sha, overlay, spec)
    if not ok:
        return why
    _v, fail = _collect(holder.path, spec, spec.warmup, record=False)
    if fail:
        return "warmup: " + fail["reason"]
    return None


def _ab_stats(a_vals: List[float], b_vals: List[float], direction: str, min_abs_delta: float,
              label_a: str, label_b: str) -> Dict[str, Any]:
    sa = summarize_samples(a_vals) if a_vals else None
    sb = summarize_samples(b_vals) if b_vals else None
    pairs = min(len(a_vals), len(b_vals))
    deltas = []
    for i in range(pairs):
        d, _p = regression_delta(a_vals[i], b_vals[i], direction)
        deltas.append(d)
    out: Dict[str, Any] = {"method": "interleaved_ab", "order": "A, B, A, B, ...", "label_a": label_a,
                           "label_b": label_b, "pairs": pairs, "a": sa, "b": sb, "paired_deltas": deltas}
    if not sa or not sb:
        out.update({"confirmed": False, "verdict": "unmeasurable"})
        return out
    d_abs, d_pct = regression_delta(sa["median"], sb["median"], direction)
    sig = compare_samples(a_vals, b_vals, direction)
    worse_pairs = sum(1 for d in deltas if d > 0)
    out.update({"delta_abs": d_abs, "delta_pct": d_pct,
                "paired_delta_median": float(statistics.median(deltas)) if deltas else None,
                "pairs_b_worse": worse_pairs, "p_value": sig["p_value"],
                "mann_whitney": sig["mann_whitney"], "cliffs_delta_b_worse": sig["cliffs_delta_b_worse"]})
    floor_ok = not min_abs_delta or d_abs >= min_abs_delta
    confirmed = d_abs > 0 and floor_ok and sig["significant_0_05"] and worse_pairs * 2 > pairs
    out["confirmed"] = bool(confirmed)
    out["verdict"] = "confirmed" if confirmed else "not_confirmed"
    out["summary"] = ("%s vs %s interleaved: median %s %.6g vs %.6g (%+.1f%%), Mann-Whitney p=%s (%s), "
                      "Cliff's delta %.2f, %s/%s pairs worse: %s"
                      % (label_b, label_a, label_a, sa["median"], sb["median"],
                         d_pct if isinstance(d_pct, float) and math.isfinite(d_pct) else 0.0,
                         ("%.4g" % sig["p_value"]) if sig["p_value"] is not None else "n/a",
                         sig["mann_whitney"].get("method"),
                         sig["cliffs_delta_b_worse"] if sig["cliffs_delta_b_worse"] is not None else 0.0,
                         worse_pairs, pairs, out["verdict"]))
    return out


def _interleaved_run(repo: str, prep_a: Any, prep_b: Any, spec: BenchSpec, pairs: Optional[int],
                     label_a: str, label_b: str, min_abs_delta: float, sha_seed: str) -> Dict[str, Any]:
    n = max(2, int(pairs or spec.samples))
    ha = _Worktree(repo, sha_seed)
    hb = _Worktree(repo, sha_seed)
    a_vals: List[float] = []
    b_vals: List[float] = []
    problem = None
    try:
        ha.__enter__()
        hb.__enter__()
        problem = prep_a(ha) or prep_b(hb)
        if not problem:
            for _ in range(n):
                va, fa = _collect(ha.path, spec, 1, record=True)
                vb, fb = _collect(hb.path, spec, 1, record=True)
                if fa or fb:
                    f = fa or fb
                    problem = ("timed out" if f.get("timed_out") else f["reason"])
                    break
                a_vals.extend(va)
                b_vals.extend(vb)
    finally:
        hb.__exit__(None, None, None)
        ha.__exit__(None, None, None)
    if problem:
        return {"method": "interleaved_ab", "label_a": label_a, "label_b": label_b, "confirmed": False,
                "verdict": "unmeasurable", "reason": problem,
                "summary": "Interleaved A/B of %s vs %s could not be measured: %s" % (label_b, label_a, problem)}
    return _ab_stats(a_vals, b_vals, spec.direction, min_abs_delta, label_a, label_b)


def _interleaved_ab(repo: str, sha_a: str, sha_b: str, spec: BenchSpec, overlay: List[Dict[str, Any]],
                    pairs: Optional[int], label_a: str, label_b: str, min_abs_delta: float) -> Dict[str, Any]:
    """Confirm (parent, first_bad) by alternating single runs in two side-by-side disposable worktrees."""
    res = _interleaved_run(repo, lambda h: _prepare_side(h, sha_a, overlay, spec),
                           lambda h: _prepare_side(h, sha_b, overlay, spec),
                           spec, pairs, label_a, label_b, min_abs_delta, sha_b)
    res.update({"sha_a": sha_a, "sha_b": sha_b})
    return res


def _revert_in_place(wt: str, bad_sha: str, first_bad: str, overlay: List[Dict[str, Any]],
                     spec: BenchSpec) -> Optional[str]:
    editor = {"GIT_EDITOR": "true"}
    _reset_worktree(wt, bad_sha)
    parents = commit_parents(wt, first_bad)
    args = ["revert", "--no-commit"] + (["-m", "1"] if len(parents) > 1 else []) + [first_bad]
    rv = _git(wt, args, check=False, extra_env=editor)
    if rv.returncode != 0:
        _git(wt, ["revert", "--abort"], check=False, extra_env=editor)
        return "revert failed"
    if overlay:
        _apply_overlay(wt, overlay)
    _git(wt, ["clean", "-ffdxq"], check=False)
    if overlay:
        _apply_overlay(wt, overlay)
    if spec.setup_argv:
        rr = _run_once(wt, spec.setup_argv, spec.timeout)
        if rr.code != 0:
            return "setup_cmd failed after revert"
    _v, fail = _collect(wt, spec, spec.warmup, record=False)
    if fail:
        return "warmup: " + fail["reason"]
    return None


def _interleaved_revert_ab(repo: str, bad_sha: str, first_bad: str, spec: BenchSpec,
                           overlay: List[Dict[str, Any]], pairs: Optional[int],
                           min_abs_delta: float) -> Dict[str, Any]:
    """Interleave reverted bad_ref (A, expected fast) with bad_ref (B)."""
    res = _interleaved_run(repo, lambda h: _revert_in_place(h.path, bad_sha, first_bad, overlay, spec),
                           lambda h: _prepare_side(h, bad_sha, overlay, spec),
                           spec, pairs, "reverted_bad_ref", "bad_ref", min_abs_delta, bad_sha)
    res.update({"sha_a": bad_sha, "sha_b": bad_sha, "reverted_sha": first_bad})
    return res


def _revert_on_culprit(wt: str, first_bad: str, spec: BenchSpec, overlay: List[Dict[str, Any]], cutoff: float,
                       good_median: float, bad_rec: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Fallback counterfactual when reverting on bad_ref conflicts: revert the culprit on itself.

    For a clean revert this reproduces the culprit's first-parent tree, so it isolates the
    culprit's own change from later edits that caused the conflict.
    """
    short = first_bad[:10]
    editor = {"GIT_EDITOR": "true"}
    _reset_worktree(wt, first_bad)
    parents = commit_parents(wt, first_bad)
    args = ["revert", "--no-commit"] + (["-m", "1"] if len(parents) > 1 else []) + [first_bad]
    rv = _git(wt, args, check=False, extra_env=editor)
    if rv.returncode != 0:
        _git(wt, ["revert", "--abort"], check=False, extra_env=editor)
        _reset_worktree(wt, first_bad)
        return {"status": "revert_failed", "summary": "reverting %s on itself failed" % short}
    if parents:
        same = _git(wt, ["diff", "--cached", "--quiet", parents[0]], check=False).returncode == 0
    else:
        same = None
    if overlay:
        _apply_overlay(wt, overlay)
    _git(wt, ["clean", "-ffdxq"], check=False)
    if overlay:
        _apply_overlay(wt, overlay)
    if spec.setup_argv:
        rr = _run_once(wt, spec.setup_argv, spec.timeout)
        if rr.code != 0:
            return {"status": "setup_failed", "summary": "setup_cmd failed after reverting %s on itself" % short}
    _v, fail = _collect(wt, spec, spec.warmup, record=False)
    vals: List[float] = []
    if not fail:
        vals, fail = _collect(wt, spec, spec.samples, record=True)
    if fail:
        return {"status": "revert_unmeasurable", "summary": "could not measure %s reverted on itself: %s"
                % (short, fail["reason"])}
    rec = summarize_samples(vals)
    cls = classify(rec["median"], cutoff, spec.direction)
    d_abs, d_pct = regression_delta(good_median, rec["median"], spec.direction)
    out = {"reverted_on": first_bad, "tree_equals_first_parent": same, "measurement": rec,
           "classification": cls, "delta_vs_good_abs": d_abs, "delta_vs_good_pct": d_pct}
    if cls == "fast":
        out.update({"status": "proven_speedup_at_culprit",
                    "summary": "reverting %s on itself is on the fast side (median %.6g)" % (short, rec["median"])})
    else:
        out.update({"status": "still_slow_at_culprit",
                    "summary": "reverting %s on itself is still on the slow side (median %.6g)" % (short, rec["median"])})
    return out


def measure_ref(repo_path: str, ref: str, bench_cmd: Any, mode: str = "wall_ms", metric_key: str = "metric",
                metric_regex: Optional[str] = None, direction: str = "higher_is_worse", warmup: int = 1,
                samples: int = 5, timeout: float = 120, allow_commands: bool = False,
                overlay_paths: Optional[Any] = None, overlay_from: Optional[str] = None,
                skip_exit_codes: Any = (125,), setup_cmd: Optional[Any] = None,
                timeout_as_bad: bool = True, cmd_timeout: Optional[float] = None) -> Dict[str, Any]:
    """Measure one commit's benchmark inside a disposable worktree (target repo untouched)."""
    repo = os.path.abspath(repo_path)
    result: Dict[str, Any] = {"probe": "perf_measure", "repo_path": repo, "ref": ref}
    if not allow_commands:
        return _early(result, "commands_not_allowed",
                      "bench_cmd execution is disabled; pass allow_commands=True (--allow-commands) to opt in.")
    if not _is_git_repo(repo):
        return _early(result, "not_a_git_repo", "repo_path is not a git repository: %s" % repo)
    if cmd_timeout is not None:
        timeout = cmd_timeout
    spec = BenchSpec(bench_cmd, mode=mode, metric_key=metric_key, metric_regex=metric_regex, direction=direction,
                     warmup=warmup, samples=samples, timeout=timeout, setup_cmd=setup_cmd,
                     skip_exit_codes=skip_exit_codes, timeout_as_bad=timeout_as_bad)
    result.update(spec.to_dict())
    sha = _resolve(repo, ref)
    if not sha:
        if _is_shallow(repo):
            return _early(result, "shallow_clone", SHALLOW_CLONE_SUMMARY)
        return _early(result, "unknown_ref", "ref %r does not resolve to a commit" % ref)
    result["sha"] = sha
    overlay_list = normalize_overlay_paths(overlay_paths)
    overlay: List[Dict[str, Any]] = []
    if overlay_list:
        src = _resolve(repo, overlay_from or "HEAD")
        if not src:
            return _early(result, "unknown_ref", "overlay source ref does not resolve")
        overlay = _load_overlay(repo, src, overlay_list)
    result["overlay_paths"] = overlay_list
    before = repo_fingerprint(repo)
    holder = _Worktree(repo, sha)
    try:
        holder.__enter__()
        rec = measure_checkout(holder.path, sha, overlay, spec, "measure")
    finally:
        holder.__exit__(None, None, None)
        result["worktree_removed"] = holder.removed()
        result["target_repo_unchanged"] = before == repo_fingerprint(repo)
    result["measurement"] = _public_measurement(rec)
    if rec.get("measurable"):
        result.update({"status": "measured", "summary": "%s median %.6g over %d samples" % (sha[:10], rec["median"],
                                                                                         rec["n"])})
    else:
        result.update({"status": "unmeasurable", "summary": "%s could not be measured: %s" % (sha[:10],
                                                                                           rec.get("skip_reason"))})
    return _json_safe(result)
