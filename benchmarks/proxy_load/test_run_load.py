"""Tests for the pure parts of run_load (python -m pytest benchmarks/proxy_load)."""
import socket
import http.client

import run_load as rl


def test_percentile():
    v = list(range(1, 101))
    assert rl.percentile(v, 50) == 50.5
    assert rl.percentile(v, 99) > 99 and rl.percentile([], 50) is None and rl.percentile([7], 99) == 7


def test_classify():
    assert rl.classify_error(socket.timeout()) == "timeout"
    assert rl.classify_error(ConnectionRefusedError()) == "connect_refused"
    assert rl.classify_error(http.client.RemoteDisconnected("x")) == "reset"
    assert rl.classify_error(status=503) == "http_503"
    assert rl.classify_error(ValueError()).startswith("other:")


def test_summarize_counts_errors_and_rate():
    s = [(True, None, 0.1, 0.05)] * 8 + [(False, "timeout", 5.0, None), (False, "http_503", 0.01, 0.01)]
    r = rl.summarize(s, 2.0)
    assert r["rps_ok"] == 4.0 and r["rps_all"] == 5.0 and r["error_count"] == 2
    assert r["errors"] == {"timeout": 1, "http_503": 1} and r["p50_ms"] == 100.0


def test_free_port_never_the_owners():
    for _ in range(20):
        assert rl.free_port() not in rl.FORBIDDEN_PORTS


def test_port_open_refuses_owner_ports():
    import pytest
    with pytest.raises(RuntimeError):
        rl.port_open(8760)
    with pytest.raises(RuntimeError):
        rl.port_open(8741)


def test_proxy_timers_are_read_from_the_prometheus_text():
    a = rl.parse_timers("")
    assert a == {k: (0.0, 0.0) for k in rl.TIMERS}
    text = "\n".join([
        "# HELP cc_proxy_compression_lock_wait_seconds x",
        'cc_proxy_compression_lock_wait_seconds_bucket{le="0.005"} 3',
        "cc_proxy_compression_lock_wait_seconds_sum 0.5",
        "cc_proxy_compression_lock_wait_seconds_count 10",
        "cc_proxy_compression_duration_seconds_sum 0.2",
        "cc_proxy_compression_duration_seconds_count 10",
        'cc_proxy_upstream_latency_seconds_sum{family="anthropic"} 1.0',
        'cc_proxy_upstream_latency_seconds_sum{family="openai"} 0.5',
        'cc_proxy_upstream_latency_seconds_count{family="anthropic"} 20',
        'cc_proxy_upstream_latency_seconds_count{family="openai"} 10',
    ])
    b = rl.parse_timers(text)
    assert b["lock_wait_ms"] == (0.5, 10.0) and b["upstream_headers_ms"] == (1.5, 30.0)
    assert rl.timers_delta(a, b) == {"lock_wait_ms": 50.0, "compression_ms": 20.0, "upstream_headers_ms": 50.0}
    assert rl.timers_delta(b, b) == {k: None for k in rl.TIMERS}

