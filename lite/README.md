# PerfBisect Lite

Find the exact git commit that made your program slower, with statistics that ignore noise and a revert check that proves it.

Free and MIT licensed. Runs locally on your computer with Python 3.9+ and no dependencies. No account, no telemetry.

## Quickstart

```bash
pip install perf-bisect
perf-bisect demo
perf-bisect bisect --repo . --good-ref v1.0 --bad-ref HEAD --bench-cmd "python bench.py" --allow-commands
```

## What's included

- `perf-bisect bisect --good-ref A --bench-cmd ... --allow-commands` finds the first slow commit and proves it by reverting it.
- `perf-bisect measure --bench-cmd ... --allow-commands` measures one ref.
- Terminal and JSON output (`--json`).
- `perf-bisect demo` builds a 5-commit repo with a planted slowdown and finds it.

## Upgrade

The paid edition adds the MCP server, CI triage with PR comments, the GitHub Actions template and cross-run regression history: [PerfBisect on Gumroad](https://meitzcraft7.gumroad.com/l/twbzdv).

Source and docs: [https://github.com/jmeitz-claw/perf-bisect](https://github.com/jmeitz-claw/perf-bisect)
