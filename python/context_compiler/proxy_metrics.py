"""The proxy's service-health metrics in the Prometheus text format (operations audit finding 8).

Where the numbers live: the proxy's counters are Python objects in the proxy process (`ingress.Admission`,
`scale.InFlight`, the telemetry writer's queue, the handler's own status), so they are counted and rendered here with
the standard library; no Rust crate aggregates them. Nothing in this module sees request or reply content.

Label rule: every label value comes from a fixed list declared with the metric (route family, status class, component,
queue). A value outside its list is counted as `other`, so a metric can never grow a series per user, agent, model,
path or error text.

    GET /__cc_metrics   text/plain; version=0.0.4 (loopback only, or `Authorization: Bearer $CC_PROXY_METRICS_TOKEN`)
"""
from __future__ import annotations

import math
import threading
import time
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
TOKEN_ENV = "CC_PROXY_METRICS_TOKEN"
TOKEN_MIN = 16  # a shorter token is refused at start (never accepted)

FAMILIES = ("anthropic", "openai", "gemini", "mcp", "a2a", "internal", "other")
OUTCOMES = ("2xx", "3xx", "4xx", "5xx", "no_response")
COMPONENTS = ("compression", "moderation", "secret_guard", "stream_guard", "other")
#: seconds: upstream time to response headers (a model call: tens of ms to minutes)
UPSTREAM_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600)
#: seconds: one request's compression pass, and its wait for the process-wide compression lock
COMPRESSION_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)


def _num(v) -> str:
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    f = float(v)
    if math.isnan(f):
        return "NaN"
    if math.isinf(f):
        return "+Inf" if f > 0 else "-Inf"
    return repr(f) if f != int(f) or abs(f) >= 1e15 else str(int(f))


def _esc(v) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _labels(pairs: Sequence[Tuple[str, str]]) -> str:
    return "{" + ",".join(f'{k}="{_esc(v)}"' for k, v in pairs) + "}" if pairs else ""


class _Metric:
    kind = "untyped"

    def __init__(self, name: str, help_text: str, labels: Optional[Dict[str, Sequence[str]]] = None):
        self.name, self.help = name, help_text
        self.labels = {k: tuple(v) for k, v in (labels or {}).items()}  # label name -> its allowed values
        self._names = tuple(self.labels)
        self._lock = threading.Lock()

    def _key(self, given: dict) -> tuple:
        """The label values in declared order; a value outside its list is `other` (bounded cardinality)."""
        out = []
        for name in self._names:
            v = str(given.get(name, "other"))
            out.append(v if v in self.labels[name] else "other")
        return tuple(out)

    def _header(self) -> List[str]:
        return [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} {self.kind}"]


class Counter(_Metric):
    kind = "counter"

    def __init__(self, name, help_text, labels=None):
        super().__init__(name, help_text, labels)
        self._v: Dict[tuple, float] = {}
        if not self._names:
            self._v[()] = 0

    def inc(self, amount=1, **labels) -> None:
        if not amount or amount < 0:
            return
        key = self._key(labels)
        with self._lock:
            self._v[key] = self._v.get(key, 0) + amount

    def value(self, **labels):
        with self._lock:
            return self._v.get(self._key(labels), 0)

    def lines(self) -> List[str]:
        with self._lock:
            items = sorted(self._v.items())
        return self._header() + [f"{self.name}{_labels(list(zip(self._names, k)))} {_num(v)}" for k, v in items]


class Histogram(_Metric):
    kind = "histogram"

    def __init__(self, name, help_text, buckets: Iterable[float], labels=None):
        super().__init__(name, help_text, labels)
        self.buckets = tuple(sorted(float(b) for b in buckets))
        self._v: Dict[tuple, list] = {}
        if not self._names:
            self._v[()] = self._new()

    def _new(self) -> list:
        return [[0] * (len(self.buckets) + 1), 0.0, 0]  # per-bucket counts (last: +Inf), sum, count

    def observe(self, value, **labels) -> None:
        try:
            v = float(value)
        except (TypeError, ValueError):
            return
        if v != v or v < 0:
            return
        key = self._key(labels)
        i = len(self.buckets)
        for n, b in enumerate(self.buckets):
            if v <= b:
                i = n
                break
        with self._lock:
            row = self._v.get(key)
            if row is None:
                row = self._v[key] = self._new()
            row[0][i] += 1
            row[1] += v
            row[2] += 1

    def count(self, **labels) -> int:
        with self._lock:
            row = self._v.get(self._key(labels))
            return row[2] if row else 0

    def lines(self) -> List[str]:
        with self._lock:
            items = sorted((k, (list(r[0]), r[1], r[2])) for k, r in self._v.items())
        out = self._header()
        for key, (counts, total, n) in items:
            base = list(zip(self._names, key))
            cum = 0
            for b, c in zip(self.buckets, counts):
                cum += c
                out.append(f"{self.name}_bucket{_labels(base + [('le', _num(b))])} {cum}")
            out.append(f"{self.name}_bucket{_labels(base + [('le', '+Inf')])} {n}")
            out.append(f"{self.name}_sum{_labels(base)} {_num(total)}")
            out.append(f"{self.name}_count{_labels(base)} {n}")
        return out


class Sample:
    """A value read at scrape time from state the proxy already keeps (a gauge, or a counter kept elsewhere)."""

    def __init__(self, name: str, kind: str, help_text: str, read: Callable[[], object]):
        self.name, self.kind, self.help, self.read = name, kind, help_text, read

    def lines(self) -> List[str]:
        """`read()` returns a number, or `{(("label", "value"), ...): number}`. A reader that raises, or returns
        None, leaves the metric out of this scrape (the scrape itself never fails)."""
        try:
            got = self.read()
        except Exception:  # noqa: BLE001 - a broken reader must not take the endpoint down
            return []
        if got is None:
            return []
        out = [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} {self.kind}"]
        if isinstance(got, dict):
            for key, v in sorted(got.items()):
                if v is not None:
                    out.append(f"{self.name}{_labels(list(key))} {_num(v)}")
        else:
            out.append(f"{self.name} {_num(got)}")
        return out


def status_class(status) -> str:
    """`2xx` .. `5xx` from an HTTP status; `no_response` when none was sent (the client went away first)."""
    try:
        s = int(status or 0)
    except (TypeError, ValueError):
        s = 0
    return f"{s // 100}xx" if 200 <= s < 600 else "no_response"


class ProxyMetrics:
    """The proxy's metric set. The handler calls the `inc` / `observe` methods on the request path (a dict update
    under a lock each); `add_sample` registers values read at scrape time; `render()` is the exposition."""

    def __init__(self):
        self.started = time.time()
        self.requests = Counter(
            "cc_proxy_requests_total", "Requests answered, by route family and status class.",
            {"family": FAMILIES, "outcome": OUTCOMES})
        self.upstream_latency = Histogram(
            "cc_proxy_upstream_latency_seconds",
            "Seconds from sending a request upstream to its response headers, by route family.",
            UPSTREAM_BUCKETS, {"family": FAMILIES})
        self.upstream_errors = Counter(
            "cc_proxy_upstream_errors_total",
            "Upstream calls that ended without response headers (unreachable, timeout, protocol error), by route family.",
            {"family": FAMILIES})
        self.compression = Histogram(
            "cc_proxy_compression_duration_seconds",
            "Seconds one request's compression pass took (excluding the wait for the compression lock).",
            COMPRESSION_BUCKETS)
        self.lock_wait = Histogram(
            "cc_proxy_compression_lock_wait_seconds",
            "Seconds one request waited for the process-wide compression lock.", COMPRESSION_BUCKETS)
        self.bytes_before = Counter(
            "cc_proxy_compression_bytes_before_total", "Request body bytes received by the compression pass.")
        self.bytes_after = Counter(
            "cc_proxy_compression_bytes_after_total", "Request body bytes the compression pass forwarded.")
        self.tokens_saved = Counter(
            "cc_proxy_compression_tokens_saved_total",
            "Tokens saved by compression, estimated at 4 bytes per token from the bytes removed.")
        self.fail_open = Counter(
            "cc_proxy_fail_open_total",
            "Failures after which the request went on without the failed step, by component.",
            {"component": COMPONENTS})
        self.fail_closed = Counter(
            "cc_proxy_fail_closed_total",
            "Failures after which the request was refused rather than sent on unchecked, by component.",
            {"component": COMPONENTS})
        self.streams_told = Counter(
            "cc_proxy_streams_ended_on_shutdown_total",
            "Streamed replies ended with an error event because the proxy was shutting down.")
        self._metrics: list = [self.requests, self.upstream_latency, self.upstream_errors, self.compression,
                               self.lock_wait, self.bytes_before, self.bytes_after, self.tokens_saved,
                               self.fail_open, self.fail_closed, self.streams_told]
        self._samples: List[Sample] = [
            Sample("cc_proxy_start_time_seconds", "gauge", "Unix time this proxy process started.",
                   lambda: round(self.started, 3))]

    def add_sample(self, name: str, kind: str, help_text: str, read: Callable[[], object]) -> None:
        self._samples.append(Sample(name, kind, help_text, read))

    def note_compression(self, seconds, lock_wait_s, bytes_before, bytes_after) -> None:
        """One request's compression pass: its duration, its wait for the lock and the bytes in and out."""
        self.compression.observe(seconds)
        self.lock_wait.observe(lock_wait_s)
        try:
            before, after = int(bytes_before), int(bytes_after)
        except (TypeError, ValueError):
            return
        self.bytes_before.inc(before)
        self.bytes_after.inc(after)
        self.tokens_saved.inc(max(0, before - after) // 4)

    def render(self) -> bytes:
        lines: List[str] = []
        for m in self._metrics:
            lines.extend(m.lines())
        for s in self._samples:
            lines.extend(s.lines())
        return ("\n".join(lines) + "\n").encode("utf-8")


def token_from_env(env) -> Tuple[Optional[str], Optional[str]]:
    """(token, problem): CC_PROXY_METRICS_TOKEN, or None when unset. A token shorter than TOKEN_MIN characters is not
    used (problem `too_short`): the endpoint then stays loopback-only."""
    raw = (env.get(TOKEN_ENV) or "").strip()
    if not raw:
        return None, None
    if len(raw) < TOKEN_MIN:
        return None, "too_short"
    return raw, None


def bearer_ok(header_value: Optional[str], token: Optional[str]) -> bool:
    """`Authorization: Bearer <token>` equals the configured token (constant-time). False without a token."""
    if not token or not header_value:
        return False
    scheme, _, given = header_value.strip().partition(" ")
    if scheme.lower() != "bearer":
        return False
    import hmac
    return hmac.compare_digest(given.strip().encode("utf-8"), token.encode("utf-8"))
