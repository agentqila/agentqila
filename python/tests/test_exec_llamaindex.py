"""LlamaIndex exec span handler (context_compiler.integrations.llamaindex.CCExecSpanHandler), phase 3 group C.

Two layers. The first half drives the handler's own logic with a FAKE span source (fake classes carrying the real
classes' module and name, the public `BaseSpanHandler` hook signatures). The second half ("REAL SDK") runs real
llama-index-core 0.14.25 FunctionAgent / AgentWorkflow / Workflow / query-engine runs with a scripted LLM and the real
`BaseSpanHandler` subclass on the real root dispatcher; it is skipped when llama-index-core is not installed."""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from context_compiler.embedded import _ACTING  # noqa: E402
from context_compiler.integrations import llamaindex as li  # noqa: E402
from fw_harness import SCENARIOS, World  # noqa: E402


def _fake(module: str, name: str, base=object, **attrs):
    return type(name, (base,), {"__module__": module, **attrs})


BaseTool = _fake("llama_index.core.tools.types", "BaseTool")
BaseAgent = _fake("llama_index.core.base.agent.types", "BaseAgent")
LLM = _fake("llama_index.core.llms.llm", "LLM")


class _Meta:
    def __init__(self, name):
        self.name = name


class SearchTool(BaseTool):  # a user's subclass: matched by the real base class, not by its own name
    metadata = _Meta("search_docs")


class MyAgent(BaseAgent):
    pass


class _Out:
    def __init__(self, is_error):
        self.is_error = is_error


def execs(w, **kw):
    return [r for r in w.records("exec") if all(r.get(k) == v for k, v in kw.items())]


def started(w, type=None):
    return [r for r in execs(w, phase="started") if type is None or r["type"] == type]


def end_of(w, exec_id):
    ends = [r for r in execs(w, exec_id=exec_id) if r["phase"] != "started"]
    return ends[-1] if ends else None


@pytest.fixture
def world():
    with World(SCENARIOS["plain"]) as w:
        yield w


def test_agent_llm_tool_spans_keep_the_frameworks_parentage_and_pass_through_the_llm(world):
    h = li.CCExecSpanHandler(world.rt, user_token=world.person)
    agent, llm, tool = MyAgent(), LLM(), SearchTool()
    h.new_span("MyAgent.chat-1", {}, agent, None)
    h.new_span("LLM.chat-2", {}, llm, "MyAgent.chat-1")               # passed through, not recorded
    h.new_span("SearchTool.call-3", {"q": "install guide"}, tool, "LLM.chat-2")
    assert _ACTING.get().exec == started(world, "tool")[0]["exec_id"]  # inside the span: a model call parents to it
    h.prepare_to_exit_span("SearchTool.call-3", {}, tool, _Out(False))
    h.prepare_to_exit_span("LLM.chat-2", {}, llm, "text")
    h.prepare_to_exit_span("MyAgent.chat-1", {}, agent, "answer")
    (ag,) = started(world, "agent")
    (tl,) = started(world, "tool")
    assert ag["label"] == "MyAgent" and "parent_exec_id" not in ag
    assert tl["label"] == "search_docs" and tl["parent_exec_id"] == ag["exec_id"]  # across the untracked LLM span
    assert [end_of(world, x["exec_id"])["phase"] for x in (tl, ag)] == ["succeeded", "succeeded"]
    assert len({r["run_id"] for r in world.records("exec")}) == 1
    assert _ACTING.get().exec is None  # the contextvar is restored
    assert "install guide" not in json.dumps(world.records("exec"))


def test_a_raising_tool_and_an_error_output_are_failed_by_type_never_by_message(world):
    h = li.CCExecSpanHandler(world.rt)
    tool = SearchTool()
    h.new_span("T.call-1", {}, tool, None)
    h.prepare_to_drop_span("T.call-1", {}, tool, TimeoutError("secret upstream text"))
    h.new_span("T.call-2", {}, tool, None)
    h.prepare_to_exit_span("T.call-2", {}, tool, _Out(True))
    h.new_span("T.call-3", {}, tool, None)
    h.prepare_to_drop_span("T.call-3", {}, tool, ValueError("bad args"))
    ends = [end_of(world, x["exec_id"]) for x in started(world, "tool")]
    assert [(e["phase"], e["error_class"]) for e in ends] == [("timed_out", "timeout"), ("failed", "other"),
                                                              ("failed", "validation")]
    assert "secret" not in json.dumps(world.records("exec"))


def test_two_concurrent_roots_never_share_a_run_or_a_parent(world):
    h = li.CCExecSpanHandler(world.rt)
    seen = {}

    def one(n):
        agent, tool = MyAgent(), SearchTool()
        h.new_span(f"A.chat-{n}", {}, agent, None)
        h.new_span(f"T.call-{n}", {}, tool, f"A.chat-{n}")
        seen[n] = _ACTING.get().exec
        h.prepare_to_exit_span(f"T.call-{n}", {}, tool, None)
        h.prepare_to_exit_span(f"A.chat-{n}", {}, agent, None)

    ts = [threading.Thread(target=one, args=(i,)) for i in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    ags, tls = started(world, "agent"), started(world, "tool")
    assert len(ags) == 6 and len({a["run_id"] for a in ags}) == 6
    by_exec = {a["exec_id"]: a["run_id"] for a in ags}
    assert all(by_exec[t["parent_exec_id"]] == t["run_id"] for t in tls)
    assert set(seen.values()) == {t["exec_id"] for t in tls}


def test_a_span_reported_twice_counts_once_and_an_unknown_exit_is_ignored(world):
    h = li.CCExecSpanHandler(world.rt)
    tool = SearchTool()
    h.new_span("T.call-1", {}, tool, None)
    h.new_span("T.call-1", {}, tool, None)
    h.prepare_to_exit_span("T.call-1", {}, tool, None)
    h.prepare_to_exit_span("T.call-1", {}, tool, None)
    h.prepare_to_exit_span("never-opened", {}, tool, None)
    assert len(started(world, "tool")) == 1 and len(execs(world, phase="succeeded")) == 1


def test_a_cancelled_call_is_cancelled_not_success(world):
    import asyncio
    h = li.CCExecSpanHandler(world.rt)
    tool = SearchTool()
    h.new_span("T.acall-1", {}, tool, None)
    h.prepare_to_drop_span("T.acall-1", {}, tool, asyncio.CancelledError())
    assert end_of(world, started(world, "tool")[0]["exec_id"])["phase"] == "cancelled"


def test_the_sdk_adapter_is_unavailable_without_llamaindex():
    pytest.importorskip("llama_index.core", reason="llama-index-core is not installed")
    cls = li.span_handler_class()
    assert cls.class_name() == "CCExecSpanHandler"


# ---------------------------------------------------------------------------------------------------------------------
# REAL SDK: llama-index-core 0.14.25 (+ llama-index-workflows 2.26.1, llama-index-instrumentation 0.6.0) in .bench-venv.
# A scripted function-calling LLM (no network, no paid call) drives real FunctionAgent / AgentWorkflow / Workflow /
# query-engine runs; the handler is attached to the real root dispatcher as the real BaseSpanHandler subclass.
# ---------------------------------------------------------------------------------------------------------------------
real = pytest.importorskip("llama_index.core", reason="llama-index-core is not installed")

import asyncio  # noqa: E402

from llama_index.core.agent.workflow import AgentWorkflow, FunctionAgent  # noqa: E402
from llama_index.core.base.llms.types import ChatMessage, ChatResponse, LLMMetadata  # noqa: E402
from llama_index.core.instrumentation import get_dispatcher  # noqa: E402
from llama_index.core.llms import MockLLM  # noqa: E402
from llama_index.core.llms.function_calling import FunctionCallingLLM  # noqa: E402
from llama_index.core.query_engine import RetrieverQueryEngine  # noqa: E402
from llama_index.core.response_synthesizers import get_response_synthesizer  # noqa: E402
from llama_index.core.retrievers import BaseRetriever  # noqa: E402
from llama_index.core.schema import NodeWithScore, TextNode  # noqa: E402
from llama_index.core.tools import FunctionTool, ToolSelection  # noqa: E402
from llama_index.core.workflow import StartEvent, StopEvent, Workflow, step  # noqa: E402


class Scripted(FunctionCallingLLM):
    """A scripted chat model: each call pops the next step, ('tool', name, kwargs) or ('text', answer)."""
    steps: list = []
    pos: int = 0

    @property
    def metadata(self):
        return LLMMetadata(is_chat_model=True, is_function_calling_model=True)

    def _mk(self):
        s = self.steps[self.pos]
        self.pos += 1
        if s[0] == "tool":
            return ChatResponse(message=ChatMessage(role="assistant", content="",
                                                    additional_kwargs={"tool_calls": [{"name": s[1], "args": s[2]}]}))
        return ChatResponse(message=ChatMessage(role="assistant", content=s[1]))

    def chat(self, messages, **kw):
        return self._mk()

    async def achat(self, messages, **kw):
        return self._mk()

    async def astream_chat_with_tools(self, tools, user_msg=None, chat_history=None, **kw):
        r = self._mk()

        async def gen():
            yield r
        return gen()

    def complete(self, *a, **k):
        raise NotImplementedError

    def stream_complete(self, *a, **k):
        raise NotImplementedError

    async def acomplete(self, *a, **k):
        raise NotImplementedError

    async def astream_complete(self, *a, **k):
        raise NotImplementedError

    def stream_chat(self, *a, **k):
        raise NotImplementedError

    async def astream_chat(self, *a, **k):
        raise NotImplementedError

    def get_tool_calls_from_response(self, response, error_on_no_tool_call=True, **kw):
        return [ToolSelection(tool_id=f"c{i}", tool_name=t["name"], tool_kwargs=t["args"])
                for i, t in enumerate(response.message.additional_kwargs.get("tool_calls", []))]

    def _prepare_chat_with_tools(self, tools, user_msg=None, chat_history=None, **kw):
        return {"messages": chat_history or []}


def add(a: int, b: int) -> int:
    "add two numbers"
    return a + b


def boom(a: int) -> int:
    "always fails"
    raise ValueError("secret upstream text")


async def slow(a: int) -> int:
    "sleeps"
    await asyncio.sleep(30)
    return a


class _Retr(BaseRetriever):
    def _retrieve(self, q):
        return [NodeWithScore(node=TextNode(text="hello"), score=1)]


@pytest.fixture
def attached(world):
    """The real handler class on the real root dispatcher; removed afterwards."""
    core = li.CCExecSpanHandler(world.rt, user_token=world.person)
    handler = li.span_handler_class()(core)
    disp = get_dispatcher()
    disp.add_span_handler(handler)
    try:
        yield world
    finally:
        disp.span_handlers.remove(handler)


def _go(wf, *args):
    async def main():
        return await wf.run(*args)  # the workflow handler must be created inside a running loop
    return asyncio.run(main())


def _agent(name, steps, tool_fn=add):
    return FunctionAgent(name=name, description=name, tools=[FunctionTool.from_defaults(tool_fn)] if tool_fn else [],
                         llm=Scripted(steps=steps), system_prompt="x")


def test_real_function_agent_with_a_tool_records_agent_then_tool_and_restores_the_scope(attached):
    ag = _agent("calc", [("tool", "add", {"a": 1, "b": 2}), ("text", "done")])
    assert str(_go(ag, "hi")) == "done"
    (a,) = started(attached, "agent")
    (t,) = started(attached, "tool")
    assert a["label"] == "FunctionAgent" and "parent_exec_id" not in a
    assert t["label"] == "add" and t["parent_exec_id"] == a["exec_id"] and t["run_id"] == a["run_id"]
    assert [end_of(attached, x["exec_id"])["phase"] for x in (t, a)] == ["succeeded", "succeeded"]
    # the internal workflow steps (init_run, run_agent_step, call_tool ...) arrive with instance=None: not recorded
    assert len(started(attached)) == 2


def test_real_tool_failure_is_failed_by_exception_class_and_the_agent_still_succeeds(attached):
    ag = _agent("calc", [("tool", "boom", {"a": 1}), ("text", "recovered")], tool_fn=boom)
    _go(ag, "hi")
    (t,) = started(attached, "tool")
    (a,) = started(attached, "agent")
    end = end_of(attached, t["exec_id"])
    assert (end["phase"], end["error_class"]) == ("failed", "validation")  # ValueError, by type
    assert end_of(attached, a["exec_id"])["phase"] == "succeeded"  # LlamaIndex turns the error into a tool message
    assert "secret" not in json.dumps(attached.records("exec"))


def test_real_cancellation_of_a_running_tool_is_cancelled(attached):
    async def go():
        ag = _agent("calc", [("tool", "slow", {"a": 1}), ("text", "x")], tool_fn=slow)
        handler = ag.run("hi")
        task = asyncio.ensure_future(handler)
        await asyncio.sleep(0.5)
        task.cancel()
        try:
            await task
        except BaseException:  # noqa: BLE001 - CancelledError or the framework's wrapper
            pass
        await asyncio.sleep(0.2)
    asyncio.run(go())
    (t,) = started(attached, "tool")
    end = end_of(attached, t["exec_id"])
    assert end is not None and end["phase"] == "cancelled"


def test_real_plain_workflow_and_query_engine_are_workflow_execs_and_llm_spans_pass_through(attached):
    class Flow(Workflow):
        @step
        async def go(self, ev: StartEvent) -> StopEvent:
            return StopEvent(result="ok")
    assert _go(Flow()) == "ok"
    qe = RetrieverQueryEngine(_Retr(), response_synthesizer=get_response_synthesizer(llm=MockLLM()))
    qe.query("q")
    wfs = started(attached, "workflow")
    assert [w["label"] for w in wfs] == ["Flow", "RetrieverQueryEngine"]  # query()+_query() are ONE exec, not two
    assert all("parent_exec_id" not in w for w in wfs) and len({w["run_id"] for w in wfs}) == 2
    assert all(end_of(attached, w["exec_id"])["phase"] == "succeeded" for w in wfs)
    assert len(started(attached)) == 2  # MockLLM.chat/complete/predict, retriever, synthesizer spans: pass-through


def test_real_agent_workflow_handoff_is_a_tool_call_not_a_handoff_exec(attached):
    a = _agent("a", [("tool", "handoff", {"to_agent": "b", "reason": "r"}), ("text", "never")], tool_fn=None)
    b = _agent("b", [("text", "from b")], tool_fn=None)
    wf = AgentWorkflow(agents=[a, b], root_agent="a")
    out = _go(wf, "hi")
    assert "from b" in str(out)
    kinds = sorted((r["type"], r["label"]) for r in started(attached))
    print("AGENTWORKFLOW", kinds)
    assert ("workflow", "AgentWorkflow") in kinds
    assert not [r for r in started(attached) if r["type"] in ("team", "handoff")]  # nothing is invented



# ---------------------------------------------------------------------------------------------------------------------
# GOVERNED TOOLS (embedded_llamaindex.govern_tools / govern_agent), real SDK: policy check, denied, failed, a failure
# returned as a value (app predicate), cancel, no double count with the span handler, ingest accounting.
# `search_docs` is granted and `delete_repo` withheld in the harness world.
# ---------------------------------------------------------------------------------------------------------------------
from context_compiler import embedded_llamaindex as gl  # noqa: E402

RAN: list = []


def search_docs(q: str) -> str:
    "search"
    return json.dumps({"evidence": "ok"})


def down(q: str) -> str:
    "returns a failure as a value"
    return json.dumps({"error": "upstream unavailable secret", "retryable": True})


def delete_repo(q: str) -> str:
    "withheld by policy"
    RAN.append("delete_repo")
    return "deleted"


async def search_docs_boom(q: str) -> str:
    "raises"
    raise ConnectionError("secret upstream text")


async def search_docs_slow(q: str) -> str:
    "sleeps"
    await asyncio.sleep(30)
    return "x"


@pytest.fixture
def gov(world):
    RAN.clear()
    yield world


def _gov_tools(w):
    return [r for r in w.records("exec") if r["type"] == "tool"]


def _shape(recs):
    return [(t["phase"], t.get("error_class")) for t in recs]


def _run_named(w, fn, steps, name="search_docs", **opts):
    ag = FunctionAgent(name="a", description="a", tools=[FunctionTool.from_defaults(fn, name=name)],
                       llm=Scripted(steps=steps), system_prompt="x")
    gl.govern_agent(w.rt, ag, **opts)
    with w.rt.acting_as(user_token=w.person):
        return _go(ag, "hi")


def test_governed_allowed_tool_is_one_started_succeeded_attempt(gov):
    out = _run_named(gov, search_docs, [("tool", "search_docs", {"q": "x"}), ("text", "done")])
    assert str(out) == "done"
    tools = _gov_tools(gov)
    assert _shape(tools) == [("started", None), ("succeeded", None)] and len({t["exec_id"] for t in tools}) == 1
    assert tools[0]["tool"] == "search_docs" and "basis" not in tools[1]


def test_governed_denied_never_starts_and_the_model_gets_the_refusal_text(gov):
    _run_named(gov, delete_repo, [("tool", "delete_repo", {"q": "x"}), ("text", "ok")], name="delete_repo")
    assert RAN == []  # the tool body never ran
    tools = _gov_tools(gov)
    assert _shape(tools) == [("denied", None)] and tools[0].get("policy_request_id")
    g = gl.govern_tools(gov.rt, [FunctionTool.from_defaults(delete_repo)])[0]
    with gov.rt.acting_as(user_token=gov.person):
        out = asyncio.run(g.acall(q="x"))
    assert str(out) == "AgentQila refused this tool call (no_grant)." and out.is_error and RAN == []


def test_governed_raising_tool_is_failed_by_class_and_the_message_is_never_recorded(gov):
    _run_named(gov, search_docs_boom, [("tool", "search_docs", {"q": "x"}), ("text", "ok")])
    assert _shape(_gov_tools(gov)) == [("started", None), ("failed", "connection")]
    assert "secret" not in json.dumps(gov.records("exec"))


def test_a_failure_returned_as_a_value_is_succeeded_without_a_predicate_and_failed_explicit_with_one(gov):
    _run_named(gov, down, [("tool", "search_docs", {"q": "x"}), ("text", "ok")])
    assert _shape(_gov_tools(gov)) == [("started", None), ("succeeded", None)]  # the value is never read
    seen = []

    def failed(raw):
        seen.append(raw)
        return "unavailable" if json.loads(raw).get("error") else None
    before = len(_gov_tools(gov))
    _run_named(gov, down, [("tool", "search_docs", {"q": "x"}), ("text", "ok")], tool_result_failed=failed)
    new = _gov_tools(gov)[before:]
    assert _shape(new) == [("started", None), ("failed", "unavailable")]
    assert new[1]["basis"] == "explicit" and "basis" not in new[0]
    assert seen and isinstance(seen[0], str)  # the raw output the tool function returned
    assert "secret" not in json.dumps(gov.records("exec"))  # the error text is never stored


def test_a_predicate_that_raises_leaves_the_attempt_succeeded(gov):
    def bad(raw):
        raise RuntimeError("boom")
    _run_named(gov, search_docs, [("tool", "search_docs", {"q": "x"}), ("text", "ok")], tool_result_failed=bad)
    assert _shape(_gov_tools(gov)) == [("started", None), ("succeeded", None)]


def test_governed_cancel_is_cancelled(gov):
    async def go():
        ag = FunctionAgent(name="a", description="a",
                           tools=[FunctionTool.from_defaults(search_docs_slow, name="search_docs")],
                           llm=Scripted(steps=[("tool", "search_docs", {"q": "x"}), ("text", "x")]), system_prompt="x")
        gl.govern_agent(gov.rt, ag)
        with gov.rt.acting_as(user_token=gov.person):
            task = asyncio.ensure_future(ag.run("hi"))
            await asyncio.sleep(0.5)
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001
                pass
            await asyncio.sleep(0.2)
    asyncio.run(go())
    assert _shape(_gov_tools(gov)) == [("started", None), ("cancelled", "cancelled")]


def test_with_the_span_handler_attached_a_governed_call_counts_once_and_an_ungoverned_one_still_counts(attached):
    w = attached
    ag = FunctionAgent(name="a", description="a", tools=[FunctionTool.from_defaults(search_docs, name="search_docs")],
                       llm=Scripted(steps=[("tool", "search_docs", {"q": "x"}), ("text", "ok")]), system_prompt="x")
    gl.govern_agent(w.rt, ag)
    _go(ag, "hi")
    tools = _gov_tools(w)
    (a,) = started(w, "agent")
    assert _shape(tools) == [("started", None), ("succeeded", None)]
    assert tools[0]["parent_exec_id"] == a["exec_id"] and tools[0]["run_id"] == a["run_id"]
    _go(_agent("b", [("tool", "add", {"a": 1, "b": 2}), ("text", "ok")]), "hi")  # ungoverned: the span handler records
    assert len([r for r in _gov_tools(w) if r["phase"] == "started"]) == 2


def test_governing_twice_replaces_never_stacks_and_local_mode_is_a_passthrough(gov):
    t = FunctionTool.from_defaults(search_docs)
    g2 = gl.govern_tools(gov.rt, gl.govern_tools(gov.rt, [t]))[0]
    assert gl.is_governed(g2, gov.rt) and not gl.is_governed(t)
    with gov.rt.acting_as(user_token=gov.person):
        asyncio.run(g2.acall(q="x"))  # outside any run: a fresh run is minted for the call
    assert len([r for r in gov.records("exec") if r["phase"] == "started"]) == 1
    assert gl.govern_tools(None, [t]) == [t] and gl.govern_agent(None, "agent") == "agent"


def test_sync_call_path_is_governed_too(gov):
    g = gl.govern_tools(gov.rt, [FunctionTool.from_defaults(down, name="search_docs")],
                        tool_result_failed=lambda raw: "unavailable")[0]
    with gov.rt.acting_as(user_token=gov.person):
        g.call(q="x")
    assert _shape(_gov_tools(gov)) == [("started", None), ("failed", "unavailable")]


def test_governed_records_are_uploaded_without_drops_and_carry_no_content(gov):
    _run_named(gov, down, [("tool", "search_docs", {"q": "x"}), ("text", "ok")], tool_result_failed=lambda r: "unavailable")
    gov.flush()
    assert gov.rt.status().get("records_dropped", 0) == 0
    sent = gov.sent_bytes()
    assert b"upstream unavailable secret" not in sent and b'"explicit"' in sent
