import json
import time

import llm_bench as lb


def sse(*events, done=True):
    lines = [f"data: {json.dumps(e)}\n".encode() for e in events]
    if done:
        lines.append(b"data: [DONE]\n")
    return lines


class FakeResp(list):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def opener_for(lines, capture=None):
    def opener(req, timeout):
        if capture is not None:
            capture.append(json.loads(req.data))
        return FakeResp(lines)
    return opener


def ticking_clock(step=0.1):
    t = [0.0]

    def clock():
        t[0] += step
        return t[0]
    return clock


def test_percentile_nearest_rank():
    assert lb.percentile([], 95) is None
    assert lb.percentile([5, 1, 3], 50) == 3
    assert lb.percentile(list(range(1, 101)), 95) == 95


def test_parse_sse_skips_noise_and_stops_at_done():
    lines = [b": keep-alive\n", b"\n"] + sse({"choices": [{"text": "a"}]}) + [b'data: {"late": 1}\n']
    assert list(lb.parse_sse(lines)) == [{"choices": [{"text": "a"}]}]


def test_stream_completion_ttft_tokens_from_usage():
    lines = sse({"choices": [{"text": "Hel"}]}, {"choices": [{"text": "lo"}]},
                {"choices": [], "usage": {"completion_tokens": 5}})
    sent = []
    r = lb.stream_completion("http://x/", "m", "p", 16, 5, opener=opener_for(lines, sent), clock=ticking_clock())
    assert r.error == "" and r.output_tokens == 5
    assert r.ttft_s is not None and r.ttft_s > 0
    assert sent[0]["stream"] is True and sent[0]["max_tokens"] == 16


def test_tokens_fall_back_to_chunk_count_without_usage():
    lines = sse({"choices": [{"text": "a"}]}, {"choices": [{"text": ""}]}, {"choices": [{"text": "b"}]})
    r = lb.stream_completion("http://x", "m", "p", 8, 5, opener=opener_for(lines), clock=ticking_clock())
    assert r.output_tokens == 2


def test_tpot_needs_two_tokens():
    assert lb.RequestResult(0.5, 1.5, 1).tpot_s is None
    assert lb.RequestResult(0.5, 1.5, 11).tpot_s == 0.1


def test_connection_error_is_reported():
    def broken(req, timeout):
        raise ConnectionRefusedError("refused")
    r = lb.stream_completion("http://x", "m", "p", 8, 5, opener=broken, clock=ticking_clock())
    assert r.ttft_s is None and "ConnectionRefusedError" in r.error


def test_empty_stream_is_an_error():
    r = lb.stream_completion("http://x", "m", "p", 8, 5, opener=opener_for(sse()), clock=ticking_clock())
    assert r.error == "no tokens received"


def test_summarise_ignores_failed_requests():
    results = [lb.RequestResult(0.2, 1.2, 11), lb.RequestResult(0.4, 1.4, 11), lb.RequestResult(None, 0.1, 0, "boom")]
    s = lb.summarise(results, concurrency=2, wall_s=2.0)
    assert s.failed == 1 and s.output_tokens == 22 and s.tokens_per_s == 11.0
    assert s.ttft_p50_ms == 200.0 and s.ttft_p95_ms == 400.0 and s.tpot_mean_ms == 100.0
    assert s.errors == ["boom"]


def test_main_exit_codes(capsys):
    ok = opener_for(sse({"choices": [{"text": "hi"}]}, {"choices": [{"text": "!"}]}))
    assert lb.main(["--requests", "3", "--concurrency", "2", "--json"], opener=ok) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["requests"] == 3 and out["failed"] == 0

    def slow(req, timeout):
        time.sleep(0.02)  # 20 ms before the first token
        return ok(req, timeout)
    assert lb.main(["--requests", "2", "--fail-ttft-p95-ms", "5"], opener=slow) == 2
    assert lb.main(["--requests", "2", "--fail-ttft-p95-ms", "5000"], opener=slow) == 0

    def broken(req, timeout):
        raise TimeoutError("slow")
    assert lb.main(["--requests", "2"], opener=broken) == 1
    assert lb.main(["--requests", "0"], opener=ok) == 1
