"""Governed Pydantic AI on the embedded runtime, with execution-lifecycle events from public hooks only (C3 R5, FM27/FM28;
auto-instrumentation Phase 3 group D; spec H1-H5, T1-T4, A1-A3).

    from pydantic_ai import Agent
    from context_compiler.embedded import Runtime
    from context_compiler.embedded_pydantic_ai import capability, cc_runner, govern_agent

    rt = Runtime.from_env()                                   # None in local mode: every helper hands its object back
    agent = Agent(model, name="planner", capabilities=[capability(rt)], tools=[...])     # or per run, below
    result = await cc_runner.run(rt, agent, "hello", user_token=tok)      # adds the capability to this run, binds the person

What it is (it decides nothing; verdicts come from the Rust core):

- `capability(rt)`: an `AbstractCapability` whose public hooks are the whole integration:
    * `wrap_run` -> an `agent` execution (`rt.exec_scope`); an agent run inside a tool (agent delegation) has the tool
      attempt as its parent, because the attempt is made the current execution while the tool runs;
    * `wrap_tool_execute` -> the tool path: `rt.tool_call` asks the core (a withheld tool returns the refusal text
      `AgentQila refused this tool call (<code>).` as its result and never starts: one `denied` event); an allowed
      tool starts an attempt, `succeeded` on return, `failed` (error class from the exception type) when it throws.
      `op_id` is the tool-call id, `attempt` the tool's retry number + 1 (`RunContext.retry`) with `retry_layer="tool"` from
      the second attempt on; two hooks that name the same call count once;
    * `handle_deferred_tool_calls` -> `approval` `requested` for each approval-required call (observe only: it returns
      None, so nothing is granted or resumed here); `wrap_tool_execute` -> `approved` + `resumed` when the call runs with
      `RunContext.tool_call_approved`; `after_run` -> `rejected` for a `ToolDenied` result in the run's new messages.
      `decision_verified` is never set; a decision seen here is unverified; replays are counted once.
- `cc_runner.run / run_sync / iter(rt, agent, ..., user_token=, project=, conversation=)`: the run is entered under the
  person's binding and the capability is passed as the run's `capabilities`.
- `govern_agent(rt, agent)`: validates the structure (FM27) and answers `agent`; the capability must be given to the agent
  (constructor `capabilities=`) or to each run (`cc_runner`): Pydantic AI has no public way to add one afterwards.

Not captured (marked, never guessed): node-level `Agent.iter` events (the run is one `agent` execution; nodes are not
executions), `pydantic_graph` workflows, durable-execution wrappers, model-level SDK retries, and a model-driven tool
retry is a new tool call (a new `op_id`), not linked to the one it retries. Nothing here reads a prompt, an argument or a
result: only ids, enums, counts and the developer-written agent name."""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import inspect
from typing import Any, Mapping, Optional

from context_compiler import embedded as emb
from context_compiler import embedded_exec as xe
from context_compiler import embedded_frameworks as fw
from context_compiler.embedded import Refused

FRAMEWORK = "pydantic-ai"  # the framework name in the conversation digest (FM10)
INTEGRATION = "pydantic-ai"  # the SUPPORTED / REQUIRES integration name


def _run_takes_capabilities() -> bool:
    from pydantic_ai import Agent
    return "capabilities" in inspect.signature(Agent.run).parameters


#: FM27: what the integration relies on.
REQUIRES = [
    "pydantic_ai.capabilities:AbstractCapability.wrap_run",
    "pydantic_ai.capabilities:AbstractCapability.wrap_tool_execute",
    "pydantic_ai.capabilities:AbstractCapability.handle_deferred_tool_calls",
    "pydantic_ai.capabilities:AbstractCapability.after_run",
    "pydantic_ai.tools:ToolDenied", "pydantic_ai.tools:RunContext",
    "pydantic_ai.exceptions:ApprovalRequired", "pydantic_ai.exceptions:CallDeferred",
    "pydantic_ai.messages:ToolReturnPart.outcome",
    ("Agent.run(capabilities=)", _run_takes_capabilities),
]

_CLASSES: dict = {}


class _Bound:
    __slots__ = ("requires_person",)

    def __init__(self, requires_person: bool):
        self.requires_person = requires_person


def _bound_var() -> Any:
    import contextvars
    v = _CLASSES.get("bound")
    if v is None:
        v = _CLASSES["bound"] = contextvars.ContextVar("cc_pydantic_ai_bound", default=None)
    return v


# ---- small helpers ----

def _ident(raw: Any, prefix: str = "id") -> Optional[str]:
    """A framework id as an exec id: itself when it is already one, else a digest (never the raw text)."""
    if not isinstance(raw, str) or not raw:
        return None
    if emb.ok_id(raw):
        return raw
    return prefix + hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:24]


def _approval_id(tool_call_id: Any) -> Optional[str]:
    t = _ident(tool_call_id, "tc")
    return None if t is None else "ap_" + hashlib.sha256(t.encode()).hexdigest()[:28]


def _label(name: Any) -> Optional[str]:
    return name if isinstance(name, str) and xe.label_ok(name) else None


@contextlib.contextmanager
def _as_current(exec_id: str):
    """Make `exec_id` the current execution for what runs inside (a nested agent run is then its child)."""
    cur = emb._ACTING.get()
    tok = emb._ACTING.set(dataclasses.replace(cur, exec=exec_id))
    try:
        yield
    finally:
        try:
            emb._ACTING.reset(tok)
        except ValueError:
            pass


def _once(rt: Any, *key: Any) -> bool:
    """True the first time `key` is seen under the current run (replays are counted once)."""
    run = emb._ACTING.get().run
    k = (run, "pydantic_ai_once") + key
    if xe.seen_get(rt, k) is not None:
        return False
    xe.seen_put(rt, k, True)
    return True


def _approval_event(rt: Any, tool_call_id: Any, phase: str, tool: Optional[str] = None) -> None:
    eid = _approval_id(tool_call_id)
    if eid is None or not _once(rt, eid, phase):
        return
    try:
        rt.exec_event("approval", phase, exec_id=eid, tool=_ident(tool) if tool else None)
    except Exception:  # noqa: BLE001 - telemetry never changes the run
        pass


async def _check(rt: Any, key: str, require_acting: bool, **attempt: Any) -> "fw.ToolCheck":
    """`fw.acheck_tool` with the attempt's ids (op_id, attempt, call_id, retry_layer) passed to `rt.tool_call`: the same
    verdict and refusal text, one `started` / `denied` event."""
    if not fw.tool_hooks_enabled():
        return fw.ToolCheck(True, "switched_off")
    try:
        v = await rt.tool_call_async(key, require_acting=require_acting, **attempt)
    except Refused as r:
        return fw.ToolCheck(False, r.code, fw.refusal_for(r), None, r)
    return fw.ToolCheck(True, v.code, None, v) if v.allowed else fw.ToolCheck(False, v.code, fw.refusal_for(v), v)


# ---- the capability ----

def _capability_class() -> Any:
    got = _CLASSES.get("cap")
    if got is not None:
        return got
    fw.check_requires(INTEGRATION, REQUIRES)
    from pydantic_ai.capabilities import AbstractCapability
    from pydantic_ai.exceptions import ApprovalRequired, CallDeferred

    class ContextCompilerCapability(AbstractCapability):
        """Governs the tool path of an agent and reports its execution lifecycle (see the module doc)."""

        def __init__(self, rt: Any, on_tool_refused: str = "result") -> None:
            if on_tool_refused not in ("result", "raise"):
                raise ValueError("on_tool_refused must be 'result' or 'raise'")
            self.rt = rt
            self.on_tool_refused = on_tool_refused

        @classmethod
        def get_serialization_name(cls) -> Optional[str]:
            return None

        async def wrap_run(self, ctx: Any, *, handler: Any) -> Any:
            async with self.rt.exec_scope("agent", _label(getattr(getattr(ctx, "agent", None), "name", None))):
                return await handler()

        async def after_run(self, ctx: Any, *, result: Any) -> Any:
            try:
                from pydantic_ai.messages import ToolReturnPart
                for m in result.new_messages():
                    for p in getattr(m, "parts", ()):
                        if isinstance(p, ToolReturnPart) and getattr(p, "outcome", None) == "denied":
                            _approval_event(self.rt, p.tool_call_id, "rejected", p.tool_name)
            except Exception:  # noqa: BLE001
                pass
            return result

        async def handle_deferred_tool_calls(self, ctx: Any, *, requests: Any) -> None:
            try:
                for call in getattr(requests, "approvals", ()) or ():
                    _approval_event(self.rt, call.tool_call_id, "requested", call.tool_name)
                for call in getattr(requests, "calls", ()) or ():
                    eid = _approval_id(call.tool_call_id)
                    if eid is not None and _once(self.rt, eid, "waiting"):
                        self.rt.exec_event("custom", "waiting", exec_id=eid, label="deferred_call")
            except Exception:  # noqa: BLE001
                pass
            return None  # observe only: never grants, never resumes

        async def wrap_tool_execute(self, ctx: Any, *, call: Any, tool_def: Any, args: Any, handler: Any) -> Any:
            rt = self.rt
            bound = _bound_var().get()
            retry = int(getattr(ctx, "retry", 0) or 0)
            tc = _ident(getattr(call, "tool_call_id", None), "tc")
            extra = {"op_id": tc, "attempt": retry + 1} if tc else {}
            if retry > 0 and tc:
                extra.update(retry_layer="tool", retry_reason="model_retry")
            check = await _check(rt, fw.tool_key(call.tool_name), bool(bound and bound.requires_person), **extra)
            if not check.allowed:
                if self.on_tool_refused == "raise":
                    from pydantic_ai.exceptions import UserError
                    raise UserError(check.text or "refused")
                return check.text
            if getattr(ctx, "tool_call_approved", False):
                _approval_event(rt, call.tool_call_id, "approved", call.tool_name)
                _approval_event(rt, call.tool_call_id, "resumed", call.tool_name)
            attempt = check.verdict.attempt if check.verdict is not None else None
            if attempt is None:
                return await handler(args)
            with _as_current(attempt.exec_id):
                try:
                    out = await handler(args)
                except (ApprovalRequired, CallDeferred):
                    raise  # control flow, not an outcome: the attempt stays incomplete
                except BaseException as exc:  # noqa: BLE001 - reported, never swallowed
                    attempt.__exit__(type(exc), exc, None)
                    raise
            attempt.succeeded()
            return out

    ContextCompilerCapability.__module__ = __name__
    _CLASSES["cap"] = ContextCompilerCapability
    return ContextCompilerCapability


def capability(rt: Any, *, on_tool_refused: str = "result") -> Any:
    """The Pydantic AI capability for `rt` (`Agent(capabilities=[capability(rt)])`). `on_tool_refused`: `"result"` (the
    model gets the refusal text, the run continues) or `"raise"` (`pydantic_ai.exceptions.UserError`). `rt=None` (local
    mode): None, which `Agent(capabilities=...)` callers filter out (`[c for c in (capability(rt),) if c]`)."""
    if rt is None:
        return fw.local_passthrough(None, "capability")
    return _capability_class()(rt, on_tool_refused)


def govern_agent(rt: Any, agent: Any) -> Any:
    """Check the installed Pydantic AI has what the integration relies on (FM27) and answer `agent`. `rt=None` (local
    mode): `agent` unchanged."""
    if rt is None:
        return fw.local_passthrough(agent, "govern_agent")
    fw.check_requires(INTEGRATION, REQUIRES)
    return agent


# ---- the runner ----

def _context_binding(ctx: Any) -> Optional[Mapping]:
    got = ctx.get("cc") if isinstance(ctx, Mapping) else getattr(ctx, "cc", None)
    if got is not None and not isinstance(got, Mapping):
        raise TypeError("deps['cc'] must be a mapping (user_token, project, conversation, thread)")
    return got


class _CcRunner:
    """`Agent.run` / `run_sync` / `iter` under the embedded runtime: `(rt, agent, prompt, *, user_token=None,
    project=None, conversation=None, **kwargs)`. `rt=None` (local mode): the plain agent call."""

    def _prepare(self, rt: Any, agent: Any, kw: dict, user_token: Optional[str], project: Optional[str],
                 conversation: Optional[str], on_tool_refused: str) -> tuple:
        govern_agent(rt, agent)
        binding = fw.Binding(user_token=user_token, project=project, conversation=conversation,
                             thread=kw.get("conversation_id") if isinstance(kw.get("conversation_id"), str) else None,
                             context_source=_context_binding).resolve(kw.get("deps"))
        caps = list(kw.get("capabilities") or ())
        if not any(isinstance(c, _capability_class()) and c.rt is rt for c in caps):
            caps.append(capability(rt, on_tool_refused=on_tool_refused))
        return binding, {**kw, "capabilities": caps}

    async def run(self, rt: Any, agent: Any, prompt: Any = None, *, user_token: Optional[str] = None,
                  project: Optional[str] = None, conversation: Optional[str] = None,
                  on_tool_refused: str = "result", **kw: Any) -> Any:
        if rt is None:
            return await agent.run(prompt, **kw)
        binding, kw = self._prepare(rt, agent, kw, user_token, project, conversation, on_tool_refused)
        var = _bound_var()
        async with binding.ascope(rt, FRAMEWORK, fw.new_run_id()):
            tok = var.set(_Bound(binding.user_token is not None))
            try:
                return await agent.run(prompt, **kw)
            finally:
                var.reset(tok)

    def run_sync(self, rt: Any, agent: Any, prompt: Any = None, *, user_token: Optional[str] = None,
                 project: Optional[str] = None, conversation: Optional[str] = None,
                 on_tool_refused: str = "result", **kw: Any) -> Any:
        if rt is None:
            return agent.run_sync(prompt, **kw)
        binding, kw = self._prepare(rt, agent, kw, user_token, project, conversation, on_tool_refused)
        var = _bound_var()
        with binding.scope(rt, FRAMEWORK, fw.new_run_id()):
            tok = var.set(_Bound(binding.user_token is not None))
            try:
                return agent.run_sync(prompt, **kw)
            finally:
                var.reset(tok)

    @contextlib.asynccontextmanager
    async def iter(self, rt: Any, agent: Any, prompt: Any = None, *, user_token: Optional[str] = None,
                   project: Optional[str] = None, conversation: Optional[str] = None,
                   on_tool_refused: str = "result", **kw: Any):
        """`async with cc_runner.iter(rt, agent, prompt) as run: async for node in run: ...`"""
        if rt is None:
            async with agent.iter(prompt, **kw) as run:
                yield run
            return
        binding, kw = self._prepare(rt, agent, kw, user_token, project, conversation, on_tool_refused)
        var = _bound_var()
        async with binding.ascope(rt, FRAMEWORK, fw.new_run_id()):
            tok = var.set(_Bound(binding.user_token is not None))
            try:
                async with agent.iter(prompt, **kw) as run:
                    yield run
            finally:
                try:
                    var.reset(tok)
                except ValueError:
                    pass


cc_runner = _CcRunner()
