"""OtelExporter (spec Phase C): shape per level with the SDK's in-memory exporters, cardinality, the stdlib OTLP
receiver, a black-hole backend, and the deprecated aliases. Skips without the `otel` extra."""
import json
import logging
import socket
import threading
import time
import warnings
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("opentelemetry.sdk")
try:  # SDK >= 1.39 renamed it; the old name warns DeprecationWarning (N-9)
    from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter as InMemoryLogExporter  # noqa: E402
except ImportError:  # pragma: no cover - older SDKs
    from opentelemetry.sdk._logs.export import InMemoryLogExporter  # noqa: E402
from opentelemetry.sdk.metrics.export import InMemoryMetricReader  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402
from opentelemetry.trace import SpanKind, StatusCode  # noqa: E402

from telemetry_samples import KEY, SAMPLE_DECISIONS, sample_trace  # noqa: E402
from context_compiler import otel  # noqa: E402


@pytest.mark.parametrize("signal", ["traces", "logs"])
def test_bounded_export_queue_counts_overflow_without_blocking(signal):
    from types import SimpleNamespace
    entered, release = threading.Event(), threading.Event()
    counts = {"exported": 0, "failed": 0, "dropped": 0}
    def count(signal, key, n=1):
        counts[key] += n
    owner = SimpleNamespace(_count=count, _warn_once=lambda message: None)
    class Slow:
        def export(self, batch):
            entered.set()
            assert release.wait(5)
            return type(otel._failure(signal)).SUCCESS
        def shutdown(self):
            pass
    queued = otel._QueuedExporter(otel._Counting(Slow(), owner, signal), owner, signal, capacity=1, batch_size=1)
    try:
        queued.export([object()])
        assert entered.wait(2)
        queued.export([object(), object()])
        assert counts["dropped"] == 1
        assert not queued.force_flush(1)
        release.set()
        assert queued.force_flush(2000)
        assert counts == {"exported": 2, "failed": 0, "dropped": 1}
    finally:
        release.set()
        queued.shutdown()
from context_compiler.otel import CCOpenTelemetryExporter, OtelExporter, OtelSink, start_exporter  # noqa: E402
from context_compiler.otel_config import load_settings  # noqa: E402
from context_compiler.telemetry_catalog import METRIC_NAMES  # noqa: E402


def _exporter(level="info"):
    spans, reader, logs = InMemorySpanExporter(), InMemoryMetricReader(), InMemoryLogExporter()
    s = load_settings({"enabled": True, "level": level, "environment": "dev"}, {})
    return OtelExporter(s, span_exporter=spans, metric_reader=reader, log_exporter=logs, key=KEY), spans, reader, logs


def _points(reader):
    data = reader.get_metrics_data()
    out = []
    for rm in (data.resource_metrics if data else ()):
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                for p in m.data.data_points:
                    out.append((m.name, dict(p.attributes), p))
    return out


def _record(exp, trace=None, decisions=SAMPLE_DECISIONS):
    t = trace or sample_trace()
    exp.record(t, t.rows(), t.usage_row, list(decisions))
    assert exp.force_flush(5.0)
    return t


def test_info_exports_one_client_span_with_genai_attributes_and_a_clean_resource():
    exp, spans, _, _ = _exporter("info")
    t = _record(exp)
    # one chat span per request, plus an execute_tool span for each tool decision (GenAI conventions)
    (span,) = [x for x in spans.get_finished_spans() if x.name.startswith("chat ")]
    tool_spans = [x for x in spans.get_finished_spans() if x.name.startswith("execute_tool")]
    assert tool_spans and all(x.kind == SpanKind.INTERNAL for x in tool_spans)
    assert span.name == "chat claude-opus-5-5" and span.kind == SpanKind.CLIENT and not span.events
    assert span.start_time == int(t.started_at * 1e9) and span.end_time - span.start_time == 95_000_000
    a = dict(span.attributes)
    assert a["gen_ai.operation.name"] == "chat" and a["gen_ai.provider.name"] == "anthropic"
    assert a["gen_ai.usage.input_tokens"] == 12 and len(a["gen_ai.conversation.id"]) == 16
    assert set(span.resource.attributes) == {"service.name", "service.version", "deployment.environment"}
    exp.shutdown(2.0)


def test_debug_exports_children_and_step_events():
    exp, spans, _, logs = _exporter("debug")
    _record(exp)
    by = {s.name: s for s in spans.get_finished_spans()}
    root = by["chat claude-opus-5-5"]
    assert {"cc.preprocess", "upstream"} <= set(by)
    assert by["cc.preprocess"].parent.span_id == root.context.span_id and by["upstream"].kind == SpanKind.CLIENT
    assert [e.name for e in root.events] == ["cc.step", "cc.step"]
    outcomes = sorted(ld.log_record.attributes.get("cc.tool.outcome") for ld in logs.get_finished_logs()
                      if ld.log_record.body == "cc.tool.decision")
    assert outcomes == ["approved", "rejected_user"]
    exp.shutdown(2.0)


def test_warn_exports_spans_only_for_flagged_requests_and_error_none():
    exp, spans, _, logs = _exporter("warn")
    _record(exp)
    assert spans.get_finished_spans() == ()
    _record(exp, sample_trace(warn=True))
    (span,) = spans.get_finished_spans()
    assert span.status.status_code != StatusCode.ERROR
    severities = {ld.log_record.severity_text for ld in logs.get_finished_logs()}
    assert severities <= {"WARN", "ERROR"}
    exp.shutdown(2.0)
    exp, spans, _, _ = _exporter("error")
    _record(exp, sample_trace(error=True))
    assert spans.get_finished_spans() == ()
    exp.shutdown(2.0)


def test_errors_set_span_status():
    exp, spans, _, _ = _exporter("info")
    _record(exp, sample_trace(error=True))
    chat = [x for x in spans.get_finished_spans() if x.name.startswith("chat ")][0]
    assert chat.status.status_code == StatusCode.ERROR
    exp.shutdown(2.0)


def test_metrics_shape():
    exp, _, reader, _ = _exporter("error")
    _record(exp)
    pts = _points(reader)
    assert {n for n, _, _ in pts} <= METRIC_NAMES
    types = {a["gen_ai.token.type"] for n, a, _ in pts if n == "gen_ai.client.token.usage"}
    assert types == {"input", "output", "cache_read", "cache_write"}
    (dec,) = [a for n, a, _ in pts if n == "cc.tool.decisions" and a.get("cc.tool.outcome") == "rejected_user"]
    assert dec["cc.command_class"] == "rm" and dec["cc.client"] == "claude_code"
    exp.shutdown(2.0)


def test_cardinality_stays_bounded_for_500_tool_names():  # Review Focus 5
    exp, _, reader, _ = _exporter("error")
    ds = [{"tool": f"Tool{i}", "outcome": "approved"} for i in range(250)]
    ds += [{"tool": f"mcp__srv{i % 3}__x{i}", "outcome": "approved"} for i in range(250)]
    _record(exp, decisions=ds)
    tools = {a["cc.tool"] for n, a, _ in _points(reader) if n == "cc.tool.decisions"}
    assert tools == {"other", "mcp:srv0", "mcp:srv1", "mcp:srv2"}
    exp.shutdown(2.0)


def test_status_counts_and_no_headers():
    spans, reader, logs = InMemorySpanExporter(), InMemoryMetricReader(), InMemoryLogExporter()
    s = load_settings({"enabled": True, "headers": {"authorization": "Bearer sekrit"}}, {})
    exp = OtelExporter(s, span_exporter=spans, metric_reader=reader, log_exporter=logs, key=KEY)
    _record(exp)
    st = exp.status()
    assert st["available"] and st["traces"]["exported"] == len(spans.get_finished_spans()) >= 1 and st["metrics"]["recorded"] > 0
    assert st["logs"]["exported"] >= 1 and "sekrit" not in json.dumps(st)
    exp.shutdown(2.0)


def test_record_never_raises():
    class Bad:
        @property
        def policy(self):
            raise RuntimeError("broken trace /home/alice")

    exp, _, _, _ = _exporter("debug")
    exp.record(Bad(), "not rows", 42, None)
    assert exp.status()["record_failed"] == 1
    exp.shutdown(2.0)


def test_without_the_sdk_export_is_unavailable(monkeypatch):
    monkeypatch.setattr(otel, "sdk_available", lambda: (False, "opentelemetry-sdk not installed"))
    exp = OtelExporter(load_settings({"enabled": True}, {}), key=KEY)
    assert not exp.available and exp.status()["available"] is False
    exp.record(sample_trace(), [], None, [])  # no-op
    assert start_exporter(load_settings({"enabled": True}, {}))[0] is None


def test_stdlib_otlp_http_receiver_gets_all_three_signals():
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    got = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            got.append((self.path, self.headers.get("x-team")))
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("localhost", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    host, port = srv.server_address[:2]
    try:
        exp = OtelExporter(load_settings({"enabled": True, "endpoint": f"http://{host}:{port}",
                                          "headers": {"x-team": "t1"}}, {}), key=KEY)
        assert exp.available
        t = sample_trace()
        exp.record(t, t.rows(), t.usage_row, SAMPLE_DECISIONS)
        assert exp.shutdown(5.0)
    finally:
        srv.shutdown()
    assert {p for p, _ in got} == {"/v1/traces", "/v1/metrics", "/v1/logs"} and {h for _, h in got} == {"t1"}


def test_shutdown_is_bounded_when_the_backend_never_answers():  # Review Focus 3
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    hole = socket.socket()
    hole.bind(("localhost", 0))
    hole.listen(16)  # accepts connections into the backlog, never answers
    host, port = hole.getsockname()[:2]
    try:
        exp = OtelExporter(load_settings({"enabled": True, "endpoint": f"http://{host}:{port}"}, {}), key=KEY)
        t = sample_trace()
        t0 = time.monotonic()
        exp.record(t, t.rows(), t.usage_row, SAMPLE_DECISIONS)
        assert time.monotonic() - t0 < 0.5  # record never waits on the network
        t0 = time.monotonic()
        exp.shutdown(2.0)
        assert time.monotonic() - t0 < 3.0
    finally:
        hole.close()


class _FakeExporter:
    instances: list = []

    def __init__(self, settings, **kw):
        self.settings, self.packets, self.available = settings, [], True
        _FakeExporter.instances.append(self)

    def record_packet(self, d):
        self.packets.append(d)

    def shutdown(self, timeout_s=2.0):
        return True

    def force_flush(self, timeout_s=2.0):
        return True


def test_deprecated_aliases_use_the_batch_pipeline(monkeypatch):
    monkeypatch.setattr(otel, "OtelExporter", _FakeExporter)
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        legacy = CCOpenTelemetryExporter(endpoint="localhost:4317", export_type="grpc")
    assert any(issubclass(x.category, DeprecationWarning) for x in w)
    fake = _FakeExporter.instances[-1]
    assert fake.settings.endpoint == "http://localhost:4317" and fake.settings.protocol == "grpc"
    legacy.export_packet({"input_tokens": 100, "output_tokens": 40})
    assert fake.packets == [{"input_tokens": 100, "output_tokens": 40}]
    monkeypatch.delenv("CC_OTEL_ENABLED", raising=False)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        sink = OtelSink()
    sink.emit(object())  # disabled: no-op
    sink.close()
    from context_compiler.otel_export import CCOpenTelemetryExporter as A
    from context_compiler.otel_exporter import OtelSink as B
    assert A is CCOpenTelemetryExporter and B is OtelSink


def test_packet_path_records_metrics_only():
    exp, spans, reader, _ = _exporter("debug")
    exp.record_packet({"input_tokens": 100, "output_tokens": 40, "blocked": True, "source_name": "/home/alice/x"})
    exp.force_flush(5.0)
    pts = [(n, a) for n, a, _ in _points(reader)]
    assert ("cc.compression.tokens_saved", {"cc.client": "sdk", "gen_ai.provider.name": "generic"}) in pts
    assert ("cc.component.actions", {"cc.client": "sdk", "gen_ai.provider.name": "generic",
                                     "cc.component": "secret_guard", "cc.action": "blocked"}) in pts
    assert spans.get_finished_spans() == () and "alice" not in json.dumps([a for _, a in pts])
    exp.shutdown(2.0)


def test_firings_become_a_metric_and_a_warn_log():
    exp, _, reader, logs = _exporter("warn")
    exp.record_firings([{"rule_id": "builtin.session_usd", "mode": "enforce", "trigger": "after_response",
                         "outcome": "done", "actions": [{"action": "warn"}], "action_outcomes": ["done"]},
                        {"rule_id": "builtin.loop.block", "mode": "enforce", "trigger": "before_request",
                         "outcome": "applied", "actions": [{"action": "block"}], "action_outcomes": ["applied"]}],
                       {"run_id": "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e", "request_id": None})
    assert exp.force_flush(5.0)
    (pt,) = [a for n, a, _ in _points(reader) if n == "cc.guard.firings"]
    assert pt["cc.guard.rule"] == "builtin.session_usd" and pt["cc.guard.trigger"] == "after_response"
    (ld,) = [ld for ld in logs.get_finished_logs() if ld.log_record.body == "cc.guard.fired"]
    assert ld.log_record.severity_text == "WARN" and len(ld.log_record.attributes["cc.run.id"]) == 16
    exp.shutdown(2.0)


def test_logs_carry_the_resource():
    exp, _, _, logs = _exporter("debug")
    _record(exp)
    finished = logs.get_finished_logs()
    assert finished
    for ld in finished:
        res = getattr(ld, "resource", None) or ld.log_record.resource
        assert set(res.attributes) == {"service.name", "service.version", "deployment.environment"}
    exp.shutdown(2.0)


def test_a_decision_only_request_without_steps_exports_no_empty_spans():
    # Tracing off: the writer still hands over the request with rows=[] for its tool decisions.
    exp, spans, reader, _ = _exporter("debug")
    t = sample_trace()
    exp.record(t, [], t.usage_row, list(SAMPLE_DECISIONS))
    assert exp.force_flush(5.0)
    finished = spans.get_finished_spans()
    assert finished and all(s.start_time > 0 and s.end_time >= s.start_time for s in finished)
    root = next(s for s in finished if s.parent is None)
    assert dict(root.attributes)["gen_ai.operation.name"] == "chat" and not root.events
    assert any(n == "cc.tool.decisions" for n, _, _ in _points(reader))
    assert exp.status()["record_failed"] == 0
    exp.shutdown(2.0)


def test_an_empty_record_set_touches_nothing(monkeypatch):
    exp, spans, reader, logs = _exporter("debug")
    monkeypatch.setattr(otel, "build_records", lambda *a: {"spans": [], "metrics": [], "logs": []})
    exp.record(sample_trace(), [], None, [])
    exp.record_firings([])
    assert exp.force_flush(5.0)
    assert spans.get_finished_spans() == () and logs.get_finished_logs() == ()
    st = exp.status()
    assert st["record_failed"] == 0 and st["traces"]["exported"] == 0 and st["metrics"]["recorded"] == 0
    exp.shutdown(2.0)


def test_spans_without_a_start_time_are_skipped(monkeypatch):
    exp, spans, _, _ = _exporter("info")
    bad = {"name": "chat x", "kind": "client", "attrs": {}, "start_ns": 0, "end_ns": 0, "events": [],
           "error": False, "children": []}
    monkeypatch.setattr(otel, "build_records", lambda *a: {"spans": [bad], "metrics": [], "logs": []})
    exp.record(sample_trace(), [], None, [])
    assert exp.force_flush(5.0) and spans.get_finished_spans() == ()
    exp.shutdown(2.0)


def test_a_binding_panic_is_counted_never_raised(monkeypatch):
    class Panic(BaseException):  # pyo3's PanicException derives from BaseException
        pass

    def boom(*a):
        raise Panic("cc-telemetry: test panic")

    exp, _, _, _ = _exporter("debug")
    monkeypatch.setattr(otel, "build_records", boom)
    monkeypatch.setattr(otel, "firing_records", boom)
    exp.record(sample_trace(), [], None, [])
    exp.record_firings([{"rule_id": "x"}], {})
    exp.record_packet({"input_tokens": 1})
    assert exp.status()["record_failed"] == 2
    exp.shutdown(2.0)


def test_a_failing_backend_is_counted_never_raised(caplog):
    class Broken(InMemorySpanExporter):
        def export(self, spans):
            raise ConnectionError("collector at http://u:pw@host down")

    spans = Broken()
    s = load_settings({"enabled": True}, {})
    exp = OtelExporter(s, span_exporter=spans, metric_reader=InMemoryMetricReader(),
                       log_exporter=InMemoryLogExporter(), key=KEY)
    with caplog.at_level("WARNING", logger="context_compiler.otel"):
        _record(exp)
    assert exp.status()["traces"]["failed"] >= 1 and exp.status()["traces"]["exported"] == 0  # every span of the request failed to leave
    assert "pw@" not in caplog.text
    exp.shutdown(2.0)


def test_record_and_record_firings_are_thread_safe():
    # TraceWriter (record) and the rule-action worker (record_firings) call at the same time.
    exp, spans, reader, logs = _exporter("warn")
    firing = {"rule_id": "builtin.session_usd", "mode": "enforce", "trigger": "after_response", "outcome": "done",
              "actions": [{"action": "warn"}], "action_outcomes": ["done"]}
    errors = []

    def requests():
        try:
            for _ in range(50):
                t = sample_trace(warn=True)
                exp.record(t, t.rows(), t.usage_row, list(SAMPLE_DECISIONS))
        except BaseException as e:  # pragma: no cover - the assertion reports it
            errors.append(e)

    def firings():
        try:
            for _ in range(50):
                exp.record_firings([firing], {"run_id": "r1"})
        except BaseException as e:  # pragma: no cover
            errors.append(e)

    threads = [threading.Thread(target=requests), threading.Thread(target=firings)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(30)
    assert not errors and exp.force_flush(5.0)
    assert len(spans.get_finished_spans()) == 50 and exp.status()["record_failed"] == 0
    (pt,) = [p for n, a, p in _points(reader) if n == "cc.guard.firings"]
    assert pt.value == 50
    exp.shutdown(2.0)


def test_metric_cardinality_caps_mcp_servers():  # Review Focus 5: cap decided in Rust (cc-telemetry)
    exp, _, reader, _ = _exporter("error")
    ds = [{"tool": f"mcp__srv{i}__x", "outcome": "approved"} for i in range(200)]
    _record(exp, decisions=ds)
    tools = {a["cc.tool"] for n, a, _ in _points(reader) if n == "cc.tool.decisions"}
    assert "mcp:other" in tools and len(tools) <= 17
    exp.shutdown(2.0)


_NO_SDK = """
import builtins, sys
real = builtins.__import__
def imp(name, *a, **k):
    if name.startswith("opentelemetry"):
        raise ImportError(name)
    return real(name, *a, **k)
builtins.__import__ = imp
import context_compiler, context_compiler.otel, context_compiler.otel_export, context_compiler.otel_exporter
from context_compiler.otel import OtelExporter
from context_compiler.otel_config import load_settings
e = OtelExporter(load_settings({"enabled": True}, {}), key=bytes(32))
assert not e.available and "not installed" in e.reason, e.reason
e.record(None, [], None, [])
assert not any(m.startswith("opentelemetry") for m in sys.modules)
"""


def test_importing_context_compiler_does_not_need_the_sdk():
    import os
    import subprocess
    import sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", _NO_SDK], cwd=root, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:]


def test_the_disable_switch_stops_both_export_paths(monkeypatch):
    assert start_exporter(load_settings({"enabled": False}, {})) == (None, "disabled")
    assert start_exporter(load_settings({"enabled": True}, {"OTEL_SDK_DISABLED": "true"})) == (None, "disabled")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    assert otel.legacy_packet_exporter("http://localhost:1") is None
    from context_compiler import ContextInterceptor
    from context_compiler.metrics.memory import InMemorySink
    monkeypatch.setenv("CC_OTEL_ENDPOINT", "http://localhost:1")
    cc = ContextInterceptor(metrics_sink=InMemorySink())
    try:
        assert cc._otel is None
    finally:
        cc.close()


def test_an_invalid_service_name_still_exports_a_service_name():
    exp, spans, _, _ = _exporter()
    exp.shutdown(2.0)
    s = load_settings({"enabled": True, "service_name": "My Service"}, {})
    exp = OtelExporter(s, span_exporter=InMemorySpanExporter(), metric_reader=InMemoryMetricReader(),
                       log_exporter=InMemoryLogExporter(), key=KEY)
    try:
        assert exp._resource.attributes["service.name"] == "context-compiler"
    finally:
        exp.shutdown(2.0)


def test_a_refusing_backend_counts_failures_on_every_signal_and_logs_no_credentials(caplog):
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(400)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("localhost", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    host, port = srv.server_address[:2]
    try:
        with caplog.at_level(logging.DEBUG):
            exp = OtelExporter(load_settings({"enabled": True, "endpoint": f"http://cc-user:pw-sekrit@{host}:{port}"},
                                             {}), key=KEY)
            assert exp.available
            t = sample_trace()
            exp.record(t, t.rows(), t.usage_row, SAMPLE_DECISIONS)
            assert exp.shutdown(5.0)
            st = exp.status()
    finally:
        srv.shutdown()
    assert st["traces"]["failed"] > 0 and st["logs"]["failed"] > 0 and st["metrics"]["failed"] > 0
    assert st["traces"]["exported"] == 0 and st["metrics"]["exported"] == 0
    assert "pw-sekrit" not in caplog.text and "cc-user" not in caplog.text
    assert "export failed" in caplog.text


def test_the_metric_wrapper_keeps_the_exporters_temporality():
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.sdk.metrics.export import MetricExporter
    exp, _, _, _ = _exporter()
    try:
        inner = OTLPMetricExporter(endpoint="http://localhost:1/v1/metrics")
        w = otel._counting_metrics(inner, exp)
        assert isinstance(w, MetricExporter)
        assert w._preferred_temporality == inner._preferred_temporality
        assert w._preferred_aggregation == inner._preferred_aggregation
    finally:
        exp.shutdown(2.0)
