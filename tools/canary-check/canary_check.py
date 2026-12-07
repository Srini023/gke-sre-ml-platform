#!/usr/bin/env python3
"""canary-check: decide whether an Argo Rollouts canary is healthy enough to promote.

Run by an Argo Rollouts AnalysisTemplate as a Kubernetes Job. Argo passes the pod-template hashes of the
canary and stable ReplicaSets as arguments, so the tool only needs the Prometheus HTTP API: no Kubernetes
client, no extra dependencies and no cluster permissions for the Job.

It compares the canary with fixed limits (the SLO) and with the stable version running at the same time:

    traffic        canary requests in the window >= --min-requests, else INCONCLUSIVE
    error-rate     canary 5xx rate <= --max-error-rate                       (absolute, from the SLO)
    error-vs-base  canary 5xx rate <= stable 5xx rate + --error-margin       (not worse than what runs now)
    p99            canary p99 latency <= --max-p99-ms                        (absolute, from the SLO)
    p99-vs-base    canary p99 latency <= stable p99 x --latency-ratio

A comparison with stable is skipped (not failed) when stable has no traffic, e.g. on the first rollout.

Exit codes (Argo's Job provider treats any non-zero exit as a failed measurement):
    0 PASS          every check passed: promote
    1 FAIL          at least one check failed: Argo aborts and rolls back
    2 INCONCLUSIVE  not enough canary traffic to judge: do not promote on no evidence
    3 ERROR         Prometheus unreachable or bad input

Metric names match the iris API: http_requests_total{route,status} and
http_request_duration_seconds (histogram). Each sample must carry the pod's rollouts-pod-template-hash label,
added by the ServiceMonitor's podTargetLabels (Prometheus renames it rollouts_pod_template_hash).

Standard library only.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass

Fetch = Callable[[str], float | None]

# Only these characters reach a PromQL query: no quotes, braces or operators from the command line.
SAFE_VALUE = re.compile(r"^[A-Za-z0-9_./:-]+$")
SAFE_LABEL = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SAFE_WINDOW = re.compile(r"^[0-9]+[smh]$")

EXIT = {"PASS": 0, "FAIL": 1, "INCONCLUSIVE": 2, "ERROR": 3}


class PrometheusError(RuntimeError):
    """Prometheus could not be reached or returned an error."""


def make_fetch(base_url: str, timeout: float = 10.0) -> Fetch:
    """Instant query that returns one number, or None when there is no series (no traffic)."""

    def fetch(promql: str) -> float | None:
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
            return None
        value = float(result[0]["value"][1])
        return None if math.isnan(value) else value  # histogram_quantile gives NaN with no data

    return fetch


@dataclass
class Queries:
    total: str
    errors: str
    p99: str


def build_queries(namespace: str, route: str, hash_label: str, pod_hash: str, window: str) -> Queries:
    sel = f'namespace="{namespace}",route="{route}",{hash_label}="{pod_hash}"'
    return Queries(
        total=f"sum(increase(http_requests_total{{{sel}}}[{window}]))",
        errors=f'sum(increase(http_requests_total{{{sel},status=~"5.."}}[{window}]))',
        p99=f"histogram_quantile(0.99, sum by (le) (rate(http_request_duration_seconds_bucket{{{sel}}}[{window}])))",
    )


@dataclass
class Measured:
    requests: float
    error_rate: float | None  # None when there were no requests
    p99_ms: float | None


def measure(fetch: Fetch, q: Queries) -> Measured:
    total = fetch(q.total) or 0.0
    errors = fetch(q.errors) or 0.0  # no 5xx series simply means no errors
    p99 = fetch(q.p99)
    return Measured(
        requests=total,
        error_rate=(errors / total) if total > 0 else None,
        p99_ms=(p99 * 1000) if p99 is not None else None,
    )


@dataclass
class Check:
    name: str
    status: str  # PASS, FAIL, SKIP, INCONCLUSIVE
    detail: str


def pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:.2f}%"


def ms(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.0f} ms"


def judge(canary: Measured, stable: Measured, args: argparse.Namespace) -> list[Check]:
    checks: list[Check] = []
    if canary.requests < args.min_requests:
        checks.append(Check("traffic", "INCONCLUSIVE",
                            f"canary served {canary.requests:.0f} requests, need {args.min_requests}"))
        return checks  # too little data: any rate or percentile would be noise
    checks.append(Check("traffic", "PASS", f"canary {canary.requests:.0f} requests, stable {stable.requests:.0f}"))

    ok = canary.error_rate is not None and canary.error_rate <= args.max_error_rate
    checks.append(Check("error-rate", "PASS" if ok else "FAIL",
                        f"canary {pct(canary.error_rate)} vs limit {pct(args.max_error_rate)}"))

    if stable.error_rate is None:
        checks.append(Check("error-vs-base", "SKIP", "stable has no traffic to compare with"))
    else:
        limit = stable.error_rate + args.error_margin
        ok = canary.error_rate is not None and canary.error_rate <= limit
        checks.append(Check("error-vs-base", "PASS" if ok else "FAIL",
                            f"canary {pct(canary.error_rate)} vs stable {pct(stable.error_rate)} "
                            f"+ {pct(args.error_margin)} margin"))

    if canary.p99_ms is None:
        checks.append(Check("p99", "FAIL", "no latency data for the canary"))
    else:
        checks.append(Check("p99", "PASS" if canary.p99_ms <= args.max_p99_ms else "FAIL",
                            f"canary {ms(canary.p99_ms)} vs limit {ms(args.max_p99_ms)}"))

    if stable.p99_ms is None or canary.p99_ms is None:
        checks.append(Check("p99-vs-base", "SKIP", "no stable latency to compare with"))
    else:
        limit = stable.p99_ms * args.latency_ratio
        checks.append(Check("p99-vs-base", "PASS" if canary.p99_ms <= limit else "FAIL",
                            f"canary {ms(canary.p99_ms)} vs stable {ms(stable.p99_ms)} x {args.latency_ratio}"))
    return checks


def verdict(checks: list[Check]) -> str:
    statuses = {c.status for c in checks}
    if "FAIL" in statuses:
        return "FAIL"
    if "INCONCLUSIVE" in statuses:
        return "INCONCLUSIVE"
    return "PASS"


def validate(args: argparse.Namespace) -> str | None:
    for name in ("namespace", "route", "canary_hash", "stable_hash"):
        if not SAFE_VALUE.match(getattr(args, name)):
            return f"--{name.replace('_', '-')} has characters that are not allowed"
    if not SAFE_LABEL.match(args.hash_label):
        return "--hash-label is not a valid Prometheus label name"
    if not SAFE_WINDOW.match(args.window):
        return "--window must look like 5m, 300s or 1h"
    if args.canary_hash == args.stable_hash:
        return "canary and stable hashes are the same"
    return None


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--prometheus", default="http://localhost:9090", help="Prometheus base URL")
    ap.add_argument("--canary-hash", required=True, help="pod-template hash of the canary ReplicaSet")
    ap.add_argument("--stable-hash", required=True, help="pod-template hash of the stable ReplicaSet")
    ap.add_argument("--namespace", default="iris")
    ap.add_argument("--route", default="/predict", help="route to judge (default /predict)")
    ap.add_argument("--hash-label", default="rollouts_pod_template_hash")
    ap.add_argument("--window", default="5m", help="PromQL range, e.g. 5m (default)")
    ap.add_argument("--min-requests", type=int, default=100)
    ap.add_argument("--max-error-rate", type=float, default=0.01, help="absolute 5xx limit (default 0.01)")
    ap.add_argument("--error-margin", type=float, default=0.005, help="allowed 5xx above stable (default 0.005)")
    ap.add_argument("--max-p99-ms", type=float, default=250.0, help="absolute p99 limit in ms (default 250)")
    ap.add_argument("--latency-ratio", type=float, default=1.2, help="allowed p99 vs stable (default 1.2)")
    ap.add_argument("--print-queries", action="store_true", help="print the PromQL and exit")
    ap.add_argument("--json", action="store_true", help="print JSON instead of a table")
    return ap


def render(result: str, checks: list[Check]) -> str:
    lines = [f"{c.status:<12} {c.name:<14} {c.detail}" for c in checks]
    lines.append(f"VERDICT: {result}")
    return "\n".join(lines)


def main(argv: list[str] | None = None, fetch: Fetch | None = None) -> int:
    args = build_parser().parse_args(argv)
    problem = validate(args)
    if problem:
        print(f"canary-check: {problem}", file=sys.stderr)
        return EXIT["ERROR"]

    q_canary = build_queries(args.namespace, args.route, args.hash_label, args.canary_hash, args.window)
    q_stable = build_queries(args.namespace, args.route, args.hash_label, args.stable_hash, args.window)
    if args.print_queries:
        for label, q in (("canary", q_canary), ("stable", q_stable)):
            for kind, promql in asdict(q).items():
                print(f"{label}.{kind}: {promql}")
        return 0

    fetch = fetch or make_fetch(args.prometheus)
    try:
        canary, stable = measure(fetch, q_canary), measure(fetch, q_stable)
    except PrometheusError as exc:
        print(f"canary-check: {exc}", file=sys.stderr)
        return EXIT["ERROR"]

    checks = judge(canary, stable, args)
    result = verdict(checks)
    if args.json:
        print(json.dumps({"verdict": result, "canary": asdict(canary), "stable": asdict(stable),
                          "checks": [asdict(c) for c in checks]}, indent=2))
    else:
        print(render(result, checks), flush=True)
    return EXIT[result]


if __name__ == "__main__":
    sys.exit(main())
