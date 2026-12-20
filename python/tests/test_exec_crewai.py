"""Execution lifecycle events of governed CrewAI crews (embedded_crewai, auto-instrumentation phase 3, group B).

Real `crewai` runs over the fake-provider harness; the assertions are on the `exec` records the runtime produced. The
developer adds no tracing call: `govern_crew` is the whole integration."""
from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path

import pytest

for _k, _v in (("CREWAI_DISABLE_TELEMETRY", "true"), ("CREWAI_TRACING_ENABLED", "false")):
    os.environ.setdefault(_k, _v)


@pytest.fixture(autouse=True, scope="module")
def _otel_sdk_disabled_for_this_module():
    mp = pytest.MonkeyPatch()
    mp.setenv("OTEL_SDK_DISABLED", "true")
    yield
    mp.undo()


pytest.importorskip("anthropic")
pytest.importorskip("openai")
pytest.importorskip("crewai")

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fw_harness as h  # noqa: E402
import test_embedded_crewai as tc  # noqa: E402
from context_compiler import embedded_core  # noqa: E402
from context_compiler import embedded_crewai as ec  # noqa: E402
from context_compiler.embedded import Runtime  # noqa: E402
from crewai import Agent, Crew, Task  # noqa: E402
from crewai.hooks.dispatch import clear_all  # noqa: E402
from crewai.tools import BaseTool  # noqa: E402
from fw_harness import SCENARIOS, World  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_hooks():
    clear_all()
    ec._LIVE.clear()
    ec._REFUSALS.clear()
    yield
    clear_all()


def execs(w):
    return [r for r in w.records("exec")]


def node(w, exec_id):
    ev = [r for r in execs(w) if r["exec_id"] == exec_id]
    return {"start": next((r for r in ev if r["phase"] in ("started", "denied")), None),
            "end": next((r for r in ev if r["phase"] not in ("started", "denied")), None), "all": ev}


def by_type(w, type_):
    ids = list(dict.fromkeys(r["exec_id"] for r in execs(w) if r["type"] == type_))
    return [node(w, i) for i in ids]


def parent_of(w, n):
    return (n["start"] or n["end"]).get("parent_exec_id")


def run(w, sc, **kw):
    err, out = tc.attempt(w, sc, **kw)
    assert err is None, err
    return out


def raising_tool(w, key, exc):
    from pydantic import create_model
    t = h.TOOLS[key]
    schema = create_model(f"{key}_args", **{p: (str, ...) for p in t["parameters"]["properties"]})

    class Tool(BaseTool):
        name: str = t["key"]
        description: str = t["description"]
        args_schema: type = schema

        def _run(self, **kwargs) -> str:
            raise exc

    return Tool()


# ---- structure, parents, model calls, tools ----

def test_a_crew_is_a_team_with_its_task_its_agent_and_the_tool_and_model_calls_under_the_agent():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        run(w, sc)
        (team,), (task,), (agent,), (tool,) = (by_type(w, t) for t in ("team", "custom", "agent", "tool"))
        assert parent_of(w, team) is None
        assert parent_of(w, task) == team["start"]["exec_id"]
        assert parent_of(w, agent) == task["start"]["exec_id"]
        assert agent["start"]["label"] == "Researcher" and team["start"]["label"] == "crew"
        assert parent_of(w, tool) == agent["start"]["exec_id"]
        assert tool["start"]["phase"] == "started" and tool["end"]["phase"] == "succeeded"
        assert tool["start"]["tool"] == "search_docs" and tool["start"]["policy_request_id"]
        assert all(n["end"]["phase"] == "succeeded" for n in (team, task, agent))
        models = [n for n in by_type(w, "model_call") if parent_of(w, n) == agent["start"]["exec_id"]]
        assert len(models) >= 2
        assert all(r["run_id"] == team["start"]["run_id"] for r in execs(w))
        assert not any("decision_verified" in r for r in execs(w))


def test_every_record_is_accepted_by_the_rust_ingest_and_carries_no_content():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        run(w, sc)
        recs = execs(w)
        out = embedded_core.handle("ingest_check", batch=recs,
                                   facts={"org": "org_default", "workspace": "ws_fin", "principal": "fin",
                                          "chain": ["fin"]})
        assert out.get("ok") is True and not out["refused"], out
        blob = json.dumps(recs)
        for needle in ("install guide", "Say hello", "backstory", "A careful researcher", "Answer"):
            assert needle not in blob


def test_a_policy_denied_tool_is_denied_and_never_started():
    sc = SCENARIOS["resume_after_revoke"]
    with World(sc) as w:
        hook = tc._revoke_before_execute(w, *sc["during"]["revoke_before_execute"])
        try:
            run(w, sc)
        finally:
            tc.unregister_before_tool_call_hook(hook)
        (tool,) = by_type(w, "tool")
        assert [r["phase"] for r in tool["all"]] == ["denied"]
        assert tool["start"]["tool"] == "search_docs" and w.executed == []


def test_an_allowed_tool_that_raises_is_failed_with_the_class_not_denied_not_succeeded():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.apply_setup(sc)
        crew = tc.gov(w, tc.make_crew(w, sc, tools=[raising_tool(w, "search_docs", ValueError("secret detail"))]), sc)
        crew.kickoff()
        (tool,) = by_type(w, "tool")
        assert [r["phase"] for r in tool["all"]] == ["started", "failed"]
        assert tool["end"]["error_class"] == "validation"
        assert "secret detail" not in json.dumps(execs(w))


def test_a_tool_timeout_is_timed_out():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.apply_setup(sc)
        crew = tc.gov(w, tc.make_crew(w, sc, tools=[raising_tool(w, "search_docs", TimeoutError("slow"))]), sc)
        crew.kickoff()
        (tool,) = by_type(w, "tool")
        assert [r["phase"] for r in tool["all"]] == ["started", "timed_out"]
        assert tool["end"]["error_class"] == "timeout"


def test_parallel_tool_calls_run_in_threads_and_each_still_hangs_under_the_agent():
    sc = SCENARIOS["parallel_tools"]
    with World(sc) as w:
        run(w, sc)
        (agent,) = by_type(w, "agent")
        tools = by_type(w, "tool")
        assert tools and all(parent_of(w, t) == agent["start"]["exec_id"] for t in tools)
        assert [t["end"]["phase"] for t in tools if t["start"]["phase"] == "started"] == ["succeeded"]


def _two_task_crew(w, sc, *, async_first=False):
    a1 = Agent(role="Planner", goal="Plan", backstory="b", llm=tc.make_llm(w, "anthropic"), allow_delegation=False,
               tools=[tc.plain_tool(w, "search_docs", sc)])
    a2 = Agent(role="Writer", goal="Write", backstory="b", llm=tc.make_llm(w, "anthropic"), allow_delegation=False,
               tools=[])
    t1 = Task(description="Plan the work", expected_output="A plan.", agent=a1, async_execution=async_first)
    t2 = Task(description="Write it up", expected_output="A text.", agent=a2, context=[t1])
    return Crew(agents=[a1, a2], tasks=[t1, t2])


def _team_sc():
    sc = copy.deepcopy(SCENARIOS["tool_allowed"])
    sc["replies"] = sc["replies"] + [{"text": "Written."}]
    return sc


@pytest.mark.parametrize("async_first", [False, True])
def test_a_team_of_agents_has_each_agent_under_its_own_task_and_the_tool_under_the_right_agent(async_first):
    sc = _team_sc()
    with World(sc) as w:
        w.apply_setup(sc)
        crew = tc.gov(w, _two_task_crew(w, sc, async_first=async_first), sc)
        crew.kickoff()
        (team,) = by_type(w, "team")
        tasks, agents = by_type(w, "custom"), by_type(w, "agent")
        assert len(tasks) == 2 and len(agents) == 2
        assert {parent_of(w, t) for t in tasks} == {team["start"]["exec_id"]}
        by_label = {a["start"]["label"]: a for a in agents}
        assert set(by_label) == {"Planner", "Writer"}
        assert {parent_of(w, a) for a in agents} == {t["start"]["exec_id"] for t in tasks}
        assert parent_of(w, by_label["Planner"]) != parent_of(w, by_label["Writer"])
        (tool,) = by_type(w, "tool")
        assert parent_of(w, tool) == by_label["Planner"]["start"]["exec_id"]
        assert all(n["end"]["phase"] == "succeeded" for n in [team, *tasks, *agents])


def test_a_retried_task_is_one_op_with_attempts_at_the_workflow_layer():
    sc = copy.deepcopy(SCENARIOS["plain"])
    sc["replies"] = [{"text": "first"}, {"text": "second"}]
    with World(sc) as w:
        w.apply_setup(sc)
        calls = []

        def guard(output):
            calls.append(1)
            return (True, output) if len(calls) > 1 else (False, "try again")

        agent = Agent(role="Researcher", goal="g", backstory="b", llm=tc.make_llm(w, "anthropic"),
                      allow_delegation=False, tools=[])
        task = Task(description="d", expected_output="e", agent=agent, guardrail=guard)
        tc.gov(w, Crew(agents=[agent], tasks=[task]), sc).kickoff()
        agents = by_type(w, "agent")
        assert len(agents) == 2
        s = [a["start"] for a in agents]
        assert s[0]["op_id"] == s[1]["op_id"] and sorted(x["attempt"] for x in s) == [0, 1]
        assert [x.get("retry_layer") for x in sorted(s, key=lambda x: x["attempt"])] == [None, "workflow"]


def test_a_failed_kickoff_ends_the_team_failed_never_succeeded():
    sc = SCENARIOS["refused_model_call"]
    with World(sc) as w:
        err, _ = tc.attempt(w, sc)
        assert err is not None
        (team,) = by_type(w, "team")
        assert team["end"]["phase"] == "failed"
        assert not [n for n in by_type(w, "agent") + by_type(w, "custom")
                    if n["end"] is not None and n["end"]["phase"] == "succeeded"]


def test_a_second_kickoff_is_a_new_run_and_a_new_team():
    sc = SCENARIOS["plain"]
    with World(sc, replies=[{"text": "a"}, {"text": "b"}]) as w:
        w.apply_setup(sc)
        crew = tc.gov(w, tc.make_crew(w, sc), sc)
        crew.kickoff()
        crew.kickoff()
        teams = by_type(w, "team")
        assert len(teams) == 2 and teams[0]["start"]["run_id"] != teams[1]["start"]["run_id"]


def test_labels_derived_from_data_are_dropped_under_content_off():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.rt.set_exec_privacy("content_off")
        run(w, sc)
        (agent,) = by_type(w, "agent")
        assert agent["start"]["label"] == "agent"
        assert "Researcher" not in json.dumps(execs(w))


def test_an_ungoverned_crew_in_the_same_process_records_nothing():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        w.apply_setup(sc)
        governed = tc.gov(w, tc.make_crew(w, sc), sc)  # installs the process-global hooks and bus handlers
        assert governed is not None
        w2 = World(sc)
        try:
            w2.apply_setup(sc)
            tc.make_crew(w2, sc).kickoff()  # not governed
        except Exception:  # noqa: BLE001 - the ungoverned LLM has no governed client; what matters is no records
            pass
        finally:
            assert execs(w2) == []
            w2.close()


def test_telemetry_failure_never_changes_the_run(monkeypatch):
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        from context_compiler import embedded_exec as xe

        def boom(*a, **k):
            raise RuntimeError("queue gone")

        monkeypatch.setattr(xe, "emit", boom)
        err, out = tc.attempt(w, sc)
        assert err is None and out is not None and w.executed == ["search_docs"]


# ---- gaps closed through public hooks ----

def test_a_failed_agent_has_the_class_of_the_failure_its_task_reports_not_other():
    sc = SCENARIOS["refused_model_call"]
    with World(sc) as w:
        err, _ = tc.attempt(w, sc)
        assert err is not None
        agents, (task,) = by_type(w, "agent"), by_type(w, "custom")
        assert task["end"]["phase"] == "failed" and task["end"]["error_class"] != "other"
        assert agents and all(a["end"] is not None and a["end"]["phase"] == "failed" for a in agents)
        assert {a["end"]["error_class"] for a in agents} == {task["end"]["error_class"]}


def test_a_cancelled_tool_ends_cancelled_not_incomplete_and_so_does_its_team():
    import asyncio
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.apply_setup(sc)
        crew = tc.gov(w, tc.make_crew(w, sc, tools=[raising_tool(w, "search_docs", asyncio.CancelledError())]), sc)
        with pytest.raises(BaseException):
            crew.kickoff()
        (tool,) = by_type(w, "tool")
        assert [r["phase"] for r in tool["all"]] == ["started", "cancelled"]
        (team,) = by_type(w, "team")
        assert team["end"] is not None and team["end"]["phase"] in ("cancelled", "failed")
        assert all(n["end"] is not None for n in by_type(w, "agent") + by_type(w, "custom"))


def test_a_crew_with_a_tool_and_a_retry_has_one_model_call_per_billed_request_and_no_token_count_nodes():
    """CrewAI asks for a token count before each chat call (`/v1/messages/count_tokens`, `/v1/responses/input_tokens`):
    control traffic, not a billed model call. The tree has exactly one `model_call` per billed provider request, each
    priced (a usage row), each under an agent (never the team), the tool under the first attempt, the retry a second
    agent of the same op."""
    sc = copy.deepcopy(SCENARIOS["tool_allowed"])
    sc["replies"] = sc["replies"] + [{"text": "second"}, {"text": "third"}]
    with World(sc) as w:
        w.apply_setup(sc)
        calls = []

        def guard(output):
            calls.append(1)
            return (True, output) if len(calls) > 1 else (False, "try again")

        agent = Agent(role="Researcher", goal="g", backstory="b", llm=tc.make_llm(w, "anthropic"), allow_delegation=False,
                      tools=[tc.plain_tool(w, k, sc) for k in sc["tools"]])
        task = Task(description=sc["prompt"], expected_output="e", agent=agent, guardrail=guard)
        tc.gov(w, Crew(agents=[agent], tasks=[task]), sc).kickoff()
        (team,), (custom,), agents, (tool,) = (by_type(w, t) for t in ("team", "custom", "agent", "tool"))
        assert len(agents) == 2
        assert all(parent_of(w, a) == custom["start"]["exec_id"] for a in agents)
        assert parent_of(w, tool) == agents[0]["start"]["exec_id"]
        models = by_type(w, "model_call")
        billed = [r for r in w.provider.requests if r.path.endswith("/messages")]
        assert len(billed) >= 3 and len(models) == len(billed)
        assert {parent_of(w, m) for m in models} <= {a["start"]["exec_id"] for a in agents}
        priced = {r["request_id"] for r in w.records("usage")}
        assert {(m["start"] or m["end"])["request_id"] for m in models} == priced
