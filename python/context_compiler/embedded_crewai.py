"""Governed CrewAI crews on the embedded runtime (C3 R5b, FM22 family; plan 2026-11-02 Task T1).

    from crewai import Agent, Crew, Task
    from crewai.llms.providers.anthropic.completion import AnthropicCompletion
    from context_compiler.embedded import Runtime
    from context_compiler.embedded_crewai import govern_crew

    rt = Runtime.from_env()                                  # None in local mode: govern_crew hands the crew back
    llm = AnthropicCompletion(model="claude-haiku-4-5", api_key=...)     # or OpenAICompletion; see below
    crew = govern_crew(rt, Crew(agents=[Agent(role=..., goal=..., backstory=..., llm=llm, tools=[...])],
                                tasks=[...]), user_token=tok, project=None, conversation=None)
    result = crew.kickoff(inputs={...})                      # or kickoff_async / akickoff / kickoff_for_each

Tested against `crewai` 1.15.34 (the only version run so far; `embedded_frameworks.SUPPORTED["crewai"]`). What each
piece does (it decides nothing; verdicts come from the Rust core):

- Models (FM2, FM3). CrewAI builds an agent's LLM from a model string: `LLM("anthropic/...")` / `LLM("openai/...")`
  resolve to the NATIVE provider classes `AnthropicCompletion` and `OpenAICompletion`, which hold one sync and one async
  provider SDK client (`_client`, `_async_client`); every other model string falls back to `litellm` or to another native
  class (Azure, Bedrock, Gemini, the OpenAI-compatible families). `govern_crew` accepts exactly those two classes (exact
  types: subclasses may route elsewhere; `OpenAICompletion` only with `api="completions"`) and wraps both clients in
  place with `rt.wrap` (`require_acting` when a person is bound). Everything else the crew can call a model with
  (agents, the manager agent and `manager_llm`, `function_calling_llm`, a `planning_llm`, `chat_llm`, an agent's
  `planning_config.llm`) must be one of the two, else `unsupported_client` and nothing is changed. A model string where an
  object is needed (`manager_llm="gpt-4o"`, `planning=True` without a `planning_llm`) is refused too: CrewAI would build an
  ungoverned LLM from it at kickoff. Crew `memory`, `knowledge` and an agent's `a2a` are refused (their embedding / agent
  calls do not go through a governed chat client).
- Tools (FM5, FM7). CrewAI's `pre_tool_call` interception point runs before every tool execution on every path (native
  function calling, the ReAct text loop, async, delegation tools, MCP tools): a global hook asks the core
  (`embedded_frameworks.check_tool`) and answers a refusal in CrewAI's own mechanism: it aborts the call (`HookAborted`), the
  tool never runs, and the `post_tool_call` hook replaces the "blocked by hook" result with the refusal text
  `AgentQila refused this tool call (<code>).`, so the model gets a tool result and the run continues. A tool that
  cannot be checked never runs (FM8): CrewAI swallows every other exception a hook raises (fail-open), so the hook turns
  any error into an abort. The key is the model-facing tool name (CrewAI's `sanitize_tool_name`); a `MCPNativeTool` /
  `MCPToolWrapper` is keyed `mcp__<server>__<tool>` from the server name and tool name CrewAI itself holds (FM6).
- Runs (FM9). `execution_start` / `execution_end` fire exactly once around every `Crew.kickoff` (and its async / streaming
  / `kickoff_for_each` forms, which copy the crew: the copy's LLM objects are shallow copies that share the wrapped
  clients, which is how a copy is recognised as governed). The start hook mints the run id and enters
  `rt.acting_as(person, project, run, conversation)`; CrewAI copies the context into every thread and task it starts, so
  the model calls and tool checks of the kickoff all run inside it. One kickoff = one run; the next kickoff is a new run.
  A tool of a governed agent that runs outside any crew kickoff (`agent.kickoff`) is still checked, in its own run.
- Per call (FM3): the `pre_model_call` hook refuses (`model_ungoverned`, 400) an LLM that is not this runtime's, before
  any request: an agent LLM swapped in after governing, or one an `llm_overlay` put in at kickoff. A crew whose LLMs
  are no longer all governed is refused at kickoff start.

Local mode (`rt is None`): the crew comes back unchanged.

What is not governed: `Crew.test` / `train` / evaluation (their LLMs are built outside the kickoff), embeddings, the
CrewAI platform's own services, and any hook an application removes after attaching
(`crewai.hooks.clear_all_global_hooks()` removes the tool checks; the next `govern_crew` puts them back)."""
from __future__ import annotations

import contextvars
import dataclasses
import functools
import threading
import uuid
import weakref
from typing import Any, Mapping, Optional

from context_compiler import embedded as emb
from context_compiler import embedded_exec as xe
from context_compiler import embedded_frameworks as fw
from context_compiler.embedded import Refused

FRAMEWORK = "crewai"  # the framework name in the conversation digest (FM10)
INTEGRATION = "crewai"  # the SUPPORTED / REQUIRES integration name

fw.SUPPORTED.setdefault(INTEGRATION, {"crewai": {"min": "1.15.34", "latest": "1.15.34"}})

_ALTERNATIVES = ("crewai.llms.providers.anthropic.completion.AnthropicCompletion or "
                 "crewai.llms.providers.openai.completion.OpenAICompletion (LLM(\"anthropic/<model>\") / "
                 "LLM(\"openai/<model>\") build them)")
_CTL_ATTR = "_cc_crewai_ctl"  # on a wrapped provider client: the control record that governed it
_MAX_REFUSALS = 4096


def _points() -> bool:
    from crewai.hooks.dispatch import InterceptionPoint as P
    return all(hasattr(P, n) for n in ("EXECUTION_START", "EXECUTION_END", "PRE_MODEL_CALL", "POST_MODEL_CALL", "PRE_TOOL_CALL",
                                       "POST_TOOL_CALL"))


def _hook_lists() -> bool:
    from crewai.hooks.dispatch import InterceptionPoint as P
    from crewai.hooks.dispatch import get_global_hook_list
    return all(isinstance(get_global_hook_list(p), list) for p in (P.EXECUTION_START, P.EXECUTION_END, P.PRE_MODEL_CALL,
                                                                   P.PRE_TOOL_CALL, P.POST_TOOL_CALL))


def _provider_clients() -> bool:
    from crewai.llms.providers.anthropic.completion import AnthropicCompletion
    from crewai.llms.providers.openai.completion import OpenAICompletion
    return all(hasattr(c, n) for c in (AnthropicCompletion, OpenAICompletion)
               for n in ("_get_sync_client", "_get_async_client", "_build_sync_client", "call", "acall"))


def _contexts() -> bool:
    import inspect
    from crewai.hooks.contexts import ExecutionEndContext, ExecutionStartContext
    from crewai.hooks.llm_hooks import LLMCallHookContext
    from crewai.hooks.tool_hooks import ToolCallHookContext
    tool = inspect.signature(ToolCallHookContext.__init__).parameters
    return ("crew" in {f.name for f in dataclasses.fields(ExecutionStartContext)}
            and "crew" in {f.name for f in dataclasses.fields(ExecutionEndContext)}
            and all(p in tool for p in ("tool_name", "tool_input", "tool", "agent", "crew", "tool_result"))
            and "llm" in inspect.signature(LLMCallHookContext.__init__).parameters)


def _mcp_tools() -> bool:
    from crewai.tools.mcp_native_tool import MCPNativeTool
    from crewai.tools.mcp_tool_wrapper import MCPToolWrapper
    return all(hasattr(c, n) for c in (MCPNativeTool, MCPToolWrapper) for n in ("server_name", "original_tool_name"))


#: FM27 (step 0): what the integration relies on. The model clients (`_client`, `_async_client` of the two native
#: provider classes) are instance attributes: they are asserted per model at attach.
REQUIRES = [
    "crewai:Crew", "crewai:Agent", "crewai.llms.base_llm:BaseLLM",
    "crewai.llms.providers.anthropic.completion:AnthropicCompletion",
    "crewai.llms.providers.openai.completion:OpenAICompletion",
    "crewai.hooks.dispatch:InterceptionPoint", "crewai.hooks.dispatch:HookAborted",
    "crewai.hooks.dispatch:register", "crewai.hooks.tool_hooks:run_before_tool_call_hooks",
    "crewai.hooks.tool_hooks:run_after_tool_call_hooks", "crewai.utilities.string_utils:sanitize_tool_name",
    ("InterceptionPoint.{EXECUTION_START, EXECUTION_END, PRE_MODEL_CALL, PRE_TOOL_CALL, POST_TOOL_CALL}", _points),
    ("global hook lists per interception point", _hook_lists),
    ("native provider clients (_get_sync_client / _get_async_client)", _provider_clients),
    ("hook contexts (crew / tool_input / tool_result / llm)", _contexts),
    ("MCPNativeTool / MCPToolWrapper .server_name / .original_tool_name", _mcp_tools),
]

_STATE: dict = {}
_LOCK = threading.RLock()
#: id(tool_input) -> (tool_input, refusal text): a tool call the pre hook aborted, until the post hook answers it.
_REFUSALS: dict = {}
#: id(crew) -> (weakref(crew), _Ctl): the crews `govern_crew` was called on (copies are found through their clients).
_CREWS: dict = {}
#: id(crew) -> _Active: kickoffs in flight (start hook -> end hook).
_LIVE: dict = {}
_ACTIVE: contextvars.ContextVar = contextvars.ContextVar("cc_crewai_active", default=None)


# ---- the control record ----

class _Ctl:
    """What one `govern_crew` call stands for: the runtime and the static binding, shared by the crew, its copies and
    every LLM it governed."""

    def __init__(self, rt: Any, base: fw.Binding):
        self.rt, self.base = rt, base

    @property
    def person(self) -> bool:
        return self.base.user_token is not None


@dataclasses.dataclass
class _Active:
    """One kickoff in flight."""
    ctl: _Ctl
    run: str
    scope: Any
    previous: Any
    team: Any = None      # the `team` execution scope (embedded_exec.ExecScope) of this kickoff
    acting: Any = None    # the acting record (run, person) the lifecycle events are emitted under
    lock: Any = dataclasses.field(default_factory=threading.Lock)
    attempts: dict = dataclasses.field(default_factory=dict)   # tool_usage_started event id -> ToolAttempt
    started: dict = dataclasses.field(default_factory=dict)    # exec id -> start ts (ms) of a structure node
    tries: dict = dataclasses.field(default_factory=dict)      # (task id, agent id) -> executions seen (retries)
    open: dict = dataclasses.field(default_factory=dict)       # exec id -> type of a task / agent node not yet ended
    agent_errors: dict = dataclasses.field(default_factory=dict)  # task id -> agent error events waiting for the task's class
    task_class: dict = dataclasses.field(default_factory=dict)    # task id -> (phase, error class) of its TaskFailedEvent
    attempt_of: dict = dataclasses.field(default_factory=dict)    # agent exec id -> (op_id, attempt) its start event named
    capped: set = dataclasses.field(default_factory=set)         # exec ids of agent executions ended by their loop cap


def _aborted(r: Refused) -> BaseException:
    """`r` as an exception CrewAI's dispatcher propagates: a `HookAborted` that is also the `Refused` (every other
    exception a hook raises is swallowed by CrewAI, which would let the call through)."""
    cls = _STATE.get("aborted")
    if cls is None:
        from crewai.hooks.dispatch import HookAborted
        cls = _STATE["aborted"] = type("RefusedHookAborted", (Refused, HookAborted), {"__module__": __name__})
    out = cls.__new__(cls)
    out.__dict__.update(r.__dict__)
    out.args = r.args
    out.reason = r.args[0] if r.args and isinstance(r.args[0], str) else r.code
    out.source = "context_compiler"
    return out


def _abort_plain(reason: str) -> BaseException:
    from crewai.hooks.dispatch import HookAborted
    return HookAborted(reason, source="context_compiler")


# ---- LLM classes and clients ----

def _provider_classes() -> tuple:
    from crewai.llms.providers.anthropic.completion import AnthropicCompletion
    from crewai.llms.providers.openai.completion import OpenAICompletion
    return AnthropicCompletion, OpenAICompletion


def _check_llm_class(rt: Any, llm: Any, where: str) -> None:
    """Only the exact native Anthropic and OpenAI (chat completions) classes are governed (FM2)."""
    Anthropic, OpenAI = _provider_classes()
    if type(llm) is Anthropic:
        return
    if type(llm) is OpenAI:
        if getattr(llm, "api", "completions") != "completions":
            raise fw.refuse(rt, "unsupported_client", 400, f"{where}: OpenAICompletion(api={llm.api!r}) is not governed "
                            "by the embedded runtime (the Responses API); use api=\"completions\"", integration=INTEGRATION)
        return
    name = type(llm).__name__
    if llm is None or isinstance(llm, str):
        raise fw.refuse(rt, "unsupported_client", 400, f"{where}: a model name or no model ({name}) is not governed: "
                        f"CrewAI would build an ungoverned LLM from it; give {_ALTERNATIVES}", integration=INTEGRATION)
    raise fw.refuse(rt, "unsupported_client", 400, f"{where}: {name} is not governed by the embedded runtime (it governs "
                    f"the Anthropic and OpenAI chat APIs only); use {_ALTERNATIVES}", integration=INTEGRATION)


def _clients_of(llm: Any) -> tuple:
    return getattr(llm, "_client", None), getattr(llm, "_async_client", None)


def _llm_governed_by(llm: Any, ctl: _Ctl) -> bool:
    """Both clients of `llm` are wrapped by `ctl`'s runtime (and governed for `ctl`'s crew)."""
    from context_compiler import embedded_clients
    try:
        Anthropic, OpenAI = _provider_classes()
        if type(llm) not in (Anthropic, OpenAI):
            return False
        pair = _clients_of(llm)
        return all(c is not None and embedded_clients.governed_by(c) is ctl.rt and getattr(c, _CTL_ATTR, None) is ctl
                   for c in pair)
    except Exception:  # noqa: BLE001
        return False


def _latch(client: Any) -> None:
    adapter = getattr(getattr(client, "_client", None), "_cc_embedded", None)
    if adapter is not None:
        adapter.require_acting = True


def _adopt(rt: Any, client: Any, ctl: _Ctl) -> None:
    from context_compiler import embedded_clients
    owner = embedded_clients.governed_by(client)
    if owner is None:
        fw.wrap_client(rt, client, require_acting=ctl.person)
    elif owner is not rt:
        raise fw.refuse(rt, "model_ungoverned", 400, "the model client is governed by another runtime",
                        integration=INTEGRATION)
    elif ctl.person:
        _latch(client)
    mine = getattr(client, _CTL_ATTR, None)
    if mine is not None and mine is not ctl:
        raise fw.refuse(rt, "unsupported_client", 400, "the LLM is already governed for another govern_crew call; give "
                        "each governed crew its own LLM objects", integration=INTEGRATION)


def _materialise(rt: Any, llm: Any, where: str) -> tuple:
    """The two provider clients of `llm`, built now when CrewAI deferred them (no API key at construction)."""
    try:
        pair = (llm._get_sync_client(), llm._get_async_client())
    except Exception as e:  # noqa: BLE001 - a missing key surfaces as ValueError; any failure leaves nothing to wrap
        raise fw.refuse(rt, "unsupported_client", 400, f"{where}: the provider clients could not be built "
                        f"({type(e).__name__}); set the API key before govern_crew", integration=INTEGRATION) from None
    return pair


def _local_token_count(messages: Any, tools: Any = None, response_model: Any = None) -> int:
    """CrewAI's own fallback estimate (one token per four characters, rounded up) without its per-call warning."""
    from crewai.utilities.message_utils import message_content_text
    if isinstance(messages, str):
        return (len(messages) + 3) // 4
    return (sum(len(message_content_text(m)) for m in messages) + 3) // 4


def _count_locally(llm: Any) -> None:
    """CrewAI counts the prompt before every OpenAI call with `POST /responses/input_tokens`: a second full copy of the
    prompt to the provider per model call, a request the runtime does not account (it carries no usage). A governed LLM
    answers the count locally instead (CrewAI's own fallback estimate): the prompt is sent once, through the governed
    chat call only. The Anthropic LLM counts through its own governed call and is left as it is."""
    Anthropic, OpenAI = _provider_classes()
    if type(llm) is OpenAI:
        object.__setattr__(llm, "get_input_tokens_count", _local_token_count)


def _govern_llm(rt: Any, llm: Any, ctl: _Ctl, where: str) -> None:
    from context_compiler import embedded_clients
    pair = _materialise(rt, llm, where)
    _count_locally(llm)
    for client in pair:
        if not hasattr(client, "_client") or embedded_clients.http_module(client._client) is None:
            raise fw.refuse(rt, "unsupported_framework_version", 400, f"{where}: the provider client is not an SDK client",
                            missing="LLM._client", integration=INTEGRATION)
    for client in pair:
        _adopt(rt, client, ctl)
    for client in pair:
        setattr(client, _CTL_ATTR, ctl)


# ---- the crew's LLMs ----

def _agents_of(crew: Any) -> list:
    agents = list(getattr(crew, "agents", None) or ())
    manager = getattr(crew, "manager_agent", None)
    if manager is not None:
        agents.append(manager)
    return agents


def _llms_of(crew: Any) -> list:
    """Every `(where, llm)` the crew may call a model with, in a stable order. A value that is a model name or missing
    where one is needed is listed as is (the class check refuses it)."""
    out: list = []
    for i, a in enumerate(_agents_of(crew)):
        out.append((f"agents[{i}].llm", getattr(a, "llm", None)))
        if getattr(a, "function_calling_llm", None) is not None:
            out.append((f"agents[{i}].function_calling_llm", a.function_calling_llm))
        cfg = getattr(a, "planning_config", None)
        if cfg is not None and getattr(cfg, "llm", None) is not None:
            out.append((f"agents[{i}].planning_config.llm", cfg.llm))
    for name in ("manager_llm", "function_calling_llm", "planning_llm", "chat_llm"):
        if getattr(crew, name, None) is not None:
            out.append((f"crew.{name}", getattr(crew, name)))
    return out


def _unsupported_features(rt: Any, crew: Any) -> None:
    """Model and embedding calls outside the governed chat clients: refused rather than left ungoverned."""
    def bad(what: str) -> Refused:
        return fw.refuse(rt, "unsupported_client", 400, f"{what} is not governed by the embedded runtime (its model or "
                         "embedding calls do not go through a governed chat client); remove it", integration=INTEGRATION)
    if getattr(crew, "memory", None):
        raise bad("crew memory")
    if getattr(crew, "knowledge_sources", None) or getattr(crew, "knowledge", None):
        raise bad("crew knowledge")
    if getattr(crew, "planning", None) and getattr(crew, "planning_llm", None) is None:
        raise bad("crew planning without a planning_llm (CrewAI would use its default model)")
    for i, a in enumerate(_agents_of(crew)):
        if getattr(a, "memory", None):
            raise bad(f"agents[{i}].memory")
        if getattr(a, "knowledge_sources", None) or getattr(a, "knowledge", None):
            raise bad(f"agents[{i}] knowledge")
        if getattr(a, "a2a", None):
            raise bad(f"agents[{i}].a2a")


# ---- finding what is governed ----

def _ctl_of_llm(llm: Any) -> Optional[_Ctl]:
    for c in _clients_of(llm):
        got = getattr(c, _CTL_ATTR, None)
        if got is not None:
            return got
    return None


def _ctl_of_crew(crew: Any) -> Optional[_Ctl]:
    """The control record governing `crew`: the one `govern_crew` registered for this very object, else the one its LLMs
    carry (a copy made by `kickoff_for_each` has new agents with shallow-copied LLMs that share the wrapped clients)."""
    with _LOCK:
        hit = _CREWS.get(id(crew))
        if hit is not None and hit[0]() is crew:
            return hit[1]
    for _, llm in _llms_of(crew):
        got = _ctl_of_llm(llm)
        if got is not None:
            return got
    return None


def _ctl_of_agent(agent: Any) -> Optional[_Ctl]:
    return _ctl_of_llm(getattr(agent, "llm", None)) if agent is not None else None


def _check_crew(ctl: _Ctl, crew: Any) -> None:
    """Every LLM the crew holds is governed by `ctl`, else `Refused("model_ungoverned")`."""
    if not fw.wrap_models_enabled():
        return
    for where, llm in _llms_of(crew):
        if not _llm_governed_by(llm, ctl):
            raise fw.refuse(ctl.rt, "model_ungoverned", 400, f"{where} ({type(llm).__name__}) is not governed by this "
                            "runtime (swapped in after govern_crew?)", integration=INTEGRATION)


# ---- execution lifecycle (auto-instrumentation phase 3): public hooks and the public event bus only ----
#
# Nothing here decides or changes anything; a failure to record is counted (`records_dropped`) and ignored. Structure
# comes from what CrewAI itself says: the `execution_start` / `execution_end` hooks (the crew: a `team`), the event bus
# (`task_started` / `agent_execution_started` and their ends: a `custom` "task" node and an `agent` node under it) and the
# framework's own parent links (`parent_event_id`). The event bus runs its handlers in a thread pool, in no fixed order,
# so every node's exec id is derived from CrewAI's event id (`_nid`): a hook running in the executing thread (a tool
# check, a model call) names its parent agent by the same derivation and never waits for a handler. Parentage is never
# taken from names or timing. Content-free: roles / task names are labels marked as derived from data (dropped under a
# restrictive privacy profile); no prompt, argument, result or error text is read.

#: event-bus handler registration done once per process (the handlers decide through `_ACTIVE`, so they are inert for
#: crews that are not governed).
_EVENTS: dict = {}
#: id(messages) -> (messages, context var token): the model call a `pre_model_call` hook put an agent into.
_MODEL_TOKENS: dict = {}
_MAX_ATTEMPTS = 4096


def _drop(rt: Any) -> None:
    try:
        with rt._lock:
            rt._counts["records_dropped"] += 1
    except Exception:  # noqa: BLE001
        pass


def _nid(active: _Active, event_id: str) -> str:
    """The exec id of the node CrewAI's event `event_id` opened: the same on every thread, in any handler order."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"{active.run}|{event_id}").hex


def _stack() -> tuple:
    """CrewAI's own scope stack for this thread: ((event id, event type), ...), outermost first."""
    try:
        from crewai.events import event_context
        return tuple(event_context._event_id_stack.get())
    except Exception:  # noqa: BLE001
        return ()


def _enclosing(kind: str) -> Optional[str]:
    for eid, typ in reversed(_stack()):
        if typ == kind:
            return eid
    return None


def _agent_exec(active: _Active) -> Optional[str]:
    eid = _enclosing("agent_execution_started")
    return _nid(active, eid) if eid else None


def _ts(event: Any) -> Optional[int]:
    try:
        return int(event.timestamp.timestamp() * 1000)
    except Exception:  # noqa: BLE001
        return None


def _label(active: _Active, text: Any, fallback: str) -> str:
    if isinstance(text, str) and xe.label_ok(text):
        try:
            return xe.clean_label(active.ctl.rt, text, True) or fallback
        except ValueError:
            pass
    return fallback


def _put(active: _Active, fields: dict) -> None:
    if active.acting is not None:
        xe.emit(active.ctl.rt, active.acting, fields)


class _under_agent:
    """Inside, the current execution is the agent CrewAI is running (so a tool check or a model call is its child)."""

    def __init__(self, active: _Active):
        self._active, self._tok = active, None

    def __enter__(self) -> "_under_agent":
        try:
            aid = _agent_exec(self._active)
            if aid:
                self._tok = emb._ACTING.set(dataclasses.replace(emb._ACTING.get(), exec=aid))
        except Exception:  # noqa: BLE001
            self._tok = None
        return self

    def __exit__(self, *exc: Any) -> bool:
        if self._tok is not None:
            try:
                emb._ACTING.reset(self._tok)
            except Exception:  # noqa: BLE001
                pass
        return False


def _team_enter(active: _Active, crew: Any) -> None:
    try:
        active.acting = dataclasses.replace(emb._ACTING.get(), run=active.run)
        name = getattr(crew, "name", None)
        team = active.ctl.rt.exec_scope("team", name if isinstance(name, str) and xe.label_ok(name) else None)
        team.__enter__()
        active.team = team
    except Exception:  # noqa: BLE001 - telemetry never refuses a kickoff
        _drop(active.ctl.rt)


def _team_exit(active: _Active, ctx: Any) -> None:
    team, active.team = active.team, None
    if team is None:
        return
    try:
        from crewai.events.event_bus import crewai_event_bus
        crewai_event_bus.flush(timeout=5.0)  # the task / agent / tool ends are handled before the team ends
    except Exception:  # noqa: BLE001
        pass
    try:
        _flush_agent_errors(active)
    except Exception:  # noqa: BLE001
        _drop(active.ctl.rt)
    try:
        failed = getattr(ctx, "status", "completed") == "failed"
        err = getattr(ctx, "error", None) if failed else None
        if failed and not isinstance(err, BaseException):
            err = RuntimeError("kickoff failed")
        team.__exit__(type(err) if err is not None else None, err, None)
    except Exception:  # noqa: BLE001
        _drop(active.ctl.rt)


def _model_enter(active: _Active, ctx: Any) -> None:
    try:
        aid = _agent_exec(active)
        messages = getattr(ctx, "messages", None)
        if aid is None or messages is None:
            return
        tok = emb._ACTING.set(dataclasses.replace(emb._ACTING.get(), exec=aid))
        with _LOCK:
            if len(_MODEL_TOKENS) >= _MAX_ATTEMPTS:
                _MODEL_TOKENS.pop(next(iter(_MODEL_TOKENS)), None)
            _MODEL_TOKENS[id(messages)] = (messages, tok)
    except Exception:  # noqa: BLE001
        pass


def _model_leave(ctx: Any) -> None:
    try:
        messages = getattr(ctx, "messages", None)
        with _LOCK:
            hit = _MODEL_TOKENS.pop(id(messages), None)
        if hit is not None and hit[0] is messages:
            emb._ACTING.reset(hit[1])
    except Exception:  # noqa: BLE001 - another context than the one that set it: the var is not ours to reset
        pass


def _tool_seen(active: _Active, ctx: Any, check: Any, key: str) -> None:
    """Remember the attempt of this tool call under CrewAI's `tool_usage_started` event (the event bus ends it);
    a call that could not be checked is recorded as denied (it never runs)."""
    try:
        stack = _stack()
        top = stack[-1] if stack else None
        sid = top[0] if top and top[1] == "tool_usage_started" else None
        att = check.verdict.attempt if check.verdict is not None else None
        if check.verdict is None and not check.allowed:
            aid = _agent_exec(active)
            _put(active, {"exec_id": uuid.uuid4().hex, "type": "tool", "phase": "denied",
                          "parent_exec_id": aid or (active.team.exec_id if active.team else None),
                          "tool": key if emb.ok_id(key) else None,
                          "error_class": xe.error_class(check.error) if check.error is not None else "refused"})
            return
        if att is not None and att.allowed and sid is not None:
            with active.lock:
                if len(active.attempts) >= _MAX_ATTEMPTS:
                    active.attempts.pop(next(iter(active.attempts)), None)
                active.attempts[sid] = att
    except Exception:  # noqa: BLE001
        _drop(active.ctl.rt)


def _on_task_started(source: Any, event: Any) -> None:
    active = _ACTIVE.get()
    if active is None or active.team is None:
        return
    try:
        task = getattr(event, "task", None)
        with active.lock:
            att = active.attempts.get(event.parent_event_id)
        parent = att.exec_id if att is not None else active.team.exec_id  # a delegation runs under the tool that did it
        eid = _nid(active, event.event_id)
        ts = _ts(event)
        active.started[eid] = ts
        active.open[eid] = "custom"
        _put(active, {"exec_id": eid, "type": "custom", "phase": "started", "parent_exec_id": parent, "ts": ts,
                      "label": _label(active, getattr(task, "name", None), "task")})
    except Exception:  # noqa: BLE001
        _drop(active.ctl.rt)


def _end(active: _Active, event: Any, type_: str, phase: str, error_class: Optional[str] = None) -> None:
    sid = getattr(event, "started_event_id", None)
    if not sid:
        return
    eid = _nid(active, sid)
    ts = _ts(event)
    active.open.pop(eid, None)
    t0 = active.started.pop(eid, None)
    if type_ == "agent" and eid in active.capped and phase in ("succeeded", "failed"):
        phase, error_class = "failed", "loop_cap"  # CrewAI forced a final answer at `max_iter`: the agent did not finish itself
    ms = max(0, ts - t0) if ts is not None and t0 is not None else None
    fields = {"exec_id": eid, "type": type_, "phase": phase, "error_class": error_class, "ts": ts, "duration_ms": ms}
    attempt = active.attempt_of.pop(eid, None)
    if attempt is not None:
        fields.update(op_id=attempt[0], attempt=attempt[1])
    _put(active, fields)


def _on_task_ended(source: Any, event: Any) -> None:
    active = _ACTIVE.get()
    if active is None:
        return
    try:
        if getattr(event, "type", "") == "task_failed":
            cls = getattr(event, "error_type", None)
            ec = xe.error_class(cls) if isinstance(cls, type) else "other"
            phase = "timed_out" if ec == "timeout" else "cancelled" if ec == "cancelled" else "failed"
            _end(active, event, "custom", phase, ec)
            _agents_failed(active, event, phase, ec)
        else:
            _end(active, event, "custom", "succeeded")
    except Exception:  # noqa: BLE001
        _drop(active.ctl.rt)


def _on_agent_started(source: Any, event: Any) -> None:
    active = _ACTIVE.get()
    if active is None or active.team is None:
        return
    try:
        task, agent = getattr(event, "task", None), getattr(event, "agent", None)
        task_id = str(task.id) if getattr(task, "id", None) is not None else None
        agent_id = str(agent.id) if getattr(agent, "id", None) is not None else None
        parent = (_nid(active, event.parent_event_id) if task_id and event.parent_event_id
                  else active.team.exec_id)
        with active.lock:  # the same task run by the same agent again: a retry of one logical operation
            n = active.tries.get((task_id, agent_id), 0)
            active.tries[(task_id, agent_id)] = n + 1
        op = f"task-{task_id}" if task_id else None
        eid = _nid(active, event.event_id)
        ts = _ts(event)
        active.started[eid] = ts
        active.open[eid] = "agent"
        fields = {"exec_id": eid, "type": "agent", "phase": "started", "parent_exec_id": parent, "ts": ts,
                  "label": _label(active, getattr(agent, "role", None), "agent")}
        if op and emb.ok_id(op):
            fields.update(op_id=op, attempt=n)
            active.attempt_of[eid] = (op, n)  # the end names the same attempt, or the tree leaves the node `incomplete`
            if n:
                fields["retry_layer"] = "workflow"
        _put(active, fields)
    except Exception:  # noqa: BLE001
        _drop(active.ctl.rt)


def _task_key(event: Any) -> Optional[str]:
    tid = getattr(getattr(event, "task", None), "id", None)
    return str(tid) if tid is not None else None


def _agents_failed(active: _Active, event: Any, phase: str, ec: str) -> None:
    """A task failed: the class CrewAI reports for it (`TaskFailedEvent.error_type`, the exception class) ends the failed
    agent executions of that task that were waiting for it (`AgentExecutionErrorEvent.error` is only text)."""
    tid = _task_key(event)
    if tid is None:
        return
    with active.lock:
        active.task_class[tid] = (phase, ec)
        waiting = active.agent_errors.pop(tid, [])
    for ev in waiting:
        _end(active, ev, "agent", phase, ec)


def _flush_agent_errors(active: _Active) -> None:
    """Failed agents whose task never reported a class: ended `failed` / `other` (the text is never read)."""
    with active.lock:
        waiting = [ev for evs in active.agent_errors.values() for ev in evs]
        active.agent_errors.clear()
    for ev in waiting:
        _end(active, ev, "agent", "failed", "other")


def _on_agent_ended(source: Any, event: Any) -> None:
    active = _ACTIVE.get()
    if active is None:
        return
    try:
        if getattr(event, "type", "") == "agent_execution_error":
            tid = _task_key(event)
            with active.lock:
                known = active.task_class.get(tid) if tid is not None else None
                if known is None:
                    active.agent_errors.setdefault(tid, []).append(event)
            if known is not None:
                _end(active, event, "agent", known[0], known[1])
        else:
            _end(active, event, "agent", "succeeded")
    except Exception:  # noqa: BLE001
        _drop(active.ctl.rt)


def _on_tool_ended(source: Any, event: Any) -> None:
    active = _ACTIVE.get()
    if active is None:
        return
    try:
        sid = getattr(event, "started_event_id", None)
        with active.lock:
            att = active.attempts.pop(sid, None) if sid else None
        if att is None:  # denied (never started) or not one this runtime checked
            return
        if getattr(event, "type", "") == "tool_usage_error":
            err = getattr(event, "error", None)
            phase = xe.classify_exit(err)[0] if isinstance(err, BaseException) else "failed"
            if phase == "timed_out":
                att.timed_out()
            elif phase == "cancelled":
                att.cancelled()
            else:
                att.failed(err)
        elif getattr(event, "failure", None) is not None:  # the tool ran and reported that it did not succeed
            att.failed("other")
        else:
            att.succeeded()
    except Exception:  # noqa: BLE001
        _drop(active.ctl.rt)


def _install_events() -> None:
    """Subscribe to the public event bus (once per process)."""
    with _LOCK:
        if _EVENTS.get("done"):
            return
        try:
            from crewai.events.event_bus import crewai_event_bus as bus
            from crewai.events.types.agent_events import (AgentExecutionCompletedEvent, AgentExecutionErrorEvent,
                                                           AgentExecutionStartedEvent)
            from crewai.events.types.task_events import TaskCompletedEvent, TaskFailedEvent, TaskStartedEvent
            from crewai.events.types.tool_usage_events import ToolUsageErrorEvent, ToolUsageFinishedEvent
            for ev, fn in ((TaskStartedEvent, _on_task_started), (TaskCompletedEvent, _on_task_ended),
                           (TaskFailedEvent, _on_task_ended), (AgentExecutionStartedEvent, _on_agent_started),
                           (AgentExecutionCompletedEvent, _on_agent_ended), (AgentExecutionErrorEvent, _on_agent_ended),
                           (ToolUsageFinishedEvent, _on_tool_ended), (ToolUsageErrorEvent, _on_tool_ended)):
                bus.on(ev)(fn)
            _EVENTS["done"] = True
        except Exception:  # noqa: BLE001 - governance does not depend on the lifecycle events
            pass


# ---- the hooks ----

def _pre_start(ctx: Any) -> None:
    """`execution_start`: a governed crew mints the run id and enters the binding for the whole kickoff."""
    crew = getattr(ctx, "crew", None)
    if crew is None:
        return None
    try:
        ctl = _ctl_of_crew(crew)
        if ctl is None:
            return None
        _check_crew(ctl, crew)
        run = fw.new_run_id()
        scope = ctl.base.scope(ctl.rt, FRAMEWORK, run)
        scope.__enter__()
        active = _Active(ctl, run, scope, _ACTIVE.get())
        _team_enter(active, crew)
        with _LOCK:
            _LIVE[id(crew)] = active
        _ACTIVE.set(active)
        return None
    except Refused as r:
        raise _aborted(r) from None
    except BaseException as e:  # noqa: BLE001 - fail closed: CrewAI swallows anything but HookAborted
        if type(e).__name__ == "RefusedHookAborted":
            raise
        raise _abort_plain(f"kickoff refused ({type(e).__name__})") from None


def _post_end(ctx: Any) -> None:
    """`execution_end` (success and failure): leave the binding the start hook entered."""
    crew = getattr(ctx, "crew", None)
    with _LOCK:
        active = _LIVE.pop(id(crew), None) if crew is not None else None
    if active is None:
        return None
    _close(active, ctx)
    return None


def _close(active: _Active, ctx: Any) -> None:
    _ACTIVE.set(active.previous)
    _team_exit(active, ctx)
    try:
        active.scope.__exit__(None, None, None)
    except Exception:  # noqa: BLE001 - another context than the start's (a context var token cannot cross): harmless
        pass


@dataclasses.dataclass
class _Abandoned:
    """The `execution_end` context of a kickoff that ended by a `BaseException` (cancellation, interrupt): CrewAI
    dispatches the end hook for `Exception` only."""
    status: str
    error: BaseException


def _abandon(active: _Active, exc: BaseException) -> None:
    """Finalise what a kickoff left open when `exc` (a `BaseException` CrewAI did not report) ended it: tool attempts,
    task / agent nodes, then the team. Telemetry only."""
    phase, ec = xe.classify_exit(exc)
    try:
        from crewai.events.event_bus import crewai_event_bus
        crewai_event_bus.flush(timeout=5.0)
    except Exception:  # noqa: BLE001
        pass
    try:
        _flush_agent_errors(active)
        with active.lock:
            attempts, active.attempts = list(active.attempts.values()), {}
            nodes, active.open = list(active.open.items()), {}
        for att in attempts:
            if phase == "cancelled":
                att.cancelled()
            elif phase == "timed_out":
                att.timed_out()
            else:
                att.failed(exc)
        for eid, typ in nodes:
            _put(active, {"exec_id": eid, "type": typ, "phase": phase, "error_class": ec})
    except Exception:  # noqa: BLE001
        _drop(active.ctl.rt)


def _sweep(ctl: _Ctl, before: set, exc: BaseException) -> None:
    """A governed kickoff call raised `exc` and CrewAI's end hook did not run for it (it covers `Exception` only): end the
    kickoffs of this crew that started inside the call, failed or cancelled, never left open."""
    with _LOCK:
        mine = [_LIVE.pop(k) for k in [k for k, a in _LIVE.items() if k not in before and a.ctl is ctl]]
    for active in mine:
        _abandon(active, exc)
        _close(active, _Abandoned("failed", exc))


_WRAPPED = ("kickoff", "kickoff_async", "akickoff", "kickoff_for_each", "kickoff_for_each_async", "akickoff_for_each")


def _governed_class(cls: type) -> type:
    """`cls` with each kickoff entry point finalising an abandoned kickoff (a cancelled task, an interrupt): the one case
    the public execution hooks do not cover. Behaviour is otherwise `cls`'s own."""
    import inspect
    with _LOCK:
        got = _STATE.setdefault("classes", {}).get(cls)
        if got is not None:
            return got
        ns: dict = {"__module__": cls.__module__, "__qualname__": cls.__qualname__}

        def make(name: str, orig: Any) -> Any:
            if inspect.iscoroutinefunction(orig):
                async def call(self, *a, **k):
                    ctl, before = _ctl_of_crew(self), set(_LIVE)
                    try:
                        return await orig(self, *a, **k)
                    except BaseException as e:  # noqa: BLE001
                        if ctl is not None:
                            _sweep(ctl, before, e)
                        raise
            else:
                def call(self, *a, **k):
                    ctl, before = _ctl_of_crew(self), set(_LIVE)
                    try:
                        return orig(self, *a, **k)
                    except BaseException as e:  # noqa: BLE001
                        if ctl is not None:
                            _sweep(ctl, before, e)
                        raise
            call.__name__, call.__doc__ = name, getattr(orig, "__doc__", None)
            return call

        for name in _WRAPPED:
            orig = getattr(cls, name, None)
            if orig is not None:
                ns[name] = make(name, orig)
        got = _STATE["classes"][cls] = type(cls.__name__, (cls,), ns)
        return got


def _finalise_on_abandon(crew: Any) -> None:
    try:
        cls = type(crew)
        if not getattr(cls, "_cc_governed_class", False):
            sub = _governed_class(cls)
            sub._cc_governed_class = True
            crew.__class__ = sub
    except Exception:  # noqa: BLE001 - without it a cancelled kickoff stays open (an honest gap), nothing else changes
        pass


def _pre_model(ctx: Any) -> None:
    """`pre_model_call` (FM3): inside a governed kickoff the LLM about to be called is governed by this runtime."""
    active = _ACTIVE.get()
    if active is None:
        return None
    if not fw.wrap_models_enabled():
        _model_enter(active, ctx)
        return None
    try:
        llm = getattr(ctx, "llm", None)
        if _llm_governed_by(llm, active.ctl):
            _model_enter(active, ctx)
            return None
        raise _aborted(fw.refuse(active.ctl.rt, "model_ungoverned", 400, f"the LLM about to be called "
                                 f"({type(llm).__name__}) is not governed by this runtime", integration=INTEGRATION))
    except BaseException as e:  # noqa: BLE001
        if type(e).__name__ == "RefusedHookAborted":
            raise
        raise _abort_plain(f"model call refused ({type(e).__name__})") from None


def _structured(tool: Any) -> Any:
    return getattr(tool, "_original_tool", None) or tool


def _mcp_parts(tool: Any, agent: Any, name: str) -> Optional[tuple]:
    """`(server, tool name)` when the tool is one of CrewAI's MCP tools (the server name CrewAI itself holds)."""
    def parts(t: Any) -> Optional[tuple]:
        server, orig = getattr(t, "server_name", None), getattr(t, "original_tool_name", None)
        return (server, orig) if isinstance(server, str) and server and isinstance(orig, str) and orig else None

    got = parts(_structured(tool)) if tool is not None else None
    if got is not None or tool is not None:
        return got
    from crewai.utilities.string_utils import sanitize_tool_name
    for t in list(getattr(agent, "tools", None) or ()):  # the native path may hand a context without the structured tool
        if sanitize_tool_name(getattr(t, "name", "") or "") == name:
            return parts(t)
    return None


def _tool_key(ctx: Any) -> str:
    """The key the model sees and the core decides (FM6): CrewAI's sanitized tool name; `mcp__<server>__<tool>` for an
    MCP tool."""
    name = getattr(ctx, "tool_name", "") or ""
    mcp = _mcp_parts(getattr(ctx, "tool", None), getattr(ctx, "agent", None), name)
    if mcp is not None:
        return fw.tool_key(mcp[1], mcp[0])
    return name


def _note_refusal(tool_input: Any, text: str) -> None:
    with _LOCK:
        if len(_REFUSALS) >= _MAX_REFUSALS:
            _REFUSALS.pop(next(iter(_REFUSALS)), None)
        _REFUSALS[id(tool_input)] = (tool_input, text)


def _pre_tool(ctx: Any) -> None:
    """`pre_tool_call` (FM5, FM7, FM8): may this tool run now? Not allowed: abort the call; `_post_tool` words the result."""
    try:
        active = _ACTIVE.get()
        agent = getattr(ctx, "agent", None)
        ctl = active.ctl if active is not None else _ctl_of_agent(agent)
        if ctl is None or not fw.tool_hooks_enabled():
            return None
        key = _tool_key(ctx)
        if active is not None:
            with _under_agent(active):
                check = fw.check_tool(ctl.rt, key, require_acting=ctl.person)
            _tool_seen(active, ctx, check, key)
        else:  # a governed agent outside a crew kickoff: its own run
            with ctl.base.scope(ctl.rt, FRAMEWORK, fw.new_run_id()):
                check = fw.check_tool(ctl.rt, key, require_acting=ctl.person)
        if check.allowed:
            return None
        _note_refusal(getattr(ctx, "tool_input", None), check.text)
        raise _abort_plain(check.code)
    except BaseException as e:  # noqa: BLE001 - a tool that cannot be checked never runs (FM8)
        from crewai.hooks.dispatch import HookAborted
        if isinstance(e, HookAborted):
            raise
        _note_refusal(getattr(ctx, "tool_input", None), fw.refusal_for("refused"))
        raise _abort_plain("refused") from None


def _post_model(ctx: Any) -> None:
    """`post_model_call`: the call is over, the current execution goes back to what it was."""
    _model_leave(ctx)
    return None


def _post_tool(ctx: Any) -> Optional[str]:
    """`post_tool_call`: a call `_pre_tool` aborted gets the refusal text as its result (CrewAI would say it was
    "blocked by hook")."""
    with _LOCK:
        hit = _REFUSALS.pop(id(getattr(ctx, "tool_input", None)), None)
    if hit is not None and hit[0] is getattr(ctx, "tool_input", None):
        return hit[1]
    return None


def _install_cap_watch() -> None:
    """CrewAI ends a looping agent at `max_iter` (or its repeated-tool-call limit) by asking the model once more for a final
    answer (`handle_max_iterations_exceeded`) and returning that: nothing is raised and no event names it. Wrap that one
    function where the executors imported it, to note the agent execution it was called under (the answer is unchanged)."""
    import importlib
    for modname in ("crewai.agents.agent_executor", "crewai.lite_agent"):
        try:
            mod = importlib.import_module(modname)
        except Exception:  # noqa: BLE001 - an executor this CrewAI version does not have
            continue
        orig = getattr(mod, "handle_max_iterations_exceeded", None)
        if orig is None or getattr(orig, "_cc_cap_watch", False):
            continue

        @functools.wraps(orig)
        def watched(*a: Any, _orig: Any = orig, **kw: Any) -> Any:
            try:
                active = _ACTIVE.get()
                eid = _agent_exec(active) if active is not None else None
                if eid is not None:
                    with active.lock:
                        active.capped.add(eid)
            except Exception:  # noqa: BLE001 - telemetry never changes the application
                pass
            return _orig(*a, **kw)

        watched._cc_cap_watch = True  # type: ignore[attr-defined]
        setattr(mod, "handle_max_iterations_exceeded", watched)


def _install() -> None:
    """Register the hooks, last in each list (a user hook registered before cannot be overridden by ours, and none
    registered before can change a verdict). Idempotent; a hook an application removed is put back."""
    _install_cap_watch()
    from crewai.hooks.dispatch import InterceptionPoint as P
    from crewai.hooks.dispatch import get_global_hook_list
    with _LOCK:
        for point, fn in ((P.EXECUTION_START, _pre_start), (P.EXECUTION_END, _post_end), (P.PRE_MODEL_CALL, _pre_model),
                          (P.POST_MODEL_CALL, _post_model),
                          (P.PRE_TOOL_CALL, _pre_tool), (P.POST_TOOL_CALL, _post_tool)):
            hooks = get_global_hook_list(point)
            while fn in hooks:
                hooks.remove(fn)
            hooks.append(fn)
    _install_events()


# ---- attach ----

def _binding(user_token: Optional[str], project: Optional[str], conversation: Optional[str],
             thread: Optional[str]) -> fw.Binding:
    return fw.Binding(user_token=user_token, project=project, conversation=conversation, thread=thread)


def _forget(key: int) -> None:
    with _LOCK:
        _CREWS.pop(key, None)


def govern_crew(rt: Any, crew: Any, *, user_token: Optional[str] = None, project: Optional[str] = None,
                conversation: Optional[str] = None, thread: Optional[str] = None) -> Any:
    """Govern `crew` (see the module docstring). Answers `crew`.

    `user_token` / `project`: who the crew acts for (static; for another person build another crew with its own LLM
    objects). `conversation` is an explicit conversation id; `thread` a framework thread id the core digests into one.
    Idempotent: a crew already governed by this runtime comes back unchanged (the first call's binding stands).

    Refused (`Refused`, 400, nothing changed): an LLM that is not the native `AnthropicCompletion` /
    `OpenAICompletion` (`unsupported_client`, naming them), a model name where an LLM object is needed, crew or agent
    memory / knowledge / A2A, a client of another runtime or another `govern_crew` call (`model_ungoverned` /
    `unsupported_client`), a missing structural assumption (`unsupported_framework_version`). `rt=None` (local mode):
    `crew` unchanged."""
    if rt is None:
        return fw.local_passthrough(crew, "govern_crew")
    fw.check_requires(INTEGRATION, REQUIRES)
    from crewai import Crew
    if not isinstance(crew, Crew):
        raise fw.refuse(rt, "unsupported_client", 400, f"{type(crew).__name__} is not a CrewAI Crew",
                        integration=INTEGRATION)
    with _LOCK:
        hit = _CREWS.get(id(crew))
    if hit is not None and hit[0]() is crew:  # this very object was governed before: idempotent, the first binding stands
        if hit[1].rt is not rt:
            raise fw.refuse(rt, "unsupported_client", 400, "the crew is already governed by another runtime",
                            integration=INTEGRATION)
        _install()
        return crew
    _unsupported_features(rt, crew)
    llms = _llms_of(crew)
    for where, llm in llms:
        _check_llm_class(rt, llm, where)
    ctl = _Ctl(rt, _binding(user_token, project, conversation, thread))
    from context_compiler import embedded_clients
    for where, llm in llms:  # everything that can refuse, before any client is changed
        for client in _clients_of(llm):
            if client is None:
                continue
            if getattr(client, _CTL_ATTR, None) is not None:
                raise fw.refuse(rt, "unsupported_client", 400, f"{where}: the LLM is already governed for another "
                                "govern_crew call; give each governed crew its own LLM objects", integration=INTEGRATION)
            if embedded_clients.governed_by(client) not in (None, rt):
                raise fw.refuse(rt, "model_ungoverned", 400, f"{where}: the model client is governed by another runtime",
                                integration=INTEGRATION)
    done: set = set()
    for where, llm in llms:
        if id(llm) not in done:
            done.add(id(llm))
            _govern_llm(rt, llm, ctl, where)
    with _LOCK:
        key = id(crew)
        _CREWS[key] = (weakref.ref(crew, lambda _r, k=key: _forget(k)), ctl)
    _install()
    _finalise_on_abandon(crew)
    return crew
