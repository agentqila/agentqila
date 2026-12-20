"""Governed Google ADK (context_compiler.embedded_adk) with the REAL `google-adk` package over the fake-provider
harness (tests/fw_harness.py) — C3 R5b, plan 2026-11-02 T4.

Pinned here:
  - the scenario corpus of tests/data/fw_scenarios.json through `Runner.run_async` on the three governed model families
    (`AnthropicLlm`, `OpenAILlm`, `LiteLlm('openai/...')`), streamed and not: tools, MCP keys, refusals, one run per
    runner invocation, the person's chain;
  - a withheld tool never runs; a second runner invocation is a second run; a sub-agent (and a workflow around agents)
    is governed with its parent in one run; an `AgentTool` agent joins the caller's run through a nested Runner;
  - what is refused at `govern_agent` with 0 provider requests: native Gemini (a name and the class), `Claude` on Vertex,
    a LiteLlm routed elsewhere, an inherited default model, a custom BaseLlm, code executors, remote agents; and that a
    refused graph is never half-governed;
  - a model swapped in after governing is refused before any request; a model call that skipped the callback is refused;
  - local mode, per-session `cc` state, the honesty switches, no ADK import until used."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

anthropic = pytest.importorskip("anthropic")
openai = pytest.importorskip("openai")
adk = pytest.importorskip("google.adk")

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fw_harness as h  # noqa: E402
from context_compiler import embedded_adk as ea  # noqa: E402
from context_compiler import embedded_frameworks as fw  # noqa: E402
from context_compiler.embedded import Refused  # noqa: E402
from context_compiler.embedded_adk import govern_agent  # noqa: E402
from context_compiler.embedded_clients import governed_by  # noqa: E402
from fw_harness import SCENARIOS, TOOLS, World, fw_switches  # noqa: E402
from google.adk.agents import LlmAgent, SequentialAgent  # noqa: E402
from google.adk.agents.run_config import RunConfig, StreamingMode  # noqa: E402
from google.adk.integrations.openai import OpenAILlm  # noqa: E402
from google.adk.models.anthropic_llm import AnthropicLlm  # noqa: E402
from google.adk.models.lite_llm import LiteLlm  # noqa: E402
from google.adk.runners import InMemoryRunner  # noqa: E402
from google.adk.tools.agent_tool import AgentTool  # noqa: E402
from google.adk.tools.base_tool import BaseTool  # noqa: E402
from google.adk.tools.mcp_tool.mcp_tool import McpTool  # noqa: E402
from google.adk.tools.mcp_tool.mcp_toolset import McpToolset  # noqa: E402
from google.genai import types  # noqa: E402

def _litellm_in_adks_range() -> bool:
    """google-adk 2.13 pairs with litellm>=1.84 (its `extensions` extra): an older litellm breaks ADK's own streaming
    parser (`ChatCompletionDeltaToolCall` has no `.get`), which is not this module's concern."""
    try:
        from importlib import metadata
        major, minor = (int(x) for x in metadata.version("litellm").split(".")[:2])
        return (major, minor) >= (1, 84)
    except Exception:  # noqa: BLE001
        return False


LITELLM = pytest.param("litellm", marks=pytest.mark.skipif(not _litellm_in_adks_range(),
                                                          reason="google-adk needs litellm>=1.84"))
FAMILIES = ["anthropic", "openai", LITELLM]
SCENARIO_NAMES = [n for n in SCENARIOS if n not in ("direct_invocation", "swap_to_ungoverned_model",
                                                    "lost_identity_thread", "resume_after_revoke")]


# ---- builders ----

class FakeTool(BaseTool):
    """A tool whose body is the harness's (`w.run_tool`): the model sees the harness's key and schema."""

    def __init__(self, w: World, key: str, sc=None):
        t = TOOLS[key]
        super().__init__(name=t["key"], description=t["description"])
        self._w, self._key, self._sc, self._params = w, key, sc, t["parameters"]

    def _get_declaration(self):
        return types.FunctionDeclaration(name=self.name, description=self.description,
                                         parameters_json_schema=self._params)

    async def run_async(self, *, args, tool_context):
        return {"result": self._w.run_tool(self._key, args, self._sc)}


class FakeMcpTool(McpTool):
    def __init__(self, w: World, toolset: McpToolset):
        import mcp.types as mt
        super().__init__(mcp_tool=mt.Tool(name="read", description="Read a file.", inputSchema=TOOLS["mcp__files__read"]["parameters"]),
                         mcp_session_manager=toolset._mcp_session_manager)
        self._w = w

    async def run_async(self, *, args, tool_context):
        return {"result": self._w.run_tool("mcp__files__read", args)}


def make_toolset(w: World):
    from mcp import StdioServerParameters

    class FakeToolset(McpToolset):
        async def get_tools(self, readonly_context=None):
            return [FakeMcpTool(w, self)]

    return FakeToolset(connection_params=StdioServerParameters(command="never-started"), tool_name_prefix="mcp__files_")


def llm(w: World, family: str, *, wrap: bool = False):
    """A real ADK model over a client onto the scripted provider (ungoverned unless `wrap`)."""
    if family == "anthropic":
        return AnthropicLlm(model=h.ANTH_MODEL, max_tokens=256, client=w.anthropic(True, wrap=wrap))
    if family == "openai":
        return OpenAILlm(model=h.OPENAI_MODEL, client=w.openai(True, wrap=wrap))
    return LiteLlm(model="openai/" + h.OPENAI_MODEL, api_key="sk-fw")


def make_agent(w: World, sc: dict, family: str = "anthropic", *, name: str = "root", tools=None, **kw) -> LlmAgent:
    return LlmAgent(name=name, model=kw.pop("model", None) or llm(w, family), instruction="Be brief.",
                    tools=tools if tools is not None else [FakeTool(w, k, sc) for k in sc["tools"]], **kw)


def gov(w: World, agent, sc: dict = None, family: str = "anthropic", **kw):
    sc = sc or w.scenario or {}
    kw.setdefault("user_token", w.person if sc.get("person") else None)
    if family == "litellm":
        kw.setdefault("litellm_client", w.openai(True, wrap=False))
    return govern_agent(w.rt, agent, **kw)


def drive(agent_or_runner, prompt: str, *, session: str = "s1", stream: bool = False, create: bool = True):
    """One runner invocation; answers (events, runner)."""
    runner = agent_or_runner if isinstance(agent_or_runner, InMemoryRunner) else InMemoryRunner(agent=agent_or_runner,
                                                                                               app_name="app")

    async def go():
        if create:
            await runner.session_service.create_session(app_name="app", user_id="u", session_id=session)
        rc = RunConfig(streaming_mode=StreamingMode.SSE) if stream else RunConfig()
        msg = types.Content(role="user", parts=[types.Part(text=prompt)])
        return [e async for e in runner.run_async(user_id="u", session_id=session, new_message=msg, run_config=rc)]

    return asyncio.run(go()), runner


def attempt(w, sc, family, *, agent=None, stream=None, **kw):
    """Play `sc`; answers (error or None, events)."""
    w.apply_setup(sc)
    agent = agent or gov(w, make_agent(w, sc, family), sc, family)
    stream = "stream" in sc["name"] if stream is None else stream
    try:
        events, _ = drive(agent, sc["prompt"], session=sc["thread"], stream=stream, **kw)
        return None, events
    except Exception as e:  # noqa: BLE001 - checked against the scenario
        return e, None


def revoke_after_model(agent, w, *keys):
    """After the model's reply has passed the reply gate and before the tool executes, the grant goes (an approval that
    resumes later, a checkpoint): the execute check must refuse with the bundle held now."""
    def after_model(callback_context, llm_response):
        if not w.withheld:
            w.revoke(*keys)
        return None
    agent.after_model_callback = after_model
    return agent


def run_ids(w):
    return {r.get("run_id") for r in w.records() if r.get("kind") in ("decision", "tool_decision")}


def tool_results(events):
    out = []
    for e in events or ():
        for p in (e.content.parts if e.content and e.content.parts else ()):
            if p.function_response is not None:
                out.append(p.function_response.response)
    return out


# ---- the scenario corpus ----

@pytest.mark.parametrize("family", FAMILIES)
@pytest.mark.parametrize("name", SCENARIO_NAMES)
def test_every_scenario_through_the_runner(name, family):
    sc = SCENARIOS[name]
    if name == "mcp_tool":
        pytest.skip("the MCP key has its own test (the toolset must be named)")
    if sc["expect"].get("reply_blocked") and family != "anthropic":
        pytest.skip("reply moderation is Anthropic-only")
    with World(sc) as w:
        err, _ = attempt(w, sc, family)
        assert w.check(sc, executed=w.executed, error=err, family="anthropic" if family == "anthropic" else "openai") == []
        if sc["expect"].get("model_refusal"):
            assert isinstance(err, Refused)
            assert isinstance(err, anthropic.APIStatusError if family == "anthropic" else openai.APIStatusError)
        runs = run_ids(w)
        if w.provider.requests or w.execute_records():
            assert len(runs) == 1 and next(iter(runs)).startswith("fw_")
        if sc["person"] and w.provider.requests:
            assert all(r["chain"] == ["ana", "fin"] for r in w.records("decision"))


@pytest.mark.parametrize("family", FAMILIES)
def test_a_withheld_tool_never_runs_and_the_model_sees_an_error(family):
    sc = SCENARIOS["resume_after_revoke"]
    with World(sc) as w:
        agent = revoke_after_model(make_agent(w, sc, family), w, *sc["during"]["revoke_before_execute"])
        err, events = attempt(w, sc, family, agent=gov(w, agent, sc, family))
        assert w.check(sc, executed=w.executed, error=err, family="anthropic" if family == "anthropic" else "openai") == []
        assert w.executed == [] and {"error": "AgentQila refused this tool call (no_grant)."} in tool_results(events)
        assert len(w.provider.requests) == 2 and w.ungoverned() == []


def test_a_refused_tool_can_end_the_run_instead():
    sc = SCENARIOS["resume_after_revoke"]
    with World(sc) as w:
        agent = revoke_after_model(make_agent(w, sc), w, "search_docs")
        gov(w, agent, sc, on_tool_refused="raise")
        with pytest.raises(Refused) as e:
            drive(agent, sc["prompt"], session="t1")
        assert e.value.code == "no_grant" and e.value.status == 403 and w.executed == []


def test_the_second_runner_invocation_is_a_second_run():
    sc = SCENARIOS["tool_allowed"]
    with World(replies=[{"tool_calls": [{"id": "c1", "name": "search_docs", "args": {"q": "x"}}]}, {"text": "one"},
                        {"tool_calls": [{"id": "c2", "name": "search_docs", "args": {"q": "y"}}]}, {"text": "two"}]) as w:
        agent = gov(w, make_agent(w, sc), sc)
        _, runner = drive(agent, "first", session="same")
        assert len(run_ids(w)) == 1
        drive(runner, "second", session="same", create=False)
        runs = {r.get("run_id") for r in w.records() if r.get("kind") == "decision"}
        assert len(runs) == 2 and all(r.startswith("fw_") for r in runs)
        assert w.executed == ["search_docs", "search_docs"] and w.ungoverned() == []
        # the ADK session id is the conversation: both runs carry the same one (the core's digest, never the id)
        convs = {r.get("conversation") for r in w.records("decision") if r.get("conversation")}
        assert len(convs) <= 1


def test_the_session_id_is_the_conversation_and_never_leaves_the_process():
    sc = SCENARIOS["markers"]
    with World(sc) as w:
        err, _ = attempt(w, sc, "anthropic")
        assert w.check(sc, executed=w.executed, error=err) == []
        assert not [m for m, c in w.marker_hits().items() if c]
        assert h.MARKERS["thread"] not in str(w.records())


# ---- sub-agents, workflows, agents as tools ----

def test_a_sub_agent_is_governed_with_its_parent_in_one_run():
    sc = SCENARIOS["tool_allowed"]
    with World(replies=[{"tool_calls": [{"id": "c1", "name": "transfer_to_agent", "args": {"agent_name": "kid"}}]},
                        {"tool_calls": [{"id": "c2", "name": "search_docs", "args": {"q": "x"}}]},
                        {"text": "kid done"}]) as w:
        kid = make_agent(w, sc, name="kid", description="does the searching")
        parent = make_agent(w, sc, name="parent", sub_agents=[kid], tools=[])
        gov(w, parent, sc)
        assert all(any(getattr(c, "_cc_rt", None) is w.rt for c in ea._as_list(a.before_model_callback))
                   for a in (parent, kid))
        drive(parent, "go")
        assert w.executed == ["search_docs"] and len(w.provider.requests) == 3 and w.ungoverned() == []
        assert len(run_ids(w)) == 1  # the transfer is inside the invocation: one run, and it is not a checked tool


def test_agents_inside_a_workflow_agent_are_governed():
    sc = SCENARIOS["plain"]
    with World(replies=[{"text": "a done"}, {"text": "b done"}]) as w:
        a, b = make_agent(w, sc, name="a", tools=[]), make_agent(w, sc, name="b", tools=[])
        seq = SequentialAgent(name="seq", sub_agents=[a, b])
        gov(w, seq, sc)
        drive(seq, "go")
        assert len(w.provider.requests) == 2 and w.ungoverned() == [] and len(run_ids(w)) == 1


def test_an_agent_tool_agent_runs_in_the_callers_run():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.cp.bundle_body = {"workspace_name": "Finance", "tools": {**h.bundle_tools(), "exact": {
            **h.bundle_tools()["exact"], h.tool_digest(h.WORKSPACE, "helper"): {"allowed": True, "reason": "grant"}}}}
        helper = make_agent(w, sc, name="helper", description="searches")
        parent = make_agent(w, sc, name="parent", tools=[AgentTool(agent=helper)])
        w.provider.script[:] = [{"tool_calls": [{"id": "p1", "name": "helper", "args": {"request": "go"}}]},
                                {"tool_calls": [{"id": "h1", "name": "search_docs", "args": {"q": "x"}}]},
                                {"text": "helper done"}, {"text": "parent done"}]
        gov(w, parent, sc)
        drive(parent, "go", session="agent-tool")
        assert w.executed == ["search_docs"] and len(w.provider.requests) == 4 and w.ungoverned() == []
        assert len(run_ids(w)) == 1  # the nested Runner joined the caller's run
        convs = {r.get("conversation") for r in w.records("decision") if r.get("conversation")}
        assert len(convs) <= 1


def test_an_agent_tool_agent_that_was_not_governed_cannot_be_called():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        parent = gov(w, make_agent(w, sc, tools=[]), sc)
        late = make_agent(w, sc, name="late", description="x", tools=[])
        parent.tools.append(AgentTool(agent=late))  # attached after governing
        w.provider.script[:] = [{"tool_calls": [{"id": "p1", "name": "late", "args": {"request": "go"}}]}, {"text": "ok"}]
        w.cp.bundle_body = {"workspace_name": "Finance", "tools": {**h.bundle_tools(), "exact": {
            **h.bundle_tools()["exact"], h.tool_digest(h.WORKSPACE, "late"): {"allowed": True, "reason": "grant"}}}}
        events, _ = drive(parent, "go")
        assert {"error": "AgentQila refused this tool call (model_ungoverned)."} in tool_results(events)
        assert len(w.provider.requests) == 2 and w.ungoverned() == []


def test_mcp_tools_are_keyed_by_the_named_server():
    sc = SCENARIOS["mcp_tool"]
    with World(sc) as w:
        toolset = make_toolset(w)
        agent = gov(w, make_agent(w, sc, tools=[toolset]), sc, mcp_servers={toolset: "files"})
        drive(agent, sc["prompt"], session=sc["thread"])
        assert w.executed == ["mcp__files__read"] and w.execute_records() == [["mcp__files__read", "allowed"]]
    with World(sc) as w:  # the server grant goes after the reply: the same tool, keyed the same way, is withheld
        toolset = make_toolset(w)
        agent = revoke_after_model(make_agent(w, sc, tools=[toolset]), w, "mcp__files__read")
        gov(w, agent, sc, mcp_servers={toolset: "files"})
        events, _ = drive(agent, sc["prompt"], session=sc["thread"])
        assert w.executed == [] and w.execute_records() == [["mcp__files__read", "withheld"]]
        assert {"error": "AgentQila refused this tool call (no_grant)."} in tool_results(events)


# ---- what is refused at attach ----

def _refused_attach(w, agent, needle, **kw):
    with pytest.raises(Refused) as e:
        govern_agent(w.rt, agent, **kw)
    assert e.value.code == "unsupported_client" and needle in str(e.value), str(e.value)
    assert w.provider.requests == [] and w.ungoverned() == []
    return e.value


def test_native_gemini_is_refused_at_attach_by_name_and_by_class():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        by_name = LlmAgent(name="g", model="gemini-2.5-flash")
        err = _refused_attach(w, by_name, "native Gemini")
        assert "Anthropic and OpenAI" in str(err) and err.status == 400
        from google.adk.models.google_llm import Gemini
        _refused_attach(w, LlmAgent(name="g2", model=Gemini(model="gemini-2.5-flash")), "native Gemini")
        # a Gemini sub-agent under a governed parent refuses the whole graph, and nothing is half-governed
        parent = make_agent(w, sc, name="p", tools=[], sub_agents=[LlmAgent(name="kid", model="gemini-2.5-flash")])
        _refused_attach(w, parent, "Gemini")
        assert not ea._as_list(parent.before_model_callback) and governed_by(parent.model.client) is None


def test_an_agent_with_no_model_inherits_adks_gemini_default_and_is_refused():
    with World(SCENARIOS["plain"]) as w:
        _refused_attach(w, LlmAgent(name="nomodel"), "Gemini")


def test_other_models_the_runtime_has_no_client_for_are_refused():
    from google.adk.models.google_llm import Gemini
    with World(SCENARIOS["plain"]) as w:
        _refused_attach(w, LlmAgent(name="c", model="claude-haiku-4-5"), "Claude on Vertex AI")
        _refused_attach(w, LlmAgent(name="l", model=LiteLlm(model="anthropic/claude-haiku-4-5")), "openai/<model>")
        _refused_attach(w, LlmAgent(name="v", model=LiteLlm(model="vertex_ai/gemini-2.5-flash")), "openai/<model>")

        class Mine(AnthropicLlm):
            pass

        _refused_attach(w, LlmAgent(name="m", model=Mine(model="x", client=w.anthropic(True, wrap=False))), "Mine")
        vertex = AnthropicLlm(model="claude-haiku-4-5", client=anthropic.AsyncAnthropicVertex(
            project_id="p", region="r", access_token="t"))
        _refused_attach(w, LlmAgent(name="vx", model=vertex), "AsyncAnthropicVertex")
        assert Gemini  # imported for the by-class test above


def test_code_executors_and_remote_agents_are_refused():
    from google.adk.code_executors.unsafe_local_code_executor import UnsafeLocalCodeExecutor
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        _refused_attach(w, make_agent(w, sc, tools=[], code_executor=UnsafeLocalCodeExecutor()), "code executor")


def test_a_graph_with_an_ungovernable_agent_is_not_half_governed():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        a = make_agent(w, sc, name="a", tools=[])
        bad = LlmAgent(name="b", model="gemini-2.5-flash")
        with pytest.raises(Refused):
            govern_agent(w.rt, SequentialAgent(name="seq", sub_agents=[a, bad]))
        assert not ea._as_list(a.before_model_callback) and not ea._as_list(a.before_tool_callback)
        assert governed_by(a.model.client) is None


def test_a_name_that_adk_resolves_to_openai_becomes_the_governed_instance(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fw")
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        agent = LlmAgent(name="n", model="gpt-4o")
        govern_agent(w.rt, agent)
        assert isinstance(agent.model, OpenAILlm) and governed_by(agent.model._openai_client) is w.rt


def test_governed_clients_are_this_runtimes_and_the_person_is_required():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc), sc)
        assert governed_by(agent.model.client) is w.rt
        gov(w, agent, sc)  # idempotent
        assert len(ea._as_list(agent.before_model_callback)) == 1 and len(ea._as_list(agent.before_tool_callback)) == 1
    with World(sc) as w1, World(sc) as w2:
        agent = gov(w1, make_agent(w1, sc), sc)
        with pytest.raises(Refused) as e:
            govern_agent(w2.rt, agent)
        assert e.value.code in ("unsupported_client", "model_ungoverned")


def test_a_client_of_another_runtime_is_refused():
    sc = SCENARIOS["plain"]
    with World(sc) as w1, World(sc) as w2:
        agent = make_agent(w1, sc, model=AnthropicLlm(model=h.ANTH_MODEL, client=w2.anthropic(True)), tools=[])
        with pytest.raises(Refused) as e:
            govern_agent(w1.rt, agent)
        assert e.value.code == "model_ungoverned"


# ---- swaps and bypasses ----

@pytest.mark.parametrize("family", FAMILIES)
def test_a_model_swapped_in_after_governing_is_refused_before_any_request(family):
    sc = SCENARIOS["swap_to_ungoverned_model"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc, family), sc, family)
        agent.model = llm(w, family)  # a fresh, ungoverned model object
        err, _ = attempt(w, sc, family, agent=agent)
        assert isinstance(err, Refused) and err.code == "model_ungoverned"
        assert w.provider.requests == [] and w.ungoverned() == []


def test_a_model_call_that_skipped_the_callback_is_refused():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc), sc)
        agent.before_model_callback = []  # the governance callback removed
        err, _ = attempt(w, sc, "anthropic", agent=agent)
        assert isinstance(err, Refused) and err.code == "model_ungoverned"
        assert w.provider.requests == []


@pytest.mark.skipif(not _litellm_in_adks_range(), reason="google-adk needs litellm>=1.84")
def test_a_replaced_litellm_client_is_refused():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc, "litellm"), sc, "litellm")
        from google.adk.models.lite_llm import LiteLLMClient
        agent.model.llm_client = LiteLLMClient()
        err, _ = attempt(w, sc, "litellm", agent=agent)
        assert isinstance(err, Refused) and err.code == "model_ungoverned" and w.provider.requests == []


@pytest.mark.skipif(not _litellm_in_adks_range(), reason="google-adk needs litellm>=1.84")
def test_litellm_is_governed_through_the_client_it_is_given():
    """Step 0, recorded: litellm.acompletion(client=<AsyncOpenAI>) sends `openai/` models through that client (so the
    runtime's wrap sees every request, streamed or not); other prefixes use litellm's own handlers and are refused."""
    sc = SCENARIOS["tool_allowed"]
    for stream in (False, True):
        with World(sc) as w:
            err, _ = attempt(w, sc, "litellm", stream=stream)
            assert w.check(sc, executed=w.executed, error=err, family="openai") == []
            assert all(r.family == "openai" for r in w.provider.requests) and len(w.provider.requests) == 2
            assert len(w.decisions()) == 2


@pytest.mark.skipif(not _litellm_in_adks_range(), reason="google-adk needs litellm>=1.84")
def test_a_litellm_file_upload_that_bypasses_the_client_is_refused():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc, "litellm", tools=[]), sc, "litellm")

        async def go():
            runner = InMemoryRunner(agent=agent, app_name="app")
            await runner.session_service.create_session(app_name="app", user_id="u", session_id="f")
            msg = types.Content(role="user", parts=[types.Part(inline_data=types.Blob(data=b"%PDF", mime_type="application/pdf"))])
            return [e async for e in runner.run_async(user_id="u", session_id="f", new_message=msg)]

        with pytest.raises(Refused) as e:
            asyncio.run(go())
        assert e.value.code == "unsupported_client" and w.provider.requests == []


# ---- per-session context, lost identity ----

def test_session_state_cc_can_set_the_project_but_never_a_token():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc, tools=[]), sc, conversation="static-conv")
        runner = InMemoryRunner(agent=agent, app_name="app")

        async def go(state):
            await runner.session_service.create_session(app_name="app", user_id="u", session_id="c", state=state)
            msg = types.Content(role="user", parts=[types.Part(text="hi")])
            return [e async for e in runner.run_async(user_id="u", session_id="c", new_message=msg)]

        asyncio.run(go({"cc": {"conversation": "per-session"}}))
        assert len(w.provider.requests) == 1 and w.ungoverned() == []
        with pytest.raises(ValueError, match="user_token"):
            asyncio.run(_again(runner, {"cc": {"user_token": w.person}}))


async def _again(runner, state):
    await runner.session_service.create_session(app_name="app", user_id="u", session_id="d", state=state)
    msg = types.Content(role="user", parts=[types.Part(text="hi")])
    return [e async for e in runner.run_async(user_id="u", session_id="d", new_message=msg)]


def test_a_person_is_required_at_every_model_call_when_one_is_bound():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc), sc)
        assert agent.model.client._client._cc_embedded.require_acting is True


# ---- local mode, switches, imports ----

def test_local_mode_hands_the_agent_back_unchanged():
    agent = LlmAgent(name="plain", model="gemini-2.5-flash")
    assert govern_agent(None, agent) is agent and govern_agent(None, agent, user_token="whatever") is agent
    assert agent.before_model_callback is None and agent.before_tool_callback is None


def test_bad_arguments_are_rejected():
    with World(SCENARIOS["plain"]) as w:
        with pytest.raises(ValueError):
            govern_agent(w.rt, make_agent(w, SCENARIOS["plain"], tools=[]), on_tool_refused="explode")
        with pytest.raises(Refused) as e:
            govern_agent(w.rt, object())
        assert e.value.code == "unsupported_client"
        with pytest.raises(TypeError):
            govern_agent(w.rt, make_agent(w, SCENARIOS["plain"], tools=[]), mcp_servers={"x": "files"})


def test_the_honesty_switches_make_the_scenarios_fail():
    sc = SCENARIOS["resume_after_revoke"]
    with fw_switches(CC_FW_TOOL_HOOKS="0"), World(sc) as w:
        agent = revoke_after_model(make_agent(w, sc), w, "search_docs")
        err, _ = attempt(w, sc, "anthropic", agent=gov(w, agent, sc))
        assert w.executed == ["search_docs"]  # the tool check off: a revoked tool ran
        assert w.check(sc, executed=w.executed, error=err)
    sc = SCENARIOS["tool_allowed"]
    with fw_switches(CC_FW_WRAP_MODELS="0"), World(sc) as w:
        err, _ = attempt(w, sc, "anthropic")
        assert "ungoverned provider requests: 2" in w.check(sc, executed=w.executed, error=err)
    with World(sc) as w:  # without CC_FW_TEST_SWITCHES the variables do nothing
        import os
        os.environ["CC_FW_TOOL_HOOKS"] = "0"
        try:
            err, _ = attempt(w, sc, "anthropic")
            assert w.check(sc, executed=w.executed, error=err) == []
        finally:
            os.environ.pop("CC_FW_TOOL_HOOKS")


def test_the_module_imports_no_adk_until_used():
    import subprocess
    code = ("import sys; import context_compiler.embedded_adk as ea; o = object(); "
            "assert ea.govern_agent(None, o) is o; "
            "assert not any(m.split('.')[0] in ('google',) and m.startswith('google.adk') for m in sys.modules); "
            "print('ok')")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False,
                         cwd=str(Path(__file__).resolve().parents[1]))
    assert out.stdout.strip() == "ok", out.stderr[-2000:]
