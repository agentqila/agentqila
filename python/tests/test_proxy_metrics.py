"""Operations audit finding 8: the proxy's Prometheus text endpoint (GET /__cc_metrics), no content, bounded labels,
loopback or bearer token only; plus the opt-in JSON log format and the log level."""
import http.client
import io
import json
import logging
import re

import pytest

import proxy_session as ps
from context_compiler import proxy_logging as pl
from context_compiler import proxy_metrics as pm
from context_compiler.trace import TraceWriter

BODY = {"model": "claude-opus-5-5", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}


# ── the module ──

def test_labels_are_bounded_by_their_declared_lists():
    m = pm.ProxyMetrics()
    for i in range(50):
        m.requests.inc(family="user-%d" % i, outcome="418-%d" % i)
    text = m.render().decode()
    assert text.count("cc_proxy_requests_total{") == 1
    assert 'cc_proxy_requests_total{family="other",outcome="other"} 50' in text


def test_histogram_is_cumulative_and_ends_with_inf():
    m = pm.ProxyMetrics()
    for v in (0.04, 0.3, 700):
        m.upstream_latency.observe(v, family="anthropic")
    lines = [l for l in m.render().decode().splitlines() if l.startswith("cc_proxy_upstream_latency_seconds_")]
    assert 'cc_proxy_upstream_latency_seconds_bucket{family="anthropic",le="0.05"} 1' in lines
    assert 'cc_proxy_upstream_latency_seconds_bucket{family="anthropic",le="0.5"} 2' in lines
    assert 'cc_proxy_upstream_latency_seconds_bucket{family="anthropic",le="+Inf"} 3' in lines
    assert 'cc_proxy_upstream_latency_seconds_count{family="anthropic"} 3' in lines


def test_compression_counters_and_a_broken_sample_never_fails_the_scrape():
    m = pm.ProxyMetrics()
    m.note_compression(0.02, 0.001, 4000, 1000)
    m.add_sample("cc_proxy_broken", "gauge", "x", lambda: 1 / 0)
    text = m.render().decode()
    assert "cc_proxy_compression_tokens_saved_total 750" in text
    assert "cc_proxy_broken" not in text
    for line in text.splitlines():  # every line is a comment or `name{labels} value`
        assert line.startswith("#") or re.match(r"^[a-z_]+(\{[^}]*\})? [-+0-9.eEInfNa]+$", line), line


def test_status_class_and_token_rules():
    assert [pm.status_class(s) for s in (200, 302, 404, 503, 0, None)] == ["2xx", "3xx", "4xx", "5xx"] + ["no_response"] * 2
    assert pm.token_from_env({}) == (None, None)
    assert pm.token_from_env({pm.TOKEN_ENV: "short"}) == (None, "too_short")
    tok = "x" * 20
    assert pm.token_from_env({pm.TOKEN_ENV: tok}) == (tok, None)
    assert pm.bearer_ok("Bearer " + tok, tok) and not pm.bearer_ok("Bearer nope", tok)
    assert not pm.bearer_ok("Basic " + tok, tok) and not pm.bearer_ok(None, tok) and not pm.bearer_ok("Bearer x", None)


# ── logging ──

def test_log_level_and_format_settings():
    assert pl.settings({}) == (logging.INFO, "text", [])
    assert pl.settings({"CC_LOG_LEVEL": "debug", "CC_LOG_FORMAT": "JSON"}) == (logging.DEBUG, "json", [])
    level, fmt, problems = pl.settings({"CC_LOG_LEVEL": "loud", "CC_LOG_FORMAT": "xml"})
    assert (level, fmt) == (logging.INFO, "text") and problems == ["CC_LOG_LEVEL", "CC_LOG_FORMAT"]


def test_json_formatter_one_object_per_line_with_request_id():
    f = pl.JsonFormatter(request_id=lambda: "req_1", static={"replica": "r1"})
    rec = logging.LogRecord("cc_proxy", logging.WARNING, __file__, 1, "Could not compress: %s", ("boom",), None)
    out = json.loads(f.format(rec))
    assert out["level"] == "WARNING" and out["message"] == "Could not compress: boom"
    assert out["request_id"] == "req_1" and out["replica"] == "r1" and out["ts"].endswith("Z")
    try:
        raise ValueError("x")
    except ValueError:
        import sys
        rec = logging.LogRecord("cc_proxy", logging.ERROR, __file__, 1, "m", (), sys.exc_info())
    assert "ValueError" in json.loads(f.format(rec))["exc"]


def test_configure_text_default_is_the_old_line():
    buf = io.StringIO()
    root = logging.getLogger()
    saved = root.handlers[:], root.level
    root.handlers.clear()
    try:
        pl.configure({}, stream=buf)
        logging.getLogger("cc_proxy").info("hello")
        assert re.match(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \[AQ Proxy\] hello$", buf.getvalue().strip())
    finally:
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])


# ── on the wire ──

@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_metrics_test")


@pytest.fixture
def live(proxy, monkeypatch):
    fresh = pm.ProxyMetrics()
    proxy._register_metric_samples(fresh)
    monkeypatch.setattr(proxy, "METRICS", fresh)
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    yield s
    s.close()


def _get(s, path="/__cc_metrics", headers=None, host=None):
    c = http.client.HTTPConnection(*s.addr, timeout=10)
    try:
        c.putrequest("GET", path, skip_host=host is not None)
        if host is not None:
            c.putheader("Host", host)
        for k, v in (headers or {}).items():
            c.putheader(k, v)
        c.endheaders()
        r = c.getresponse()
        return r.status, r.read().decode(), {k.lower(): v for k, v in r.getheaders()}
    finally:
        c.close()


def test_a_proxied_request_shows_in_the_requests_upstream_and_compression_series(live):
    assert live.post(BODY)[0] == 200
    status, text, headers = _get(live)
    assert status == 200 and headers["content-type"].startswith("text/plain; version=0.0.4")
    assert 'cc_proxy_requests_total{family="anthropic",outcome="2xx"} 1' in text
    assert 'cc_proxy_upstream_latency_seconds_count{family="anthropic"} 1' in text
    assert "cc_proxy_compression_duration_seconds_count 1" in text
    assert "cc_proxy_inflight_requests 1" in text  # the scrape itself
    for name in ("cc_proxy_admission_rejected_total", "cc_proxy_fail_open_total", "cc_proxy_fail_closed_total",
                 "cc_proxy_telemetry_queue_depth", "cc_proxy_telemetry_dropped_total"):
        assert "# TYPE " + name in text, name
    assert "hi" not in re.sub(r"#.*", "", text).replace("hit", "")  # no content, only numbers


def test_an_upstream_that_is_down_counts_an_upstream_error_and_a_5xx(live, proxy, monkeypatch):
    import socket
    dead = socket.socket()
    dead.bind(("127.0.0.1", 0))
    port = dead.getsockname()[1]
    dead.close()  # nothing listens here: the connect is refused at once
    monkeypatch.setattr(proxy, "ANTHROPIC_API", "127.0.0.1:%d" % port)
    live.post(BODY)
    _, text, _ = _get(live)
    assert 'cc_proxy_upstream_errors_total{family="anthropic"} 1' in text
    assert re.search(r'cc_proxy_requests_total\{family="anthropic",outcome="5xx"\} 1', text)


def test_a_compression_failure_counts_fail_open(live, proxy, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(live.proxy.cc, "begin_request", boom)
    assert live.post(BODY)[0] == 200  # forwarded uncompressed (fail-open)
    _, text, _ = _get(live)
    assert 'cc_proxy_fail_open_total{component="compression"} 1' in text


def test_metrics_are_not_for_a_foreign_host_and_a_token_opens_a_remote_scraper(live, proxy, monkeypatch):
    assert _get(live, host="evil.example")[0] == 403
    # a non-loopback peer is simulated by a Host that is an address but a token-less request from "elsewhere" is
    # still served on loopback; with a token configured, a request with the wrong bearer from a remote peer is 401
    monkeypatch.setattr(proxy, "METRICS_TOKEN", "t" * 20)
    monkeypatch.setattr(proxy.CCProxyHandler, "_metrics_peer_is_loopback", lambda self: False)
    assert _get(live)[0] == 401
    assert _get(live, headers={"Authorization": "Bearer wrong"})[0] == 401
    status, text, _ = _get(live, headers={"Authorization": "Bearer " + "t" * 20})
    assert status == 200 and "cc_proxy_requests_total" in text
    monkeypatch.setattr(proxy, "METRICS_TOKEN", None)
    assert _get(live)[0] == 403  # no token configured: loopback only
