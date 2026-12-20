"""OpenTelemetry export (spec Phase C): one OtelExporter per process, fed by TraceWriter after the Postgres write.

Spec: docs/superpowers/specs/2026-10-13-otel-export-design.md. The records come from telemetry_records (built and
filtered in Rust by ExportGuard), so the SDK only ever sees catalogued, kind-checked values; this module only maps
them onto SDK calls. It adds, drops and renames nothing.

Threads: record() runs on the TraceWriter thread and record_firings() on the rule-action worker, possibly at once.
Both are thread-safe (the SDK's providers are; our counters take a lock) and never wait on I/O: spans and logs go to
counted bounded export queues drained by their own threads, metrics are aggregated in memory and read
by the periodic reader's thread. An SDK or backend error is counted and logged by type name and never reaches the
caller. Without the `otel` extra `available` is False and every call is a no-op; importing this module never imports
the SDK. Replaces otel_export.py / otel_exporter.py, whose class names live on here as deprecated aliases (one release).
"""
from __future__ import annotations

import copy
import importlib
import logging
import os
import queue
import threading
import time
import warnings
from typing import Any, Optional

from context_compiler.otel_config import (OtelSettings, endpoint_origin, load_settings, sdk_available,
                                          signal_endpoint)
from context_compiler.telemetry_catalog import catalog
from context_compiler.telemetry_guard import ExportGuard, load_or_create_key
from context_compiler.telemetry_records import build_records, firing_records
from context_compiler.telemetry_rules import ProfileSync, installation_floor

#: The workspace of a request the proxy could not attribute (single-user local mode).
DEFAULT_WORKSPACE = "ws_default"

logger = logging.getLogger("context_compiler.otel")

EXPORT_TIMEOUT_S = 5
METRIC_INTERVAL_MS = 30_000
SHUTDOWN_TIMEOUT_S = 2.0
_EXPORTERS = {"traces": ("trace_exporter", "OTLPSpanExporter"), "metrics": ("metric_exporter", "OTLPMetricExporter"),
              "logs": ("_log_exporter", "OTLPLogExporter")}
_SEVERITY_NUMBER = {"ERROR": 17, "WARN": 13, "INFO": 9, "DEBUG": 5}


def _version() -> str:
    try:
        from context_compiler import __version__
        return str(__version__)
    except Exception:
        return "0"


def _quiet_sdk_exporter_logs() -> None:
    """The OTLP exporters log retries and failures with the exception text, which can carry the endpoint (user info
    included). Only CRITICAL from them reaches the local log: failures are counted and logged here by signal and type
    name (_Counting, _CountingMetrics)."""
    lg = logging.getLogger("opentelemetry.exporter")
    if lg.level < logging.CRITICAL:
        lg.setLevel(logging.CRITICAL)


def _otlp_exporter(signal: str, s: OtelSettings, env: Any):
    module, cls = _EXPORTERS[signal]
    _quiet_sdk_exporter_logs()
    proto = "grpc" if s.protocol == "grpc" else "http"
    mod = importlib.import_module(f"opentelemetry.exporter.otlp.proto.{proto}.{module}")
    return getattr(mod, cls)(endpoint=signal_endpoint(s, signal, env), headers=dict(s.headers) or None,
                             timeout=EXPORT_TIMEOUT_S)


def _failure(signal: str) -> Any:
    """The SDK's FAILURE export result for spans or logs (the log result enum was renamed in SDK 1.39)."""
    if signal == "traces":
        from opentelemetry.sdk.trace.export import SpanExportResult
        return SpanExportResult.FAILURE
    from opentelemetry.sdk._logs import export as log_export
    return (getattr(log_export, "LogRecordExportResult", None) or log_export.LogExportResult).FAILURE


class _Counting:
    """Wraps a span/log exporter (run on the SDK's batch thread) to count exported and failed records for status().
    A raising exporter is counted and logged by type name only (its message can hold an endpoint or a header) and is
    reported to the SDK as FAILURE instead of raising. Duck-typed for the SDK."""

    def __init__(self, inner: Any, owner: "OtelExporter", signal: str):
        self._inner, self._owner, self._signal = inner, owner, signal
        self._failed = _failure(signal)

    def export(self, batch):
        n = len(batch)
        try:
            result = self._inner.export(batch)
        except Exception as e:
            self._owner._count(self._signal, "failed", n)
            self._owner._warn_once(f"{self._signal} export failed (non-fatal): {type(e).__name__}")
            return self._failed
        ok = getattr(result, "name", "") == "SUCCESS"
        self._owner._count(self._signal, "exported" if ok else "failed", n)
        if not ok:
            self._owner._warn_once(f"{self._signal} export failed (non-fatal): backend refused or unreachable")
        return result

    def shutdown(self):
        return self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30_000):
        f = getattr(self._inner, "force_flush", None)
        return f(timeout_millis) if f else True


class _QueuedExporter:
    """Own the bounded queue so overflow is counted before any SDK export occurs."""

    def __init__(self, inner, owner, signal, capacity=2048, batch_size=512):
        self.inner, self.owner, self.signal = inner, owner, signal
        self.queue = queue.Queue(maxsize=max(1, capacity))
        self.batch_size = max(1, batch_size)
        self.condition = threading.Condition()
        self.pending, self.closed = 0, False
        self.success = type(_failure(signal)).SUCCESS
        self.worker = threading.Thread(target=self._run, name="cc-otel-" + signal, daemon=True)
        self.worker.start()

    def export(self, batch):
        with self.condition:
            for record in batch:
                try:
                    if self.closed:
                        raise queue.Full
                    self.queue.put_nowait(record)
                    self.pending += 1
                except queue.Full:
                    self.owner._count(self.signal, "dropped")
        return self.success

    def _run(self):
        while True:
            with self.condition:
                if self.closed and not self.pending:
                    break
            try:
                batch = [self.queue.get(timeout=0.1)]
            except queue.Empty:
                continue
            while len(batch) < self.batch_size:
                try:
                    batch.append(self.queue.get_nowait())
                except queue.Empty:
                    break
            try:
                self.inner.export(batch)
            finally:
                with self.condition:
                    self.pending -= len(batch)
                    self.condition.notify_all()
        self.inner.shutdown()

    def force_flush(self, timeout_millis=30_000):
        deadline = time.monotonic() + timeout_millis / 1000
        with self.condition:
            while self.pending:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self.condition.wait(left)
        return True

    def shutdown(self):
        with self.condition:
            self.closed = True
        # OtelExporter.shutdown owns the caller's deadline in a daemon thread.
        # Do not report shutdown complete while this worker still owns records.
        self.worker.join()


def _points_in(metrics_data: Any) -> int:
    try:
        return sum(len(m.data.data_points) for rm in metrics_data.resource_metrics for sm in rm.scope_metrics
                   for m in sm.metrics)
    except Exception:
        return 0


_counting_metrics_cls: Any = None


def _counting_metrics(inner: Any, owner: "OtelExporter") -> Any:
    """Wraps the OTLP metric exporter (run on the periodic reader's thread) to count exported and failed data points,
    like _Counting. A real MetricExporter subclass carrying the inner exporter's preferred temporality and aggregation,
    which the reader reads off its exporter."""
    global _counting_metrics_cls
    if _counting_metrics_cls is None:
        from opentelemetry.sdk.metrics.export import MetricExporter, MetricExportResult

        class _CountingMetrics(MetricExporter):
            def __init__(self, inner: Any, owner: "OtelExporter"):
                super().__init__(preferred_temporality=getattr(inner, "_preferred_temporality", None),
                                 preferred_aggregation=getattr(inner, "_preferred_aggregation", None))
                self._inner, self._owner = inner, owner

            def export(self, metrics_data, timeout_millis: float = 10_000, **kwargs):
                n = _points_in(metrics_data)
                try:
                    result = self._inner.export(metrics_data, timeout_millis=timeout_millis, **kwargs)
                except Exception as e:
                    self._owner._count("metrics", "failed", n)
                    self._owner._warn_once(f"metrics export failed (non-fatal): {type(e).__name__}")
                    return MetricExportResult.FAILURE
                ok = getattr(result, "name", "") == "SUCCESS"
                self._owner._count("metrics", "exported" if ok else "failed", n)
                if not ok:
                    self._owner._warn_once("metrics export failed (non-fatal): backend refused or unreachable")
                return result

            def force_flush(self, timeout_millis: float = 10_000) -> bool:
                return self._inner.force_flush(timeout_millis)

            def shutdown(self, timeout_millis: float = 30_000, **kwargs) -> None:
                self._inner.shutdown(timeout_millis=timeout_millis, **kwargs)

        _counting_metrics_cls = _CountingMetrics
    return _counting_metrics_cls(inner, owner)


def _log_record_factory(resource: Any):
    """lg -> a record for Logger.emit. SDKs before 1.39 take opentelemetry.sdk._logs.LogRecord carrying the resource;
    later ones (that class is gone) take the API LogRecord and the logger attaches its provider's resource."""
    from opentelemetry._logs import SeverityNumber
    try:
        from opentelemetry.sdk._logs import LogRecord as SdkLogRecord
    except ImportError:
        SdkLogRecord = None
    if SdkLogRecord is not None:
        def make(lg: dict):
            return SdkLogRecord(timestamp=lg["ts_ns"], observed_timestamp=lg["ts_ns"], severity_text=lg["severity"],
                                severity_number=SeverityNumber(_SEVERITY_NUMBER[lg["severity"]]), body=lg["event"],
                                attributes=lg["attrs"], resource=resource)
        return make
    from opentelemetry._logs import LogRecord as ApiLogRecord

    def make_api(lg: dict):
        return ApiLogRecord(timestamp=lg["ts_ns"], observed_timestamp=lg["ts_ns"], severity_text=lg["severity"],
                            severity_number=SeverityNumber(_SEVERITY_NUMBER[lg["severity"]]), body=lg["event"],
                            attributes=lg["attrs"])
    return make_api


def _valid_span(s: Any) -> bool:
    """A span record worth sending: a dict with a name and a start time (never an empty or unanchored span)."""
    return (isinstance(s, dict) and bool(s.get("name")) and isinstance(s.get("start_ns"), int)
            and s["start_ns"] > 0 and isinstance(s.get("end_ns"), int))


class OtelExporter:
    """Maps telemetry records onto the OpenTelemetry SDK (traces, metrics, logs). See the module docstring."""

    def __init__(self, settings: OtelSettings, *, span_exporter: Any = None, metric_reader: Any = None,
                 log_exporter: Any = None, key: Optional[bytes] = None, key_path: Any = None, env: Any = None,
                 profile_source: Any = None, workspace: str = DEFAULT_WORKSPACE, profile_interval_s: float = 15.0):
        self.settings = settings
        self.workspace = workspace or DEFAULT_WORKSPACE
        self.available, self.reason = sdk_available()
        if key is None and self.available:
            key = load_or_create_key(key_path)
        self.guard = ExportGuard(settings.level, key)
        # The workspaces' telemetry schema profiles (telemetry_rules): read now and on a short interval, under the
        # installation's real floor. No source (no database) = no profile = today's behaviour.
        self._profiles = ProfileSync(self.guard, profile_source,
                                     installation_floor(settings.level, settings.enabled, env), profile_interval_s)
        self._profiles.refresh(force=True)
        self._lock = threading.Lock()
        # metrics: recorded = data points handed to the SDK; exported / failed = data points the periodic reader sent
        self._counts = {"traces": {"exported": 0, "failed": 0, "dropped": 0},
                        "metrics": {"recorded": 0, "exported": 0, "failed": 0},
                        "logs": {"exported": 0, "failed": 0, "dropped": 0}, "record_failed": 0}
        self._warned: set = set()
        self._tracer = self._logger = self._resource = self._make_log = None
        self._instruments: dict = {}
        self._providers: list = []
        self._queues: list = []
        if not self.available:
            return
        try:
            self._setup(span_exporter, metric_reader, log_exporter, os.environ if env is None else env)
        except Exception as e:
            self.available, self.reason, self._tracer = False, f"setup failed ({type(e).__name__})", None
            logger.warning("OpenTelemetry export not started (non-fatal): %s", type(e).__name__)

    def _setup(self, span_exporter: Any, metric_reader: Any, log_exporter: Any, env: Any) -> None:
        from opentelemetry.sdk._logs import LoggerProvider
        from opentelemetry.sdk._logs.export import SimpleLogRecordProcessor
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        s = self.settings
        # No atexit hooks (shutdown_on_exit=False): shutdown() owns stopping, bounded, so exit never waits on a
        # backend that does not answer. Built directly (no detectors, no OTEL_RESOURCE_ATTRIBUTES): only catalogued
        # resource fields, never host.name.
        self._resource = Resource(self.guard.filter_for("resource", {
            "service.name": s.service_name, "service.version": _version(),
            "deployment.environment": s.environment or None}, self.workspace, None, None, int(time.time() * 1000)))
        tp = TracerProvider(resource=self._resource, shutdown_on_exit=False)
        span_queue = _QueuedExporter(_Counting(span_exporter or _otlp_exporter("traces", s, env), self, "traces"), self, "traces")
        self._queues.append(span_queue)
        tp.add_span_processor(SimpleSpanProcessor(span_queue))
        reader = metric_reader or PeriodicExportingMetricReader(
            _counting_metrics(_otlp_exporter("metrics", s, env), self), export_interval_millis=METRIC_INTERVAL_MS)
        mp = MeterProvider(resource=self._resource, metric_readers=[reader], shutdown_on_exit=False)
        lp = LoggerProvider(resource=self._resource, shutdown_on_exit=False)
        log_queue = _QueuedExporter(_Counting(log_exporter or _otlp_exporter("logs", s, env), self, "logs"), self, "logs")
        self._queues.append(log_queue)
        lp.add_log_record_processor(SimpleLogRecordProcessor(log_queue))
        meter = mp.get_meter("context_compiler", _version())
        for m in catalog()["metrics"]:
            make = meter.create_counter if m["instrument"] == "counter" else meter.create_histogram
            self._instruments[m["name"]] = (m["instrument"], make(m["name"], unit=m["unit"],
                                                                  description=m["description"]))
        self._make_log = _log_record_factory(self._resource)
        self._logger = lp.get_logger("context_compiler", _version())
        self._providers = [tp, mp, lp]
        self._tracer = tp.get_tracer("context_compiler", _version())  # last: a set tracer means ready

    def _count(self, signal: str, key: str, n: int = 1) -> None:
        with self._lock:
            self._counts[signal][key] += n

    def _count_failed(self) -> None:
        with self._lock:
            self._counts["record_failed"] += 1

    def _warn_once(self, message: str) -> None:
        with self._lock:
            first = message not in self._warned
            self._warned.add(message)
        (logger.warning if first else logger.debug)(message)

    def _add(self, points: list) -> None:
        n = 0
        for p in points:
            kind, inst = self._instruments.get(p.get("name"), (None, None))
            if inst is None:
                continue
            if kind == "counter":
                if p["value"] < 0:
                    continue
                inst.add(p["value"], attributes=p["attrs"])
            else:
                inst.record(p["value"], attributes=p["attrs"])
            n += 1
        if n:
            self._count("metrics", "recorded", n)

    def _span(self, tracer: Any, s: dict, parent_ctx: Any) -> None:
        from opentelemetry import trace as otel_trace
        from opentelemetry.trace import SpanKind, Status, StatusCode
        kind = SpanKind.CLIENT if s.get("kind") == "client" else SpanKind.INTERNAL
        span = tracer.start_span(s["name"], context=parent_ctx, kind=kind, attributes=s.get("attrs") or None,
                                 start_time=s["start_ns"])
        try:
            for name, ts, attrs in s.get("events") or ():
                span.add_event(name, attributes=attrs, timestamp=ts)
            if s.get("error"):
                span.set_status(Status(StatusCode.ERROR))
            ctx = otel_trace.set_span_in_context(span)
            for child in s.get("children") or ():
                if _valid_span(child):
                    self._span(tracer, child, ctx)
        finally:
            span.end(end_time=max(s["end_ns"], s["start_ns"]))

    def _emit(self, recs: Any) -> None:
        tracer, otel_logger, make_log = self._tracer, self._logger, self._make_log
        if tracer is None or not isinstance(recs, dict):
            return
        for s in recs.get("spans") or ():
            if _valid_span(s):
                self._span(tracer, s, None)
        metrics = recs.get("metrics") or ()
        if metrics:
            self._add(list(metrics))
        for lg in recs.get("logs") or ():
            otel_logger.emit(make_log(lg))

    def record(self, trace: Any, rows: Any, usage_row: Any, decisions: Any) -> None:
        """One finished request (TraceWriter thread). rows may be [] (tracing off: a request kept for its tool
        decisions). Never raises, a binding panic included: a failure is counted and its type logged."""
        if self._tracer is None:
            return
        try:
            self._profiles.refresh()
            self._emit(build_records(trace, rows, usage_row, decisions, self.guard, self.workspace))
        except BaseException as e:  # a PanicException too: the writer thread lives on
            self._count_failed()
            logger.warning("telemetry not exported (non-fatal): %s", type(e).__name__)

    def record_firings(self, firings: Any, ctx: Any = None) -> None:
        """One batch of guard firings (the RuleActionRunner's worker thread). Never raises."""
        if self._tracer is None or not firings:
            return
        try:
            self._profiles.refresh()
            c = ctx if isinstance(ctx, dict) else {}
            # The proxy's firing ctx names the run's identity as workspace_id / principal_id (ids only); there is no
            # client label in it (the proxy keeps none per request thread), so per-client rules do not reach firings.
            self._emit(firing_records(firings, {**c, "workspace": c.get("workspace") or c.get("workspace_id") or self.workspace,
                                                "principal": c.get("principal") or c.get("principal_id")}, self.guard))
        except BaseException as e:
            self._count_failed()
            logger.warning("guard firings not exported (non-fatal): %s", type(e).__name__)

    def record_packet(self, packet: Any) -> None:
        """The interceptor's legacy per-packet path (client `sdk`): metrics only, aggregated by the SDK. The packet's
        facts go through the same Rust records builder as a proxied request."""
        if self._tracer is None or not isinstance(packet, dict):
            return
        try:
            saved = int(packet.get("input_tokens") or 0) - int(packet.get("output_tokens") or 0)
            steps = [{"component": "secret_guard", "action": "blocked"}] if packet.get("blocked") is True else []
            self._profiles.refresh()
            recs = self.guard.build_request({"client": "sdk", "provider": "generic", "tokens_saved": max(saved, 0),
                                             "steps": steps}, self.workspace, None, int(time.time() * 1000))
            self._add([m for m in recs["metrics"] if m["name"] != "cc.requests"])
        except BaseException as e:
            self._count_failed()
            logger.debug("packet not exported: %s", type(e).__name__)

    def status(self) -> dict:
        """Availability, level and counts per signal. Never headers or endpoint credentials."""
        with self._lock:
            counts = copy.deepcopy(self._counts)
        return {"enabled": bool(self.settings.enabled), "available": self.available, "reason": self.reason,
                "level": self.guard.level, "pseudonyms": self.guard.pseudonyms_enabled,
                "dropped_fields": self.guard.dropped_total, **self._profiles.status(), **counts}

    def force_flush(self, timeout_s: float = SHUTDOWN_TIMEOUT_S) -> bool:
        ok = True
        deadline = time.monotonic() + timeout_s
        for q in self._queues:
            ok = q.force_flush(max(0, deadline - time.monotonic()) * 1000) and ok
        for p in list(self._providers):
            try:
                ok = bool(p.force_flush(int(timeout_s * 1000))) and ok
            except Exception:
                ok = False
        return ok

    def shutdown(self, timeout_s: float = SHUTDOWN_TIMEOUT_S) -> bool:
        """Flush and stop, capped at timeout_s even when the backend never answers. True when it finished in time.
        Idempotent; record() is a no-op afterwards."""
        with self._lock:
            providers, self._providers, self._tracer = self._providers, [], None
        if not providers:
            return True

        def run():
            for p in providers:
                try:
                    p.force_flush(int(timeout_s * 1000))
                except Exception:
                    pass
            for p in providers:
                try:
                    p.shutdown()
                except Exception:
                    pass

        t = threading.Thread(target=run, name="cc-otel-shutdown", daemon=True)
        t.start()
        t.join(timeout_s)
        return not t.is_alive()



def start_exporter(settings: OtelSettings, **kw: Any) -> tuple:
    """(OtelExporter, "") when export is on and available, else (None, reason): "disabled" when settings.enabled is
    False (otel.enabled false, or OTEL_SDK_DISABLED=true), and then nothing is built."""
    if not settings.enabled:
        return None, "disabled"
    exp = OtelExporter(settings, **kw)
    if not exp.available:
        logger.warning("OpenTelemetry export is enabled but not available: %s", exp.reason)
        return None, exp.reason
    logger.info("OpenTelemetry export on: %s (%s), level %s", endpoint_origin(settings.endpoint), settings.protocol,
                settings.level)
    return exp, ""


def _packet_settings(endpoint: str, protocol: str, service_name: str = "context-compiler") -> OtelSettings:
    ep = (endpoint or "").strip()
    if ep and "://" not in ep:
        ep = "http://" + ep
    cfg: dict = {"enabled": True, "service_name": service_name}
    if ep:
        cfg["endpoint"] = ep
    if protocol:
        cfg["protocol"] = "grpc" if protocol == "grpc" else "http/protobuf"
    return load_settings(cfg, os.environ)  # OTEL_SDK_DISABLED=true turns it off


class _PacketExporter:
    """The interceptor's legacy per-packet export, as metrics through OtelExporter's batch pipeline."""

    def __init__(self, endpoint: str = "", protocol: str = "", service_name: str = "context-compiler"):
        self._exp = OtelExporter(_packet_settings(endpoint, protocol, service_name))

    def export_packet(self, packet_data: dict) -> None:
        self._exp.record_packet(packet_data)

    def export_span(self, span_data: dict) -> None:
        """Old API: run spans are not exported here (the proxy exports one span per request)."""

    def shutdown(self) -> None:
        self._exp.shutdown()


def legacy_packet_exporter(endpoint: str, protocol: str = "") -> Optional[_PacketExporter]:
    """The interceptor's CC_OTEL_ENDPOINT export, or None when unavailable or disabled (OTEL_SDK_DISABLED=true)."""
    if not _packet_settings(endpoint, protocol).enabled:
        return None
    exp = _PacketExporter(endpoint, protocol)
    return exp if exp._exp.available else None


class CCOpenTelemetryExporter(_PacketExporter):
    """Deprecated alias (one release) of the old per-packet exporter, now over the batch pipeline."""

    def __init__(self, endpoint: str = "", service_name: str = "context-compiler", export_type: str = "auto",
                 console: bool = False):
        warnings.warn("CCOpenTelemetryExporter is deprecated: use context_compiler.otel.OtelExporter",
                      DeprecationWarning, stacklevel=2)
        super().__init__(endpoint, "grpc" if export_type == "grpc" else "", service_name)


class OtelSink:
    """Deprecated alias (one release): TelemetryPackets -> metrics through OtelExporter. On with CC_OTEL_ENABLED=true."""

    def __init__(self, endpoint: Optional[str] = None, protocol: Optional[str] = None,
                 service_name: Optional[str] = None):
        warnings.warn("OtelSink is deprecated: use context_compiler.otel.OtelExporter", DeprecationWarning,
                      stacklevel=2)
        self._enabled = os.environ.get("CC_OTEL_ENABLED", "false").lower() == "true"
        self._exp: Optional[_PacketExporter] = None
        if self._enabled:
            self._exp = _PacketExporter(endpoint or os.environ.get("CC_OTEL_ENDPOINT", ""),
                                        protocol or os.environ.get("CC_OTEL_PROTOCOL", ""),
                                        service_name or os.environ.get("CC_OTEL_SERVICE_NAME", "") or "context-compiler")

    def emit(self, packet: Any) -> None:
        if self._exp is not None:
            self._exp.export_packet({"input_tokens": getattr(packet, "input_tokens", 0),
                                     "output_tokens": getattr(packet, "output_tokens", 0),
                                     "blocked": getattr(packet, "blocked", False)})

    def flush(self) -> None:
        if self._exp is not None:
            self._exp._exp.force_flush()

    def close(self) -> None:
        if self._exp is not None:
            self._exp.shutdown()
