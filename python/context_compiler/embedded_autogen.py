"""Governed AutoGen (autogen-agentchat 0.4+, Python) on the embedded runtime (C3 R5b, FM33; plan 2026-11-02 T2).

    from autogen_agentchat.agents import AssistantAgent
    from autogen_agentchat.teams import RoundRobinGroupChat
    from autogen_ext.models.openai import OpenAIChatCompletionClient
    from context_compiler.embedded import Runtime
    from context_compiler.embedded_autogen import govern_agent, govern_team

    rt = Runtime.from_env()                                  # None in local mode: every helper hands its object back
    agent = govern_agent(rt, AssistantAgent("a", OpenAIChatCompletionClient(model="gpt-4o"), tools=[...]),
                         user_token=tok, project=None, conversation=None)
    result = await agent.run(task="hello")                   # or run_stream / on_messages

    team = govern_team(rt, RoundRobinGroupChat([a1, a2], termination_condition=...), user_token=tok)
    result = await team.run(task="hello")                    # one team run = one run, every member shares it

Tested with autogen-agentchat / autogen-core / autogen-ext 0.7.5 (`REQUIRES`, `fw.SUPPORTED["autogen"]`).

What each piece does (it decides nothing; verdicts come from the Rust core):

- Model calls (FM2, FM3): an agent holds its `ChatCompletionClient` in `_model_client`. Only the exact classes
  `OpenAIChatCompletionClient` and `AnthropicChatCompletionClient` are governed: each wraps one provider SDK client
  (`_client`, `openai.AsyncOpenAI` / `anthropic.AsyncAnthropic`), which is wrapped in place with `rt.wrap`
  (`require_acting` when a person is bound). The agent's `_model_client` is replaced by a `GovernedChatCompletionClient`
  that delegates every attribute, enters the binding (person, project, run, conversation) around `create` /
  `create_stream` (so it holds in whatever task AutoGen's runtime runs the call) and checks that the provider client is
  this runtime's. Selector and Magentic-One teams hold their own client in `_model_client`: governed the same way
  (before the team's first run: the manager is built from it then); `SocietyOfMindAgent` likewise.
- Tools (FM5, FM7): every tool of an agent runs through a `Workbench` (`AssistantAgent(tools=[...])` builds a
  `StaticStreamWorkbench`; `McpWorkbench` is one). The workbench's `call_tool` / `call_tool_stream` are replaced on the
  instance by a version that asks the core first and, when the tool is withheld (or no verdict can be had: FM8), answers
  an error `ToolResult` holding the refusal text, AutoGen's own tool-error mechanism: the model sees an error result and
  the run continues (`on_tool_refused="raise"`: `Refused` out of the run). The tool body never runs. Tools that are
  `AgentTool` / `TeamTool` (an agent or a team behind a tool) govern the agent / team behind them, in the same run.
- Runs (FM9): `on_messages` / `on_messages_stream` of a governed agent (what `run` / `run_stream` call) and `run` /
  `run_stream` of a governed team count one run per outermost invocation; agents of a team, tools that run agents and a
  Society-of-Mind inner team share it. An agent governed on its own inside an ungoverned team is one run per turn.
- MCP (FM6): AutoGen's `McpWorkbench` does not name its server. `mcp_servers={workbench: "files"}` keys the tools of
  that workbench `mcp__files__<tool>`; without it they are keyed by tool name.
- `govern_team(rt, team, ...)`: `govern_agent` for every participant (nested teams too) and the team's own model client.

Refused at attach (`Refused`, 400, nothing changed; `unsupported_client`): any model client class but the two above
(Azure OpenAI, Bedrock, Azure AI, Ollama, Llama.cpp, Gemini, the chat-completion cache, replay clients, subclasses),
agents other than `AssistantAgent`, `UserProxyAgent`, `SocietyOfMindAgent`, `MessageFilterAgent` (so `CodeExecutorAgent`,
whose code execution is not a tool call, and custom agents), teams other than round-robin / selector / swarm /
Magentic-One / GraphFlow, a selector or Magentic-One team that already ran, an object governed by another runtime;
`unsupported_framework_version`: an assumed attribute is missing. Before each run the agent's model client and
workbenches are re-checked: one swapped in after `govern_agent` is refused (`model_ungoverned` / `unsupported_client`)
before any call.

Not governed (honest list): handoff tools (they move control between agents, FM24), `memory` stores, a custom
`Workbench` that executes tools without `call_tool` / `call_tool_stream`, tools called by application code directly on
the tool object (`tool.run_json`), a team run through anything but `run` / `run_stream` (e.g. `agent.on_messages` on a
member directly is checked per call), AutoGen's own model-context / token counting (local, no provider call).

Local mode (`rt is None`): the object comes back unchanged."""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import functools
import threading
from collections import OrderedDict
from typing import Any, Mapping, Optional

from context_compiler import embedded as emb
from context_compiler import embedded_exec as xe
from context_compiler import embedded_exec_observe as xo
from context_compiler import embedded_frameworks as fw
from context_compiler.embedded import Refused

FRAMEWORK = "autogen"  # the framework name in the conversation digest (FM10)
INTEGRATION = "autogen"  # the SUPPORTED / REQUIRES integration name

fw.SUPPORTED.setdefault(INTEGRATION, {
    "autogen-agentchat": {"min": "0.7.5", "latest": "0.7.5"},
    "autogen-core": {"min": "0.7.5", "latest": "0.7.5"},
    "autogen-ext": {"min": "0.7.5", "latest": "0.7.5"},
})

#: Exact model client classes the runtime governs: "module.Class" -> provider family.
_CLIENTS = {
    "autogen_ext.models.openai._openai_client.OpenAIChatCompletionClient": "openai",
    "autogen_ext.models.anthropic._anthropic_client.AnthropicChatCompletionClient": "anthropic",
}
_ALTERNATIVES = "autogen_ext.models.openai.OpenAIChatCompletionClient or " \
                "autogen_ext.models.anthropic.AnthropicChatCompletionClient"


def _call_tool_signature() -> bool:
    import inspect
    from autogen_core.tools import Workbench
    return list(inspect.signature(Workbench.call_tool).parameters)[1:5] == [
        "name", "arguments", "cancellation_token", "call_id"]


def _team_run_stream() -> bool:
    import inspect
    from autogen_agentchat.teams import BaseGroupChat
    return "task" in inspect.signature(BaseGroupChat.run_stream).parameters


#: FM27 (step 0): what the integration relies on. The agent's `_model_client` / `_workbench`, a team's `_participants` /
#: `_model_client` are instance attributes: they are asserted per object at attach.
REQUIRES = [
    "autogen_agentchat.agents:AssistantAgent.on_messages_stream", "autogen_agentchat.agents:AssistantAgent.on_messages",
    "autogen_agentchat.agents:BaseChatAgent", "autogen_agentchat.agents:UserProxyAgent",
    "autogen_agentchat.agents:SocietyOfMindAgent", "autogen_agentchat.agents:MessageFilterAgent",
    "autogen_agentchat.agents:CodeExecutorAgent", "autogen_agentchat.teams:BaseGroupChat.run_stream",
    "autogen_agentchat.teams:BaseGroupChat.run", "autogen_agentchat.teams:RoundRobinGroupChat",
    "autogen_agentchat.teams:SelectorGroupChat", "autogen_agentchat.teams:Swarm",
    "autogen_agentchat.teams:MagenticOneGroupChat", "autogen_agentchat.teams:GraphFlow",
    "autogen_agentchat.tools:AgentTool", "autogen_agentchat.tools:TeamTool",
    "autogen_core.tools:Workbench.call_tool", "autogen_core.tools:StaticStreamWorkbench.call_tool_stream",
    "autogen_core.tools:ToolResult", "autogen_core.tools:TextResultContent",
    "autogen_core.models:ChatCompletionClient.create_stream",
    ("Workbench.call_tool(name, arguments, cancellation_token, call_id)", _call_tool_signature),
    ("BaseGroupChat.run_stream(task=)", _team_run_stream),
]

_CLASSES: dict = {}


# ---- the shared run, the per-object control record ----

#: Per-invocation state, as contextvars so it follows `await`, tasks and (copied) executor threads and two concurrent
#: invocations never see each other's (phase 3 exec lifecycle):
_INV: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar("cc_autogen_inv", default=None)  # {id(group): run}
_OPEN: "contextvars.ContextVar[Mapping]" = contextvars.ContextVar("cc_autogen_open", default={})  # {id(obj): _Frame}
_TOOLCALL: "contextvars.ContextVar[Optional[int]]" = contextvars.ContextVar("cc_autogen_toolcall", default=None)
_HOLDER: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar("cc_autogen_tool_holder", default=None)
#: (run, HandoffMessage id) -> exec id of the agent that handed off: a handoff is a dependency link, never a parent.
_HANDOFFS: "OrderedDict" = OrderedDict()
_HANDOFFS_LOCK = threading.Lock()
_HANDOFFS_MAX = 4096


class _Group:
    """Everything of one governed object (an agent with the agents and teams behind its tools, a team with its members)
    shares one run per outermost invocation (FM9): `depth` counts the invocations in flight. An invocation that starts
    with no invocation of this group in its context (`_INV`) is outermost and mints its own run, so two concurrent
    invocations never share a run; `run` is the latest one, the fallback for a thread that lost the context."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.run: Optional[str] = None
        self.depth = 0

    def enter(self, inherit: Optional[str] = None) -> str:
        with self.lock:
            self.depth += 1
            if inherit is not None:
                return inherit
            self.run = fw.new_run_id()
            return self.run

    def leave(self) -> None:
        with self.lock:
            self.depth = max(0, self.depth - 1)
            if self.depth == 0:
                self.run = None


class _Ctl:
    """What one governed object needs at its model calls and tool checks: the runtime, the binding and the shared run."""

    def __init__(self, rt: Any, base: fw.Binding, group: _Group, on_tool_refused: str, servers: Mapping):
        self.rt, self.base, self.group = rt, base, group
        self.on_tool_refused = on_tool_refused
        self.servers = servers  # {id(workbench): server name}
        self.models: list = []  # the GovernedChatCompletionClients this record made

    @property
    def person(self) -> bool:
        return self.base.user_token is not None

    def run_now(self) -> Optional[str]:
        """The run of the invocation this code runs in (its context), else the group's latest."""
        return (_INV.get() or {}).get(id(self.group)) or self.group.run

    def scope(self, run: Optional[str] = None):
        """`rt.acting_as` for the run in flight, for async code (a cold bundle fetch runs in a worker thread)."""
        return self.base.ascope(self.rt, FRAMEWORK, run or self.run_now())


# ---- the governed model client ----

def _classes() -> type:
    """`GovernedChatCompletionClient`, built on first use."""
    got = _CLASSES.get("client")
    if got is not None:
        return got

    class GovernedChatCompletionClient:
        """What `agent._model_client` becomes: delegates every attribute to the wrapped AutoGen client and enters the
        binding around each call that reaches the provider. Not a `ChatCompletionClient` subclass on purpose: nothing
        a base class defines can shadow the client it stands for."""

        def __init__(self, inner: Any, ctl: _Ctl, family: str):
            object.__setattr__(self, "_cc_inner", inner)
            object.__setattr__(self, "_cc_ctl", ctl)
            object.__setattr__(self, "_cc_family", family)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._cc_inner, name)

        def __setattr__(self, name: str, value: Any) -> None:
            setattr(self._cc_inner, name, value)

        def __repr__(self) -> str:
            return f"GovernedChatCompletionClient({self._cc_inner!r})"

        def _provider(self) -> Any:
            return getattr(self._cc_inner, "_client", None)

        def _check(self) -> None:
            try:
                fw.ensure_governed(self._cc_ctl.rt, self._provider())
            except Refused as r:
                raise fw.as_sdk_error(r, self._cc_family, self._provider()) from None

        async def create(self, *args: Any, **kwargs: Any) -> Any:
            self._check()
            async with self._cc_ctl.scope():
                return await self._cc_inner.create(*args, **kwargs)

        async def create_stream(self, *args: Any, **kwargs: Any):
            self._check()
            async with self._cc_ctl.scope():
                async for item in self._cc_inner.create_stream(*args, **kwargs):
                    yield item

    GovernedChatCompletionClient.__module__ = __name__
    _CLASSES["client"] = GovernedChatCompletionClient
    return GovernedChatCompletionClient


def __getattr__(name: str) -> Any:
    if name == "GovernedChatCompletionClient":
        return _classes()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _latch(client: Any) -> None:
    adapter = getattr(getattr(client, "_client", None), "_cc_embedded", None)
    if adapter is not None:
        adapter.require_acting = True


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


def _family_of(model: Any) -> Optional[str]:
    t = type(model)
    return _CLIENTS.get(f"{t.__module__}.{t.__qualname__}")


def _check_model(rt: Any, model: Any, where: str) -> None:
    """Only the exact OpenAI and Anthropic chat-completion clients over their provider SDK client are governed (FM2):
    a subclass, Azure, Bedrock, a cache or a replay client may route elsewhere, so none is accepted by `isinstance`."""
    if isinstance(model, _classes()):
        return
    family = _family_of(model)
    if family is None:
        raise fw.refuse(rt, "unsupported_client", 400, f"{where}: {type(model).__name__} is not governed by the "
                        f"embedded runtime (it governs the OpenAI and Anthropic APIs only); use {_ALTERNATIVES}",
                        integration=INTEGRATION)
    client = getattr(model, "_client", None)
    expected = "AsyncOpenAI" if family == "openai" else "AsyncAnthropic"
    if type(client).__name__ != expected:
        raise fw.refuse(rt, "unsupported_framework_version", 400, f"{where}: the client's provider client is not an "
                        f"{expected}", missing=f"{type(model).__name__}._client", integration=INTEGRATION)


def _wrap_model(ctl: _Ctl, model: Any) -> Any:
    if isinstance(model, _classes()):
        return model
    family = _family_of(model)
    _adopt(ctl.rt, model._client, ctl.person)
    return _classes()(model, ctl, family)


# ---- tools: the workbench ----

def _refusal_result(name: str, text: str) -> Any:
    from autogen_core.tools import TextResultContent, ToolResult
    return ToolResult(name=name, result=[TextResultContent(content=text)], is_error=True)


async def _check_call(ctl: _Ctl, wb: Any, name: Any) -> Any:
    """The `ToolCheck` for this call (`.allowed`; `.verdict.attempt` is the execution handle)."""
    key = fw.tool_key(name if isinstance(name, str) else "", ctl.servers.get(id(wb)))
    async with ctl.scope():
        return await fw.acheck_tool(ctl.rt, key, require_acting=ctl.person)


def _refuse_or_result(ctl: _Ctl, name: Any, check: Any) -> Any:
    if ctl.on_tool_refused == "raise":
        raise check.error if check.error is not None else fw.refuse(
            ctl.rt, check.code, 403, f"tool call refused ({check.code})", integration=INTEGRATION)
    return _refusal_result(name, check.text)


def _attempt_of(check: Any) -> Any:
    return getattr(getattr(check, "verdict", None), "attempt", None)


def _settle(att: Any, holder: dict, result: Any = None, exc: Optional[BaseException] = None) -> None:
    """Report how an allowed tool attempt ended. AutoGen's workbench turns a tool's exception into an error
    `ToolResult` (the exception is gone by then), so the tool's own exception class comes from `holder` (set by the
    patched `run_json`); a raised exception (cancellation, a refusal) is classified here. Never raises."""
    if att is None:
        return
    try:
        if exc is not None:
            phase, ec = xe.classify_exit(exc)
        elif getattr(result, "is_error", False):
            phase, ec = holder.get("phase", "failed"), holder.get("ec", "other")
        else:
            phase, ec = "succeeded", None
        if phase == "succeeded":
            att.succeeded()
        elif phase == "cancelled":
            att.cancelled()
        elif phase == "timed_out":
            att.timed_out()
        else:
            att.failed(ec or "other")
    except Exception:  # noqa: BLE001 - telemetry never changes the application
        pass


def _enter_tool(att: Any, wb: Any, holder: dict) -> tuple:
    """Make the attempt the current execution (children: a model call or an agent behind an `AgentTool` parent to it)
    and mark the call as in flight so a second hook of the same call stays quiet."""
    toks = [(_TOOLCALL, _TOOLCALL.set(id(wb))), (_HOLDER, _HOLDER.set(holder))]
    if att is not None:
        toks.append((emb._ACTING, emb._ACTING.set(dataclasses.replace(emb._ACTING.get(), exec=att.exec_id))))
    return tuple(toks)


def _leave_tool(toks: tuple) -> None:
    for var, tok in reversed(toks):
        xo.reset(var, tok)


def _patch_tool(tool: Any) -> None:
    """Per tool instance: record the exception class of a failing tool (the workbench swallows it into an error result)
    and, for a plain synchronous `FunctionTool`, run its body in a copy of the calling context.

    AutoGen runs a synchronous function in the default executor without `contextvars.copy_context()`, so the body (and
    anything it calls: a governed model call, a nested tool check) lost the run, the person and the parent execution. The
    copy is taken per invocation, in the task that called the tool, so concurrent calls never share one."""
    if getattr(tool, "_cc_patched", False):
        return
    orig_json = getattr(tool, "run_json", None)
    if orig_json is not None:
        async def run_json(args: Any, cancellation_token: Any, call_id: Any = None, _orig: Any = orig_json) -> Any:
            try:
                return await _orig(args, cancellation_token, call_id=call_id)
            except BaseException as e:  # noqa: BLE001 - recorded, re-raised
                holder = _HOLDER.get()
                if holder is not None and "phase" not in holder:
                    holder["phase"], holder["ec"] = xe.classify_exit(e)
                raise

        tool.run_json = run_json
    from autogen_core.tools import FunctionTool
    func = getattr(tool, "_func", None)
    if (type(tool) is FunctionTool and func is not None and not asyncio.iscoroutinefunction(func)
            and hasattr(tool, "_signature")):
        async def run(args: Any, cancellation_token: Any) -> Any:
            kwargs = {n: getattr(args, n) for n in tool._signature.parameters if hasattr(args, n)}
            if tool._has_cancellation_support:
                kwargs["cancellation_token"] = cancellation_token
            ctx = contextvars.copy_context()
            future = asyncio.get_running_loop().run_in_executor(None, functools.partial(ctx.run, func, **kwargs))
            if not tool._has_cancellation_support:
                cancellation_token.link_future(future)
            return await future

        tool.run = run
    tool._cc_patched = True


def _patch_workbench(ctl: _Ctl, wb: Any) -> None:
    """Replace `call_tool` (and `call_tool_stream`) of this workbench instance by checked versions. The class stays
    (AutoGen picks the streaming path by `isinstance(wb, StaticStreamWorkbench)`)."""
    if getattr(wb, "_cc_ctl", None) is not None:
        return
    orig_call = wb.call_tool
    orig_stream = getattr(wb, "call_tool_stream", None)
    for tool in list(getattr(wb, "_tools", None) or ()):
        _patch_tool(tool)

    async def call_tool(name: str, arguments: Any = None, cancellation_token: Any = None, call_id: Any = None) -> Any:
        if _TOOLCALL.get() == id(wb):  # the other hook of a call already being reported
            return await orig_call(name, arguments, cancellation_token, call_id)
        check = await _check_call(ctl, wb, name)
        if not check.allowed:
            return _refuse_or_result(ctl, name, check)
        att, holder = _attempt_of(check), {}
        toks = _enter_tool(att, wb, holder)
        try:
            result = await orig_call(name, arguments, cancellation_token, call_id)
        except BaseException as e:  # noqa: BLE001 - cancellation included: reported, re-raised
            _settle(att, holder, exc=e)
            raise
        finally:
            _leave_tool(toks)
        _settle(att, holder, result=result)
        return result

    wb.call_tool = call_tool
    if orig_stream is not None:
        async def call_tool_stream(name: str, arguments: Any = None, cancellation_token: Any = None,
                                   call_id: Any = None):
            if _TOOLCALL.get() == id(wb):
                async for item in orig_stream(name, arguments, cancellation_token, call_id):
                    yield item
                return
            check = await _check_call(ctl, wb, name)
            if not check.allowed:
                yield _refuse_or_result(ctl, name, check)
                return
            att, holder, done = _attempt_of(check), {}, False
            agen = orig_stream(name, arguments, cancellation_token, call_id).__aiter__()
            try:
                while True:
                    toks = _enter_tool(att, wb, holder)  # set around each await, never across a yield
                    try:
                        item = await agen.__anext__()
                    except StopAsyncIteration:
                        break
                    finally:
                        _leave_tool(toks)
                    if not done and hasattr(item, "is_error") and hasattr(item, "result"):  # the final ToolResult
                        done = True
                        _settle(att, holder, result=item)
                    yield item
            except BaseException as e:  # noqa: BLE001
                if not done:
                    done = True
                    _settle(att, holder, exc=e)
                raise

        wb.call_tool_stream = call_tool_stream
    wb._cc_ctl = ctl


# ---- entry points: one outermost invocation = one run, one agent / team execution ----

class _Frame:
    """One agent or team invocation: its execution scope, the context values its awaits run under, and what it saw."""

    def __init__(self, ctl: _Ctl, obj: Any, scope: Any, inv: dict):
        self.ctl, self.obj, self.scope, self.inv = ctl, obj, scope, inv
        self.pending_request: Optional[str] = None
        self.rounds: set = set()     # ids of the tool-execution rounds this invocation ran (an agent's own loop)
        self.handed_off = False      # the loop ended in a handoff, not at its cap

    @property
    def run(self) -> Optional[str]:
        return self.inv.get(id(self.ctl.group))

    @contextlib.contextmanager
    def step(self):
        opened = dict(_OPEN.get())
        opened[id(self.obj)] = self
        toks = [(_INV, _INV.set(self.inv)), (_OPEN, _OPEN.set(opened))]
        try:
            with self.scope.step():
                yield self
        finally:
            for var, tok in reversed(toks):
                xo.reset(var, tok)

    def loop_capped(self) -> bool:
        """An `AssistantAgent` stops quietly after `max_tool_iterations` rounds of tool calls. A round only runs when the
        model asked for tools, so a run that used every permitted round was ended by the cap, not by the model (a handoff
        ends the loop earlier and is not a cap). The framework raises nothing, so this is the only trace of it. The default
        of 1 is "one round of tools, no loop": an agent that never asked for a loop is not reported."""
        cap = getattr(self.obj, "_max_tool_iterations", None)
        return isinstance(cap, int) and cap >= 2 and len(self.rounds) >= cap and not self.handed_off

    async def close(self, exc: Optional[BaseException]) -> None:
        if exc is None and self.loop_capped():
            exc = xe.LoopCapReached("max_tool_iterations reached")
        try:
            await self.scope.end(exc)
        finally:
            self.ctl.group.leave()


def _handoff_links(run: Optional[str], name: Any, messages: Any) -> list:
    """Exec ids of the agents whose HandoffMessage to `name` is among `messages`: the framework's own `target` and
    message id, never a guess from names or timing."""
    try:
        from autogen_agentchat.messages import HandoffMessage
        out = []
        for m in list(messages or ()):
            if isinstance(m, HandoffMessage) and m.target == name:
                with _HANDOFFS_LOCK:
                    src = _HANDOFFS.get((run, m.id))
                if src:
                    out.append(src)
        return out
    except Exception:  # noqa: BLE001
        return []


async def _open(ctl: _Ctl, obj: Any, kind: str, args: tuple, kwargs: dict) -> _Frame:
    inv = dict(_INV.get() or {})
    inherit = inv.get(id(ctl.group))
    run = ctl.group.enter(inherit)
    inv[id(ctl.group)] = run
    try:
        async with ctl.scope(run):
            snap = emb._ACTING.get()
        links = None
        label = type(obj).__name__ if kind == "team" else getattr(obj, "name", None)
        if kind == "agent":
            messages = args[0] if args else kwargs.get("messages")
            links = _handoff_links(run, getattr(obj, "name", None), messages)
        scope = xo.new_step_scope(ctl.rt, kind, label, links)
        await scope.begin(snap)
        frame = _Frame(ctl, obj, scope, inv)
        if kind == "team":  # a user's HandoffMessage as the task resumes work that was waiting for a person
            task = kwargs.get("task") if "task" in kwargs else (args[0] if args else None)
            _watch_task(ctl, frame, task)
        return frame
    except BaseException:
        ctl.group.leave()
        raise


def _watch_task(ctl: _Ctl, frame: _Frame, task: Any) -> None:
    try:
        from autogen_agentchat.messages import HandoffMessage
        for m in task if isinstance(task, list) else [task]:
            if isinstance(m, HandoffMessage) and m.source == "user":
                xo.approval(ctl.rt, frame.scope.acting, "resumed", m.id, parent=frame.scope.exec_id)
    except Exception:  # noqa: BLE001
        pass


def _count_rounds(frame: _Frame, item: Any) -> None:
    """Note each `ToolCallExecutionEvent` an agent's output shows, by the framework's own message id: a streamed event, or
    one in a `Response`'s inner messages, or in a `TaskResult`'s messages (the same event is counted once)."""
    from autogen_agentchat.base import Response, TaskResult
    from autogen_agentchat.messages import ToolCallExecutionEvent
    if isinstance(item, Response):
        found = item.inner_messages or ()
    elif isinstance(item, TaskResult):
        found = item.messages or ()
    else:
        found = (item,)
    for m in found:
        if isinstance(m, ToolCallExecutionEvent):
            frame.rounds.add(m.id)


def _watch(ctl: _Ctl, frame: _Frame, item: Any) -> None:
    """What an agent's output shows about control and people. Content-free: ids and the framework's own `target`.

    - a HandoffMessage: the next agent depends on this one (a link on its start, never a parent);
    - a handoff to the user, or a UserProxyAgent's input request: an approval *requested* (the framework has stopped to
      ask a person); a UserProxyAgent's reply: *resumed*. The reply's text is never read, so approved / rejected are
      not inferred; nothing is granted or resumed from here and `decision_verified` is never set."""
    try:
        _count_rounds(frame, item)
    except Exception:  # noqa: BLE001
        pass
    try:
        from autogen_agentchat.base import Response
        from autogen_agentchat.messages import HandoffMessage, UserInputRequestedEvent
        acting = frame.scope.acting
        if isinstance(item, UserInputRequestedEvent):
            frame.pending_request = item.request_id
            xo.approval(ctl.rt, acting, "requested", item.request_id)
            return
        msg = item.chat_message if isinstance(item, Response) else None
        if frame.pending_request is not None and isinstance(item, Response):
            xo.approval(ctl.rt, acting, "resumed", frame.pending_request)
            frame.pending_request = None
        if isinstance(msg, HandoffMessage):
            frame.handed_off = True
            key = (frame.run, msg.id)
            with _HANDOFFS_LOCK:
                _HANDOFFS[key] = frame.scope.exec_id
                _HANDOFFS.move_to_end(key)
                while len(_HANDOFFS) > _HANDOFFS_MAX:
                    _HANDOFFS.popitem(last=False)
            if msg.target == "user":
                xo.approval(ctl.rt, acting, "requested", msg.id)
    except Exception:  # noqa: BLE001
        pass


def _patch_entry(obj: Any, ctl: _Ctl, names: tuple, streams: tuple, before: Any = None, kind: str = "agent") -> None:
    for n in names:
        orig = getattr(obj, n)

        async def call(*a: Any, _orig: Any = orig, **kw: Any) -> Any:
            if before is not None:
                before()
            outer = _OPEN.get().get(id(obj))
            if outer is not None:  # `on_messages` under `run`, `run` under `run_stream`: one execution, not two
                result = await _orig(*a, **kw)
                _watch(ctl, outer, result)
                return result
            frame = await _open(ctl, obj, kind, a, kw)
            exc = None
            try:
                with frame.step():
                    result = await _orig(*a, **kw)
                _watch(ctl, frame, result)
                return result
            except BaseException as e:  # noqa: BLE001
                exc = e
                raise
            finally:
                await frame.close(exc)

        setattr(obj, n, call)
    for n in streams:
        orig = getattr(obj, n)

        async def stream(*a: Any, _orig: Any = orig, **kw: Any):
            if before is not None:
                before()
            outer = _OPEN.get().get(id(obj))
            if outer is not None:
                async for item in _orig(*a, **kw):
                    _watch(ctl, outer, item)
                    yield item
                return
            frame = await _open(ctl, obj, kind, a, kw)
            exc = None
            agen = None
            try:
                with frame.step():
                    agen = _orig(*a, **kw).__aiter__()
                while True:
                    try:
                        with frame.step():  # set around each await into the framework, never across the yield
                            item = await agen.__anext__()
                    except StopAsyncIteration:
                        break
                    _watch(ctl, frame, item)
                    yield item
            except BaseException as e:  # noqa: BLE001
                exc = e
                raise
            finally:
                if agen is not None and exc is not None and hasattr(agen, "aclose"):
                    try:
                        with frame.step():
                            await agen.aclose()
                    except BaseException:  # noqa: BLE001
                        pass
                await frame.close(exc)

        setattr(obj, n, stream)


def _model_swapped(ctl: _Ctl, current: Any) -> Refused:
    r = fw.refuse(ctl.rt, "model_ungoverned", 400, f"the model client ({type(current).__name__}) is not this "
                  "runtime's GovernedChatCompletionClient (swapped in after govern_*?)", integration=INTEGRATION)
    return r


def _still_ours_agent(ctl: _Ctl, agent: Any) -> None:
    """Before a run: the agent's model client and workbenches are still the governed ones (FM3)."""
    if fw.wrap_models_enabled() and hasattr(agent, "_model_client") and agent._model_client is not None:
        m = agent._model_client
        if not isinstance(m, _classes()) or m._cc_ctl.rt is not ctl.rt:
            raise _shape(ctl, _model_swapped(ctl, m), agent)
    if fw.tool_hooks_enabled():
        for wb in getattr(agent, "_workbench", None) or ():
            got = getattr(wb, "_cc_ctl", None)
            if got is None or got.rt is not ctl.rt:
                raise fw.refuse(ctl.rt, "unsupported_client", 400, f"a workbench ({type(wb).__name__}) is not governed "
                                "by this runtime (swapped in after govern_*?)", integration=INTEGRATION)


def _shape(ctl: _Ctl, r: Refused, holder: Any) -> BaseException:
    tpl = next(iter(ctl.models), None)
    return fw.as_sdk_error(r, tpl._cc_family if tpl is not None else None,
                           tpl._provider() if tpl is not None else None)


def _still_ours_team(ctl: _Ctl, team: Any) -> None:
    m = getattr(team, "_model_client", None)
    if m is not None and fw.wrap_models_enabled() and (not isinstance(m, _classes()) or m._cc_ctl.rt is not ctl.rt):
        raise _shape(ctl, _model_swapped(ctl, m), team)


# ---- the walk: validate everything first, change afterwards ----

def _walk(rt: Any, root: Any, agents: list, teams: list, seen: set) -> None:
    """Every agent and team reachable from `root` (participants, nested teams, wrapped agents, a Society-of-Mind inner
    team, agents and teams behind `AgentTool` / `TeamTool`), validated."""
    from autogen_agentchat.agents import (
        AssistantAgent,
        MessageFilterAgent,
        SocietyOfMindAgent,
        UserProxyAgent,
    )
    from autogen_agentchat.teams import (
        BaseGroupChat,
        GraphFlow,
        MagenticOneGroupChat,
        RoundRobinGroupChat,
        SelectorGroupChat,
        Swarm,
    )
    from autogen_agentchat.tools import AgentTool, TeamTool
    if id(root) in seen:
        return
    seen.add(id(root))
    existing = getattr(root, "_cc_ctl", None)
    if existing is not None and existing.rt is not rt:
        raise fw.refuse(rt, "unsupported_client", 400, "the object is already governed by another runtime",
                        integration=INTEGRATION)
    t = type(root)
    if isinstance(root, BaseGroupChat):
        if t not in (RoundRobinGroupChat, SelectorGroupChat, Swarm, MagenticOneGroupChat, GraphFlow):
            raise fw.refuse(rt, "unsupported_client", 400, f"{t.__name__} is not a team the embedded runtime governs "
                            "(round-robin, selector, swarm, Magentic-One, GraphFlow)", integration=INTEGRATION)
        parts = getattr(root, "_participants", None)
        if not isinstance(parts, list):
            raise fw.refuse(rt, "unsupported_framework_version", 400, "BaseGroupChat._participants is missing",
                            missing="BaseGroupChat._participants", integration=INTEGRATION)
        teams.append(root)
        if t in (SelectorGroupChat, MagenticOneGroupChat):
            if getattr(root, "_initialized", True) and existing is None:
                raise fw.refuse(rt, "unsupported_client", 400, f"{t.__name__} already ran: its manager holds the "
                                "model client; govern the team before its first run", integration=INTEGRATION)
            _check_model(rt, getattr(root, "_model_client", None), f"{t.__name__}.model_client")
        for p in parts:
            _walk(rt, p, agents, teams, seen)
        return
    if t not in (AssistantAgent, UserProxyAgent, SocietyOfMindAgent, MessageFilterAgent):
        raise fw.refuse(rt, "unsupported_client", 400, f"{t.__name__} is not an agent the embedded runtime governs "
                        "(AssistantAgent, UserProxyAgent, SocietyOfMindAgent, MessageFilterAgent)",
                        integration=INTEGRATION)
    agents.append(root)
    if t is AssistantAgent:
        for attr in ("_model_client", "_workbench"):
            if not hasattr(root, attr):
                raise fw.refuse(rt, "unsupported_framework_version", 400, f"AssistantAgent.{attr} is missing",
                                missing=f"AssistantAgent.{attr}", integration=INTEGRATION)
        _check_model(rt, root._model_client, f"{root.name}: model_client")
        for wb in root._workbench:
            if not callable(getattr(wb, "call_tool", None)):
                raise fw.refuse(rt, "unsupported_framework_version", 400, "a workbench has no call_tool",
                                missing="Workbench.call_tool", integration=INTEGRATION)
            for tool in list(getattr(wb, "_tools", None) or ()):
                if isinstance(tool, AgentTool):
                    _walk(rt, tool._agent, agents, teams, seen)
                elif isinstance(tool, TeamTool):
                    _walk(rt, tool._team, agents, teams, seen)
    elif t is SocietyOfMindAgent:
        _check_model(rt, root._model_client, f"{root.name}: model_client")
        _walk(rt, root._team, agents, teams, seen)
    elif t is MessageFilterAgent:
        _walk(rt, root._wrapped_agent, agents, teams, seen)


def _attach_agent(ctl: _Ctl, agent: Any) -> None:
    if getattr(agent, "_cc_ctl", None) is not None:
        return  # idempotent: the first call's binding stands
    if hasattr(agent, "_model_client") and agent._model_client is not None:
        wrapped = _wrap_model(ctl, agent._model_client)
        ctl.models.append(wrapped)
        agent._model_client = wrapped
    for wb in getattr(agent, "_workbench", None) or ():
        _patch_workbench(ctl, wb)
    _patch_entry(agent, ctl, ("on_messages",), ("on_messages_stream",), lambda: _still_ours_agent(ctl, agent))
    agent._cc_ctl = ctl


def _attach_team(ctl: _Ctl, team: Any) -> None:
    if getattr(team, "_cc_ctl", None) is not None:
        return
    if getattr(team, "_model_client", None) is not None:
        wrapped = _wrap_model(ctl, team._model_client)
        ctl.models.append(wrapped)
        team._model_client = wrapped
    _patch_entry(team, ctl, ("run",), ("run_stream",), lambda: _still_ours_team(ctl, team), kind="team")
    team._cc_ctl = ctl


def _govern(rt: Any, root: Any, user_token: Optional[str], project: Optional[str], conversation: Optional[str],
            thread: Optional[str], on_tool_refused: str, mcp_servers: Optional[Mapping]) -> None:
    if on_tool_refused not in ("result", "raise"):
        raise ValueError("on_tool_refused must be 'result' or 'raise'")
    fw.check_requires(INTEGRATION, REQUIRES)
    base = fw.Binding(user_token=user_token, project=project, conversation=conversation, thread=thread)
    agents: list = []
    teams: list = []
    _walk(rt, root, agents, teams, set())
    servers = {id(k): v for k, v in (mcp_servers or {}).items()}
    if any(not isinstance(v, str) or not v for v in servers.values()):
        raise TypeError("mcp_servers maps a workbench to its server name (a non-empty string)")
    group = getattr(root, "_cc_ctl", None)
    group = group.group if group is not None else _Group()
    for a in agents:
        _attach_agent(_Ctl(rt, base, group, on_tool_refused, servers), a)
    for t in teams:
        _attach_team(_Ctl(rt, base, group, on_tool_refused, servers), t)


def govern_agent(rt: Any, agent: Any, *, user_token: Optional[str] = None, project: Optional[str] = None,
                 conversation: Optional[str] = None, thread: Optional[str] = None, on_tool_refused: str = "result",
                 mcp_servers: Optional[Mapping] = None) -> Any:
    """Govern `agent` and what it reaches (agents and teams behind `AgentTool` / `TeamTool`, a Society-of-Mind inner
    team, a filtered agent's target): see the module docstring. Answers `agent`.

    `user_token` / `project`: who the agent acts for. `conversation` (an id) or `thread` (any string, digested by the
    core, FM10): the conversation. `on_tool_refused`: `"result"` (the model gets the refusal text as an error tool
    result, the run continues) or `"raise"` (`Refused` out of the run). `mcp_servers`: `{McpWorkbench: server name}`
    so that the tools of that workbench are keyed `mcp__<server>__<tool>` (FM6). Idempotent (the first call's binding
    stands).

    Refused (`Refused`, 400, nothing changed): `unsupported_client` (see the module docstring), `model_ungoverned` (a
    client of another runtime). `rt=None` (local mode): `agent` unchanged."""
    if rt is None:
        return fw.local_passthrough(agent, "govern_agent")
    _govern(rt, agent, user_token, project, conversation, thread, on_tool_refused, mcp_servers)
    return agent


def govern_team(rt: Any, team: Any, *, user_token: Optional[str] = None, project: Optional[str] = None,
                conversation: Optional[str] = None, thread: Optional[str] = None, on_tool_refused: str = "result",
                mcp_servers: Optional[Mapping] = None) -> Any:
    """`govern_agent` on every participant of a round-robin, selector, swarm, Magentic-One or GraphFlow team (nested
    teams too) and on the team's own model client, all sharing the team's run: one `run` / `run_stream` = one run
    (FM9). Answers `team`. `rt=None`: unchanged."""
    if rt is None:
        return fw.local_passthrough(team, "govern_team")
    from autogen_agentchat.teams import BaseGroupChat
    if not isinstance(team, BaseGroupChat):
        raise fw.refuse(rt, "unsupported_client", 400, f"{type(team).__name__} is not an AutoGen team",
                        integration=INTEGRATION)
    _govern(rt, team, user_token, project, conversation, thread, on_tool_refused, mcp_servers)
    return team
