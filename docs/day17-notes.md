# Day 17 – Bash-to-Python tools and CI for every tool

**Date:** 30 Nov 2026
**Result:** two new standard-library Python tools (`disk-report`, `url-check`) with 20 tests; CI now tests every folder under `tools/`; 47 tests in CI, all green.

![CI tool tests across all 5 tools](images/day17-ci-tools.png)

## Why

Most SRE automation starts as a Bash one-liner. It works until it needs parsing edge cases, retries,
parallelism, structured output or tests. This checkpoint rewrites two common one-liners as small Python
tools with the same contract as the other tools here: JSON or table output, clear exit codes, and unit tests
that run without touching real systems.

## Tool 1: `tools/disk-report`

Replaces:

```bash
df -hP | awk 'NR>1 && $5+0 >= 85 {print $6, $5}'
```

| Design choice | Why |
|---|---|
| Runs `df -P -k` | POSIX format: one line per mount, exact 1K-block numbers |
| `line.split(None, 5)` | Keeps mount points with spaces whole (`/mnt/my backups`) |
| Skips tmpfs, overlay, squashfs, snapfuse (unless `--all`) | Pseudo and read-only filesystems are full by design |
| `--threshold` (inclusive, default 85), `--json` | Machine-readable output for cron or another tool |
| Exit codes 0 / 2 / 1 | 0 all OK, 2 at least one mount over threshold, 1 `df` failed |
| `main(argv, df=run_df)` | `df` is injected, so tests use sample output |

```bash
python3 tools/disk-report/disk_report.py                    # table
python3 tools/disk-report/disk_report.py --json --threshold 50
```

## Tool 2: `tools/url-check`

Replaces:

```bash
for u in $(cat urls.txt); do
  curl -s -o /dev/null -w "%{http_code} %{time_total} $u\n" --max-time 5 "$u"
done
```

| Design choice | Why |
|---|---|
| `ThreadPoolExecutor` (`--workers`, default 10) | Parallel checks: total time ≈ slowest URL, not the sum |
| `pool.map` | Results keep input order |
| `HTTPError` returned as a status | A 503 is an answer to report, not a crash |
| `--expect 200-399`, `--slow-ms 2000` | Healthy = expected status **and** fast enough |
| `--retries 1` on connection errors only | Rides out a blip; never retries away a real 5xx |
| `-f urls.txt` with `#` comments, de-duplicated | Same input style as the Bash loop |
| Exit codes 0 / 2 / 1 | 0 all healthy, 2 at least one unhealthy, 1 bad input |

```bash
python3 tools/url-check/url_check.py https://github.com https://www.google.com \
  https://httpbin.org/status/503 --slow-ms 3000
```

## Real runs (WSL laptop)

- **url-check:** GitHub and Google 200 (~1.1 s each), the deliberate 503 flagged UNHEALTHY, exit 2.
  The three checks finished in about the time of the slowest one.
- **disk-report, first run:** 9 false ALERTs on `/snap/...`. Snap packages are read-only `snapfuse`
  images that always report 100%. Fix: add `snapfuse` / `fuse.snapfuse` to the skip list, plus a
  regression test. A second new test checks that columns align with long mount paths.
- **disk-report, after the fix:** only real alerts remain (`/mnt/c`, the Windows drive, at 86%).

## CI change

```yaml
- name: Tool tests
  run: |
    for d in tools/*/; do
      echo "== $d"
      (cd "$d" && python -m pytest -q)
    done
```

Before, the loop listed three tools by name. Now any new tool folder with tests is picked up with no
workflow edit. `pyproject.toml` also lists the new folders in ruff's `src`, so their imports sort as
first-party.

| Tool | Tests |
|---|---|
| disk-report | 11 |
| gke-guard | 3 |
| log-parser | 5 |
| slo-report | 10 |
| url-check | 9 |
| **Tools total** | **38** (plus 9 app tests = 47) |

## Errors and fixes

| Error | Fix |
|---|---|
| `/usr/bin/python3: No module named pytest` | Activate the project venv: `source app/.venv/bin/activate` |
| 9 false alerts on `/snap` mounts | Skip `snapfuse` mounts; regression test added |
| Table columns misaligned with long paths | Column width set by the longest mount path |

## Interview questions

1. **When do you move a Bash script to Python?** When it needs parsing edge cases, retries, concurrency,
   structured output or tests. Bash stays fine for gluing a few commands.
2. **How do you unit-test a tool that reads the real disk or network?** Inject the side effect
   (`df=`, `fetcher=`) and pass fakes in tests. Fast, repeatable, same result in CI and locally.
3. **Tell me about a bug you found in your own tool.** The snapfuse false alerts above, fixed with a
   filter and a regression test.
4. **Why exit codes 0 / 2 / 1?** So automation can tell "problem found" from "tool broken".
5. **Threads or asyncio for many HTTP checks?** Threads for tens to hundreds of URLs: the work is I/O-bound,
   so the GIL is not the limit. asyncio with aiohttp for thousands.
6. **Why retry connection errors but not 5xx?** A timeout can be a blip; a 503 is the service's real answer.
7. **Why loop over `tools/*/` in CI?** New tools are tested automatically; nobody forgets the workflow edit.
