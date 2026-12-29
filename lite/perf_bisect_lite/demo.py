"""Built-in deterministic PerfBisect demo.

Creates a throwaway git repository with 5 commits:

  1. feat: add item lookup helpers            (fast O(N) lookup)
  2. refactor: deduplicate item lookup       (slow O(N^2) lookup)  <-- regression
  3. docs: describe lookup helpers           (unrelated)
  4. chore: tidy module docstring            (unrelated)
  5. test: add benchmark harness             (unrelated; adds bench.py)

and runs the statistical bisect + counterfactual revert proof.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Dict, Optional

LOOKUP_FAST = '''"""Item lookup helpers."""


def find_duplicates(items):
    seen = set()
    dups = []
    for item in items:
        if item in seen:
            dups.append(item)
        seen.add(item)
    return dups
'''

LOOKUP_SLOW = '''"""Item lookup helpers."""


def find_duplicates(items):
    dups = []
    for i, item in enumerate(items):
        # "deduplicated" lookup: scan the prefix with a list membership test (O(N) per item)
        if item in items[:i]:
            dups.append(item)
    return dups
'''

BENCH = '''"""Benchmark harness: exits 0 everywhere; prints a deterministic work metric."""
import json
import sys

import lookup
from lookup import find_duplicates

N = int(sys.argv[1]) if len(sys.argv) > 1 else 1200


class CountingList(list):
    """A list whose membership tests count element comparisons (deterministic work metric)."""

    comparisons = 0

    def __getitem__(self, index):
        result = list.__getitem__(self, index)
        if isinstance(index, slice):
            return CountingList(result)
        return result

    def __contains__(self, value):
        for element in self:
            CountingList.comparisons += 1
            if element == value:
                return True
        return False


class CountingSet(set):
    def __contains__(self, value):
        CountingList.comparisons += 1
        return set.__contains__(self, value)


def counting_set(iterable=()):
    return CountingSet(iterable)


# Count container lookups without changing the lookup's behaviour.
lookup.set = counting_set
find_duplicates(CountingList(range(N)))
work = CountingList.comparisons
print(json.dumps({"metric": work, "throughput": round(1e9 / max(1, work), 3)}))
print("METRIC=%d" % work)
'''

WALL_BENCH = '''"""Wall-clock benchmark harness (the engine times this process)."""
import sys

from lookup import find_duplicates

N = int(sys.argv[1]) if len(sys.argv) > 1 else 4000
find_duplicates(list(range(N)))
'''


MEMORY_LOOKUP_FAST = '''"""Item lookup helpers."""


def find_duplicates(items):
    seen = set()
    dups = []
    for item in items:
        if item in seen:
            dups.append(item)
        seen.add(item)
    return dups
'''

MEMORY_LOOKUP_SLOW = '''"""Item lookup helpers."""


def find_duplicates(items):
    # "simplified": materialize every prefix as a list before the membership test
    prefixes = [list(items[:i]) for i in range(len(items))]
    dups = []
    for i, item in enumerate(items):
        if item in prefixes[i]:
            dups.append(item)
    return dups
'''

MEMORY_BENCH = '''"""Peak-memory benchmark harness (the engine reads ru_maxrss of this process)."""
import sys

from lookup import find_duplicates

N = int(sys.argv[1]) if len(sys.argv) > 1 else 3000
find_duplicates(list(range(N)))
'''


def _git(repo: str, *args: str) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="PerfBisect Demo", GIT_AUTHOR_EMAIL="demo@example.invalid",
               GIT_COMMITTER_NAME="PerfBisect Demo", GIT_COMMITTER_EMAIL="demo@example.invalid",
               GIT_AUTHOR_DATE="2026-01-0%dT12:00:00+00:00" % (_git.n + 1),
               GIT_COMMITTER_DATE="2026-01-0%dT12:00:00+00:00" % (_git.n + 1))
    p = subprocess.run(["git", "-C", repo] + list(args), capture_output=True, text=True, env=env)
    if p.returncode != 0:
        raise RuntimeError("git %s failed: %s" % (" ".join(args), p.stderr))
    return p.stdout.strip()


_git.n = 0  # type: ignore[attr-defined]


def _commit(repo: str, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", message)
    _git.n += 1  # type: ignore[attr-defined]
    return _git(repo, "rev-parse", "HEAD")


def _write(repo: str, name: str, text: str) -> None:
    path = os.path.join(repo, name)
    os.makedirs(os.path.dirname(path) or repo, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def create_demo_repo(path: str, bench_in_first_commit: bool = True, wall: bool = False,
                     memory: bool = False) -> Dict[str, str]:
    """Create the 5-commit demo repository at path. Returns {name: sha}."""
    os.makedirs(path, exist_ok=True)
    _git.n = 0  # type: ignore[attr-defined]
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "commit.gpgsign", "false")
    bench = WALL_BENCH if wall else BENCH
    fast, slow = LOOKUP_FAST, LOOKUP_SLOW
    if memory:
        bench, fast, slow = MEMORY_BENCH, MEMORY_LOOKUP_FAST, MEMORY_LOOKUP_SLOW
    shas: Dict[str, str] = {}
    _write(path, "lookup.py", fast)
    _write(path, "README.md", "# lookup demo\n")
    if bench_in_first_commit:
        _write(path, "bench.py", bench)
    shas["c1"] = _commit(path, "feat: add item lookup helpers")
    _write(path, "lookup.py", slow)
    shas["c2"] = _commit(path, "refactor: deduplicate item lookup")
    _write(path, "README.md", "# lookup demo\n\nHelpers for finding duplicate items.\n")
    shas["c3"] = _commit(path, "docs: describe lookup helpers")
    _write(path, "lookup.py", slow.replace('"""Item lookup helpers."""', '"""Item lookup helpers (tidy)."""'))
    shas["c4"] = _commit(path, "chore: tidy module docstring")
    if not bench_in_first_commit:
        _write(path, "bench.py", bench)
    else:
        _write(path, "NOTES.txt", "benchmark harness notes\n")
    shas["c5"] = _commit(path, "test: add benchmark harness" if not bench_in_first_commit else "test: add benchmark notes")
    shas["slowdown"] = shas["c2"]
    return shas


def run_demo(mode: str = "metric", keep_repo: bool = False) -> Dict[str, Any]:
    """Create the demo repo and run the statistical bisect + counterfactual revert proof."""
    from .engine import probe_perf_bisect

    if mode not in ("metric", "wall", "memory"):
        raise ValueError("mode must be 'metric', 'wall' or 'memory'")
    base = tempfile.mkdtemp(prefix="perf-bisect-demo-")
    repo = os.path.join(base, "repo")
    try:
        shas = create_demo_repo(repo, wall=(mode == "wall"), memory=(mode == "memory"))
        kwargs: Dict[str, Any] = {}
        if mode == "metric":
            kwargs.update(mode="metric_json", metric_key="metric")
        elif mode == "memory":
            kwargs.update(mode="max_rss_kb")
        else:
            kwargs.update(mode="wall_ms")
        report = probe_perf_bisect(repo, [sys.executable, "bench.py"], good_ref=shas["c1"], bad_ref="HEAD",
                                  allow_commands=True, warmup=1, samples=5, **kwargs)
        report["demo"] = {"repo": repo, "commits": shas, "expected_first_bad": shas["slowdown"], "mode": mode}
        return report
    finally:
        if not keep_repo:
            shutil.rmtree(base, ignore_errors=True)
