"""Span SDK: `@trace_step` records a non-LLM step of your own code (a retrieval, a parser, a tool wrapper) as an OTLP/HTTP
JSON span and sends it to the AgentQila trace route, where it shows in the execution trace as an `app` step (or
`llm_ext` for an external model call). Standard library only; never raises into your code.

    from context_compiler import trace_step

    @trace_step()                      # the step is named after the function
    def load_order(order_id): ...

    @trace_step("rank", kind="llm_ext")
    async def rank(items): ...

Nested calls link: the inner span's parent is the outer one (a context variable carries the stack across `await`).
Argument values are never recorded unless `capture_args=True`, and the server drops them again unless the workspace
stores content. An exception is recorded by its type name only and re-raised.
"""
from __future__ import annotations

import atexit
import contextvars
import functools
import inspect
import json
import os
import secrets
import threading
import time
import urllib.request
from typing import Any, Callable, Optional

DEFAULT_ENDPOINT = "http://127.0.0.1:8741/api/otlp/v1/steps"
#: The fixed set of step kinds: `app` (your own code) and `llm_ext` (a model call made outside AgentQila).
KINDS = ("app", "llm_ext")
MAX_BATCH = 512          # spans per request: the route's cap
AUTO_FLUSH_AT = 64       # buffered spans that start a background flush
MAX_BUFFER = 4096        # spans kept while the route is unreachable; the oldest are dropped past this
MAX_ARG_CHARS = 200

_lock = threading.Lock()
_buffer: list = []
_config: dict = {"endpoint": DEFAULT_ENDPOINT, "token": None}
_flushing = threading.Lock()
#: (trace_id, span_id) of the innermost open span in this context, or None.
_current: contextvars.ContextVar = contextvars.ContextVar("aq_trace_step", default=None)


def configure(endpoint: str = DEFAULT_ENDPOINT, token: Optional[str] = None) -> None:
    """Where spans go and the application token to send. Without `token`, `AQ_TOKEN` / `CC_TOKEN` is read at send time."""
    with _lock:
        _config["endpoint"] = endpoint
        _config["token"] = token


def _token() -> Optional[str]:
    return _config["token"] or os.environ.get("AQ_TOKEN") or os.environ.get("CC_TOKEN")


def _send(body: bytes, timeout: float) -> bool:
    """POSTs one OTLP JSON body; True when the route accepted it. Never raises."""
    try:
        headers = {"Content-Type": "application/json"}
        tok = _token()
        if tok:
            headers["Authorization"] = "Bearer " + tok
        req = urllib.request.Request(_config["endpoint"], data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=max(0.1, timeout)) as resp:  # noqa: S310 - the configured endpoint
            return 200 <= resp.status < 300
    except Exception:  # noqa: BLE001 - tracing never costs the caller
        return False


def _attr(key: str, value: Any) -> Optional[dict]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    if isinstance(value, str):
        return {"key": key, "value": {"stringValue": value[:MAX_ARG_CHARS]}}
    return None


def _document(spans: list) -> bytes:
    return json.dumps({"resourceSpans": [{
        "resource": {"attributes": [_attr("service.name", os.environ.get("OTEL_SERVICE_NAME") or "python-app")]},
        "scopeSpans": [{"scope": {"name": "context_compiler.tracing"}, "spans": spans}]}]}).encode()


def _record(span: dict) -> None:
    with _lock:
        _buffer.append(span)
        if len(_buffer) > MAX_BUFFER:
            del _buffer[: len(_buffer) - MAX_BUFFER]
        start_flush = len(_buffer) >= AUTO_FLUSH_AT
    if start_flush and not _flushing.locked():
        threading.Thread(target=flush, name="aq-trace-flush", daemon=True).start()


def flush(timeout: float = 2.0) -> int:
    """Sends the buffered spans (batches of at most 512) and returns how many the route accepted. Spans of a failed
    batch are put back (up to the buffer cap). Never raises."""
    if not _flushing.acquire(timeout=max(0.0, timeout)):
        return 0
    try:
        deadline = time.monotonic() + timeout
        sent = 0
        while True:
            with _lock:
                batch, _buffer[:] = _buffer[:MAX_BATCH], _buffer[MAX_BATCH:]
            if not batch:
                return sent
            if time.monotonic() < deadline and _send(_document(batch), deadline - time.monotonic()):
                sent += len(batch)
                continue
            with _lock:
                _buffer[:0] = batch
                del _buffer[: max(0, len(_buffer) - MAX_BUFFER)]
            return sent
    finally:
        _flushing.release()


atexit.register(lambda: flush(1.0))


def _begin(name: str, kind: str):
    parent = _current.get()
    trace_id = parent[0] if parent else secrets.token_hex(16)
    span_id = secrets.token_hex(8)
    token = _current.set((trace_id, span_id))
    return {"trace_id": trace_id, "span_id": span_id, "parent": parent[1] if parent else None, "name": name,
            "kind": kind, "start": time.time_ns()}, token


def _finish(state: dict, token: Any, attrs: list, exc: Optional[BaseException]) -> None:
    _current.reset(token)
    span: dict = {"traceId": state["trace_id"], "spanId": state["span_id"], "name": state["name"],
                  "startTimeUnixNano": str(state["start"]), "endTimeUnixNano": str(time.time_ns()),
                  "attributes": attrs}
    if state["parent"]:
        span["parentSpanId"] = state["parent"]
    if state["kind"] == "llm_ext":
        span["attributes"].append(_attr("gen_ai.operation.name", "external"))
    if exc is not None:
        span["status"] = {"code": 2}
        span["events"] = [{"name": "exception", "timeUnixNano": span["endTimeUnixNano"],
                           "attributes": [_attr("exception.type", type(exc).__name__)]}]
    _record(span)


def _arg_attrs(fn: Callable, args: tuple, kwargs: dict) -> list:
    out = []
    try:
        bound = inspect.signature(fn).bind_partial(*args, **kwargs)
        for k, v in bound.arguments.items():
            a = _attr("app.arg." + k, v if isinstance(v, (bool, int, float, str)) else repr(v))
            if a:
                out.append(a)
    except Exception:  # noqa: BLE001
        pass
    return out


def trace_step(name: Optional[str] = None, *, kind: str = "app", capture_args: bool = False):
    """Decorator: records each call of a sync or async function as one span. `kind` is `app` or `llm_ext`."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")

    def wrap(fn: Callable) -> Callable:
        label = name or getattr(fn, "__qualname__", None) or getattr(fn, "__name__", "step")

        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def awrapper(*args, **kwargs):
                state, token = _begin(label, kind)
                attrs = _arg_attrs(fn, args, kwargs) if capture_args else []
                try:
                    out = await fn(*args, **kwargs)
                except BaseException as e:
                    _finish(state, token, attrs, e)
                    raise
                _finish(state, token, attrs, None)
                return out
            return awrapper

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            state, token = _begin(label, kind)
            attrs = _arg_attrs(fn, args, kwargs) if capture_args else []
            try:
                out = fn(*args, **kwargs)
            except BaseException as e:
                _finish(state, token, attrs, e)
                raise
            _finish(state, token, attrs, None)
            return out
        return wrapper

    return wrap
