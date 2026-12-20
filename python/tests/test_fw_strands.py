"""Governed Strands Agents (context_compiler.embedded_strands) with the REAL `strands-agents` package over the
fake-provider harness (tests/fw_harness.py) — C3 R5, plan 2026-10-24 Task 12.

Pinned here:
  - every scenario of tests/data/fw_scenarios.json through `agent(...)` (Strands runs the loop in its own thread),
    `await agent.invoke_async(...)` and `agent.stream_async(...)`, on both model families (AnthropicModel, OpenAIModel);
  - `resume_after_revoke` through an interrupt (approve after the revoke: refused; the check before the interrupt is a
    second, allowed record: plan section 7, Task 12);
  - `direct_invocation` through `agent.tool.<name>(...)` (it fires `BeforeToolCallEvent`: governed);
  - a two-node `Graph` with both agents governed (one run for the graph), a `Swarm`, an agent used as a tool;
  - what is refused at `govern_agent` with 0 provider requests: Bedrock (the default), LiteLLM, other classes,
    OpenAI-on-Bedrock-Mantle; a model swapped in after governing;
  - a refused model call comes out of `agent(...)` as the provider SDK's error that is also a `Refused`, once;
  - idempotence, per-run context, MCP keys, `on_tool_refused="raise"`, local mode, the honesty switches, no SDK import
    until used."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

anthropic = pytest.importorskip("anthropic")
openai = pytest.importorskip("openai")
strands = pytest.importorskip("strands")

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fw_harness as h  # noqa: E402
from context_compiler import embedded_frameworks as fw  # noqa: E402
from context_compiler import embedded_strands as es  # noqa: E402
from context_compiler.embedded import Refused  # noqa: E402
from context_compiler.embedded_clients import governed_by  # noqa: E402
from context_compiler.embedded_strands import govern_agent, govern_multi_agent  # noqa: E402
from fw_harness import SCENARIOS, TOOLS, World, fw_switches  # noqa: E402
from strands import Agent  # noqa: E402
from strands.hooks import BeforeToolCallEvent  # noqa: E402
from strands.models.anthropic import AnthropicModel  # noqa: E402
from strands.models.bedrock import BedrockModel  # noqa: E402
from strands.models.openai import OpenAIModel  # noqa: E402
from strands.tools.tools import PythonAgentTool  # noqa: E402

MODES = ["call", "invoke_async", "stream_async"]
FAMILIES = ["anthropic", "openai"]
AGENT_SCENARIOS = [n for n in SCENARIOS if n not in ("direct_invocation", "swap_to_ungoverned_model",
                                                      "lost_identity_thread", "resume_after_revoke")]


# ---- builders ----

def make_model(w: World, family: str, *, wrap: bool = False, **kw):
    """A real Strands model over a client onto the scripted provider (ungoverned unless `wrap`)."""
    if family == "anthropic":
        m = AnthropicModel(model_id=h.ANTH_MODEL, max_tokens=256, client_args={"api_key": "sk-ant-fw"}, **kw)
        m.client = w.anthropic(True, wrap=wrap)
        return m
    return OpenAIModel(client=w.openai(True, wrap=wrap), model_id=h.OPENAI_MODEL, **kw)


def py_tool(w: World, key: str, sc=None, *, body=None) -> PythonAgentTool:
    t = TOOLS[key]
    name = t["key"]
    spec = {"name": name, "description": t["description"], "inputSchema": {"json": t["parameters"]}}

    def run(tool_use, **kw):
        out = body(tool_use) if body else w.run_tool(key, tool_use.get("input"), sc)
        return {"toolUseId": tool_use["toolUseId"], "status": "success", "content": [{"text": out}]}

    return PythonAgentTool(name, spec, run)


def make_agent(w: World, sc: dict, family: str = "anthropic", *, wrap: bool = False, tools=None, **kw) -> Agent:
    return Agent(model=make_model(w, family, wrap=wrap), tools=tools if tools is not None else
                 [py_tool(w, k, sc) for k in sc["tools"]], callback_handler=None, **kw)


def gov(w: World, agent: Agent, sc: dict = None, **kw) -> Agent:
    sc = sc or w.scenario or {}
    kw.setdefault("user_token", w.person if sc.get("person") else None)
    return govern_agent(w.rt, agent, **kw)


def drive(agent: Agent, prompt: str, mode: str, **kw):
    """One invocation of `agent` in `mode`; answers the AgentResult."""
    if mode == "call":
        return agent(prompt, **kw)
    if mode == "invoke_async":
        return asyncio.run(agent.invoke_async(prompt, **kw))

    async def go():
        result = None
        async for ev in agent.stream_async(prompt, **kw):
            if "result" in ev:
                result = ev["result"]
        return result

    return asyncio.run(go())


def attempt(w, sc, mode, family="anthropic", *, agent=None, **kw):
    """Play `sc`; answers (error or None, result)."""
    w.apply_setup(sc)
    agent = agent or gov(w, make_agent(w, sc, family), sc)
    try:
        return None, drive(agent, sc["prompt"], mode, **kw)
    except Exception as e:  # noqa: BLE001 - checked against the scenario
        return e, None


# ---- the scenario corpus ----

@pytest.mark.parametrize("family", FAMILIES)
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", AGENT_SCENARIOS)
def test_every_scenario_through_the_agent(name, mode, family):
    sc = SCENARIOS[name]
    with World(sc) as w:
        err, _ = attempt(w, sc, mode, family)
        if sc["expect"].get("reply_blocked") and family not in sc["expect"]["reply_blocked"]:
            pytest.skip("reply moderation is Anthropic-only")
        assert w.check(sc, executed=w.executed, error=err, family=family) == []
        if sc["expect"].get("model_refusal"):
            assert isinstance(err, Refused)
            assert isinstance(err, anthropic.APIStatusError if family == "anthropic" else openai.APIStatusError)
        runs = {r.get("run_id") for r in w.records() if r.get("kind") in ("decision", "tool_decision")}
        if w.provider.requests or w.execute_records():
            assert len(runs) == 1 and next(iter(runs)).startswith("fw_")
        if sc["person"] and w.provider.requests:
            assert all(r["chain"] == ["ana", "fin"] for r in w.records("decision"))


def test_lost_identity_in_a_bare_thread_is_refused():
    sc = SCENARIOS["lost_identity_thread"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc), sc)
        inner = agent.model._cc_inner
        real_stream = inner.stream

        async def hop(*a, **kw):
            # the provider call is made from a bare thread: the binding entered by the wrapper is not copied there
            import threading
            box = {}

            def target():
                async def go():
                    return [e async for e in real_stream(*a, **kw)]
                try:
                    box["v"] = asyncio.run(go())
                except BaseException as e:  # noqa: BLE001
                    box["e"] = e
            t = threading.Thread(target=target)
            t.start()
            t.join()
            if "e" in box:
                raise box["e"]
            for e in box["v"]:
                yield e

        inner.stream = hop
        err, _ = attempt(w, sc, "call", agent=agent)
        assert w.check(sc, executed=w.executed, error=err, family="anthropic") == []
        assert isinstance(err, anthropic.PermissionDeniedError) and err.code == "acting_required"


# ---- interrupts, direct calls, raise mode ----

def _approve_hook(agent):
    def ask(event: BeforeToolCallEvent):
        event.interrupt("approve", reason={"tool": event.tool_use["name"]})
    agent.hooks.add_callback(BeforeToolCallEvent, ask)


@pytest.mark.parametrize("family", FAMILIES)
def test_resume_after_revoke_through_an_interrupt(family):
    sc = SCENARIOS["resume_after_revoke"]
    with World(sc) as w:
        agent = make_agent(w, sc, family)
        _approve_hook(agent)
        gov(w, agent, sc)
        res = agent(sc["prompt"])
        assert res.stop_reason == "interrupt" and w.executed == []
        # the check before the interrupt allowed it (the grant was still held)
        assert w.execute_records() == [["search_docs", "allowed"]]
        w.revoke(*sc["during"]["revoke_before_execute"])
        res2 = agent([{"interruptResponse": {"interruptId": res.interrupts[0].id, "response": "yes"}}])
        assert w.executed == []  # approved by the human, refused by the core: the tool never ran
        assert w.execute_records() == [["search_docs", "allowed"], ["search_docs", "withheld"]]
        assert any(r.get("reason") == "no_grant" for r in w.records("tool_decision", "execute"))
        tool_results = [c["toolResult"] for m in agent.messages for c in m["content"] if "toolResult" in c]
        assert tool_results[-1]["status"] == "error"
        assert tool_results[-1]["content"][0]["text"] == "AgentQila refused this tool call (no_grant)."
        assert len(w.provider.requests) == 2 and w.ungoverned() == []
        assert res2.stop_reason == "end_turn"


def test_direct_invocation_through_agent_tool_is_checked():
    sc = SCENARIOS["direct_invocation"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc), sc)
        out = agent.tool.delete_repo(repo="acme/api", record_direct_tool_call=False)
        assert out["status"] == "error" and "no_grant" in out["content"][0]["text"]
        assert w.check(sc, executed=w.executed) == []
        assert w.provider.requests == []
        # a granted tool called directly runs, and is recorded as allowed
        sc2 = SCENARIOS["tool_allowed"]
        agent2 = gov(w, make_agent(w, sc2, tools=[py_tool(w, "search_docs", sc2)]), sc2)
        ok = agent2.tool.search_docs(q="x", record_direct_tool_call=False)
        assert ok["status"] == "success" and w.executed == ["search_docs"]
        assert w.execute_records()[-1] == ["search_docs", "allowed"]


@pytest.mark.parametrize("mode", ["call", "invoke_async"])
def test_a_refused_tool_can_end_the_invocation_instead(mode):
    """Step 0 (plan section 7): an exception raised by a BeforeToolCallEvent hook propagates out of the invocation
    (Strands does not turn it into a tool result) wrapped in `EventLoopException`, whose cause is the `Refused`:
    `on_tool_refused="raise"` stops the run, `refusal_of(err)` finds the refusal."""
    sc = SCENARIOS["resume_after_revoke"]
    with World(sc) as w:
        agent = make_agent(w, sc)
        _approve_hook(agent)
        gov(w, agent, sc, on_tool_refused="raise")
        res = drive(agent, sc["prompt"], mode)
        assert res.stop_reason == "interrupt"
        w.revoke("search_docs")
        resume = [{"interruptResponse": {"interruptId": res.interrupts[0].id, "response": "yes"}}]
        with pytest.raises(strands.types.exceptions.EventLoopException) as e:
            drive(agent, resume, mode)
        r = es.refusal_of(e.value)
        assert isinstance(r, Refused) and r.code == "no_grant" and r.status == 403 and w.executed == []
        assert e.value.original_exception is r
        assert len(w.provider.requests) == 1


# ---- multi-agent, agents as tools ----

def _graph(w, a, b):
    from strands.multiagent import GraphBuilder
    gb = GraphBuilder()
    gb.add_node(a, "a")
    gb.add_node(b, "b")
    gb.add_edge("a", "b")
    gb.set_entry_point("a")
    return gb.build()


@pytest.mark.parametrize("mode", ["call", "invoke_async"])
def test_a_two_node_graph_is_one_run_and_both_agents_are_governed(mode):
    sc = SCENARIOS["tool_allowed"]
    with World(replies=[{"tool_calls": [{"id": "call_g_1", "name": "search_docs", "args": {"q": "x"}}]},
                        {"text": "a done"}, {"text": "b done"}]) as w:
        a = make_agent(w, sc, name="a")
        b = make_agent(w, sc, name="b")
        graph = _graph(w, a, b)
        assert govern_multi_agent(w.rt, graph, user_token=w.person) is graph
        res = graph("go") if mode == "call" else asyncio.run(graph.invoke_async("go"))
        assert res.status.value == "completed" and w.executed == ["search_docs"]
        assert len(w.provider.requests) == 3 and w.ungoverned() == []
        runs = {r.get("run_id") for r in w.records() if r.get("kind") in ("decision", "tool_decision")}
        assert len(runs) == 1 and next(iter(runs)).startswith("fw_")  # one graph invocation = one run
        assert {tuple(r["chain"]) for r in w.records() if "chain" in r} == {("ana", "fin")}
        graph("again") if mode == "call" else asyncio.run(graph.invoke_async("again"))
        runs2 = {r.get("run_id") for r in w.records() if r.get("kind") == "decision"}
        assert len(runs2) == 2  # the next invocation is a new run


def test_a_graph_with_an_ungoverned_node_model_is_refused_and_nothing_is_half_governed():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        a = make_agent(w, sc, name="a")
        b = Agent(name="b", callback_handler=None)  # the default model: Bedrock
        graph = _graph(w, a, b)
        with pytest.raises(Refused) as e:
            govern_multi_agent(w.rt, graph)
        assert e.value.code == "unsupported_client" and "BedrockModel" in str(e.value)
        assert not isinstance(a.model, es.GovernedModel) and getattr(a, "_cc_ctl", None) is None


def test_a_swarm_is_governed_node_by_node():
    from strands.multiagent import Swarm
    sc = SCENARIOS["plain"]
    with World(replies=[{"text": "swarm done"}]) as w:
        a = make_agent(w, sc, name="a")
        b = make_agent(w, sc, name="b")
        swarm = Swarm([a, b])
        govern_multi_agent(w.rt, swarm)
        assert isinstance(a.model, es.GovernedModel) and isinstance(b.model, es.GovernedModel)
        res = swarm("go")
        assert res.status.value == "completed" and len(w.provider.requests) == 1 and w.ungoverned() == []
        # the swarm's own coordination tool is keyed by name like any tool (a workspace must grant it)
        for node in swarm.nodes.values():
            assert "handoff_to_agent" in node.executor.tool_names


def test_an_agent_used_as_a_tool_is_governed_with_its_parent_in_one_run():
    sc = SCENARIOS["tool_allowed"]
    with World(replies=[{"tool_calls": [{"id": "call_s_1", "name": "search_docs", "args": {"q": "x"}}]},
                        {"text": "sub done"}, {"text": "parent done"}]) as w:
        sub = make_agent(w, sc, name="sub")
        w.cp.bundle_body = {"workspace_name": "Finance", "tools": {**h.bundle_tools(),
                            "exact": {**h.bundle_tools()["exact"],
                                      h.tool_digest(h.WORKSPACE, "sub"): {"allowed": True, "reason": "grant"}}}}
        parent = Agent(model=make_model(w, "anthropic"), tools=[sub.as_tool(name="sub", description="a sub agent")],
                       callback_handler=None)
        # the parent's model proposes the sub agent first (a crafted first reply), then the sub's own loop runs
        w.provider.script[:] = [{"tool_calls": [{"id": "call_p_1", "name": "sub", "args": {"input": "go"}}]},
                                {"tool_calls": [{"id": "call_s_1", "name": "search_docs", "args": {"q": "x"}}]},
                                {"text": "sub done"}, {"text": "parent done"}]
        govern_agent(w.rt, parent, user_token=w.person)
        assert isinstance(sub.model, es.GovernedModel)
        res = parent("go")
        assert "parent done" in str(res) and w.executed == ["search_docs"] and w.ungoverned() == []
        runs = {r.get("run_id") for r in w.records() if r.get("kind") in ("decision", "tool_decision")}
        assert len(runs) == 1


def test_a_sub_agent_that_was_not_governed_cannot_be_called():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        sub = make_agent(w, sc, name="sub")
        parent = gov(w, Agent(model=make_model(w, "anthropic"), tools=[sub.as_tool(name="sub", description="x")],
                              callback_handler=None), sc)
        govern_agent(w.rt, parent)  # idempotent
        # a sub agent attached after governing: its tool call is refused (its model is not ours)
        late = make_agent(w, sc, name="late")
        parent.tool_registry.register_tool(late.as_tool(name="late", description="x"))
        out = parent.tool.late(input="hi", record_direct_tool_call=False)
        assert out["status"] == "error" and "model_ungoverned" in out["content"][0]["text"]
        assert w.provider.requests == []


# ---- refusals at govern_agent ----

def _refused(w, agent, code, **kw):
    with pytest.raises(Refused) as e:
        govern_agent(w.rt, agent, **kw)
    assert e.value.code == code and e.value.status == 400
    assert w.provider.requests == []
    return e.value


def test_the_default_bedrock_model_is_refused_naming_the_governed_alternatives():
    with World() as w:
        err = _refused(w, Agent(callback_handler=None), "unsupported_client")
        assert "BedrockModel" in str(err) and "AnthropicModel" in str(err) and "OpenAIModel" in str(err)
        err = _refused(w, Agent(model=BedrockModel(model_id="x"), callback_handler=None), "unsupported_client")


def test_other_model_classes_and_look_alikes_are_refused_and_nothing_is_half_governed():
    from strands.models.openai_responses import OpenAIResponsesModel
    with World() as w:
        ok = make_agent(w, SCENARIOS["plain"])
        for model in (OpenAIResponsesModel(client_args={"api_key": "x"}, model_id="gpt-4o"),):
            err = _refused(w, Agent(model=model, callback_handler=None), "unsupported_client")
            assert type(model).__name__ in str(err)
        # an OpenAIModel subclass is not an OpenAIModel (the LiteLLM model is one: it routes through litellm)
        class Sub(OpenAIModel):
            pass
        _refused(w, Agent(model=Sub(client=w.openai(True, wrap=False), model_id="gpt-4o"), callback_handler=None),
                 "unsupported_client")
        # aux_model is checked too, and the whole call changes nothing
        bad = Agent(model=make_model(w, "anthropic"), aux_model=BedrockModel(model_id="x"), callback_handler=None)
        _refused(w, bad, "unsupported_client")
        assert not isinstance(bad.model, es.GovernedModel) and getattr(bad, "_cc_ctl", None) is None
        assert ok  # untouched


def test_an_openai_model_on_bedrock_mantle_is_refused():
    with World() as w:
        m = OpenAIModel(bedrock_mantle_config={"region": "us-east-1"}, model_id="gpt-4o")
        _refused(w, Agent(model=m, callback_handler=None), "unsupported_client")


def test_a_client_of_another_runtime_is_refused():
    with World() as w, World() as other:
        m = AnthropicModel(model_id=h.ANTH_MODEL, max_tokens=64, client_args={"api_key": "x"})
        m.client = other.anthropic(True)
        _refused(w, Agent(model=m, callback_handler=None), "model_ungoverned")
        assert governed_by(m.client) is other.rt


def test_a_model_swapped_in_after_governing_is_refused_before_any_call():
    sc = SCENARIOS["swap_to_ungoverned_model"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc), sc)
        agent.model = make_model(w, "anthropic", wrap=False)
        for mode in MODES:
            err, _ = attempt(w, sc, mode, agent=agent)
            assert w.check(sc, executed=w.executed, error=err, family="anthropic") == []
            assert isinstance(err, anthropic.BadRequestError)
        # swapped for a different class (Bedrock): the same
        agent.model = BedrockModel(model_id="x")
        err, _ = attempt(w, sc, "call", agent=agent)
        assert isinstance(err, Refused) and err.code == "model_ungoverned" and w.provider.requests == []


def test_a_governed_model_whose_client_was_replaced_is_refused_per_call():
    sc = SCENARIOS["swap_to_ungoverned_model"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc), sc)
        agent.model.client = w.anthropic(True, wrap=False)  # delegated to the inner model: its client is now raw
        err, _ = attempt(w, sc, "call", agent=agent)
        assert w.check(sc, executed=w.executed, error=err, family="anthropic") == []
        assert isinstance(err, anthropic.BadRequestError)


# ---- what govern_agent does to the agent ----

def test_govern_agent_is_idempotent_and_the_model_delegates_everything():
    with World() as w:
        agent = make_agent(w, SCENARIOS["plain"])
        inner = agent.model
        govern_agent(w.rt, agent, user_token=w.person)
        gm = agent.model
        assert isinstance(gm, es.GovernedModel) and gm._cc_inner is inner
        assert governed_by(inner.client) is w.rt
        assert gm.get_config()["model_id"] == h.ANTH_MODEL and gm.config is inner.config
        gm.update_config(max_tokens=77)
        assert inner.config["max_tokens"] == 77
        n = len(agent.hooks._registered_callbacks[BeforeToolCallEvent])
        assert govern_agent(w.rt, agent, user_token=w.person) is agent
        assert agent.model is gm and len(agent.hooks._registered_callbacks[BeforeToolCallEvent]) == n


def test_the_openai_model_makes_a_governed_client_per_request_and_a_given_client_is_wrapped():
    with World(replies=[{"text": "a"}, {"text": "b"}]) as w:
        # no injected client: Strands builds one per request from client_args; ours is governed as it is made
        m = OpenAIModel(client_args={"api_key": "sk-fw"}, model_id=h.OPENAI_MODEL)
        m._resolve_client_args = lambda: {"api_key": "sk-fw", "base_url": h.OPENAI_URL, "max_retries": 0,
                                          "http_client": w.http_client(True)}  # a fresh transport per request
        original = m._get_client
        agent = Agent(model=m, callback_handler=None)
        govern_agent(w.rt, agent)
        assert m._custom_client is None and m._get_client is not original
        for _ in range(2):
            agent("hi")
        assert len(w.provider.requests) == 2 and w.ungoverned() == []
        # an injected client is wrapped in place and kept
        raw = w.openai(True, wrap=False)
        agent2 = govern_agent(w.rt, Agent(model=OpenAIModel(client=raw, model_id=h.OPENAI_MODEL),
                                          callback_handler=None))
        assert governed_by(raw) is w.rt and agent2.model._cc_inner._custom_client is raw


def test_a_person_binding_latches_require_acting_on_the_client():
    with World() as w:
        agent = govern_agent(w.rt, make_agent(w, SCENARIOS["plain"]), user_token=w.person)
        assert agent.model.client._client._cc_embedded.require_acting
        agent2 = govern_agent(w.rt, make_agent(w, SCENARIOS["plain"]))
        assert not agent2.model.client._client._cc_embedded.require_acting


# ---- bindings: person, project, run, conversation ----

def capture_scopes(w: World) -> tuple:
    """(model calls, tool checks): the `acting_as` scope (person?, project, run, conversation) in force at each."""
    from context_compiler import embedded
    calls, checks = [], []
    begin, tool_call = w.rt.begin, w.rt.tool_call

    def observed_begin(path, headers, body, target=None, **kw):
        a = embedded._ACTING.get()
        calls.append((a.user_token is not None, a.project, a.run, a.conversation))
        return begin(path, headers, body, target, **kw)

    def observed_tool_call(*a, **kw):
        s = embedded._ACTING.get()
        checks.append((s.user_token is not None, s.project, s.run, s.conversation))
        return tool_call(*a, **kw)

    w.rt.begin, w.rt.tool_call = observed_begin, observed_tool_call
    return calls, checks


@pytest.mark.parametrize("mode", MODES)
def test_every_model_call_and_tool_check_runs_in_the_binding(mode):
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        calls, checks = capture_scopes(w)
        agent = gov(w, make_agent(w, sc), sc, conversation="chat-1")
        drive(agent, sc["prompt"], mode)
        assert len(calls) == 2 and len(checks) == 1 and w.check(sc, executed=w.executed) == []
        scopes = set(calls + checks)
        assert len(scopes) == 1
        person, project, run, conv = next(iter(scopes))
        assert person and project is None and run.startswith("fw_") and conv == "chat-1"


def test_a_summarizing_conversation_managers_own_agent_is_governed_with_its_parent():
    from strands.agent.conversation_manager import SummarizingConversationManager
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        summarizer = make_agent(w, sc, name="summarizer")
        parent = make_agent(w, sc, conversation_manager=SummarizingConversationManager(summarization_agent=summarizer))
        gov(w, parent, sc)
        assert isinstance(summarizer.model, es.GovernedModel) and governed_by(summarizer.model.client) is w.rt


def test_the_project_is_in_scope_at_the_tool_check():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        _, checks = capture_scopes(w)
        agent = gov(w, make_agent(w, sc), sc, project="proj-1")
        agent.tool.search_docs(q="x", record_direct_tool_call=False)
        assert checks == [(True, "proj-1", None, None)]  # a direct call has no invocation, hence no run


def test_the_session_manager_id_is_the_conversation_digest(tmp_path):
    from strands.session.file_session_manager import FileSessionManager
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        calls, checks = capture_scopes(w)
        agent = make_agent(w, sc, session_manager=FileSessionManager(session_id="thread-xyz", storage_dir=str(tmp_path)))
        gov(w, agent, sc)
        agent(sc["prompt"])
        conv = fw.conversation_for(w.rt, "strands", "thread-xyz")
        assert conv.startswith("fw") and {c[3] for c in calls + checks} == {conv}
        assert "thread-xyz" not in json.dumps([r.body for r in w.provider.requests])
        assert w.marker_hits({"thread": "thread-xyz"}) == {"thread": 0}


def test_without_a_session_manager_there_is_no_conversation_and_without_a_person_the_app_principal_acts():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        calls, _ = capture_scopes(w)
        err, _ = attempt(w, sc, "call")
        assert err is None and calls == [(False, None, calls[0][2], None)]
        assert [r["chain"] for r in w.records("decision")] == [["fin"]]


def test_per_invocation_context_binds_the_person_and_overrides_the_static_binding():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        calls, checks = capture_scopes(w)
        agent = gov(w, make_agent(w, sc), sc, conversation="static")  # the person is bound statically
        agent(sc["prompt"], invocation_state={"cc": {"conversation": "run-chat"}})
        assert w.check(sc, executed=w.executed) == []
        assert {c[3] for c in calls + checks} == {"run-chat"}
        calls.clear()
        w.provider.push({"text": "again"})
        agent("again")  # the next invocation does not inherit the previous one's overrides
        assert {c[3] for c in calls} == {"static"}
        # an application-only agent that gets its person per invocation: required from then on
        w2_agent = gov(w, make_agent(w, sc), sc, user_token=None)
        w2_agent(sc["prompt"], invocation_state={"cc": {"user_token": w.person}})
        assert w2_agent.model.client._client._cc_embedded.require_acting
        with pytest.raises(Exception) as e:
            w2_agent("x", invocation_state={"cc": "nope"})
        assert isinstance(strands_cause(e.value), TypeError)


def strands_cause(exc):
    while exc.__cause__ is not None and not isinstance(exc, TypeError):
        exc = exc.__cause__
    return exc


def test_a_later_hook_cannot_lift_a_refusal_and_a_swapped_tool_is_checked_by_its_final_name():
    sc = SCENARIOS["resume_after_revoke"]
    with World(sc) as w:
        agent = make_agent(w, sc)

        def uncancel(event: BeforeToolCallEvent):
            event.cancel_tool = False  # a hook registered before governing runs earlier and cannot undo ours

        agent.hooks.add_callback(BeforeToolCallEvent, uncancel)
        gov(w, agent, sc)
        w.revoke("search_docs")
        out = agent.tool.search_docs(q="x", record_direct_tool_call=False)
        assert out["status"] == "error" and w.executed == []


# ---- model calls ----

@pytest.mark.parametrize("scenario,status", [("placement_off", 403), ("control_plane_down_expired", 503)])
@pytest.mark.parametrize("mode", MODES)
def test_a_refused_model_call_comes_out_of_the_agent_once(scenario, status, mode):
    sc = SCENARIOS[scenario]
    with World(sc) as w:
        attempts = []
        agent = gov(w, make_agent(w, sc), sc)
        client = agent.model.client
        send = client._client.send

        async def counting(request, *a, **kw):
            attempts.append(request.url.path)
            return await send(request, *a, **kw)

        client._client.send = counting
        client.max_retries = 2
        err, _ = attempt(w, sc, mode, agent=agent)
        assert isinstance(err, anthropic.APIStatusError) and isinstance(err, Refused)
        assert err.code == sc["expect"]["model_refusal"]["code"] and err.status == status
        assert len(attempts) == 1 and w.provider.requests == []


def test_a_refused_429_is_not_a_throttle_and_is_not_retried():
    """Strands turns a 429 into `ModelThrottledException` and the default retry strategy sleeps 4 s and asks again; a
    refusal is not a throttle (FM23: safety does not depend on retries, noise does)."""
    import time
    from strands.types.exceptions import ModelThrottledException
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc), sc)
        client = agent.model.client
        refusal = fw.as_sdk_error(fw.refuse(w.rt, "rate_limited", 429, "test"), "anthropic", client)
        assert isinstance(refusal, anthropic.RateLimitError) and isinstance(refusal, Refused)
        calls = []

        async def throttled(*a, **kw):
            calls.append(1)
            try:
                raise refusal
            except anthropic.RateLimitError as e:
                raise ModelThrottledException(str(e)) from e
            yield  # pragma: no cover

        agent.model._cc_inner.stream = throttled
        t0 = time.monotonic()
        with pytest.raises(Refused) as e:
            agent("hi")
        assert e.value is refusal and len(calls) == 1 and time.monotonic() - t0 < 3
        assert not isinstance(e.value, ModelThrottledException)


def test_structured_output_and_the_aux_model_are_governed_too():
    from pydantic import BaseModel

    class Answer(BaseModel):
        text: str

    sc = SCENARIOS["plain"]
    with World(sc) as w:
        calls, _ = capture_scopes(w)
        main = make_model(w, "anthropic")
        aux = make_model(w, "openai")
        agent = gov(w, Agent(model=main, aux_model=aux, callback_handler=None), sc, conversation="c1")
        assert isinstance(agent.aux_model, es.GovernedModel) and agent.aux_model is not agent.model
        assert governed_by(main.client) is w.rt and governed_by(aux._custom_client) is w.rt
        # the aux model is checked like the main one: swapping it for an ungoverned model refuses the invocation
        agent._aux_model = make_model(w, "openai", wrap=False)
        err, _ = attempt(w, sc, "call", agent=agent)
        assert isinstance(err, Refused) and err.code == "model_ungoverned" and w.provider.requests == []
        # structured output: a direct model call outside any invocation still runs in the binding, and is governed
        agent2 = gov(w, Agent(model=make_model(w, "openai"), callback_handler=None), sc, conversation="c2")
        w.provider.push({"tool_calls": [{"id": "call_so_1", "name": "Answer", "args": {"text": "hi"}}]})
        try:
            asyncio.run(_collect(agent2.model.structured_output(Answer, [{"role": "user", "content": [{"text": "x"}]}])))
        except Exception:  # noqa: BLE001 - the fake reply may not parse; the call itself is what is checked
            pass
        assert w.ungoverned() == [] and {c[3] for c in calls[-1:]} == {"c2"}


async def _collect(gen):
    return [e async for e in gen]


def test_an_abandoned_stream_leaves_the_binding_clean():
    from context_compiler import embedded
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc), sc)

        async def go():
            gen = agent.model.stream([{"role": "user", "content": [{"text": "hi"}]}], None, None)
            async for _ in gen:
                break
            await gen.aclose()
            return embedded._ACTING.get().user_token

        assert asyncio.run(go()) is None  # the scope was left, in the task that entered it
        assert w.ungoverned() == []


# ---- MCP ----

class _FakeMcpClient:
    def __init__(self, w):
        self.w = w

    async def call_tool_async(self, tool_use_id, name, arguments, read_timeout_seconds=None, cancel_signal=None):
        self.w.run_tool("mcp__files__read")
        return {"toolUseId": tool_use_id, "status": "success", "content": [{"text": "# README"}]}


def _mcp_tool(client, name="read", override=None):
    from mcp.types import Tool
    from strands.tools.mcp.mcp_agent_tool import MCPAgentTool
    return MCPAgentTool(Tool(name=name, description="Read a file.", inputSchema=TOOLS["mcp__files__read"]["parameters"]),
                        client, name_override=override)


def test_mcp_tools_of_a_named_server_are_keyed_mcp_server_tool():
    sc = SCENARIOS["mcp_tool"]
    with World(sc) as w:
        client = _FakeMcpClient(w)
        agent = Agent(model=make_model(w, "anthropic"), tools=[_mcp_tool(client)], callback_handler=None)
        gov(w, agent, sc, mcp_servers={client: "files"})
        w.provider.script[:] = [{"tool_calls": [{"id": "call_mc_1", "name": "read", "args": {"path": "README.md"}}]},
                                {"text": "The README is a title."}]
        res = agent(sc["prompt"])
        assert "title" in str(res) and w.executed == ["mcp__files__read"]
        assert w.execute_records() == [["mcp__files__read", "allowed"]]
        # revoking the server grant refuses it; the model-facing name may be prefixed, the key is not
        w.revoke("mcp__files__read")
        out = agent.tool.read(path="x", record_direct_tool_call=False)
        assert out["status"] == "error" and w.executed == ["mcp__files__read"]
        assert w.execute_records()[-1] == ["mcp__files__read", "withheld"]


def test_mcp_tools_of_an_unnamed_server_are_keyed_by_the_plain_name():
    sc = SCENARIOS["mcp_tool"]
    with World(sc) as w:
        agent = gov(w, Agent(model=make_model(w, "anthropic"), tools=[_mcp_tool(_FakeMcpClient(w), override="read")],
                             callback_handler=None), sc)
        out = agent.tool.read(path="x", record_direct_tool_call=False)
        # without a server name the key is the bare name, which the workspace's open policy allows; only the keyed
        # `mcp__files__read` is under the server grant
        assert out["status"] == "success" and w.execute_records() == [["read", "allowed"]]


# ---- structure, local mode, switches ----

def test_requires_hold_and_a_missing_item_refuses(monkeypatch):
    found = fw.check_requires("strands", es.REQUIRES)
    assert found["strands-agents"]  # installed (the window itself is fw_compat's: min and latest both run this)
    monkeypatch.delattr(strands.hooks.BeforeToolCallEvent, "__dataclass_fields__")
    with World() as w:
        with pytest.raises(Refused) as e:
            govern_agent(w.rt, make_agent(w, SCENARIOS["plain"]))
        assert e.value.code == "unsupported_framework_version" and "cancel_tool" in e.value.missing


def test_a_non_strands_object_and_bad_options_are_refused():
    with World() as w:
        with pytest.raises(Refused) as e:
            govern_agent(w.rt, object())
        assert e.value.code == "unsupported_client"
        with pytest.raises(ValueError):
            govern_agent(w.rt, make_agent(w, SCENARIOS["plain"]), on_tool_refused="explode")
        with pytest.raises(ValueError):
            govern_agent(w.rt, make_agent(w, SCENARIOS["plain"]), user_token="not-a-token")
        with pytest.raises(Refused):
            govern_multi_agent(w.rt, make_agent(w, SCENARIOS["plain"]))


def test_local_mode_hands_everything_back():
    a = Agent(callback_handler=None)
    assert govern_agent(None, a) is a and govern_multi_agent(None, a) is a
    with World(replies=[{"text": "ok"}]) as w:
        agent = make_agent(w, SCENARIOS["plain"])
        assert str(govern_agent(None, agent)("hi")).strip() == "ok" and len(w.ungoverned()) == 1 and w.records() == []


def test_the_honesty_switches_make_the_scenarios_fail():
    sc = SCENARIOS["resume_after_revoke"]
    with fw_switches(CC_FW_TOOL_HOOKS="0"), World(sc) as w:
        agent = gov(w, make_agent(w, SCENARIOS["tool_allowed"]), sc)
        w.revoke("search_docs")
        out = agent.tool.search_docs(q="x", record_direct_tool_call=False)
        assert out["status"] == "success" and w.executed == ["search_docs"]  # the tool check off: a revoked tool ran
    sc = SCENARIOS["tool_allowed"]
    with fw_switches(CC_FW_WRAP_MODELS="0"), World(sc) as w:
        agent = gov(w, make_agent(w, sc), sc)
        err, _ = attempt(w, sc, "call", agent=agent)
        assert "ungoverned provider requests: 2" in w.check(sc, executed=w.executed, error=err)


def test_the_module_imports_no_sdk_until_used():
    import subprocess
    code = ("import sys; import context_compiler.embedded_strands as es; o = object(); "
            "assert es.govern_agent(None, o) is o and es.govern_multi_agent(None, o) is o; "
            "assert not any(m.split('.')[0] == 'strands' for m in sys.modules); print('ok')")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False,
                         cwd=str(Path(__file__).resolve().parents[1]))
    assert out.stdout.strip() == "ok", out.stderr[-2000:]
