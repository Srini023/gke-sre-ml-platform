import json
import threading
import time

import url_check as uc

STATUSES = {"https://ok.test": 200, "https://redirect.test": 301, "https://down.test": 503}


def fake_fetch(url, timeout):
    if url == "https://dns.test":
        raise OSError("Name or service not known")
    return STATUSES[url]


def test_parse_expect_ranges_and_lists():
    assert uc.parse_expect("200-202,301") == {200, 201, 202, 301}


def test_check_healthy_and_unhealthy():
    kw = dict(fetcher=fake_fetch, timeout=1, expect=uc.parse_expect("200-399"), slow_ms=1000)
    assert uc.check("https://ok.test", **kw).healthy
    assert uc.check("https://redirect.test", **kw).healthy
    bad = uc.check("https://down.test", **kw)
    assert not bad.healthy and bad.status == 503 and bad.error == "unexpected status"


def test_connection_error_is_retried_then_reported():
    calls = []

    def flaky(url, timeout):
        calls.append(url)
        raise TimeoutError("timed out")

    r = uc.check("https://x.test", fetcher=flaky, timeout=1, expect={200}, slow_ms=1000, retries=2)
    assert len(calls) == 3 and r.status is None and "TimeoutError" in r.error


def test_retry_recovers():
    calls = []

    def once_then_ok(url, timeout):
        calls.append(url)
        if len(calls) == 1:
            raise ConnectionResetError("reset")
        return 200

    assert uc.check("https://x.test", fetcher=once_then_ok, timeout=1, expect={200}, slow_ms=1000).healthy


def test_slow_response_is_unhealthy():
    ticks = iter([0.0, 2.5])  # fake clock: 2500 ms
    r = uc.check("https://ok.test", fetcher=fake_fetch, timeout=5, expect={200}, slow_ms=2000,
                 clock=lambda: next(ticks))
    assert r.latency_ms == 2500 and not r.healthy and r.error.startswith("slow")


def test_check_all_runs_in_parallel_and_keeps_order():
    active, peak, lock = [0], [0], threading.Lock()

    def sleepy(url, timeout):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.2)
        with lock:
            active[0] -= 1
        return 200

    urls = [f"https://h{i}.test" for i in range(5)]
    start = time.monotonic()
    results = uc.check_all(urls, workers=5, fetcher=sleepy, timeout=1, expect={200}, slow_ms=5000)
    assert time.monotonic() - start < 0.6  # serial would take ~1.0 s
    assert peak[0] > 1
    assert [r.url for r in results] == urls


def test_read_urls_file_comments_and_dedup(tmp_path):
    f = tmp_path / "urls.txt"
    f.write_text("# prod\nhttps://ok.test\n\nhttps://down.test\nhttps://ok.test\n")
    assert uc.read_urls(str(f), ["https://redirect.test"]) == [
        "https://redirect.test", "https://ok.test", "https://down.test"]


def test_main_json_exit_codes(capsys):
    rc = uc.main(["--json", "https://ok.test", "https://dns.test"], fetcher=fake_fetch)
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["checked"] == 2 and out["unhealthy"] == 1
    assert uc.main(["https://ok.test"], fetcher=fake_fetch) == 0


def test_main_no_urls_is_input_error(capsys):
    assert uc.main([], fetcher=fake_fetch) == 1
    assert "no URLs" in capsys.readouterr().err
