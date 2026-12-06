#!/usr/bin/env python3
"""cert-check: TLS certificate expiry and validity for endpoints and certificate files.

Python version of the usual one-liner, run by hand for each host:

    echo | openssl s_client -connect host:443 -servername host 2>/dev/null | openssl x509 -noout -enddate

What it adds:
  * many targets at once, in parallel (--workers); targets from arguments or a file (one per line, # comments);
  * local certificate files too (--file), so a new certificate can be checked before it is uploaded;
  * a status per certificate, with thresholds that match the renewal process:
      OK       more than --warn days left (default 45, the renewal reminder)
      WARN     --warn days or fewer
      CRIT     --crit days or fewer (default 14)
      EXPIRED  past its end date
      INVALID  not expired, but not trusted for that name (self-signed, unknown CA, hostname mismatch)
      ERROR    could not connect or read the certificate
    An invalid certificate still gets its expiry date: the tool reconnects without verification to read it;
  * JSON output (--json) for monitoring, and a clear exit code:
      0 = every certificate OK, 2 = at least one WARN/CRIT/EXPIRED/INVALID/ERROR, 1 = bad input.

Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import ssl
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from urllib.parse import urlsplit

DAY = 86400

# A fetcher returns (decoded certificate, verification error or "") for (host, port, timeout).
Fetcher = Callable[[str, int, float], tuple[dict, str]]


@dataclass
class Result:
    target: str
    status: str
    days_left: int | None = None
    not_after: str = ""
    subject: str = ""
    issuer: str = ""
    detail: str = ""


def parse_target(text: str) -> tuple[str, int]:
    """'host', 'host:8443', 'https://host/path' or '[::1]:443' -> (host, port). Raises ValueError if unusable."""
    text = text.strip()
    parts = urlsplit(text if "://" in text else "//" + text)
    if not parts.hostname:
        raise ValueError(f"no host in {text!r}")
    return parts.hostname, parts.port or 443


def decode_der(der: bytes) -> dict:
    """Decode a DER certificate into the same dict shape as SSLSocket.getpeercert().

    The standard library has no public certificate parser; ssl._ssl._test_decode_cert is the one Python's own
    tests use. It reads from a file, so the certificate goes through a temporary PEM file.
    """
    pem = ssl.DER_cert_to_PEM_cert(der)
    with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as fh:
        fh.write(pem)
        path = fh.name
    try:
        return ssl._ssl._test_decode_cert(path)
    finally:
        os.unlink(path)


def load_cert_file(path: str) -> dict:
    """First certificate in a PEM file (the leaf, in a usual chain file)."""
    return ssl._ssl._test_decode_cert(path)


def fetch_cert(host: str, port: int, timeout: float, cafile: str | None = None) -> tuple[dict, str]:
    """Fetch the server certificate. Verify it first; if verification fails, fetch it again unverified."""
    ctx = ssl.create_default_context(cafile=cafile)
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as tls:
                return tls.getpeercert(), ""
    except ssl.SSLCertVerificationError as exc:
        verify_error = exc.verify_message or str(exc)

    raw = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    raw.check_hostname = False
    raw.verify_mode = ssl.CERT_NONE  # only to read the dates of a certificate we already know is untrusted
    with socket.create_connection((host, port), timeout=timeout) as sock:
        with raw.wrap_socket(sock, server_hostname=host) as tls:
            return decode_der(tls.getpeercert(binary_form=True)), verify_error


def common_name(name: tuple) -> str:
    """CN from a getpeercert() subject/issuer: ((('commonName', 'x'),), ...)."""
    for rdn in name or ():
        for key, value in rdn:
            if key == "commonName":
                return value
    return ""


def classify(days_left: int, warn: int, crit: int, verify_error: str = "") -> str:
    if days_left < 0:
        return "EXPIRED"
    if verify_error:
        return "INVALID"
    if days_left <= crit:
        return "CRIT"
    if days_left <= warn:
        return "WARN"
    return "OK"


def evaluate(target: str, cert: dict, verify_error: str, now: float, warn: int, crit: int) -> Result:
    expires = ssl.cert_time_to_seconds(cert["notAfter"])
    days_left = int((expires - now) // DAY)
    return Result(
        target=target,
        status=classify(days_left, warn, crit, verify_error),
        days_left=days_left,
        not_after=time.strftime("%Y-%m-%d", time.gmtime(expires)),
        subject=common_name(cert.get("subject", ())),
        issuer=common_name(cert.get("issuer", ())),
        detail=verify_error,
    )


def check_endpoint(target: str, fetch: Fetcher, now: float, warn: int, crit: int, timeout: float) -> Result:
    try:
        host, port = parse_target(target)
        cert, verify_error = fetch(host, port, timeout)
        return evaluate(target, cert, verify_error, now, warn, crit)
    except (OSError, ValueError, KeyError) as exc:  # DNS, refused, timeout, TLS handshake, bad target
        return Result(target=target, status="ERROR", detail=str(exc) or type(exc).__name__)


def check_file(path: str, now: float, warn: int, crit: int) -> Result:
    if not os.path.isfile(path):
        return Result(target=path, status="ERROR", detail="file not found")
    try:
        return evaluate(path, load_cert_file(path), "", now, warn, crit)
    except (OSError, ValueError, KeyError, ssl.SSLError) as exc:
        return Result(target=path, status="ERROR", detail=str(exc) or type(exc).__name__)


def read_targets_file(path: str) -> list[str]:
    with open(path) as fh:
        lines = (line.split("#", 1)[0].strip() for line in fh)
        return [line for line in lines if line]


def run(endpoints: list[str], files: list[str], *, warn: int, crit: int, timeout: float, workers: int,
        fetch: Fetcher, now: float | None = None) -> list[Result]:
    now = time.time() if now is None else now
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = list(pool.map(lambda t: check_endpoint(t, fetch, now, warn, crit, timeout), endpoints))
    results += [check_file(p, now, warn, crit) for p in files]
    # most urgent first: problems, then fewest days left
    order = {"ERROR": 0, "EXPIRED": 1, "INVALID": 2, "CRIT": 3, "WARN": 4, "OK": 5}
    return sorted(results, key=lambda r: (order[r.status], r.days_left if r.days_left is not None else -1))


def render(results: list[Result]) -> str:
    rows = [("STATUS", "DAYS", "EXPIRES", "TARGET", "SUBJECT", "DETAIL")]
    for r in results:
        days = "-" if r.days_left is None else str(r.days_left)
        rows.append((r.status, days, r.not_after or "-", r.target, r.subject or "-", r.detail))
    widths = [max(len(row[i]) for row in rows) for i in range(5)]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(row[:5], widths)) + ("  " + row[5] if row[5] else "")
                     for row in rows)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("targets", nargs="*", help="host, host:port or https:// URL")
    ap.add_argument("--targets-file", help="file with one target per line (# comments allowed)")
    ap.add_argument("--file", action="append", default=[], help="local PEM certificate file (repeatable)")
    ap.add_argument("--warn", type=int, default=45, help="WARN at this many days left or fewer (default 45)")
    ap.add_argument("--crit", type=int, default=14, help="CRIT at this many days left or fewer (default 14)")
    ap.add_argument("--cafile", help="extra CA bundle to trust (e.g. an internal CA)")
    ap.add_argument("--timeout", type=float, default=5.0, help="seconds per connection (default 5)")
    ap.add_argument("--workers", type=int, default=8, help="parallel checks (default 8)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of a table")
    return ap


def main(argv: list[str] | None = None, fetch: Fetcher | None = None) -> int:
    args = build_parser().parse_args(argv)
    endpoints = list(args.targets)
    try:
        if args.targets_file:
            endpoints += read_targets_file(args.targets_file)
    except OSError as exc:
        print(f"cert-check: {exc}", file=sys.stderr)
        return 1
    if not endpoints and not args.file:
        print("cert-check: give at least one target, --targets-file or --file", file=sys.stderr)
        return 1
    if args.crit > args.warn:
        print("cert-check: --crit must not be larger than --warn", file=sys.stderr)
        return 1

    fetcher = fetch or (lambda h, p, t: fetch_cert(h, p, t, args.cafile))
    results = run(endpoints, args.file, warn=args.warn, crit=args.crit, timeout=args.timeout,
                  workers=args.workers, fetch=fetcher)
    print(json.dumps([asdict(r) for r in results], indent=2) if args.json else render(results))
    return 0 if all(r.status == "OK" for r in results) else 2


if __name__ == "__main__":
    sys.exit(main())
