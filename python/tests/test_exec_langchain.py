"""Execution lifecycle events of LangGraph / LangChain (context_compiler.embedded_langchain), REAL framework packages over the
fake-provider harness: auto-instrumentation phase 3, group A (spec H1-H5, T1-T4, A1-A3).

What is asserted is the exec events the runtime queued (and, after a flush, that the real Rust ingest accepted them):
graph / subgraph / node structure with the framework's own parentage, tool attempts (denied never starts; allowed but
throwing is failed, also when ToolNode turns the exception into an error message), tool and model retry layers with
op_id / attempt (one physical call seen by two hooks counts once), interrupt / resume as approval events (observed
only, replay-safe, never verified), concurrent siblings, and context propagation into executor threads and tasks."""
from __future__ import annotations

import asyncio
import contextvars
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

pytest.importorskip("anthropic")
pytest.importorskip("openai")
pytest.importorskip("langchain")
pytest.importorskip("langgraph")
pytest.importorskip("langchain_anthropic")
pytest.importorskip("langchain_openai")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from context_compiler import embedded  # noqa: E402
from context_compiler import embedded_langchain as el  # noqa: E402
from context_compiler.embedded_langchain import GovernedMiddleware, governed_tool_node  # noqa: E402
from fw_harness import SCENARIOS, World  # noqa: E402
from langchain.agents import create_agent  # noqa: E402
from langchain.agents.middleware import AgentMiddleware, HumanInTheLoopMiddleware, ModelRetryMiddleware  # noqa: E402
from langchain_core.messages import AIMessage, ToolMessage  # noqa: E402
from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402
from langgraph.graph import START, MessagesState, StateGraph  # noqa: E402
from langgraph.types import Command, interrupt  # noqa: E402
from test_fw_langchain import chat_model, lc_tool, lc_tools, run_agent  # noqa: E402

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

ALLOWED_KEYS = {"kind", "v", "event_id", "run_id", "ts", "exec_id", "type", "phase", "parent_exec_id", "links", "label",
                "op_id", "attempt", "retry_layer", "retry_reason", "backoff_ms", "error_class", "duration_ms",
                "request_id", "policy_request_id", "tool", "basis"}


# ---- reading the queue ----

def execs(w: World) -> list:
    return [r for _, r in w.seen if r.get("kind") == "exec"]


def phases(w: World, exec_id: str) -> list:
    return [e["phase"] for e in execs(w) if e["exec_id"] == exec_id]


def first(w: World, type: str, phase: str = "started", **kw) -> dict:
    got = of(w, type, phase, **kw)
    assert got, f"no {type} {kw} in {[(e['type'], e.get('label'), e['phase']) for e in execs(w)]}"
    return got[0]


def of(w: World, type: str, phase: str = "started", **kw) -> list:
    return [e for e in execs(w) if e["type"] == type and e["phase"] == phase and all(e.get(k) == v for k, v in kw.items())]


def parent_of(w: World, e: dict) -> dict:
    pid = e["parent_exec_id"]
    return next(x for x in execs(w) if x["exec_id"] == pid and x["phase"] == "started")


def accepted(w: World) -> None:
    """Every queued event passes the real Rust ingest (the fake control plane runs it) and carries no content field."""
    w.flush()
    assert w.rt._counts["records_refused"] == 0 and w.rt._errors == {}
    assert w.rt._counts["records_dropped"] == 0
    for e in execs(w):
        assert set(e) <= ALLOWED_KEYS, set(e) - ALLOWED_KEYS
        assert "decision_verified" not in e


def play(w: World, name: str, family: str = "openai", mode: str = "invoke", **kw):
    sc = SCENARIOS[name]
    err, agent, config = run_agent(w, sc, family, mode, **kw)
    return sc, err, agent, config


# ---- agent graphs (create_agent + GovernedMiddleware) ----

@pytest.mark.parametrize("mode", ["invoke", "ainvoke"])
@pytest.mark.parametrize("family", ["anthropic", "openai"])
def test_agent_run_is_a_workflow_of_nodes_with_the_tool_attempt_under_its_node(family, mode):
    with World(SCENARIOS["tool_allowed"]) as w:
        sc, err, agent, config = play(w, "tool_allowed", family, mode)
        assert err is None and w.executed == ["search_docs"]
        run = agent.get_state(config).values["cc_run_id"]
        root = first(w, "workflow")
        assert "parent_exec_id" not in root and root["run_id"] == run
        assert phases(w, root["exec_id"]) == ["started", "succeeded"]
        nodes = of(w, "agent")
        assert {n["label"] for n in nodes} >= {"model", "tools"}
        assert not [n for n in nodes if n["label"].startswith("GovernedMiddleware")]  # bookkeeping nodes are no execs
        assert all(parent_of(w, n)["exec_id"] == root["exec_id"] for n in nodes)
        tool = first(w, "tool", tool="search_docs")
        assert parent_of(w, tool)["label"] == "tools" and phases(w, tool["exec_id"]) == ["started", "succeeded"]
        assert tool["op_id"].startswith("op_") and tool["attempt"] == 1 and "retry_layer" not in tool
        # the attempt names the policy decision of the same call
        assert tool["policy_request_id"] in {r["request_id"] for r in w.records("tool_decision")}
        calls = of(w, "model_call", "succeeded")
        assert len(calls) == len(w.provider.requests) == 2
        assert all(parent_of(w, c)["label"] == "model" for c in calls)
        assert {e["run_id"] for e in execs(w)} == {run}  # one run for the whole tree
        accepted(w)


def test_denied_tool_never_starts():
    sc = SCENARIOS["resume_after_revoke"]
    with World(sc) as w:
        _, err, agent, config = play(w, "resume_after_revoke")
        assert err is None and w.executed == []
        denied = of(w, "tool", "denied")
        assert len(denied) == 1 and denied[0]["tool"] == "search_docs"
        assert phases(w, denied[0]["exec_id"]) == ["denied"]  # never started, never succeeded
        assert not of(w, "tool", "started") and not of(w, "tool", "succeeded")
        accepted(w)


def boom(**kw):
    raise ConnectionError("the db is down")  # the message is never recorded


def test_an_allowed_tool_that_throws_is_failed_with_its_class_and_never_a_denial():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.apply_setup(sc)
        agent = create_agent(chat_model(w, "openai"), [lc_tool(w, "search_docs", sc, body=boom)],
                             middleware=[GovernedMiddleware(w.rt)], checkpointer=InMemorySaver())
        with pytest.raises(ConnectionError):  # create_agent's tool node lets it escape
            agent.invoke({"messages": [{"role": "user", "content": sc["prompt"]}]}, {"configurable": {"thread_id": "e"}})
        t = first(w, "tool")
        assert [(e["phase"], e.get("error_class")) for e in execs(w) if e["exec_id"] == t["exec_id"]] == [
            ("started", None), ("failed", "connection")]
        assert not of(w, "tool", "denied") and "db is down" not in json.dumps(execs(w))
        assert phases(w, first(w, "workflow")["exec_id"])[-1] == "failed"
        accepted(w)


def test_a_tool_failure_the_framework_turns_into_an_error_message_is_still_failed():
    from langchain_core.tools import StructuredTool, ToolException
    sc = SCENARIOS["tool_allowed"]

    def soft(**kw):
        raise ToolException("the db is down")

    with World(sc) as w:
        w.apply_setup(sc)
        tool = StructuredTool.from_function(func=soft, name="search_docs", description="d", handle_tool_error=True,
                                            args_schema={"type": "object", "properties": {"q": {"type": "string"}}})
        agent = create_agent(chat_model(w, "openai"), [tool], middleware=[GovernedMiddleware(w.rt)],
                             checkpointer=InMemorySaver())
        agent.invoke({"messages": [{"role": "user", "content": sc["prompt"]}]}, {"configurable": {"thread_id": "e2"}})
        t = first(w, "tool")
        assert [e["phase"] for e in execs(w) if e["exec_id"] == t["exec_id"]] == ["started", "failed"]
        assert phases(w, first(w, "workflow")["exec_id"])[-1] == "succeeded"  # the run went on; the tool did not succeed
        assert "db is down" not in json.dumps(execs(w))


def test_parallel_tool_calls_are_siblings_under_the_tools_node():
    sc = dict(SCENARIOS["tool_allowed"])
    call = lambda i: {"id": f"call_par_{i}", "name": "search_docs", "args": {"q": f"q{i}"}}  # noqa: E731
    sc["replies"] = [{"tool_calls": [call(1), call(2), call(3)]}, {"text": "done"}]
    with World(sc) as w:
        w.apply_setup(sc)
        agent = create_agent(chat_model(w, "openai"), lc_tools(w, sc), middleware=[GovernedMiddleware(w.rt)],
                             checkpointer=InMemorySaver())
        asyncio.run(agent.ainvoke({"messages": [{"role": "user", "content": sc["prompt"]}]},
                                  {"configurable": {"thread_id": "p"}}))
        started = of(w, "tool")
        assert len(started) == 3 and len({t["exec_id"] for t in started}) == 3
        # LangGraph fans the calls out as one `tools` node run each: three sibling nodes under the one workflow
        nodes = [parent_of(w, t) for t in started]
        assert {n["label"] for n in nodes} == {"tools"} and len({n["exec_id"] for n in nodes}) == 3
        assert {parent_of(w, n)["exec_id"] for n in nodes} == {first(w, "workflow")["exec_id"]}
        assert len({t["op_id"] for t in started}) == 3
        accepted(w)


def test_a_tool_retried_by_a_layer_above_is_attempt_two_of_the_same_operation():
    from langchain.agents.middleware import ToolRetryMiddleware
    sc = SCENARIOS["tool_allowed"]
    calls = []

    def flaky(**kw):
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("blip")
        return "ok"

    with World(sc) as w:
        w.apply_setup(sc)
        agent = create_agent(chat_model(w, "openai"), [lc_tool(w, "search_docs", sc, body=flaky)],
                             middleware=[ToolRetryMiddleware(max_retries=2, initial_delay=0, jitter=False,
                                                              backoff_factor=0), GovernedMiddleware(w.rt)],
                             checkpointer=InMemorySaver())
        agent.invoke({"messages": [{"role": "user", "content": sc["prompt"]}]}, {"configurable": {"thread_id": "r"}})
        tools = of(w, "tool")
        assert [(t["attempt"], t.get("retry_layer")) for t in tools] == [(1, None), (2, "tool")]
        assert tools[0]["op_id"] == tools[1]["op_id"] and tools[0]["exec_id"] != tools[1]["exec_id"]
        assert [phases(w, t["exec_id"])[-1] for t in tools] == ["failed", "succeeded"]
        accepted(w)


class FlakyOnce(AgentMiddleware):
    """Innermost: the first model attempt fails before it reaches the provider, the next goes through."""

    def __init__(self):
        super().__init__()
        self.calls = 0

    def wrap_model_call(self, request, handler):
        self.calls += 1
        if self.calls == 1:
            raise ConnectionError("blip")
        return handler(request)


def test_a_model_call_retried_by_a_layer_above_carries_the_sdk_retry_layer():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        w.apply_setup(sc)
        flaky = FlakyOnce()
        agent = create_agent(chat_model(w, "openai"), [],
                             middleware=[ModelRetryMiddleware(max_retries=3, initial_delay=0, jitter=False,
                                                              backoff_factor=0, on_failure="error"),
                                         GovernedMiddleware(w.rt), flaky], checkpointer=InMemorySaver())
        agent.invoke({"messages": [{"role": "user", "content": sc["prompt"]}]}, {"configurable": {"thread_id": "m"}})
        assert flaky.calls == 2
        retries = of(w, "custom", label="model retry")
        assert [(r["attempt"], r["retry_layer"]) for r in retries] == [(2, "sdk")]
        assert parent_of(w, retries[0])["label"] == "model" and phases(w, retries[0]["exec_id"]) == ["started", "succeeded"]
        # the physical call made inside the retry is a child of the attempt; counted once
        calls = of(w, "model_call", "succeeded")
        assert len(calls) == len(w.provider.requests) == 1 and calls[0]["parent_exec_id"] == retries[0]["exec_id"]
        accepted(w)


def test_one_call_seen_by_two_hooks_counts_once():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.apply_setup(sc)
        gm = GovernedMiddleware(w.rt)
        node = governed_tool_node(w.rt, [lc_tool(w, "search_docs", sc)],
                                  wrap_tool_call=lambda req, execute: gm.wrap_tool_call(req, execute),
                                  awrap_tool_call=lambda req, execute: gm.awrap_tool_call(req, execute))
        g = StateGraph(MessagesState)
        g.add_node("tools", node)
        g.add_edge(START, "tools")
        out = g.compile().invoke({"messages": [AIMessage(content="", tool_calls=[
            {"name": "search_docs", "args": {"q": "x"}, "id": "call_two", "type": "tool_call"}])]})
        assert w.executed == ["search_docs"] and out["messages"][-1].status != "error"
        assert len(of(w, "tool")) == 1 and len(of(w, "tool", "succeeded")) == 1
        accepted(w)


# ---- hand-built graphs: nodes, subgraphs, siblings, propagation ----

def plain_node(rt, label=None):
    def fn(state):
        return {"messages": [AIMessage(content=label or "x")]}
    return fn


def test_subgraph_is_a_team_under_its_node_and_inner_nodes_are_agents_under_the_team():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        el.instrument_exec(w.rt)
        inner = StateGraph(MessagesState)
        inner.add_node("specialist", plain_node(w.rt))
        inner.add_edge(START, "specialist")
        g = StateGraph(MessagesState)
        g.add_node("triage", plain_node(w.rt))
        g.add_node("investigation", inner.compile())
        g.add_edge(START, "triage")
        g.add_edge("triage", "investigation")
        g.compile().invoke({"messages": []})
        root = first(w, "workflow")
        triage, invest = first(w, "agent", label="triage"), first(w, "agent", label="investigation")
        team = first(w, "team")
        spec = first(w, "agent", label="specialist")
        assert triage["parent_exec_id"] == invest["parent_exec_id"] == root["exec_id"]
        assert team["parent_exec_id"] == invest["exec_id"] and spec["parent_exec_id"] == team["exec_id"]
        assert {e["run_id"] for e in execs(w)} == {root["run_id"]}
        assert all(phases(w, e["exec_id"])[-1] == "succeeded" for e in of(w, "agent") + of(w, "team"))
        accepted(w)


@pytest.mark.parametrize("aio", [False, True])
def test_concurrent_sibling_nodes_stay_siblings_and_their_work_is_their_own(aio):
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        el.instrument_exec(w.rt)
        barrier = threading.Barrier(2, timeout=10)

        def worker(name):
            def fn(state):
                with w.rt.exec_scope("custom", f"work_{name}"):
                    barrier.wait()  # both nodes are inside their scope at once
                    v = w.rt.tool_call("search_docs", op_id=f"op_{name}", attempt=1)
                    v.attempt.succeeded()
                return {"messages": []}
            return fn

        g = StateGraph(MessagesState)
        for n in ("a", "b"):
            g.add_node(n, worker(n))
            g.add_edge(START, n)
        graph = g.compile()
        if aio:
            asyncio.run(graph.ainvoke({"messages": []}))
        else:
            graph.invoke({"messages": []})
        root = first(w, "workflow")
        na, nb = first(w, "agent", label="a"), first(w, "agent", label="b")
        assert na["parent_exec_id"] == nb["parent_exec_id"] == root["exec_id"] and na["exec_id"] != nb["exec_id"]
        for n, node in (("a", na), ("b", nb)):
            work = first(w, "custom", label=f"work_{n}")
            assert work["parent_exec_id"] == node["exec_id"]
            tool = first(w, "tool", op_id=f"op_{n}")
            assert tool["parent_exec_id"] == work["exec_id"]
        accepted(w)


def test_executor_threads_and_tasks_started_inside_a_node_inherit_its_execution():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        el.instrument_exec(w.rt)

        def node(state):
            ctx = contextvars.copy_context()
            with ThreadPoolExecutor(1) as pool:
                pool.submit(ctx.run, lambda: w.rt.exec_scope("custom", "in_thread").__enter__().__exit__(None, None, None)).result()

            async def in_task():
                async with w.rt.exec_scope("custom", "in_task"):
                    pass
            asyncio.run(in_task())  # a new loop in this thread keeps the context of its caller
            return {"messages": []}

        g = StateGraph(MessagesState)
        g.add_node("n", node)
        g.add_edge(START, "n")
        g.compile().invoke({"messages": []})
        n = first(w, "agent", label="n")
        assert first(w, "custom", label="in_thread")["parent_exec_id"] == n["exec_id"]
        assert first(w, "custom", label="in_task")["parent_exec_id"] == n["exec_id"]
        accepted(w)


def test_a_failing_node_ends_failed_and_the_graph_with_it():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        el.instrument_exec(w.rt)

        def bad(state):
            raise ValueError("the secret prompt")

        g = StateGraph(MessagesState)
        g.add_node("bad", bad)
        g.add_edge(START, "bad")
        with pytest.raises(ValueError):
            g.compile().invoke({"messages": []})
        node, root = first(w, "agent", label="bad"), first(w, "workflow")
        assert phases(w, node["exec_id"]) == ["started", "failed"] and phases(w, root["exec_id"]) == ["started", "failed"]
        assert [e["error_class"] for e in of(w, "agent", "failed")] == ["validation"]
        assert "secret" not in json.dumps(execs(w))
        accepted(w)


# ---- interrupt / resume ----

def ask_graph(w):
    def ask(state):
        v = interrupt("approve the refund of 40 euro for ana@example.com?")
        return {"messages": [AIMessage(content="resumed")]}

    g = StateGraph(MessagesState)
    g.add_node("ask", ask)
    g.add_edge(START, "ask")
    return g.compile(checkpointer=InMemorySaver())


def test_interrupt_and_resume_are_approval_events_observed_not_decided():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        el.instrument_exec(w.rt)
        graph = ask_graph(w)
        cfg = {"configurable": {"thread_id": "th-1"}}
        graph.invoke({"messages": []}, cfg)
        req = of(w, "approval", "requested")
        assert len(req) == 1 and parent_of(w, req[0])["label"] == "ask"
        root1 = first(w, "workflow")
        assert phases(w, root1["exec_id"]) == ["started", "waiting"]
        assert phases(w, parent_of(w, req[0])["exec_id"]) == ["started", "waiting"]
        assert not of(w, "approval", "approved") and not of(w, "approval", "rejected")
        graph.invoke(Command(resume="yes please"), cfg)
        # a free-form resume value is never interpreted: resumed, but no approved / rejected
        assert not of(w, "approval", "approved") and not of(w, "approval", "rejected")
        res = of(w, "approval", "resumed")
        assert len(res) == 1 and res[0]["exec_id"] == req[0]["exec_id"] and res[0]["run_id"] == req[0]["run_id"]
        roots = of(w, "workflow")
        assert len(roots) == 2 and roots[1]["run_id"] == roots[0]["run_id"] and roots[1]["links"] == [req[0]["exec_id"]]
        assert phases(w, roots[1]["exec_id"]) == ["started", "succeeded"]
        blob = json.dumps(execs(w))
        assert "refund" not in blob and "ana@example.com" not in blob and "yes please" not in blob
        accepted(w)


@pytest.mark.parametrize("decision,phase", [("approve", "approved"), ("reject", "rejected")])
def test_human_in_the_loop_decision_is_recorded_unverified_with_replay_dedup(decision, phase):
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.apply_setup(sc)
        agent = create_agent(chat_model(w, "openai"), lc_tools(w, sc),
                             middleware=[HumanInTheLoopMiddleware(interrupt_on={"search_docs": True}),
                                         GovernedMiddleware(w.rt)], checkpointer=InMemorySaver())
        cfg = {"configurable": {"thread_id": "hitl"}}
        agent.invoke({"messages": [{"role": "user", "content": sc["prompt"]}]}, cfg)
        assert len(of(w, "approval", "requested")) == 1 and w.executed == []
        run = agent.get_state(cfg).values["cc_run_id"]
        agent.invoke(Command(resume={"decisions": [{"type": decision, "message": "no"} if decision == "reject"
                                                    else {"type": "approve"}]}), cfg)
        eid = first(w, "approval", "requested")["exec_id"]
        assert [e["phase"] for e in execs(w) if e["exec_id"] == eid] == ["requested", phase, "resumed"]
        assert {e["run_id"] for e in execs(w)} == {run}  # the resumed invocation keeps the run
        assert ("search_docs" in w.executed) == (decision == "approve")
        assert all("decision_verified" not in e for e in execs(w))
        accepted(w)


def test_resumed_graph_that_asks_again_makes_a_new_approval_not_a_duplicate():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        el.instrument_exec(w.rt)

        def two(state):
            interrupt("first")
            interrupt("second")
            return {"messages": []}

        g = StateGraph(MessagesState)
        g.add_node("two", two)
        g.add_edge(START, "two")
        graph = g.compile(checkpointer=InMemorySaver())
        cfg = {"configurable": {"thread_id": "th-2"}}
        graph.invoke({"messages": []}, cfg)
        graph.invoke(Command(resume="a"), cfg)
        graph.invoke(Command(resume="b"), cfg)
        req = of(w, "approval", "requested")
        assert len(req) == 2 and req[0]["exec_id"] != req[1]["exec_id"]  # the replayed first interrupt is not re-requested
        assert len(of(w, "approval", "resumed")) == 2
        accepted(w)


# ---- the honesty switch: no hooks, no tool events ----

def test_local_mode_and_closed_runtime_emit_nothing_and_change_nothing():
    el.instrument_exec(None)
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        el.instrument_exec(w.rt)
        g = StateGraph(MessagesState)
        g.add_node("n", plain_node(w.rt))
        g.add_edge(START, "n")
        graph = g.compile()
    out = graph.invoke({"messages": []})  # the runtime is closed now: the graph still runs, silently
    assert out["messages"][-1].content == "x"


# ---- streaming consumers (real SDK, stream_mode values / updates / messages, sync and async) ----

@pytest.mark.parametrize("aio", [False, True])
@pytest.mark.parametrize("stream_mode", ["values", "updates", "messages"])
@pytest.mark.parametrize("family", ["anthropic", "openai"])
def test_a_streamed_agent_run_has_the_same_exec_tree_as_invoke(family, stream_mode, aio):
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.apply_setup(sc)
        agent = create_agent(chat_model(w, family, streaming=stream_mode == "messages"), lc_tools(w, sc),
                             middleware=[GovernedMiddleware(w.rt)], checkpointer=InMemorySaver())
        config = {"configurable": {"thread_id": sc["thread"]}}
        inp = {"messages": [{"role": "user", "content": sc["prompt"]}]}
        chunks = []
        if aio:
            async def go():
                async for c in agent.astream(inp, config, stream_mode=stream_mode):
                    chunks.append(c)
            asyncio.run(go())
        else:
            chunks.extend(agent.stream(inp, config, stream_mode=stream_mode))
        assert chunks and w.executed == ["search_docs"]
        run = agent.get_state(config).values["cc_run_id"]
        (root,) = of(w, "workflow")
        assert "parent_exec_id" not in root and root["run_id"] == run
        assert phases(w, root["exec_id"]) == ["started", "succeeded"]
        assert {n["label"] for n in of(w, "agent")} >= {"model", "tools"}
        tool = first(w, "tool", tool="search_docs")
        assert parent_of(w, tool)["label"] == "tools" and phases(w, tool["exec_id"]) == ["started", "succeeded"]
        assert tool["attempt"] == 1
        assert len(w.provider.requests) == 2
        calls = of(w, "model_call", "succeeded")
        assert len(calls) == 2 and not of(w, "model_call", "incomplete")
        assert all(parent_of(w, c)["label"] == "model" for c in calls)
        assert {e["run_id"] for e in execs(w)} == {run}
        accepted(w)


@pytest.mark.parametrize("swallow", ["tool", "node"])
def test_a_swallowed_tool_failure_is_failed_class_other_because_the_error_message_names_no_exception(swallow):
    """Checked against the real SDK: when a tool's exception is turned into an error message (by the tool's own
    `handle_tool_error` for a ToolException, or by `ToolNode(handle_tool_errors=True)` for any exception), the resulting
    `ToolMessage` carries only content, name, tool_call_id and `status="error"`: no artifact, no exception object or
    type in any field. The class therefore stays `other`; reading it from the text would read content, which these
    events never do. (`create_agent`'s own ToolNode swallows only argument-validation errors, not a tool's exception.)"""
    from langchain_core.tools import StructuredTool, ToolException
    sc = SCENARIOS["tool_allowed"]

    def conn(**kw):
        raise (ToolException if swallow == "tool" else ConnectionError)("db is down")

    with World(sc) as w:
        w.apply_setup(sc)
        tool = StructuredTool.from_function(func=conn, name="search_docs", description="d",
                                            handle_tool_error=swallow == "tool",
                                            args_schema={"type": "object", "properties": {"q": {"type": "string"}}})
        node = governed_tool_node(w.rt, [tool], handle_tool_errors=True)
        g = StateGraph(MessagesState)
        g.add_node("tools", node)
        g.add_edge(START, "tools")
        out = g.compile().invoke({"messages": [AIMessage(content="", tool_calls=[
            {"name": "search_docs", "args": {"q": "x"}, "id": "call_sw", "type": "tool_call"}])]})
        msg = out["messages"][-1]
        assert isinstance(msg, ToolMessage) and msg.status == "error"
        assert msg.artifact is None and not msg.additional_kwargs and not msg.response_metadata
        t = first(w, "tool")
        end = [e for e in execs(w) if e["exec_id"] == t["exec_id"]][-1]
        assert (end["phase"], end["error_class"]) == ("failed", "other")
        assert "db is down" not in json.dumps(execs(w))


# ---- a stop the framework cannot signal (rejected twice), and paused segments continued by their resume ----

def reduce_tree(w: World) -> dict:
    from context_compiler import _core
    evs = [{k: v for k, v in e.items() if k not in ("kind", "v", "run_id")} for e in execs(w)]
    return json.loads(_core.exec_tree(json.dumps({"events": evs, "usage": [], "decisions": []})))


def reject_graph(w, report: bool):
    def ask(state):
        v = interrupt("approve?")
        rejected = state.get("n", 0) if isinstance(state, dict) else 0
        if report:
            el.exec_outcome(w.rt, "rejected")
        return {"messages": [AIMessage(content="stopped")]}

    g = StateGraph(MessagesState)
    g.add_node("ask", ask)
    g.add_edge(START, "ask")
    return g.compile(checkpointer=InMemorySaver())


def test_a_run_that_returns_after_a_rejection_has_no_framework_signal_and_the_app_reports_it():
    sc = SCENARIOS["plain"]
    for report in (False, True):
        with World(sc) as w:
            el.instrument_exec(w.rt)
            graph = reject_graph(w, report)
            cfg = {"configurable": {"thread_id": f"rej-{report}"}}
            graph.invoke({"messages": []}, cfg)
            out = graph.invoke(Command(resume={"decisions": [{"type": "reject"}]}), cfg)
            # public LangGraph state at the end: no interrupt, nothing next: identical to a normal completion
            assert "__interrupt__" not in out and graph.get_state(cfg).next == ()
            rejected = [e for e in execs(w) if e["type"] == "workflow" and e["phase"] == "rejected"]
            if not report:
                assert rejected == []
                tree = reduce_tree(w)
                assert all(n["outcome"] == "none" for n in tree["nodes"])
                continue
            (r,) = rejected
            last = of(w, "workflow")[-1]
            assert r["exec_id"] == last["exec_id"] and r["basis"] == "explicit"
            tree = reduce_tree(w)
            node = next(n for n in tree["nodes"] if n["exec_id"] == r["exec_id"])
            assert node["outcome"] == "rejected" and node["status"] == "succeeded"
            assert node["parent"] == last["parent_exec_id"]  # the stated parent of its `started` event wins
            assert [n["exec_id"] for n in tree["nodes"] if n["outcome"] == "rejected"] == [r["exec_id"]]
            # the paused segments are continued by the resume, not waiting; nothing is missing an end
            assert tree["coverage"]["waiting"] == 0 and tree["coverage"]["resumed"] == 2
            assert tree["coverage"]["with_terminal"] == tree["coverage"]["nodes"]
            assert sorted(n["status"] for n in tree["nodes"] if n["status"] == "paused_resumed") == ["paused_resumed"] * 2
            accepted(w)


def test_exec_outcome_outside_a_graph_records_nothing_and_rejects_unknown_outcomes():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        el.instrument_exec(w.rt)
        assert el.exec_outcome(w.rt, "rejected") is None
        assert [e for e in execs(w) if e["phase"] == "rejected"] == []
        with pytest.raises(ValueError):
            el.exec_outcome(w.rt, "approved")
        assert el.exec_outcome(object(), "rejected") is None


def test_a_paused_graph_never_resumed_stays_waiting():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        el.instrument_exec(w.rt)
        ask_graph(w).invoke({"messages": []}, {"configurable": {"thread_id": "th-w"}})
        tree = reduce_tree(w)
        assert tree["coverage"]["waiting"] == 3 and tree["coverage"]["resumed"] == 0
