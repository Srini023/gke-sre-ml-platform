"""Tests for the fault-injection switches used in the Day 13 SLO drills."""
import time

import pytest
from fastapi.testclient import TestClient

import main


def valid_body():
    # Build a valid request from the model itself, so the test doesn't depend on field names.
    return {name: 5.0 for name in main.IrisFeatures.model_fields}


@pytest.fixture
def client():
    with TestClient(main.app) as c:  # "with" runs the lifespan, which loads the model
        yield c


def test_faults_off_by_default(client, monkeypatch):
    monkeypatch.delenv("FAULT_ERROR_RATE", raising=False)
    monkeypatch.delenv("FAULT_LATENCY_MS", raising=False)
    assert client.post("/predict", json=valid_body()).status_code == 200


def test_error_rate_1_always_returns_503(client, monkeypatch):
    monkeypatch.setenv("FAULT_ERROR_RATE", "1")
    r = client.post("/predict", json=valid_body())
    assert r.status_code == 503
    assert r.json()["detail"] == "injected fault"


def test_injected_503_is_counted_as_5xx_on_predict(client, monkeypatch):
    monkeypatch.setenv("FAULT_ERROR_RATE", "1")
    client.post("/predict", json=valid_body())
    metrics = client.get("/metrics").text
    assert any(
        line.startswith("http_requests_total{")
        and 'route="/predict"' in line and 'status="503"' in line
        for line in metrics.splitlines()
    )


def test_latency_fault_adds_delay(client, monkeypatch):
    monkeypatch.setenv("FAULT_LATENCY_MS", "200")
    start = time.perf_counter()
    r = client.post("/predict", json=valid_body())
    assert r.status_code == 200
    assert time.perf_counter() - start >= 0.2


def test_invalid_input_is_422_even_with_faults_on(client, monkeypatch):
    # Validation runs before predict(), so bad input never spends the availability budget.
    monkeypatch.setenv("FAULT_ERROR_RATE", "1")
    assert client.post("/predict", json={}).status_code == 422
