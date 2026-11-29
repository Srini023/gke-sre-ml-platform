#!/usr/bin/env python3
"""slo-report: error-budget report for the iris API, read from the Prometheus HTTP API.

Usage:
    kubectl -n monitoring port-forward svc/prometheus-operated 9090 &
    python3 tools/slo-report/slo_report.py --window 6h
    python3 tools/slo-report/slo_report.py --json
    python3 tools/slo-report/slo_report.py --fail-under 25   # exit 2 if any SLO has <25% budget left

Standard library only, so it runs anywhere Python 3.9+ is installed.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from typing import Callable, Optional

DEFAULT_URL = "http://localhost:9090"
ROUTE = "/predict"

# name, objective, PromQL for bad events, PromQL for 1h burn source (recording rule)
SLOS = {
    "availability": {
        "objective": 0.995,
        "bad": 'sum(increase(http_requests_total{{route="{route}",status=~"5.."}}[{w}]))',
        "ratio_1h": "slo:iris_errors:ratio_rate1h",
    },
    "latency": {
        "objective": 0.95,
        "bad": (
            'sum(increase(http_requests_total{{route="{route}"}}[{w}]))'
            ' - sum(increase(http_request_duration_seconds_bucket{{route="{route}",le="0.25"}}[{w}]))'
        ),
        "ratio_1h": "slo:iris_slow:ratio_rate1h",
    },
}
TOTAL = 'sum(increase(http_requests_total{{route="{route}"}}[{w}]))'

Fetch = Callable[[str], Optional[float]]


class PrometheusError(RuntimeError):
    """Prometheus could not be reached or returned an error."""


def make_fetch(base_url: str, timeout: float = 10.0) -> Fetch:
    """Return a function that runs an instant PromQL query and gives back one number, or None."""

    def fetch(promql: str) -> Optional[float]:
        url = f"{base_url.rstrip('/')}/api/v1/query?" + urllib.parse.urlencode({"query": promql})
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                body = json.load(resp)
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise PrometheusError(f"cannot query {base_url}: {exc}") from exc
        if body.get("status") != "success":
            raise PrometheusError(f"query failed: {body.get('error', 'unknown error')}")
        result = body["data"]["result"]
        if not result:
            return None  # no series: no traffic in the window
        return float(result[0]["value"][1])

    return fetch


@dataclass
class SloResult:
    name: str
    objective: float
    window: str
    total: float
    bad: float
    sli: Optional[float]           # good / total
    budget_allowed: float          # bad events the objective allows in this window
    budget_remaining_pct: Optional[float]
    burn_rate_1h: Optional[float]
    status: str


def evaluate(name: str, objective: float, total: Optional[float], bad: Optional[float],
             ratio_1h: Optional[float], window: str) -> SloResult:
    """Turn raw counts into SLI, remaining budget and burn rate. Pure function: easy to test."""
    total = total or 0.0
    bad = max(bad or 0.0, 0.0)
    budget_fraction = 1.0 - objective
    burn = None if ratio_1h is None else ratio_1h / budget_fraction

    if total <= 0:
        return SloResult(name, objective, window, 0.0, 0.0, None, 0.0, None, burn, "NO DATA")

    allowed = budget_fraction * total
    remaining = 100.0 * (1.0 - bad / allowed)
    if remaining <= 0:
        status = "EXHAUSTED"
    elif remaining < 25:
        status = "LOW"
    else:
        status = "OK"
    return SloResult(name, objective, window, total, bad, 1.0 - bad / total, allowed, remaining, burn, status)


def build_report(fetch: Fetch, window: str, route: str = ROUTE) -> list[SloResult]:
    total = fetch(TOTAL.format(route=route, w=window))
    results = []
    for name, spec in SLOS.items():
        bad = fetch(spec["bad"].format(route=route, w=window))
        ratio_1h = fetch(spec["ratio_1h"])
        results.append(evaluate(name, spec["objective"], total, bad, ratio_1h, window))
    return results


def _fmt(value: Optional[float], spec: str) -> str:
    return "-" if value is None else format(value, spec)


def render_table(results: list[SloResult]) -> str:
    head = f"{'SLO':<13}{'objective':>10}{'SLI':>10}{'requests':>10}{'bad':>8}{'budget left':>13}{'burn 1h':>9}  status"
    lines = [head, "-" * len(head)]
    for r in results:
        lines.append(
            f"{r.name:<13}{r.objective:>10.2%}{_fmt(r.sli, '.3%'):>10}{r.total:>10.0f}{r.bad:>8.0f}"
            f"{(_fmt(r.budget_remaining_pct, '.1f') + '%') if r.budget_remaining_pct is not None else '-':>13}"
            f"{(_fmt(r.burn_rate_1h, '.1f') + 'x') if r.burn_rate_1h is not None else '-':>9}  {r.status}"
        )
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None, fetch: Optional[Fetch] = None) -> int:
    parser = argparse.ArgumentParser(description="Error-budget report for the iris API SLOs.")
    parser.add_argument("--url", default=DEFAULT_URL, help=f"Prometheus base URL (default {DEFAULT_URL})")
    parser.add_argument("--window", default="30d",
                        help="SLO window, a PromQL duration (default 30d; use 6h in the lab, where retention is 6h)")
    parser.add_argument("--json", action="store_true", help="print JSON instead of a table")
    parser.add_argument("--fail-under", type=float, metavar="PCT",
                        help="exit 2 if any SLO has less than PCT%% of its budget left")
    args = parser.parse_args(argv)

    try:
        results = build_report(fetch or make_fetch(args.url), args.window)
    except PrometheusError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps([asdict(r) for r in results], indent=2))
    else:
        print(f"iris {ROUTE} error budget, window {args.window}")
        print(render_table(results))

    if args.fail_under is not None:
        low = [r for r in results if r.budget_remaining_pct is not None and r.budget_remaining_pct < args.fail_under]
        if low:
            print(f"FAIL: budget below {args.fail_under}% for: {', '.join(r.name for r in low)}", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
