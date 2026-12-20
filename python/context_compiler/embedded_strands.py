"""Governed Strands Agents (Python) on the embedded runtime (C3 R5, FM22; plan 2026-10-24 Task 12).

    from context_compiler.embedded import Runtime
    from context_compiler.embedded_strands import govern_agent, govern_multi_agent
    from strands import Agent
    from strands.models.anthropic import AnthropicModel

    rt = Runtime.from_env()                                  # None in local mode: every helper hands its object back
    agent = govern_agent(rt, Agent(model=AnthropicModel(model_id="claude-haiku-4-5", max_tokens=1024), tools=[...]),
                         user_token=tok, project=None, conversation=None)
    result = agent("hello")                                  # or await agent.invoke_async(...) / agent.stream_async(...)

What each piece does (it decides nothing; verdicts come from the Rust core):

- `govern_agent(rt, agent, *, user_token, project, conversation, on_tool_refused="cancel", mcp_servers=None)`: refuses
  every model class but `AnthropicModel` and `OpenAIModel` (exact types: `BedrockModel`, the default, `LiteLLMModel`,
  `OllamaModel`, ... are `unsupported_client`, naming the governed alternatives); wraps the model's client in place with
  `rt.wrap` (`require_acting` when a person is bound), replaces `agent.model` (and `agent.aux_model` when it is a
  separate model) with a `GovernedModel` that delegates every attribute, and adds `CCHooks` (FM7, FM9, FM22). Agents
  reachable as tools (`Agent.as_tool`) and a summarizing conversation manager's own agent are governed with it, once.
  Idempotent; refused graphs are never half-governed.
- `GovernedModel`: `stream`, `structured_output` and `count_tokens` enter the binding (person, project, run,
  conversation) INSIDE the generator / coroutine, because `Agent.__call__` runs the loop in another thread that did not
  copy the caller's context (FM11), and check that the client about to be used is governed by this runtime (FM3).
- `CCHooks`: `BeforeInvocationEvent` mints the run id (one per invocation; a graph / swarm / sub-agent invocation shares
  its caller's run) and rejects an agent whose model was swapped for an ungoverned one; `BeforeToolCallEvent`
  (registered last) asks the core whether the tool may run now and answers a refusal in Strands' own mechanism:
  `cancel_tool = REFUSAL_TEXT`, so the model gets an error tool result and the run continues (`on_tool_refused="raise"`
  raises `Refused` out of the invocation instead). A tool that cannot be checked never runs (FM8). Direct calls
  (`agent.tool.<name>(...)`) go through the same event and are checked.
- `govern_multi_agent(rt, graph_or_swarm, ...)`: `govern_agent` on every node agent (nested multi-agents too), all in one
  run per graph / swarm invocation.

Local mode (`rt is None`): the object comes back unchanged."""
from __future__ import annotations

import contextlib
import dataclasses
import inspect
import threading
import uuid
from typing import Any, Mapping, Optional

from context_compiler import embedded as emb
from context_compiler import embedded_exec as xe
from context_compiler import embedded_frameworks as fw
from context_compiler.embedded import Refused

FRAMEWORK = "strands"  # the framework name in the conversation digest (FM10)
INTEGRATION = "strands"  # the SUPPORTED / REQUIRES integration name

_ALTERNATIVES = "strands.models.anthropic.AnthropicModel or strands.models.openai.OpenAIModel"
_HOOK_LAST = 1000.0  # after every other tool hook (interventions, user hooks): they may change the tool or the call
_HOOK_FIRST = -1000.0


def _event_fields(cls: Any) -> set:
    return {f.name for f in dataclasses.fields(cls)}


def _before_tool_cancels() -> bool:
    from strands.hooks import BeforeToolCallEvent
    return "cancel_tool" in _event_fields(BeforeToolCallEvent)


def _hook_order() -> bool:
    from strands.hooks import HookRegistry
    return "order" in inspect.signature(HookRegistry.add_callback).parameters


def _openai_internals() -> bool:
    from strands.models.openai import OpenAIModel
    return all(hasattr(OpenAIModel, n) for n in ("_get_client", "_resolve_client_args", "stream")) \
        and "client" in inspect.signature(OpenAIModel.__init__).parameters


def _anthropic_stream() -> bool:
    from strands.models.anthropic import AnthropicModel
    return hasattr(AnthropicModel, "stream") and "client_args" in inspect.signature(AnthropicModel.__init__).parameters


#: FM27 (step 0): what the integration relies on. The model clients themselves (`AnthropicModel.client`,
#: `OpenAIModel._custom_client`) are instance attributes: they are asserted per model at attach.
REQUIRES = [
    "strands:Agent", "strands.models.anthropic:AnthropicModel", "strands.models.openai:OpenAIModel",
    "strands.hooks:HookProvider", "strands.hooks:HookRegistry", "strands.hooks:BeforeInvocationEvent",
    "strands.hooks:AfterInvocationEvent", "strands.hooks:BeforeToolCallEvent", "strands.hooks:HookOrder",
    "strands.hooks:BeforeMultiAgentInvocationEvent", "strands.hooks:AfterMultiAgentInvocationEvent",
    "strands.types.exceptions:ModelThrottledException",
    ("BeforeToolCallEvent.cancel_tool", _before_tool_cancels),
    ("HookRegistry.add_callback(order=)", _hook_order),
    ("OpenAIModel._get_client / _resolve_client_args / client=", _openai_internals),
    ("AnthropicModel.stream / client_args=", _anthropic_stream),
]

_CLASSES: dict = {}


# ---- the per-agent control record ----

class _Group:
    """The agents of one governed object (an agent with its sub-agents, a graph or a swarm with its nodes) share one run
    per invocation (FM9): `depth` counts the invocations in flight, `multi` that a multi-agent invocation owns the run."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.run: Optional[str] = None
        self.depth = 0
        self.multi = 0
        self.execs: set = set()      # exec ids opened under this group: a parent is only taken from these
        self.multi_nodes: list = []  # the open multi-agent / node executions of the group, innermost last
        self.node_execs: dict = {}   # (id(orchestrator), node id) -> exec id of that node's latest run (for links)

    def enter(self, owner_multi: bool = False) -> str:
        with self.lock:
            if owner_multi:
                self.multi += 1
            else:
                self.depth += 1
            if self.run is None:
                self.run = fw.new_run_id()
            return self.run

    def leave(self, owner_multi: bool = False) -> None:
        with self.lock:
            if owner_multi:
                self.multi = max(0, self.multi - 1)
            else:
                self.depth = max(0, self.depth - 1)
            if self.depth == 0 and self.multi == 0:
                self.run = None


def _context_binding(ctx: Any) -> Optional[Mapping]:
    got = ctx.get("cc") if isinstance(ctx, Mapping) else None
    if got is not None and not isinstance(got, Mapping):
        raise TypeError("invocation_state['cc'] must be a mapping (user_token, project, conversation, thread)")
    return got


class _Ctl:
    """What one governed agent needs at its model calls and its tool checks: the runtime, the binding (static, with the
    per-invocation `invocation_state["cc"]` laid over it for the invocation in flight) and the shared run."""

    def __init__(self, rt: Any, base: fw.Binding, group: _Group, on_tool_refused: str, mcp_servers: Mapping):
        self.rt, self.base, self.group = rt, base, group
        self.on_tool_refused = on_tool_refused
        self.mcp_servers = dict(mcp_servers)
        self.current: Optional[fw.Binding] = None
        self.models: list = []  # the GovernedModels this control record made (agent.model, agent.aux_model)
        self.stack: list = []      # the agent's open invocation nodes (innermost last); `node` is the innermost's exec id
        self.node: Optional[str] = None
        self.attempts: dict = {}   # toolUseId -> (ToolAttempt, exec current before the call)
        self.tool_done: dict = {}  # toolUseId -> calls that ended (the next one is a hook-requested retry)
        self.pending: dict = {}    # interrupt id -> (Interrupt, parent exec id): returned to the caller, not yet answered
        self.error: Optional[BaseException] = None  # the error the governed model last raised (no later call succeeded)
        self.structured_ok = False                  # a structured_output model call completed (its invocation has no result)

    @property
    def binding(self) -> fw.Binding:
        return self.current or self.base

    @property
    def person(self) -> bool:
        """A person is bound (statically or by this invocation): model and tool calls then require one in scope (FM12)."""
        return self.binding.user_token is not None

    def begin(self, invocation_state: Any) -> None:
        self.current = self.base.resolve(invocation_state)
        if self.person:
            for m in self.models:
                m._require_person()
        self.group.enter()

    def end(self) -> None:
        self.group.leave()
        if self.group.depth == 0:
            self.current = None

    @contextlib.asynccontextmanager
    async def scope(self):
        """`rt.acting_as` for the invocation in flight, for async code (a cold bundle fetch runs in a worker thread),
        with the agent's own execution as the current one (the agent loop may run in a thread that did not copy the
        caller's context, so it is carried here explicitly)."""
        async with self.binding.ascope(self.rt, FRAMEWORK, self.group.run):
            if self.node is not None:
                emb._ACTING.set(dataclasses.replace(emb._ACTING.get(), exec=self.node))
            yield


# ---- execution lifecycle (auto-instrumentation phase 3): Strands' public hook events only ----
#
# `BeforeInvocationEvent` / `AfterInvocationEvent` open and close an `agent` node; `BeforeToolCallEvent` /
# `AfterToolCallEvent` the tool attempt (a hook-requested retry of the same `toolUseId` is the next attempt of one op,
# retry layer `tool`); `BeforeMultiAgentInvocationEvent` / `AfterMultiAgentInvocationEvent` a `workflow` (Graph) or `team`
# (Swarm) node and `BeforeNodeCallEvent` / `AfterNodeCallEvent` a `custom` node per node id, read from the orchestrator's
# own node status. A sub-agent behind `Agent.as_tool` hangs under the tool call that ran it; a node's agent under its
# node: the parent is the execution current in the hook's own context, and only when it was opened under the same group
# (so a stale value from another run is never a parent). Nothing is inferred from names or timing.
# Interrupts (human in the loop): an invocation that stops with `stop_reason == "interrupt"` is recorded as waiting, one
# `approval` node per returned interrupt (`requested`); a tool call that started and never ended is `waiting`. The answer
# is observed on the next invocation (`resumed`): Strands' interrupt response is free-form, it carries no approve / reject
# verdict (the application's hook decides what it means), so `approved` / `rejected` are not recorded. Observed, never
# granted: nothing here answers an interrupt, and `decision_verified` is never set.
# A failed invocation: `AfterInvocationEvent` carries no error, so its class comes from the governed model wrapper (the
# error the model last raised) or, failing that, the exception propagating through the loop's `finally` (type only).
# Links: a Graph node links to the nodes of its incoming edges that ran, a Swarm node to the node that handed over.
# Not captured: a model retry (the retry strategy).

_MAX = 4096


def _drop(rt: Any) -> None:
    try:
        with rt._lock:
            rt._counts["records_dropped"] += 1
    except Exception:  # noqa: BLE001
        pass


def _label(text: Any) -> Optional[str]:
    return text if isinstance(text, str) and xe.label_ok(text) else None


def _remember(group: _Group, exec_id: str) -> None:
    with group.lock:
        if len(group.execs) >= _MAX:
            group.execs.clear()
        group.execs.add(exec_id)


def _emit(binding: fw.Binding, rt: Any, run: Optional[str], fields: dict) -> None:
    """One `exec` record under the group's run and the binding's person, from a synchronous hook. Never raises."""
    try:
        with binding.scope(rt, FRAMEWORK, run):
            xe.emit(rt, emb._ACTING.get(), fields)
    except Exception:  # noqa: BLE001
        _drop(rt)


def _set_exec(exec_id: Optional[str]) -> None:
    emb._ACTING.set(dataclasses.replace(emb._ACTING.get(), exec=exec_id))


def _open_agent(ctl: _Ctl, event: Any) -> None:
    try:
        acting = emb._ACTING.get()
        cur = acting.exec
        parent = cur if cur is not None and cur in ctl.group.execs else None
        if parent is None and cur is not None and not ctl.stack and acting.run == ctl.group.run:
            parent = cur  # the root agent of an invocation started inside an application execution of the same run
        eid = uuid.uuid4().hex
        ctl.error, ctl.structured_ok = None, False
        fields = {"exec_id": eid, "type": "agent", "phase": "started", "parent_exec_id": parent,
                  "label": _label(getattr(event.agent, "name", None))}
        ctl.stack.append((eid, cur, ctl.rt._clock(), parent, fields["label"]))
        ctl.node = eid
        _remember(ctl.group, eid)
        _emit(ctl.binding, ctl.rt, ctl.group.run, fields)
        _set_exec(eid)
        # a resumed invocation: the interrupts the stopped one returned now hold the person's answer
        for iid, (it, appr_parent) in list(ctl.pending.items()):
            if getattr(it, "response", None) is not None:
                ctl.pending.pop(iid, None)
                _approval(ctl, "resumed", iid, parent=appr_parent)
    except Exception:  # noqa: BLE001
        _drop(ctl.rt)


def _approval(ctl: _Ctl, phase: str, interrupt_id: str, *, parent: Optional[str]) -> None:
    """One approval phase per (run, interrupt, phase): a replay adds nothing."""
    rt = ctl.rt
    key = xe.dedup_key(ctl.group.run, "approval", None, None, f"{interrupt_id}|{phase}")
    if key is not None:
        if xe.seen_get(rt, key) is not None:
            return
        xe.seen_put(rt, key, True)
    fields = {"exec_id": uuid.uuid5(uuid.NAMESPACE_URL, f"strands-approval|{interrupt_id}").hex, "type": "approval",
              "phase": phase, "parent_exec_id": parent}
    op = interrupt_id if emb.ok_id(interrupt_id) else None
    if op:
        fields["op_id"] = op
    _emit(ctl.binding, rt, ctl.group.run, fields)


def _close_agent(ctl: _Ctl, event: Any) -> None:
    try:
        if not ctl.stack:
            return
        eid, prev, t0, parent, label = ctl.stack.pop()
        ctl.node = ctl.stack[-1][0] if ctl.stack else None
        result = getattr(event, "result", None)
        stop = getattr(result, "stop_reason", None)
        klass = None
        if result is None:  # the invocation raised, or it was structured_output (which has no result object)
            err = ctl.error if ctl.error is not None else _in_flight_error()
            if err is not None:
                phase, klass = xe.classify_exit(err)
                _end_open_attempts(ctl, err)
            elif ctl.structured_ok:
                phase = "succeeded"
            else:
                phase = "incomplete"  # no evidence either way (never success)
        elif stop == "interrupt":
            phase = "waiting"
            for it in list(getattr(result, "interrupts", None) or ()):
                if isinstance(getattr(it, "id", None), str):
                    _approval(ctl, "requested", it.id, parent=eid)
                    ctl.pending[it.id] = (it, eid)
            for att, _prev in list(ctl.attempts.values()):  # a tool call that started and will not end in this invocation
                if att.phase is None:
                    _wait(ctl, att)
            ctl.attempts.clear()
        elif stop == "cancelled":
            phase = "cancelled"
        else:
            phase = "succeeded"
        ms = max(0, int((ctl.rt._clock() - t0) * 1000))
        ctl.error, ctl.structured_ok = None, False
        _emit(ctl.binding, ctl.rt, ctl.group.run, {"exec_id": eid, "type": "agent", "phase": phase, "duration_ms": ms,
                                                   "parent_exec_id": parent, "label": label, "error_class": klass})
        _set_exec(prev)
    except Exception:  # noqa: BLE001
        _drop(ctl.rt)


def _in_flight_error() -> Optional[BaseException]:
    """The exception propagating through the agent loop while `AfterInvocationEvent` runs (Strands fires it from the loop's
    `finally`, and the event carries no error): the interpreter's own handled-exception state, read only when the event has
    no result. Its type only; the message is never read."""
    import sys
    err = sys.exc_info()[1]
    return err if isinstance(err, BaseException) else None


def _end_open_attempts(ctl: _Ctl, err: BaseException) -> None:
    """Tool calls that started and never ended because the invocation ended with `err`."""
    phase = xe.classify_exit(err)[0]
    for att, prev in list(ctl.attempts.values()):
        if att.phase is None:
            att.timed_out() if phase == "timed_out" else att.cancelled() if phase == "cancelled" else att.failed(err)
    ctl.attempts.clear()


def _wait(ctl: _Ctl, att: Any) -> None:
    """The tool call paused on a person: `waiting`, not a success and not a failure."""
    with ctl.rt._lock:
        if att._done is not None:
            return
        att._done = "waiting"
    _emit(ctl.binding, ctl.rt, ctl.group.run, {**att._base, "phase": "waiting"})


async def _acheck(ctl: _Ctl, key: str, **kw: Any) -> Any:
    """`fw.acheck_tool` with the retry / call identity of this attempt (`op_id`, `attempt`, `call_id`)."""
    if not fw.tool_hooks_enabled():
        return fw.ToolCheck(True, "switched_off")
    try:
        v = await ctl.rt.tool_call_async(key, require_acting=ctl.person, **kw)
    except Refused as r:
        return fw.ToolCheck(False, r.code, fw.refusal_for(r), None, r)
    return fw.ToolCheck(True, v.code, None, v) if v.allowed else fw.ToolCheck(False, v.code, fw.refusal_for(v), v)


def _tool_identity(ctl: _Ctl, event: Any) -> dict:
    """The retry identity of this call: the framework's `toolUseId` is the op; a call after one that ended is a
    hook-requested retry of it."""
    tid = event.tool_use.get("toolUseId")
    if not isinstance(tid, str) or not emb.ok_id(tid):
        return {}
    n = ctl.tool_done.get(tid, 0)
    out = {"op_id": tid, "attempt": n, "call_id": tid}
    if n:
        out["retry_layer"] = "tool"
    return out


def _tool_started(ctl: _Ctl, event: Any, check: Any) -> None:
    try:
        att = check.verdict.attempt if check.verdict is not None else None
        tid = event.tool_use.get("toolUseId")
        if att is not None and att.allowed and isinstance(tid, str):
            prev = emb._ACTING.get().exec
            with ctl.group.lock:
                if len(ctl.attempts) >= _MAX:
                    ctl.attempts.clear()
                ctl.attempts[tid] = (att, prev)
            _remember(ctl.group, att.exec_id)
            _set_exec(att.exec_id)  # a sub-agent run by this tool hangs under it
    except Exception:  # noqa: BLE001
        _drop(ctl.rt)


def _tool_ended(ctl: _Ctl, event: Any) -> None:
    try:
        tid = event.tool_use.get("toolUseId")
        hit = ctl.attempts.pop(tid, None) if isinstance(tid, str) else None
        if isinstance(tid, str):
            ctl.tool_done[tid] = ctl.tool_done.get(tid, 0) + 1
            if len(ctl.tool_done) > _MAX:
                ctl.tool_done.clear()
        if hit is None:
            return  # cancelled before it started (never an attempt) or not one this runtime checked
        att, prev = hit
        _set_exec(prev)
        result = event.result if isinstance(event.result, dict) else {}
        exc = event.exception
        if result.get("cancelled") is True or getattr(event, "cancel_message", None):
            att.cancelled()
        elif exc is not None:
            phase = xe.classify_exit(exc)[0]
            att.timed_out() if phase == "timed_out" else att.cancelled() if phase == "cancelled" else att.failed(exc)
        elif result.get("status") == "error":
            att.failed("other")
        else:
            att.succeeded()
    except Exception:  # noqa: BLE001
        _drop(ctl.rt)


def _links_for(group: _Group, source: Any, node_id: str) -> Optional[list]:
    """The nodes this node follows, as the orchestrator's own public structure says: a Graph's edges into it (from nodes
    that ran in this invocation), a Swarm's last completed node (`state.node_history`: the node that handed over)."""
    ids: list = []
    edges = getattr(source, "edges", None)
    if edges:
        for e in edges:
            if getattr(getattr(e, "to_node", None), "node_id", None) == node_id:
                got = group.node_execs.get((id(source), getattr(e.from_node, "node_id", None)))
                if got:
                    ids.append(got)
    else:
        hist = getattr(getattr(source, "state", None), "node_history", None)
        prev = getattr(hist[-1], "node_id", None) if hist else None
        got = group.node_execs.get((id(source), prev)) if prev and prev != node_id else None
        if got:
            ids.append(got)
    return list(dict.fromkeys(ids))[:16] or None


def _multi_open(group: _Group, rt: Any, binding: fw.Binding, key: tuple, type_: str, label: Optional[str],
                source: Any = None) -> None:
    try:
        cur = emb._ACTING.get().exec
        parent = cur if cur is not None and cur in group.execs else None
        eid = uuid.uuid4().hex
        group.multi_nodes.append((key, eid, cur, rt._clock(), parent, label, type_))
        _remember(group, eid)
        fields = {"exec_id": eid, "type": type_, "phase": "started", "parent_exec_id": parent, "label": label}
        if type_ == "custom" and source is not None:
            links = _links_for(group, source, key[1])
            if links:
                fields["links"] = links
            group.node_execs[(id(source), key[1])] = eid
        elif source is not None:  # a new invocation of the orchestrator: nothing ran yet
            for k in [k for k in group.node_execs if k[0] == id(source)]:
                group.node_execs.pop(k, None)
        _emit(binding, rt, group.run, fields)
        _set_exec(eid)
    except Exception:  # noqa: BLE001
        _drop(rt)


def _multi_close(group: _Group, rt: Any, binding: fw.Binding, key: tuple, status: Any) -> None:
    """End the node opened under `key`; `status` is the orchestrator's own status value (`completed`, `failed`, ...)."""
    try:
        i = next((k for k in range(len(group.multi_nodes) - 1, -1, -1) if group.multi_nodes[k][0] == key), None)
        if i is None:
            return
        _, eid, prev, t0, parent, label, type_ = group.multi_nodes.pop(i)
        phase = ("succeeded" if status == "completed" else "failed" if status == "failed" else
                 "waiting" if status == "interrupted" else "incomplete")
        ms = max(0, int((rt._clock() - t0) * 1000))
        _emit(binding, rt, group.run, {"exec_id": eid, "type": type_, "phase": phase, "duration_ms": ms,
                                       "parent_exec_id": parent, "label": label})
        _set_exec(prev)
    except Exception:  # noqa: BLE001
        _drop(rt)


def _multi_type(source: Any) -> str:
    try:
        from strands.multiagent import Swarm
        return "team" if isinstance(source, Swarm) else "workflow"
    except Exception:  # noqa: BLE001
        return "workflow"


# ---- model classes ----

def _classes() -> tuple:
    """(GovernedModel, CCHooks), built on first use: the SDK is imported only then (FM26)."""
    got = _CLASSES.get("classes")
    if got is not None:
        return got
    fw.check_requires(INTEGRATION, REQUIRES)
    from strands.hooks import (
        AfterInvocationEvent,
        AfterMultiAgentInvocationEvent,
        AfterNodeCallEvent,
        AfterToolCallEvent,
        BeforeInvocationEvent,
        BeforeMultiAgentInvocationEvent,
        BeforeNodeCallEvent,
        BeforeToolCallEvent,
        HookProvider,
    )
    from strands.types.exceptions import ModelThrottledException

    class GovernedModel:
        """`agent.model` after `govern_agent`: delegates every attribute to the wrapped Strands model and enters the
        agent's binding around each call that reaches the provider. Not a `Model` subclass on purpose: nothing a base
        class defines can shadow the model it stands for."""

        def __init__(self, inner: Any, ctl: _Ctl, family: str):
            object.__setattr__(self, "_cc_inner", inner)
            object.__setattr__(self, "_cc_ctl", ctl)
            object.__setattr__(self, "_cc_family", family)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._cc_inner, name)

        def __setattr__(self, name: str, value: Any) -> None:
            setattr(self._cc_inner, name, value)

        def __repr__(self) -> str:
            return f"GovernedModel({self._cc_inner!r})"

        # -- the client about to be used --

        def _client(self) -> Any:
            inner = self._cc_inner
            return inner.client if self._cc_family == "anthropic" else getattr(inner, "_custom_client", None)

        def _require_person(self) -> None:
            _latch(self._client())

        def _check_client(self) -> None:
            ctl = self._cc_ctl
            client = self._client()
            if self._cc_family == "openai" and client is None:
                return  # per-request governed client (see _governed_get_client): governed at creation
            try:
                fw.ensure_governed(ctl.rt, client)
            except Refused as r:
                raise fw.as_sdk_error(r, self._cc_family, client) from None

        # -- calls --

        async def stream(self, *args: Any, **kwargs: Any):
            ctl = self._cc_ctl
            self._check_client()
            async with ctl.scope():
                try:
                    async for event in self._cc_inner.stream(*args, **kwargs):
                        yield event
                except ModelThrottledException as e:
                    r = refusal_of(e)
                    out = _unthrottle(e, r) if r is not None else e
                    ctl.error = out  # the invocation ends with it unless a later call succeeds (cleared below)
                    if r is not None:
                        raise out from None
                    raise
                except GeneratorExit:
                    raise
                except BaseException as e:
                    ctl.error = e
                    raise
                else:
                    ctl.error = None

        async def structured_output(self, *args: Any, **kwargs: Any):
            ctl = self._cc_ctl
            self._check_client()
            async with ctl.scope():
                try:
                    async for event in self._cc_inner.structured_output(*args, **kwargs):
                        yield event
                except GeneratorExit:
                    raise
                except BaseException as e:
                    ctl.error = e
                    raise
                else:
                    ctl.error, ctl.structured_ok = None, True

        async def count_tokens(self, *args: Any, **kwargs: Any) -> Any:
            ctl = self._cc_ctl
            async with ctl.scope():
                return await self._cc_inner.count_tokens(*args, **kwargs)

    GovernedModel.__module__ = __name__

    class CCHooks(HookProvider):
        """Strands hooks that bind and check an agent (FM7, FM9, FM22): see the module docstring. `register_hooks` puts
        the run-id hooks first and the tool check last, so a later hook cannot undo a refusal or change the tool after
        it was checked."""

        def __init__(self, ctl: _Ctl):
            self._ctl = ctl
            self.agent: Any = None

        def register_hooks(self, registry: Any, **kwargs: Any) -> None:
            registry.add_callback(BeforeInvocationEvent, self.before_invocation, order=_HOOK_FIRST)
            registry.add_callback(AfterInvocationEvent, self.after_invocation, order=_HOOK_LAST)
            registry.add_callback(BeforeToolCallEvent, self.before_tool_call, order=_HOOK_LAST)
            registry.add_callback(AfterToolCallEvent, self.after_tool_call, order=_HOOK_FIRST)

        def before_invocation(self, event: Any) -> None:
            ctl = self._ctl
            _check_models_still_ours(ctl, event.agent)
            ctl.begin(getattr(event, "invocation_state", None))
            _open_agent(ctl, event)

        def after_invocation(self, event: Any) -> None:
            _close_agent(self._ctl, event)
            self._ctl.end()

        def after_tool_call(self, event: Any) -> None:
            _tool_ended(self._ctl, event)

        async def before_tool_call(self, event: Any) -> None:
            ctl = self._ctl
            if event.cancel_tool:
                return  # already cancelled by another hook
            tool = event.selected_tool
            sub = _sub_agent_of(tool)
            if sub is not None and fw.wrap_models_enabled() and not _governed_by(sub, ctl.rt):
                code, text, err = "model_ungoverned", fw.refusal_for("model_ungoverned"), None
            else:
                key = _tool_key(event.tool_use.get("name"), tool, ctl.mcp_servers)
                async with ctl.scope():
                    check = await _acheck(ctl, key, **_tool_identity(ctl, event))
                _tool_started(ctl, event, check)
                if check.allowed:
                    return
                code, text, err = check.code, check.text, check.error
            if ctl.on_tool_refused == "raise":
                raise err if err is not None else fw.refuse(ctl.rt, code, 403, f"tool call refused ({code})",
                                                            integration=INTEGRATION)
            event.cancel_tool = text

    CCHooks.__module__ = __name__

    class _MultiHooks(HookProvider):
        """Registered on a Graph / Swarm: its invocation owns the group's run; it records the orchestrator and its nodes."""

        def __init__(self, group: _Group, rt: Any = None, binding: Optional[fw.Binding] = None):
            self._group, self._rt, self._binding = group, rt, binding

        def register_hooks(self, registry: Any, **kwargs: Any) -> None:
            registry.add_callback(BeforeMultiAgentInvocationEvent, self.before_multi, order=_HOOK_FIRST)
            registry.add_callback(AfterMultiAgentInvocationEvent, self.after_multi, order=_HOOK_LAST)
            registry.add_callback(BeforeNodeCallEvent, self.before_node, order=_HOOK_FIRST)
            registry.add_callback(AfterNodeCallEvent, self.after_node, order=_HOOK_LAST)

        def before_multi(self, event: Any) -> None:
            self._group.enter(owner_multi=True)
            if self._rt is not None:
                _multi_open(self._group, self._rt, self._binding, (id(event.source), None), _multi_type(event.source),
                            _label(getattr(event.source, "id", None)), event.source)

        def after_multi(self, event: Any) -> None:
            if self._rt is not None:
                state = getattr(event.source, "state", None)
                status = getattr(getattr(state, "status", None) or getattr(state, "completion_status", None), "value",
                                 None)
                _multi_close(self._group, self._rt, self._binding, (id(event.source), None), status)
            self._group.leave(owner_multi=True)

        def before_node(self, event: Any) -> None:
            if self._rt is not None:
                _multi_open(self._group, self._rt, self._binding, (id(event.source), event.node_id), "custom",
                            _label(event.node_id), event.source)

        def after_node(self, event: Any) -> None:
            if self._rt is not None:
                node = (getattr(event.source, "nodes", None) or {}).get(event.node_id)
                status = getattr(getattr(node, "execution_status", None), "value", None)
                _multi_close(self._group, self._rt, self._binding, (id(event.source), event.node_id), status)

    _MultiHooks.__module__ = __name__
    _CLASSES["classes"] = (GovernedModel, CCHooks)
    _CLASSES["multi"] = _MultiHooks
    return _CLASSES["classes"]


def __getattr__(name: str) -> Any:
    if name == "GovernedModel":
        return _classes()[0]
    if name == "CCHooks":
        return _classes()[1]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ---- helpers ----

def _latch(client: Any) -> None:
    adapter = getattr(getattr(client, "_client", None), "_cc_embedded", None)
    if adapter is not None:
        adapter.require_acting = True


def refusal_of(exc: BaseException) -> Optional[Refused]:
    """The runtime's refusal behind `exc` (Strands turns a 429 into `ModelThrottledException` and raises it `from` the
    provider error, which is also the `Refused`), or None."""
    seen = 0
    while exc is not None and seen < 8:
        if isinstance(exc, Refused):
            return exc
        exc, seen = exc.__cause__, seen + 1
    return None


def _unthrottle(exc: BaseException, refusal: Refused) -> BaseException:
    """The provider error that is also the `Refused`, in place of Strands' retryable `ModelThrottledException`: a refusal
    is not a throttle and the retry strategy must not sleep on it (FM23: a retry would be refused again anyway)."""
    cause = exc.__cause__
    return cause if isinstance(cause, Refused) else refusal


def _governed_by(agent: Any, rt: Any) -> bool:
    GovernedModel = _classes()[0]
    m = getattr(agent, "model", None)
    return isinstance(m, GovernedModel) and m._cc_ctl.rt is rt and (
        getattr(agent, "_aux_model", None) is None or isinstance(agent._aux_model, GovernedModel))


def _sub_agent_of(tool: Any) -> Any:
    """The Agent behind an `Agent.as_tool` tool, else None."""
    from strands import Agent
    inner = getattr(tool, "agent", None)
    return inner if isinstance(inner, Agent) else None


def _tool_key(name: Any, tool: Any, servers: Mapping) -> str:
    """The key the model sees and the core decides (FM6): the tool name; `mcp__<server>__<tool>` for an MCP tool whose
    server the application named (`mcp_servers={client: name}`), with the server's own tool name."""
    if not isinstance(name, str):
        name = ""
    client = getattr(tool, "mcp_client", None)
    mcp = getattr(tool, "mcp_tool", None)
    if client is not None and mcp is not None:
        server = servers.get(client)
        if isinstance(server, str) and server:
            return fw.tool_key(getattr(mcp, "name", None) or name, server)
    return name


def _check_models_still_ours(ctl: _Ctl, agent: Any) -> None:
    """Before an invocation: `agent.model` (and a separate `aux_model`) is still this runtime's `GovernedModel`; a model
    swapped in since is refused before any call (FM3), shaped as the provider SDK's error when a client is at hand."""
    if not fw.wrap_models_enabled():
        return
    GovernedModel = _classes()[0]
    for label, m in (("model", getattr(agent, "model", None)), ("aux_model", getattr(agent, "_aux_model", None))):
        if label == "aux_model" and m is None:
            continue
        if not isinstance(m, GovernedModel) or m._cc_ctl.rt is not ctl.rt:
            r = fw.refuse(ctl.rt, "model_ungoverned", 400, f"agent.{label} ({type(m).__name__}) is not this runtime's "
                          "GovernedModel (swapped in after govern_agent?)", integration=INTEGRATION)
            tpl = next(iter(ctl.models), None)
            raise fw.as_sdk_error(r, tpl._cc_family if tpl is not None else None,
                                  tpl._client() if tpl is not None else None)


def _family_of(model: Any) -> str:
    from strands.models.anthropic import AnthropicModel
    from strands.models.openai import OpenAIModel
    t = type(model)
    if t is AnthropicModel:
        return "anthropic"
    if t is OpenAIModel:
        return "openai"
    raise AssertionError(t)  # callers check first


def _check_model_class(rt: Any, model: Any, where: str) -> None:
    """Only the exact Anthropic and OpenAI chat classes are governed (FM2): subclasses may route elsewhere (the LiteLLM
    model is an `OpenAIModel` subclass), so they are not accepted by `isinstance`."""
    from strands.models.anthropic import AnthropicModel
    from strands.models.openai import OpenAIModel
    GovernedModel = _classes()[0]
    if isinstance(model, GovernedModel):
        return
    if type(model) in (AnthropicModel, OpenAIModel):
        if type(model) is OpenAIModel and getattr(model, "_bedrock_mantle_config", None) is not None:
            raise fw.refuse(rt, "unsupported_client", 400, f"{where}: an OpenAIModel routed to Amazon Bedrock Mantle "
                            "is not governed by the embedded runtime", integration=INTEGRATION)
        return
    name = type(model).__name__
    raise fw.refuse(rt, "unsupported_client", 400, f"{where}: {name} is not governed by the embedded runtime (it "
                    f"governs the Anthropic and OpenAI chat APIs only); use {_ALTERNATIVES}", integration=INTEGRATION)


def _govern_client(rt: Any, model: Any, family: str, require: bool) -> None:
    """Wrap the client `model` will send through, in place (FM2). Anthropic: `model.client`. OpenAI: an injected
    `client=` is wrapped; otherwise Strands builds one `AsyncOpenAI` per request (so no connection is shared across event
    loops), and so does the governed model: each request's client is wrapped as it is made."""
    from context_compiler import embedded_clients
    if family == "anthropic":
        import anthropic
        client = getattr(model, "client", None)
        if not isinstance(client, anthropic.AsyncAnthropic):
            raise fw.refuse(rt, "unsupported_framework_version", 400, "AnthropicModel.client is not an "
                            "anthropic.AsyncAnthropic", missing="AnthropicModel.client", integration=INTEGRATION)
        _adopt(rt, client, require)
        return
    import openai
    client = getattr(model, "_custom_client", None)
    if client is not None:
        if not isinstance(client, openai.AsyncOpenAI):
            raise fw.refuse(rt, "unsupported_client", 400, f"{type(client).__name__} is not an openai.AsyncOpenAI",
                            integration=INTEGRATION)
        _adopt(rt, client, require)
        return
    if getattr(model, "_cc_get_client_patched", False):
        return
    original = model._get_client  # bound method of this instance

    @contextlib.asynccontextmanager
    async def governed_get_client():
        async with original() as raw:
            if embedded_clients.governed_by(raw) is None:
                fw.wrap_client(rt, raw, require_acting=require)
            elif embedded_clients.governed_by(raw) is not rt:
                raise fw.refuse(rt, "model_ungoverned", 400, "the client is governed by another runtime",
                                integration=INTEGRATION)
            elif require:
                _latch(raw)
            yield raw

    model._get_client = governed_get_client
    model._cc_get_client_patched = True
    model._cc_require = require


def _adopt(rt: Any, client: Any, require: bool) -> None:
    from context_compiler import embedded_clients
    owner = embedded_clients.governed_by(client)
    if owner is None:
        fw.wrap_client(rt, client, require_acting=require)
    elif owner is not rt:
        raise fw.refuse(rt, "model_ungoverned", 400, "the model client is governed by another runtime",
                        integration=INTEGRATION)
    elif require:
        _latch(client)


def _thread_of(agent: Any) -> Optional[str]:
    """The persistent session id when a session manager is attached (FM10); a random per-instance id is no thread."""
    if getattr(agent, "_session_manager", None) is None:
        return None
    sid = getattr(agent, "session_id", None)
    return sid if isinstance(sid, str) and sid else None


# ---- the walk: validate everything first, change afterwards ----

def _agents_below(rt: Any, root: Any, out: list, seen: set) -> None:
    """Every Agent reachable from `root` (an Agent, a Graph or a Swarm): sub-agents behind `as_tool`, a summarizing
    conversation manager's own agent, the nodes of multi-agents."""
    from strands import Agent
    from strands.multiagent.base import MultiAgentBase
    if id(root) in seen:
        return
    seen.add(id(root))
    if isinstance(root, Agent):
        out.append(root)
        for tool in list(root.tool_registry.registry.values()):
            sub = _sub_agent_of(tool)
            if sub is not None:
                _agents_below(rt, sub, out, seen)
        summ = getattr(getattr(root, "conversation_manager", None), "summarization_agent", None)
        if isinstance(summ, Agent):
            _agents_below(rt, summ, out, seen)
    elif isinstance(root, MultiAgentBase):
        for node in list(getattr(root, "nodes", {}).values()):
            _agents_below(rt, getattr(node, "executor", None), out, seen)
    else:
        raise fw.refuse(rt, "unsupported_client", 400, f"{type(root).__name__} is not a Strands Agent, Graph or Swarm",
                        integration=INTEGRATION)


def _validate(rt: Any, agents: list) -> None:
    for a in agents:
        existing = getattr(a, "_cc_ctl", None)
        if existing is not None and existing.rt is not rt:
            raise fw.refuse(rt, "unsupported_client", 400, "the agent is already governed by another runtime",
                            integration=INTEGRATION)
        _check_model_class(rt, a.model, "agent.model")
        aux = getattr(a, "_aux_model", None)
        if aux is not None:
            _check_model_class(rt, aux, "agent.aux_model")


def _attach(rt: Any, agent: Any, group: _Group, base: fw.Binding, on_tool_refused: str, mcp_servers: Mapping) -> None:
    GovernedModel, CCHooks = _classes()
    existing = getattr(agent, "_cc_ctl", None)
    if existing is not None:
        return  # idempotent: the first call's binding stands
    thread = _thread_of(agent)
    b = dataclasses.replace(base, thread=thread) if thread is not None and base.thread is None else base
    ctl = _Ctl(rt, b, group, on_tool_refused, mcp_servers)
    require = b.user_token is not None
    made: dict = {}
    for label, model in (("model", agent.model), ("aux", getattr(agent, "_aux_model", None))):
        if model is None:
            continue
        if isinstance(model, GovernedModel):
            made[label] = model
            continue
        key = id(model)
        if key not in made:
            family = _family_of(model)
            _govern_client(rt, model, family, require)
            made[key] = GovernedModel(model, ctl, family)
            ctl.models.append(made[key])
        made[label] = made[key]
    agent.model = made["model"]
    if "aux" in made:
        agent._aux_model = made["aux"]
    hooks = CCHooks(ctl)
    hooks.agent = agent
    agent.hooks.add_hook(hooks)
    agent._cc_ctl = ctl


def _binding(user_token: Optional[str], project: Optional[str], conversation: Optional[str]) -> fw.Binding:
    return fw.Binding(user_token=user_token, project=project, conversation=conversation,
                      context_source=_context_binding)


def govern_agent(rt: Any, agent: Any, *, user_token: Optional[str] = None, project: Optional[str] = None,
                 conversation: Optional[str] = None, on_tool_refused: str = "cancel",
                 mcp_servers: Optional[Mapping] = None) -> Any:
    """Govern `agent` and the agents reachable from it as tools (see the module docstring). Answers `agent`.

    `user_token` / `project` / `conversation`: who the agent acts for, static (an invocation may override them per
    run with `invocation_state["cc"]`: `agent(prompt, invocation_state={"cc": {"user_token": ...}})`). The conversation is `conversation`, else
    the digest of the session manager's id when one is attached, else none. `on_tool_refused`: `"cancel"` (the model
    gets the refusal text as an error tool result, the run continues) or `"raise"` (`Refused` out of the invocation).
    `mcp_servers`: `{MCPClient: server name}` so that the tools of that client are keyed `mcp__<server>__<tool>` (FM6).

    Refused (`Refused`, 400, nothing changed): any model class but `AnthropicModel` / `OpenAIModel`
    (`unsupported_client`, naming the governed alternatives), a client of another runtime (`model_ungoverned`).
    `rt=None` (local mode): `agent` unchanged."""
    if rt is None:
        return fw.local_passthrough(agent, "govern_agent")
    if on_tool_refused not in ("cancel", "raise"):
        raise ValueError("on_tool_refused must be 'cancel' or 'raise'")
    fw.check_requires(INTEGRATION, REQUIRES)
    base = _binding(user_token, project, conversation)
    below: list = []
    _agents_below(rt, agent, below, set())
    _validate(rt, below)
    group = _Group()
    for a in below:
        _attach(rt, a, group, base, on_tool_refused, mcp_servers or {})
    return agent


def govern_multi_agent(rt: Any, multi: Any, *, user_token: Optional[str] = None, project: Optional[str] = None,
                       conversation: Optional[str] = None, on_tool_refused: str = "cancel",
                       mcp_servers: Optional[Mapping] = None) -> Any:
    """`govern_agent` on every node agent of a `Graph` or `Swarm` (nested multi-agents and the agents behind `as_tool` too),
    all sharing the graph's run: one invocation of the graph = one run (FM9). The graph itself gets a hook provider that
    owns the run. Answers `multi`. `rt=None`: unchanged."""
    if rt is None:
        return fw.local_passthrough(multi, "govern_multi_agent")
    from strands.multiagent.base import MultiAgentBase
    if not isinstance(multi, MultiAgentBase):
        raise fw.refuse(rt, "unsupported_client", 400, f"{type(multi).__name__} is not a Strands Graph or Swarm",
                        integration=INTEGRATION)
    if on_tool_refused not in ("cancel", "raise"):
        raise ValueError("on_tool_refused must be 'cancel' or 'raise'")
    fw.check_requires(INTEGRATION, REQUIRES)
    _classes()
    below: list = []
    _agents_below(rt, multi, below, set())
    _validate(rt, below)
    group = getattr(multi, "_cc_group", None) or _Group()
    base = _binding(user_token, project, conversation)
    for a in below:
        _attach(rt, a, group, base, on_tool_refused, mcp_servers or {})
    if getattr(multi, "_cc_group", None) is None:
        multi.hooks.add_hook(_CLASSES["multi"](group, rt, base))
        multi._cc_group = group
    return multi
