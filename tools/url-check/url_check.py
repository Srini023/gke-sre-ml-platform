#!/usr/bin/env python3
"""url-check: concurrent HTTP health check with latency, as JSON or a table.

Python rewrite of the usual Bash loop:

    for u in $(cat urls.txt); do
      curl -s -o /dev/null -w "%{http_code} %{time_total} $u\\n" --max-time 5 "$u"
    done

which checks one URL at a time (N URLs x timeout = slow) and has no clear pass/fail.
This version:
  * checks URLs in parallel with a thread pool (--workers), so total time is roughly the slowest URL;
  * per-request timeout and an optional retry for connection errors;
  * a URL is healthy if its status is in --expect (default 200-399) and latency <= --slow-ms;
  * exit code: 0 = all healthy, 2 = at least one unhealthy, 1 = bad input.

Standard library only.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass


@dataclass
class Result:
    url: str
    status: int | None
    latency_ms: int
    healthy: bool
    error: str = ""


def fetch(url: str, timeout: float) -> int:
    """Return the HTTP status code. HTTP errors (4xx/5xx) are statuses, not exceptions."""
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "url-check/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def parse_expect(spec: str) -> set[int]:
    """'200-399' or '200,204,301' or a mix: '200-299,301'."""
    codes: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            lo, hi = part.split("-", 1)
            codes.update(range(int(lo), int(hi) + 1))
        elif part:
            codes.add(int(part))
    return codes


def check(url: str, fetcher: Callable[[str, float], int], timeout: float, expect: set[int],
          slow_ms: int, retries: int = 1, clock: Callable[[], float] = time.monotonic) -> Result:
    error = ""
    for attempt in range(retries + 1):
        start = clock()
        try:
            status = fetcher(url, timeout)
        except Exception as exc:  # timeouts, DNS failures, refused connections
            error = f"{type(exc).__name__}: {exc}"
            if attempt < retries:
                continue
            return Result(url, None, int((clock() - start) * 1000), False, error)
        latency = int((clock() - start) * 1000)
        healthy = status in expect and latency <= slow_ms
        reason = "" if healthy else ("unexpected status" if status not in expect else f"slow (> {slow_ms} ms)")
        return Result(url, status, latency, healthy, reason)
    return Result(url, None, 0, False, error)  # pragma: no cover


def check_all(urls: list[str], workers: int = 10, **kwargs) -> list[Result]:
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(urls)))) as pool:
        return list(pool.map(lambda u: check(u, **kwargs), urls))  # map keeps input order


def read_urls(path: str | None, positional: list[str]) -> list[str]:
    urls = list(positional)
    if path:
        with open(path, encoding="utf-8") as fh:
            urls += [ln.strip() for ln in fh if ln.strip() and not ln.lstrip().startswith("#")]
    return list(dict.fromkeys(urls))  # de-duplicate, keep order


def render_table(results: list[Result]) -> str:
    rows = [f"{'STATUS':>6} {'MS':>6}  {'HEALTH':<9} URL"]
    for r in results:
        rows.append(f"{r.status if r.status is not None else '-':>6} {r.latency_ms:>6}  "
                    f"{'ok' if r.healthy else 'UNHEALTHY':<9} {r.url}" + (f"  ({r.error})" if r.error else ""))
    return "\n".join(rows)


def main(argv: list[str] | None = None, fetcher: Callable[[str, float], int] = fetch) -> int:
    ap = argparse.ArgumentParser(description="Check many URLs in parallel.")
    ap.add_argument("urls", nargs="*", help="URLs to check")
    ap.add_argument("-f", "--file", help="file with one URL per line (# for comments)")
    ap.add_argument("--timeout", type=float, default=5.0, help="seconds per request (default 5)")
    ap.add_argument("--workers", type=int, default=10, help="parallel requests (default 10)")
    ap.add_argument("--expect", default="200-399", help="healthy status codes (default 200-399)")
    ap.add_argument("--slow-ms", type=int, default=2000, help="latency above this is unhealthy (default 2000)")
    ap.add_argument("--retries", type=int, default=1, help="retries on connection errors (default 1)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of a table")
    args = ap.parse_args(argv)

    try:
        urls = read_urls(args.file, args.urls)
        expect = parse_expect(args.expect)
    except (OSError, ValueError) as exc:
        print(f"url-check: {exc}", file=sys.stderr)
        return 1
    if not urls:
        print("url-check: no URLs given", file=sys.stderr)
        return 1

    results = check_all(urls, workers=args.workers, fetcher=fetcher, timeout=args.timeout,
                        expect=expect, slow_ms=args.slow_ms, retries=args.retries)
    unhealthy = [r for r in results if not r.healthy]
    if args.json:
        print(json.dumps({"checked": len(results), "unhealthy": len(unhealthy),
                          "results": [asdict(r) for r in results]}, indent=2))
    else:
        print(render_table(results))
    return 2 if unhealthy else 0


if __name__ == "__main__":
    sys.exit(main())
