import json

import pytest

import slo_report as sr


def fake_fetch(values):
    """Return a fetch() that answers by matching a substring of the PromQL."""
    def fetch(promql):
        for key, value in values.items():
            if key in promql:
                return value
        return None
    return fetch


def test_healthy_service_has_most_budget_left():
    r = sr.evaluate("availability", 0.995, total=10_000, bad=10, ratio_1h=0.001, window="6h")
    # 50 bad requests allowed; 10 used -> 80% left
    assert r.budget_allowed == pytest.approx(50)
    assert r.budget_remaining_pct == pytest.approx(80)
    assert r.sli == pytest.approx(0.999)
    assert r.burn_rate_1h == pytest.approx(0.2)
    assert r.status == "OK"


def test_exhausted_budget():
    r = sr.evaluate("availability", 0.995, total=10_000, bad=80, ratio_1h=0.18, window="6h")
    assert r.budget_remaining_pct == pytest.approx(-60)
    assert r.burn_rate_1h == pytest.approx(36)  # the Day 13 drill: 18% errors = 36x burn
    assert r.status == "EXHAUSTED"


def test_low_budget():
    r = sr.evaluate("latency", 0.95, total=1_000, bad=40, ratio_1h=None, window="6h")
    assert r.budget_remaining_pct == pytest.approx(20)
    assert r.status == "LOW"
    assert r.burn_rate_1h is None


def test_no_traffic_is_no_data_not_a_crash():
    r = sr.evaluate("latency", 0.95, total=None, bad=None, ratio_1h=None, window="6h")
    assert r.status == "NO DATA"
    assert r.sli is None


def test_negative_bad_from_counter_resets_is_clamped():
    r = sr.evaluate("latency", 0.95, total=100, bad=-0.4, ratio_1h=None, window="6h")
    assert r.bad == 0
    assert r.budget_remaining_pct == pytest.approx(100)


def test_build_report_uses_the_right_queries():
    seen = []
    def fetch(q):
        seen.append(q)
        return 100.0
    sr.build_report(fetch, "6h")
    assert any('le="0.25"' in q and "[6h]" in q for q in seen)
    assert any('status=~"5.."' in q for q in seen)
    assert "slo:iris_errors:ratio_rate1h" in seen
    assert "slo:iris_slow:ratio_rate1h" in seen


def test_main_json_output(capsys):
    fetch = fake_fetch({
        'status=~"5.."': 5.0,          # availability bad
        ' - sum(': 10.0,               # latency bad = total - fast (Prometheus does the subtraction)
        "http_requests_total": 1_000.0,  # total
        "slo:": 0.0,
    })
    assert sr.main(["--json", "--window", "6h"], fetch=fetch) == 0
    data = {d["name"]: d for d in json.loads(capsys.readouterr().out)}
    assert data["availability"]["bad"] == 5
    assert data["availability"]["budget_remaining_pct"] == pytest.approx(0)
    assert data["latency"]["budget_remaining_pct"] == pytest.approx(80)


def test_fail_under_returns_2(capsys):
    fetch = fake_fetch({'status=~"5.."': 50.0, ' - sum(': 0.0, "http_requests_total": 1_000.0})
    assert sr.main(["--fail-under", "25"], fetch=fetch) == 2
    assert "availability" in capsys.readouterr().err


def test_prometheus_unreachable_returns_1(capsys):
    def broken(_):
        raise sr.PrometheusError("cannot query http://localhost:9090: connection refused")
    assert sr.main([], fetch=broken) == 1
    assert "ERROR" in capsys.readouterr().err


def test_make_fetch_parses_prometheus_json(monkeypatch):
    class Resp:
        def __init__(self, body): self.body = body
        def read(self, *a): return self.body
        def __enter__(self): return self
        def __exit__(self, *a): return False

    payload = {"status": "success", "data": {"resultType": "vector", "result": [{"metric": {}, "value": [0, "42.5"]}]}}
    monkeypatch.setattr(sr.urllib.request, "urlopen",
                        lambda url, timeout: Resp(json.dumps(payload).encode()))
    assert sr.make_fetch("http://x")("up") == 42.5

    empty = {"status": "success", "data": {"resultType": "vector", "result": []}}
    monkeypatch.setattr(sr.urllib.request, "urlopen",
                        lambda url, timeout: Resp(json.dumps(empty).encode()))
    assert sr.make_fetch("http://x")("up") is None
