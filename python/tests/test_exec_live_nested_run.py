"""A framework started inside an application-bound run belongs to that run (H1/H4), not to a fresh unrelated root.

Found by the live acceptance: a Crew / agent run started inside a LangGraph node minted its own `fw_` run id, so its
model calls and tool attempts were persisted under different runs than the orchestrating workflow."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

pytest.importorskip("pydantic_ai")
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_exec_pydantic_ai import execs, rt, scripted  # noqa: E402,F401
try:
    from test_fw_openai_agents import _agents_defaults  # noqa: E402,F401
except Exception:  # the openai-agents tests are optional
    pass
from pydantic_ai import Agent  # noqa: E402

from context_compiler import embedded as emb  # noqa: E402
from context_compiler import embedded_frameworks as fw  # noqa: E402
from context_compiler import embedded_pydantic_ai as pai  # noqa: E402


def test_new_run_id_is_fresh_outside_a_bound_run_and_the_bound_run_inside_one(rt):
    first, second = fw.new_run_id(), fw.new_run_id()
    assert first.startswith("fw_") and second.startswith("fw_") and first != second
    with rt.acting_as(run="app_run_1"):
        assert fw.new_run_id() == "app_run_1"
    assert fw.new_run_id().startswith("fw_")


def test_an_agent_run_inside_a_bound_run_reports_under_that_run(rt):
    agent = Agent(scripted(("search_docs", "call_1")), name="planner")

    @agent.tool_plain
    def search_docs(x: int) -> str:
        return "ok"

    async def go():
        with rt.acting_as(run="app_run_2"):
            return await pai.cc_runner.run(rt, agent, "go")

    assert asyncio.run(go()).output == "done"
    runs = {e["run_id"] for e in execs(rt)}
    assert runs == {"app_run_2"}, runs


def test_two_unbound_agent_runs_are_two_runs(rt):
    agent = Agent(scripted(), name="planner")
    asyncio.run(pai.cc_runner.run(rt, agent, "a"))
    asyncio.run(pai.cc_runner.run(rt, agent, "b"))
    assert len({e["run_id"] for e in execs(rt)}) == 2


def test_a_resumed_workflow_segment_hangs_under_the_approval_it_answers():
    """Live acceptance showed each `Command(resume=...)` invocation as a second root under `unattached` (coverage
    orphans). The resumed segment's primary parent is now the approval it answers; the link stays."""
    pytest.importorskip("langgraph")
    from fw_harness import SCENARIOS, World
    from langgraph.types import Command
    from test_exec_langchain import accepted, ask_graph, of
    from context_compiler import embedded_langchain as el

    with World(SCENARIOS["plain"]) as w:
        el.instrument_exec(w.rt)
        graph = ask_graph(w)
        cfg = {"configurable": {"thread_id": "th-resume"}}
        graph.invoke({"messages": []}, cfg)
        graph.invoke(Command(resume="yes"), cfg)
        (req,) = of(w, "approval", "requested")
        first, second = of(w, "workflow")
        assert "parent_exec_id" not in first
        assert second["parent_exec_id"] == req["exec_id"] and second["links"] == [req["exec_id"]]
        assert second["run_id"] == first["run_id"]
        # an approval seen by the framework's interrupt hook is observed, not an explicit AQ lifecycle call
        assert {e["basis"] for e in of(w, "approval", "requested") + of(w, "approval", "resumed")} == {"observed"}
        accepted(w)


def test_event_ids_sort_in_emission_order_and_stay_unique():
    """The reducer orders by (ts, event_id); two events in one millisecond (decision, resumption) must keep emission order."""
    from context_compiler import embedded_exec as xe
    ids = [xe.new_event_id() for _ in range(5000)]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)
    assert all(len(i) == 20 and all(c in "0123456789abcdef" for c in i) for i in ids)


def test_compact_ids_share_a_process_nonce_and_change_after_a_fork(monkeypatch):
    """The id cost is the point: one nonce per process (compresses to nothing), a counter that never repeats, and a new
    nonce when the pid changes (a forked child must not reuse its parent's ids)."""
    from context_compiler import embedded_exec as xe
    a, b = xe.new_exec_id(), xe.new_exec_id()
    assert a[:12] == b[:12] and a != b and a < b
    assert xe.new_event_id()[:12] == a[:12]
    monkeypatch.setattr(xe.os, "getpid", lambda: xe._ID_STATE["pid"] + 1)
    assert xe.new_exec_id()[:12] != a[:12]


def test_an_adk_runner_started_inside_an_application_execution_hangs_under_it():
    """Live acceptance: ADK's root agent was an orphan (parent None) when the runner ran inside a LangGraph node."""
    pytest.importorskip("google.adk")
    from google.adk.runners import InMemoryRunner
    import test_embedded_adk as ta
    from fw_harness import SCENARIOS, World
    from test_exec_adk import execs, llm_agent, parent_of, text, by_type

    sc = SCENARIOS["plain"]
    with World(sc, replies=[text("a")]) as w:
        agent = ta.gov(w, llm_agent(w, "root"), sc)
        runner = InMemoryRunner(agent=agent, app_name="app")
        with w.rt.acting_as(run="app_run_adk"):
            with w.rt.exec_scope("workflow", "application") as outer:
                ta.drive(runner, "go")
        (root,) = by_type(w, "agent")
        assert parent_of(root) == outer.exec_id
        assert root["start"]["run_id"] == "app_run_adk"


def test_openai_agents_hook_records_are_observed_not_explicit(_agents_defaults):
    """Live acceptance: the OpenAI Agents hook reported its workflow/agent nodes through the public (explicit) lifecycle API,
    so an automatic-capture run contained `explicit` nodes."""
    pytest.importorskip("agents")
    from fw_harness import SCENARIOS, World
    import test_fw_openai_agents as base
    from test_exec_openai_agents import execs
    from test_fw_openai_agents import _agents_defaults  # noqa: F401

    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        err, _ = base.attempt(w, sc, "run")
        assert err is None
        bases = {(e["type"], e.get("basis")) for e in execs(w)}
        # a record with no basis is stored as observed (only the public exec_event writes `explicit`)
        assert bases and {b for _, b in bases} <= {"observed", None}, bases
        assert ("workflow", "observed") in bases and ("agent", "observed") in bases


def test_a_llamaindex_root_span_inside_an_application_execution_hangs_under_it():
    """Live acceptance: the root agent span of a LlamaIndex run started inside a LangGraph node was an orphan."""
    from fw_harness import SCENARIOS, World
    import test_exec_llamaindex as tl

    with World(SCENARIOS["plain"]) as w:
        h = tl.li.CCExecSpanHandler(w.rt, user_token=w.person)
        agent = tl.MyAgent()
        with w.rt.acting_as(run="app_run_li", user_token=w.person):
            with w.rt.exec_scope("workflow", "application") as outer:
                h.new_span("MyAgent.chat-1", {}, agent, None)
                h.prepare_to_exit_span("MyAgent.chat-1", {}, agent, "answer")
        (ag,) = tl.started(w, "agent")
        assert ag["parent_exec_id"] == outer.exec_id and ag["run_id"] == "app_run_li"
