"""Governed CrewAI (context_compiler.embedded_crewai) with the REAL `crewai` package over the fake-provider harness
(tests/fw_harness.py) - C3 R5b, plan 2026-11-02 Task T1.

Pinned here:
  - the scenario corpus of tests/data/fw_scenarios.json through `crew.kickoff()`, on both native providers
    (`AnthropicCompletion`, `OpenAICompletion`): every model call reaches the governed client (G1), a withheld tool never
    runs (G2), one kickoff is one run, a refused model call comes out of the kickoff as a `Refused`;
  - the tool check at CrewAI's `pre_tool_call` point: a revoke between the model's call and the execution, a second
    kickoff of the same crew (a new run, the revoke still in force), `kickoff_for_each` (copies of the crew), the ReAct
    text loop, MCP tools keyed `mcp__<server>__<tool>`, the refusal text as the tool result;
  - what is refused at `govern_crew` with 0 provider requests: litellm / other native classes / the Responses API, model
    names, memory, A2A, a client of another runtime, an LLM shared with another governed crew;
  - an LLM swapped in after governing, local mode, the structure checks, the honesty switches."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

for _k, _v in (("CREWAI_DISABLE_TELEMETRY", "true"), ("CREWAI_TRACING_ENABLED", "false")):
    os.environ.setdefault(_k, _v)  # no telemetry or trace upload from the test process


@pytest.fixture(autouse=True, scope="module")
def _otel_sdk_disabled_for_this_module():
    # OTEL_SDK_DISABLED must not be set at import: collection runs first and it would turn every later test's
    # OTel SDK (test_otel, test_telemetry_leak) into a no-op. Scope it to this module's tests.
    mp = pytest.MonkeyPatch()
    mp.setenv("OTEL_SDK_DISABLED", "true")
    yield
    mp.undo()

anthropic = pytest.importorskip("anthropic")
openai = pytest.importorskip("openai")
crewai = pytest.importorskip("crewai")

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fw_harness as h  # noqa: E402
from context_compiler import embedded_crewai as ec  # noqa: E402
from context_compiler import embedded_frameworks as fw  # noqa: E402
from context_compiler.embedded import Refused  # noqa: E402
from context_compiler.embedded_clients import governed_by  # noqa: E402
from context_compiler.embedded_crewai import govern_crew  # noqa: E402
from crewai import Agent, Crew, Task  # noqa: E402
from crewai.hooks import register_before_tool_call_hook, unregister_before_tool_call_hook  # noqa: E402
from crewai.hooks.dispatch import InterceptionPoint, clear_all, get_global_hook_list  # noqa: E402
from crewai.llms.providers.anthropic.completion import AnthropicCompletion  # noqa: E402
from crewai.llms.providers.openai.completion import OpenAICompletion  # noqa: E402
from crewai.tools import BaseTool  # noqa: E402
from crewai.tools.mcp_native_tool import MCPNativeTool  # noqa: E402
from fw_harness import SCENARIOS, TOOLS, World, fw_switches  # noqa: E402

FAMILIES = ["anthropic", "openai"]
CORPUS = [n for n in SCENARIOS if n not in ("direct_invocation", "swap_to_ungoverned_model", "lost_identity_thread",
                                             "resume_after_revoke", "mcp_tool", "stream_moderation_block", "stream")]


@pytest.fixture(autouse=True)
def _clean_hooks():
    """CrewAI's hooks are process-global: every test starts and ends with none."""
    clear_all()
    ec._LIVE.clear()
    ec._REFUSALS.clear()
    yield
    clear_all()


# ---- builders ----

def _answer_count_tokens(w: World) -> None:
    """CrewAI's LLMs ask for a token count before each call (Anthropic `/v1/messages/count_tokens`, OpenAI
    `/v1/responses/input_tokens`; both governed paths); the scripted provider would take it for a model call and spend a
    scripted reply on it: answer it here, off the script."""
    if getattr(w.provider, "_cc_count_tokens", False):
        return
    inner = w.provider.handler

    def handler(request):
        if request.url.path.endswith("/messages/count_tokens"):
            request.read()
            return h.HX.Response(200, json={"input_tokens": 42})
        if request.url.path.endswith("/responses/input_tokens"):
            request.read()
            return h.HX.Response(200, json={"object": "response.input_tokens", "input_tokens": 42})
        return inner(request)

    w.provider.handler = handler
    w.provider._cc_count_tokens = True


def make_llm(w: World, family: str, *, wrap: bool = False, **kw):
    """A real native CrewAI LLM over clients onto the scripted provider (ungoverned unless `wrap`)."""
    _answer_count_tokens(w)
    if family == "anthropic":
        llm = AnthropicCompletion(model=h.ANTH_MODEL, api_key="sk-ant-fw", max_tokens=256, **kw)
        llm._client, llm._async_client = w.anthropic(False, wrap=wrap), w.anthropic(True, wrap=wrap)
    else:
        llm = OpenAICompletion(model=h.OPENAI_MODEL, api_key="sk-fw", **kw)
        llm._client, llm._async_client = w.openai(False, wrap=wrap), w.openai(True, wrap=wrap)
    return llm


def plain_tool(w: World, key: str, sc=None) -> BaseTool:
    from pydantic import create_model
    t = TOOLS[key]
    schema = create_model(f"{key}_args", **{p: (str, ...) for p in t["parameters"]["properties"]})

    class Tool(BaseTool):
        name: str = t["key"]
        description: str = t["description"]
        args_schema: type = schema

        def _run(self, **kwargs) -> str:
            return w.run_tool(key, kwargs, sc)

    return Tool()


def make_crew(w: World, sc: dict, family: str = "anthropic", *, llm=None, tools=None, **kw) -> Crew:
    llm = llm or make_llm(w, family)
    agent = Agent(role="Researcher", goal="Answer", backstory="A careful researcher.", llm=llm, allow_delegation=False,
                  tools=tools if tools is not None else [plain_tool(w, k, sc) for k in sc["tools"]])
    task = Task(description=sc["prompt"], expected_output="A short answer.", agent=agent)
    return Crew(agents=[agent], tasks=[task], **kw)


def gov(w: World, crew: Crew, sc: dict = None, **kw) -> Crew:
    sc = sc or w.scenario or {}
    kw.setdefault("user_token", w.person if sc.get("person") else None)
    return govern_crew(w.rt, crew, **kw)


def attempt(w, sc, family="anthropic", *, crew=None, inputs=None):
    """Play `sc`; answers (error or None, output)."""
    w.apply_setup(sc)
    crew = crew or gov(w, make_crew(w, sc, family), sc)
    try:
        return None, crew.kickoff(inputs=inputs)
    except Exception as e:  # noqa: BLE001 - checked against the scenario
        return e, None


def refusal_in(err):
    seen = 0
    while err is not None and seen < 8:
        if isinstance(err, Refused):
            return err
        err, seen = err.__cause__ or err.__context__, seen + 1
    return None


def _refused(w, crew, code, **kw):
    with pytest.raises(Refused) as e:
        govern_crew(w.rt, crew, **kw)
    assert e.value.code == code and e.value.status == 400
    return e.value


def _tool_result_texts(w):
    """Every tool_result text the model was sent back (Anthropic bodies)."""
    out = []
    for r in w.provider.requests:
        for m in (r.body or {}).get("messages") or ():
            for c in m.get("content") if isinstance(m.get("content"), list) else ():
                if c.get("type") == "tool_result":
                    out.append(json.dumps(c.get("content")))
    return out


# ---- the scenario corpus ----

@pytest.mark.parametrize("family", FAMILIES)
@pytest.mark.parametrize("name", CORPUS)
def test_every_scenario_through_the_crew(name, family):
    sc = SCENARIOS[name]
    with World(sc) as w:
        err, _ = attempt(w, sc, family)
        if sc["expect"].get("reply_blocked") and family not in sc["expect"]["reply_blocked"]:
            pytest.skip("reply moderation is Anthropic-only")
        if sc["expect"].get("model_refusal"):
            assert refusal_in(err) is not None, repr(err)
            err = refusal_in(err)
        assert w.check(sc, executed=w.executed, error=err, family=family) == []
        runs = {r.get("run_id") for r in w.records() if r.get("kind") in ("decision", "tool_decision")}
        if w.provider.requests or w.execute_records():
            assert len(runs) == 1 and next(iter(runs)).startswith("fw_")  # one kickoff = one run
        if sc["person"] and w.provider.requests:
            assert all(r["chain"] == ["ana", "fin"] for r in w.records("decision"))


@pytest.mark.parametrize("family", FAMILIES)
def test_a_governed_model_call_and_the_tool_result_reach_the_model(family):
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        err, out = attempt(w, sc, family)
        assert err is None and "install guide" in out.raw
        assert w.executed == ["search_docs"] and len(w.provider.requests) == 2 and w.ungoverned() == []
        assert w.execute_records() == [["search_docs", "allowed"]]


@pytest.mark.parametrize("family", FAMILIES)
def test_a_streaming_llm_is_governed(family):
    sc = SCENARIOS["stream"]
    with World(sc) as w:
        crew = gov(w, make_crew(w, sc, llm=make_llm(w, family, stream=True)), sc)
        err, _ = attempt(w, sc, crew=crew)
        assert err is None and w.check(sc, executed=w.executed, error=None, family=family) == []


def test_the_async_kickoffs_are_governed_in_one_run_each():
    sc = SCENARIOS["tool_allowed"]
    with World(replies=sc["replies"] * 2) as w:
        crew = gov(w, make_crew(w, sc), sc)
        out = asyncio.run(crew.akickoff())
        assert "install guide" in out.raw and w.executed == ["search_docs"]
        out = asyncio.run(crew.kickoff_async())
        assert "install guide" in out.raw and w.executed == ["search_docs", "search_docs"]
        assert w.ungoverned() == [] and len(w.provider.requests) == 4
        runs = {r.get("run_id") for r in w.records("decision")}
        assert len(runs) == 2 and all(r.startswith("fw_") for r in runs)


# ---- the tool check, resume, second kickoff ----

def _revoke_before_execute(w, *keys):
    """A user hook registered BEFORE govern_crew: it runs ahead of ours at the tool call and revokes the grant once (an
    approval that comes back late, a checkpoint resumed after the policy changed)."""
    fired = []

    def hook(context):
        if not fired:
            fired.append(1)
            w.revoke(*keys)

    register_before_tool_call_hook(hook)
    return hook


@pytest.mark.parametrize("family", FAMILIES)
def test_resume_after_revoke_a_withheld_tool_never_runs(family):
    sc = SCENARIOS["resume_after_revoke"]
    with World(sc) as w:
        hook = _revoke_before_execute(w, *sc["during"]["revoke_before_execute"])
        try:
            err, _ = attempt(w, sc, family)
        finally:
            unregister_before_tool_call_hook(hook)
        assert err is None
        assert w.check(sc, executed=w.executed, error=err, family=family) == []
        assert w.executed == [] and w.execute_records() == [["search_docs", "withheld"]]
        assert any(r.get("reason") == "no_grant" for r in w.records("tool_decision", "execute"))
        assert len(w.provider.requests) == 2 and w.ungoverned() == []
        if family == "anthropic":  # the model was told why, in the tool result, with the code only
            assert any("AgentQila refused this tool call (no_grant)." in t for t in _tool_result_texts(w))


@pytest.mark.parametrize("family", FAMILIES)
def test_a_second_kickoff_is_a_new_run_and_sees_the_revoke(family):
    sc = SCENARIOS["tool_allowed"]
    with World(replies=[*sc["replies"], *sc["replies"]]) as w:
        crew = gov(w, make_crew(w, sc, family), sc)
        first = crew.kickoff()
        assert "install guide" in first.raw and w.executed == ["search_docs"]
        w.revoke("search_docs")
        crew.kickoff()
        assert w.executed == ["search_docs"]  # the revoke is in force: the tool did not run again
        # the reply gate already took the revoked tool's call out of the second reply (the request gate stripped it)
        assert any(r["key"] == "search_docs" and r["outcome"] in ("replaced", "withheld")
                   for r in w.records("tool_decision") if r.get("direction") in ("reply", "stream"))
        runs = {r.get("run_id") for r in w.records("decision")}
        assert len(runs) == 2 and w.ungoverned() == []  # the second kickoff is a new run


def test_kickoff_for_each_runs_copies_of_the_crew_governed_and_each_in_its_own_run():
    sc = SCENARIOS["tool_allowed"]
    with World(replies=[*sc["replies"], *sc["replies"]]) as w:
        crew = gov(w, make_crew(w, sc), sc)
        outs = crew.kickoff_for_each([{"n": 1}, {"n": 2}])
        assert len(outs) == 2 and w.executed == ["search_docs", "search_docs"] and w.ungoverned() == []
        assert len({r.get("run_id") for r in w.records("decision")}) == 2


def test_the_react_text_loop_is_checked_too():
    """An LLM without native function calling runs the ReAct text loop; its tool executions go through the same
    `pre_tool_call` point."""
    sc = SCENARIOS["resume_after_revoke"]
    react = [{"text": 'Thought: I need the docs.\nAction: search_docs\nAction Input: {"q": "install guide"}'},
             {"text": "Thought: I now know the final answer\nFinal Answer: refused or found."}]
    with World(sc, replies=react) as w:
        llm = make_llm(w, "anthropic")
        llm.supports_function_calling = lambda: False
        crew = gov(w, make_crew(w, sc, llm=llm), sc)
        w.revoke("search_docs")
        crew.kickoff()
        assert w.executed == [] and w.execute_records() == [["search_docs", "withheld"]]


def test_mcp_tools_are_keyed_mcp_server_tool_from_the_server_crewai_holds():
    ran = []

    class Files(MCPNativeTool):
        def _run(self, **kwargs):  # the MCP client would be built here: record the execution instead
            ran.append(kwargs)
            return "# README"

    def tool():
        return Files(client_factory=lambda: None, tool_name="read", tool_schema={"description": "Read a file."},
                     server_name="files")

    sc = SCENARIOS["mcp_tool"]
    reply = [{"tool_calls": [{"id": "call_mc_1", "name": "files_read", "args": {}}]}, {"text": "The README is a title."}]
    with World(sc, replies=list(reply)) as w:
        crew = gov(w, make_crew(w, sc, tools=[tool()]), sc)
        crew.kickoff()
        assert ran and w.execute_records() == [["mcp__files__read", "allowed"]]  # granted by its server `files`
    ran.clear()
    with World(sc, replies=[reply[0], {"text": "refused"}]) as w:
        crew = gov(w, make_crew(w, sc, tools=[tool()]), sc)
        w.revoke("mcp__files__read")
        crew.kickoff()
        assert ran == [] and w.execute_records() == [["mcp__files__read", "withheld"]]


def test_a_tool_that_cannot_be_checked_never_runs():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        crew = gov(w, make_crew(w, sc), sc)

        def boom(*a, **kw):
            raise RuntimeError("boom")  # not even a Refused

        w.rt.tool_call = boom
        crew.kickoff()
        assert w.executed == []


def test_a_user_hook_registered_after_cannot_lift_a_refusal():
    sc = SCENARIOS["resume_after_revoke"]
    with World(sc) as w:
        crew = gov(w, make_crew(w, sc), sc)
        w.revoke("search_docs")
        register_before_tool_call_hook(lambda context: True)  # "allow", from a hook that runs after ours
        crew.kickoff()
        assert w.executed == []


def _capture_scopes(w):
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


def test_every_model_call_and_tool_check_runs_in_the_binding_of_one_run():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        calls, checks = _capture_scopes(w)
        crew = gov(w, make_crew(w, sc), sc, conversation="chat-1")
        llm = crew.agents[0].llm
        assert all(c._client._cc_embedded.require_acting for c in (llm._client, llm._async_client))
        crew.kickoff()
        assert w.executed == ["search_docs"] and len(calls) >= 2 and len(checks) == 1
        scopes = {*calls, *checks}
        assert len(scopes) == 1  # the person, one run, the conversation: the same at every model call and tool check
        person, project, run, conversation = next(iter(scopes))
        assert person and run.startswith("fw_") and conversation == "chat-1"
        assert {tuple(r["chain"]) for r in w.records("decision")} == {("ana", "fin")}
        # outside a kickoff no person is in scope: a bare model call is refused, never widened to the app's rights
        with pytest.raises(Exception) as e:
            llm.call([{"role": "user", "content": "hi"}])
        assert getattr(refusal_in(e.value), "code", None) == "acting_required"


def test_the_project_is_in_scope_at_every_call():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        calls, checks = _capture_scopes(w)
        crew = gov(w, make_crew(w, sc), sc, project="proj-1")
        attempt(w, sc, crew=crew)  # the world has no such project: the call is refused, which is not the point here
        assert calls and {c[1] for c in calls} == {"proj-1"} and len({c[2] for c in calls}) == 1


def test_thread_becomes_a_conversation_digest_that_is_not_the_thread():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        crew = gov(w, make_crew(w, sc), sc, thread="t-1")
        crew.kickoff()
        assert w.provider.requests
        assert "t-1" not in json.dumps([r.headers for r in w.provider.requests], default=str)


# ---- what is refused at attach ----

def test_litellm_and_other_native_classes_are_refused_naming_the_governed_alternatives():
    from crewai.llm import LLM
    with World() as w:
        sc = SCENARIOS["plain"]
        for llm in (LLM(model="anthropic/claude-haiku-4-5", is_litellm=True, api_key="x"),
                    LLM(model="gemini/gemini-2.0-flash", api_key="x"),
                    LLM(model="deepseek/deepseek-chat", api_key="x")):
            err = _refused(w, make_crew(w, sc, llm=llm), "unsupported_client")
            assert type(llm).__name__ in str(err) and "AnthropicCompletion" in str(err) and "OpenAICompletion" in str(err)


def test_the_responses_api_and_look_alikes_are_refused_and_nothing_is_half_governed():
    with World() as w:
        sc = SCENARIOS["plain"]
        _refused(w, make_crew(w, sc, llm=make_llm(w, "openai", api="responses")), "unsupported_client")

        class Sub(AnthropicCompletion):
            pass

        _refused(w, make_crew(w, sc, llm=Sub(model=h.ANTH_MODEL, api_key="x")), "unsupported_client")
        good = make_llm(w, "anthropic")  # one governable agent and one not: the whole call changes nothing
        a1 = Agent(role="a", goal="g", backstory="b", llm=good)
        a2 = Agent(role="b", goal="g", backstory="b", llm=Sub(model=h.ANTH_MODEL, api_key="x"))
        crew = Crew(agents=[a1, a2], tasks=[Task(description="d", expected_output="e", agent=a1)])
        _refused(w, crew, "unsupported_client")
        assert governed_by(good._client) is None and governed_by(good._async_client) is None


def test_other_llms_the_crew_would_call_are_checked_and_model_names_are_refused():
    with World() as w:
        sc = SCENARIOS["plain"]
        _refused(w, make_crew(w, sc, manager_llm="gpt-4o", process=crewai.Process.hierarchical), "unsupported_client")
        _refused(w, make_crew(w, sc, planning=True), "unsupported_client")  # the default planning model: ungoverned
        _refused(w, make_crew(w, sc, planning=True, planning_llm="gpt-4o"), "unsupported_client")
        crew = make_crew(w, sc, planning=True, planning_llm=make_llm(w, "openai"))
        assert govern_crew(w.rt, crew) is crew  # a governed planning LLM is accepted and wrapped
        assert governed_by(crew.planning_llm._client) is w.rt
        from crewai.llm import LLM
        _refused(w, make_crew(w, sc, function_calling_llm=LLM(model="anthropic/claude-haiku-4-5", is_litellm=True,
                                                              api_key="x")), "unsupported_client")


def test_memory_and_a2a_are_refused():
    with World() as w:
        sc = SCENARIOS["plain"]
        _refused(w, make_crew(w, sc, memory=True), "unsupported_client")
        crew = make_crew(w, sc)
        crew.agents[0].a2a = [object()]
        _refused(w, crew, "unsupported_client")


def test_a_non_crew_and_bad_options_are_refused():
    with World() as w:
        with pytest.raises(Refused) as e:
            govern_crew(w.rt, object())
        assert e.value.code == "unsupported_client"
        with pytest.raises(ValueError):
            govern_crew(w.rt, make_crew(w, SCENARIOS["plain"]), user_token="not-a-token")
        with pytest.raises(ValueError):
            govern_crew(w.rt, make_crew(w, SCENARIOS["plain"]), conversation="not a valid id!")


def test_a_client_of_another_runtime_or_another_governed_crew_is_refused():
    sc = SCENARIOS["plain"]
    with World() as w, World() as other:
        llm = make_llm(w, "anthropic")
        llm._client = other.anthropic(False)  # governed by `other`
        _refused(w, make_crew(w, sc, llm=llm), "model_ungoverned")
        shared = make_llm(w, "anthropic")
        gov(w, make_crew(w, sc, llm=shared), sc)
        err = _refused(w, make_crew(w, sc, llm=shared), "unsupported_client")
        assert "own LLM objects" in str(err)


def test_govern_crew_is_idempotent_and_wraps_both_clients_in_place():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        crew = make_crew(w, sc)
        llm = crew.agents[0].llm
        sync, aio = llm._client, llm._async_client
        assert govern_crew(w.rt, crew, user_token=w.person) is crew
        assert llm._client is sync and llm._async_client is aio  # the same client objects, wrapped in place
        assert governed_by(sync) is w.rt and governed_by(aio) is w.rt
        assert govern_crew(w.rt, crew, user_token=w.person) is crew
        assert get_global_hook_list(InterceptionPoint.PRE_TOOL_CALL).count(ec._pre_tool) == 1


def test_a_deferred_client_is_built_and_wrapped_and_a_missing_key_is_refused(monkeypatch):
    with World() as w:
        llm = AnthropicCompletion(model=h.ANTH_MODEL, api_key="sk-ant-fw")
        llm._client = llm._async_client = None  # as if the key had been missing at construction
        monkeypatch.setattr(AnthropicCompletion, "_build_sync_client", lambda self: w.anthropic(False, wrap=False))
        monkeypatch.setattr(AnthropicCompletion, "_build_async_client", lambda self: w.anthropic(True, wrap=False))
        govern_crew(w.rt, make_crew(w, SCENARIOS["plain"], llm=llm))
        assert governed_by(llm._client) is w.rt and governed_by(llm._async_client) is w.rt
        broken = AnthropicCompletion(model=h.ANTH_MODEL, api_key="sk-ant-fw")
        broken._client = broken._async_client = None

        def no_key(self):
            raise ValueError("ANTHROPIC_API_KEY is required")

        monkeypatch.setattr(AnthropicCompletion, "_build_sync_client", no_key)
        _refused(w, make_crew(w, SCENARIOS["plain"], llm=broken), "unsupported_client")


# ---- changes after governing ----

def test_an_llm_swapped_in_after_governing_is_refused_before_any_request():
    sc = SCENARIOS["swap_to_ungoverned_model"]
    with World(sc) as w:
        crew = gov(w, make_crew(w, sc), sc)
        crew.agents[0].llm = make_llm(w, "anthropic", wrap=False)  # clients this runtime does not govern
        err, _ = attempt(w, sc, crew=crew)
        r = refusal_in(err)
        assert r is not None and r.code == "model_ungoverned" and r.status == 400
        assert w.check(sc, executed=w.executed, error=r) == []


def test_an_llm_put_in_during_the_kickoff_is_refused_per_call():
    """What an `llm_overlay` does at kickoff: the agent's LLM changes after the start hook ran."""
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        crew = gov(w, make_crew(w, sc), sc)

        def swap(context):  # at the first tool call: the model call after it would use a fresh, ungoverned LLM
            fresh = make_llm(w, "anthropic", wrap=False)
            context.agent.llm = fresh
            context.agent.agent_executor.llm = fresh

        register_before_tool_call_hook(swap)
        attempt(w, sc, crew=crew)
        assert len(w.provider.requests) == 1 and w.ungoverned() == []


def test_a_refusal_aborts_the_kickoff_when_the_runtime_cannot_be_asked():
    sc = SCENARIOS["control_plane_down_expired"]
    with World(sc) as w:
        err, _ = attempt(w, sc)
        r = refusal_in(err)
        assert r is not None and r.code == "policy_unavailable" and r.status == 503
        assert w.executed == [] and w.provider.requests == []


def test_a_governed_agent_outside_a_kickoff_still_has_its_tools_checked():
    from crewai.hooks.tool_hooks import ToolCallHookContext, run_before_tool_call_hooks
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        crew = gov(w, make_crew(w, sc), sc)
        w.revoke("search_docs")
        ctx = ToolCallHookContext("search_docs", {"q": "x"}, None, agent=crew.agents[0])
        with w.rt.acting_as(user_token=w.person):
            assert run_before_tool_call_hooks(ctx) is True  # blocked
        assert w.execute_records() == [["search_docs", "withheld"]]


def test_a_start_hook_that_cannot_run_aborts_the_kickoff_instead_of_running_ungoverned():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        crew = gov(w, make_crew(w, sc), sc)
        ctl = ec._ctl_of_crew(crew)

        def boom(*a, **kw):
            raise RuntimeError("boom")

        ctl.base = type("B", (), {"scope": staticmethod(boom)})()
        with pytest.raises(Exception):
            crew.kickoff()
        assert w.provider.requests == [] and w.executed == []


# ---- structure, local mode, switches ----

def test_requires_hold_and_a_missing_item_refuses(monkeypatch):
    found = fw.check_requires("crewai", ec.REQUIRES)
    assert found["crewai"]  # installed (the window itself is fw_compat's)
    monkeypatch.delattr(sys.modules["crewai.hooks.dispatch"], "HookAborted")
    with World() as w:
        with pytest.raises(Refused) as e:
            govern_crew(w.rt, make_crew(w, SCENARIOS["plain"]))
        assert e.value.code == "unsupported_framework_version" and "HookAborted" in e.value.missing


def test_local_mode_hands_the_crew_back_and_it_runs_ungoverned():
    with World(replies=[{"text": "ok"}]) as w:
        crew = make_crew(w, SCENARIOS["plain"])
        assert govern_crew(None, crew) is crew
        assert "ok" in crew.kickoff().raw
        assert len(w.ungoverned()) == 1 and w.records() == []
        assert governed_by(crew.agents[0].llm._client) is None
        assert get_global_hook_list(InterceptionPoint.PRE_TOOL_CALL) == []


def test_the_honesty_switches_make_the_scenarios_fail():
    sc = SCENARIOS["resume_after_revoke"]
    with fw_switches(CC_FW_TOOL_HOOKS="0"), World(sc) as w:
        hook = _revoke_before_execute(w, "search_docs")
        try:
            err, _ = attempt(w, sc)
        finally:
            unregister_before_tool_call_hook(hook)
        assert w.executed == ["search_docs"]  # the tool check off: a tool revoked before it ran, ran
        assert w.check(sc, executed=w.executed, error=err) != []
    with fw_switches(CC_FW_WRAP_MODELS="0"), World(SCENARIOS["tool_allowed"]) as w:
        sc = SCENARIOS["tool_allowed"]
        err, _ = attempt(w, sc)
        assert any("ungoverned provider requests" in p for p in w.check(sc, executed=w.executed, error=err))
    sc = SCENARIOS["resume_after_revoke"]
    with fw_switches(CC_FW_TOOL_HOOKS="1", CC_FW_WRAP_MODELS="1"), World(sc) as w:  # switches on: the real thing
        hook = _revoke_before_execute(w, "search_docs")
        try:
            err, _ = attempt(w, sc)
        finally:
            unregister_before_tool_call_hook(hook)
        assert w.check(sc, executed=w.executed, error=err) == []


def test_the_module_imports_no_sdk_until_used():
    code = ("import sys; import context_compiler.embedded_crewai as ec; o = object(); "
            "assert ec.govern_crew(None, o) is o; "
            "assert not any(m.split('.')[0] == 'crewai' for m in sys.modules); print('ok')")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False,
                         cwd=str(Path(__file__).resolve().parents[1]))
    assert out.stdout.strip() == "ok", out.stderr[-2000:]
