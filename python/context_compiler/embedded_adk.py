"""Governed Google ADK (Python) on the embedded runtime (C3 R5b, T4; plan 2026-11-02, FM numbers as the other modules).

    from google.adk.agents import LlmAgent
    from google.adk.models.anthropic_llm import AnthropicLlm
    from context_compiler.embedded import Runtime
    from context_compiler.embedded_adk import govern_agent

    rt = Runtime.from_env()                                  # None in local mode: govern_agent hands the agent back
    agent = govern_agent(rt, LlmAgent(name="a", model=AnthropicLlm(model="claude-haiku-4-5"), tools=[...],
                                      sub_agents=[...]), user_token=tok, project=None, conversation=None)
    runner = InMemoryRunner(agent=agent, app_name="app")     # any Runner / run_async / run_live-free entry point

Tested against `google-adk` 2.13.0 only (`REQUIRES`; the oldest release that passes is not recorded: the ADK 2 flow
internals this reads, `BaseNode._iter_static_children` among them, do not exist in 1.x).

What each piece does (it decides nothing; verdicts come from the Rust core):

- `govern_agent(rt, agent, *, user_token, project, conversation, on_tool_refused="result", mcp_servers=None)`: walks
  the whole graph first (sub-agents, workflow children, `AgentTool` agents, node tools; cycle-safe) and refuses what the
  runtime cannot govern, before any change (`unsupported_client`, 400). Only then it governs each model object IN PLACE
  and adds a `before_model_callback` and a `before_tool_callback` (appended last, so a callback that answers earlier
  skips the call, and none can change the call after the check). Idempotent.
- Models (FM2). The runtime's provider clients are Anthropic and OpenAI, so the governed model classes are exactly
  `AnthropicLlm` (an `AsyncAnthropic` client), `OpenAILlm` (an `AsyncOpenAI` client, chat completions) and `LiteLlm`
  routed to OpenAI (`openai/<model>`: see below). Their client is wrapped with `rt.wrap` (`require_acting` when a person
  is bound) and the model's `generate_content_async` enters the run binding around the provider call, checking the
  client is governed by THIS runtime (FM3). Refused at attach with `unsupported_client`: native Gemini (a `gemini-*`
  name or `Gemini`), `Gemma`, `ApigeeLlm`, `Claude` (the Vertex AI flavour: a bare `claude-*` name resolves to it),
  `OCIGenAILlm`, `FallbackModel`, `OpenAIResponsesLlm`, a `LiteLlm` that is not `openai/...`, every subclass or custom
  `BaseLlm`, and an agent that inherits ADK's default model (Gemini). A `gpt-*` / `o<N>-*` name is the `OpenAILlm` ADK
  itself resolves it to, and is replaced by that governed instance.
- LiteLlm. `litellm.acompletion(..., client=<AsyncOpenAI>)` uses the client it is given for `openai/` models (verified in
  the tests, streaming and not). The governed `LiteLlm` has its `llm_client` replaced by one that builds an `AsyncOpenAI`
  from the `api_key` / `api_base` of the call, wraps it, and hands it to litellm; any other provider prefix is refused
  because litellm reaches those through its own HTTP handlers, not a provider client. ADK's inline file upload for
  OpenAI (`litellm.acreate_file`) bypasses the client, so a request carrying such a part is refused too.
- Run (FM9). One runner invocation is one run: the first governed callback of an `invocation_id` mints the run id.
  An `AgentTool` agent runs in a nested `Runner` with its own invocation; the tool callback leaves a task-local link
  (ADK runs every tool call in its own task) so the nested invocation joins the caller's run and conversation.
- Conversation (FM10). The ADK session id is the thread; the core digests it. `conversation` wins when given. A
  mapping at session state key `cc` (`project`, `conversation`, `thread`; never a token: session state is persisted)
  overrides per session.
- Tools (FM5-FM8). `before_tool_callback` asks the core; a refusal is the tool's result `{"error": REFUSAL_TEXT}` so the
  model sees an error and the run continues (`on_tool_refused="raise"` raises `Refused` instead). A tool that cannot be
  checked never runs. MCP: `mcp_servers={McpToolset: "files"}` keys that toolset's tools `mcp__files__<tool>` at the
  execute check (FM6); give the toolset `tool_name_prefix="mcp__files_"` as well (ADK joins prefix and name with
  `_`), so the model, the request gate and the reply gate see that same key: ADK shows the model the bare tool name
  otherwise (a warning says so).
  ADK's own control tools (agent transfer, `exit_loop`, `set_model_response`, finish-task) are not application tools and
  are not checked (as handoffs in the other frameworks, FM24).

Local mode (`rt is None`): the agent comes back unchanged."""
from __future__ import annotations

import collections
import contextvars
import dataclasses
import threading
import uuid
from typing import Any, Mapping, Optional

from context_compiler import embedded as emb
from context_compiler import embedded_exec as xe
from context_compiler import embedded_frameworks as fw
from context_compiler.embedded import Refused

FRAMEWORK = "adk"  # the framework name in the conversation digest (FM10)
INTEGRATION = "adk"  # the SUPPORTED / REQUIRES integration name

_ALTERNATIVES = ("google.adk.models.anthropic_llm.AnthropicLlm(client=AsyncAnthropic(...)), "
                 "google.adk.integrations.openai.OpenAILlm, or LiteLlm('openai/<model>')")
_CAP = 4096


def _fields(cls_path: str, *names: str) -> bool:
    module, _, cls = cls_path.partition(":")
    import importlib
    fields = getattr(getattr(importlib.import_module(module), cls), "model_fields", {})
    return all(n in fields for n in names)


def _has(cls_path: str, *names: str) -> bool:
    module, _, cls = cls_path.partition(":")
    import importlib
    obj = getattr(importlib.import_module(module), cls)
    return all(hasattr(obj, n) for n in names)


def _anthropic_ok() -> bool:
    """AnthropicLlm: `client` field, the cached `_anthropic_client` the call path reads. Not installed: vacuously true."""
    try:
        from google.adk.models.anthropic_llm import AnthropicLlm
    except ImportError:
        return True
    return "client" in AnthropicLlm.model_fields and hasattr(AnthropicLlm, "_anthropic_client")


def _openai_ok() -> bool:
    try:
        from google.adk.integrations.openai import OpenAILlm
    except ImportError:
        return True
    return "client" in OpenAILlm.model_fields and hasattr(OpenAILlm, "_openai_client")


def _litellm_ok() -> bool:
    try:
        from google.adk.models.lite_llm import LiteLlm, LiteLLMClient
    except ImportError:
        return True
    return "llm_client" in LiteLlm.model_fields and hasattr(LiteLLMClient, "acompletion")


#: FM27 (step 0): what the integration relies on. The per-family items pass when that family's package is absent (the
#: family is then simply unavailable and its models are refused).
REQUIRES = [
    "google.adk.agents:LlmAgent", "google.adk.agents:BaseAgent", "google.adk.models:BaseLlm",
    "google.adk.models.registry:LLMRegistry", "google.adk.tools.base_tool:BaseTool",
    "google.adk.tools.agent_tool:AgentTool", "google.adk.tools.mcp_tool.mcp_tool:McpTool",
    "google.adk.tools.mcp_tool.mcp_toolset:McpToolset", "google.adk.tools.transfer_to_agent_tool:TransferToAgentTool",
    "google.adk.agents.context:Context.get_invocation_context", "google.adk.agents.context:Context.session",
    "google.adk.agents.base_agent:BaseAgent._iter_static_children",
    ("LlmAgent.before_model_callback / before_tool_callback / model / tools / code_executor fields",
     lambda: _fields("google.adk.agents.llm_agent:LlmAgent", "before_model_callback", "before_tool_callback", "model",
                     "tools", "code_executor")),
    ("LlmAgent.canonical_model / parent_agent", lambda: _has("google.adk.agents.llm_agent:LlmAgent", "canonical_model")),
    ("McpTool.raw_mcp_tool", lambda: _has("google.adk.tools.mcp_tool.mcp_tool:McpTool", "raw_mcp_tool")),
    ("AnthropicLlm.client / _anthropic_client", _anthropic_ok),
    ("OpenAILlm.client / _openai_client", _openai_ok),
    ("LiteLlm.llm_client / LiteLLMClient.acompletion", _litellm_ok),
]

_CLASSES: dict = {}
#: (id(LlmRequest) -> (_Run, runtime)): set by the before_model_callback, taken by the governed model call. A call with
#: no entry did not pass through the callback (it was removed, or the model was swapped): refused (FM3).
_PENDING: "collections.OrderedDict" = collections.OrderedDict()
_PENDING_LOCK = threading.Lock()
_LINK: "contextvars.ContextVar" = contextvars.ContextVar("cc_adk_link", default=None)


@dataclasses.dataclass(frozen=True)
class _Run:
    """One runner invocation's run id and who it acts for (the binding with the session thread laid in)."""
    run: str
    binding: fw.Binding


@dataclasses.dataclass(frozen=True)
class _Link:
    rt: Any
    run: _Run
    exec: Optional[str] = None  # the tool call (exec id) that started the nested Runner


class _Ctl:
    """What the callbacks of one `govern_agent` call share: the runtime, the static binding, the run per invocation."""

    def __init__(self, rt: Any, base: fw.Binding, on_tool_refused: str, servers: Mapping):
        self.rt, self.base, self.on_tool_refused = rt, base, on_tool_refused
        self.servers = dict(servers)  # id(McpToolset._mcp_session_manager) -> server name
        self.runs: "collections.OrderedDict" = collections.OrderedDict()
        self.lock = threading.Lock()
        self.nodes: "collections.OrderedDict" = collections.OrderedDict()      # (invocation, agent, branch) -> open node
        self.inv_nodes: "collections.OrderedDict" = collections.OrderedDict()  # invocation id -> exec ids opened in it
        self.handoffs: dict = {}                                              # invocation id -> (target agent, source exec)
        self.appr_parent: dict = {}                                           # function call id -> approval's parent exec
        self.attempts: dict = {}                                              # (invocation id, call id) -> ToolAttempt

    @property
    def person(self) -> bool:
        return self.base.user_token is not None

    def run_for(self, ctx: Any) -> _Run:
        """The run of the invocation `ctx` (a Callback / Tool context) belongs to: minted at its first governed
        callback, or joined from a nested-runner link (an `AgentTool` agent)."""
        inv = ctx.invocation_id
        with self.lock:
            got = self.runs.get(inv)
            if got is not None:
                return got
        link = _LINK.get()
        if link is not None and link.rt is self.rt:
            got = link.run
        else:
            b = self.base.resolve(ctx.state)
            if b.thread is None and b.conversation is None:
                b = dataclasses.replace(b, thread=ctx.session.id)
            got = _Run(fw.new_run_id(), b)
        with self.lock:
            got = self.runs.setdefault(inv, got)
            while len(self.runs) > _CAP:
                self.runs.popitem(last=False)
        return got


def _context_binding(state: Any) -> Optional[Mapping]:
    get = getattr(state, "get", None)
    got = get("cc") if callable(get) else None
    if got is None:
        return None
    if not isinstance(got, Mapping):
        raise TypeError("session state['cc'] must be a mapping (project, conversation, thread)")
    if got.get("user_token") is not None:
        raise ValueError("session state is persisted by the session service: do not put a user_token in "
                         "state['cc']; bind the person with govern_agent(user_token=...) or rt.acting_as")
    return got


# ---- models ----

def _optional(importer: Any) -> Any:
    try:
        return importer()
    except ImportError:
        return None


def _anthropic_cls() -> Any:
    return _optional(lambda: __import__("google.adk.models.anthropic_llm", fromlist=["AnthropicLlm"]).AnthropicLlm)


def _openai_cls() -> Any:
    return _optional(lambda: __import__("google.adk.integrations.openai", fromlist=["OpenAILlm"]).OpenAILlm)


def _litellm_cls() -> Any:
    return _optional(lambda: __import__("google.adk.models.lite_llm", fromlist=["LiteLlm"]).LiteLlm)


def _family(rt: Any, model: Any, where: str) -> str:
    """'anthropic' | 'openai' | 'litellm' for a model object the runtime can govern, else `unsupported_client`. Exact
    types only: a subclass may route anywhere."""
    t = type(model)
    if t is _anthropic_cls():
        client = model.client
        if client is not None:
            import anthropic
            if not isinstance(client, anthropic.AsyncAnthropic):
                raise fw.refuse(rt, "unsupported_client", 400, f"{where}: AnthropicLlm over {type(client).__name__} is "
                                "not governed (the Vertex AI client is not a provider client of the runtime)",
                                integration=INTEGRATION)
        return "anthropic"
    if t is _openai_cls():
        client = model.client
        if client is not None:
            import openai
            if not isinstance(client, openai.AsyncOpenAI):
                raise fw.refuse(rt, "unsupported_client", 400, f"{where}: OpenAILlm over {type(client).__name__} is "
                                "not governed", integration=INTEGRATION)
        return "openai"
    if t is _litellm_cls():
        name = getattr(model, "model", "")
        extra = getattr(model, "_additional_args", {}) or {}
        if not (isinstance(name, str) and name.startswith("openai/")) or extra.get("custom_llm_provider") not in (None, "openai"):
            raise fw.refuse(rt, "unsupported_client", 400, f"{where}: LiteLlm({name!r}) is routed by litellm's own HTTP "
                            "handlers, not a provider client; only 'openai/<model>' is governed", integration=INTEGRATION)
        if "client" in extra:
            raise fw.refuse(rt, "unsupported_client", 400, f"{where}: pass api_key / api_base to LiteLlm, not a client",
                            integration=INTEGRATION)
        return "litellm"
    name = t.__name__
    hint = ""
    if name == "Gemini" or str(getattr(model, "model", "")).startswith(("gemini", "projects/")):
        hint = " (native Gemini: the runtime's provider clients are Anthropic and OpenAI)"
    elif name == "Claude":
        hint = " (Claude on Vertex AI: use AnthropicLlm over an AsyncAnthropic client)"
    raise fw.refuse(rt, "unsupported_client", 400, f"{where}: {name}{hint} is not governed by the embedded runtime; use "
                    f"{_ALTERNATIVES}", integration=INTEGRATION)


def _effective(rt: Any, agent: Any, plan: dict) -> Any:
    """The model object `agent` will use: its own, a name resolved the way ADK resolves it, else its nearest LlmAgent
    ancestor's, else ADK's default model. Resolved once per agent in `plan` (nothing is changed here)."""
    from google.adk.agents import LlmAgent
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.registry import LLMRegistry
    key = id(agent)
    if key in plan:
        return plan[key][1]
    own = agent.model
    if isinstance(own, BaseLlm):
        model = own
    elif isinstance(own, str) and own:
        try:
            model = LLMRegistry.new_llm(own)
        except Exception as e:  # noqa: BLE001 - an unknown name is not governable
            raise fw.refuse(rt, "unsupported_client", 400, f"agent {agent.name!r}: model name {own!r} does not resolve "
                            f"to a model class ({type(e).__name__})", integration=INTEGRATION) from None
    else:
        up = agent.parent_agent
        while up is not None and not isinstance(up, LlmAgent):
            up = up.parent_agent
        if up is not None:
            if id(up) not in plan["_tree"]:
                raise fw.refuse(rt, "unsupported_client", 400, f"agent {agent.name!r} inherits its model from "
                                f"{up.name!r}, which is outside the governed graph; govern the root agent",
                                integration=INTEGRATION)
            model = _effective(rt, up, plan)
        else:
            default = LlmAgent._default_model
            model = default if isinstance(default, BaseLlm) else LLMRegistry.new_llm(default)
    plan[key] = (agent, model, isinstance(own, str) and bool(own))
    return model


_INTERNAL_TOOLS: Optional[tuple] = None


def _internal_tool_types() -> tuple:
    """ADK's own control tools: not application tools, not checked (handoff-like, FM24)."""
    global _INTERNAL_TOOLS
    if _INTERNAL_TOOLS is None:
        types = []
        for module, name in (("google.adk.tools.transfer_to_agent_tool", "TransferToAgentTool"),
                             ("google.adk.tools.set_model_response_tool", "SetModelResponseTool"),
                             ("google.adk.agents.llm.task._finish_task_tool", "FinishTaskTool")):
            try:
                types.append(getattr(__import__(module, fromlist=[name]), name))
            except (ImportError, AttributeError):
                pass
        _INTERNAL_TOOLS = tuple(types)
    return _INTERNAL_TOOLS


def _is_internal(tool: Any) -> bool:
    t = type(tool)
    if t in _internal_tool_types():
        return True
    func = getattr(tool, "func", None)
    if t.__name__ == "FunctionTool" and func is not None:
        from google.adk.tools.exit_loop_tool import exit_loop
        return func is exit_loop
    return False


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


def _client_of(model: Any, family: str) -> Any:
    return model._anthropic_client if family == "anthropic" else model._openai_client if family == "openai" else None


def _litellm_client_class() -> Any:
    got = _CLASSES.get("litellm")
    if got is not None:
        return got
    from google.adk.models.lite_llm import LiteLLMClient

    class GovernedLiteLLMClient(LiteLLMClient):
        """`LiteLlm.llm_client` of a governed model: every call goes to litellm with an `rt.wrap`'d `AsyncOpenAI` as its
        `client=` (built from the call's `api_key` / `api_base`), and only for `openai/<model>`."""

        def __init__(self, rt: Any, require: bool, fixed: Any = None) -> None:
            self._cc_rt, self._cc_require = rt, require
            self._cc_clients: dict = {}
            self._cc_lock = threading.Lock()
            self._cc_fixed = fixed
            if fixed is not None:
                _adopt(rt, fixed, require)

        def _client(self, api_key: Any, api_base: Any) -> Any:
            if self._cc_fixed is not None:
                if self._cc_require:
                    _latch(self._cc_fixed)
                return self._cc_fixed
            key = (api_key, api_base)
            with self._cc_lock:
                client = self._cc_clients.get(key)
                if client is None:
                    import openai
                    kw: dict = {"max_retries": 0}
                    if api_key:
                        kw["api_key"] = api_key
                    if api_base:
                        kw["base_url"] = api_base
                    client = self._cc_clients[key] = openai.AsyncOpenAI(**kw)
                    _adopt(self._cc_rt, client, self._cc_require)
                elif self._cc_require:
                    _latch(client)
            return client

        async def acompletion(self, model: Any, messages: Any, tools: Any, **kwargs: Any) -> Any:
            rt = self._cc_rt
            provider = kwargs.get("custom_llm_provider")
            if not (isinstance(model, str) and model.startswith("openai/")) or provider not in (None, "openai"):
                raise fw.refuse(rt, "unsupported_client", 400, "this LiteLlm call is not routed to OpenAI; only "
                                "'openai/<model>' is governed", integration=INTEGRATION)
            kwargs.pop("client", None)
            api_key = kwargs.pop("api_key", None)
            api_base = kwargs.pop("api_base", None) or kwargs.pop("base_url", None)
            client = self._client(api_key, api_base)
            fw.ensure_governed(rt, client)
            return await super().acompletion(model, messages, tools, client=client, **kwargs)

        def completion(self, *args: Any, **kwargs: Any) -> Any:
            raise fw.refuse(self._cc_rt, "unsupported_client", 400, "synchronous litellm completion is not governed",
                            integration=INTEGRATION)

    GovernedLiteLLMClient.__module__ = __name__
    _CLASSES["litellm"] = GovernedLiteLLMClient
    return GovernedLiteLLMClient


def _has_ungoverned_file_part(llm_request: Any) -> bool:
    """A part litellm uploads through `litellm.acreate_file`, outside `llm_client` (so outside the governed client)."""
    for content in getattr(llm_request, "contents", None) or ():
        for part in getattr(content, "parts", None) or ():
            blob = getattr(part, "inline_data", None)
            mime = getattr(blob, "mime_type", None) or ""
            if blob is not None and not mime.startswith(("image/", "audio/", "video/", "text/")):
                return True
    return False


def refusal_of(exc: BaseException) -> Optional[Refused]:
    """The runtime's refusal behind `exc` (litellm re-raises the provider error as its own exception type, keeping the
    original as `original_exception` / `__cause__`), or None."""
    seen = 0
    while exc is not None and seen < 8:
        if isinstance(exc, Refused):
            return exc
        exc, seen = (getattr(exc, "original_exception", None) or exc.__cause__ or exc.__context__), seen + 1
    return None


def _sdk_error(rt: Any, r: Refused, family: str, client: Any) -> BaseException:
    return fw.as_sdk_error(r, "anthropic" if family == "anthropic" else "openai", client)


def _govern_model(rt: Any, model: Any, family: str, require: bool, litellm_client: Any = None) -> None:
    """Govern `model` in place (FM2, FM3): its client is wrapped (or, litellm, replaced by the governed client) and its
    `generate_content_async` / `connect` are replaced on the instance. Idempotent per runtime."""
    current = getattr(model.generate_content_async, "_cc_rt", None)
    if current is not None:
        if current is not rt:
            raise fw.refuse(rt, "model_ungoverned", 400, "the model is already governed by another runtime",
                            integration=INTEGRATION)
        if require:
            client = _client_of(model, family)
            if client is not None:
                _latch(client)
            elif family == "litellm":
                model.llm_client._cc_require = True
                for c in [*model.llm_client._cc_clients.values(), model.llm_client._cc_fixed]:
                    if c is not None:
                        _latch(c)
        return
    if family == "litellm":
        model.llm_client = _litellm_client_class()(rt, require, litellm_client)
    else:
        _adopt(rt, _client_of(model, family), require)  # builds the client the way ADK would when none was given
    original = model.generate_content_async

    def check() -> None:
        if family == "litellm":
            if not (type(model.llm_client).__name__ == "GovernedLiteLLMClient"
                    and getattr(model.llm_client, "_cc_rt", None) is rt):
                raise fw.refuse(rt, "model_ungoverned", 400, "the LiteLlm client was replaced after govern_agent",
                                integration=INTEGRATION)
            return
        client = _client_of(model, family)
        try:
            fw.ensure_governed(rt, client)
        except Refused as r:
            raise _sdk_error(rt, r, family, client) from None

    async def governed(llm_request: Any, *args: Any, **kwargs: Any):
        with _PENDING_LOCK:
            entry = _PENDING.pop(id(llm_request), None)
        if fw.wrap_models_enabled():
            if entry is None or entry[1] is not rt:
                raise fw.refuse(rt, "model_ungoverned", 400, "the model call did not pass this runtime's "
                                "before_model_callback (removed, or the agent's model was swapped)",
                                integration=INTEGRATION)
            check()
            if family == "litellm" and _has_ungoverned_file_part(llm_request):
                raise fw.refuse(rt, "unsupported_client", 400, "a file part litellm uploads outside the governed "
                                "client", integration=INTEGRATION)
        if entry is None:
            async for response in original(llm_request, *args, **kwargs):
                yield response
            return
        run: _Run = entry[0]
        try:
            async with run.binding.ascope(rt, FRAMEWORK, run.run):
                async for response in original(llm_request, *args, **kwargs):
                    yield response
        except Exception as e:  # noqa: BLE001 - a refusal wrapped by the library is raised as itself (plan 3a)
            r = refusal_of(e)
            if r is not None and r is not e:
                raise r from None
            raise

    def connect(*args: Any, **kwargs: Any) -> Any:
        raise fw.refuse(rt, "unsupported_client", 400, "live (bidirectional) model connections are not governed by "
                        "the embedded runtime", integration=INTEGRATION)

    governed._cc_rt = rt  # type: ignore[attr-defined]
    object.__setattr__(model, "generate_content_async", governed)
    object.__setattr__(model, "connect", connect)


# ---- execution lifecycle (auto-instrumentation phase 3): ADK's public callbacks only ----
#
# `before_agent_callback` / `after_agent_callback` open and close an `agent` node (a `workflow` node for Sequential /
# Parallel / Loop agents); `after_tool_callback` / `on_tool_error_callback` end the tool attempt `before_tool_callback`
# started (ADK calls the error callbacks for a raised error and for a cancelled call alike). The parent of an agent is the
# execution current in the callback's own context (ADK runs a sub-agent, a transfer target or a parallel branch inside the
# parent's run, so the context carries it) and only when that execution belongs to the same invocation; the root agent of
# an `AgentTool`'s nested Runner hangs under the tool call that started it. Nothing is inferred from names or timing.
# The lifecycle callbacks are put FIRST in their lists so a user callback that answers cannot hide a call from them; they
# return None and change nothing. Tool confirmation (`FunctionTool(require_confirmation=...)`) is observed through the
# `ToolContext`: the request in `actions.requested_tool_confirmations`, the answer in `tool_context.tool_confirmation`.
# Observed, never decided: nothing here approves, resumes or verifies a decision (`decision_verified` is never set).
# A failed agent (ADK reports that to plugins only) stays `incomplete`; a failed or cancelled tool is ended.

def _drop(rt: Any) -> None:
    try:
        with rt._lock:
            rt._counts["records_dropped"] += 1
    except Exception:  # noqa: BLE001
        pass


def _cur_exec() -> Optional[str]:
    return emb._ACTING.get().exec


async def _put(ctl: _Ctl, ctx: Any, fields: dict, *, hop: bool = True) -> None:
    """One `exec` record under the invocation's run and person. Never raises."""
    try:
        run = ctl.run_for(ctx)
        async with run.binding.ascope(ctl.rt, FRAMEWORK, run.run):
            await xe.emit_async(ctl.rt, emb._ACTING.get(), fields, hop=hop)
    except Exception:  # noqa: BLE001
        _drop(ctl.rt)


def _agent_type(agent: Any) -> str:
    from google.adk.agents import LoopAgent, ParallelAgent, SequentialAgent
    return "workflow" if isinstance(agent, (SequentialAgent, ParallelAgent, LoopAgent)) else "agent"


def _node_key(callback_context: Any, ic: Any) -> tuple:
    """The framework's own identity of one agent run: its invocation, the agent, its branch (a before and an after
    callback get different context objects, so the object itself cannot pair them)."""
    return (callback_context.invocation_id, getattr(ic.agent, "name", None), getattr(ic, "branch", None))


def _node_label(agent: Any) -> Optional[str]:
    name = getattr(agent, "name", None)
    return name if isinstance(name, str) and xe.label_ok(name) else None


def _fail_node(ctl: _Ctl, ctx: Any, rec: tuple, error: Any) -> Any:
    eid, _prev, t0, type_, parent, label = rec
    phase, klass = xe.classify_exit(error) if isinstance(error, BaseException) else ("failed", None)
    ms = max(0, int((ctl.rt._clock() - t0) * 1000))
    return _put(ctl, ctx, {"exec_id": eid, "type": type_, "phase": phase, "error_class": klass, "duration_ms": ms,
                           "parent_exec_id": parent, "label": label})


def _error_plugin(ctl: _Ctl) -> Any:
    """ADK reports a failed agent to plugins only (`on_agent_error_callback`, `on_run_error_callback`), not to agent
    callbacks. This public `BasePlugin` ends the nodes the failure left open; it is added to the invocation's own
    `PluginManager` (`register_plugin`) by the first governed agent callback, so the developer adds nothing at the Runner.
    It only records: both callbacks are notification-only and never raise."""
    from google.adk.plugins.base_plugin import BasePlugin

    class ContextCompilerErrorPlugin(BasePlugin):
        async def on_agent_error_callback(self, *, agent: Any, callback_context: Any, error: Exception) -> None:
            try:
                ic = callback_context.get_invocation_context()
                with ctl.lock:
                    rec = ctl.nodes.pop(_node_key(callback_context, ic), None)
                if rec is not None:
                    await _fail_node(ctl, callback_context, rec, error)
            except Exception:  # noqa: BLE001
                _drop(ctl.rt)

        async def on_run_error_callback(self, *, invocation_context: Any, error: Exception) -> None:
            try:
                inv = invocation_context.invocation_id
                with ctl.lock:
                    keys = [k for k in ctl.nodes if k[0] == inv]
                    recs = [ctl.nodes.pop(k) for k in keys]
                for rec in reversed(recs):  # innermost first
                    await _fail_node(ctl, invocation_context, rec, error)
            except Exception:  # noqa: BLE001
                _drop(ctl.rt)

    return ContextCompilerErrorPlugin(name=f"context_compiler_{id(ctl):x}")


def _register_error_plugin(ctl: _Ctl, ic: Any) -> None:
    """Once per invocation's plugin manager (a nested `AgentTool` runner has its own). A failure to register leaves the
    old behaviour: the failed agent stays open."""
    try:
        pm = ic.plugin_manager
        name = f"context_compiler_{id(ctl):x}"
        if pm.get_plugin(name) is None:
            pm.register_plugin(_error_plugin(ctl))
    except Exception:  # noqa: BLE001
        _drop(ctl.rt)


def _lifecycle(ctl: _Ctl) -> tuple:
    rt = ctl.rt

    async def context_compiler_before_agent(callback_context: Any) -> None:
        try:
            ic = callback_context.get_invocation_context()
            inv = callback_context.invocation_id
            cur = _cur_exec()
            with ctl.lock:
                mine = ctl.inv_nodes.setdefault(inv, set())
                while len(ctl.inv_nodes) > _CAP:
                    ctl.inv_nodes.popitem(last=False)
            link = _LINK.get()
            if cur is not None and cur in mine:
                parent = cur
            elif not mine and link is not None and link.rt is rt and link.exec:
                parent = link.exec  # the nested Runner of an AgentTool: under the tool call that started it
            elif not mine and cur is not None and emb._ACTING.get().run == ctl.run_for(callback_context).run:
                parent = cur  # the root agent of a runner started inside an application execution of the same run
            else:
                parent = None
            eid = uuid.uuid4().hex
            fields = {"exec_id": eid, "type": _agent_type(ic.agent), "phase": "started", "parent_exec_id": parent,
                      "label": _node_label(ic.agent)}
            with ctl.lock:  # started by a handoff (transfer_to_agent): a link to the agent that handed over, not a parent
                ho = ctl.handoffs.get(inv)
                if ho is not None and ho[0] == getattr(ic.agent, "name", None):
                    ctl.handoffs.pop(inv, None)
                    if ho[1]:
                        fields["links"] = [ho[1]]
            t0 = rt._clock()
            with ctl.lock:
                mine.add(eid)
                ctl.nodes[_node_key(callback_context, ic)] = (eid, cur, t0, fields["type"], parent, fields["label"])
                while len(ctl.nodes) > _CAP:
                    ctl.nodes.popitem(last=False)
            _register_error_plugin(ctl, ic)
            await _put(ctl, callback_context, fields)
            emb._ACTING.set(dataclasses.replace(emb._ACTING.get(), exec=eid))
        except Exception:  # noqa: BLE001 - telemetry never stops an agent
            _drop(rt)
        return None

    async def context_compiler_after_agent(callback_context: Any) -> None:
        try:
            ic = callback_context.get_invocation_context()
            with ctl.lock:
                rec = ctl.nodes.pop(_node_key(callback_context, ic), None)
            if rec is None:
                return None
            eid, prev, t0, type_, parent, label = rec
            emb._ACTING.set(dataclasses.replace(emb._ACTING.get(), exec=prev))
            ms = max(0, int((rt._clock() - t0) * 1000))
            await _put(ctl, callback_context, {"exec_id": eid, "type": type_, "phase": "succeeded", "duration_ms": ms,
                                               "parent_exec_id": parent, "label": label})
        except Exception:  # noqa: BLE001
            _drop(rt)
        return None

    def _attempt_key(tool_context: Any) -> Optional[tuple]:
        fcid = getattr(tool_context, "function_call_id", None)
        return (tool_context.invocation_id, fcid) if fcid else None

    async def _approval(tool_context: Any, phase: str, *, parent: Optional[str], links: Optional[list] = None) -> None:
        """One approval phase of a tool confirmation, once per (run, function call, phase): a replay adds nothing."""
        fcid = getattr(tool_context, "function_call_id", None)
        if not fcid or not emb.ok_id(fcid):
            return
        run = ctl.run_for(tool_context)
        key = xe.dedup_key(run.run, "approval", fcid, None, phase)
        if xe.seen_get(rt, key) is not None:
            return
        xe.seen_put(rt, key, True)
        with ctl.lock:  # one approval, one parent: the tool call that asked (a resume may run under another agent run)
            if len(ctl.appr_parent) >= _CAP:
                ctl.appr_parent.pop(next(iter(ctl.appr_parent)), None)
            parent = ctl.appr_parent.setdefault(fcid, parent)
        fields = {"exec_id": uuid.uuid5(uuid.NAMESPACE_URL, f"adk-approval|{fcid}").hex, "type": "approval",
                  "phase": phase, "parent_exec_id": parent, "links": links, "op_id": fcid}
        await _put(ctl, tool_context, {k: v for k, v in fields.items() if v is not None})

    async def context_compiler_after_tool(tool: Any, args: Any, tool_context: Any, tool_response: Any) -> None:
        try:
            target = getattr(getattr(tool_context, "actions", None), "transfer_to_agent", None)
            if isinstance(target, str):  # ADK's own handoff: the Runner starts the target next, outside the source's run
                with ctl.lock:
                    ctl.handoffs[tool_context.invocation_id] = (target, _cur_exec())
            key = _attempt_key(tool_context)
            with ctl.lock:
                att = ctl.attempts.pop(key, None) if key else None
            if att is None:
                return None
            requested = getattr(getattr(tool_context, "actions", None), "requested_tool_confirmations", None) or {}
            if tool_context.function_call_id in requested:
                # the tool asked for a confirmation instead of running: this attempt waits on the person
                await _approval(tool_context, "requested", parent=att.exec_id)
                await xe.emit_async(rt, att._acting, {**att._base, "phase": "waiting"})
                with rt._lock:
                    att._done = "waiting"
            else:
                att.succeeded()
        except Exception:  # noqa: BLE001
            _drop(rt)
        return None

    async def context_compiler_on_tool_error(tool: Any, args: Any, tool_context: Any, error: Any) -> None:
        try:
            key = _attempt_key(tool_context)
            with ctl.lock:
                att = ctl.attempts.pop(key, None) if key else None
            if att is None:
                return None
            phase = xe.classify_exit(error)[0] if isinstance(error, BaseException) else "failed"
            if phase == "timed_out":
                att.timed_out()
            elif phase == "cancelled":
                att.cancelled()
            else:
                att.failed(error)
        except Exception:  # noqa: BLE001
            _drop(rt)
        return None

    ctl.approval = _approval
    ctl.attempt_key = _attempt_key
    fns = (context_compiler_before_agent, context_compiler_after_agent, context_compiler_after_tool,
           context_compiler_on_tool_error)
    for fn in fns:
        fn._cc_rt = rt  # type: ignore[attr-defined]
    return fns


def _all_agents(root: Any) -> list:
    """Every agent node of the graph (workflow agents included), once."""
    seen, out, stack = set(), [], [root]
    while stack:
        n = stack.pop()
        if id(n) in seen:
            continue
        seen.add(id(n))
        out.append(n)
        stack.extend(_children(n))
    return out


def _first(cb: Any, fn: Any, rt: Any) -> list:
    cbs = _as_list(cb)
    ours = any(getattr(c, "_cc_rt", None) is rt and getattr(c, "__name__", "") == fn.__name__ for c in cbs)
    return cbs if ours else [fn] + cbs


# ---- callbacks ----

def _tool_key(ctl: _Ctl, tool: Any) -> str:
    from google.adk.tools.mcp_tool.mcp_tool import McpTool
    name = getattr(tool, "name", "")
    if isinstance(tool, McpTool):
        server = ctl.servers.get(id(getattr(tool, "_mcp_session_manager", None)))
        if server:
            return fw.tool_key(getattr(tool.raw_mcp_tool, "name", None) or name, server)
    return name if isinstance(name, str) else ""


def _callbacks(ctl: _Ctl) -> tuple:
    rt = ctl.rt

    async def context_compiler_before_model(callback_context: Any, llm_request: Any) -> None:
        agent = callback_context.get_invocation_context().agent
        if fw.wrap_models_enabled():
            model = agent.canonical_model
            if getattr(getattr(model, "generate_content_async", None), "_cc_rt", None) is not rt:
                raise fw.refuse(rt, "model_ungoverned", 400, f"agent {agent.name!r}: the model "
                                f"({type(model).__name__}) is not governed by this runtime (swapped in after "
                                "govern_agent?)", integration=INTEGRATION)
        run = ctl.run_for(callback_context)
        with _PENDING_LOCK:
            _PENDING[id(llm_request)] = (run, rt)
            while len(_PENDING) > _CAP:
                _PENDING.popitem(last=False)
        return None

    async def context_compiler_before_tool(tool: Any, args: Any, tool_context: Any) -> Optional[dict]:
        from google.adk.tools.agent_tool import AgentTool
        run = ctl.run_for(tool_context)
        _LINK.set(_Link(rt, run))  # task-local: the nested Runner of an AgentTool joins this run
        if _is_internal(tool):
            return None
        inv = tool_context.invocation_id
        sub = tool.agent if isinstance(tool, AgentTool) else None
        err = None
        if sub is not None and fw.wrap_models_enabled() and not _agent_governed(sub, rt):
            code, text = "model_ungoverned", fw.refusal_for("model_ungoverned")
        else:
            async with run.binding.ascope(rt, FRAMEWORK, run.run):
                with ctl.lock:
                    mine = ctl.inv_nodes.get(inv, ())
                if _cur_exec() not in mine:  # the execution current here is not this invocation's: no stale parent
                    emb._ACTING.set(dataclasses.replace(emb._ACTING.get(), exec=None))
                check = await fw.acheck_tool(rt, _tool_key(ctl, tool), require_acting=ctl.person)
            await _tool_seen(ctl, tool_context, check, run)
            if check.allowed:
                return None
            code, text, err = check.code, check.text, check.error
        if ctl.on_tool_refused == "raise":
            raise err if err is not None else fw.refuse(rt, code, 403, f"tool call refused ({code})",
                                                        integration=INTEGRATION)
        return {"error": text}

    for fn in (context_compiler_before_model, context_compiler_before_tool):
        fn._cc_rt = rt  # type: ignore[attr-defined]
    return context_compiler_before_model, context_compiler_before_tool


async def _tool_seen(ctl: _Ctl, tool_context: Any, check: Any, run: _Run) -> None:
    """The attempt of an allowed tool call is kept for its end (after / error callback); the nested Runner of an
    `AgentTool` is linked to it; a call that could not be checked is recorded as denied; a confirmation the person has
    answered is recorded (observed only)."""
    try:
        att = check.verdict.attempt if check.verdict is not None else None
        if att is not None and att.allowed:
            key = ctl.attempt_key(tool_context)
            if key is not None:
                with ctl.lock:
                    if len(ctl.attempts) >= _CAP:
                        ctl.attempts.pop(next(iter(ctl.attempts)), None)
                    ctl.attempts[key] = att
            _LINK.set(_Link(ctl.rt, run, att.exec_id))
        elif check.verdict is None and not check.allowed:
            await _put(ctl, tool_context, {"exec_id": uuid.uuid4().hex, "type": "tool", "phase": "denied",
                                           "parent_exec_id": _cur_exec(), "error_class": "refused"})
        conf = getattr(tool_context, "tool_confirmation", None)
        if conf is not None and att is not None and att.allowed:
            if getattr(conf, "confirmed", False):
                await ctl.approval(tool_context, "approved", parent=_cur_exec())
                await ctl.approval(tool_context, "resumed", parent=_cur_exec(), links=[att.exec_id])
            else:
                await ctl.approval(tool_context, "rejected", parent=_cur_exec())
                att.cancelled()  # the tool will not run: ADK answers "rejected" without calling it
                with ctl.lock:
                    ctl.attempts.pop(ctl.attempt_key(tool_context), None)
    except Exception:  # noqa: BLE001
        _drop(ctl.rt)


def _agent_governed(agent: Any, rt: Any) -> bool:
    """Every LlmAgent from `agent` down carries this runtime's callbacks and a governed model."""
    from google.adk.agents import LlmAgent
    seen: set = set()
    stack = [agent]
    while stack:
        a = stack.pop()
        if id(a) in seen:
            continue
        seen.add(id(a))
        if isinstance(a, LlmAgent):
            ours = [c for c in _as_list(a.before_model_callback) if getattr(c, "_cc_rt", None) is rt]
            tools = [c for c in _as_list(a.before_tool_callback) if getattr(c, "_cc_rt", None) is rt]
            if not ours or not tools or getattr(a.canonical_model.generate_content_async, "_cc_rt", None) is not rt:
                return False
        stack.extend(_children(a))
    return True


def _as_list(cb: Any) -> list:
    return [] if cb is None else list(cb) if isinstance(cb, (list, tuple)) else [cb]


# ---- the walk: validate everything first, change afterwards ----

def _children(node: Any) -> list:
    """Static children (sub-agents, workflow nodes, node tools) and the agents behind `AgentTool`s."""
    from google.adk.agents import LlmAgent
    from google.adk.tools.agent_tool import AgentTool
    out = list(node._iter_static_children())
    if isinstance(node, LlmAgent):
        for t in node.tools:
            if isinstance(t, AgentTool):
                out.append(t.agent)
    return out


def _walk(rt: Any, root: Any) -> tuple:
    """(llm agents in the graph, McpToolsets by agent), validating everything. Nothing is changed."""
    from google.adk.agents import LlmAgent
    seen, order = set(), []
    stack = [root]
    plan: dict = {"_tree": set()}
    while stack:
        n = stack.pop()
        if id(n) in seen:
            continue
        seen.add(id(n))
        if {c.__name__ for c in type(n).__mro__} & {"LangGraphAgent", "RemoteA2aAgent"}:  # optional packages: by name
            raise fw.refuse(rt, "unsupported_client", 400, f"{type(n).__name__} runs a model or agent outside the "
                            "embedded runtime's reach", integration=INTEGRATION)
        if isinstance(n, LlmAgent):
            order.append(n)
            plan["_tree"].add(id(n))
        stack.extend(_children(n))
    for a in order:
        if a.code_executor is not None:
            raise fw.refuse(rt, "unsupported_client", 400, f"agent {a.name!r}: a code executor runs model-written code "
                            "outside the tool check", integration=INTEGRATION)
    # a Gemini-only built-in tool needs a Gemini model; any model check below covers it
    models: list = []
    for a in order:
        _effective(rt, a, plan)
    done: set = set()
    for a in order:
        _, model, from_name = plan[id(a)]
        if id(model) in done:
            continue
        done.add(id(model))
        models.append((a, model, _family(rt, model, f"agent {a.name!r} model")))
    return order, plan, models


def govern_agent(rt: Any, agent: Any, *, user_token: Optional[str] = None, project: Optional[str] = None,
                 conversation: Optional[str] = None, on_tool_refused: str = "result",
                 mcp_servers: Optional[Mapping] = None, litellm_client: Any = None) -> Any:
    """Govern `agent` and everything reachable from it (see the module docstring). Answers `agent`.

    `user_token` / `project` / `conversation`: who the agent acts for. The conversation is `conversation`, else the
    digest of the ADK session id (session state `cc` may override `project` / `conversation` / `thread` per session).
    `on_tool_refused`: `"result"` (the model gets the refusal text as the tool's result, the run continues) or
    `"raise"` (`Refused` out of the run). `mcp_servers`: `{McpToolset: server name}` so the toolset's tools are keyed
    `mcp__<server>__<tool>` (FM6). `litellm_client`: an `openai.AsyncOpenAI` every `LiteLlm('openai/...')` model
    sends through (timeouts, headers, a proxy), wrapped by the runtime; else one is built per `api_key` / `api_base`.

    Refused (`Refused`, 400, nothing changed): any model but `AnthropicLlm` / `OpenAILlm` / `LiteLlm('openai/...')`
    (native Gemini included), `RemoteA2aAgent`, `LangGraphAgent`, an agent with a code executor
    (`unsupported_client`); a model or agent of another runtime (`model_ungoverned`). `rt=None` (local mode): `agent`
    unchanged."""
    if rt is None:
        return fw.local_passthrough(agent, "govern_agent")
    if on_tool_refused not in ("result", "raise"):
        raise ValueError("on_tool_refused must be 'result' or 'raise'")
    fw.check_requires(INTEGRATION, REQUIRES)
    from google.adk.agents import BaseAgent
    from google.adk.tools.mcp_tool.mcp_toolset import McpToolset
    if not isinstance(agent, BaseAgent):
        raise fw.refuse(rt, "unsupported_client", 400, f"{type(agent).__name__} is not an ADK agent",
                        integration=INTEGRATION)
    servers: dict = {}
    for toolset, name in (mcp_servers or {}).items():
        if not isinstance(toolset, McpToolset) or not isinstance(name, str) or not name:
            raise TypeError("mcp_servers must map McpToolset instances to non-empty server names")
        servers[id(toolset._mcp_session_manager)] = name
        if getattr(toolset, "tool_name_prefix", None) != f"mcp__{name}_":
            fw._once(f"adk-prefix:{name}", __import__("logging").WARNING, "context_compiler: McpToolset for server %r "
                     "has no tool_name_prefix='mcp__%s_': the model sees the bare tool names, so the request and "
                     "reply gates cannot key them as mcp__%s__<tool> (the execute check still does)", name, name, name)
    base = fw.Binding(user_token=user_token, project=project, conversation=conversation,
                      context_source=_context_binding)
    order, plan, models = _walk(rt, agent)
    for a in order:
        for cb in _as_list(a.before_model_callback) + _as_list(a.before_tool_callback):
            owner = getattr(cb, "_cc_rt", None)
            if owner is not None and owner is not rt:
                raise fw.refuse(rt, "unsupported_client", 400, "the agent is already governed by another runtime",
                                integration=INTEGRATION)
    ctl = _Ctl(rt, base, on_tool_refused, servers)
    require = base.user_token is not None
    for _, model, family in models:
        _govern_model(rt, model, family, require, litellm_client)
    before_model, before_tool = _callbacks(ctl)
    before_agent, after_agent, after_tool, on_tool_error = _lifecycle(ctl)
    for a in _all_agents(agent):
        a.before_agent_callback = _first(a.before_agent_callback, before_agent, rt)
        a.after_agent_callback = _first(a.after_agent_callback, after_agent, rt)
    for a in order:
        a.after_tool_callback = _first(a.after_tool_callback, after_tool, rt)
        a.on_tool_error_callback = _first(a.on_tool_error_callback, on_tool_error, rt)
    for a in order:
        _, model, from_name = plan[id(a)]
        if from_name:
            a.model = model  # the name, resolved the way ADK resolves it, as the governed instance
        if not any(getattr(c, "_cc_rt", None) is rt for c in _as_list(a.before_model_callback)):
            a.before_model_callback = _as_list(a.before_model_callback) + [before_model]
        if not any(getattr(c, "_cc_rt", None) is rt for c in _as_list(a.before_tool_callback)):
            a.before_tool_callback = _as_list(a.before_tool_callback) + [before_tool]
    return agent
