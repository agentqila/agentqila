"""Governed LlamaIndex tools on the embedded runtime (auto-instrumentation, gap closure: policy check, `denied`, a
failure returned as a value, a cancelled call). Spec: H1, T1, T2, T4 and "Meaning of automatic instrumentation" item 4.

    from llama_index.core.agent.workflow import FunctionAgent
    from context_compiler.embedded_llamaindex import govern_agent, govern_tools

    agent = FunctionAgent(tools=[search_tool, ...], llm=llm)
    govern_agent(rt, agent)                                   # the agent's tools are now governed (in place)
    # or: FunctionAgent(tools=govern_tools(rt, [search_tool, ...]), ...)

LlamaIndex's instrumentation (`CCExecSpanHandler`, `integrations/llamaindex.py`) only OBSERVES: a span handler cannot
refuse a call, and a tool that reports failure by RETURNING an error value looks like success to it. LlamaIndex has no
public hook that can run or refuse a tool call, so this is a small documented opt-in API: `govern_tools` returns
copies of the tools (or `govern_agent` replaces the tools of an agent / `AgentWorkflow` in place) whose `call` / `acall`
ask the Rust core first:

- not allowed (withheld, or no verdict at all): the tool never starts; one `denied` event; the model gets the tool
  output `AgentQila refused this tool call (<code>).` (an error `ToolOutput`) and the run continues;
- allowed: one `tool` attempt (`started`), then `succeeded` when the call returns, `failed` (error class from the
  exception TYPE; never the message) when it raises, `cancelled` / `timed_out` by type (a cancelled task awaiting the
  tool is `cancelled`, never success). The attempt is the current execution while the tool runs, so a model call or an
  agent started inside the tool belongs to it;
- the tool's RETURNED VALUE is never read, stored or uploaded. A failure that is returned as a value (a JSON error
  payload, `{"error": ..., "retryable": true}`) is therefore visible only when the application says what a failed result
  looks like: pass `tool_result_failed=predicate`. The predicate runs in-process on the raw output (`ToolOutput.raw_output`:
  what the tool function returned), answers an error class string (`timeout`, `connection`, `unavailable`, `other`, ...:
  `embedded_exec.ERROR_CLASSES`; True means `other`) or None/False for success, and its answer, never the value, is
  recorded. A predicate that raises counts as no answer (the attempt is `succeeded`). Without a predicate a returned
  error value is recorded as `succeeded`: that is the honest limit of an integration that does not read results.

Basis: the lifecycle of a call (denied / started / succeeded / raised / cancelled) comes from the call path itself and is
`observed`. A `failed` that comes only from the application's predicate is recorded with `basis: explicit` (the app's
declaration, not something the framework reported).

No double counting: `CCExecSpanHandler` skips the tool span of a governed tool (the governed attempt is the one record of
that call); an ungoverned tool is still recorded by the span handler as before.

Not covered (marked, never guessed): tools a `tool_retriever` supplies at run time, tools called outside `call`/`acall`
(a query engine used directly), and any retry the model or the app makes (a new call is a new attempt without `op_id`:
LlamaIndex gives the call path no call id). Nothing here reads a prompt, an argument or a result."""
from __future__ import annotations

import contextlib
import copy
import dataclasses
import functools
from typing import Any, Callable, Optional

from context_compiler import embedded as emb
from context_compiler import embedded_exec as xe
from context_compiler import embedded_frameworks as fw
from context_compiler.embedded import Refused

FRAMEWORK = "llamaindex"  # the framework name in the conversation digest (FM10)
INTEGRATION = "llamaindex"  # the SUPPORTED / REQUIRES integration name

#: attribute on a governed tool copy: the `_Governed` record (the span handler uses it to skip the duplicate span).
MARK = "_cc_governed"

REQUIRES = [
    "llama_index.core.tools:FunctionTool.call", "llama_index.core.tools:FunctionTool.acall",
    "llama_index.core.tools:ToolOutput", "llama_index.core.tools.types:BaseTool.metadata",
]


@dataclasses.dataclass(frozen=True)
class _Governed:
    rt: Any
    original: Any


def is_governed(tool: Any, rt: Any = None) -> bool:
    g = getattr(tool, MARK, None)
    return isinstance(g, _Governed) and (rt is None or g.rt is rt)


def _name(tool: Any) -> str:
    md = getattr(tool, "metadata", None)
    got = md.get_name() if hasattr(md, "get_name") else getattr(md, "name", None)
    return got if isinstance(got, str) and got else type(tool).__name__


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


def _refusal_output(name: str, text: str) -> Any:
    from llama_index.core.tools import ToolOutput
    return ToolOutput(content=text, tool_name=name, raw_input={}, raw_output=text, is_error=True)


def _answer(predicate: Callable[[Any], Any], out: Any) -> Optional[str]:
    """The predicate's error class for `out`, or None (success, or no usable answer)."""
    try:
        raw = getattr(out, "raw_output", None)
        got = predicate(out if raw is None else raw)
    except Exception:  # noqa: BLE001 - an app predicate that raises never changes the call
        return None
    if got is True:
        return "other"
    if isinstance(got, str) and got:
        return got if got in xe.ERROR_CLASSES else "other"
    return None


def _finish(attempt: Any, out: Any, predicate: Optional[Callable[[Any], Any]]) -> None:
    # The framework declares this failure without inspecting application content.
    if getattr(out, "is_error", False) is True:
        attempt.failed("other")
        return


    cls = _answer(predicate, out) if predicate is not None else None
    if cls is None:
        attempt.succeeded()
        return
    try:
        attempt._base["basis"] = "explicit"  # a failure only the application's predicate declared
    except Exception:  # noqa: BLE001
        pass
    attempt.failed(cls)


def _wrap_one(rt: Any, tool: Any, binding: Optional["fw.Binding"], predicate: Optional[Callable[[Any], Any]]) -> Any:
    from llama_index.core.tools import FunctionTool
    from llama_index.core.tools.types import BaseTool
    if is_governed(tool):
        tool = getattr(tool, MARK).original  # re-governing replaces the earlier governance, never stacks it
    elif callable(tool) and not isinstance(tool, BaseTool):
        tool = FunctionTool.from_defaults(tool)
    g = copy.copy(tool)
    name = _name(tool)
    key = fw.tool_key(name)
    label = name if xe.label_ok(name) else None
    require = bool(binding and binding.requires_person)
    cls = type(g)

    def _scope(rt_: Any):
        """The acting scope this call runs in: the ambient run, else a fresh one (an event needs its root run)."""
        run = emb._ACTING.get().run
        if binding is not None:
            return binding.scope(rt_, FRAMEWORK, run or fw.new_run_id())
        return contextlib.nullcontext() if run else rt_.acting_as(run=fw.new_run_id())

    def _ascope(rt_: Any):
        run = emb._ACTING.get().run
        if binding is not None:
            return binding.ascope(rt_, FRAMEWORK, run or fw.new_run_id())
        return contextlib.nullcontext() if run else rt_.acting_as(run=fw.new_run_id())

    async def acall(*args: Any, **kwargs: Any) -> Any:
        async with _aenter(_ascope(rt)):
            check = await _acheck(rt, key, require, label)
            if not check.allowed:
                return _refusal_output(name, check.text or fw.refusal_for("refused"))
            inner = cls.acall.__get__(g, cls)
            attempt = check.verdict.attempt if check.verdict is not None else None
            if attempt is None:
                return await inner(*args, **kwargs)
            with _as_current(attempt.exec_id):
                try:
                    out = await inner(*args, **kwargs)
                except BaseException as exc:  # noqa: BLE001 - reported, never swallowed
                    attempt.__exit__(type(exc), exc, None)
                    raise
            _finish(attempt, out, predicate)
            return out

    def call(*args: Any, **kwargs: Any) -> Any:
        with _scope(rt):
            check = _check(rt, key, require, label)
            if not check.allowed:
                return _refusal_output(name, check.text or fw.refusal_for("refused"))
            inner = cls.call.__get__(g, cls)
            attempt = check.verdict.attempt if check.verdict is not None else None
            if attempt is None:
                return inner(*args, **kwargs)
            with _as_current(attempt.exec_id):
                try:
                    out = inner(*args, **kwargs)
                except BaseException as exc:  # noqa: BLE001
                    attempt.__exit__(type(exc), exc, None)
                    raise
            _finish(attempt, out, predicate)
            return out

    functools.update_wrapper(acall, cls.acall)
    functools.update_wrapper(call, cls.call)
    g.call, g.acall = call, acall
    setattr(g, MARK, _Governed(rt, tool))
    return g


@contextlib.asynccontextmanager
async def _aenter(cm: Any):
    """Enter a sync or async context manager from async code."""
    if hasattr(cm, "__aenter__"):
        async with cm:
            yield
    else:
        with cm:
            yield


def _check(rt: Any, key: str, require: bool, label: Optional[str]) -> "fw.ToolCheck":
    if not fw.tool_hooks_enabled():
        return fw.ToolCheck(True, "switched_off")
    try:
        v = rt.tool_call(key, require_acting=require, label=label)
    except Refused as r:
        return fw.ToolCheck(False, r.code, fw.refusal_for(r), None, r)
    return fw.ToolCheck(True, v.code, None, v) if v.allowed else fw.ToolCheck(False, v.code, fw.refusal_for(v), v)


async def _acheck(rt: Any, key: str, require: bool, label: Optional[str]) -> "fw.ToolCheck":
    if not fw.tool_hooks_enabled():
        return fw.ToolCheck(True, "switched_off")
    try:
        v = await rt.tool_call_async(key, require_acting=require, label=label)
    except Refused as r:
        return fw.ToolCheck(False, r.code, fw.refusal_for(r), None, r)
    return fw.ToolCheck(True, v.code, None, v) if v.allowed else fw.ToolCheck(False, v.code, fw.refusal_for(v), v)


def govern_tools(rt: Any, tools: Any, *, tool_result_failed: Optional[Callable[[Any], Any]] = None,
                 user_token: Optional[str] = None, project: Optional[str] = None,
                 conversation: Optional[str] = None, thread: Optional[str] = None) -> list:
    """Governed copies of `tools` (LlamaIndex tools or plain callables, which become `FunctionTool`s), in order. See the
    module doc. `tool_result_failed(raw_output) -> error class | None`: the application's own definition of a failed
    result (run in-process, never stored). `user_token` / `project` / `conversation` / `thread` bind who the calls act
    for when the application has not already bound them (`rt.acting_as`); a bound person makes a call without one
    refused (`acting_required`). `rt=None` (local mode): `tools` as a list, unchanged."""
    if tool_result_failed is not None and not callable(tool_result_failed):
        raise TypeError("tool_result_failed must be callable")
    items = list(tools)
    if rt is None:
        return fw.local_passthrough(items, "govern_tools")
    fw.check_requires(INTEGRATION, REQUIRES)
    binding = None
    if any(v is not None for v in (user_token, project, conversation, thread)):
        binding = fw.Binding(user_token=user_token, project=project, conversation=conversation, thread=thread)
    return [_wrap_one(rt, t, binding, tool_result_failed) for t in items]


def govern_agent(rt: Any, agent: Any, **options: Any) -> Any:
    """Govern the tools of `agent` in place (a `FunctionAgent` / `ReActAgent`, or an `AgentWorkflow` and each of its
    agents) with `govern_tools(rt, tools, **options)` and answer `agent`. `rt=None` (local mode): `agent` unchanged."""
    if rt is None:
        return fw.local_passthrough(agent, "govern_agent")
    fw.check_requires(INTEGRATION, REQUIRES)
    members = list((getattr(agent, "agents", None) or {}).values()) if isinstance(
        getattr(agent, "agents", None), dict) else []
    for target in (agent, *members):
        tools = getattr(target, "tools", None)
        if tools:
            target.tools = govern_tools(rt, tools, **options)
    return agent
