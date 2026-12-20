"""Governed Microsoft Agent Framework (Python, `agent-framework-core`) on the embedded runtime, with execution-lifecycle
events from public hooks only (C3 R5, FM27/FM28; auto-instrumentation Phase 3 group D; spec H1-H5, T1-T4, A1-A3).

    from agent_framework import Agent
    from context_compiler.embedded import Runtime
    from context_compiler.embedded_msaf import cc_runner, govern_agent, govern_workflow

    rt = Runtime.from_env()                                   # None in local mode: every helper hands its object back
    agent = govern_agent(rt, Agent(client=client, name="planner", tools=[...]))     # appends the two middlewares
    result = await cc_runner.run(rt, agent, "hello", user_token=tok, session=session)
    wf_result = await cc_runner.run_workflow(rt, workflow, {"incident": "INC-1"})   # executors, edges, request_info

What each piece does (it decides nothing; verdicts come from the Rust core):

- Agent middleware (`AgentMiddleware`, public): an agent run is one `agent` execution (`rt.exec_scope`). A streamed run
  (also what `Agent.as_tool` does) ends `succeeded` through the stream's result hook only; a stream that is abandoned or
  fails mid-way stays unreported (`incomplete`), never success. After the run it reads the *types and ids* of approval content only: a `function_approval_request` in
  `result.user_input_requests` -> `approval` `requested`; a `function_approval_response` in the input that the run acted on
  (a `function_result` with the same call id came back) -> `approved` + `resumed`, or `rejected`. Observe only: nothing is
  approved or resumed here, `decision_verified` is never set, and a response the framework ignored (no matching session) is
  not reported. A replayed request or response is counted once.
- Function middleware (`FunctionMiddleware`, public): the tool path. `rt.tool_call` asks the core; a withheld tool is not
  called (`call_next` is skipped) and its result is the refusal text `AgentQila refused this tool call (<code>).`
  (one `denied` event, never started). An allowed tool starts an attempt (`op_id` = the framework's call id, `attempt` 1),
  `succeeded` when it returns, `failed` (error class by exception type name) when it raises; the attempt is the current
  execution while the tool runs, so an agent run inside a tool (`Agent.as_tool`) is its child.
- `govern_workflow(rt, workflow)` governs every agent held by an `AgentExecutor`; `cc_runner.run_workflow` runs the workflow
  with `stream=True` and maps its public events to executions: the workflow (`workflow`), each executor invocation
  (`custom`, labelled with the executor id; start and end from `executor_invoked` / `executor_completed` / `executor_failed`),
  `request_info` (an approval when the request is a function approval, else a `custom` execution `waiting`; a reply passed
  as `responses=` is `resumed`, or approved / rejected for a function approval response) and `handoff_sent` (a dependency
  link on the target's next invocation, never a parent). Edge dependencies become `links` only when they are unambiguous:
  the target has one incoming edge group and every source of it completed exactly once.

Not captured (marked, never guessed): the failure of a streamed run after it started (left `incomplete`); an agent run inside
a workflow executor is a child of the workflow, not of the executor (executors have no public middleware); workflow
executors have no children of their own; sub-workflows (`WorkflowExecutor`) are one executor; SDK/model retries and
`max_iterations` loops are not retry layers here; a workflow built by `HandoffBuilder`, `GroupChatBuilder` or
`MagenticBuilder` (`agent-framework-orchestrations`, tested at 1.4.2 with core 1.26.0) is reported as a `team` execution
(recognised by its executors' classes, never by name) with the same event mapping; `handoff_sent` and the public
`group_chat` request-sent event become `links` on the target's next responding invocation, never a parent. Nothing here reads a prompt, an argument or a result: only ids, enums, counts and developer-written
agent / executor names."""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
from typing import Any, Mapping, Optional

from context_compiler import embedded as emb
from context_compiler import embedded_exec as xe
from context_compiler import embedded_frameworks as fw
from context_compiler.embedded import Refused

FRAMEWORK = "msaf"  # the framework name in the conversation digest (FM10)
INTEGRATION = "msaf"  # the SUPPORTED / REQUIRES integration name

_TEAM_CLASSES = {
    "agent_framework_orchestrations._handoff.HandoffAgentExecutor",
    "agent_framework_orchestrations._group_chat.GroupChatOrchestrator",
    "agent_framework_orchestrations._group_chat.AgentBasedGroupChatOrchestrator",
    "agent_framework_orchestrations._magentic.MagenticOrchestrator",
}
_ORCHESTRATORS = {c for c in _TEAM_CLASSES if not c.endswith("HandoffAgentExecutor")}


def _qualified(obj: Any) -> set:
    return {f"{k.__module__}.{k.__qualname__}" for k in type(obj).__mro__}


def _is_team(workflow: Any) -> bool:
    """A workflow made by one of the orchestration builders (handoff, group chat, Magentic): decided from the classes of
    its executors (public `Workflow.executors`), so a user's workflow that merely has such a name stays a workflow."""
    try:
        return any(_qualified(x) & _TEAM_CLASSES for x in (getattr(workflow, "executors", None) or {}).values())
    except Exception:  # noqa: BLE001
        return False


def _workflow_attrs() -> bool:
    import inspect
    from agent_framework import Workflow
    return {"edge_groups", "executors"} <= set(inspect.signature(Workflow.__init__).parameters)


def _edge_attrs() -> bool:
    from agent_framework._workflows._edge import EdgeGroup
    return all(hasattr(EdgeGroup, n) for n in ("source_executor_ids", "target_executor_ids"))


#: FM27: what the integration relies on.
REQUIRES = [
    "agent_framework:Agent", "agent_framework:AgentMiddleware", "agent_framework:FunctionMiddleware",
    "agent_framework:AgentContext", "agent_framework:FunctionInvocationContext", "agent_framework:Content",
    "agent_framework:Workflow", "agent_framework:WorkflowEvent", "agent_framework:AgentExecutor",
    "agent_framework:AgentExecutor.agent", "agent_framework:Workflow.run", "agent_framework:AgentSession",
    ("Workflow(edge_groups, executors) attributes", _workflow_attrs),
    ("EdgeGroup.source_executor_ids / target_executor_ids", _edge_attrs),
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
        v = _CLASSES["bound"] = contextvars.ContextVar("cc_msaf_bound", default=None)
    return v


# ---- small helpers ----

def _ident(raw: Any, prefix: str = "id") -> Optional[str]:
    if not isinstance(raw, str) or not raw:
        return None
    return raw if emb.ok_id(raw) else prefix + hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:24]


def _approval_id(raw: Any) -> Optional[str]:
    t = _ident(raw, "rq")
    return None if t is None else "ap_" + hashlib.sha256(t.encode()).hexdigest()[:28]


def _label(name: Any) -> Optional[str]:
    return name if isinstance(name, str) and xe.label_ok(name) else None


@contextlib.contextmanager
def _as_current(exec_id: str):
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
    k = (emb._ACTING.get().run, "msaf_once") + key
    if xe.seen_get(rt, k) is not None:
        return False
    xe.seen_put(rt, k, True)
    return True


def _event(rt: Any, type: str, phase: str, eid: Optional[str], **kw: Any) -> None:
    """One explicit lifecycle fact, counted once per (run, exec, phase); telemetry never changes the run."""
    if eid is None or not _once(rt, eid, phase):
        return
    try:
        rt.exec_event(type, phase, exec_id=eid, **kw)
    except Exception:  # noqa: BLE001
        pass


def _is(c: Any, kind: str) -> bool:
    return getattr(c, "type", None) == kind


async def _check(rt: Any, key: str, require_acting: bool, **attempt: Any) -> "fw.ToolCheck":
    """`fw.acheck_tool` with the attempt's ids passed to `rt.tool_call`: the same verdict and refusal text."""
    if not fw.tool_hooks_enabled():
        return fw.ToolCheck(True, "switched_off")
    try:
        v = await rt.tool_call_async(key, require_acting=require_acting, **attempt)
    except Refused as r:
        return fw.ToolCheck(False, r.code, fw.refusal_for(r), None, r)
    return fw.ToolCheck(True, v.code, None, v) if v.allowed else fw.ToolCheck(False, v.code, fw.refusal_for(v), v)


# ---- the middleware ----

def _middleware_classes() -> tuple:
    got = _CLASSES.get("mw")
    if got is not None:
        return got
    fw.check_requires(INTEGRATION, REQUIRES)
    from agent_framework import AgentMiddleware, FunctionMiddleware
    from agent_framework._middleware import MiddlewareTermination

    class ContextCompilerAgentMiddleware(AgentMiddleware):
        """One `agent` execution per run (streamed or not) and the observed approval lifecycle of it."""

        def __init__(self, rt: Any) -> None:
            self._cc_rt = rt

        async def process(self, context: Any, call_next: Any) -> None:
            rt = self._cc_rt
            responses = [c for m in (context.messages or ()) for c in (getattr(m, "contents", None) or ())
                         if _is(c, "function_approval_response")]
            scope = rt.exec_scope("agent", _label(getattr(context.agent, "name", None)))
            await scope.__aenter__()
            try:
                await call_next()
            except BaseException as exc:
                await scope.__aexit__(type(exc), exc, None)
                raise
            res = context.result
            if getattr(context, "stream", False):
                # a streamed run ends when its final response is built: only then is it `succeeded`. A stream that is
                # abandoned or fails mid-way never reaches the hook and stays unreported (`incomplete` in the tree).
                hook = getattr(res, "with_result_hook", None)
                if hook is None:
                    return

                async def finished(final: Any) -> Any:
                    self._observe(rt, final, responses)
                    await scope.__aexit__(None, None, None)
                    return final
                hook(finished)
                return
            self._observe(rt, res, responses)
            await scope.__aexit__(None, None, None)

        @staticmethod
        def _observe(rt: Any, result: Any, responses: list) -> None:
            try:
                if result is None:
                    return
                for req in getattr(result, "user_input_requests", None) or ():
                    if _is(req, "function_approval_request"):
                        _event(rt, "approval", "requested", _approval_id(getattr(req, "id", None)))
                done = {getattr(c, "call_id", None) for m in (getattr(result, "messages", None) or ())
                        for c in (getattr(m, "contents", None) or ()) if _is(c, "function_result")}
                for resp in responses:
                    call = getattr(resp, "function_call", None)
                    if getattr(call, "call_id", None) not in done:
                        continue  # the framework did not act on it (unbound / unknown): nothing happened
                    eid = _approval_id(getattr(resp, "id", None))
                    if getattr(resp, "approved", None):
                        _event(rt, "approval", "approved", eid)
                        _event(rt, "approval", "resumed", eid)
                    else:
                        _event(rt, "approval", "rejected", eid)
            except Exception:  # noqa: BLE001 - telemetry never changes the run
                pass

    class ContextCompilerFunctionMiddleware(FunctionMiddleware):
        """The tool path: verdict from the core, refusal as the tool's result, attempt reported by outcome."""

        def __init__(self, rt: Any, on_tool_refused: str = "result") -> None:
            if on_tool_refused not in ("result", "raise"):
                raise ValueError("on_tool_refused must be 'result' or 'raise'")
            self._cc_rt = rt
            self._on_refused = on_tool_refused

        async def process(self, context: Any, call_next: Any) -> None:
            rt = self._cc_rt
            bound = _bound_var().get()
            meta = getattr(context, "metadata", None)
            call_id = _ident(meta.get("call_id") if isinstance(meta, Mapping) else None, "tc")
            extra = {"op_id": call_id, "attempt": 1, "call_id": call_id} if call_id else {}
            check = await _check(rt, fw.tool_key(context.function.name), bool(bound and bound.requires_person), **extra)
            if not check.allowed:
                if self._on_refused == "raise":
                    from agent_framework._middleware import MiddlewareFailure
                    raise MiddlewareFailure(check.text or "refused")
                context.result = check.text
                return
            attempt = check.verdict.attempt if check.verdict is not None else None
            if attempt is None:
                await call_next()
                return
            with _as_current(attempt.exec_id):
                try:
                    await call_next()
                except MiddlewareTermination:
                    raise  # a middleware ended the call on purpose: not an outcome, the attempt stays incomplete
                except BaseException as exc:  # noqa: BLE001 - reported, never swallowed
                    attempt.__exit__(type(exc), exc, None)
                    raise
            attempt.succeeded()

    ContextCompilerAgentMiddleware.__module__ = ContextCompilerFunctionMiddleware.__module__ = __name__
    _CLASSES["mw"] = (ContextCompilerAgentMiddleware, ContextCompilerFunctionMiddleware)
    return _CLASSES["mw"]


def middleware(rt: Any, *, on_tool_refused: str = "result") -> list:
    """`[agent middleware, function middleware]` for `rt` (`Agent(middleware=middleware(rt))`). `on_tool_refused`:
    `"result"` (the model gets the refusal text) or `"raise"` (`MiddlewareFailure`: the run fails closed). `rt=None`
    (local mode): `[]`."""
    if rt is None:
        return fw.local_passthrough([], "middleware")
    agent_mw, fn_mw = _middleware_classes()
    return [agent_mw(rt), fn_mw(rt, on_tool_refused)]


def govern_agent(rt: Any, agent: Any, *, on_tool_refused: str = "result") -> Any:
    """Append the two middlewares to `agent` (idempotent; refused when another runtime already governs it) and answer
    `agent`. `rt=None` (local mode): `agent` unchanged."""
    if rt is None:
        return fw.local_passthrough(agent, "govern_agent")
    agent_mw, fn_mw = _middleware_classes()
    current = list(getattr(agent, "middleware", None) or ())
    ours = [m for m in current if isinstance(m, (agent_mw, fn_mw))]
    for m in ours:
        if m._cc_rt is not rt:
            raise fw.refuse(rt, "unsupported_client", 400, "the agent is already governed by another runtime",
                            integration=INTEGRATION)
    if not ours:
        agent.middleware = current + middleware(rt, on_tool_refused=on_tool_refused)
    return agent


def govern_workflow(rt: Any, workflow: Any, *, on_tool_refused: str = "result") -> Any:
    """`govern_agent` for the agent of every `AgentExecutor` of `workflow`; answers `workflow`."""
    if rt is None:
        return fw.local_passthrough(workflow, "govern_workflow")
    fw.check_requires(INTEGRATION, REQUIRES)
    from agent_framework import AgentExecutor
    for ex in workflow.executors.values():
        if isinstance(ex, AgentExecutor):
            govern_agent(rt, ex.agent, on_tool_refused=on_tool_refused)
    return workflow


# ---- workflows: public events -> executions ----

class _WorkflowObserver:
    """Turns one workflow run's public event stream into executions. Pure bookkeeping over event objects."""

    def __init__(self, rt: Any, workflow: Any):
        self.rt = rt
        self.open: dict = {}        # executor id -> list of exec ids of invocations not yet ended (a stack)
        self.done: dict = {}        # executor id -> exec ids of completed invocations
        self.pending_links: dict = {}  # executor id -> exec ids from handoff_sent
        self.failed = False
        self.incoming = self._incoming(workflow)
        try:  # the group-chat / Magentic orchestrators: who may have issued a `group_chat` request
            self.orchestrators = [k for k, x in (getattr(workflow, "executors", None) or {}).items()
                                  if _qualified(x) & _ORCHESTRATORS]
        except Exception:  # noqa: BLE001
            self.orchestrators = []

    @staticmethod
    def _incoming(workflow: Any) -> dict:
        """target executor id -> the source ids of its single incoming edge group's required sources, or None when it has
        several groups (which source fed an invocation is then not known)."""
        groups: dict = {}
        for g in getattr(workflow, "edge_groups", None) or ():
            if type(g).__name__ == "InternalEdgeGroup":
                continue  # the framework's own request/response plumbing, not a dependency between executors
            for t in getattr(g, "target_executor_ids", None) or ():
                groups.setdefault(t, []).append(list(getattr(g, "source_executor_ids", None) or ()))
        return {t: gs[0] for t, gs in groups.items() if len(gs) == 1}

    def _links(self, executor_id: str, consume: bool = True) -> Optional[list]:
        found = list(self.pending_links.pop(executor_id, ()) if consume else self.pending_links.get(executor_id, ()))
        for src in self.incoming.get(executor_id) or ():
            ids = self.done.get(src, [])
            if len(ids) == 1:  # an ambiguous source (0 or several completed invocations) adds no link: never a guess
                found.append(ids[0])
        return list(dict.fromkeys(found)) or None

    def handle(self, ev: Any) -> None:
        try:
            self._handle(ev)
        except Exception:  # noqa: BLE001 - telemetry never changes the run
            pass

    def _handle(self, ev: Any) -> None:
        rt, kind = self.rt, getattr(ev, "type", None)
        eid_of = getattr(ev, "executor_id", None)
        if kind == "executor_invoked" and isinstance(eid_of, str):
            import uuid
            exec_id = uuid.uuid4().hex
            self.open.setdefault(eid_of, []).append(exec_id)
            # a handoff / group-chat request is answered by the invocation that has to respond; the broadcast copies the
            # orchestrations deliver first (`should_respond` False) are not it and keep the pending link
            if getattr(getattr(ev, "data", None), "should_respond", None) is False:
                links = self._links(eid_of, consume=False)
            else:
                links = self._links(eid_of)
            rt.exec_event("custom", "started", exec_id=exec_id, label=_label(eid_of), links=links)
        elif kind in ("executor_completed", "executor_failed") and isinstance(eid_of, str):
            stack = self.open.get(eid_of) or []
            if not stack:
                return
            exec_id = stack.pop(0)
            if kind == "executor_completed":
                self.done.setdefault(eid_of, []).append(exec_id)
                rt.exec_event("custom", "succeeded", exec_id=exec_id, label=_label(eid_of))
            else:
                name = getattr(getattr(ev, "details", None), "error_type", None)
                rt.exec_event("custom", "failed", exec_id=exec_id, label=_label(eid_of),
                              error=xe._NAMES.get(name, "other") if isinstance(name, str) else "other")
        elif kind == "request_info":
            rid = getattr(ev, "request_id", None)
            if _is(getattr(ev, "data", None), "function_approval_request"):
                _event(rt, "approval", "requested", _approval_id(rid))
            else:
                _event(rt, "custom", "waiting", _approval_id(rid), label="request_info")
        elif kind == "handoff_sent":
            data = getattr(ev, "data", None)
            src, tgt = getattr(data, "source", None), getattr(data, "target", None)
            if isinstance(src, str) and isinstance(tgt, str):
                last = (self.open.get(src) or self.done.get(src) or [None])[-1]
                if last:
                    self.pending_links.setdefault(tgt, []).append(last)
        elif kind == "group_chat" and type(getattr(ev, "data", None)).__name__ == "GroupChatRequestSentEvent":
            # the orchestrator asked a participant to speak: the participant's responding invocation is linked to the
            # orchestrator invocation that is open right now (exactly one, else the link is not known and not guessed)
            target = getattr(ev.data, "participant_name", None)
            live = [self.open[o][-1] for o in self.orchestrators if self.open.get(o)]
            if isinstance(target, str) and len(live) == 1:
                self.pending_links.setdefault(target, []).append(live[0])
        elif kind == "failed":
            self.failed = True

    def finish(self) -> None:
        for eid_of, stack in self.open.items():
            for exec_id in stack:
                try:
                    self.rt.exec_event("custom", "incomplete", exec_id=exec_id, label=_label(eid_of))
                except Exception:  # noqa: BLE001
                    pass

    def responses(self, responses: Any) -> None:
        """Replies handed to `run(responses=...)`: reported as resumed / approved / rejected (unverified, observe only)."""
        for rid, value in (responses or {}).items():
            eid = _approval_id(rid)
            if _is(value, "function_approval_response"):
                if getattr(value, "approved", None):
                    _event(self.rt, "approval", "approved", eid)
                    _event(self.rt, "approval", "resumed", eid)
                else:
                    _event(self.rt, "approval", "rejected", eid)
            else:
                _event(self.rt, "custom", "resumed", eid, label="request_info")


# ---- the runner ----

def _context_binding(ctx: Any) -> Optional[Mapping]:
    got = ctx.get("cc") if isinstance(ctx, Mapping) else getattr(ctx, "cc", None)
    if got is not None and not isinstance(got, Mapping):
        raise TypeError("context['cc'] must be a mapping (user_token, project, conversation, thread)")
    return got


def _thread_of(session: Any) -> Optional[str]:
    sid = getattr(session, "session_id", None)
    return sid if isinstance(sid, str) and sid else None


class _CcRunner:
    """`Agent.run` and `Workflow.run` under the embedded runtime: `(rt, target, input, *, user_token=None, project=None,
    conversation=None, **kwargs)`. `rt=None` (local mode): the plain call."""

    async def run(self, rt: Any, agent: Any, messages: Any = None, *, user_token: Optional[str] = None,
                  project: Optional[str] = None, conversation: Optional[str] = None,
                  on_tool_refused: str = "result", **kw: Any) -> Any:
        if rt is None:
            return await agent.run(messages, **kw)
        govern_agent(rt, agent, on_tool_refused=on_tool_refused)
        binding = fw.Binding(user_token=user_token, project=project, conversation=conversation,
                             thread=_thread_of(kw.get("session"))).resolve(None)
        var = _bound_var()
        async with binding.ascope(rt, FRAMEWORK, fw.new_run_id()):
            tok = var.set(_Bound(binding.user_token is not None))
            try:
                return await agent.run(messages, **kw)
            finally:
                var.reset(tok)

    async def run_workflow(self, rt: Any, workflow: Any, message: Any = None, *, user_token: Optional[str] = None,
                           project: Optional[str] = None, conversation: Optional[str] = None,
                           on_tool_refused: str = "result", **kw: Any) -> Any:
        """Run `workflow` (`message` and `responses=` as `Workflow.run` takes them) and answer its result; the executions
        are reported while the event stream is consumed. `stream=` is not accepted: the run is streamed internally."""
        if "stream" in kw:
            raise TypeError("run_workflow streams internally; use observe_workflow to consume the events yourself")
        if rt is None:
            return await workflow.run(message, **kw)
        stream = self.observe_workflow(rt, workflow, message, user_token=user_token, project=project,
                                       conversation=conversation, on_tool_refused=on_tool_refused, **kw)
        async for _ in stream:
            pass
        return stream.result

    def observe_workflow(self, rt: Any, workflow: Any, message: Any = None, *, user_token: Optional[str] = None,
                         project: Optional[str] = None, conversation: Optional[str] = None,
                         on_tool_refused: str = "result", **kw: Any) -> "_ObservedStream":
        """An async iterator of the workflow's own events (unchanged) that reports the executions as they pass;
        `.result` is the final `WorkflowRunResult` once it is exhausted."""
        if rt is None:
            raise TypeError("observe_workflow needs a runtime; in local mode call workflow.run(..., stream=True)")
        govern_workflow(rt, workflow, on_tool_refused=on_tool_refused)
        return _ObservedStream(rt, workflow, message, kw,
                               fw.Binding(user_token=user_token, project=project, conversation=conversation))


def _reset(var: Any, tok: Any) -> None:
    try:
        var.reset(tok)
    except ValueError:
        pass


class _ObservedStream:
    def __init__(self, rt: Any, workflow: Any, message: Any, kw: dict, binding: Any):
        self._rt, self._wf, self._msg, self._kw, self._binding = rt, workflow, message, kw, binding
        self._it: Any = None
        self._obs: Optional[_WorkflowObserver] = None
        self._stack: Optional[contextlib.AsyncExitStack] = None
        self._first = True
        self.result: Any = None

    def __aiter__(self) -> "_ObservedStream":
        return self

    async def _open(self) -> None:
        rt = self._rt
        self._stack = contextlib.AsyncExitStack()
        await self._stack.enter_async_context(self._binding.ascope(rt, FRAMEWORK, fw.new_run_id()))
        var = _bound_var()
        tok = var.set(_Bound(self._binding.user_token is not None))
        self._stack.callback(lambda: _reset(var, tok))
        await self._stack.enter_async_context(rt.exec_scope("team" if _is_team(self._wf) else "workflow",
                                                                  _label(getattr(self._wf, "name", None))))
        self._obs = _WorkflowObserver(rt, self._wf)
        self._stream = self._wf.run(self._msg, stream=True, **self._kw)
        self._it = self._stream.__aiter__()

    async def __anext__(self) -> Any:
        if self._stack is None:
            await self._open()
        try:
            ev = await self._it.__anext__()
        except StopAsyncIteration:
            await self._close(None)
            raise
        except BaseException as exc:
            await self._close(exc)
            raise
        if self._first:
            self._first = False
            self._obs.responses(self._kw.get("responses"))
        self._obs.handle(ev)
        return ev

    async def _close(self, exc: Optional[BaseException]) -> None:
        stack, self._stack = self._stack, None
        if stack is None:
            return
        if exc is None:
            try:
                self.result = await self._stream.get_final_response()
            except Exception as e:  # noqa: BLE001
                exc = e
        self._obs.finish()
        if exc is None and self._obs.failed:
            exc = RuntimeError("workflow failed")
            await stack.__aexit__(type(exc), exc, None)
            return
        await stack.__aexit__(type(exc) if exc else None, exc, None)

    async def aclose(self) -> None:
        await self._close(GeneratorExit())


cc_runner = _CcRunner()
