"""Governed Semantic Kernel (Python) on the embedded runtime (C3 R5b, FM1-FM32; plan 2026-11-02 Task T3).

    import openai
    from context_compiler.embedded import Runtime
    from context_compiler.embedded_semantic_kernel import govern_kernel
    from semantic_kernel import Kernel
    from semantic_kernel.connectors.ai.open_ai import OpenAIChatCompletion

    rt = Runtime.from_env()                                  # None in local mode: govern_kernel hands the kernel back
    kernel = Kernel()
    kernel.add_service(OpenAIChatCompletion(ai_model_id="gpt-4o", async_client=openai.AsyncOpenAI()))
    kernel.add_plugin(MyPlugin(), "tools")
    govern_kernel(rt, kernel, user_token=tok, project=None, conversation=None)
    result = await kernel.invoke_prompt("hello")             # or kernel.invoke(...), agents, the services directly

Tested with `semantic-kernel` 1.46.0 (`REQUIRES`, `fw.SUPPORTED["semantic-kernel"]`). What each piece does (it decides
nothing; verdicts come from the Rust core):

- Model calls (FM2, FM3): the provider client of every chat service is wrapped in place with `rt.wrap`
  (`require_acting` when a person is bound): `OpenAIChatCompletion.client` (`openai.AsyncOpenAI`) and
  `AnthropicChatCompletion.async_client` (`anthropic.AsyncAnthropic`). Every other service class is refused at attach
  (`unsupported_client`: Azure OpenAI, Bedrock, Google, Ollama, Mistral, Hugging Face, ONNX, embeddings, image and audio
  services, text-completion-only services, subclasses of the two supported classes, ...). The services' chat and text
  entry points (`get_chat_message_contents`, `get_streaming_chat_message_contents`, `get_text_contents`,
  `get_streaming_text_contents`) are wrapped on the instance so the call enters the run binding even when an agent or
  application code calls the service without a kernel invocation around it, and re-check that the services of the
  kernel are still this runtime's (a service added or a client swapped since refuses `model_ungoverned` /
  `unsupported_client` before any request).
- Tools (FM5-FM8): one function invocation filter (`FilterTypes.FUNCTION_INVOCATION`, added to the kernel once) asks the
  core whether a function may run now. `KernelFunction.invoke` runs that filter chain for every function, whether the
  model asked for it (the auto function invocation path ends in `function.invoke`) or the application invoked it, and
  SK runs the first-added filter outermost (measured, semantic-kernel 1.46.0), so a filter added after `govern_kernel`
  would run inside the check, after the verdict, and could change the function, arguments or result it covered. The
  check is therefore kept INNERMOST, the last filter before the function body: `govern_kernel` wraps the kernel's
  `construct_call_stack` (a public method every invocation goes through) so that, whenever and however developer
  filters are added (`add_filter`, or the list edited directly), the stack is built with this filter closest to the
  function. Every developer filter runs outside it and the verdict covers the function and arguments the body is about to
  run with. (Not a guarantee against code that mutates the arguments object from inside the function body itself.) Prompt functions (`metadata.is_prompt`) are model calls, not tools: they are not
  checked, they bind the run. A refused tool never executes (a tool whose verdict cannot be computed is refused too,
  FM8). The refusal is the function's error (FM7): `on_tool_refused="error"` (default) raises a `Refused` whose text is
  the refusal text (`AgentQila refused this tool call (no_grant).`); an auto-invoked call turns it into the tool
  result the model gets (`An error occurred while invoking the function ...`) and the loop continues, a direct
  `kernel.invoke` raises it. `"result"` returns the refusal text as the function's result instead.
- Tool keys (FM6): the name the model sees, `<plugin>-<function>` (`FunctionMetadata.fully_qualified_name`), except for
  the functions an `MCPPluginBase` plugin (stdio / SSE / streamable HTTP / websocket) creates from its server's tools
  and prompts: `mcp__<plugin name>__<remote tool or prompt name>`.
- Runs and identity (FM9-FM11): one top-level kernel invocation (`kernel.invoke`, `invoke_prompt`, `invoke_stream`, an
  agent turn, or a bare service / tool call) is one run, everything inside it (auto-invoked tools, nested invocations,
  every model call of the loop) shares the run id and the binding. A per-invocation binding is set with the
  `acting(user_token=..., project=..., conversation=..., thread=...)` context manager. SK has no thread id, so the
  conversation is `conversation`, else the digest of `thread`, else none.

- Execution lifecycle (phase 3, `exec` events, content-free): the outermost invocation is a `workflow` execution (label:
  the function's `plugin-name`, or `chat_completion` for a bare service call); a prompt function inside it is a `custom`
  step; each tool call is a `tool` attempt under whatever invoked it (denied by policy: one `denied`, never started;
  allowed and raised: `failed` with a class from the exception type, `timed_out` / `cancelled` by type; the
  `__cause__` chain is searched because SK wraps errors in `FunctionExecutionException`). The attempt is the current
  execution while the function runs, so a nested invocation or model call parents to it. The model calls are the
  governed provider calls (`model_call` events with the usage row's `request_id`). One filter sees every model-requested
  and application-invoked call exactly once, so there is nothing to deduplicate between hooks; when a developer's filter
  (always outside this one) re-enters the chain with the same context
  (a retry), each pass is `attempt` 1, 2, ... of one `op_id` with
  `retry_layer: tool`. Not captured: approvals (Python SK has no approval primitive; a developer filter that asks a
  person is invisible and is not guessed), SK agents as `agent` executions (no public agent hook), handoffs.
  The auto-function-invocation and prompt-rendering filters are deliberately not registered: they would be a second
  hook on the same call and add no lifecycle phase the function filter lacks.

Local mode (`rt is None`): the kernel comes back unchanged."""
from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import functools
import inspect
import threading
import uuid
import weakref
from typing import Any, Mapping, Optional

from context_compiler import embedded as emb
from context_compiler import embedded_exec as xe
from context_compiler import embedded_exec_observe as xo
from context_compiler import embedded_frameworks as fw
from context_compiler.embedded import Refused

FRAMEWORK = "semantic-kernel"  # the framework name in the conversation digest (FM10)
INTEGRATION = "semantic-kernel"  # the SUPPORTED / REQUIRES integration name

# The tested version (FM28): `scripts/fw_compat.py --bisect` has not been run for this integration yet, so `min` is the
# release it was built and tested against. Registered here (not in embedded_frameworks.py) so this module stands alone.
fw.SUPPORTED.setdefault(INTEGRATION, {"semantic-kernel": {"min": "1.46.0", "latest": "1.46.0"}})

_ALTERNATIVES = ("semantic_kernel.connectors.ai.open_ai.OpenAIChatCompletion or "
                 "semantic_kernel.connectors.ai.anthropic.AnthropicChatCompletion")
_ENTRY_POINTS = ("get_chat_message_contents", "get_streaming_chat_message_contents", "get_text_contents",
                 "get_streaming_text_contents")


def _filter_runs_on_invoke() -> bool:
    from semantic_kernel.functions.kernel_function import KernelFunction
    src = inspect.getsource(KernelFunction.invoke)
    return "FilterTypes.FUNCTION_INVOCATION" in src and "construct_call_stack" in src


def _auto_invocation_invokes() -> bool:
    from semantic_kernel import Kernel
    return "context.function.invoke(" in inspect.getsource(Kernel._inner_auto_function_invoke_handler)


def _filter_order() -> bool:
    from semantic_kernel import Kernel
    return ".insert(0," in inspect.getsource(Kernel.add_filter)  # list order: the newest filter is wrapped first (innermost)


def _metadata_is_prompt() -> bool:
    from semantic_kernel.functions import KernelFunctionMetadata
    return "is_prompt" in KernelFunctionMetadata.model_fields


def _filter_next_keyword() -> bool:
    from semantic_kernel import Kernel
    return "partial(filter, next=" in inspect.getsource(Kernel.construct_call_stack)


#: FM27 (step 0): what the integration relies on. The service classes themselves are asserted per class when a service
#: of that class is met (an installation need not have both provider connectors).
REQUIRES = [
    "semantic_kernel:Kernel", "semantic_kernel.filters:FilterTypes", "semantic_kernel.functions:FunctionResult",
    "semantic_kernel.functions:KernelFunction", "semantic_kernel.functions:KernelFunctionMetadata",
    "semantic_kernel.filters.functions.function_invocation_context:FunctionInvocationContext",
    "semantic_kernel.connectors.ai.chat_completion_client_base:ChatCompletionClientBase",
    "semantic_kernel.connectors.ai.chat_completion_client_base:ChatCompletionClientBase.get_chat_message_contents",
    "semantic_kernel.connectors.ai.chat_completion_client_base:ChatCompletionClientBase."
    "get_streaming_chat_message_contents",
    ("KernelFunction.invoke runs the function invocation filters", _filter_runs_on_invoke),
    ("the auto function invocation path invokes the function", _auto_invocation_invokes),
    ("Kernel.add_filter inserts at the front of the filter list", _filter_order),
    ("filters are called with next=", _filter_next_keyword),
    ("KernelFunctionMetadata.is_prompt", _metadata_is_prompt),
]


class _Active:
    """The run in flight in this task: the control record it belongs to and its resolved binding."""
    __slots__ = ("ctl", "binding", "scope")

    def __init__(self, ctl: "_Ctl", binding: fw.Binding, scope: Any = None):
        self.ctl, self.binding, self.scope = ctl, binding, scope  # scope: the run's `workflow` execution


_ACTIVE: "contextvars.ContextVar[Optional[_Active]]" = contextvars.ContextVar("cc_semantic_kernel_run", default=None)


#: The per-invocation binding `acting(...)` set in this task (a mapping of Binding fields), else None. It is a context
#: variable and not a `KernelArguments` entry because a prompt template renders (and encodes) every argument it is given.
_OVERRIDE: "contextvars.ContextVar[Optional[Mapping]]" = contextvars.ContextVar("cc_semantic_kernel_binding",
                                                                                 default=None)


def _context_binding(_: Any) -> Optional[Mapping]:
    return _OVERRIDE.get()


@contextlib.contextmanager
def acting(*, user_token: Optional[str] = None, project: Optional[str] = None, conversation: Optional[str] = None,
           thread: Optional[str] = None):
    """Per-invocation identity (FM11): kernel invocations started inside the block act for this person / project /
    conversation (or the digest of `thread`, FM10) instead of the ones `govern_kernel` was given.

        with acting(user_token=tok, thread=session_id):
            result = await kernel.invoke_prompt("hello")

    The values are validated now (`ValueError` / `TypeError`, as `fw.Binding`). Nothing is uploaded from them."""
    fw.Binding(user_token=user_token, project=project, conversation=conversation, thread=thread)
    over = {k: v for k, v in (("user_token", user_token), ("project", project), ("conversation", conversation),
                              ("thread", thread)) if v is not None}
    token = _OVERRIDE.set(over)
    try:
        yield
    finally:
        _OVERRIDE.reset(token)


# ---- services ----

def _family(svc: Any) -> Optional[str]:
    """"openai" / "anthropic" for exactly the two supported chat classes, else None (a subclass may route elsewhere)."""
    try:
        from semantic_kernel.connectors.ai.open_ai import OpenAIChatCompletion
        if type(svc) is OpenAIChatCompletion:
            return "openai"
    except ImportError:
        pass
    try:
        from semantic_kernel.connectors.ai.anthropic import AnthropicChatCompletion
        if type(svc) is AnthropicChatCompletion:
            return "anthropic"
    except ImportError:
        pass
    return None


def _client_of(svc: Any, family: str) -> Any:
    return getattr(svc, "client" if family == "openai" else "async_client", None)


def _check_family_structure(rt: Any, svc: Any, family: str) -> Any:
    """The provider client of a supported service, asserted to be the SDK's async client (FM27, per service)."""
    client = _client_of(svc, family)
    if family == "openai":
        import openai
        ok = type(client) is openai.AsyncOpenAI  # AsyncAzureOpenAI is a subclass and routes through Azure
        what = "OpenAIChatCompletion.client (openai.AsyncOpenAI)"
    else:
        import anthropic
        ok = type(client) is anthropic.AsyncAnthropic
        what = "AnthropicChatCompletion.async_client (anthropic.AsyncAnthropic)"
    if not ok:
        if client is not None and family == "openai" and isinstance(client, openai.AsyncOpenAI):
            raise fw.refuse(rt, "unsupported_client", 400, f"{type(client).__name__} is not governed by the embedded "
                            "runtime; use an openai.AsyncOpenAI client", integration=INTEGRATION)
        raise fw.refuse(rt, "unsupported_framework_version", 400, f"{what} is missing or of another type",
                        missing=what, integration=INTEGRATION)
    return client


def _check_service_class(rt: Any, sid: Any, svc: Any) -> str:
    fam = _family(svc)
    if fam is None:
        raise fw.refuse(rt, "unsupported_client", 400, f"service {sid!r} ({type(svc).__name__}) is not governed by the "
                        f"embedded runtime (it governs the OpenAI and Anthropic chat APIs only); use {_ALTERNATIVES}",
                        integration=INTEGRATION)
    return fam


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


# ---- the per-kernel control record ----

class _Ctl:
    """What one governed kernel needs: the runtime, the static binding, how a refusal is answered."""

    def __init__(self, rt: Any, kernel: Any, base: fw.Binding, on_tool_refused: str):
        self.rt, self.kernel, self.base, self.on_tool_refused = rt, kernel, base, on_tool_refused

    def check_services(self, kernel: Any) -> None:
        """Every service of `kernel` is still a supported class whose client this runtime governs (FM3)."""
        for sid, svc in list(kernel.services.items()):
            fam = _check_service_class(self.rt, sid, svc)
            client = _client_of(svc, fam)
            try:
                fw.ensure_governed(self.rt, client)
            except Refused as r:
                raise fw.as_sdk_error(r, fam, client) from None

    def latch_person(self, kernel: Any) -> None:
        for svc in kernel.services.values():
            fam = _family(svc)
            if fam is not None:
                _latch(_client_of(svc, fam))

    @contextlib.asynccontextmanager
    async def run(self, kernel: Any = None, label: Optional[str] = None):
        """The run of the current invocation: the one already in flight in this task, else a new one (FM9) with the
        binding (static, with `acting(...)` laid over it) entered (FM11) and a `workflow` execution (`label`)."""
        kernel = kernel if kernel is not None else self.kernel
        active = _ACTIVE.get()
        if active is not None and active.ctl is self:
            yield active
            return
        binding = self.base.resolve(True)
        self.check_services(kernel)
        if binding.user_token is not None:
            self.latch_person(kernel)
        async with binding.ascope(self.rt, FRAMEWORK, fw.new_run_id()):
            async with self.rt.exec_scope("workflow", xo.label_for(label)) as scope:
                token = _ACTIVE.set(_Active(self, binding, scope))
                try:
                    yield _ACTIVE.get()
                finally:
                    _ACTIVE.reset(token)


def refusal_of(exc: Optional[BaseException]) -> Optional[Refused]:
    """The runtime's refusal behind `exc` (SK wraps a failed model call of a prompt function in a
    `FunctionExecutionException` raised `from` the provider error, which is also the `Refused`), or None."""
    seen = 0
    while exc is not None and seen < 8:
        if isinstance(exc, Refused):
            return exc
        exc, seen = exc.__cause__, seen + 1
    return None


# ---- tools ----

def _mcp_origin(function: Any) -> Optional[tuple]:
    """(server name, remote tool or prompt name) for a function an `MCPPluginBase` plugin made, else None. SK builds
    those as `kernel_function(...)(partial(plugin.call_tool | plugin.get_prompt, remote_name))`."""
    method = getattr(function, "method", None)
    inner = getattr(method, "func", None)
    owner = getattr(inner, "__self__", None)
    if owner is None:
        return None
    try:
        from semantic_kernel.connectors.mcp import MCPPluginBase
    except ImportError:
        return None
    if not isinstance(owner, MCPPluginBase):
        return None
    args = getattr(method, "args", ())
    remote = args[0] if args and isinstance(args[0], str) else None
    server = owner.name if isinstance(getattr(owner, "name", None), str) and owner.name else function.plugin_name
    return server, remote


def tool_key(function: Any) -> str:
    """The key the core decides for a kernel function (FM6): `<plugin>-<function>`, or `mcp__<server>__<tool>` for an
    MCP plugin's function."""
    origin = _mcp_origin(function)
    if origin is not None and origin[0]:
        return fw.tool_key(origin[1] or function.name, origin[0])
    return function.fully_qualified_name


_ATTEMPTS: dict = {}  # id(FunctionInvocationContext) -> [op_id, passes]; dropped when the context is collected
_ATTEMPTS_LOCK = threading.Lock()


def _attempt_no(context: Any) -> tuple:
    """`(op_id, attempt)` for this pass of `context` through the filter: a context that re-enters the chain (an outer
    filter calling `next` again) is the same logical call, one more attempt."""
    key = id(context)
    with _ATTEMPTS_LOCK:
        got = _ATTEMPTS.get(key)
        if got is None:
            got = _ATTEMPTS[key] = ["sk_" + uuid.uuid4().hex, 0]
            try:
                weakref.finalize(context, _ATTEMPTS.pop, key, None)
            except TypeError:  # not weak-referenceable: no retry tracking, the entry must not outlive this pass
                _ATTEMPTS.pop(key, None)
                return got[0], 1
        got[1] += 1
        return got[0], got[1]


def _root_cause_class(exc: BaseException) -> str:
    """The class of the first exception in the `__cause__` / `__context__` chain that is not `other` (SK wraps a
    function's error in `FunctionExecutionException`). By type name only; no message is read."""
    seen, cur = 0, exc
    while cur is not None and seen < 8:
        ec = xe.error_class(cur)
        if ec != "other":
            return ec
        cur, seen = cur.__cause__ or cur.__context__, seen + 1
    return "other"


def _settle(att: Any, exc: Optional[BaseException]) -> None:
    """Report the outcome of an allowed attempt (`exc` None: it returned). Never raises."""
    if att is None:
        return
    try:
        if exc is None:
            att.succeeded()
            return
        phase, ec = xe.classify_exit(exc)
        if phase == "failed":
            ec = _root_cause_class(exc)
            phase = {"timeout": "timed_out", "cancelled": "cancelled"}.get(ec, "failed")
        if phase == "cancelled":
            att.cancelled()
        elif phase == "timed_out":
            att.timed_out()
        else:
            att.failed(ec or "other")
    except Exception:  # noqa: BLE001 - telemetry never changes the application
        pass


async def _acheck(rt: Any, key: str, require: bool, **kw: Any) -> Any:
    """`fw.acheck_tool` with the attempt arguments (`op_id`, `attempt`, `retry_layer`)."""
    if not fw.tool_hooks_enabled():
        return fw.ToolCheck(True, "switched_off")
    try:
        return fw._checked(await rt.tool_call_async(key, require_acting=require, **kw))
    except Refused as r:
        return fw.ToolCheck(False, r.code, fw.refusal_for(r), None, r)


def _make_filter(ctl: _Ctl) -> Any:
    from semantic_kernel.functions import FunctionResult

    async def context_compiler_function_filter(context: Any, next: Any) -> None:  # noqa: A002 - SK passes `next=`
        function = context.function
        outer = _ACTIVE.get()
        nested = outer is not None and outer.ctl is ctl  # a run is already in flight: this call is inside it
        async with ctl.run(context.kernel, function.fully_qualified_name):
            active = _ACTIVE.get()
            if function.metadata.is_prompt:  # a model call: bound above, its service call is governed
                try:
                    if nested and xo.label_for(function.fully_qualified_name):
                        # inside another execution (a tool, the outer workflow): a step of its own
                        async with ctl.rt.exec_scope("custom", function.fully_qualified_name):
                            await next(context)
                    else:
                        await next(context)
                except Exception as exc:
                    r = refusal_of(exc)
                    if r is not None and exc is not r:
                        raise r from None  # the provider error that is also the Refused, not SK's wrapper
                    raise
                return
            op_id, attempt = _attempt_no(context)
            check = await _acheck(ctl.rt, tool_key(function), active.binding.user_token is not None, op_id=op_id,
                                  attempt=attempt, retry_layer="tool" if attempt > 1 else None)
            if check.allowed:
                att = getattr(check.verdict, "attempt", None)
                token = None
                if att is not None:  # the attempt is the current execution while the function runs
                    token = emb._ACTING.set(dataclasses.replace(emb._ACTING.get(), exec=att.exec_id))
                try:
                    await next(context)
                except BaseException as exc:  # noqa: BLE001 - reported, then re-raised unchanged
                    _settle(att, exc)
                    raise
                finally:
                    if token is not None:
                        xo.reset(emb._ACTING, token)
                _settle(att, None)
                return
            if ctl.on_tool_refused == "result":
                context.result = FunctionResult(function=function.metadata, value=check.text)
                return
            r = check.error if check.error is not None else fw.refuse(
                ctl.rt, check.code, 403, f"tool call refused ({check.code})", integration=INTEGRATION)
            r.args = (check.text,)  # str(error) is the refusal text: the model's tool result carries the code only
            raise r

    context_compiler_function_filter._cc_ctl = ctl  # type: ignore[attr-defined]
    return context_compiler_function_filter


# ---- the service entry points ----

def _patch_service(ctl: _Ctl, svc: Any) -> None:
    """Wrap `svc`'s chat / text entry points on the instance: each call enters the run binding when none is in flight
    (an agent or application code calling the service) and re-checks the kernel's services."""
    if svc.__dict__.get("_cc_ctl") is not None:
        return
    for name in _ENTRY_POINTS:
        orig = getattr(svc, name, None)
        if orig is None:
            continue
        if "streaming" in name:
            object.__setattr__(svc, name, _stream_wrapper(ctl, orig))
        else:
            object.__setattr__(svc, name, _call_wrapper(ctl, orig))
    object.__setattr__(svc, "_cc_ctl", ctl)


def _call_wrapper(ctl: _Ctl, orig: Any) -> Any:
    @functools.wraps(orig)
    async def governed(*args: Any, **kwargs: Any) -> Any:
        async with ctl.run(kwargs.get("kernel") or ctl.kernel, "chat_completion") as active:
            history = kwargs.get("chat_history", args[0] if args else None)
            settings = kwargs.get("settings", args[1] if len(args) > 1 else None)
            before = _rounds(history)
            result = await orig(*args, **kwargs)
            _note_cap(active, settings, _rounds(history) - before, result)
            return result

    return governed


def _rounds(history: Any) -> int:
    """How many assistant messages in `history` asked for function calls (one per auto-invocation round)."""
    try:
        from semantic_kernel.contents import FunctionCallContent
        return sum(1 for m in history.messages if any(isinstance(i, FunctionCallContent) for i in m.items))
    except Exception:  # noqa: BLE001
        return 0


def _note_cap(active: Any, settings: Any, rounds: int, result: Any) -> None:
    """Semantic Kernel's auto-invocation loop runs `maximum_auto_invoke_attempts` rounds, then makes one last call without
    functions and returns quietly. A round only happens when the model asked for functions, so as many rounds as the cap
    means the loop did not finish by itself (a function that terminates the run returns its own results instead). The
    framework raises nothing: name the outcome on the run's workflow execution. Never raises."""
    try:
        from semantic_kernel.contents import FunctionResultContent
        behavior = getattr(settings, "function_choice_behavior", None)
        cap = getattr(behavior, "maximum_auto_invoke_attempts", None)
        if not (isinstance(cap, int) and cap >= 2 and getattr(behavior, "auto_invoke_kernel_functions", False)):
            return
        items = [i for m in (result or ()) for i in getattr(m, "items", ())]
        terminated = bool(items) and all(isinstance(i, FunctionResultContent) for i in items)
        if rounds >= cap and not terminated and active is not None and active.scope is not None:
            active.scope.outcome(xe.LoopCapReached("maximum_auto_invoke_attempts reached"))
    except Exception:  # noqa: BLE001 - telemetry never changes the application
        pass


def _stream_wrapper(ctl: _Ctl, orig: Any) -> Any:
    @functools.wraps(orig)
    async def governed(*args: Any, **kwargs: Any):
        async with ctl.run(kwargs.get("kernel") or ctl.kernel, "chat_completion"):
            async for item in orig(*args, **kwargs):
                yield item

    return governed


# ---- attach ----

def _find_ours(kernel: Any) -> Optional[Any]:
    for _, f in kernel.function_invocation_filters:
        if hasattr(f, "_cc_ctl"):
            return f
    return None


def _keep_innermost(kernel: Any) -> None:
    """Make the governance filter the innermost function filter whatever order developer filters are added in: SK
    builds the stack from `kernel.function_invocation_filters` (index 0 = innermost), so each stack build first moves
    ours to index 0. Wrapped on the instance via the public `construct_call_stack`."""
    from semantic_kernel.filters import FilterTypes
    orig = kernel.construct_call_stack

    def construct_call_stack(filter_type: Any, inner_function: Any) -> Any:
        try:
            if filter_type == FilterTypes.FUNCTION_INVOCATION:
                lst = kernel.function_invocation_filters
                for i, (_, f) in enumerate(lst):
                    if hasattr(f, "_cc_ctl"):
                        if i:
                            lst.insert(0, lst.pop(i))
                        break
        except Exception:  # noqa: BLE001 - ordering is best effort; never break an invocation
            pass
        return orig(filter_type=filter_type, inner_function=inner_function)

    object.__setattr__(kernel, "construct_call_stack", construct_call_stack)


def govern_kernel(rt: Any, kernel: Any, *, user_token: Optional[str] = None, project: Optional[str] = None,
                  conversation: Optional[str] = None, on_tool_refused: str = "error") -> Any:
    """Govern `kernel`: its chat services' provider clients and every function it invokes (see the module docstring).
    Answers `kernel`. Idempotent (a second call adds nothing, the first call's binding stands).

    `user_token` / `project` / `conversation`: who the kernel acts for, static (invocations inside `acting(...)` override
    them per run). `on_tool_refused`: `"error"` (a refused function raises `Refused`; an
    auto-invoked call hands the model the refusal text as its error result) or `"result"` (the refusal text is the
    function's result).

    Refused (`Refused`, 400, nothing changed): any service class but `OpenAIChatCompletion` / `AnthropicChatCompletion`
    (`unsupported_client`, naming the governed alternatives), a client of another runtime (`model_ungoverned`), an
    installed Semantic Kernel that lacks something assumed (`unsupported_framework_version`). `rt=None` (local mode):
    `kernel` unchanged."""
    if rt is None:
        return fw.local_passthrough(kernel, "govern_kernel")
    if on_tool_refused not in ("error", "result"):
        raise ValueError("on_tool_refused must be 'error' or 'result'")
    fw.check_requires(INTEGRATION, REQUIRES)
    from semantic_kernel import Kernel
    from semantic_kernel.filters import FilterTypes
    if not isinstance(kernel, Kernel):
        raise fw.refuse(rt, "unsupported_client", 400, f"{type(kernel).__name__} is not a Semantic Kernel Kernel",
                        integration=INTEGRATION)
    existing = _find_ours(kernel)
    if existing is not None:
        if existing._cc_ctl.rt is not rt:
            raise fw.refuse(rt, "unsupported_client", 400, "the kernel is already governed by another runtime",
                            integration=INTEGRATION)
        return kernel
    # validate everything first, change afterwards: a refused kernel is never half-governed
    services = []
    for sid, svc in list(kernel.services.items()):
        fam = _check_service_class(rt, sid, svc)
        client = _check_family_structure(rt, svc, fam)
        from context_compiler import embedded_clients
        owner = embedded_clients.governed_by(client)
        if owner is not None and owner is not rt:
            raise fw.refuse(rt, "model_ungoverned", 400, "the model client is governed by another runtime",
                            integration=INTEGRATION)
        services.append((svc, client))
    base = fw.Binding(user_token=user_token, project=project, conversation=conversation,
                      context_source=_context_binding)
    ctl = _Ctl(rt, kernel, base, on_tool_refused)
    require = base.user_token is not None
    for svc, client in services:
        _adopt(rt, client, require)
        _patch_service(ctl, svc)
    kernel.add_filter(FilterTypes.FUNCTION_INVOCATION, _make_filter(ctl))
    _keep_innermost(kernel)
    return kernel
