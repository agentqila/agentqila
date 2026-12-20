"""Governed LangChain v1 / LangGraph on the embedded runtime (C3 R5, FM20; plan 2026-10-24 Task 4).

    from context_compiler.embedded import Runtime
    from context_compiler.embedded_langchain import GovernedMiddleware, govern_chat_model, governed_tool_node

    rt = Runtime.from_env()                              # None in local mode: every helper hands its object back
    model = govern_chat_model(rt, ChatAnthropic(model="claude-haiku-4-5"))      # or ChatOpenAI(...)
    agent = create_agent(model, tools, middleware=[..., GovernedMiddleware(rt, user_token=tok)])   # LAST in the list

    # a hand-built graph: the tool node checks every execution
    builder.add_node("tools", governed_tool_node(rt, tools, user_token=tok))

What each piece does (it decides nothing; verdicts come from the Rust core):

- `govern_chat_model(rt, model)`: the model's own provider clients (`ChatAnthropic._client` / `_async_client`,
  `ChatOpenAI.root_client` / `root_async_client`) become `rt.wrap`'d clients, in place (FM2). LangChain hands every
  model with the same base URL one process-wide cached HTTP client; a governed model gets its own first, so governing
  it governs nothing else and an ungoverned sibling stays detectably ungoverned (FM3). Other chat model classes and
  `ChatOpenAI(use_responses_api=True)` are refused `unsupported_client` (FM4); a `ChatOpenAI` that would pick the
  Responses API per request is pinned to chat completions.
- `GovernedMiddleware(rt, ...)`: `before_agent` mints one run id per agent invocation into the state (`cc_run_id`; a
  resumed thread keeps it, FM9); `wrap_model_call` checks the model about to be called is governed by this runtime
  (`model_ungoverned` otherwise, FM3) and enters the run binding (person, project, run, the thread's conversation
  digest, FM10, FM11) around the call; `wrap_tool_call` asks the core whether the tool may run now (FM5) and either
  runs it or answers the refusal `ToolMessage` (FM7; `on_tool_refused="raise"` raises instead). Sync and async.
  Put it LAST in `middleware=[...]`: LangChain makes the first middleware the outermost, and only the innermost one
  sees the model and tool a request finally goes to (another middleware's `request.override(model=...)`, a fallback
  model, a retry).
- `governed_tool_node(rt, tools, ...)`: a LangGraph `ToolNode` with the same tool check, for graphs without
  `create_agent` (graph code that runs tools with no model reply is checked too).
- `governed_retry(**kw)`: LangChain's `ModelRetryMiddleware` that never retries a refusal (FM23).

Identity (FM11, FM12): `user_token` / `project` bind statically; the run's `runtime.context[context_key]` (a mapping
with `user_token`, `project`, `conversation`, `thread`) binds per run and wins. When a person is bound the model's
clients are made to require one (`require_acting`), so a model call that lost the context in some worker thread is
refused `acting_required`, never sent with the application's own (wider) rights.
"""
from __future__ import annotations

import contextlib
import functools
import hashlib
import inspect
import threading
import weakref
from collections import OrderedDict
from dataclasses import replace
from typing import Any, Callable, Mapping, Optional

from context_compiler import embedded as emb
from context_compiler import embedded_exec as xe
from context_compiler import embedded_frameworks as fw
from context_compiler.embedded import Refused

FRAMEWORK = "langgraph"  # the framework name in the conversation digest (FM10)
INTEGRATION = "langchain"  # the SUPPORTED / REQUIRES integration name

_HOOKS = ("before_agent", "wrap_model_call", "awrap_model_call", "wrap_tool_call", "awrap_tool_call")


def _tool_node_takes_wrappers() -> bool:
    from langgraph.prebuilt import ToolNode
    params = inspect.signature(ToolNode.__init__).parameters
    return "wrap_tool_call" in params and "awrap_tool_call" in params


def _anthropic_clients() -> bool:
    from langchain_anthropic import ChatAnthropic
    return all(isinstance(inspect.getattr_static(ChatAnthropic, a, None), functools.cached_property)
               for a in ("_client", "_async_client"))


def _openai_clients() -> bool:
    from langchain_openai import ChatOpenAI
    fields = getattr(ChatOpenAI, "model_fields", {})
    return all(a in fields for a in ("root_client", "root_async_client", "use_responses_api"))


#: FM27: what the middleware and the tool node rely on.
MIDDLEWARE_REQUIRES = [f"langchain.agents.middleware:AgentMiddleware.{h}" for h in _HOOKS] + [
    "langchain.agents.middleware:ModelRetryMiddleware",
    "langgraph.prebuilt:ToolNode",
    ("langgraph.prebuilt.ToolNode accepts wrap_tool_call / awrap_tool_call", _tool_node_takes_wrappers),
    "langchain_core.messages:ToolMessage",
    # execution lifecycle (public callback hooks; see the section below)
    "langchain_core.tracers.context:register_configure_hook",
    "langchain_core.callbacks:BaseCallbackHandler",
    "langgraph.errors:GraphInterrupt",
    "langgraph.types:Command",
]
#: What `govern_chat_model` relies on, per provider package (only the one in use is checked).
ANTHROPIC_REQUIRES = ["langchain_anthropic:ChatAnthropic",
                      ("langchain_anthropic.ChatAnthropic._client / _async_client (cached properties)",
                       _anthropic_clients)]
OPENAI_REQUIRES = ["langchain_openai:ChatOpenAI",
                   ("langchain_openai.ChatOpenAI.root_client / root_async_client / use_responses_api", _openai_clients)]
REQUIRES = MIDDLEWARE_REQUIRES + ANTHROPIC_REQUIRES + OPENAI_REQUIRES


# ---- models ----

def _family_of(model: Any) -> Optional[str]:
    """`anthropic` for a `ChatAnthropic` (or subclass), `openai` for a `ChatOpenAI` (or subclass), else None. By class
    name and module, so neither provider package is imported to answer."""
    for cls in type(model).__mro__:
        mod = getattr(cls, "__module__", "") or ""
        if cls.__name__ == "ChatAnthropic" and mod.startswith("langchain_anthropic"):
            return "anthropic"
        if cls.__name__ == "ChatOpenAI" and mod.startswith("langchain_openai"):
            return "openai"
    return None


_ATTRS = {"anthropic": ("_client", "_async_client"), "openai": ("root_client", "root_async_client")}


def _sdk_client(model: Any, family: str, aio: bool) -> Any:
    """The provider SDK client `model` sends with on the sync (or async) path. Forces LangChain's cached property."""
    return getattr(model, _ATTRS[family][1 if aio else 0], None)


def _own_http(model: Any, family: str, client: Any, aio: bool) -> None:
    """Give `client` an HTTP client of its own when it holds LangChain's process-wide cached default one (shared by
    every model with the same base URL and timeout): governing that would govern every sibling model too, and leave
    an ungoverned sibling indistinguishable from a governed one. The new client is built as LangChain builds its
    default (same class, base URL, timeout, proxy, socket options)."""
    http = getattr(client, "_client", None)
    if http is None or getattr(http, "_cc_embedded", None) is not None:
        return
    mod = type(http).__module__ or ""
    if not mod.startswith(("langchain_anthropic", "langchain_openai")):
        return  # the application's own HTTP client (or the SDK's per-client default): already this model's
    fresh = None
    if family == "openai":
        try:
            from langchain_openai.chat_models import _client_utils as cu
            build = cu._build_async_httpx_client if aio else cu._build_sync_httpx_client
            fresh = build(model.openai_api_base, model.request_timeout,
                          cu._resolve_socket_options(getattr(model, "http_socket_options", None)))
        except (ImportError, AttributeError, TypeError):
            fresh = None
    if fresh is None:
        kw: dict = {"base_url": http.base_url, "timeout": http.timeout}
        proxy = getattr(model, "anthropic_proxy", None) if family == "anthropic" else None
        if proxy:
            kw["proxy"] = proxy
        fresh = type(http)(**kw)
    client._client = fresh


def _as_sdk_error(r: Refused, family: Optional[str], client: Any) -> BaseException:
    """A middleware refusal of a LangChain model as that model's provider SDK status error, also the `Refused`
    (`fw.as_sdk_error`)."""
    return fw.as_sdk_error(r, family, client)


def govern_chat_model(rt: Any, model: Any, *, require_acting: bool = False) -> Any:
    """Make `model` (a `ChatAnthropic` or a `ChatOpenAI`) send every request, sync and async, streamed or not, through
    `rt` (FM2): both of its provider clients are `rt.wrap`'d in place. Answers the same object.

    `require_acting`: its calls are refused `acting_required` unless a person is in scope (FM12; `GovernedMiddleware`
    turns this on by itself when it binds a person). Refused `unsupported_client` (400): any other chat model class
    (Bedrock, Vertex, Gemini, Ollama, LiteLLM, Azure, ...) and `ChatOpenAI(use_responses_api=True)` or one whose
    settings select the Responses API (FM4: use `use_responses_api=False`). Refused `unsupported_framework_version`
    when an attribute it relies on is missing (FM27). `rt=None` (local mode): `model` unchanged."""
    if rt is None:
        return fw.local_passthrough(model, "govern_chat_model")
    family = _family_of(model)
    if family is None:
        raise fw.refuse(rt, "unsupported_client", 400,
                        f"{type(model).__name__} is not governed by the embedded runtime; use ChatAnthropic or "
                        "ChatOpenAI (chat completions)", integration=INTEGRATION)
    fw.check_requires(INTEGRATION, ANTHROPIC_REQUIRES if family == "anthropic" else OPENAI_REQUIRES)
    if family == "openai":
        if model.use_responses_api is True or model._use_responses_api({}):
            raise _as_sdk_error(fw.refuse(rt, "unsupported_client", 400, "ChatOpenAI uses the OpenAI Responses API, "
                                          "which the embedded runtime does not govern; use "
                                          "ChatOpenAI(use_responses_api=False)", integration=INTEGRATION),
                                family, model.root_client or model.root_async_client)
        if model.use_responses_api is None:
            model.use_responses_api = False  # pinned: never picked per request (FM4)
    for aio in (False, True):
        client = _sdk_client(model, family, aio)
        if client is None:  # ChatOpenAI without a key for this side: it cannot call, the per-call check refuses
            continue
        if family == "openai":
            resource = getattr(model, "async_client" if aio else "client", None)
            if resource is not None and getattr(resource, "_client", None) is not client:
                raise fw.refuse(rt, "unsupported_client", 400, "ChatOpenAI.client does not belong to its "
                                "root_client; pass the provider clients through root_client / root_async_client",
                                integration=INTEGRATION)
        if fw.wrap_models_enabled():
            _own_http(model, family, client, aio)
        fw.wrap_client(rt, client, require_acting=require_acting)
    return model


def _ensure_model(rt: Any, model: Any, aio: bool) -> Any:
    """FM3, per call: the client `model` will send with on this path is governed by `rt`; else `model_ungoverned`."""
    if not fw.wrap_models_enabled():
        return None
    family = _family_of(model)
    if family is None:
        raise fw.refuse(rt, "model_ungoverned", 400, f"the model ({type(model).__name__}) is not governed by this "
                        "runtime", integration=INTEGRATION)
    client = _sdk_client(model, family, aio)
    if family == "openai" and model.use_responses_api is not False:
        raise _as_sdk_error(fw.refuse(rt, "model_ungoverned", 400, "the model may use the OpenAI Responses API; "
                                      "govern it with govern_chat_model", integration=INTEGRATION), family, client)
    try:
        fw.ensure_governed(rt, client)
    except Refused as r:
        raise _as_sdk_error(r, family, client) from None
    return client


def refusal_of(exc: BaseException) -> Optional[Refused]:
    """The runtime's refusal behind `exc`, or None. langchain-anthropic / langchain-openai re-raise a provider SDK
    status error as their own subclass of it (`AnthropicPermissionDeniedError`, `OpenAIRateLimitError`, ...) built
    from its message, response and body, so the `Refused` it was is only its `__cause__`; `GovernedMiddleware` puts
    it back on the error it raises (`_retag`). For a model called directly, outside the middleware, ask here."""
    seen = 0
    while exc is not None and seen < 8:
        if isinstance(exc, Refused):
            return exc
        exc, seen = exc.__cause__, seen + 1
    return None


def _retag(exc: BaseException) -> Optional[BaseException]:
    """`exc` (from a model call) as an error that is both what LangChain raised and the `Refused` behind it (section
    3a: the provider SDK's error class, also `Refused`); None when `exc` needs no change."""
    if isinstance(exc, Refused):
        return None
    r = refusal_of(exc)
    if r is None:
        return None
    from context_compiler import embedded_clients
    try:
        out = embedded_clients._combine(exc, r)
    except TypeError:  # a class that cannot take the mixin: unchanged (the refusal is its cause)
        return None
    out.__cause__, out.__context__ = exc.__cause__, exc.__context__
    return out.with_traceback(exc.__traceback__)


def _require_person(client: Any) -> None:
    """Latch `require_acting` on a governed client (it only ever turns on, as `rt.wrap(require_acting=True)`)."""
    adapter = getattr(getattr(client, "_client", None), "_cc_embedded", None)
    if adapter is not None:
        adapter.require_acting = True


# ---- bindings ----

def _context_reader(key: str) -> Callable[[Any], Optional[Mapping]]:
    def read(ctx: Any) -> Optional[Mapping]:
        got = ctx.get(key) if isinstance(ctx, Mapping) else getattr(ctx, key, None)
        return got if isinstance(got, Mapping) or got is None else _bad_context(key)
    return read


def _bad_context(key: str) -> Mapping:
    raise TypeError(f"runtime.context[{key!r}] must be a mapping (user_token, project, conversation, thread)")


def _thread_of(config: Any) -> Optional[str]:
    if not isinstance(config, Mapping):
        return None
    tid = (config.get("configurable") or {}).get("thread_id")
    return None if tid is None or tid == "" else str(tid)


def _current_config() -> Any:
    try:
        from langgraph.config import get_config
        return get_config()
    except Exception:  # noqa: BLE001 - outside a runnable context there is no config
        return None


def _state_get(state: Any, key: str) -> Any:
    if isinstance(state, Mapping):
        return state.get(key)
    return getattr(state, key, None)


# ---- execution lifecycle (auto-instrumentation phase 3: LangGraph / LangChain) ----
#
# Public hooks only:
#   - a LangChain callback handler registered with `langchain_core.tracers.context.register_configure_hook`, so it is
#     added to every run's callback manager with no per-invocation argument. It sees chain runs with their explicit
#     `run_id` / `parent_run_id` (the framework's own parentage, never inferred from names or timing). A chain run that
#     carries the LangGraph node marker (tag `graph:step:N` and `metadata["langgraph_node"] == name`) is a graph node
#     -> an `agent` exec; the run that parents a node is a graph -> `workflow` (outermost) or `team` (a subgraph).
#   - `GraphInterrupt` reaching a run (`on_chain_error`) -> approval `requested` (one per `Interrupt.id`, replay-safe);
#     a `Command(resume=...)` starting a graph on a thread with a pending approval -> `approved` / `rejected` (only when
#     the value has the documented human-in-the-loop shape `{"decisions": [{"type": ...}]}`) and `resumed`. Observed
#     only: nothing here grants, resumes or verifies a decision.
#   - the middleware / tool node wrappers add the tool attempts (`rt.tool_call` -> `verdict.attempt`) and the SDK-layer
#     model retries; the node's exec rides the `_ACTING` contextvar (set inside the node's own context), so concurrent
#     sibling nodes stay siblings and threads / tasks started from a node (`copy_context`) inherit it.
# Content-free: no inputs, outputs, interrupt values or resume values are read except the enum `type` of a
# human-in-the-loop decision. Telemetry failures are swallowed.

_NODE_TAG = "graph:step:"
_OWN_NODE = "GovernedMiddleware."  # this module's own bookkeeping nodes (before_agent): not an exec of their own
_STATE_MAX = 8192
_STATES: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_HOOK: dict = {}
_HOOK_LOCK = threading.Lock()


def _uuid_hex() -> str:
    """A fresh exec id: the compact per-process-nonce + counter id (20 hex), not a random 32-hex uuid, so the upload
    stays small. Unique across processes and still an `ok_id`."""
    from context_compiler import embedded_exec
    return embedded_exec.new_exec_id()


class _Rec:
    __slots__ = ("exec_id", "type", "run", "t0", "thread", "alias", "label", "up")

    def __init__(self, exec_id: str, type: str, run: str, t0: float, thread: Optional[str], alias: bool = False,
                 label: Optional[str] = None, up: Optional[str] = None):
        self.exec_id, self.type, self.run, self.t0, self.thread, self.alias, self.label, self.up = (
            exec_id, type, run, t0, thread, alias, label, up)


def _digest(*parts: Any) -> str:
    return hashlib.sha256("\x1f".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:32]


def _decision(value: Any) -> Optional[str]:
    """`approved` / `rejected` for a resume value of the documented human-in-the-loop shape, else None (a free-form
    resume value is never interpreted)."""
    if isinstance(value, Mapping) and isinstance(value.get("decisions"), list):
        kinds = [d.get("type") for d in value["decisions"] if isinstance(d, Mapping)]
        if kinds and all(k in ("approve", "edit", "reject") for k in kinds):
            return "rejected" if "reject" in kinds else "approved"
    return None


def _is_interrupt(error: Any) -> bool:
    from langgraph.errors import GraphInterrupt
    return isinstance(error, GraphInterrupt)


class _ExecState:
    """One runtime's view of the LangChain runs in flight."""

    def __init__(self, rt: Any):
        self._rt = weakref.ref(rt)
        self.lock = threading.RLock()
        self.static: Optional[fw.Binding] = None
        self.parent: "OrderedDict" = OrderedDict()   # chain run -> its parent chain run (explicit, from the framework)
        self.recs: dict = {}                         # chain run -> _Rec
        self.tokens: dict = {}                       # chain run -> contextvar token (a node's)
        self.commands: dict = {}                     # chain run -> thread, for a run started by Command(resume=...)
        self.resume_value: dict = {}
        self.interrupted: set = set()
        self.pending: dict = {}                      # thread -> {interrupt id: (approval exec, run, node exec)}
        self.gens: dict = {}                         # (thread, interrupt id) -> how often it was answered (an id repeats)
        self.phases: "OrderedDict" = OrderedDict()   # (exec, phase) already emitted for approvals

    @property
    def rt(self) -> Any:
        rt = self._rt()
        return None if rt is None or getattr(rt, "_closed", False) else rt

    # -- plumbing --

    def _acting(self, run: str, exec_id: Optional[str] = None) -> Any:
        cur = emb._ACTING.get()
        a = replace(cur, run=run)
        if cur.user_token is None and self.static is not None and self.static.user_token:
            a = self.rt.acting_as(user_token=self.static.user_token, project=self.static.project, run=run)._acting
        return replace(a, exec=exec_id)

    def _emit(self, run: str, fields: dict, fetch: bool = True) -> None:
        rt = self.rt
        if rt is not None:
            xe.emit(rt, self._acting(run), {"basis": "observed", **fields}, fetch=fetch)

    def _nearest(self, run_id: Any) -> Optional[_Rec]:
        """The exec of the closest ancestor run (the run itself first) that has one: explicit parent pointers only."""
        with self.lock:
            for _ in range(256):
                if run_id is None:
                    return None
                rec = self.recs.get(run_id)
                if rec is not None:
                    return rec
                run_id = self.parent.get(run_id)
        return None

    def workflow_of(self, exec_id: Optional[str]) -> Optional[str]:
        """The exec id of the outermost workflow above `exec_id` (the execution itself first), by the explicit
        graph / node / subgraph pointers recorded when each was seen; None when it is not inside a graph run."""
        with self.lock:
            by = {r.exec_id: r for r in self.recs.values()}
        for _ in range(256):
            rec = by.get(exec_id) if exec_id is not None else None
            if rec is None:
                return None
            if rec.type == "workflow":
                return rec.exec_id
            exec_id = rec.up
        return None

    def _approval(self, eid: str, phase: str, run: str, parent: Optional[str]) -> None:
        with self.lock:
            if (eid, phase) in self.phases:
                return
            self.phases[(eid, phase)] = True
            while len(self.phases) > _STATE_MAX:
                self.phases.popitem(last=False)
        self._emit(run, {"exec_id": eid, "type": "approval", "phase": phase, "basis": "observed",
                         "parent_exec_id": parent})

    # -- starts --

    def chain_start(self, inputs: Any, run_id: Any, parent_id: Any, name: Optional[str], tags: Any,
                    metadata: Any) -> None:
        from langgraph.types import Command
        meta = metadata if isinstance(metadata, Mapping) else {}
        thread = meta.get("thread_id")
        thread = str(thread) if thread is not None else None
        with self.lock:
            self.parent[run_id] = parent_id
            while len(self.parent) > _STATE_MAX * 4:
                self.parent.popitem(last=False)
            if isinstance(inputs, Command) and getattr(inputs, "resume", None) is not None:
                self.commands[run_id] = thread
                self.resume_value[run_id] = inputs.resume
        is_node = (any(isinstance(t, str) and t.startswith(_NODE_TAG) for t in (tags or ()))
                   and name is not None and meta.get("langgraph_node") == name and parent_id is not None)
        if not is_node:
            return
        graph = self._graph(parent_id, thread)
        if graph is None:
            return
        if name.startswith(_OWN_NODE):
            rec = _Rec(graph.exec_id, "agent", graph.run, self.rt._clock(), graph.thread, alias=True)
        else:
            label = name if xe.label_ok(name) else None
            rec = _Rec(_uuid_hex(), "agent", graph.run, self.rt._clock(), graph.thread, label=label, up=graph.exec_id)
            self._emit(rec.run, {"exec_id": rec.exec_id, "type": "agent", "phase": "started", "label": label,
                                 "parent_exec_id": graph.exec_id})
        with self.lock:
            self.recs[run_id] = rec
        cur = emb._ACTING.get()
        self.tokens[run_id] = emb._ACTING.set(replace(cur, run=rec.run, exec=rec.exec_id))

    def _graph(self, run_id: Any, thread: Optional[str]) -> Optional[_Rec]:
        rec = self.recs.get(run_id)
        if rec is not None:
            return rec
        rt = self.rt
        if rt is None:
            return None
        anc = self._nearest(self.parent.get(run_id))
        links: list = []
        if anc is not None:
            kind, run, parent = "team", anc.run, anc.exec_id
        else:
            kind, parent = "workflow", None
            run = emb._ACTING.get().run
            if run_id in self.commands:
                resumed_run, links = self._resume(run_id, thread, run)
                run = run or resumed_run
                # The resumed segment continues the interrupted workflow: its primary parent is the one approval it
                # answers (same run only), not a free-floating second root (A2). The link stays for joins.
                if len(links) == 1 and run == resumed_run:
                    parent = links[0]
            run = run or fw.new_run_id()
        rec = _Rec(_uuid_hex(), kind, run, rt._clock(), thread, up=parent if kind == "team" else None)
        with self.lock:
            self.recs[run_id] = rec
        self._emit(run, {"exec_id": rec.exec_id, "type": kind, "phase": "started", "parent_exec_id": parent,
                         "links": links or None})
        return rec

    def _resume(self, run_id: Any, thread: Optional[str], in_run: Optional[str]) -> tuple:
        """A graph started by `Command(resume=...)` on a thread with pending approvals: record the decision the value
        carries (when it is a human-in-the-loop decision) and `resumed`. Answers (the run the approvals were asked in,
        links to the approvals of `in_run` / any run when none is in scope)."""
        key = self.commands.get(run_id) or thread
        value = self.resume_value.get(run_id)
        with self.lock:
            pend = dict(self.pending.get(key) or {}) if key is not None else {}
        run: Optional[str] = None
        links: list = []
        keyed = isinstance(value, Mapping) and any(k in pend for k in value)
        for iid, (eid, arun, parent) in pend.items():
            if keyed and iid not in value:
                continue
            verdict = _decision(value[iid] if keyed else value)
            if verdict is not None:
                self._approval(eid, verdict, arun, parent)
            self._approval(eid, "resumed", arun, parent)
            run = run or arun
            if in_run is None or arun == in_run:
                links.append(eid)
            with self.lock:
                (self.pending.get(key) or {}).pop(iid, None)
                self.gens[(key, iid)] = self.gens.get((key, iid), 0) + 1
        return run, links

    # -- ends --

    def _end(self, run_id: Any, error: Optional[BaseException]) -> None:
        with self.lock:
            rec = self.recs.pop(run_id, None)
            token = self.tokens.pop(run_id, None)
            interrupted = run_id in self.interrupted
            self.interrupted.discard(run_id)
            self.parent.pop(run_id, None)
            self.commands.pop(run_id, None)
            self.resume_value.pop(run_id, None)
        if token is not None:
            try:
                emb._ACTING.reset(token)
            except ValueError:  # ended in another context (a generator finalised elsewhere): not ours to reset
                pass
        rt = self.rt
        if rec is None or rec.alias or rt is None:
            return
        if (error is not None and _is_interrupt(error)) or (error is None and interrupted):
            phase, ec = "waiting", None
        else:
            phase, ec = xe.classify_exit(error)
        ms = max(0, int((rt._clock() - rec.t0) * 1000))
        self._emit(rec.run, {"exec_id": rec.exec_id, "type": rec.type, "phase": phase, "error_class": ec,
                             "duration_ms": ms, "label": rec.label}, fetch=phase != "cancelled")

    def chain_end(self, run_id: Any) -> None:
        self._end(run_id, None)

    def chain_error(self, run_id: Any, error: BaseException) -> None:
        if _is_interrupt(error):
            self._interrupt(run_id, error)
        self._end(run_id, error)

    def _interrupt(self, run_id: Any, error: BaseException) -> None:
        anc = self._nearest(run_id)
        with self.lock:
            rid = run_id
            for _ in range(256):  # every run above the raising one waits (a graph's own end reads as success)
                if rid is None:
                    break
                self.interrupted.add(rid)
                rid = self.parent.get(rid)
        if anc is None:
            return
        items = error.args[0] if error.args and isinstance(error.args[0], (tuple, list)) else ()
        key = anc.thread or anc.run
        for it in items:
            iid = getattr(it, "id", None)
            if not isinstance(iid, str) or not iid:
                continue
            with self.lock:
                eid = _digest("approval", key, iid, self.gens.get((key, iid), 0))
                self.pending.setdefault(key, {})[iid] = (eid, anc.run, anc.exec_id)
                while len(self.pending) > _STATE_MAX:
                    self.pending.pop(next(iter(self.pending)))
                while len(self.gens) > _STATE_MAX:
                    self.gens.pop(next(iter(self.gens)))
            self._approval(eid, "requested", anc.run, anc.exec_id)


def _handler() -> Any:
    h = _HOOK.get("handler")
    if h is not None:
        return h
    from langchain_core.callbacks import BaseCallbackHandler

    def each() -> list:
        return [s for s in list(_STATES.values()) if s.rt is not None]

    class ExecCallbacks(BaseCallbackHandler):
        """Reports the LangGraph structure of every run for a runtime that called `instrument_exec` (or built a governed
        middleware / tool node). Inline (the run's own thread and context); never raises."""
        run_inline = True
        raise_error = False

        def on_chain_start(self, serialized, inputs, *, run_id, parent_run_id=None, tags=None, metadata=None, **kw):
            for s in each():
                try:
                    s.chain_start(inputs, run_id, parent_run_id, kw.get("name"), tags, metadata)
                except Exception:  # noqa: BLE001 - telemetry never changes the application
                    pass

        def on_chain_end(self, outputs, *, run_id, **kw):
            for s in each():
                try:
                    s.chain_end(run_id)
                except Exception:  # noqa: BLE001
                    pass

        def on_chain_error(self, error, *, run_id, **kw):
            for s in each():
                try:
                    s.chain_error(run_id, error)
                except Exception:  # noqa: BLE001
                    pass

    ExecCallbacks.__module__ = __name__
    return _HOOK.setdefault("handler", ExecCallbacks())


def instrument_exec(rt: Any, *, binding: Optional[fw.Binding] = None) -> None:
    """Report the LangGraph structure (graphs, subgraphs, nodes, interrupts and resumes) of every run in this process
    to `rt`'s execution tree. `GovernedMiddleware` and `governed_tool_node` call it on construction (idempotent); a
    hand-built graph that uses neither calls it once. `binding`: the static person / project the structure events
    are attributed to (a per-run `runtime.context` binding is known only inside a model or tool call). `rt=None`:
    nothing."""
    if rt is None:
        return
    fw.check_requires(INTEGRATION, MIDDLEWARE_REQUIRES)
    import contextvars

    from langchain_core.tracers.context import register_configure_hook
    handler = _handler()
    with _HOOK_LOCK:
        if "var" not in _HOOK:
            _HOOK["var"] = contextvars.ContextVar("cc_embedded_exec_callbacks", default=handler)
            register_configure_hook(_HOOK["var"], True)
        st = _STATES.get(rt)
        if st is None:
            st = _STATES[rt] = _ExecState(rt)
    if binding is not None and binding.user_token is not None:
        st.static = binding


OUTCOMES = ("rejected",)


def exec_outcome(rt: Any, outcome: str) -> Optional[str]:
    """Report, as the application, how the LangGraph workflow this code runs in ended when that differs from a normal
    return: `rejected` = the application stopped the run because a human rejected it (for example after the second
    rejection). Call it from inside a graph node (or a tool / model call under one) once the application has decided;
    LangGraph publishes no content-free signal for it (a graph that stops after a rejection simply returns), so the
    reducer never infers it from approvals. It records one explicit lifecycle fact (`basis: explicit`, phase `rejected`)
    on the outermost workflow execution; the execution's own status stays what the hooks saw, and the tree page shows
    the node as "Stopped: rejected (reported by the application)". Returns the workflow's exec id, or None when not
    inside a graph run observed by `instrument_exec` for `rt` (nothing is recorded). Never raises for telemetry
    failures; a bad `outcome` is a `ValueError`."""
    if outcome not in OUTCOMES:
        raise ValueError(f"outcome must be one of {OUTCOMES}")
    try:
        st = _STATES.get(rt)
    except TypeError:  # not a runtime
        return None
    if st is None or st.rt is None:
        return None
    wf = st.workflow_of(emb._ACTING.get().exec)
    if wf is None:
        return None
    rt.exec_event("workflow", outcome, exec_id=wf, parent=None)
    return wf


@contextlib.contextmanager
def _under(exec_id: Optional[str]):
    """The current execution is `exec_id` for the block (a tool attempt: work it starts is its child)."""
    if exec_id is None:
        yield
        return
    token = emb._ACTING.set(replace(emb._ACTING.get(), exec=exec_id))
    try:
        yield
    finally:
        try:
            emb._ACTING.reset(token)
        except ValueError:
            pass


def _safe_id(raw: Any) -> Optional[str]:
    if raw is None or raw == "":
        return None
    raw = str(raw)
    return raw if emb.ok_id(raw) and len(raw) <= 120 else _digest(raw)


def _report(handle: Any, exc: Optional[BaseException], out: Any = None) -> None:
    """The outcome of an allowed tool attempt. A swallowed failure (ToolNode turns a tool's exception into an error
    `ToolMessage`) is still `failed`; allowed is never success by itself."""
    try:
        if exc is None:
            if getattr(out, "status", None) == "error":
                handle.failed()
            else:
                handle.succeeded()
            return
        phase, _ = xe.classify_exit(exc)
        if phase == "cancelled":
            handle.cancelled()
        elif phase == "timed_out":
            handle.timed_out()
        else:
            handle.failed(exc)
    except Exception:  # noqa: BLE001
        pass


def _verdict_check(v: Any) -> fw.ToolCheck:
    return fw.ToolCheck(True, v.code, None, v) if v.allowed else fw.ToolCheck(False, v.code, fw.refusal_for(v), v)


def _tool_check(rt: Any, key: str, person: bool, **ids: Any) -> fw.ToolCheck:
    if not fw.tool_hooks_enabled():
        return fw.ToolCheck(True, "switched_off")
    try:
        return _verdict_check(rt.tool_call(key, require_acting=person, **ids))
    except Refused as r:
        return fw.ToolCheck(False, r.code, fw.refusal_for(r), None, r)


async def _atool_check(rt: Any, key: str, person: bool, **ids: Any) -> fw.ToolCheck:
    if not fw.tool_hooks_enabled():
        return fw.ToolCheck(True, "switched_off")
    try:
        return _verdict_check(await rt.tool_call_async(key, require_acting=person, **ids))
    except Refused as r:
        return fw.ToolCheck(False, r.code, fw.refusal_for(r), None, r)


class _Governor:
    """The binding and tool logic shared by the middleware and the tool node."""

    def __init__(self, rt: Any, user_token: Optional[str], project: Optional[str], conversation: Optional[str],
                 context_key: Optional[str], on_tool_refused: str):
        if on_tool_refused not in ("result", "raise"):
            raise ValueError("on_tool_refused must be 'result' or 'raise'")
        if context_key is not None and not isinstance(context_key, str):
            raise TypeError("context_key must be a string or None")
        self.rt = rt
        self.static = fw.Binding(user_token=user_token, project=project, conversation=conversation,
                                 context_source=_context_reader(context_key) if context_key else None)
        self.on_tool_refused = on_tool_refused
        self._attempts: "OrderedDict" = OrderedDict()   # (run, op) -> attempts so far
        self._inflight: dict = {}                       # (run, op) -> its attempt number while it runs
        self._model_tries: "OrderedDict" = OrderedDict()  # (run, id(request)) -> (weakref, n, op)
        self._lock = threading.Lock()
        instrument_exec(rt, binding=self.static)

    def binding(self, context: Any, config: Any) -> tuple:
        """(the binding for this call, whether a person is bound): static values, then the graph's thread id, then
        the run's context (the closest binding wins)."""
        b = self.static
        thread = _thread_of(config)
        if thread is not None:
            b = replace(b, thread=thread)
        b = b.resolve(context)
        return b, b.user_token is not None

    # -- tools --

    def _key(self, request: Any) -> str:
        name = request.tool_call["name"]
        meta = getattr(request.tool, "metadata", None) or {}
        server = meta.get("server_name") if isinstance(meta, Mapping) else None
        return fw.tool_key(name, server if isinstance(server, str) and server else None)

    def _refusal(self, request: Any, check: fw.ToolCheck) -> Any:
        if self.on_tool_refused == "raise":
            err = check.error
            raise _tool_refused(check.code, err.status if err is not None else 403)
        from langchain_core.messages import ToolMessage
        return ToolMessage(content=check.text, tool_call_id=request.tool_call["id"], name=request.tool_call["name"],
                           status="error")

    def _scope_args(self, request: Any) -> tuple:
        runtime = getattr(request, "runtime", None)
        b, person = self.binding(getattr(runtime, "context", None), getattr(runtime, "config", None))
        run = _state_get(getattr(request, "state", None), "cc_run_id")
        if run is None:
            run = ((getattr(runtime, "config", None) or {}).get("configurable") or {}).get("cc_run_id")
        return b, person, run

    def _ids(self, request: Any) -> dict:
        cid = _safe_id(request.tool_call.get("id"))
        return {"call_id": cid, "op_id": None if cid is None else "op_" + cid}

    def _begin(self, run: Optional[str], ids: dict) -> tuple:
        """`(attempt number, nested)`: the same tool call id asked again after its attempt ended is a retry by a layer
        above this hook (attempt + 1); asked again while it is still running it is this very call seen by a second
        hook (the same attempt, reported once)."""
        if ids["op_id"] is None:
            return None, False
        key = (run, ids["op_id"])
        with self._lock:
            if key in self._inflight:
                return self._inflight[key], True
            n = self._attempts.get(key, 0) + 1
            self._attempts[key] = n
            self._attempts.move_to_end(key)
            while len(self._attempts) > xe.SEEN_MAX:
                self._attempts.popitem(last=False)
            self._inflight[key] = n
            return n, False

    def _end_attempt(self, run: Optional[str], ids: dict, nested: bool, ok: bool) -> None:
        if ids["op_id"] is None or nested:
            return
        key = (run, ids["op_id"])
        with self._lock:
            self._inflight.pop(key, None)
            if ok:
                self._attempts.pop(key, None)

    def _kw(self, ids: dict, n: Optional[int]) -> dict:
        kw = {"op_id": ids["op_id"], "call_id": ids["call_id"], "attempt": n}
        if n is not None and n > 1:
            kw["retry_layer"] = "tool"
        return {k: v for k, v in kw.items() if v is not None}

    def tool(self, request: Any, handler: Callable) -> Any:
        b, person, run = self._scope_args(request)
        with b.scope(self.rt, FRAMEWORK, run):
            ids = self._ids(request)
            run_id = emb._ACTING.get().run
            n, nested = self._begin(run_id, ids)
            ok = False
            try:
                check = _tool_check(self.rt, self._key(request), person, **self._kw(ids, n))
                if not check.allowed:
                    return self._refusal(request, check)
                handle = check.verdict.attempt if check.verdict is not None else None
                report = handle is not None and handle.allowed and not nested
                with _under(handle.exec_id if handle is not None else None):
                    try:
                        out = handler(request)
                    except BaseException as exc:
                        if report:
                            _report(handle, exc)
                        raise
                ok = getattr(out, "status", None) != "error"
                if report:
                    _report(handle, None, out)
                return out
            finally:
                self._end_attempt(run_id, ids, nested, ok)

    async def atool(self, request: Any, handler: Callable) -> Any:
        b, person, run = self._scope_args(request)
        async with b.ascope(self.rt, FRAMEWORK, run):
            ids = self._ids(request)
            run_id = emb._ACTING.get().run
            n, nested = self._begin(run_id, ids)
            ok = False
            try:
                check = await _atool_check(self.rt, self._key(request), person, **self._kw(ids, n))
                if not check.allowed:
                    return self._refusal(request, check)
                handle = check.verdict.attempt if check.verdict is not None else None
                report = handle is not None and handle.allowed and not nested
                with _under(handle.exec_id if handle is not None else None):
                    try:
                        out = await handler(request)
                    except BaseException as exc:
                        if report:
                            _report(handle, exc)
                        raise
                ok = getattr(out, "status", None) != "error"
                if report:
                    _report(handle, None, out)
                return out
            finally:
                self._end_attempt(run_id, ids, nested, ok)

    # -- models --

    def _model_scope_args(self, request: Any, aio: bool) -> tuple:
        client = _ensure_model(self.rt, request.model, aio)
        runtime = getattr(request, "runtime", None)
        b, person = self.binding(getattr(runtime, "context", None), _current_config())
        if person and client is not None:
            _require_person(client)
        return b, _state_get(getattr(request, "state", None), "cc_run_id")

    def _model_try(self, run: Optional[str], request: Any) -> tuple:
        """`(attempt, op_id, key)`: the same request object handed to this hook again after a failed attempt is a
        retry by a layer above (`ModelRetryMiddleware`): attempt + 1 of the same operation."""
        key = (run, id(request))
        with self._lock:
            got = self._model_tries.get(key)
            if got is not None and got[0]() is request:
                n, op = got[1] + 1, got[2]
            else:
                n, op = 1, "mo_" + _uuid_hex()[:24]
            try:
                ref = weakref.ref(request)
            except TypeError:
                return 1, None, None
            self._model_tries[key] = (ref, n, op)
            self._model_tries.move_to_end(key)
            while len(self._model_tries) > 1024:
                self._model_tries.popitem(last=False)
        return n, op, key

    def _model_done(self, key: Any) -> None:
        if key is not None:
            with self._lock:
                self._model_tries.pop(key, None)

    def _retry_scope(self, n: int, op: Optional[str]) -> Any:
        if n > 1 and op is not None:
            return self.rt.exec_scope("custom", "model retry", op_id=op, attempt=n, retry_layer="sdk")
        return contextlib.nullcontext()

    def model(self, request: Any, handler: Callable) -> Any:
        b, run = self._model_scope_args(request, False)
        with b.scope(self.rt, FRAMEWORK, run):
            n, op, key = self._model_try(emb._ACTING.get().run, request)
            with self._retry_scope(n, op):
                try:
                    out = handler(request)
                except Exception as exc:
                    out = _retag(exc)
                    if out is None:
                        raise
                    raise out from exc.__cause__
            self._model_done(key)
            return out

    async def amodel(self, request: Any, handler: Callable) -> Any:
        b, run = self._model_scope_args(request, True)
        async with b.ascope(self.rt, FRAMEWORK, run):
            n, op, key = self._model_try(emb._ACTING.get().run, request)
            async with self._retry_scope(n, op):
                try:
                    out = await handler(request)
                except Exception as exc:
                    out = _retag(exc)
                    if out is None:
                        raise
                    raise out from exc.__cause__
            self._model_done(key)
            return out


_REFUSED_TOOL: dict = {}


def _tool_refused(code: str, status: int) -> Refused:
    """`on_tool_refused="raise"`: a `Refused` that is also LangChain's `ToolException` (the tool did not run). The
    ToolNode's default error handling re-raises it out of the graph."""
    cls = _REFUSED_TOOL.get("cls")
    if cls is None:
        from langchain_core.tools import ToolException
        cls = _REFUSED_TOOL["cls"] = type("ToolRefused", (Refused, ToolException), {"__module__": __name__})
    err = cls.__new__(cls)
    Refused.__init__(err, code, status, component="middleware")
    err.args = (fw.refusal_for(code),)
    return err


# ---- the middleware ----

_CLASS: dict = {}


def _middleware_class() -> type:
    cls = _CLASS.get("GovernedMiddleware")
    if cls is not None:
        return cls
    fw.check_requires(INTEGRATION, MIDDLEWARE_REQUIRES)
    from typing import Annotated

    from langchain.agents.middleware import AgentMiddleware, AgentState
    from langchain.agents.middleware.types import PrivateStateAttr
    from typing_extensions import NotRequired

    # The state hints are strings here (`from __future__ import annotations`); LangChain resolves them against this
    # module's globals, so the names they use must be there.
    globals().update(Annotated=Annotated, NotRequired=NotRequired, PrivateStateAttr=PrivateStateAttr)

    class GovernedState(AgentState):
        cc_run_id: NotRequired[Annotated[str, PrivateStateAttr]]

    class GovernedMiddleware(AgentMiddleware):
        """Governs a `create_agent` agent's model calls and tool executions with the embedded runtime `rt` (FM20).
        Put it last in `middleware=[...]`. `rt=None` (local mode): a middleware that changes nothing.

        `user_token` / `project` / `conversation`: the static binding; `context_key`: the key of the run's
        `runtime.context` holding a per-run binding mapping (None: not read); `on_tool_refused`: `"result"` (the
        model gets an error `ToolMessage` naming the code, the run continues) or `"raise"` (a `Refused` that is also
        a `ToolException` ends the run)."""

        state_schema = GovernedState

        def __init__(self, rt: Any, *, user_token: Optional[str] = None, project: Optional[str] = None,
                     conversation: Optional[str] = None, context_key: Optional[str] = "cc",
                     on_tool_refused: str = "result") -> None:
            super().__init__()
            self.rt = rt
            self._gov = None if rt is None else _Governor(rt, user_token, project, conversation, context_key,
                                                         on_tool_refused)
            if rt is None:
                fw.local_passthrough(self, "GovernedMiddleware")

        @property
        def name(self) -> str:
            return "GovernedMiddleware"

        def before_agent(self, state: Any, runtime: Any) -> Optional[dict]:
            # One run per invocation (FM9). This hook runs when an invocation starts, not when an interrupted one
            # resumes, so a resumed run keeps the id it began with (it is in the checkpointed state).
            # the run the enclosing graph node already carries (instrument_exec sets it), else a new one
            return None if self.rt is None else {"cc_run_id": emb._ACTING.get().run or fw.new_run_id()}

        async def abefore_agent(self, state: Any, runtime: Any) -> Optional[dict]:
            return self.before_agent(state, runtime)

        def wrap_model_call(self, request: Any, handler: Callable) -> Any:
            if self._gov is None:
                return handler(request)
            return self._gov.model(request, handler)

        async def awrap_model_call(self, request: Any, handler: Callable) -> Any:
            if self._gov is None:
                return await handler(request)
            return await self._gov.amodel(request, handler)

        def wrap_tool_call(self, request: Any, handler: Callable) -> Any:
            if self._gov is None or not fw.tool_hooks_enabled():
                return handler(request)
            return self._gov.tool(request, handler)

        async def awrap_tool_call(self, request: Any, handler: Callable) -> Any:
            if self._gov is None or not fw.tool_hooks_enabled():
                return await handler(request)
            return await self._gov.atool(request, handler)

    GovernedMiddleware.__module__ = __name__
    GovernedMiddleware.__qualname__ = "GovernedMiddleware"
    _CLASS["GovernedMiddleware"] = GovernedMiddleware
    return GovernedMiddleware


def __getattr__(name: str) -> Any:
    if name == "GovernedMiddleware":  # built on first use: LangChain is imported only then (FM26)
        return _middleware_class()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ---- the tool node ----

def governed_tool_node(rt: Any, tools: Any, *, user_token: Optional[str] = None, project: Optional[str] = None,
                       conversation: Optional[str] = None, context_key: Optional[str] = "cc",
                       on_tool_refused: str = "result", **kwargs: Any) -> Any:
    """A LangGraph `ToolNode(tools, **kwargs)` whose every tool execution is checked by the core first (FM5, FM20):
    allowed runs, refused answers the error `ToolMessage` (or raises, `on_tool_refused="raise"`). For graphs built by
    hand, including graph code that issues tool calls no model proposed. The binding is as `GovernedMiddleware`'s; the
    run is the state's `cc_run_id`, else `config["configurable"]["cc_run_id"]`, else the enclosing `acting_as` run.
    `rt=None` (local mode): a plain `ToolNode`. A `wrap_tool_call` / `awrap_tool_call` of your own in `kwargs` runs
    inside the check (it sees only allowed calls)."""
    fw.check_requires(INTEGRATION, MIDDLEWARE_REQUIRES)
    from langgraph.prebuilt import ToolNode
    if rt is None:
        return fw.local_passthrough(ToolNode(tools, **kwargs), "governed_tool_node")
    gov = _Governor(rt, user_token, project, conversation, context_key, on_tool_refused)
    inner, ainner = kwargs.pop("wrap_tool_call", None), kwargs.pop("awrap_tool_call", None)

    def wrap(request: Any, execute: Callable) -> Any:
        if not fw.tool_hooks_enabled():
            return inner(request, execute) if inner else execute(request)
        return gov.tool(request, (lambda r: inner(r, execute)) if inner else execute)

    async def awrap(request: Any, execute: Callable) -> Any:
        if ainner is None and inner is not None:
            raise TypeError("pass awrap_tool_call with wrap_tool_call for async graphs")
        if not fw.tool_hooks_enabled():
            return await (ainner(request, execute) if ainner else execute(request))
        return await gov.atool(request, (lambda r: ainner(r, execute)) if ainner else execute)

    return ToolNode(tools, wrap_tool_call=wrap, awrap_tool_call=awrap, **kwargs)


# ---- retries ----

def governed_retry(**kwargs: Any) -> Any:
    """LangChain's `ModelRetryMiddleware(**kwargs)` whose retry predicate never retries a refusal (`Refused`: the same
    call would be refused again, FM23); every other exception is retried as `retry_on` (default: LangChain's)
    says. Place it before `GovernedMiddleware` (outer), so each attempt is governed."""
    fw.check_requires(INTEGRATION, MIDDLEWARE_REQUIRES)
    from langchain.agents.middleware import ModelRetryMiddleware
    try:
        from langchain.agents.middleware._retry import (
            default_retry_on,
            should_retry_exception,
        )
    except ImportError:  # the predicate helpers moved: the documented defaults
        def default_retry_on(exc: BaseException) -> bool:
            return isinstance(exc, Exception)

        def should_retry_exception(exc: Exception, retry_on: Any) -> bool:
            return retry_on(exc) if callable(retry_on) else isinstance(exc, retry_on)
    retry_on = kwargs.pop("retry_on", None) or default_retry_on

    def not_refused(exc: BaseException) -> bool:
        return not isinstance(exc, Refused) and bool(should_retry_exception(exc, retry_on))

    return ModelRetryMiddleware(retry_on=not_refused, **kwargs)
