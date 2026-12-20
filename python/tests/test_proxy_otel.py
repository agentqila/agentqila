"""The proxy's OTel wiring: off by default, status without headers, usage kept for export without Postgres, bounded
shutdown, and a black-hole backend never touching the request path."""
import json
import socket
import statistics
import time
from types import SimpleNamespace

import pytest

from proxy_session import Sink, load_proxy, start
from telemetry_samples import KEY, sample_trace
from context_compiler.otel_config import load_settings
from context_compiler.trace import TraceRecorder, TraceWriter


def _in_memory_logs():
    try:
        from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter as InMemoryLogs
    except ImportError:  # pragma: no cover - older SDKs
        from opentelemetry.sdk._logs.export import InMemoryLogExporter as InMemoryLogs
    return InMemoryLogs()


@pytest.fixture(scope="module")
def proxy():
    return load_proxy("cc_proxy_otel_test")


def test_export_is_off_unless_enabled(proxy):
    assert proxy._start_otel(load_settings({"enabled": False}, {})) == (None, "disabled")
    assert proxy._start_otel(load_settings({"enabled": True}, {"OTEL_SDK_DISABLED": "true"})) == (None, "disabled")
    assert proxy.otel_exporter is None  # conftest sets CC_PROXY_OTEL=0
    assert proxy.cc._otel is None  # one exporter per proxy: the interceptor's legacy one is never kept


def test_status_reports_counts_never_headers(proxy, monkeypatch):
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from context_compiler.otel import OtelExporter
    exp = OtelExporter(load_settings({"enabled": True, "headers": {"authorization": "Bearer sekrit-9"}}, {}),
                       span_exporter=InMemorySpanExporter(), metric_reader=InMemoryMetricReader(),
                       log_exporter=_in_memory_logs(), key=KEY)
    monkeypatch.setattr(proxy, "otel_exporter", exp)
    s = start(proxy, monkeypatch, TraceWriter(Sink(), exporter=exp))
    try:
        status, body = s.get("/__cc_status")
    finally:
        s.close()
        exp.shutdown(2.0)
    d = json.loads(body)
    assert status == 200 and d["otel"]["available"] is True and "traces" in d["otel"]
    assert set(d["otel"]["metrics"]) == {"recorded", "exported", "failed"}
    assert b"sekrit" not in body and b"authorization" not in body


def test_status_without_an_exporter_says_why(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "otel_exporter", None)
    s = start(proxy, monkeypatch, TraceWriter(Sink()))
    try:
        status, body = s.get("/__cc_status")
    finally:
        s.close()
    assert status == 200 and json.loads(body)["otel"] == {"enabled": False, "available": False, "reason": "disabled"}


def test_usage_row_is_kept_for_export_without_postgres(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "pg_sink", None)
    monkeypatch.setattr(proxy, "otel_exporter", object())
    t = TraceRecorder()
    proxy._record_llm_usage({"model": "claude-opus-5-5"}, {"input_tokens": 7, "output_tokens": 3}, t)
    assert t.usage_row["model"] == "claude-opus-5-5" and t.usage_row["input_tokens"] == 7
    assert t.rows()[0]["action"] == "skipped"


def test_shutdown_drains_then_flushes_with_a_cap(proxy, monkeypatch):
    calls = []
    monkeypatch.setattr(proxy, "trace_writer", SimpleNamespace(drain=lambda s: calls.append(("drain", s))))
    monkeypatch.setattr(proxy, "otel_exporter", SimpleNamespace(shutdown=lambda s: calls.append(("flush", s))))
    proxy._shutdown_telemetry()
    assert calls == [("drain", 1.0), ("flush", 2.0)]
    monkeypatch.setattr(proxy, "otel_exporter", SimpleNamespace(shutdown=lambda s: 1 / 0))
    proxy._shutdown_telemetry()  # never raises


def _black_hole_exporter():
    from context_compiler.otel import OtelExporter
    hole = socket.socket()
    hole.bind(("localhost", 0))
    hole.listen(64)
    host, port = hole.getsockname()[:2]
    return hole, OtelExporter(load_settings({"enabled": True, "endpoint": f"http://{host}:{port}"}, {}), key=KEY)


def test_writer_drains_with_a_black_hole_backend():  # Review Focus 3
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    hole, exp = _black_hole_exporter()
    try:
        w = TraceWriter(None, exporter=exp)
        for _ in range(50):
            w.submit(sample_trace())
        assert w.drain(5.0) and w.export_failed == 0
    finally:
        exp.shutdown(2.0)
        hole.close()


@pytest.mark.perf
def test_submit_stays_cheap_with_a_black_hole_backend():
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    hole, exp = _black_hole_exporter()
    try:
        w = TraceWriter(None, exporter=exp)
        ts = []
        for _ in range(200):
            t = sample_trace()
            t0 = time.perf_counter()
            w.submit(t)
            ts.append((time.perf_counter() - t0) * 1000)
        assert statistics.median(ts) < 0.05
    finally:
        exp.shutdown(2.0)
        hole.close()


def test_status_says_decisions_are_exported_not_stored_without_postgres(proxy, monkeypatch):
    exp = SimpleNamespace(record=lambda *a: None, record_firings=lambda *a: None, status=lambda: {"available": True})
    monkeypatch.setattr(proxy, "otel_exporter", exp)
    w = TraceWriter(None, exporter=exp)
    s = start(proxy, monkeypatch, w)
    try:
        d = json.loads(s.get("/__cc_status")[1])
    finally:
        s.close()
        w.drain(2.0)
    assert d["tool_decisions"] == {"enabled": True, "recording": False, "exported": True}


def test_the_legacy_endpoint_is_replaced_by_one_new_exporter(monkeypatch, tmp_path):
    """CC_OTEL_ENDPOINT alone used to make the interceptor export; the proxy now exports through exactly one
    OtelExporter instead (the legacy one is stopped), never silently nothing."""
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    for k in ("CC_PROXY_OTEL", "OTEL_SDK_DISABLED", "CC_OTEL_ENABLED", "OTEL_EXPORTER_OTLP_ENDPOINT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CC_OTEL_ENDPOINT", "127.0.0.1:%d" % srv.server_address[1])
    monkeypatch.setenv("CC_TELEMETRY_KEY_PATH", str(tmp_path / "telemetry.key"))  # never the user's key file
    p = load_proxy("cc_proxy_otel_legacy_test")
    try:
        assert p.cc._otel is None and p.otel_exporter is not None and p.OTEL_REASON == ""
        assert p.trace_writer is not None and p.trace_writer.exporter is p.otel_exporter
        assert p.otel_exporter.status()["available"] is True
    finally:
        p._shutdown_telemetry()
        srv.shutdown()
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    q = load_proxy("cc_proxy_otel_legacy_off_test")
    assert q.cc._otel is None and q.otel_exporter is None and q.OTEL_REASON == "disabled"


def test_export_with_tracing_off_warns_once_at_start(proxy, caplog):
    """CC_PROXY_TRACE=0 with export on: records carry no steps (every outcome ok), so the proxy says so."""
    with caplog.at_level("WARNING", logger="cc_proxy"):
        assert proxy._warn_export_without_trace(object(), False) is True
    assert "CC_PROXY_TRACE=0" in caplog.text
    assert proxy._warn_export_without_trace(object(), True) is False
    assert proxy._warn_export_without_trace(None, False) is False


def test_the_start_log_names_the_origin_never_the_path(caplog, tmp_path, monkeypatch):
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    from context_compiler.otel import start_exporter
    monkeypatch.setenv("CC_TELEMETRY_KEY_PATH", str(tmp_path / "telemetry.key"))  # never the user's key file
    with caplog.at_level("INFO", logger="context_compiler.otel"):
        exp, reason = start_exporter(load_settings(
            {"enabled": True, "endpoint": "http://127.0.0.1:9/v1/tok-sekrit-path/otlp"}, {}))
    try:
        assert exp is not None and reason == ""
        assert "http://127.0.0.1:9" in caplog.text and "tok-sekrit-path" not in caplog.text
    finally:
        exp.shutdown(0.5)
