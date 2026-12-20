"""Helpers the framework hooks share to report what they *observed* (auto-instrumentation phase 3, group C).

`StepScope`: an `embedded_exec.ExecScope` that does not hold the contextvar between awaits. A framework hook that wraps
an async generator (AutoGen's `on_messages_stream`, `run_stream`) must not leave `_ACTING` set while the generator is
suspended at a `yield` (the consumer would see it, and an abandoned generator is finalised in another context where the
token cannot be reset). The scope therefore starts and ends the execution (events) and `step()` sets the contextvar
only around each `await` into the framework.

`approval(...)`: one approval fact seen by a hook (`requested` / `rejected` / `approved` / `resumed`), `basis: observed`,
deduplicated per `(run, phase, request_id)` so a replay of the same request counts once, with the `resumed` event on the
exec id of its `requested` one. It never sets `decision_verified` and never grants or resumes anything.

Everything here is content-free (ids, enums, a developer-written label) and never raises into the application."""
from __future__ import annotations

import contextlib
import dataclasses
from typing import Any, Optional

from context_compiler import embedded as emb
from context_compiler import embedded_exec as xe


def label_for(value: Any) -> Optional[str]:
    """`value` when the core would take it as a label, else None (a developer-written name, never user data)."""
    return value if isinstance(value, str) and xe.label_ok(value) else None


def id_for(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and emb.ok_id(value) else None


def reset(var: Any, token: Any) -> None:
    try:
        var.reset(token)
    except ValueError:  # another context (a generator finalised elsewhere): not ours to restore
        pass


class StepScope(xe.ExecScope):
    """One execution whose contextvar is set per `step()`, not between awaits (see the module docstring)."""

    async def begin(self, acting: Any) -> None:
        """Emit `started`; `acting` is the caller's acting snapshot (its `exec` is the parent)."""
        token = emb._ACTING.set(acting)
        try:
            started = self._enter()
        finally:
            reset(emb._ACTING, token)
        await xe.emit_async(self._rt, self._emit_acting, started)

    @property
    def acting(self) -> Any:
        """The acting scope inside this execution: its run, the person, this execution as the current one."""
        return dataclasses.replace(self._emit_acting, exec=self.exec_id)

    async def end(self, exc: Optional[BaseException] = None) -> None:
        """Emit the terminal event (once). `exc`: how it ended (None = succeeded)."""
        if self._ended:
            return
        self._ended = True
        await xe.emit_async(self._rt, self._emit_acting, self._leave(exc), hop=not isinstance(exc, xe._CANCELLED))

    @contextlib.contextmanager
    def step(self):
        token = emb._ACTING.set(self.acting)
        try:
            yield self
        finally:
            reset(emb._ACTING, token)


def new_step_scope(rt: Any, type: str, label: Any = None, links: Optional[list] = None) -> StepScope:
    """A `StepScope` with a validated label (an invalid one is dropped, never an error) and links."""
    fields = xe.common_fields(rt, label=label_for(label), links=[x for x in (links or []) if id_for(x)] or None)
    return StepScope(rt, type, fields, None)


def approval(rt: Any, acting: Any, phase: str, request_id: Any, *, parent: Optional[str] = None) -> Optional[str]:
    """Report an approval fact the framework showed (never decided here). Returns the approval's exec id, or None when
    this `(run, phase, request_id)` was already reported (a replay) or nothing could be recorded. Never raises."""
    try:
        request_id = id_for(request_id)
        if phase not in ("requested", "rejected", "approved", "resumed") or not acting.run:
            return None
        key = xe.dedup_key(acting.run, "approval:" + phase, None, None, request_id)
        if key is not None and xe.seen_get(rt, key) is not None:
            return None
        eid = None
        if phase != "requested":
            asked = xe.dedup_key(acting.run, "approval:requested", None, None, request_id)
            eid = xe.seen_get(rt, asked) if asked is not None else None
        eid = eid or xe.new_exec_id()
        if key is not None:
            xe.seen_put(rt, key, eid)
        fields = {"exec_id": eid, "type": "approval", "phase": phase, "basis": "observed",
                  "parent_exec_id": parent if parent is not None else acting.exec, "request_id": request_id}
        xe.emit(rt, acting, {k: v for k, v in fields.items() if v is not None})
        return eid
    except Exception:  # noqa: BLE001 - telemetry never changes the application
        try:
            with rt._lock:
                rt._counts["records_dropped"] += 1
        except Exception:  # noqa: BLE001
            pass
        return None


def observed_event(rt: Any, type: str, phase: str, *, exec_id: Optional[str] = None, parent: Optional[str] = None,
                   label: Any = None, op_id: Any = None, attempt: Any = None, links: Optional[list] = None,
                   retry_layer: Any = None, retry_reason: Any = None, backoff_ms: Any = None, error: Any = None,
                   duration_ms: Any = None, request_id: Optional[str] = None, policy_request_id: Optional[str] = None,
                   tool: Optional[str] = None, label_from_data: bool = False) -> Optional[str]:
    """`Runtime.exec_event` for a fact a framework HOOK saw: the same record, but `basis: observed`. The public
    `exec_event` labels its records `explicit` (a developer's own lifecycle call); a hook reporting through it made its
    automatic nodes look hand-written. Same dedup, same validation, never raises into the application."""
    if type not in xe.TYPES or phase not in xe.PHASES:
        raise ValueError("unknown type or phase")
    fields = xe.common_fields(rt, label=label, label_from_data=label_from_data, parent=parent, op_id=op_id,
                              attempt=attempt, links=links, retry_layer=retry_layer, retry_reason=retry_reason,
                              backoff_ms=backoff_ms)
    acting = emb._ACTING.get()
    xe._id("request_id", request_id)
    xe._id("policy_request_id", policy_request_id)
    xe._id("tool", tool)
    eid = xe._id("exec_id", exec_id)
    key = xe.dedup_key(acting.run, type, fields.get("op_id"), fields.get("attempt"), request_id)
    if key is not None and eid is None:
        prior = xe.seen_get(rt, key)
        if prior is not None:
            return prior
    eid = eid or xe.new_exec_id()
    if key is not None:
        xe.seen_put(rt, key, eid)
    if acting.exec != eid:
        fields.setdefault("parent_exec_id", acting.exec)
    xe.emit(rt, acting, {"exec_id": eid, "type": type, "phase": phase, "basis": "observed",
                         "error_class": xe.error_class(error) if error is not None else None,
                         "duration_ms": xe._count("duration_ms", duration_ms), "request_id": request_id,
                         "policy_request_id": policy_request_id, "tool": tool, **fields})
    return eid
