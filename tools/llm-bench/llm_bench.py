#!/usr/bin/env python3
"""llm-bench: measure LLM serving latency and throughput against an OpenAI-compatible endpoint (vLLM).

For each request it streams a completion and records:
  * TTFT  - time to first token (what a user waits before text starts appearing);
  * TPOT  - time per output token after the first (how fast text streams);
  * output tokens and total time.
It runs N requests with C in parallel and reports p50/p95 TTFT, mean TPOT and aggregate tokens/s.

Exit codes: 0 = ok, 2 = p95 TTFT above --fail-ttft-p95-ms (an SLO gate), 1 = every request failed / bad input.
Standard library only.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
import urllib.request
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field

DEFAULT_PROMPT = "Explain in three short paragraphs what a site reliability engineer does and why SLOs matter."


@dataclass
class RequestResult:
    ttft_s: float | None
    total_s: float
    output_tokens: int
    error: str = ""

    @property
    def tpot_s(self) -> float | None:
        """Mean time per output token after the first one."""
        if self.ttft_s is None or self.output_tokens < 2:
            return None
        return (self.total_s - self.ttft_s) / (self.output_tokens - 1)


@dataclass
class Summary:
    requests: int
    failed: int
    concurrency: int
    wall_s: float
    ttft_p50_ms: float | None
    ttft_p95_ms: float | None
    tpot_mean_ms: float | None
    output_tokens: int
    tokens_per_s: float
    errors: list[str] = field(default_factory=list)


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile; None for an empty list."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


def parse_sse(lines: Iterable[bytes]):
    """Yield the JSON objects of an OpenAI-style server-sent-event stream, stopping at [DONE]."""
    for raw in lines:
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            return
        if data:
            yield json.loads(data)


def stream_completion(url: str, model: str, prompt: str, max_tokens: int, timeout: float,
                      opener: Callable = urllib.request.urlopen,
                      clock: Callable[[], float] = time.perf_counter) -> RequestResult:
    body = json.dumps({
        "model": model, "prompt": prompt, "max_tokens": max_tokens, "temperature": 0,
        "stream": True, "stream_options": {"include_usage": True},
    }).encode()
    req = urllib.request.Request(url.rstrip("/") + "/v1/completions", data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    start = clock()
    first: float | None = None
    chunks = 0
    usage_tokens: int | None = None
    try:
        with opener(req, timeout=timeout) as resp:
            for event in parse_sse(resp):
                if event.get("usage"):
                    usage_tokens = event["usage"].get("completion_tokens", usage_tokens)
                for choice in event.get("choices") or []:
                    if choice.get("text"):
                        if first is None:
                            first = clock() - start
                        chunks += 1
    except Exception as exc:  # connection refused, timeout, HTTP error, bad JSON
        return RequestResult(None, clock() - start, 0, f"{type(exc).__name__}: {exc}")
    total = clock() - start
    tokens = usage_tokens if usage_tokens is not None else chunks
    if first is None:
        return RequestResult(None, total, tokens, "no tokens received")
    return RequestResult(first, total, tokens)


def run(n: int, concurrency: int, call: Callable[[], RequestResult],
        clock: Callable[[], float] = time.perf_counter) -> tuple[list[RequestResult], float]:
    start = clock()
    with ThreadPoolExecutor(max_workers=max(1, min(concurrency, n))) as pool:
        results = list(pool.map(lambda _: call(), range(n)))
    return results, clock() - start


def summarise(results: list[RequestResult], concurrency: int, wall_s: float) -> Summary:
    ok = [r for r in results if not r.error]
    ttfts = [r.ttft_s * 1000 for r in ok if r.ttft_s is not None]
    tpots = [r.tpot_s * 1000 for r in ok if r.tpot_s is not None]
    tokens = sum(r.output_tokens for r in ok)
    return Summary(
        requests=len(results),
        failed=len(results) - len(ok),
        concurrency=concurrency,
        wall_s=round(wall_s, 3),
        ttft_p50_ms=None if not ttfts else round(percentile(ttfts, 50), 1),
        ttft_p95_ms=None if not ttfts else round(percentile(ttfts, 95), 1),
        tpot_mean_ms=None if not tpots else round(sum(tpots) / len(tpots), 2),
        output_tokens=tokens,
        tokens_per_s=round(tokens / wall_s, 1) if wall_s > 0 else 0.0,
        errors=sorted({r.error for r in results if r.error})[:5],
    )


def render(s: Summary) -> str:
    def fmt(v, unit=""):
        return "-" if v is None else f"{v}{unit}"
    lines = [
        f"requests      {s.requests} (failed {s.failed}), concurrency {s.concurrency}, wall {s.wall_s}s",
        f"TTFT p50/p95  {fmt(s.ttft_p50_ms, ' ms')} / {fmt(s.ttft_p95_ms, ' ms')}",
        f"TPOT mean     {fmt(s.tpot_mean_ms, ' ms/token')}",
        f"throughput    {s.tokens_per_s} output tokens/s ({s.output_tokens} tokens)",
    ]
    lines += [f"error         {e}" for e in s.errors]
    return "\n".join(lines)


def main(argv: list[str] | None = None, opener: Callable = urllib.request.urlopen) -> int:
    ap = argparse.ArgumentParser(description="Benchmark an OpenAI-compatible LLM endpoint (TTFT, TPOT, tokens/s).")
    ap.add_argument("--url", default="http://localhost:8000", help="base URL (default http://localhost:8000)")
    ap.add_argument("--model", default="Qwen/Qwen3-0.6B", help="model name served by the endpoint")
    ap.add_argument("--requests", type=int, default=20, help="number of requests (default 20)")
    ap.add_argument("--concurrency", type=int, default=4, help="requests in parallel (default 4)")
    ap.add_argument("--max-tokens", type=int, default=128, help="output tokens per request (default 128)")
    ap.add_argument("--prompt", default=DEFAULT_PROMPT)
    ap.add_argument("--timeout", type=float, default=120.0, help="seconds per request (default 120)")
    ap.add_argument("--fail-ttft-p95-ms", type=float, help="exit 2 if p95 TTFT is above this (SLO gate)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = ap.parse_args(argv)
    if args.requests < 1 or args.concurrency < 1 or args.max_tokens < 1:
        print("llm-bench: --requests, --concurrency and --max-tokens must be at least 1", file=sys.stderr)
        return 1

    def call() -> RequestResult:
        return stream_completion(args.url, args.model, args.prompt, args.max_tokens, args.timeout, opener=opener)

    results, wall = run(args.requests, args.concurrency, call)
    summary = summarise(results, args.concurrency, wall)
    print(json.dumps(asdict(summary), indent=2) if args.json else render(summary))
    if summary.failed == summary.requests:
        return 1
    if args.fail_ttft_p95_ms is not None and summary.ttft_p95_ms is not None \
            and summary.ttft_p95_ms > args.fail_ttft_p95_ms:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
