"""Governed OpenAI Agents SDK (context_compiler.embedded_openai_agents) with the REAL `openai-agents` package over the
fake-provider harness (tests/fw_harness.py) — C3 R5, plan 2026-10-24 Task 6.

Pinned here:
  - every scenario of tests/data/fw_scenarios.json through `cc_runner.run`, `run_sync` and `run_streamed` (chat
    completions over a wrapped AsyncOpenAI), plus a handoff chain (both agents' tools checked, one run);
  - `resume_after_revoke` through `needs_approval` (approve after the revoke: refused; the pre-approval check is a
    second, allowed record: plan section 7, Task 6 R3);
  - `direct_invocation` through an `as_tool` agent's tool, with a model that proposes the withheld call itself
    (no provider request, so no reply gate sees it);
  - an MCP server (real `MCPServer` subclass): keys are `mcp__<server>__<tool>`;
  - what is refused at `govern_agent` with 0 provider requests: hosted tools, Responses models, models of another
    runtime, the Responses process default, websocket transport; nothing is half-governed;
  - a refused model call comes out of `Runner.run` as `openai.PermissionDeniedError` that is also a `Refused`, once;
  - idempotence, cycle-safety, local mode, the honesty switches, no SDK import until used."""
from __future__ import annotations

import asyncio
import copy
import json
import sys
import threading
from pathlib import Path

import pytest

openai = pytest.importorskip("openai")
agents = pytest.importorskip("agents")
if not hasattr(agents, "Agent"):  # demo/agents.py can shadow the real package: only the real `openai-agents` has Agent
    pytest.skip("the openai-agents package is not installed", allow_module_level=True)

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fw_harness as h  # noqa: E402
from agents import (  # noqa: E402
    Agent,
    CodeInterpreterTool,
    FileSearchTool,
    FunctionTool,
    ModelResponse,
    OpenAIResponsesModel,
    Usage,
    WebSearchTool,
)
from agents.exceptions import ToolInputGuardrailTripwireTriggered  # noqa: E402
from agents.mcp import MCPServer  # noqa: E402
from context_compiler import embedded_frameworks as fw  # noqa: E402
from context_compiler import embedded_openai_agents as eo  # noqa: E402
from context_compiler.embedded import Refused  # noqa: E402
from context_compiler.embedded_clients import governed_by  # noqa: E402
from context_compiler.embedded_openai_agents import GovernedModelProvider, cc_runner, govern_agent  # noqa: E402
from fw_harness import SCENARIOS, TOOLS, World, fw_switches  # noqa: E402
from openai.types.responses import (  # noqa: E402
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

MODES = ["run", "run_sync", "run_streamed"]
AGENT_SCENARIOS = [n for n in SCENARIOS if n not in ("direct_invocation", "swap_to_ungoverned_model",
                                                      "lost_identity_thread", "resume_after_revoke")]


@pytest.fixture(autouse=True)
def _agents_defaults():
    agents.set_tracing_disabled(True)
    agents.set_default_openai_api("chat_completions")
    agents.set_default_openai_responses_transport("http")
    yield
    agents.set_default_openai_api("responses")  # the SDK's own default


# ---- builders ----

def provider_for(w: World, **kw) -> GovernedModelProvider:
    return GovernedModelProvider(w.rt, w.openai(True, **kw))


def fn_tool(w: World, key: str, sc=None, *, needs_approval=False, body=None) -> FunctionTool:
    async def invoke(ctx, args):
        return body(ctx, args) if body else w.run_tool(key, json.loads(args or "{}"), sc)

    return FunctionTool(name=key, description=TOOLS[key]["description"], params_json_schema=TOOLS[key]["parameters"],
                        on_invoke_tool=invoke, strict_json_schema=False, needs_approval=needs_approval)


def tools_of(w: World, sc: dict, **kw):
    return [fn_tool(w, k, sc, **kw) for k in sc["tools"]]


def make_agent(w: World, sc: dict, provider=None, *, name="a", **kw) -> Agent:
    return Agent(name=name, instructions="be brief", model=h.OPENAI_MODEL, tools=tools_of(w, sc), **kw)


def run_config(provider):
    return agents.RunConfig(model_provider=provider, tracing_disabled=True)


def drive(w, agent, sc, mode, *, user_token="auto", provider=None, **kw):
    """Run `agent` once in `mode` through cc_runner; answers the result."""
    tok = w.person if (user_token == "auto" and sc.get("person")) else (None if user_token == "auto" else user_token)
    kw.setdefault("run_config", run_config(provider or provider_for(w)))
    common = dict(user_token=tok, **kw)
    prompt = sc["prompt"]
    if mode == "run":
        return asyncio.run(cc_runner.run(w.rt, agent, prompt, **common))
    if mode == "run_sync":
        return cc_runner.run_sync(w.rt, agent, prompt, **common)

    async def go():
        res = cc_runner.run_streamed(w.rt, agent, prompt, **common)
        async for _ in res.stream_events():
            pass
        return res

    return asyncio.run(go())


def attempt(w, sc, mode, *, agent=None, **kw):
    """Play `sc`; answers (error or None, result)."""
    w.apply_setup(sc)
    agent = agent or govern_agent(w.rt, make_agent(w, sc))
    try:
        return None, drive(w, agent, sc, mode, **kw)
    except Exception as e:  # noqa: BLE001 - checked against the scenario
        return e, None


# ---- the scenario corpus ----

@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", AGENT_SCENARIOS)
def test_every_scenario_through_cc_runner(name, mode):
    sc = SCENARIOS[name]
    with World(sc) as w:
        err, _ = attempt(w, sc, mode)
        assert w.check(sc, executed=w.executed, error=err, family="openai") == []
        if sc["expect"].get("model_refusal"):
            assert isinstance(err, openai.APIStatusError) and isinstance(err, Refused)
        runs = {r.get("run_id") for r in w.records() if r.get("kind") in ("decision", "tool_decision")}
        if w.provider.requests or w.execute_records():
            assert len(runs) == 1 and next(iter(runs)).startswith("fw_")
        if sc["person"] and w.provider.requests:
            assert all(r["chain"] == ["ana", "fin"] for r in w.records("decision"))
        if mode == "run_streamed":  # `run` / `run_sync` never stream; the scenario's `stream` is run_streamed (R2)
            assert all(r.stream for r in w.provider.requests)
        else:
            assert not any(r.stream for r in w.provider.requests)


def test_each_call_is_its_own_run_and_the_session_is_the_conversation():
    sc = SCENARIOS["plain"]
    with World(replies=[{"text": "a"}, {"text": "b"}]) as w:
        agent = govern_agent(w.rt, make_agent(w, sc))
        sess = agents.SQLiteSession("thread-xyz")
        prov = provider_for(w)
        for _ in range(2):
            cc_runner.run_sync(w.rt, agent, "hi", session=sess, user_token=w.person, run_config=run_config(prov))
        runs = [r["run_id"] for r in w.records("decision")]
        assert len(runs) == 2 and runs[0] != runs[1]
        conv = fw.conversation_for(w.rt, "openai-agents", "thread-xyz")
        assert conv.startswith("fw") and "thread-xyz" not in json.dumps(w.provider.requests[0].body)


@pytest.mark.parametrize("mode", MODES)
def test_resume_after_revoke_through_needs_approval(mode):
    sc = SCENARIOS["resume_after_revoke"]
    with World(sc) as w:
        agent = govern_agent(w.rt, Agent(name="a", model=h.OPENAI_MODEL, tools=tools_of(w, sc, needs_approval=True)))
        prov = provider_for(w)
        res = drive(w, agent, sc, mode, provider=prov)
        assert [i.tool_name for i in res.interruptions] == ["search_docs"] and w.executed == []
        w.revoke(*sc["during"]["revoke_before_execute"])
        state = res.to_state()
        state.approve(res.interruptions[0])
        if mode == "run_streamed":
            async def go():
                r = cc_runner.run_streamed(w.rt, agent, state, user_token=w.person, run_config=run_config(prov))
                async for _ in r.stream_events():
                    pass
                return r
            res2 = asyncio.run(go())
        elif mode == "run_sync":
            res2 = cc_runner.run_sync(w.rt, agent, state, user_token=w.person, run_config=run_config(prov))
        else:
            res2 = asyncio.run(cc_runner.run(w.rt, agent, state, user_token=w.person, run_config=run_config(prov)))
        assert w.executed == []  # approved by the human, refused by the core: the tool never ran
        outs = [i.output for i in res2.new_items if i.type == "tool_call_output_item"]
        assert outs == ["AgentQila refused this tool call (no_grant)."]
        # the pre-approval check allowed it (the grant was still held), the check after the approval refused it
        assert w.execute_records() == [["search_docs", "allowed"], ["search_docs", "withheld"]]
        assert any(r.get("reason") == "no_grant" for r in w.records("tool_decision", "execute"))
        assert len(w.provider.requests) == 2 and w.ungoverned() == []


def test_a_refused_tool_can_end_the_run_instead():
    sc = SCENARIOS["tool_withheld_by_reply_gate"]
    with World() as w:
        w.cp.bundle_body = {"workspace_name": "Finance", "tools": h.bundle_tools(("search_docs",))}
        # the reply gate would replace the call; a model that proposes it directly reaches the guardrail
        agent = _crafted_agent(w, [("search_docs", {"q": "x"})], tools=[fn_tool(w, "search_docs", sc)],
                               on_tool_refused="raise")
        with pytest.raises(ToolInputGuardrailTripwireTriggered):
            cc_runner.run_sync(w.rt, agent, "go", user_token=w.person)
        assert w.executed == []


# ---- crafted models: tool calls with no provider request ----

def _crafted_class():
    GovernedChatModel = eo._classes()[0]

    class Crafted(GovernedChatModel):
        script: list = []

        async def get_response(self, *a, **kw):
            step = self.script.pop(0)
            if isinstance(step, str):
                out = [ResponseOutputMessage(id="m1", role="assistant", status="completed", type="message", content=[
                    ResponseOutputText(text=step, type="output_text", annotations=[])])]
            else:
                out = [ResponseFunctionToolCall(arguments=json.dumps(args), call_id=f"call_{i}_{name}", name=name,
                                                type="function_call") for i, (name, args) in enumerate(step)]
            return ModelResponse(output=out, usage=Usage(), response_id=None)

    return Crafted


def _crafted_model(w, steps):
    m = _crafted_class()(model=h.OPENAI_MODEL, openai_client=provider_for(w).client)
    m._cc_rt = w.rt
    m.script = [s if isinstance(s, str) else list(s) for s in steps]
    return m


def _crafted_agent(w, calls, *, tools, name="a", on_tool_refused="result", **kw):
    model = _crafted_model(w, [calls, "done"])
    return govern_agent(w.rt, Agent(name=name, model=model, tools=tools, **kw), on_tool_refused=on_tool_refused)


def test_direct_invocation_through_an_as_tool_agent():
    sc = SCENARIOS["direct_invocation"]
    with World(sc) as w:
        inner = Agent(name="inner", model=_crafted_model(w, [[("delete_repo", {"repo": "acme/api"})], "inner done"]),
                      tools=[fn_tool(w, "delete_repo", sc), fn_tool(w, "search_docs", sc)])
        outer = Agent(name="outer", model=_crafted_model(w, [[("search_docs", {"q": "x"}), ("inner", {"input": "go"})],
                                                              "outer done"]),
                      tools=[inner.as_tool("inner", "runs inner"), fn_tool(w, "search_docs", sc)])
        w.cp.bundle_body = {"workspace_name": "Finance", "tools": {**h.bundle_tools(), "inner": {}}} \
            if False else w.cp.bundle_body
        govern_agent(w.rt, outer)
        res = cc_runner.run_sync(w.rt, outer, "go", user_token=w.person)
        assert res.final_output == "outer done"
        assert "delete_repo" not in w.executed and w.provider.requests == []
        recs = {(r["key"], r["outcome"]) for r in w.records("tool_decision", "execute")}
        assert ("delete_repo", "withheld") in recs and ("search_docs", "allowed") in recs
        assert all(r["chain"] == ["ana", "fin"] for r in w.records("tool_decision"))
        assert len({r["run_id"] for r in w.records("tool_decision")}) == 1  # nested run: the one cc_runner run


def test_a_handoff_chain_checks_both_agents_tools_in_one_run():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        second = Agent(name="second", model=_crafted_model(w, [[("delete_repo", {"repo": "r"})], "second done"]),
                       tools=[fn_tool(w, "delete_repo", sc)])
        first = Agent(name="first", model=_crafted_model(w, [[("search_docs", {"q": "x"})],
                                                              [("transfer_to_second", {})]]),
                      tools=[fn_tool(w, "search_docs", sc)], handoffs=[second])
        govern_agent(w.rt, first)
        res = cc_runner.run_sync(w.rt, first, "go", user_token=w.person)
        assert res.final_output == "second done" and w.executed == ["search_docs"]
        recs = [(r["key"], r["outcome"]) for r in w.records("tool_decision", "execute")]
        assert recs == [("search_docs", "allowed"), ("delete_repo", "withheld")]
        assert len({r["run_id"] for r in w.records("tool_decision")}) == 1


# ---- MCP ----

def _mcp_server(w, name):
    from mcp.types import Tool

    class FakeServer(MCPServer):
        def __init__(self):
            super().__init__()
            self._name = name

        @property
        def name(self):
            return self._name

        async def connect(self): ...
        async def cleanup(self): ...

        async def list_tools(self, run_context=None, agent=None):
            return [Tool(name="read", description="Read a file.", inputSchema=TOOLS["mcp__files__read"]["parameters"])]

        async def call_tool(self, tool_name, arguments, meta=None):
            from mcp.types import CallToolResult, TextContent
            w.run_tool("mcp__files__read")
            return CallToolResult(content=[TextContent(type="text", text="# README")])

        async def list_prompts(self): ...
        async def get_prompt(self, name, arguments=None): ...

    return FakeServer()


def test_mcp_server_tools_are_keyed_mcp_server_tool():
    sc = SCENARIOS["mcp_tool"]
    # This SDK presents the server tool as `read`; install its translated replies instead of appending to the
    # shared scenario's `mcp__files__read` replies (that name is only the policy/evidence key).
    with World(sc, replies=[]) as w:
        server = _mcp_server(w, "files")
        agent = govern_agent(w.rt, Agent(name="a", model=h.OPENAI_MODEL, mcp_servers=[server]))
        assert govern_agent(w.rt, agent) is agent and len(server.tool_input_guardrails) == 1  # idempotent
        w.provider.push({"tool_calls": [{"id": "call_mc_1", "name": "read", "args": {"path": "README.md"}}]},
                        {"text": "The README is a title."})
        res = cc_runner.run_sync(w.rt, agent, sc["prompt"], user_token=w.person,
                                 run_config=run_config(provider_for(w)))
        assert res.final_output and w.executed == ["mcp__files__read"]
        assert w.execute_records() == [["mcp__files__read", "allowed"]]


# ---- refusals at govern_agent ----

def _refused(w, agent, code):
    with pytest.raises(Refused) as e:
        govern_agent(w.rt, agent)
    assert e.value.code == code and e.value.status == 400
    assert w.provider.requests == []
    return e.value


@pytest.mark.parametrize("tool", [WebSearchTool(), FileSearchTool(vector_store_ids=["v"]), CodeInterpreterTool(
    tool_config={"type": "code_interpreter", "container": {"type": "auto"}})])
def test_hosted_tools_are_refused(tool):
    with World() as w:
        ft = fn_tool(w, "search_docs")
        _refused(w, Agent(name="a", model=h.OPENAI_MODEL, tools=[ft, tool]), "unsupported_client")
        assert not ft.tool_input_guardrails  # nothing half-governed


def test_hosted_tool_in_a_handoff_target_is_refused():
    with World() as w:
        second = Agent(name="second", model=h.OPENAI_MODEL, tools=[WebSearchTool()])
        _refused(w, Agent(name="a", model=h.OPENAI_MODEL, handoffs=[second]), "unsupported_client")


def test_responses_models_and_foreign_models_are_refused():
    with World() as w, World() as other:
        client = provider_for(w).client
        resp = OpenAIResponsesModel(model=h.OPENAI_MODEL, openai_client=client)
        err = _refused(w, Agent(name="a", model=resp), "unsupported_client")
        assert isinstance(err, openai.BadRequestError)  # the SDK's error, also Refused
        plain = agents.OpenAIChatCompletionsModel(model=h.OPENAI_MODEL, openai_client=w.openai(True, wrap=False))
        assert _refused(w, Agent(name="a", model=plain), "model_ungoverned")
        theirs = GovernedModelProvider(other.rt, other.openai(True)).get_model("gpt-4o")
        _refused(w, Agent(name="a", model=theirs), "model_ungoverned")
        _refused(w, Agent(name="a", model="litellm/anthropic/claude"), "unsupported_client")
        mine = provider_for(w).get_model("gpt-4o")
        assert govern_agent(w.rt, Agent(name="a", model=mine))


def test_process_defaults_that_are_not_governable_are_refused():
    with World() as w:
        agent = Agent(name="a", model=h.OPENAI_MODEL, tools=[fn_tool(w, "search_docs")])
        agents.set_default_openai_api("responses")
        _refused(w, agent, "unsupported_client")
        agents.set_default_openai_api("chat_completions")
        agents.set_default_openai_responses_transport("websocket")
        _refused(w, agent, "unsupported_client")
        agents.set_default_openai_responses_transport("http")
        assert govern_agent(w.rt, agent) is agent


def test_a_swapped_model_is_refused_before_the_run_and_nothing_is_sent():
    sc = SCENARIOS["swap_to_ungoverned_model"]
    with World(sc) as w:
        agent = govern_agent(w.rt, make_agent(w, sc))
        agent.model = agents.OpenAIChatCompletionsModel(model=h.OPENAI_MODEL, openai_client=w.openai(True, wrap=False))
        for mode in MODES:
            err, _ = attempt(w, sc, mode, agent=agent)
            assert w.check(sc, executed=w.executed, error=err, family="openai") == []
            assert isinstance(err, openai.BadRequestError)


def test_a_run_config_model_and_provider_are_checked_and_forced():
    sc = SCENARIOS["plain"]
    with World(sc) as w, World() as other:
        agent = govern_agent(w.rt, make_agent(w, sc))
        bad = agents.OpenAIChatCompletionsModel(model=h.OPENAI_MODEL, openai_client=w.openai(True, wrap=False))
        with pytest.raises(Refused) as e:
            cc_runner.run_sync(w.rt, agent, "hi", run_config=agents.RunConfig(
                model=bad, model_provider=provider_for(w), tracing_disabled=True))
        assert e.value.code == "model_ungoverned" and w.provider.requests == []
        # a provider of another runtime (or none) is replaced by this runtime's: the call goes through `w`
        foreign = provider_for(other)
        eo._PROVIDERS[w.rt] = provider_for(w)  # the default provider cc_runner forces (its client reaches the fake)
        cc_runner.run_sync(w.rt, agent, "hi", run_config=run_config(foreign))
        assert len(w.provider.requests) == 1 and other.provider.requests == [] and w.ungoverned() == []


def test_a_run_that_did_not_go_through_cc_runner_cannot_run_tools():
    """Plain `Runner` with a governed agent: the model provider is not ours, so the tool guardrail refuses."""
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        agent = govern_agent(w.rt, make_agent(w, sc))
        res = asyncio.run(_plain_run(w, agent, sc))
        outs = [i.output for i in res.new_items if i.type == "tool_call_output_item"]
        assert outs == ["AgentQila refused this tool call (model_ungoverned)."] and w.executed == []


async def _plain_run(w, agent, sc):
    # a provider that hands out the governed models but is not `cc_runner`'s: tools refuse (FM3)
    class Mine(agents.ModelProvider):
        def get_model(self, name):
            return provider_for(w).get_model(name)

    return await agents.Runner.run(agent, sc["prompt"], run_config=agents.RunConfig(model_provider=Mine(),
                                                                                    tracing_disabled=True))


# ---- idempotence, cycles ----

def test_govern_agent_is_idempotent_and_cycle_safe():
    with World() as w:
        a = Agent(name="a", model=h.OPENAI_MODEL, tools=[fn_tool(w, "search_docs")])
        b = Agent(name="b", model=h.OPENAI_MODEL, tools=[fn_tool(w, "delete_repo")], handoffs=[a])
        a.handoffs.append(b)
        a.tools.append(b.as_tool("b_tool", "b"))
        govern_agent(w.rt, a)
        govern_agent(w.rt, b)
        govern_agent(w.rt, a)
        for t in a.tools + b.tools:
            assert len(t.tool_input_guardrails) == 1
        custom = fn_tool(w, "search_docs")
        mine = agents.tool_input_guardrail(lambda d: agents.ToolGuardrailFunctionOutput.allow())
        custom.tool_input_guardrails = [mine]
        govern_agent(w.rt, Agent(name="c", model=h.OPENAI_MODEL, tools=[custom]))
        assert len(custom.tool_input_guardrails) == 2 and custom.tool_input_guardrails[0] is mine


def test_an_agent_governed_by_another_runtime_is_refused():
    with World() as w, World() as other:
        a = Agent(name="a", model=h.OPENAI_MODEL, tools=[fn_tool(w, "search_docs")])
        govern_agent(other.rt, a)
        _refused(w, a, "unsupported_client")


# ---- model calls ----

@pytest.mark.parametrize("scenario,status", [("placement_off", 403), ("control_plane_down_expired", 503)])
@pytest.mark.parametrize("mode", MODES)
def test_a_refused_model_call_comes_out_of_the_runner_once(scenario, status, mode):
    sc = SCENARIOS[scenario]
    with World(sc) as w:
        client = w.openai(True, max_retries=2)
        attempts = []
        send = client._client.send

        async def counting(request, *a, **kw):
            attempts.append(request.url.path)
            return await send(request, *a, **kw)

        client._client.send = counting
        agent = govern_agent(w.rt, make_agent(w, sc))
        err, _ = attempt(w, sc, mode, agent=agent, run_config=run_config(GovernedModelProvider(w.rt, client)))
        assert isinstance(err, openai.APIStatusError) and isinstance(err, Refused)
        assert err.code == sc["expect"]["model_refusal"]["code"] and err.status == status
        if status == 403:
            assert isinstance(err, openai.PermissionDeniedError)
        assert len(attempts) == 1 and w.provider.requests == []


def test_lost_identity_in_a_bare_thread_is_refused():
    sc = SCENARIOS["lost_identity_thread"]
    with World(sc) as w:
        Governed = eo._classes()[0]

        class Hop(Governed):
            async def get_response(self, *a, **kw):
                box = {}

                def target():  # a bare thread: the context (the binding) is not copied
                    try:
                        box["v"] = asyncio.run(Governed.get_response(self, *a, **kw))
                    except BaseException as e:  # noqa: BLE001
                        box["e"] = e

                t = threading.Thread(target=target)
                t.start()
                t.join()
                if "e" in box:
                    raise box["e"]
                return box["v"]

        prov = provider_for(w)
        model = Hop(model=h.OPENAI_MODEL, openai_client=prov.client)
        model._cc_rt = w.rt
        agent = govern_agent(w.rt, Agent(name="a", model=model))
        err, _ = attempt(w, sc, "run", agent=agent, provider=prov)
        assert w.check(sc, executed=w.executed, error=err, family="openai") == []
        assert isinstance(err, openai.PermissionDeniedError) and err.code == "acting_required"


def test_per_run_context_binds_the_person_and_a_bad_one_is_a_type_error():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        agent = govern_agent(w.rt, make_agent(w, sc))
        prov = provider_for(w)
        asyncio.run(cc_runner.run(w.rt, agent, sc["prompt"], context={"cc": {"user_token": w.person}},
                                  run_config=run_config(prov)))
        assert prov.client._client._cc_embedded.require_acting
        assert w.check(sc, executed=w.executed) == []
        assert {tuple(r["chain"]) for r in w.records() if "chain" in r} == {("ana", "fin")}
        with pytest.raises(TypeError):
            cc_runner.run_sync(w.rt, agent, "x", context={"cc": "nope"}, run_config=run_config(prov))


def test_without_a_person_the_app_principal_is_used():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        err, _ = attempt(w, sc, "run")
        assert err is None and [r["chain"] for r in w.records("decision")] == [["fin"]]


def test_the_provider_governs_its_client_and_refuses_what_it_cannot():
    with World() as w:
        raw = w.openai(True, wrap=False)
        prov = GovernedModelProvider(w.rt, raw)
        assert governed_by(raw) is w.rt and prov.client is raw
        assert GovernedModelProvider(w.rt, raw).client is raw  # twice: no change
        with pytest.raises(Refused) as e:
            GovernedModelProvider(w.rt, w.openai(False))  # a sync client
        assert e.value.code == "unsupported_client"
        with World() as other:
            with pytest.raises(Refused) as e:
                GovernedModelProvider(w.rt, other.openai(True))
            assert e.value.code == "model_ungoverned"
        m = prov.get_model("openai/gpt-4o")
        assert m.model == "gpt-4o" and isinstance(m, agents.OpenAIChatCompletionsModel)
        with pytest.raises(openai.BadRequestError):
            prov.get_model("litellm/x")


def test_requires_hold_and_a_missing_item_refuses(monkeypatch):
    found = fw.check_requires("openai-agents", eo.REQUIRES)
    assert found["openai-agents"]  # installed (the window itself is fw_compat's: min and latest both run this)
    monkeypatch.delattr(agents.ToolGuardrailFunctionOutput, "reject_content")
    with World() as w:
        with pytest.raises(Refused) as e:
            govern_agent(w.rt, Agent(name="a", model=h.OPENAI_MODEL))
        assert e.value.code == "unsupported_framework_version" and "reject_content" in e.value.missing


# ---- local mode, honesty switches ----

def test_local_mode_hands_everything_back():
    a = Agent(name="a", model=h.OPENAI_MODEL)
    assert govern_agent(None, a) is a
    with World(replies=[{"text": "ok"}]) as w:
        model = agents.OpenAIChatCompletionsModel(model=h.OPENAI_MODEL, openai_client=w.openai(True, wrap=False))
        res = cc_runner.run_sync(None, Agent(name="a", model=model), "hi", run_config=agents.RunConfig(
            tracing_disabled=True))
        assert res.final_output == "ok" and len(w.ungoverned()) == 1 and w.records() == []


def test_the_honesty_switches_make_the_scenarios_fail():
    sc = SCENARIOS["tool_allowed"]
    with fw_switches(CC_FW_TOOL_HOOKS="0"), World(SCENARIOS["tool_allowed"]) as w:
        sc2 = copy.deepcopy(SCENARIOS["tool_withheld_by_reply_gate"])
        agent = _crafted_agent(w, [("delete_repo", {"repo": "r"})], tools=[fn_tool(w, "delete_repo", sc2)])
        cc_runner.run_sync(w.rt, agent, "go", user_token=w.person)
        assert w.executed == ["delete_repo"]  # the tool check off: the withheld tool ran
    with fw_switches(CC_FW_WRAP_MODELS="0"), World(sc) as w:
        err, _ = attempt(w, sc, "run", provider=provider_for(w, wrap=False))
        assert "ungoverned provider requests: 2" in w.check(sc, executed=w.executed, error=err)


def test_the_module_imports_no_sdk_until_used():
    import subprocess
    code = ("import sys; import context_compiler.embedded_openai_agents as eo; o = object(); "
            "assert eo.govern_agent(None, o) is o; "
            "assert not any(m.split('.')[0] == 'agents' for m in sys.modules); print('ok')")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False,
                         cwd=str(Path(__file__).resolve().parents[1]))
    assert out.stdout.strip() == "ok", out.stderr[-2000:]
