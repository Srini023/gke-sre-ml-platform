"""Tests for cert-check: unit tests with fake certificates, plus a real TLS server on localhost."""
from __future__ import annotations

import shutil
import socket
import ssl
import subprocess
import threading
import time

import pytest

import cert_check as cc

NOW = cc.ssl.cert_time_to_seconds("Jan  1 00:00:00 2027 GMT")


def fake_cert(days_from_now: float, cn: str = "api.example.com") -> dict:
    not_after = time.strftime("%b %d %H:%M:%S %Y GMT", time.gmtime(NOW + days_from_now * cc.DAY))
    return {"notAfter": not_after, "subject": ((("commonName", cn),),),
            "issuer": ((("commonName", "Example CA"),),)}


def fetch_returning(cert: dict, verify_error: str = ""):
    return lambda host, port, timeout: (cert, verify_error)


# --- parsing and classification -------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("example.com", ("example.com", 443)),
    ("example.com:8443", ("example.com", 8443)),
    ("https://example.com/health", ("example.com", 443)),
    ("https://example.com:9443/x", ("example.com", 9443)),
    ("[::1]:8443", ("::1", 8443)),
])
def test_parse_target(text, expected):
    assert cc.parse_target(text) == expected


def test_parse_target_rejects_empty():
    with pytest.raises(ValueError):
        cc.parse_target("   ")


@pytest.mark.parametrize("days, verify_error, status", [
    (200, "", "OK"),
    (46, "", "OK"),
    (45, "", "WARN"),   # the 45-day renewal reminder
    (15, "", "WARN"),
    (14, "", "CRIT"),
    (0, "", "CRIT"),
    (-1, "", "EXPIRED"),
    (200, "self-signed certificate", "INVALID"),
    (-3, "certificate has expired", "EXPIRED"),  # expired wins over invalid
])
def test_classify(days, verify_error, status):
    assert cc.classify(days, warn=45, crit=14, verify_error=verify_error) == status


def test_evaluate_reads_dates_and_names():
    r = cc.evaluate("api.example.com", fake_cert(30.5), "", NOW, warn=45, crit=14)
    assert (r.status, r.days_left, r.not_after) == ("WARN", 30, "2027-01-31")
    assert (r.subject, r.issuer) == ("api.example.com", "Example CA")


# --- endpoints with a fake fetcher ----------------------------------------------------------

def test_endpoint_ok():
    r = cc.check_endpoint("api.example.com", fetch_returning(fake_cert(120)), NOW, 45, 14, 5)
    assert r.status == "OK" and r.days_left == 120


def test_endpoint_untrusted_still_reports_expiry():
    r = cc.check_endpoint("x", fetch_returning(fake_cert(90), "self-signed certificate"), NOW, 45, 14, 5)
    assert r.status == "INVALID" and r.days_left == 90 and "self-signed" in r.detail


def test_endpoint_connection_error_is_error_not_crash():
    def refuse(host, port, timeout):
        raise ConnectionRefusedError("Connection refused")
    r = cc.check_endpoint("down.example.com", refuse, NOW, 45, 14, 5)
    assert r.status == "ERROR" and "refused" in r.detail and r.days_left is None


def test_run_sorts_most_urgent_first():
    certs = {"ok.example.com": fake_cert(300), "soon.example.com": fake_cert(10), "warn.example.com": fake_cert(40)}
    results = cc.run(list(certs), [], warn=45, crit=14, timeout=5, workers=4, now=NOW,
                     fetch=lambda h, p, t: (certs[h], ""))
    assert [r.target for r in results] == ["soon.example.com", "warn.example.com", "ok.example.com"]


# --- command line ---------------------------------------------------------------------------

def test_main_exit_codes(capsys):
    assert cc.main(["ok.example.com"], fetch=lambda h, p, t: (fake_cert(10_000), "")) == 0
    assert cc.main(["soon.example.com"], fetch=lambda h, p, t: (fake_cert(5), "")) == 2
    assert cc.main([]) == 1  # nothing to check
    assert cc.main(["x", "--warn", "10", "--crit", "20"]) == 1  # crit above warn
    capsys.readouterr()


def test_targets_file_skips_comments_and_blank_lines(tmp_path):
    f = tmp_path / "targets.txt"
    f.write_text("# production\napi.example.com\n\nwww.example.com:8443  # behind the LB\n")
    assert cc.read_targets_file(str(f)) == ["api.example.com", "www.example.com:8443"]


def test_json_output(capsys):
    cc.main(["api.example.com", "--json"], fetch=lambda h, p, t: (fake_cert(10_000), ""))
    data = cc.json.loads(capsys.readouterr().out)
    assert data[0]["status"] == "OK" and data[0]["subject"] == "api.example.com"


# --- real certificate and a real TLS server on localhost --------------------------------------

needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed")


@pytest.fixture(scope="module")
def self_signed(tmp_path_factory):
    """A self-signed certificate for 'localhost', valid for 10 days."""
    d = tmp_path_factory.mktemp("tls")
    cert, key = d / "cert.pem", d / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
                    "-out", str(cert), "-days", "10", "-subj", "/CN=localhost",
                    "-addext", "subjectAltName=DNS:localhost"], check=True, capture_output=True)
    return str(cert), str(key)


@pytest.fixture(scope="module")
def tls_server(self_signed):
    cert, key = self_signed
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    srv = socket.create_server(("127.0.0.1", 0))
    port = srv.getsockname()[1]

    def serve():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return  # server closed
            try:
                with ctx.wrap_socket(conn, server_side=True):
                    pass  # handshake only
            except (ssl.SSLError, OSError):
                pass  # client rejected our certificate: expected in some tests

    threading.Thread(target=serve, daemon=True).start()
    yield port
    srv.close()


@needs_openssl
def test_real_server_self_signed_is_invalid_but_dated(tls_server):
    r = cc.check_endpoint(f"localhost:{tls_server}", cc.fetch_cert, time.time(), 45, 14, 5)
    assert r.status == "INVALID" and "self-signed" in r.detail
    assert r.days_left in (9, 10) and r.subject == "localhost"


@needs_openssl
def test_real_server_trusted_with_cafile_is_crit(tls_server, self_signed):
    fetch = lambda h, p, t: cc.fetch_cert(h, p, t, cafile=self_signed[0])  # noqa: E731
    r = cc.check_endpoint(f"localhost:{tls_server}", fetch, time.time(), 45, 14, 5)
    assert r.status == "CRIT" and r.detail == ""  # trusted now; 10 days left is under --crit 14


@needs_openssl
def test_real_server_hostname_mismatch(tls_server, self_signed):
    fetch = lambda h, p, t: cc.fetch_cert(h, p, t, cafile=self_signed[0])  # noqa: E731
    r = cc.check_endpoint(f"127.0.0.1:{tls_server}", fetch, time.time(), 45, 14, 5)
    assert r.status == "INVALID" and "mismatch" in r.detail.lower()


@needs_openssl
def test_local_certificate_file(self_signed):
    r = cc.check_file(self_signed[0], time.time(), 45, 14)
    assert r.status == "CRIT" and r.subject == "localhost"


def test_missing_certificate_file_is_error():
    r = cc.check_file("/no/such/cert.pem", time.time(), 45, 14)
    assert r.status == "ERROR" and r.detail == "file not found"


def test_file_that_is_not_a_certificate_is_error(tmp_path):
    f = tmp_path / "notes.txt"
    f.write_text("not a certificate")
    assert cc.check_file(str(f), time.time(), 45, 14).status == "ERROR"


def test_closed_port_is_error():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # bound but not listening
    r = cc.check_endpoint(f"127.0.0.1:{port}", cc.fetch_cert, time.time(), 45, 14, 2)
    assert r.status == "ERROR"
