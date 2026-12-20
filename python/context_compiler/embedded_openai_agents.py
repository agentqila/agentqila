"""Governed OpenAI Agents SDK (Python) on the embedded runtime (C3 R5, FM19; plan 2026-10-24 Task 6).

    import agents
    from context_compiler.embedded import Runtime
    from context_compiler.embedded_openai_agents import GovernedModelProvider, cc_runner, govern_agent

    agents.set_default_openai_api("chat_completions")        # the process default must not be Responses (see below)
    rt = Runtime.from_env()                                  # None in local mode: every helper hands its object back
    agent = govern_agent(rt, Agent(name="a", model="gpt-4o", tools=[...], handoffs=[...]))
    result = await cc_runner.run(rt, agent, "hello", user_token=tok, conversation=None)

What each piece does (it decides nothing; verdicts come from the Rust core):

- `GovernedModelProvider(rt, client=None)`: an Agents `ModelProvider` whose models are `OpenAIChatCompletionsModel`s over
  an `rt.wrap`'d `AsyncOpenAI` (the given one, else one built from the environment on first use), FM2. It never builds a
  Responses model, and refuses model names routed to other libraries (`litellm/`, `any-llm/`).
- `govern_agent(rt, agent)`: walks the agent graph once (handoffs, `as_tool` agents; cycle-safe), refuses what the runtime
  cannot govern (`unsupported_client`: Responses models, hosted / non-function tools, a Responses or websocket process
  default; `model_ungoverned`: a model that is not this runtime's provider's), and only then appends a
  `tool_input_guardrail` to every `FunctionTool` and every MCP server's `tool_input_guardrails` (FM5, FM7). Idempotent.
- `cc_runner.run / run_sync / run_streamed(rt, agent, input, *, user_token, project, conversation, **kw)`: thin over
  `Runner`. Each call governs the agent again (a tool or model added since is caught), mints a run id, enters the run
  binding (person, project, run, the conversation: an explicit one, else the digest of `session.session_id` /
  `conversation_id`, FM10, FM11), forces `run_config.model_provider` to this runtime's provider and sets
  `tool_execution.pre_approval_tool_input_guardrails=True`, so a call awaiting approval is checked before and after the
  approval. A per-run binding mapping may be handed in as `context["cc"]`.

The tool guardrail refuses a call (FM7) with `ToolGuardrailFunctionOutput.reject_content(REFUSAL_TEXT)` (or, with
`on_tool_refused="raise"`, `raise_exception`: `ToolInputGuardrailTripwireTriggered`), and also when the run's
`run_config.model_provider` is not this runtime's: a run that did not go through `cc_runner` cannot have its model calls
governed, so its tools do not run either. Handoffs have no execute hook (FM24)."""
from __future__ import annotations

import contextlib
import dataclasses
import inspect
import threading
import weakref
from typing import Any, Callable, Mapping, Optional

from context_compiler import embedded as emb
from context_compiler import embedded_frameworks as fw
from context_compiler.embedded import Refused
from context_compiler.embedded_exec_observe import observed_event

FRAMEWORK = "openai-agents"  # the framework name in the conversation digest (FM10)
INTEGRATION = "openai-agents"  # the SUPPORTED / REQUIRES integration name

_FOREIGN_PREFIXES = ("litellm/", "any-llm/", "anyllm/")


def _run_config_fields() -> bool:
    from agents import RunConfig, ToolExecutionConfig
    return ("tool_execution" in {f.name for f in dataclasses.fields(RunConfig)}
            and "pre_approval_tool_input_guardrails" in {f.name for f in dataclasses.fields(ToolExecutionConfig)})


def _chat_model_takes_client() -> bool:
    from agents import OpenAIChatCompletionsModel
    return "openai_client" in inspect.signature(OpenAIChatCompletionsModel.__init__).parameters


def _mcp_guardrails() -> bool:
    from agents.mcp import MCPServerStdio
    return "tool_input_guardrails" in inspect.signature(MCPServerStdio.__init__).parameters


def _handoff_ref() -> bool:
    from agents import Handoff
    return "_agent_ref" in {f.name for f in dataclasses.fields(Handoff)}


def _defaults() -> bool:
    from agents.models import _openai_shared as s
    return all(hasattr(s, n) for n in ("get_use_responses_by_default", "get_default_openai_responses_transport"))


#: FM27 (step 0): what the integration relies on.
REQUIRES = [
    "agents:ModelProvider", "agents:Runner", "agents:RunConfig", "agents:FunctionTool", "agents:Handoff",
    "agents:OpenAIChatCompletionsModel", "agents:OpenAIResponsesModel", "agents:tool_input_guardrail",
    "agents:ToolGuardrailFunctionOutput.reject_content", "agents:ToolGuardrailFunctionOutput.raise_exception",
    "agents:ToolExecutionConfig", "agents.mcp:MCPServer",
    ("OpenAIChatCompletionsModel(openai_client=)", _chat_model_takes_client),
    ("RunConfig.tool_execution / ToolExecutionConfig(pre_approval_tool_input_guardrails=)", _run_config_fields),
    ("MCP servers accept tool_input_guardrails", _mcp_guardrails),
    ("Handoff._agent_ref", _handoff_ref),
    ("agents.models._openai_shared default getters", _defaults),
    # execution lifecycle (public hooks; see the section below)
    "agents:AgentHooks", "agents.exceptions:InputGuardrailTripwireTriggered",
    "agents.exceptions:OutputGuardrailTripwireTriggered", "agents.tool:default_tool_error_function",
    "agents.tool:default_tool_timeout_error_message", "agents.tool:resolve_function_tool_failure_error_function",
    "agents.tool:set_function_tool_failure_error_function", "agents:RunState", "agents:RunState.get_interruptions",
    "agents:RunState.to_json", "agents.result:RunResultStreaming.run_loop_task",
    ("ToolInputGuardrailData carries the agent", lambda: "agent" in {
        f.name for f in dataclasses.fields(__import__("agents.tool_guardrails", fromlist=["x"]).ToolInputGuardrailData)}),
]

_CLASSES: dict = {}
_PROVIDERS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


class _Bound:
    """What the tool guardrail needs to know about the enclosing `cc_runner` call."""
    __slots__ = ("requires_person",)

    def __init__(self, requires_person: bool):
        self.requires_person = requires_person


def _bound_var() -> Any:
    import contextvars
    v = _CLASSES.get("bound")
    if v is None:
        v = _CLASSES["bound"] = contextvars.ContextVar("cc_openai_agents_bound", default=None)
    return v


# ---- the provider ----

def _classes() -> tuple:
    """(GovernedChatModel, GovernedModelProvider), built on first use: the SDK is imported only then (FM26)."""
    got = _CLASSES.get("classes")
    if got is not None:
        return got
    fw.check_requires(INTEGRATION, REQUIRES)
    from agents import ModelProvider, OpenAIChatCompletionsModel

    class GovernedChatModel(OpenAIChatCompletionsModel):
        """A chat-completions model made by a `GovernedModelProvider`; `_cc_rt` is the runtime that governs its client."""
        _cc_rt: Any = None

        async def get_response(self, *a: Any, **kw: Any) -> Any:
            with _under(_model_parent()):  # the model_call event of this request is a child of the one open agent
                return await super().get_response(*a, **kw)

        async def stream_response(self, *a: Any, **kw: Any) -> Any:
            it = super().stream_response(*a, **kw).__aiter__()
            with _under(_model_parent()):  # the request is sent (and recorded) when the first event is awaited
                try:
                    first = await it.__anext__()
                except StopAsyncIteration:
                    return
            yield first
            async for ev in it:
                yield ev

    class GovernedModelProvider(ModelProvider):
        """Models for the Agents SDK that send through `rt` (FM2, FM19): `OpenAIChatCompletionsModel` over an
        `rt.wrap`'d `AsyncOpenAI` (`client`, else one made from the environment when first needed). `rt=None` (local
        mode): the same models over the ungoverned client."""

        def __init__(self, rt: Any, client: Any = None) -> None:
            self.rt = rt
            self._client = None
            self._require = False
            if client is not None:
                self._client = self._adopt(client)

        def _adopt(self, client: Any) -> Any:
            import openai
            if not isinstance(client, openai.AsyncOpenAI):
                raise fw.refuse(self.rt, "unsupported_client", 400,
                                f"{type(client).__name__} is not an openai.AsyncOpenAI; the Agents chat-completions "
                                "model needs an async client", integration=INTEGRATION)
            if self.rt is None:
                return client
            from context_compiler import embedded_clients
            owner = embedded_clients.governed_by(client)
            if owner is None:
                fw.wrap_client(self.rt, client, require_acting=self._require)
            elif owner is not self.rt:
                raise fw.refuse(self.rt, "model_ungoverned", 400, "the client is governed by another runtime",
                                integration=INTEGRATION)
            elif self._require:
                _latch(client)
            return client

        @property
        def client(self) -> Any:
            """The governed `AsyncOpenAI` (made on first use)."""
            if self._client is None:
                import openai
                self._client = self._adopt(openai.AsyncOpenAI())
            return self._client

        def require_person(self) -> None:
            """Latch `require_acting` on the client (it only ever turns on, as `rt.wrap(require_acting=True)`)."""
            self._require = True
            if self._client is not None and self.rt is not None:
                _latch(self._client)

        def get_model(self, model_name: Optional[str]) -> Any:
            name = check_model_name(self.rt, model_name, self._client)
            model = GovernedChatModel(model=name, openai_client=self.client)
            model._cc_rt = self.rt
            return model

        async def aclose(self) -> None:
            if self._client is not None:
                await self._client.close()

    GovernedModelProvider.__module__ = GovernedChatModel.__module__ = __name__
    _CLASSES["classes"] = (GovernedChatModel, GovernedModelProvider)
    return _CLASSES["classes"]


def __getattr__(name: str) -> Any:
    if name == "GovernedModelProvider":
        return _classes()[1]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _latch(client: Any) -> None:
    adapter = getattr(getattr(client, "_client", None), "_cc_embedded", None)
    if adapter is not None:
        adapter.require_acting = True


def check_model_name(rt: Any, name: Optional[str], client: Any = None) -> str:
    """The model name the provider sends: None is the Agents default, `openai/x` is `x`; names routed to other libraries
    (`litellm/`, `any-llm/`) are refused `unsupported_client` (shaped as the OpenAI SDK's error when a client is at hand)."""
    if name is None:
        from agents.models.default_models import get_default_model
        return get_default_model()
    if not isinstance(name, str) or not name:
        raise TypeError("model name must be a non-empty string")
    if name.lower().startswith(_FOREIGN_PREFIXES):
        r = fw.refuse(rt, "unsupported_client", 400, "the model name is routed to a library the embedded runtime "
                      "does not govern; use an OpenAI chat-completions model name", integration=INTEGRATION)
        raise fw.as_sdk_error(r, "openai", client)
    return name[len("openai/"):] if name.startswith("openai/") else name


def _model_parent() -> Optional[str]:
    flow = _flow_var().get()
    return flow.sole_open() if flow is not None and not flow.closed else None


def _default_provider(rt: Any) -> Any:
    prov = _PROVIDERS.get(rt)
    if prov is None:
        prov = _PROVIDERS[rt] = _classes()[1](rt)
    return prov


# ---- execution lifecycle (auto-instrumentation phase 3: OpenAI Agents SDK) ----
#
# Public hooks only: `Agent.hooks` (`AgentHooks.on_start / on_end / on_handoff / on_tool_end`), installed on every agent
# `govern_agent` reaches (the developer's own hooks keep running, ours wrap them); the tool input guardrail the runtime
# already installs (it gets `data.agent`, `ToolContext.tool_call_id`); the exceptions `Runner` raises. What each reports:
#   - `cc_runner.run / run_sync / run_streamed`: one `workflow` exec for the run (the root);
#   - `on_start` / `on_end`: an `agent` exec per agent turn-set, a child of the run's workflow;
#   - `on_handoff(agent=target, source=...)`: the source agent ends (the SDK never calls its `on_end`) and the target
#     starts with `links=[source]`: a dependency link, NOT a parent guess; the target's parent is the source's parent;
#   - tool attempts: the guardrail's `rt.tool_call(..., op_id, attempt, call_id)` handle (denied never starts), parent =
#     the agent in `data.agent`; `on_tool_end` reports succeeded (or failed when the result is the SDK's own default
#     failure or timeout message); a developer's own `failure_error_function` / `timeout_error_function` is wrapped by
#     `govern_agent` (the developer's runs unchanged, its message is what the model gets) and records the attempt failed;
#   - a call that stops the run for approval (`result.interruptions`): an `approval` `requested` under its tool attempt,
#     the attempt `waiting`; a run started from a `RunState` reports `approved` + `resumed` / `rejected` for the calls
#     that were waiting, from `RunState.get_interruptions()` / `to_json()` (ids only), once per call, observed only;
#   - a model call: its `model_call` event (the core's) is parented to the run's one open agent; with several open
#     (an `as_tool` agent running inside another) the parent stays the workflow: unknown is partial, never guessed;
#   - an `as_tool` agent: under the tool attempt whose `ToolContext.tool_call_id` the guardrail saw for that agent when
#     exactly one call of it is in flight (several at once: the workflow, partial);
#   - input / output guardrail trips: a `custom` exec in phase `denied` under the agent, the run fails `refused`.
# The SDK offers no hook for a run that raises: `cc_runner` closes what is still open from the exception it sees
# (failed / cancelled / timed_out by type; the message is never read). A streamed run is closed from the result's public
# `run_loop_task` (done callback) and `stream_events()` (wrapped on the result). Contextvars set inside SDK hooks do not reach
# tool bodies or model calls (the SDK runs them in other tasks), so nothing here relies on that.
# Content-free: agent names are the developer's labels; no inputs, outputs, arguments or error text are read.

_FLOW: Any = None


def _flow_var() -> Any:
    global _FLOW
    if _FLOW is None:
        import contextvars
        _FLOW = contextvars.ContextVar("cc_openai_agents_flow", default=None)
    return _FLOW


class _Open:
    __slots__ = ("exec_id", "parent", "t0")

    def __init__(self, exec_id: str, parent: Optional[str], t0: float):
        self.exec_id, self.parent, self.t0 = exec_id, parent, t0


class _Flow:
    """The execution tree of one `cc_runner` call."""

    def __init__(self, rt: Any, run: Optional[str], user_token: Optional[str], project: Optional[str], mode: str):
        import uuid
        self.rt, self.run, self.user_token, self.project, self.mode = rt, run, user_token, project, mode
        self.root = uuid.uuid4().hex
        self.t0 = rt._clock()
        self.lock = threading.Lock()
        self.open: dict = {}       # id(agent) -> [_Open]
        self.order: list = []      # open execs, in the order they started
        self.tools: dict = {}      # tool_call_id -> ToolAttempt
        self.handoff: dict = {}    # id(target agent) -> (source exec, source's parent)
        self.nested: dict = {}     # id(as_tool agent) -> [tool_call_id] of the calls running it
        self.closed = False

    def emit(self, type: str, phase: str, **kw: Any) -> Optional[str]:
        """One lifecycle event under this run's identity; never raises."""
        try:
            with self.rt.acting_as(user_token=self.user_token, project=self.project, run=self.run):
                return observed_event(self.rt, type, phase, **kw)
        except Exception:  # noqa: BLE001 - telemetry never changes the application
            return None

    def started(self, agent: Any, handoff_target: bool = False, context: Any = None) -> None:
        import uuid
        with self.lock:
            link = self.handoff.pop(id(agent), None)
            parent = link[1] if link else self.root
            # an `as_tool` agent runs inside a tool call whose `ToolContext.tool_call_id` the tool guardrail saw for this
            # very agent: with exactly one such call in flight it belongs under that tool attempt; with none (or several
            # of the same agent at once) the parent stays the workflow, unknown is partial, never guessed
            calls = self.nested.get(id(agent)) if link is None else None
            att = self.tools.get(calls[0]) if calls and len(calls) == 1 else None
            if att is not None and att.allowed:
                parent = att.exec_id
            eid = uuid.uuid4().hex
            self.open.setdefault(id(agent), []).append(_Open(eid, parent, self.rt._clock()))
            self.order.append(eid)
        name = getattr(agent, "name", None)
        from context_compiler import embedded_exec as xe
        self.emit("agent", "started", exec_id=eid, parent=parent, label=name if xe.label_ok(name) else None,
                  links=[link[0]] if link else None)

    def _pop(self, agent: Any) -> Optional[_Open]:
        with self.lock:
            stack = self.open.get(id(agent))
            if not stack:
                return None
            a = stack.pop()
            if not stack:
                self.open.pop(id(agent), None)
            if a.exec_id in self.order:
                self.order.remove(a.exec_id)
            return a

    def ended(self, agent: Any, phase: str = "succeeded", error: Any = None) -> Optional[_Open]:
        a = self._pop(agent)
        if a is None:
            return None
        self.emit("agent", phase, exec_id=a.exec_id, parent=a.parent, error=error,
                  duration_ms=max(0, int((self.rt._clock() - a.t0) * 1000)))
        return a

    def approval(self, phase: str, cid: str, parent: Optional[str]) -> None:
        """An approval fact the SDK showed (`requested` / `approved` / `rejected` / `resumed`), observed, never decided.
        One approval exec per tool call (its id is derived from the call id, so a resume in another run continues the
        one the request opened); each `(phase, call)` is reported once, replays included."""
        import uuid
        from context_compiler import embedded_exec as xe
        key = ("oa-approval", phase, cid)
        if xe.seen_get(self.rt, key) is not None:
            return
        xe.seen_put(self.rt, key, True)
        eid = uuid.uuid5(uuid.NAMESPACE_URL, "openai-agents-approval|" + cid).hex
        if phase == "requested" and parent:
            xe.seen_put(self.rt, ("oa-approval-parent", cid), parent)
        try:
            with self.rt.acting_as(user_token=self.user_token, project=self.project, run=self.run):
                xe.emit(self.rt, emb._ACTING.get(), {"exec_id": eid, "type": "approval", "phase": phase,
                                                     "basis": "observed", "parent_exec_id": parent, "request_id": cid})
        except Exception:  # noqa: BLE001 - telemetry never changes the application
            pass

    def observe_interruptions(self, result: Any) -> None:
        """A run that ended waiting for approval (`result.interruptions`, public): each call waiting is an approval
        `requested` under its tool attempt, and that attempt is `waiting`, not a call that is still running."""
        from context_compiler import embedded_exec as xe
        try:
            items = list(getattr(result, "interruptions", None) or ())
        except Exception:  # noqa: BLE001
            return
        for item in items:
            cid = _cid(getattr(item, "call_id", None))
            if cid is None:
                continue
            with self.lock:
                att = self.tools.get(cid)
            self.approval("requested", cid, att.exec_id if att is not None else self.root)
            if att is not None and att.allowed:
                try:
                    with self.rt._lock:
                        waiting = att._done is None
                        if waiting:
                            att._done = "waiting"
                    if waiting:
                        xe.emit(self.rt, att._acting, {**att._base, "phase": "waiting"})
                except Exception:  # noqa: BLE001
                    pass

    def observe_resume(self, state: Any) -> None:
        """The run starts from a `RunState` the person decided on: `approved` (+ `resumed`) or `rejected` for each call
        that was waiting, read from the state's public `get_interruptions()` and `to_json()` decisions (ids only; no
        arguments or messages are read). A decision the state does not hold is not guessed."""
        try:
            pending = [_cid(getattr(i, "call_id", None)) for i in state.get_interruptions()]
            data = state.to_json()
            approved, rejected = set(), set()
            ctx_ = data.get("context") if isinstance(data, dict) else None
            for entry in (ctx_.get("function_tool_approvals") or ()) if isinstance(ctx_, dict) else ():
                dec = entry.get("decision") or {}
                for src, dst in (("approved", approved), ("rejected", rejected)):
                    v = dec.get(src)
                    if isinstance(v, (list, tuple, set)):
                        dst.update(_cid(x) for x in v if isinstance(x, str))
        except Exception:  # noqa: BLE001
            return
        from context_compiler import embedded_exec as xe
        for cid in pending:
            if cid is None:
                continue
            parent = xe.seen_get(self.rt, ("oa-approval-parent", cid)) or self.root
            if cid in rejected:
                self.approval("rejected", cid, parent)
            elif cid in approved:
                self.approval("approved", cid, parent)
                self.approval("resumed", cid, parent)

    def handed_off(self, target: Any, source: Any) -> None:
        a = self.ended(source)
        if a is not None:
            with self.lock:
                self.handoff[id(target)] = (a.exec_id, a.parent)

    def agent_exec(self, agent: Any) -> Optional[str]:
        with self.lock:
            stack = self.open.get(id(agent))
            return stack[-1].exec_id if stack else None

    def sole_open(self) -> Optional[str]:
        with self.lock:
            return self.order[0] if len(self.order) == 1 else None

    def close(self, exc: Optional[BaseException], tripped: bool = False) -> None:
        """The run is over: close what is open. Without an exception what is still open stays `incomplete` (the SDK
        gave no end); with one, the exception's class says how it ended."""
        from context_compiler import embedded_exec as xe
        with self.lock:
            if self.closed:
                return
            self.closed = True
            leftovers = [(a, ag) for ag, stack in self.open.items() for a in stack]
            tools = list(self.tools.values())
            self.open.clear()
            self.order.clear()
            self.tools.clear()
        if exc is None:
            phase, ec = "succeeded", None
        elif tripped:
            phase, ec = "failed", "refused"
        else:
            phase, ec = xe.classify_exit(exc)
        for a, _ in leftovers:
            self.emit("agent", phase if exc is not None else "incomplete", exec_id=a.exec_id, parent=a.parent,
                      error=ec, duration_ms=max(0, int((self.rt._clock() - a.t0) * 1000)))
        for h in tools:
            if exc is not None:
                _end_attempt(h, phase)
        self.emit("workflow", phase, exec_id=self.root, error=ec,
                  duration_ms=max(0, int((self.rt._clock() - self.t0) * 1000)))


def _end_attempt(handle: Any, phase: str) -> None:
    try:
        if phase == "cancelled":
            handle.cancelled()
        elif phase == "timed_out":
            handle.timed_out()
        else:
            handle.failed()
    except Exception:  # noqa: BLE001
        pass


def _tripwires() -> tuple:
    from agents.exceptions import InputGuardrailTripwireTriggered, OutputGuardrailTripwireTriggered
    return InputGuardrailTripwireTriggered, OutputGuardrailTripwireTriggered


@contextlib.contextmanager
def _under(exec_id: Optional[str]):
    """The current execution is `exec_id` for the block."""
    if exec_id is None:
        yield
        return
    token = emb._ACTING.set(dataclasses.replace(emb._ACTING.get(), exec=exec_id))
    try:
        yield
    finally:
        try:
            emb._ACTING.reset(token)
        except ValueError:
            pass


def _open_flow(rt: Any, agent: Any, mode: str, binding: Any) -> Any:
    """Start the run's workflow exec. Inside the binding scope (the run id is the scope's)."""
    from context_compiler import embedded_exec as xe
    cur = emb._ACTING.get()
    flow = _Flow(rt, cur.run, binding.user_token, binding.project, mode)
    name = getattr(agent, "name", None)
    flow.emit("workflow", "started", exec_id=flow.root, label=name if xe.label_ok(name) else None)
    return flow


def _flow_error(flow: Any, exc: BaseException) -> None:
    """A guardrail tripwire is a denial: a `denied` exec under the innermost open agent; the run then fails `refused`."""
    try:
        if isinstance(exc, _tripwires()):
            kind = "input guardrail" if type(exc).__name__.startswith("Input") else "output guardrail"
            with flow.lock:
                parent = flow.order[-1] if flow.order else flow.root
            flow.emit("custom", "denied", parent=parent, label=kind)
    except Exception:  # noqa: BLE001
        pass


def _hooks_class() -> Any:
    got = _CLASSES.get("hooks")
    if got is not None:
        return got
    from agents import AgentHooks
    from agents.tool import default_tool_error_function, default_tool_timeout_error_message

    def flow_of(rt: Any) -> Any:
        flow = _flow_var().get()
        return flow if flow is not None and flow.rt is rt and not flow.closed else None

    class GovernedAgentHooks(AgentHooks):
        """`Agent.hooks` that reports the agent's lifecycle to the runtime, then runs the developer's own hooks."""

        def __init__(self, rt: Any, inner: Any = None) -> None:
            self._cc_rt, self._inner = rt, inner

        async def _pass(self, name: str, *a: Any, **kw: Any) -> None:
            if self._inner is not None:
                await getattr(self._inner, name)(*a, **kw)

        def _do(self, fn: Callable) -> None:
            try:
                flow = flow_of(self._cc_rt)
                if flow is not None:
                    fn(flow)
            except Exception:  # noqa: BLE001 - telemetry never changes the application
                pass

        async def on_start(self, context: Any, agent: Any) -> None:
            self._do(lambda f: f.started(agent, context=context))
            await self._pass("on_start", context, agent)

        async def on_end(self, context: Any, agent: Any, output: Any) -> None:
            def end(f: Any) -> None:
                f.ended(agent)
                if f.mode == "stream" and not f.order:
                    f.close(None)
            self._do(end)
            await self._pass("on_end", context, agent, output)

        async def on_handoff(self, context: Any, agent: Any, source: Any) -> None:
            self._do(lambda f: f.handed_off(agent, source))
            await self._pass("on_handoff", context, agent, source)

        async def on_tool_start(self, context: Any, agent: Any, tool: Any) -> None:
            await self._pass("on_tool_start", context, agent, tool)

        async def on_tool_end(self, context: Any, agent: Any, tool: Any, result: Any) -> None:
            def end(f: Any) -> None:
                with f.lock:
                    for ids in f.nested.values():
                        cid = _cid(getattr(context, "tool_call_id", None))
                        if cid in ids:
                            ids.remove(cid)
                h = f.tools.pop(_cid(getattr(context, "tool_call_id", None)), None)
                if h is None:
                    return
                try:  # the SDK's own fixed failure message: a swallowed exception is still a failure
                    failed = isinstance(result, str) and (
                        result == default_tool_error_function(context, Exception())
                        or (getattr(tool, "timeout_seconds", None) is not None
                            and getattr(tool, "timeout_behavior", None) == "error_as_result"
                            and getattr(tool, "timeout_error_function", None) is None
                            and result == default_tool_timeout_error_message(
                                tool_name=tool.name, timeout_seconds=tool.timeout_seconds)))
                except Exception:  # noqa: BLE001
                    failed = False
                h.failed() if failed else h.succeeded()
            self._do(end)
            await self._pass("on_tool_end", context, agent, tool, result)

        async def on_llm_start(self, context: Any, agent: Any, system_prompt: Any, input_items: Any) -> None:
            await self._pass("on_llm_start", context, agent, system_prompt, input_items)

        async def on_llm_end(self, context: Any, agent: Any, response: Any) -> None:
            await self._pass("on_llm_end", context, agent, response)

    GovernedAgentHooks.__module__ = __name__
    _CLASSES["hooks"] = GovernedAgentHooks
    return GovernedAgentHooks


def _install_hooks(rt: Any, agents_: list) -> None:
    cls = _hooks_class()
    for a in agents_:
        h = a.hooks
        if isinstance(h, cls):
            continue
        a.hooks = cls(rt, h)


# ---- tools ----

def _guardrail(rt: Any, server: Optional[str], on_tool_refused: str, nested_agent: Any = None) -> Any:
    """The tool input guardrail of `rt` (for MCP server `server`, else for function tools): asks the core whether the
    tool may run now (FM5) and answers the refusal in the SDK's own mechanism (FM7)."""
    from agents import ToolGuardrailFunctionOutput, tool_input_guardrail
    GovernedModelProvider = _classes()[1]

    async def context_compiler_tool_check(data: Any) -> Any:
        ctx = data.context
        key = fw.tool_key(ctx.tool_name, server)
        provider = getattr(getattr(ctx, "run_config", None), "model_provider", None)
        if fw.wrap_models_enabled() and not (isinstance(provider, GovernedModelProvider) and provider.rt is rt):
            # a run that did not go through cc_runner (or a nested run with its own config): its model calls are not
            # governed, so its tools do not run (FM3)
            code, text, err = "model_ungoverned", fw.refusal_for("model_ungoverned"), None
        else:
            bound = _bound_var().get()
            flow = _flow_var().get()
            flow = flow if flow is not None and flow.rt is rt and not flow.closed else None
            ids = _tool_ids(ctx)
            with _under(flow.agent_exec(getattr(data, "agent", None)) if flow is not None else None):
                check = await _acheck(rt, key, bool(bound and bound.requires_person), ids)
            if check.allowed and flow is not None and check.verdict is not None and check.verdict.attempt is not None \
                    and check.verdict.attempt.allowed and ids.get("call_id"):
                flow.tools[ids["call_id"]] = check.verdict.attempt
                if nested_agent is not None:
                    with flow.lock:
                        calls = flow.nested.setdefault(id(nested_agent), [])
                        if ids["call_id"] not in calls:
                            calls.append(ids["call_id"])
            if check.allowed:
                return ToolGuardrailFunctionOutput.allow(output_info={"code": check.code})
            code, text = check.code, check.text
        info = {"code": code}
        if on_tool_refused == "raise":
            return ToolGuardrailFunctionOutput.raise_exception(output_info=info)
        return ToolGuardrailFunctionOutput.reject_content(text, output_info=info)

    g = tool_input_guardrail(name="context_compiler")(context_compiler_tool_check)
    g._cc_rt, g._cc_server = rt, server
    return g


def _tool_ids(ctx: Any) -> dict:
    """The SDK's id of this physical call (`ToolContext.tool_call_id`): `call_id`, and the operation / attempt that
    name it. The SDK has no tool retry layer, so every attempt is attempt 1; the check that runs again after an
    approval names the same call and counts once."""
    cid = _cid(getattr(ctx, "tool_call_id", None))
    return {"call_id": cid, "op_id": "op_" + cid, "attempt": 1} if cid else {}


def _cid(raw: Any) -> Optional[str]:
    """The id the runtime knows an SDK tool call id by (the id itself when it is a valid id, else its digest)."""
    if not isinstance(raw, str) or not raw:
        return None
    return raw if emb.ok_id(raw) and len(raw) <= 120 else "c" + __import__("hashlib").sha256(raw.encode()).hexdigest()[:32]


async def _acheck(rt: Any, key: str, person: bool, ids: dict) -> fw.ToolCheck:
    if not fw.tool_hooks_enabled():
        return fw.ToolCheck(True, "switched_off")
    try:
        v = await rt.tool_call_async(key, require_acting=person, **ids)
    except Refused as r:
        return fw.ToolCheck(False, r.code, fw.refusal_for(r), None, r)
    return fw.ToolCheck(True, v.code, None, v) if v.allowed else fw.ToolCheck(False, v.code, fw.refusal_for(v), v)


def _tool_failed(rt: Any, ctx: Any, error: BaseException) -> None:
    """The SDK is turning the exception of a tool into a message (the developer's `failure_error_function`): the
    attempt failed, whatever the message says. Never raises."""
    try:
        flow = _flow_var().get()
        if flow is None or flow.rt is not rt or flow.closed:
            return
        cid = _cid(getattr(ctx, "tool_call_id", None))
        with flow.lock:
            h = flow.tools.pop(cid, None) if cid else None
        if h is None:
            return
        cancelled = isinstance(error, __import__("asyncio").CancelledError) or "Cancelled" in type(error).__name__
        h.cancelled() if cancelled else h.failed(error)
    except Exception:  # noqa: BLE001 - telemetry never changes the application
        pass


def _wrap_failure_function(rt: Any, tool: Any) -> None:
    """A tool with its own `failure_error_function` hands the model a message of the developer's choosing, which cannot
    be told from a result. The function is the SDK's one point that sees the exception, so it is wrapped (the
    developer's runs unchanged and its message is what the model gets) to record the attempt `failed`. The default
    function is not wrapped (its fixed message is recognised in `on_tool_end`)."""
    from agents.tool import (default_tool_error_function, resolve_function_tool_failure_error_function,
                             set_function_tool_failure_error_function)
    try:
        fn = resolve_function_tool_failure_error_function(tool)
    except Exception:  # noqa: BLE001
        return
    if fn is None or fn is default_tool_error_function or getattr(fn, "_cc_rt", None) is not None:
        return

    async def context_compiler_failure(ctx: Any, error: Any) -> Any:
        _tool_failed(rt, ctx, error)
        out = fn(ctx, error)
        if inspect.isawaitable(out):
            out = await out
        return out

    context_compiler_failure._cc_rt = rt  # type: ignore[attr-defined]
    set_function_tool_failure_error_function(tool, context_compiler_failure)
    tf = getattr(tool, "timeout_error_function", None)
    if tf is not None and getattr(tf, "_cc_rt", None) is None:
        async def context_compiler_timeout(ctx: Any, error: Any) -> Any:
            _tool_failed(rt, ctx, error)
            out = tf(ctx, error)
            if inspect.isawaitable(out):
                out = await out
            return out

        context_compiler_timeout._cc_rt = rt  # type: ignore[attr-defined]
        tool.timeout_error_function = context_compiler_timeout


def _ours(guardrails: Any) -> list:
    return [g for g in (guardrails or ()) if hasattr(g, "_cc_rt")]


def _refuse_model(rt: Any, code: str, msg: str, model: Any = None) -> Refused:
    r = fw.refuse(rt, code, 400, msg, integration=INTEGRATION)
    return fw.as_sdk_error(r, "openai", getattr(model, "_client", None))  # type: ignore[return-value]


def _check_model(rt: Any, model: Any) -> None:
    from agents import OpenAIResponsesModel
    GovernedChatModel = _classes()[0]
    if model is None or isinstance(model, str):
        check_model_name(rt, model, None)
        return
    if isinstance(model, OpenAIResponsesModel):
        raise _refuse_model(rt, "unsupported_client", "an OpenAI Responses model is not governed by the embedded "
                            "runtime; use the GovernedModelProvider (chat completions)", model)
    if not fw.wrap_models_enabled():
        return
    if not isinstance(model, GovernedChatModel) or model._cc_rt is not rt:
        raise _refuse_model(rt, "model_ungoverned", f"the model ({type(model).__name__}) is not from this runtime's "
                            "GovernedModelProvider", model)
    try:
        fw.ensure_governed(rt, model._client)
    except Refused as r:
        raise fw.as_sdk_error(r, "openai", model._client) from None


def _check_defaults(rt: Any) -> None:
    from agents.models import _openai_shared as s
    if s.get_use_responses_by_default():
        raise fw.refuse(rt, "unsupported_client", 400, "the process default is the OpenAI Responses API (ungoverned "
                        "fallbacks would use it); call agents.set_default_openai_api('chat_completions')",
                        integration=INTEGRATION)
    if s.get_default_openai_responses_transport() == "websocket":
        raise fw.refuse(rt, "unsupported_client", 400, "websocket transport is not governed by the embedded runtime; "
                        "call agents.set_default_openai_responses_transport('http')", integration=INTEGRATION)


def _walk(rt: Any, root: Any) -> tuple:
    """Validate the whole graph from `root` and collect (agents, function tools, MCP servers). Raises before any
    change is made, so a refused graph is never half-governed."""
    from agents import Agent, FunctionTool, Handoff
    seen, order, tools, servers = set(), [], [], []
    stack = [root]
    while stack:
        a = stack.pop()
        if id(a) in seen:
            continue
        seen.add(id(a))
        order.append(a)
        _check_model(rt, a.model)
        for t in a.tools:
            if not isinstance(t, FunctionTool):
                raise fw.refuse(rt, "unsupported_client", 400, f"{type(t).__name__} is a hosted or non-function tool; "
                                "the embedded runtime governs function tools and MCP servers only",
                                integration=INTEGRATION)
            tools.append(t)
            if getattr(t, "_is_agent_tool", False):
                inner = getattr(t, "_agent_instance", None)
                if inner is None:
                    raise fw.refuse(rt, "unsupported_framework_version", 400, "an as_tool agent is not reachable "
                                    "(FunctionTool._agent_instance is missing)", missing="FunctionTool._agent_instance",
                                    integration=INTEGRATION)
                stack.append(inner)
        for s in a.mcp_servers:
            if not hasattr(s, "tool_input_guardrails"):
                raise fw.refuse(rt, "unsupported_framework_version", 400, f"{type(s).__name__} has no "
                                "tool_input_guardrails", missing="MCPServer.tool_input_guardrails",
                                integration=INTEGRATION)
            servers.append(s)
        for h in a.handoffs:
            if isinstance(h, Agent):
                stack.append(h)
            elif isinstance(h, Handoff):
                ref = getattr(h, "_agent_ref", None)
                target = ref() if ref is not None else None
                if target is None:
                    raise fw.refuse(rt, "unsupported_client", 400, "a handoff whose target agent is not reachable "
                                    "cannot be governed", integration=INTEGRATION)
                stack.append(target)
            else:
                raise fw.refuse(rt, "unsupported_client", 400, f"unknown handoff type {type(h).__name__}",
                                integration=INTEGRATION)
    for obj in tools + servers:
        for g in _ours(obj.tool_input_guardrails):
            if g._cc_rt is not rt:
                raise fw.refuse(rt, "unsupported_client", 400, "the agent is already governed by another runtime",
                                integration=INTEGRATION)
    return order, tools, servers


def govern_agent(rt: Any, agent: Any, *, on_tool_refused: str = "result") -> Any:
    """Govern `agent` and everything reachable from it (handoffs, `as_tool` agents; each once): every `FunctionTool` and
    MCP server gets the tool guardrail (idempotent: a second call adds nothing). Answers `agent`. Refused (`Refused`,
    400, nothing changed): Responses models, models not from this runtime's `GovernedModelProvider`, hosted or other
    non-function tools, unreachable handoff targets, a process default of Responses or websocket transport
    (`unsupported_client` / `model_ungoverned`). `on_tool_refused`: `"result"` (the model gets the refusal text, the run
    continues) or `"raise"` (`ToolInputGuardrailTripwireTriggered`). `rt=None` (local mode): `agent` unchanged."""
    if rt is None:
        return fw.local_passthrough(agent, "govern_agent")
    if on_tool_refused not in ("result", "raise"):
        raise ValueError("on_tool_refused must be 'result' or 'raise'")
    fw.check_requires(INTEGRATION, REQUIRES)
    _check_defaults(rt)
    order, tools, servers = _walk(rt, agent)
    _install_hooks(rt, order)
    done: set = set()
    for tool in tools:
        if id(tool) in done:
            continue
        done.add(id(tool))
        if not _ours(tool.tool_input_guardrails):
            inner = getattr(tool, "_agent_instance", None) if getattr(tool, "_is_agent_tool", False) else None
            tool.tool_input_guardrails = list(tool.tool_input_guardrails or ()) + [
                _guardrail(rt, None, on_tool_refused, inner)]
        _wrap_failure_function(rt, tool)
    for s in servers:
        if id(s) in done:
            continue
        done.add(id(s))
        name = _server_name(s)
        if not _ours(s.tool_input_guardrails):
            s.tool_input_guardrails = list(s.tool_input_guardrails or ()) + [_guardrail(rt, name, on_tool_refused)]
    return agent


def _server_name(server: Any) -> Optional[str]:
    n = getattr(server, "name", None)
    return n if isinstance(n, str) and n else None


# ---- the runner ----

def _context_binding(ctx: Any) -> Optional[Mapping]:
    got = ctx.get("cc") if isinstance(ctx, Mapping) else getattr(ctx, "cc", None)
    if got is not None and not isinstance(got, Mapping):
        raise TypeError("context['cc'] must be a mapping (user_token, project, conversation, thread)")
    return got


def _thread_of(kw: Mapping) -> Optional[str]:
    session = kw.get("session")
    sid = getattr(session, "session_id", None) if session is not None else None
    if isinstance(sid, str) and sid:
        return sid
    cid = kw.get("conversation_id")
    return cid if isinstance(cid, str) and cid else None


class _CcRunner:
    """`Runner` under the embedded runtime (FM19): `run`, `run_sync`, `run_streamed`, each
    `(rt, agent, input, *, user_token=None, project=None, conversation=None, **runner_kwargs)`. `rt=None` (local mode):
    the plain `Runner` call."""

    def _prepare(self, rt: Any, agent: Any, kw: dict, user_token: Optional[str], project: Optional[str],
                 conversation: Optional[str]) -> tuple:
        from agents import RunConfig, ToolExecutionConfig
        govern_agent(rt, agent)  # idempotent; catches a tool or a model added since
        binding = fw.Binding(user_token=user_token, project=project, conversation=conversation,
                             thread=_thread_of(kw), context_source=_context_binding).resolve(kw.get("context"))
        rc = kw.get("run_config")
        if rc is None:
            rc = RunConfig()
        elif isinstance(rc, Mapping):
            rc = RunConfig(**rc)
        elif not isinstance(rc, RunConfig):
            raise TypeError("run_config must be a RunConfig")
        _check_model(rt, rc.model)
        provider = rc.model_provider
        if not (isinstance(provider, _classes()[1]) and provider.rt is rt):
            provider = _default_provider(rt)  # forced (FM19)
        if binding.user_token is not None:
            provider.require_person()
        te = rc.tool_execution or ToolExecutionConfig()
        if isinstance(te, Mapping):
            te = ToolExecutionConfig(**te)
        rc = dataclasses.replace(rc, model_provider=provider,
                                 tool_execution=dataclasses.replace(te, pre_approval_tool_input_guardrails=True))
        return binding, {**kw, "run_config": rc}

    async def run(self, rt: Any, agent: Any, input: Any, *, user_token: Optional[str] = None,
                  project: Optional[str] = None, conversation: Optional[str] = None, **kw: Any) -> Any:
        from agents import Runner
        if rt is None:
            return await Runner.run(agent, input, **kw)
        binding, kw = self._prepare(rt, agent, kw, user_token, project, conversation)
        var, fvar = _bound_var(), _flow_var()
        async with binding.ascope(rt, FRAMEWORK, fw.new_run_id()):
            tok = var.set(_Bound(binding.user_token is not None))
            flow = _open_flow(rt, agent, "run", binding)
            ftok, exc = fvar.set(flow), None
            try:
                with _under(flow.root):
                    _resume_of(flow, input)
                    res = await Runner.run(agent, input, **kw)
                    _interrupted(flow, res)
                    return res
            except BaseException as e:
                exc = e
                _flow_error(flow, e)
                raise
            finally:
                _close(flow, exc)
                fvar.reset(ftok)
                var.reset(tok)

    def run_sync(self, rt: Any, agent: Any, input: Any, *, user_token: Optional[str] = None,
                 project: Optional[str] = None, conversation: Optional[str] = None, **kw: Any) -> Any:
        from agents import Runner
        if rt is None:
            return Runner.run_sync(agent, input, **kw)
        binding, kw = self._prepare(rt, agent, kw, user_token, project, conversation)
        var, fvar = _bound_var(), _flow_var()
        with binding.scope(rt, FRAMEWORK, fw.new_run_id()):
            tok = var.set(_Bound(binding.user_token is not None))
            flow = _open_flow(rt, agent, "run", binding)
            ftok, exc = fvar.set(flow), None
            try:
                with _under(flow.root):
                    _resume_of(flow, input)
                    res = Runner.run_sync(agent, input, **kw)
                    _interrupted(flow, res)
                    return res
            except BaseException as e:
                exc = e
                _flow_error(flow, e)
                raise
            finally:
                _close(flow, exc)
                fvar.reset(ftok)
                var.reset(tok)

    def run_streamed(self, rt: Any, agent: Any, input: Any, *, user_token: Optional[str] = None,
                     project: Optional[str] = None, conversation: Optional[str] = None, **kw: Any) -> Any:
        """The run is a task started here: it copies this scope (person, project, run, conversation, execution flow)
        and keeps it for the whole stream, whoever iterates `stream_events()` and from where. A cold bundle fetch for a
        conversation digest happens here, in the calling thread. The run's workflow ends when the last agent ends; a
        stream that fails, is cancelled or is abandoned ends the run `failed` / `cancelled` (the result's `run_loop_task`
        and `stream_events()` are watched), and one waiting for approval ends with its approvals `requested`."""
        from agents import Runner
        if rt is None:
            return Runner.run_streamed(agent, input, **kw)
        binding, kw = self._prepare(rt, agent, kw, user_token, project, conversation)
        var, fvar = _bound_var(), _flow_var()
        with binding.scope(rt, FRAMEWORK, fw.new_run_id()):
            tok = var.set(_Bound(binding.user_token is not None))
            flow = _open_flow(rt, agent, "stream", binding)
            ftok = fvar.set(flow)
            try:
                with _under(flow.root):
                    _resume_of(flow, input)
                    res = Runner.run_streamed(agent, input, **kw)
                _watch_stream(flow, res)
                return res
            except BaseException as e:
                _flow_error(flow, e)
                _close(flow, e)
                raise
            finally:
                fvar.reset(ftok)
                var.reset(tok)


def _resume_of(flow: Any, input: Any) -> None:
    """A run that starts from a `RunState` continues a run that waited for approval: report the decisions it holds."""
    try:
        from agents import RunState
        if isinstance(input, RunState):
            flow.observe_resume(input)
    except Exception:  # noqa: BLE001
        pass


def _interrupted(flow: Any, result: Any) -> None:
    try:
        if not flow.closed:
            flow.observe_interruptions(result)
    except Exception:  # noqa: BLE001
        pass


def _watch_stream(flow: Any, result: Any) -> None:
    """End a streamed run's execution tree from the result's public surface, the SDK having no hook for a stream that
    fails: the run-loop task finishing (an exception, a cancellation, a run waiting for approval) and `stream_events()`
    ending (the exceptions it raises: guardrail tripwires, max turns, a consumer cancelled). An abandoned iterator that
    leaves the run going is not an end; the run's own end closes it."""
    import asyncio

    def settle(exc: Optional[BaseException]) -> None:
        if flow.closed:
            return
        if exc is None:
            _interrupted(flow, result)
        else:
            _flow_error(flow, exc)
        _close(flow, exc)

    def done(task: Any) -> None:
        try:
            if task.cancelled():
                settle(asyncio.CancelledError())
            elif task.exception() is not None:
                settle(task.exception())
            elif not flow.closed:
                _interrupted(flow, result)
                if getattr(result, "interruptions", None):
                    _close(flow, None)
        except Exception:  # noqa: BLE001
            pass

    try:
        task = getattr(result, "run_loop_task", None)
        if task is not None:
            task.add_done_callback(done)
        orig = result.stream_events

        async def stream_events() -> Any:
            try:
                async for ev in orig():
                    yield ev
            except GeneratorExit:
                raise
            except BaseException as e:  # noqa: BLE001 - reported, then re-raised unchanged
                settle(e)
                raise
            settle(None)

        result.stream_events = stream_events
    except Exception:  # noqa: BLE001 - telemetry never changes the application
        pass


def _close(flow: Any, exc: Optional[BaseException]) -> None:
    try:
        flow.close(exc, tripped=exc is not None and isinstance(exc, _tripwires()))
    except Exception:  # noqa: BLE001 - telemetry never changes the application
        pass


cc_runner = _CcRunner()
