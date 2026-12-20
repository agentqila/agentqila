"""Execution lifecycle events of the OpenAI Agents SDK (context_compiler.embedded_openai_agents), REAL `openai-agents` over the
fake-provider harness: auto-instrumentation phase 3, group A (spec H1-H5, T1-T4, A1-A3).

Asserted on the exec events the runtime queued (and, after a flush, accepted by the real Rust ingest): the run's workflow,
agents under it, handoffs as dependency links (never a guessed parent), tool attempts (denied never starts; allowed but
failing is failed, also when the SDK turns the exception into a message), model calls under their agent, guardrail trips,
concurrent runs staying apart, and the developer's own hooks still running."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("anthropic")
pytest.importorskip("openai")
agents = pytest.importorskip("agents")
if not hasattr(agents, "Agent"):
    pytest.skip("the openai-agents package is not installed", allow_module_level=True)

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fw_harness as h  # noqa: E402
import test_fw_openai_agents as base  # noqa: E402
from agents import Agent, AgentHooks, FunctionTool, GuardrailFunctionOutput, input_guardrail  # noqa: E402
from agents.exceptions import InputGuardrailTripwireTriggered  # noqa: E402
from context_compiler.embedded_openai_agents import cc_runner, govern_agent  # noqa: E402
from fw_harness import SCENARIOS, TOOLS, World  # noqa: E402
from test_fw_openai_agents import _agents_defaults, _crafted_agent, _crafted_model, fn_tool, make_agent  # noqa: E402,F401

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

ALLOWED_KEYS = {"kind", "v", "event_id", "run_id", "ts", "exec_id", "type", "phase", "parent_exec_id", "links", "label",
                "op_id", "attempt", "retry_layer", "retry_reason", "backoff_ms", "error_class", "duration_ms",
                "request_id", "policy_request_id", "tool", "basis"}


def execs(w: World) -> list:
    return [r for _, r in w.seen if r.get("kind") == "exec"]


def of(w: World, type: str, phase: str = "started", **kw) -> list:
    return [e for e in execs(w) if e["type"] == type and e["phase"] == phase and all(e.get(k) == v for k, v in kw.items())]


def first(w: World, type: str, phase: str = "started", **kw) -> dict:
    got = of(w, type, phase, **kw)
    assert got, f"no {type} {phase} {kw} in {[(e['type'], e.get('label'), e['phase']) for e in execs(w)]}"
    return got[0]


def phases(w: World, exec_id: str) -> list:
    return [e["phase"] for e in execs(w) if e["exec_id"] == exec_id]


def parent_of(w: World, e: dict) -> dict:
    return next(x for x in execs(w) if x["exec_id"] == e["parent_exec_id"] and x["phase"] == "started")


def accepted(w: World) -> None:
    w.flush()
    assert w.rt._counts["records_refused"] == 0 and w.rt._errors == {}
    assert w.rt._counts["records_dropped"] == 0
    for e in execs(w):
        assert set(e) <= ALLOWED_KEYS, set(e) - ALLOWED_KEYS
        assert "decision_verified" not in e


# ---- a real scenario through the three runner modes ----

@pytest.mark.parametrize("mode", ["run", "run_sync", "run_streamed"])
def test_run_is_a_workflow_with_the_agent_its_tool_attempt_and_its_model_calls_under_it(mode):
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        err, _ = base.attempt(w, sc, mode)
        assert err is None and w.executed == ["search_docs"]
        root, agent = first(w, "workflow"), first(w, "agent")
        assert "parent_exec_id" not in root and agent["parent_exec_id"] == root["exec_id"] and agent["label"] == "a"
        assert phases(w, agent["exec_id"]) == ["started", "succeeded"]
        assert phases(w, root["exec_id"]) == ["started", "succeeded"]
        tool = first(w, "tool", tool="search_docs")
        assert tool["parent_exec_id"] == agent["exec_id"] and phases(w, tool["exec_id"]) == ["started", "succeeded"]
        assert tool["op_id"].startswith("op_") and tool["attempt"] == 1
        assert tool["policy_request_id"] in {r["request_id"] for r in w.records("tool_decision")}
        calls = of(w, "model_call", "succeeded")
        assert len(calls) == len(w.provider.requests) == 2
        assert {c["parent_exec_id"] for c in calls} == {agent["exec_id"]}  # the one open agent
        assert {e["run_id"] for e in execs(w)} == {root["run_id"]}
        accepted(w)


# ---- tools ----

def test_denied_tool_never_starts():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.cp.bundle_body = {"workspace_name": "Finance", "tools": h.bundle_tools(("search_docs",))}
        agent = _crafted_agent(w, [("search_docs", {"q": "x"})], tools=[fn_tool(w, "search_docs", sc)])
        res = cc_runner.run_sync(w.rt, agent, "go", user_token=w.person)
        assert res.final_output == "done" and w.executed == []
        denied = of(w, "tool", "denied")
        assert len(denied) == 1 and phases(w, denied[0]["exec_id"]) == ["denied"]
        assert not of(w, "tool", "started") and not of(w, "tool", "succeeded")
        assert denied[0]["parent_exec_id"] == first(w, "agent")["exec_id"]
        accepted(w)


def test_a_tool_that_raises_ends_failed_not_denied_and_the_run_with_it():
    sc = SCENARIOS["tool_allowed"]

    async def invoke(ctx, args):
        raise ConnectionError("db down, user data inside")

    tool = FunctionTool(name="search_docs", description="d", params_json_schema=TOOLS["search_docs"]["parameters"],
                        on_invoke_tool=invoke, strict_json_schema=False)
    with World(sc) as w:
        agent = _crafted_agent(w, [("search_docs", {"q": "x"})], tools=[tool])
        with pytest.raises(Exception) as e:  # noqa: PT011 - the SDK wraps it
            cc_runner.run_sync(w.rt, agent, "go", user_token=w.person)
        t, a, root = first(w, "tool"), first(w, "agent"), first(w, "workflow")
        assert phases(w, t["exec_id"]) == ["started", "failed"] and not of(w, "tool", "denied")
        assert phases(w, a["exec_id"])[-1] == "failed" and phases(w, root["exec_id"])[-1] == "failed"
        assert "db down" not in json.dumps(execs(w)) and e.value is not None
        accepted(w)


def test_a_function_tool_failure_the_sdk_turns_into_a_message_is_still_a_failed_attempt():
    sc = SCENARIOS["tool_allowed"]

    @agents.function_tool
    def search_docs(q: str) -> str:
        """Search."""
        raise ConnectionError("db down")

    with World(sc) as w:
        agent = _crafted_agent(w, [("search_docs", {"q": "x"})], tools=[search_docs])
        res = cc_runner.run_sync(w.rt, agent, "go", user_token=w.person)
        assert res.final_output == "done"
        t = first(w, "tool")
        assert phases(w, t["exec_id"]) == ["started", "failed"]
        assert phases(w, first(w, "workflow")["exec_id"])[-1] == "succeeded"  # the run carried on; the tool did not succeed
        accepted(w)


def test_the_check_that_repeats_after_an_approval_names_the_same_call_and_counts_once():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        agent = _crafted_agent(w, [("search_docs", {"q": "x"})], tools=[fn_tool(w, "search_docs", sc, needs_approval=True)])
        res = cc_runner.run_sync(w.rt, agent, "go", user_token=w.person)
        assert res.interruptions  # waiting for approval: the tool has not run
        # the pre-approval check made one attempt; nothing ran, so it is not a success
        started = of(w, "tool")
        assert len(started) == 1 and phases(w, started[0]["exec_id"]) == ["started", "waiting"]  # never a success
        (req,) = of(w, "approval", "requested")
        assert req["parent_exec_id"] == started[0]["exec_id"] and req["basis"] == "observed"
        assert not of(w, "tool", "succeeded") and w.executed == []
        accepted(w)


# ---- handoffs and nesting ----

def test_handoff_is_a_link_to_the_source_not_a_parent_and_each_agent_owns_its_tools():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        second = Agent(name="second", model=_crafted_model(w, [[("delete_repo", {"repo": "r"})], "second done"]),
                       tools=[fn_tool(w, "delete_repo", sc)])
        first_ = Agent(name="first", model=_crafted_model(w, [[("search_docs", {"q": "x"})], [("transfer_to_second", {})]]),
                       tools=[fn_tool(w, "search_docs", sc)], handoffs=[second])
        govern_agent(w.rt, first_)
        res = cc_runner.run_sync(w.rt, first_, "go", user_token=w.person)
        assert res.final_output == "second done"
        root = first(w, "workflow")
        a1, a2 = first(w, "agent", label="first"), first(w, "agent", label="second")
        assert a1["parent_exec_id"] == a2["parent_exec_id"] == root["exec_id"]  # siblings under the run
        assert a2["links"] == [a1["exec_id"]] and "links" not in a1
        assert phases(w, a1["exec_id"]) == ["started", "succeeded"] and phases(w, a2["exec_id"]) == ["started", "succeeded"]
        assert first(w, "tool", tool="search_docs")["parent_exec_id"] == a1["exec_id"]
        assert first(w, "tool", "denied", tool="delete_repo")["parent_exec_id"] == a2["exec_id"]
        accepted(w)


def test_an_agent_run_inside_a_tool_is_recorded_under_the_calling_tool_attempt():
    sc = SCENARIOS["direct_invocation"]
    with World(sc) as w:
        inner = Agent(name="inner", model=_crafted_model(w, ["inner done"]))
        outer = Agent(name="outer", model=_crafted_model(w, [[("inner", {"input": "go"})], "outer done"]),
                      tools=[inner.as_tool("inner", "runs inner")])
        govern_agent(w.rt, outer)
        res = cc_runner.run_sync(w.rt, outer, "go", user_token=w.person)
        assert res.final_output == "outer done"
        root, o, i = first(w, "workflow"), first(w, "agent", label="outer"), first(w, "agent", label="inner")
        assert o["parent_exec_id"] == root["exec_id"]
        t = first(w, "tool", tool="inner")
        assert i["parent_exec_id"] == t["exec_id"]  # the nested run's ToolContext carries the calling tool call id
        assert t["parent_exec_id"] == o["exec_id"]
        assert phases(w, i["exec_id"]) == ["started", "succeeded"]
        accepted(w)


# ---- guardrails ----

def test_a_tripped_input_guardrail_is_a_denied_step_and_the_run_fails_refused():
    sc = SCENARIOS["plain"]

    @input_guardrail
    async def block(ctx, agent, input):
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    with World(sc) as w:
        agent = Agent(name="guarded", model=_crafted_model(w, ["never"]), input_guardrails=[block])
        govern_agent(w.rt, agent)
        with pytest.raises(InputGuardrailTripwireTriggered):
            cc_runner.run_sync(w.rt, agent, "go", user_token=w.person)
        den = first(w, "custom", "denied")
        assert den["label"] == "input guardrail"
        root = first(w, "workflow")
        assert [(e["phase"], e.get("error_class")) for e in execs(w) if e["exec_id"] == root["exec_id"]] == [
            ("started", None), ("failed", "refused")]
        accepted(w)


# ---- identity, hooks, isolation ----

def test_concurrent_runs_keep_their_own_run_and_tree():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        def build(name):
            return govern_agent(w.rt, Agent(name=name, model=_crafted_model(w, [[("search_docs", {"q": name})], "ok"]),
                                            tools=[fn_tool(w, "search_docs", sc)]))

        async def both():
            return await asyncio.gather(*(cc_runner.run(w.rt, build(n), "go", user_token=w.person) for n in ("p", "q")))

        asyncio.run(both())
        roots = of(w, "workflow")
        assert len(roots) == 2 and roots[0]["run_id"] != roots[1]["run_id"]
        for r in roots:
            mine = [e for e in execs(w) if e["run_id"] == r["run_id"]]
            agent = next(e for e in mine if e["type"] == "agent" and e["phase"] == "started")
            tool = next(e for e in mine if e["type"] == "tool" and e["phase"] == "started")
            assert agent["parent_exec_id"] == r["exec_id"] and tool["parent_exec_id"] == agent["exec_id"]
            assert len({e["run_id"] for e in mine}) == 1
        accepted(w)


def test_the_developers_own_agent_hooks_still_run():
    sc = SCENARIOS["plain"]
    seen = []

    class Mine(AgentHooks):
        async def on_start(self, context, agent):
            seen.append("start")

        async def on_end(self, context, agent, output):
            seen.append("end")

    with World(sc) as w:
        agent = Agent(name="mine", model=_crafted_model(w, ["fine"]), hooks=Mine())
        govern_agent(w.rt, agent)
        govern_agent(w.rt, agent)  # idempotent: one wrapper, not two
        cc_runner.run_sync(w.rt, agent, "go", user_token=w.person)
        assert seen == ["start", "end"] and len(of(w, "agent")) == 1


def test_local_mode_is_unchanged():
    assert cc_runner.run_sync is not None
    agent = Agent(name="x")
    assert govern_agent(None, agent) is agent and agent.hooks is None


# ---- approvals (needs_approval interruptions and the RunState decisions) ----

def _approval_world(w, sc, n=2):
    calls = [("search_docs", {"q": str(i)}) for i in range(n)]
    model = _crafted_model(w, [calls, "done", "done", "done"])  # one reply per run: the first, then each resume
    return govern_agent(w.rt, Agent(name="a", model=model, tools=[fn_tool(w, "search_docs", sc, needs_approval=True)]))


@pytest.mark.parametrize("mode", ["run", "run_sync", "run_streamed"])
def test_a_call_waiting_for_approval_is_requested_then_approved_rejected_and_resumed_on_resume(mode):
    sc = SCENARIOS["tool_allowed"]

    def go(w, agent, inp):
        if mode == "run":
            return asyncio.run(cc_runner.run(w.rt, agent, inp, user_token=w.person))
        if mode == "run_sync":
            return cc_runner.run_sync(w.rt, agent, inp, user_token=w.person)

        async def main():
            r = cc_runner.run_streamed(w.rt, agent, inp, user_token=w.person)
            async for _ in r.stream_events():
                pass
            return r
        return asyncio.run(main())

    with World(sc) as w:
        agent = _approval_world(w, sc)
        res = go(w, agent, "go")
        reqs = of(w, "approval", "requested")
        n = len(res.interruptions)  # streamed mode talks to the scenario's fake provider: one call, not two
        assert n == (1 if mode == "run_streamed" else 2)
        assert len(reqs) == n and len({r["exec_id"] for r in reqs}) == n
        tools = of(w, "tool")
        assert {r["parent_exec_id"] for r in reqs} == {t["exec_id"] for t in tools}
        assert all(phases(w, t["exec_id"]) == ["started", "waiting"] for t in tools)  # not stuck started, never success
        assert phases(w, first(w, "workflow")["exec_id"])[-1] == "succeeded"
        state = res.to_state()
        state.approve(res.interruptions[0])
        if n > 1:
            state.reject(res.interruptions[1], rejection_message="not allowed")
        go(w, agent, state)
        by_call = {r["request_id"]: r for r in reqs}
        first_req = by_call[res.interruptions[0].call_id]
        assert phases(w, first_req["exec_id"]) == ["requested", "approved", "resumed"]
        if n > 1:
            assert phases(w, by_call[res.interruptions[1].call_id]["exec_id"]) == ["requested", "rejected"]
        assert w.executed == ["search_docs"]  # observed only: the SDK ran the approved call, nothing here decided
        count = len([e for e in execs(w) if e["type"] == "approval"])
        go(w, agent, state)  # the same decisions again: each is reported once
        assert len([e for e in execs(w) if e["type"] == "approval"]) == count == 3 + 2 * (n - 1)
        assert "not allowed" not in json.dumps(execs(w))
        accepted(w)  # basis observed, no decision_verified, the ingest takes all of it


def test_an_undecided_resume_reports_no_decision():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        agent = _approval_world(w, sc, 1)
        res = cc_runner.run_sync(w.rt, agent, "go", user_token=w.person)
        cc_runner.run_sync(w.rt, agent, res.to_state(), user_token=w.person)  # nobody decided
        assert not of(w, "approval", "approved") and not of(w, "approval", "rejected") and not of(w, "approval", "resumed")


# ---- failures the SDK turns into messages, and streams that do not finish ----

def test_a_custom_failure_error_function_message_is_a_failed_attempt_and_the_model_still_gets_it():
    sc = SCENARIOS["tool_allowed"]
    seen = []

    def custom(ctx, error):
        seen.append(type(error).__name__)
        return "sorry, that did not work"

    @agents.function_tool(failure_error_function=custom)
    def search_docs(q: str) -> str:
        """Search."""
        raise ConnectionError("db down")

    with World(sc) as w:
        agent = _crafted_agent(w, [("search_docs", {"q": "x"})], tools=[search_docs])
        res = cc_runner.run_sync(w.rt, agent, "go", user_token=w.person)
        assert res.final_output == "done" and seen == ["ConnectionError"]
        outs = [i.output for i in res.new_items if i.type == "tool_call_output_item"]
        assert outs == ["sorry, that did not work"]
        t = first(w, "tool")
        assert phases(w, t["exec_id"]) == ["started", "failed"]
        assert [e["error_class"] for e in execs(w) if e["exec_id"] == t["exec_id"] and e["phase"] == "failed"] == ["connection"]
        assert "sorry" not in json.dumps(execs(w)) and "db down" not in json.dumps(execs(w))
        accepted(w)


def test_an_async_custom_failure_function_and_a_tool_that_succeeds_are_both_right():
    sc = SCENARIOS["tool_allowed"]

    async def custom(ctx, error):
        return "async message"

    @agents.function_tool(failure_error_function=custom)
    def search_docs(q: str) -> str:
        """Search."""
        if q == "bad":
            raise ValueError("no")
        return "fine"

    with World(sc) as w:
        agent = _crafted_agent(w, [("search_docs", {"q": "bad"}), ("search_docs", {"q": "ok"})], tools=[search_docs])
        res = cc_runner.run_sync(w.rt, agent, "go", user_token=w.person)
        assert sorted(i.output for i in res.new_items if i.type == "tool_call_output_item") == ["async message", "fine"]
        ends = sorted(phases(w, t["exec_id"])[-1] for t in of(w, "tool"))
        assert ends == ["failed", "succeeded"]


def test_the_default_timeout_message_is_a_failure_not_a_success():
    sc = SCENARIOS["tool_allowed"]

    @agents.function_tool(timeout=0.05)
    async def search_docs(q: str) -> str:
        """Search."""
        await asyncio.sleep(5)
        return "late"

    with World(sc) as w:
        agent = _crafted_agent(w, [("search_docs", {"q": "x"})], tools=[search_docs])
        cc_runner.run_sync(w.rt, agent, "go", user_token=w.person)
        assert phases(w, first(w, "tool")["exec_id"])[-1] == "failed"


def _raising_tool():
    async def invoke(ctx, args):
        raise ConnectionError("db down")

    return FunctionTool(name="search_docs", description="d", params_json_schema=TOOLS["search_docs"]["parameters"],
                        on_invoke_tool=invoke, strict_json_schema=False)


def test_a_streamed_run_that_fails_ends_failed_not_incomplete():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        agent = _crafted_agent(w, [("search_docs", {"q": "x"})], tools=[_raising_tool()])

        async def main():
            r = cc_runner.run_streamed(w.rt, agent, "go", user_token=w.person)
            with pytest.raises(Exception):  # noqa: B017, PT011 - the SDK's wrapper
                async for _ in r.stream_events():
                    pass

        asyncio.run(main())
        assert phases(w, first(w, "workflow")["exec_id"])[-1] == "failed"
        assert phases(w, first(w, "agent")["exec_id"])[-1] == "failed"
        assert phases(w, first(w, "tool")["exec_id"])[-1] == "failed"
        assert not of(w, "workflow", "incomplete") and not of(w, "agent", "incomplete")
        assert "db down" not in json.dumps(execs(w))
        accepted(w)


def test_a_streamed_run_nobody_iterates_still_ends_failed_when_its_run_loop_fails():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        agent = _crafted_agent(w, [("search_docs", {"q": "x"})], tools=[_raising_tool()])

        async def main():
            cc_runner.run_streamed(w.rt, agent, "go", user_token=w.person)
            await asyncio.sleep(0.5)  # the stream is abandoned: no one reads stream_events()

        asyncio.run(main())
        assert phases(w, first(w, "workflow")["exec_id"])[-1] == "failed"


def test_a_cancelled_streamed_run_ends_cancelled():
    sc = SCENARIOS["tool_allowed"]

    async def slow(ctx, args):
        await asyncio.sleep(30)
        return "x"

    tool = FunctionTool(name="search_docs", description="d", params_json_schema=TOOLS["search_docs"]["parameters"],
                        on_invoke_tool=slow, strict_json_schema=False)
    with World(sc) as w:
        agent = _crafted_agent(w, [("search_docs", {"q": "x"})], tools=[tool])

        async def main():
            r = cc_runner.run_streamed(w.rt, agent, "go", user_token=w.person)
            await asyncio.sleep(0.3)
            r.cancel()
            async for _ in r.stream_events():
                pass

        asyncio.run(main())
        assert phases(w, first(w, "workflow")["exec_id"])[-1] == "cancelled"
        assert phases(w, first(w, "tool")["exec_id"])[-1] == "cancelled"
        accepted(w)
