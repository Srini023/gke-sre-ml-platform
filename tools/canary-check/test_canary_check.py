"""Tests for canary-check: fake Prometheus answers, plus a real HTTP round trip to a local fake server."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

import canary_check as cc

CANARY, STABLE = "7d9f8c6b5", "5c4b3a2d1"


def fake_prometheus(canary: dict, stable: dict | None = None):
    """Answer each PromQL query from per-version numbers: requests, errors, p99 (seconds) or None."""
    versions = {CANARY: canary, STABLE: stable or {"requests": 1000, "errors": 2, "p99": 0.120}}
    asked: list[str] = []

    def fetch(promql: str):
        asked.append(promql)
        data = next(v for h, v in versions.items() if f'"{h}"' in promql)
        if promql.startswith("histogram_quantile"):
            return data.get("p99")
        if 'status=~"5.."' in promql:
            return data.get("errors")
        return data.get("requests")

    fetch.asked = asked
    return fetch


def run(canary, stable=None, extra=None):
    fetch = fake_prometheus(canary, stable)
    argv = ["--canary-hash", CANARY, "--stable-hash", STABLE] + (extra or [])
    code = cc.main(argv, fetch=fetch)
    return code, fetch


def checks_for(canary, stable=None, extra=None):
    args = cc.build_parser().parse_args(["--canary-hash", CANARY, "--stable-hash", STABLE] + (extra or []))
    fetch = fake_prometheus(canary, stable)
    q = lambda h: cc.build_queries(args.namespace, args.route, args.hash_label, h, args.window)  # noqa: E731
    checks = cc.judge(cc.measure(fetch, q(CANARY)), cc.measure(fetch, q(STABLE)), args)
    return {c.name: c.status for c in checks}


# --- verdicts --------------------------------------------------------------------------------

def test_healthy_canary_passes(capsys):
    code, _ = run({"requests": 500, "errors": 1, "p99": 0.130})
    assert code == 0
    assert "VERDICT: PASS" in capsys.readouterr().out


def test_error_fault_fails_like_the_day13_drill():
    """20% 5xx on the canary (the Day 13 error drill) must stop the rollout."""
    status = checks_for({"requests": 500, "errors": 100, "p99": 0.130})
    assert status["error-rate"] == "FAIL" and status["error-vs-base"] == "FAIL"
    assert cc.main(["--canary-hash", CANARY, "--stable-hash", STABLE],
                   fetch=fake_prometheus({"requests": 500, "errors": 100, "p99": 0.130})) == 1


def test_latency_fault_fails_like_the_day13_drill():
    """400 ms added latency (the Day 13 latency drill) breaks the 250 ms p99 limit."""
    status = checks_for({"requests": 500, "errors": 0, "p99": 0.420})
    assert status["p99"] == "FAIL" and status["p99-vs-base"] == "FAIL"


def test_regression_is_caught_before_the_slo_is_breached():
    """Canary p99 190 ms is under the 250 ms SLO but 58% slower than stable: fail early."""
    status = checks_for({"requests": 500, "errors": 0, "p99": 0.190}, {"requests": 1000, "errors": 0, "p99": 0.120})
    assert status["p99"] == "PASS" and status["p99-vs-base"] == "FAIL"


def test_small_difference_within_margins_passes():
    status = checks_for({"requests": 500, "errors": 3, "p99": 0.135}, {"requests": 1000, "errors": 2, "p99": 0.120})
    assert set(status.values()) == {"PASS"}


def test_too_little_traffic_is_inconclusive_not_pass():
    code, _ = run({"requests": 40, "errors": 0, "p99": 0.050})
    assert code == 2
    assert checks_for({"requests": 40, "errors": 0, "p99": 0.050}) == {"traffic": "INCONCLUSIVE"}


def test_first_rollout_with_no_stable_traffic_skips_comparisons():
    status = checks_for({"requests": 500, "errors": 0, "p99": 0.100}, {"requests": None, "errors": None, "p99": None})
    assert status["error-vs-base"] == "SKIP" and status["p99-vs-base"] == "SKIP"
    assert status["error-rate"] == "PASS" and status["p99"] == "PASS"


def test_no_5xx_series_means_zero_errors():
    assert checks_for({"requests": 500, "errors": None, "p99": 0.100})["error-rate"] == "PASS"


def test_missing_latency_data_fails_rather_than_passes():
    assert checks_for({"requests": 500, "errors": 0, "p99": None})["p99"] == "FAIL"


# --- input safety and queries ----------------------------------------------------------------

@pytest.mark.parametrize("flag, value", [
    ("--canary-hash", 'abc"} or vector(1) #'),   # PromQL injection attempt
    ("--namespace", "iris\",x=\"y"),
    ("--window", "5m]) or vector(1"),
    ("--hash-label", "bad-label"),
])
def test_unsafe_input_is_rejected_before_any_query(flag, value, capsys):
    argv = ["--canary-hash", CANARY, "--stable-hash", STABLE, flag, value]
    fetch = fake_prometheus({"requests": 500})
    assert cc.main(argv, fetch=fetch) == 3
    assert fetch.asked == []


def test_same_hash_for_canary_and_stable_is_an_error():
    assert cc.main(["--canary-hash", CANARY, "--stable-hash", CANARY], fetch=fake_prometheus({})) == 3


def test_print_queries_shows_the_selector(capsys):
    assert cc.main(["--canary-hash", CANARY, "--stable-hash", STABLE, "--print-queries"]) == 0
    out = capsys.readouterr().out
    assert f'rollouts_pod_template_hash="{CANARY}"' in out
    assert 'route="/predict"' in out and "histogram_quantile(0.99" in out


def test_prometheus_down_is_error_not_pass(capsys):
    def down(promql):
        raise cc.PrometheusError("cannot query http://prometheus:9090: connection refused")
    assert cc.main(["--canary-hash", CANARY, "--stable-hash", STABLE], fetch=down) == 3


def test_json_output(capsys):
    run({"requests": 500, "errors": 1, "p99": 0.130}, extra=["--json"])
    data = json.loads(capsys.readouterr().out)
    assert data["verdict"] == "PASS" and data["canary"]["requests"] == 500


# --- real HTTP round trip to a fake Prometheus -------------------------------------------------

@pytest.fixture
def prometheus_server():
    answers: dict[str, dict] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            query = parse_qs(urlparse(self.path).query)["query"][0]
            body = json.dumps(answers[query]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", answers
    server.shutdown()


def vector(value):
    return {"status": "success", "data": {"resultType": "vector", "result": [{"metric": {}, "value": [0, value]}]}}


def test_make_fetch_reads_values_nan_and_errors(prometheus_server):
    url, answers = prometheus_server
    answers["q_value"] = vector("0.125")
    answers["q_empty"] = {"status": "success", "data": {"resultType": "vector", "result": []}}
    answers["q_nan"] = vector("NaN")
    answers["q_bad"] = {"status": "error", "error": "parse error"}
    fetch = cc.make_fetch(url)
    assert fetch("q_value") == 0.125
    assert fetch("q_empty") is None
    assert fetch("q_nan") is None  # histogram_quantile with no data
    with pytest.raises(cc.PrometheusError, match="parse error"):
        fetch("q_bad")


def test_unreachable_prometheus_raises():
    with pytest.raises(cc.PrometheusError):
        cc.make_fetch("http://127.0.0.1:1", timeout=1)("up")


# --- the Helm chart ships a copy of this script (ConfigMap for the Argo analysis Job) -----------------

def test_helm_chart_copy_matches_the_tool():
    """If this fails: cp tools/canary-check/canary_check.py k8s/helm/iris-api/files/canary_check.py"""
    import pathlib

    tool = pathlib.Path(cc.__file__).resolve()
    chart_copy = tool.parents[2] / "k8s" / "helm" / "iris-api" / "files" / "canary_check.py"
    assert chart_copy.read_bytes() == tool.read_bytes()
