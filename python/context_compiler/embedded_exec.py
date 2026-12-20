"""Execution lifecycle for the embedded runtime (auto-instrumentation phase 2; spec H1-H4, T1-T3, A3, F1, C3).

What a host or a framework hook uses to say "this agent / team / tool / model call started and ended this way":

  - `Runtime.exec_scope(type, label)`: a sync and async context manager. Inside it `_ACTING.exec` is the current
    execution (a contextvar, so it follows `await`, tasks and `contextvars.copy_context()` into executors). `started` is
    emitted on entry, `succeeded` / `failed` / `timed_out` / `cancelled` on exit. An exception is never success.
  - `Runtime.exec_event(...)`: one explicit lifecycle fact (approvals, custom boundaries).
  - `Runtime.tool_call(...).attempt`: the tool attempt handle (denied never starts; allowed-then-throws is `failed`).
  - model calls made inside a scope emit a `model_call` event naming the call's `request_id` (the usage row), which is how
    usage and cost attach to an execution (the `usage` / `tool_decision` records themselves carry no exec id).

Records are `exec` dicts queued through the runtime's telemetry queue and validated by the server's Rust ingest. They are
content-free: ids, enums, counts, times and a short developer-written label. There is no field for arguments, results,
prompts or error text, and `error_class` is mapped from the exception *type name* through an allow-list; the message is
never read. Telemetry never changes the application: every emission is wrapped, a failure is counted
(`records_dropped`) and the verdict, the return value and the application's exception are unchanged.

Authorization: nothing here grants an approval or resumes work. `decision_verified` is never set (a decision seen by
telemetry is unverified)."""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import dataclasses
import functools
import logging
import os
import threading
import time
import uuid
from collections import OrderedDict
from typing import Any, Optional

from context_compiler import embedded as emb

logger = logging.getLogger(__name__)

TYPES = ("workflow", "team", "agent", "model_call", "tool", "approval", "custom")
PHASES = ("started", "running", "waiting", "succeeded", "failed", "cancelled", "timed_out", "incomplete", "denied",
          "requested", "approved", "rejected", "resumed", "expired")
RETRY_LAYERS = ("sdk", "tool", "workflow")
PRIVACY_PROFILES = ("default", "content_off", "pseudonymised")
#: Deprecated profile names and what they mean now. `anonymous` was wrong: these runs are pseudonymised, not anonymous.
PRIVACY_ALIASES = {"anonymous": "pseudonymised"}
_warned_aliases: set = set()


def privacy_profile(profile: Any) -> str:
    """The canonical privacy profile for `profile`; a deprecated alias warns once per process. Else `ValueError`."""
    if isinstance(profile, str) and profile in PRIVACY_ALIASES:
        new = PRIVACY_ALIASES[profile]
        if profile not in _warned_aliases:
            _warned_aliases.add(profile)
            import warnings
            warnings.warn(f"set_exec_privacy({profile!r}) is deprecated; use {new!r} (pseudonymised data is not anonymous)",
                          DeprecationWarning, stacklevel=3)
        return new
    if profile not in PRIVACY_PROFILES:
        raise ValueError(f"profile must be one of {PRIVACY_PROFILES}")
    return profile
#: `loop_cap`: the agent was ended by its own loop cap (framework max turns / iterations / steps, or the application's own
#: step cap) instead of finishing. It is the explicit outcome of a looping agent; a framework that stops quietly at the
#: cap raises nothing, so its adapter reports it (`LoopCapReached`), and one that raises at the cap is named below.
ERROR_CLASSES = ("timeout", "cancelled", "permission", "not_found", "rate_limited", "validation", "connection",
                 "unavailable", "refused", "loop_cap", "other")


class LoopCapReached(RuntimeError):
    """An agent loop stopped at its cap. Raise it from an application's own step cap, or pass it to `ExecScope` / a
    step scope's `end` from an adapter that saw a framework stop quietly: the execution ends `failed` / `loop_cap`."""
SEEN_MAX = 4096

_ID_LOCK = threading.Lock()
_ID_STATE = {"pid": None, "nonce": "", "event": 0, "exec": 0}


def _next_id(counter: str) -> str:
    """`<12 hex per-process nonce><8 hex counter>`: 20 characters. The nonce is random per process (and re-drawn after a
    fork), so ids stay unique across processes and restarts; within a process the counter is strictly increasing, so ids
    sort in emission order. The constant nonce and the small counter compress to almost nothing in an uploaded batch,
    where a random 32-hex id costs about 16 incompressible bytes."""
    with _ID_LOCK:
        pid = os.getpid()
        if _ID_STATE["pid"] != pid:
            _ID_STATE.update(pid=pid, nonce=uuid.uuid4().hex[:12], event=0, exec=0)
        _ID_STATE[counter] += 1
        return "%s%08x" % (_ID_STATE["nonce"], _ID_STATE[counter])


def new_event_id() -> str:
    """A 20-hex event id that sorts in emission order within this process. The execution reducer orders events by
    `(ts, event_id)`; with random ids two events in the same millisecond (an approval's decision and its resumption)
    came back in an arbitrary order. Ids stay unique and idempotent across processes (see `_next_id`)."""
    return _next_id("event")


def new_exec_id() -> str:
    """A fresh execution id (20 hex, see `_next_id`). Hooks that mint their own ids may keep any `ok_id`; this one is
    the compact default."""
    return _next_id("exec")

# exception type name -> class; the whole MRO is searched, most specific first, so a subclass of a known type maps too
_NAMES = {
    "Refused": "refused",
    # the cap exceptions frameworks raise: LangGraph recursion limit, ADK `max_llm_calls`, OpenAI Agents `max_turns`
    "LoopCapReached": "loop_cap", "GraphRecursionError": "loop_cap", "LlmCallsLimitExceededError": "loop_cap",
    "MaxTurnsExceeded": "loop_cap",
    "CancelledError": "cancelled",
    "TimeoutError": "timeout", "ReadTimeout": "timeout", "ConnectTimeout": "timeout", "Timeout": "timeout",
    "TimeoutException": "timeout", "APITimeoutError": "timeout", "DeadlineExceeded": "timeout",
    "PermissionError": "permission", "AuthenticationError": "permission", "PermissionDeniedError": "permission",
    "Unauthorized": "permission", "Forbidden": "permission",
    "FileNotFoundError": "not_found", "NotFoundError": "not_found", "NotFound": "not_found",
    "RateLimitError": "rate_limited", "TooManyRequests": "rate_limited",
    "ValueError": "validation", "TypeError": "validation", "ValidationError": "validation",
    "BadRequestError": "validation", "UnprocessableEntityError": "validation",
    "ConnectionError": "connection", "ConnectError": "connection", "APIConnectionError": "connection",
    "ServiceUnavailable": "unavailable", "InternalServerError": "unavailable", "ServiceUnavailableError": "unavailable",
}


def error_class(error: Any) -> str:
    """The allow-listed class of an exception (by type name only; the message is never read) or of a string the caller
    gives (kept only when it is on the list). Anything else: `other`."""
    if isinstance(error, str):
        return error if error in ERROR_CLASSES else "other"
    t = error if isinstance(error, type) else type(error)
    for klass in getattr(t, "__mro__", ()):
        found = _NAMES.get(klass.__name__)
        if found is not None:
            return found
    return "other"


def label_ok(value: Any) -> bool:
    """A label as the core takes it (`ingest::is_label`): 1..128 bytes, no control characters, no edge or doubled
    whitespace."""
    if not isinstance(value, str) or not 1 <= len(value.encode("utf-8")) <= 128:
        return False
    if value != value.strip():
        return False
    prev = False
    for c in value:
        if not c.isprintable() and not c.isspace():
            return False
        if ord(c) < 32 or c in "\x7f":
            return False
        ws = c.isspace()
        if ws and prev:
            return False
        prev = ws
    return True


_CANCELLED = (asyncio.CancelledError, concurrent.futures.CancelledError, KeyboardInterrupt, SystemExit, GeneratorExit)


def classify_exit(exc: Optional[BaseException]) -> tuple:
    """`(phase, error_class or None)` for how a block ended. An exception is never `succeeded`."""
    if exc is None:
        return "succeeded", None
    if isinstance(exc, _CANCELLED):
        return "cancelled", "cancelled" if isinstance(exc, (asyncio.CancelledError,
                                                             concurrent.futures.CancelledError)) else None
    if isinstance(exc, TimeoutError) or error_class(exc) == "timeout":
        return "timed_out", "timeout"
    return "failed", error_class(exc)


# ---- emission (never raises) ----

def _clean(fields: dict) -> dict:
    return {k: v for k, v in fields.items() if v is not None}


def _live_held(rt: Any, acting: Any) -> Any:
    with rt._lock:
        held = rt._held.get(rt._key(acting))
    return held if held is not None and rt._clock() < held.expires else None


def emit(rt: Any, acting: Any, fields: dict, *, fetch: bool = True) -> bool:
    """Queue one `exec` record under `acting`'s run. False (and counted when it was a failure) when it could not be
    queued; never raises. Without a run in scope nothing is recorded (an event needs its root run)."""
    try:
        if not acting.run:
            return False
        rt._check_fork()
        if rt._closed:
            with rt._lock:  # after close() nothing can be sent: counted, not silent
                rt._counts["records_dropped"] += 1
            return False
        if fetch:
            rt._ensure_thread()
            held = rt._bundle(acting)
        else:
            held = _live_held(rt, acting)
        if held is None:
            raise LookupError("no bundle held")
        rec = {"kind": "exec", "v": 1, "event_id": new_event_id(), "run_id": acting.run,
               "ts": int(rt._wall() * 1000), **_clean(fields)}
        rt._finished(held, (acting.user_token, held.workspace), [rec], None, None)
        return True
    except Exception:  # noqa: BLE001 - telemetry never changes the application
        try:
            with rt._lock:
                rt._counts["records_dropped"] += 1
        except Exception:  # noqa: BLE001
            pass
        return False


async def emit_async(rt: Any, acting: Any, fields: dict, *, hop: bool = True) -> bool:
    """`emit` for async callers: inline when a bundle is held, else in a worker thread (context carried) when `hop`,
    else dropped (a cancelled task must not await)."""
    if _live_held(rt, acting) is not None or not hop:
        return emit(rt, acting, fields, fetch=False)
    try:
        import anyio
        ctx = contextvars.copy_context()
        return await anyio.to_thread.run_sync(functools.partial(ctx.run, emit, rt, acting, fields))
    except Exception:  # noqa: BLE001
        return False


# ---- dedup of one physical call seen by two hooks (T3) ----

def seen_get(rt: Any, key: tuple) -> Any:
    with rt._lock:
        v = rt._exec_seen.get(key)
        if v is not None:
            rt._exec_seen.move_to_end(key)
        return v


def seen_put(rt: Any, key: tuple, value: Any) -> None:
    with rt._lock:
        rt._exec_seen[key] = value
        rt._exec_seen.move_to_end(key)
        while len(rt._exec_seen) > SEEN_MAX:
            rt._exec_seen.popitem(last=False)


def dedup_key(run: Optional[str], type: str, op_id: Optional[str], attempt: Optional[int],
              ident: Optional[str]) -> Optional[tuple]:
    """`(run, type, op_id, attempt, request_id)`: only when the caller names the call (`op_id` or an id)."""
    if op_id is None and ident is None:
        return None
    return (run, type, op_id, attempt, ident)


# ---- argument checks ----

def _id(name: str, value: Any, optional: bool = True) -> Optional[str]:
    if value is None and optional:
        return None
    if not emb.ok_id(value):
        raise ValueError(f"{name} must be an id: 1 to 128 characters of [A-Za-z0-9_.:-]")
    return value


def _count(name: str, value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def clean_label(rt: Any, label: Any, from_data: bool) -> Optional[str]:
    """The label to record: a developer-written short text. `from_data`: derived from user data, so dropped unless the
    runtime's privacy profile is `default` (C3). A malformed label is a `ValueError`."""
    if label is None:
        return None
    if not label_ok(label):
        raise ValueError("label must be short printable text (1 to 128 bytes, no control or doubled whitespace)")
    if from_data and getattr(rt, "exec_privacy", "default") != "default":
        return None
    return label


def common_fields(rt: Any, *, label: Any = None, label_from_data: bool = False, parent: Any = None, op_id: Any = None,
                  attempt: Any = None, links: Any = None, retry_layer: Any = None, retry_reason: Any = None,
                  backoff_ms: Any = None) -> dict:
    if retry_layer is not None and retry_layer not in RETRY_LAYERS:
        raise ValueError(f"retry_layer must be one of {RETRY_LAYERS}")
    if links is not None:
        links = [_id("links[]", x, optional=False) for x in links]
        links = list(dict.fromkeys(links))
        if len(links) > 16:
            raise ValueError("at most 16 links")
    return _clean({
        "label": clean_label(rt, label, label_from_data), "parent_exec_id": _id("parent", parent),
        "op_id": _id("op_id", op_id), "attempt": _count("attempt", attempt), "links": links or None,
        "retry_layer": retry_layer, "retry_reason": clean_label(rt, retry_reason, False),
        "backoff_ms": _count("backoff_ms", backoff_ms)})


# ---- the scope ----

class ExecScope:
    """One execution. A context manager (sync and async); `exec_id` and `run` are known once entered."""

    def __init__(self, rt: Any, type: str, fields: dict, exec_id: Optional[str]):
        self._rt, self._type, self._fields = rt, type, fields
        self.exec_id = exec_id or new_exec_id()
        self.run: Optional[str] = None
        self._reset = None
        self._emit_acting = None
        self._t0 = 0.0
        self._ended = False
        self._outcome: Optional[BaseException] = None

    def outcome(self, exc: BaseException) -> None:
        """How this execution ended although nothing was raised through it (a framework that stops quietly at its loop
        cap: `LoopCapReached`). The first one named stands; an exception that does leave the block wins over it."""
        if self._outcome is None:
            self._outcome = exc

    def _enter(self) -> dict:
        cur = emb._ACTING.get()
        self.run = cur.run or ("run_" + uuid.uuid4().hex)
        self._emit_acting = dataclasses.replace(cur, run=self.run)
        fields = dict(self._fields)
        fields.setdefault("parent_exec_id", cur.exec)
        if fields.get("parent_exec_id") == self.exec_id:
            fields.pop("parent_exec_id")
        self._fields = fields
        self._t0 = self._rt._clock()
        return {"exec_id": self.exec_id, "type": self._type, "phase": "started", **fields}

    def _set(self) -> None:
        self._reset = emb._ACTING.set(dataclasses.replace(self._emit_acting, exec=self.exec_id))

    def _leave(self, exc: Optional[BaseException]) -> dict:
        if self._reset is not None:
            try:
                emb._ACTING.reset(self._reset)
            except ValueError:  # reset in another context (a generator finalised elsewhere): the var is not ours to set
                pass
            self._reset = None
        phase, ec = classify_exit(exc if exc is not None else self._outcome)
        ms = max(0, int((self._rt._clock() - self._t0) * 1000))
        return {"exec_id": self.exec_id, "type": self._type, "phase": phase, "error_class": ec, "duration_ms": ms,
                **self._fields}

    def __enter__(self) -> "ExecScope":
        started = self._enter()
        emit(self._rt, self._emit_acting, started)
        self._set()
        return self

    def __exit__(self, et, ev, tb) -> bool:
        if not self._ended:
            self._ended = True
            emit(self._rt, self._emit_acting, self._leave(ev), fetch=not isinstance(ev, _CANCELLED))
        return False

    async def __aenter__(self) -> "ExecScope":
        started = self._enter()
        await emit_async(self._rt, self._emit_acting, started)
        self._set()
        return self

    async def __aexit__(self, et, ev, tb) -> bool:
        if not self._ended:
            self._ended = True
            await emit_async(self._rt, self._emit_acting, self._leave(ev), hop=not isinstance(ev, _CANCELLED))
        return False


# ---- tool attempts ----

class ToolAttempt:
    """One tool attempt after the policy verdict. `allowed` False (denied): nothing ran, every method is a no-op and no
    `started` event exists. Allowed: report the outcome once; the first terminal call wins. Usable as a context manager:
    an exception ends it `failed` (or `cancelled` / `timed_out` by type); leaving normally ends it `succeeded`.
    Unreported attempts stay `incomplete` in the tree, never success."""

    def __init__(self, rt: Any, acting: Any, exec_id: str, base: dict, allowed: bool):
        self._rt, self._acting, self.exec_id, self._base, self.allowed = rt, acting, exec_id, base, allowed
        self._t0 = rt._clock()
        self._done: Optional[str] = None

    @property
    def phase(self) -> Optional[str]:
        return self._done

    def _finish(self, phase: str, ec: Optional[str] = None) -> bool:
        if not self.allowed:
            return False
        with self._rt._lock:
            if self._done is not None:
                return False
            self._done = phase
        ms = max(0, int((self._rt._clock() - self._t0) * 1000))
        emit(self._rt, self._acting, {**self._base, "phase": phase, "error_class": ec, "duration_ms": ms},
             fetch=phase != "cancelled")
        return True

    def succeeded(self) -> bool:
        return self._finish("succeeded")

    def failed(self, error: Any = None) -> bool:
        """`error`: the exception (its type name is mapped) or an allow-listed class string; else `other`."""
        return self._finish("failed", error_class(error) if error is not None else "other")

    def cancelled(self) -> bool:
        return self._finish("cancelled", "cancelled")

    def timed_out(self) -> bool:
        return self._finish("timed_out", "timeout")

    def __enter__(self) -> "ToolAttempt":
        return self

    def __exit__(self, et, ev, tb) -> bool:
        if self._done is None and self.allowed:
            phase, ec = classify_exit(ev)
            self._finish(phase, ec)
        return False


def tool_attempt(rt: Any, acting: Any, *, allowed: bool, policy_request_id: str, tool: Optional[str], op_id: Any,
                 attempt: Any, call_id: Any, retry_layer: Any, retry_reason: Any, backoff_ms: Any, label: Any,
                 label_from_data: bool = False) -> ToolAttempt:
    """The attempt for a tool verdict, emitting `started` (allowed) or `denied` (never started). The same physical call
    named twice (same run, `op_id`, `attempt`, `call_id`) returns the first handle and emits nothing."""
    f = common_fields(rt, label=label, label_from_data=label_from_data, op_id=op_id, attempt=attempt,
                      retry_layer=retry_layer, retry_reason=retry_reason, backoff_ms=backoff_ms)
    call_id = _id("call_id", call_id)
    run = acting.run
    key = dedup_key(run, "tool", f.get("op_id"), f.get("attempt"), call_id) if run else None
    if key is not None:
        prior = seen_get(rt, key)
        if prior is not None and prior.allowed == allowed:
            return prior
    exec_id = new_exec_id()
    base = {"exec_id": exec_id, "type": "tool", "parent_exec_id": acting.exec, "policy_request_id": policy_request_id,
            "tool": tool if emb.ok_id(tool) else None, **f}
    h = ToolAttempt(rt, acting, exec_id, _clean(base), allowed)
    emit(rt, acting, {**h._base, "phase": "started" if allowed else "denied"})
    if key is not None:
        seen_put(rt, key, h)
    return h


# ---- model calls ----

def model_call(rt: Any, held: Any, group: tuple, ctx: tuple, request_id: str, outcome: str, partial: bool) -> None:
    """The `model_call` event of a governed call made inside a scope: names the usage row (`request_id`) and the owning
    execution. Never raises."""
    try:
        run, parent = ctx
        key = dedup_key(run, "model_call", None, None, request_id)
        if seen_get(rt, key) is not None:
            return
        exec_id = new_exec_id()
        seen_put(rt, key, exec_id)
        phase = "incomplete" if partial else ("succeeded" if outcome == "forwarded" else "failed")
        rec = {"kind": "exec", "v": 1, "event_id": new_event_id(), "run_id": run, "ts": int(rt._wall() * 1000),
               "exec_id": exec_id, "type": "model_call", "phase": phase, "parent_exec_id": parent,
               "request_id": request_id, "basis": "observed"}
        rt._finished(held, group, [rec], None, None)
    except Exception:  # noqa: BLE001
        try:
            with rt._lock:
                rt._counts["records_dropped"] += 1
        except Exception:  # noqa: BLE001
            pass


def new_seen() -> "OrderedDict":
    return OrderedDict()
