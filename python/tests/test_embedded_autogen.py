"""Governed AutoGen (context_compiler.embedded_autogen) with the REAL `autogen-agentchat` / `autogen-ext` packages over
the fake-provider harness (tests/fw_harness.py) - C3 R5b, plan 2026-11-02 T2.

Pinned here:
  - every scenario of tests/data/fw_scenarios.json through `agent.run` and `agent.run_stream` (streaming model calls),
    on both model clients (OpenAIChatCompletionClient, AnthropicChatCompletionClient);
  - `resume_after_revoke` (revoked between the model's tool request and its execution: refused, never run),
    `direct_invocation` (the workbench called with no model reply), a second run on the same agent;
  - a two-agent round-robin team (one team run = one run), an agent behind an `AgentTool`, MCP keys
    (`mcp__files__read` through `mcp_servers=`);
  - what is refused at attach with 0 provider requests (`unsupported_client`), a model client swapped in after
    governing, a client of another runtime, a missing structural assumption;
  - local mode, the honesty switches (CC_FW_TOOL_HOOKS=0 / CC_FW_WRAP_MODELS=0 make the corpus fail), no SDK import
    until used."""
from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

anthropic = pytest.importorskip("anthropic")
openai = pytest.importorskip("openai")
pytest.importorskip("autogen_agentchat")
pytest.importorskip("autogen_ext")

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fw_harness as h  # noqa: E402
from autogen_agentchat.agents import AssistantAgent, CodeExecutorAgent  # noqa: E402
from autogen_agentchat.messages import ToolCallRequestEvent  # noqa: E402
from autogen_agentchat.teams import RoundRobinGroupChat  # noqa: E402
from autogen_agentchat.tools import AgentTool  # noqa: E402
from autogen_core import CancellationToken  # noqa: E402
from autogen_core.tools import FunctionTool, TextResultContent, ToolResult, Workbench  # noqa: E402
from autogen_ext.models.anthropic import AnthropicChatCompletionClient  # noqa: E402
from autogen_ext.models.openai import AzureOpenAIChatCompletionClient, OpenAIChatCompletionClient  # noqa: E402
from autogen_ext.models.replay import ReplayChatCompletionClient  # noqa: E402
from context_compiler import embedded_autogen as ea  # noqa: E402
from context_compiler import embedded_frameworks as fw  # noqa: E402
from context_compiler.embedded import Refused  # noqa: E402
from context_compiler.embedded_autogen import govern_agent, govern_team  # noqa: E402
from context_compiler.embedded_clients import governed_by  # noqa: E402
from fw_harness import SCENARIOS, TOOLS, World, fw_switches  # noqa: E402

MODES = ["run", "run_stream"]
FAMILIES = ["anthropic", "openai"]
AGENT_SCENARIOS = [n for n in SCENARIOS if n not in ("direct_invocation", "swap_to_ungoverned_model",
                                                      "lost_identity_thread", "resume_after_revoke")]


# ---- builders ----

INFO = {"vision": False, "function_calling": True, "json_output": True, "family": "unknown",
        "structured_output": False, "multiple_system_messages": False}

def make_client(w: World, family: str, *, wrap: bool = False):
    """A real AutoGen model client whose provider client is a real SDK client onto the scripted provider."""
    if family == "anthropic":
        c = AnthropicChatCompletionClient(model=h.ANTH_MODEL, api_key="sk-ant-fw", max_tokens=256, model_info=INFO)
        c._client = w.anthropic(True, wrap=wrap)
        return c
    c = OpenAIChatCompletionClient(model=h.OPENAI_MODEL, api_key="sk-fw", model_info=INFO)
    c._client = w.openai(True, wrap=wrap)
    return c


def fn_tool(w: World, key: str, sc=None) -> FunctionTool:
    t = TOOLS[key]
    arg = next(iter(t["parameters"]["properties"]))

    def body(**kw):
        return w.run_tool(key, kw, sc)

    if arg == "q":
        def search_docs(q: str) -> str:
            return body(q=q)
        return FunctionTool(search_docs, description=t["description"], name=key)
    if arg == "repo":
        def delete_repo(repo: str) -> str:
            return body(repo=repo)
        return FunctionTool(delete_repo, description=t["description"], name=key)

    def read(path: str) -> str:
        return body(path=path)
    return FunctionTool(read, description=t["description"], name=key)


def make_agent(w: World, sc: dict, family: str = "anthropic", *, name="a", stream=False, wrap=False, tools=None,
               **kw) -> AssistantAgent:
    return AssistantAgent(name, make_client(w, family, wrap=wrap), system_message="be brief",
                          tools=tools if tools is not None else [fn_tool(w, k, sc) for k in sc["tools"]],
                          reflect_on_tool_use=True, model_client_stream=stream, **kw)


def gov(w: World, agent, sc: dict = None, **kw):
    sc = sc or w.scenario or {}
    kw.setdefault("user_token", w.person if sc.get("person") else None)
    kw.setdefault("thread", sc.get("thread"))
    return govern_agent(w.rt, agent, **kw)


async def _drive(agent, prompt, mode, on_event=None):
    if mode == "run":
        return await agent.run(task=prompt)
    last = None
    async for item in agent.run_stream(task=prompt):
        if on_event is not None:
            on_event(item)
        last = item
    return last


def drive(agent, prompt, mode, **kw):
    return asyncio.run(_drive(agent, prompt, mode, **kw))


def attempt(w, sc, family, mode, *, agent=None, **kw):
    """Play `sc` once; answers (error or None, result)."""
    w.apply_setup(sc)
    agent = agent or gov(w, make_agent(w, sc, family, stream=(mode == "run_stream")), sc)
    try:
        return None, drive(agent, sc["prompt"], mode, **kw)
    except Exception as e:  # noqa: BLE001 - checked against the scenario
        return e, None


def tool_texts(result) -> list:
    """The (content, is_error) of every tool execution result in a TaskResult."""
    out = []
    for m in getattr(result, "messages", ()):
        for r in getattr(m, "content", ()) if type(m).__name__ == "ToolCallExecutionEvent" else ():
            out.append((r.content, r.is_error))
    return out


# ---- the scenario corpus ----

@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("family", FAMILIES)
@pytest.mark.parametrize("name", AGENT_SCENARIOS)
def test_every_scenario_through_the_agent(name, family, mode):
    sc = SCENARIOS[name]
    with World(sc) as w:
        err, _ = attempt(w, sc, family, mode)
        assert w.check(sc, executed=w.executed, error=err, family=family) == []
        if sc["expect"].get("model_refusal"):
            assert isinstance(err, (anthropic.APIStatusError, openai.APIStatusError))  # the provider SDK's error too
            assert w.provider.requests == []


@pytest.mark.parametrize("family", FAMILIES)
def test_a_withheld_tool_gets_the_refusal_as_an_error_result_and_never_runs(family):
    sc = SCENARIOS["direct_invocation"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc, family), sc)
        wb = agent._workbench[0]
        res = asyncio.run(wb.call_tool("delete_repo", {"repo": "acme/api"}))
        assert isinstance(res, ToolResult) and res.is_error
        assert res.to_text() == "AgentQila refused this tool call (no_grant)."
        assert w.check(sc, executed=w.executed) == []
        assert w.provider.requests == []
        # the streaming path (AutoGen uses it for StaticStreamWorkbench) refuses the same way
        async def stream():
            return [e async for e in wb.call_tool_stream("delete_repo", {"repo": "acme/api"})]
        got = asyncio.run(stream())
        assert len(got) == 1 and got[0].is_error and w.executed == []


@pytest.mark.parametrize("mode", MODES)
def test_resume_after_revoke_between_the_request_and_the_execution(mode):
    sc = SCENARIOS["resume_after_revoke"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc, "anthropic", stream=(mode == "run_stream")), sc)

        def revoke_on_request(item):
            if isinstance(item, ToolCallRequestEvent):
                w.revoke(*sc["during"]["revoke_before_execute"])

        async def go():
            last = None
            async for item in agent.run_stream(task=sc["prompt"]):
                revoke_on_request(item)
                last = item
            return last

        res = asyncio.run(go())
        assert w.check(sc, executed=w.executed) == []
        assert [t for t in tool_texts(res)] == [("AgentQila refused this tool call (no_grant).", True)]
        assert w.ungoverned() == []


def test_a_second_run_on_the_same_agent_is_governed_and_gets_its_own_run_id():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc, "openai"), sc)
        drive(agent, sc["prompt"], "run")
        w.provider.push({"tool_calls": [{"id": "call_2", "name": "search_docs", "args": {"q": "again"}}]},
                        {"text": "Again."})
        drive(agent, sc["prompt"], "run")
        assert w.executed == ["search_docs", "search_docs"]
        assert w.execute_records() == [["search_docs", "allowed"], ["search_docs", "allowed"]]
        assert w.ungoverned() == [] and len(w.provider.requests) == 4
        runs = {r.get("run_id") for r in w.records() if r.get("kind") in ("decision", "tool_decision")}
        assert len(runs) == 2 and all(r.startswith("fw_") for r in runs)
        assert agent._cc_ctl.group.run is None and agent._cc_ctl.group.depth == 0


# ---- teams, nested agents, MCP ----

def test_a_team_run_is_one_run_and_every_member_is_governed():
    sc = SCENARIOS["parallel_tools"]
    with World(sc) as w:
        a1 = make_agent(w, sc, "anthropic", name="a1", tools=[fn_tool(w, "search_docs", sc),
                                                             fn_tool(w, "delete_repo", sc)])
        a2 = make_agent(w, sc, "anthropic", name="a2", tools=[])
        team = govern_team(w.rt, RoundRobinGroupChat([a1, a2], max_turns=2), user_token=w.person,
                           thread=sc["thread"])
        w.provider.push({"text": "Second agent."})
        res = asyncio.run(team.run(task=sc["prompt"]))
        assert res.messages
        assert w.executed == ["search_docs"] and w.ungoverned() == []
        assert len(w.provider.requests) == 3
        runs = {r.get("run_id") for r in w.records() if r.get("kind") in ("decision", "tool_decision")}
        assert len(runs) == 1  # a1's two model calls, its tool and a2's model call share the team's run
        assert isinstance(a1._model_client, ea.GovernedChatCompletionClient)
        assert isinstance(a2._model_client, ea.GovernedChatCompletionClient)


def test_an_agent_behind_an_agent_tool_is_governed_in_the_outer_run():
    sc = SCENARIOS["tool_allowed"]
    with World(replies=[{"tool_calls": [{"id": "c1", "name": "inner", "args": {"task": "go"}}]},
                        {"tool_calls": [{"id": "c2", "name": "search_docs", "args": {"q": "x"}}]},
                        {"text": "inner done"}, {"text": "outer done"}]) as w:
        inner = make_agent(w, sc, "openai", name="inner")
        outer = AssistantAgent("outer", make_client(w, "openai"), tools=[AgentTool(inner, return_value_as_last_message=True)],
                               reflect_on_tool_use=True)
        gov(w, outer, sc)
        assert isinstance(inner._model_client, ea.GovernedChatCompletionClient)
        drive(outer, "[fw:tool_allowed] go", "run")
        assert w.executed == ["search_docs"] and w.ungoverned() == []
        assert len({r.get("run_id") for r in w.records() if r.get("kind") in ("decision", "tool_decision")}) == 1


class _FilesWorkbench(Workbench):
    """A workbench of an MCP server (AutoGen's McpWorkbench does not name its server): one tool, `read`."""

    def __init__(self, w):
        self.w = w
        self.calls = []

    async def list_tools(self):
        return [{"name": "read", "description": "Read a file.", "parameters": TOOLS["mcp__files__read"]["parameters"]}]

    async def call_tool(self, name, arguments=None, cancellation_token=None, call_id=None):
        self.calls.append(name)
        out = self.w.run_tool("mcp__files__read", arguments)
        return ToolResult(name=name, result=[TextResultContent(content=out)], is_error=False)

    async def start(self): ...
    async def stop(self): ...
    async def reset(self): ...
    async def save_state(self): return {}
    async def load_state(self, state): ...


def test_an_mcp_workbench_tool_is_keyed_by_its_server():
    sc = SCENARIOS["mcp_tool"]
    with World(replies=[{"tool_calls": [{"id": "c1", "name": "read", "args": {"path": "README.md"}}]},
                        {"text": "The README is a title."}]) as w:
        wb = _FilesWorkbench(w)
        agent = AssistantAgent("a", make_client(w, "anthropic"), workbench=wb, reflect_on_tool_use=True)
        gov(w, agent, sc, mcp_servers={wb: "files"})
        drive(agent, sc["prompt"], "run")
        assert w.executed == ["mcp__files__read"]
        assert w.execute_records() == [["mcp__files__read", "allowed"]]
        # withheld: the server's tool is refused on the same key
        w.revoke("mcp__files__read")
        res = asyncio.run(agent._workbench[0].call_tool("read", {"path": "x"}))
        assert res.is_error and "no_grant" in res.to_text() and wb.calls == ["read"]


def test_on_tool_refused_raise_raises_the_refusal():
    sc = SCENARIOS["direct_invocation"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc, "anthropic"), sc, on_tool_refused="raise")
        with pytest.raises(Refused) as e:
            asyncio.run(agent._workbench[0].call_tool("delete_repo", {"repo": "acme/api"}))
        assert e.value.code == "no_grant" and w.executed == []
        with pytest.raises(ValueError):
            gov(w, make_agent(w, sc, "anthropic"), sc, on_tool_refused="nope")


# ---- attach refusals ----

def _refused(w, obj, code="unsupported_client", **kw):
    with pytest.raises(Refused) as e:
        govern_agent(w.rt, obj, **kw)
    assert e.value.code == code and e.value.status == 400
    assert w.provider.requests == []
    return e.value


def test_unsupported_model_clients_are_refused_at_attach_and_nothing_is_half_governed():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        azure = AzureOpenAIChatCompletionClient(model="gpt-4o", azure_endpoint="https://x.test", api_key="k",
                                                api_version="2024-06-01")
        r = _refused(w, AssistantAgent("az", azure))
        assert "OpenAIChatCompletionClient" in str(r)
        replay = ReplayChatCompletionClient(["hi"])
        _refused(w, AssistantAgent("rp", replay))

        class MyOpenAI(OpenAIChatCompletionClient):
            pass
        sub = MyOpenAI(model=h.OPENAI_MODEL, api_key="k")
        sub._client = w.openai(True, wrap=False)
        _refused(w, AssistantAgent("sub", sub))
        assert governed_by(sub._client) is None
        # one bad member refuses the whole team: the good agent stays untouched
        good = make_agent(w, sc, "openai", name="good")
        bad = AssistantAgent("bad", azure)
        with pytest.raises(Refused):
            govern_team(w.rt, RoundRobinGroupChat([good, bad], max_turns=1))
        assert not isinstance(good._model_client, ea.GovernedChatCompletionClient)
        assert governed_by(good._model_client._client) is None and not hasattr(good, "_cc_ctl")


def test_agents_that_execute_code_or_are_custom_are_refused():
    from autogen_ext.code_executors.local import LocalCommandLineCodeExecutor
    with World(SCENARIOS["plain"]) as w:
        _refused(w, CodeExecutorAgent("c", LocalCommandLineCodeExecutor(work_dir=".")))
        _refused(w, object())


def test_a_model_client_swapped_in_after_governing_is_refused_before_any_call():
    sc = SCENARIOS["swap_to_ungoverned_model"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc, "anthropic"), sc)
        agent._model_client = make_client(w, "anthropic", wrap=False)
        err, _ = attempt(w, sc, "anthropic", "run", agent=agent)
        assert w.check(sc, executed=w.executed, error=err, family="anthropic") == []
        assert isinstance(err, anthropic.BadRequestError)
        # its provider client replaced under the governed wrapper: refused per call
        agent2 = gov(w, make_agent(w, sc, "openai"), sc)
        agent2._model_client._client = w.openai(True, wrap=False)
        err, _ = attempt(w, sc, "openai", "run", agent=agent2)
        assert isinstance(err, Refused) and err.code == "model_ungoverned" and w.provider.requests == []


def test_a_workbench_swapped_in_after_governing_is_refused():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc, "anthropic"), sc)
        agent._workbench = [_FilesWorkbench(w)]
        err, _ = attempt(w, sc, "anthropic", "run", agent=agent)
        assert isinstance(err, Refused) and err.code == "unsupported_client" and w.provider.requests == []


def test_a_client_governed_by_another_runtime_is_refused():
    sc = SCENARIOS["plain"]
    with World(sc) as w, World(sc) as other:
        agent = make_agent(w, sc, "openai")
        agent._model_client._client = other.openai(True, wrap=True)
        _refused(w, agent, code="model_ungoverned")
        agent2 = gov(w, make_agent(w, sc, "openai"), sc)
        with pytest.raises(Refused) as e:
            govern_agent(other.rt, agent2)
        assert e.value.code == "unsupported_client"


def test_a_missing_structural_assumption_refuses_at_attach(monkeypatch):
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        monkeypatch.setattr(ea, "REQUIRES", ea.REQUIRES + ["autogen_core.tools:Workbench.no_such_hook"])
        agent = make_agent(w, sc, "openai")
        with pytest.raises(Refused) as e:
            govern_agent(w.rt, agent)
        assert e.value.code == "unsupported_framework_version" and "no_such_hook" in e.value.missing
        assert not hasattr(agent, "_cc_ctl")


def test_idempotent_and_the_client_delegates_everything():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        agent = make_agent(w, sc, "openai")
        inner = agent._model_client
        gov(w, agent, sc, user_token=w.person)
        gm = agent._model_client
        assert isinstance(gm, ea.GovernedChatCompletionClient) and gm._cc_inner is inner
        assert governed_by(inner._client) is w.rt
        assert gm.model_info["function_calling"] is True and gm.actual_usage() == inner.actual_usage()
        before = agent.on_messages
        govern_agent(w.rt, agent)
        assert agent._model_client is gm and agent.on_messages is before


# ---- local mode, switches, import ----

def test_local_mode_returns_the_objects_unchanged():
    with World(SCENARIOS["plain"]) as w:
        agent = make_agent(w, SCENARIOS["plain"], "openai")
        team = RoundRobinGroupChat([agent], max_turns=1)
        before = (agent._model_client, agent.on_messages)
        assert govern_agent(None, agent) is agent and govern_team(None, team) is team
        assert (agent._model_client, agent.on_messages) == before
        assert not hasattr(agent, "_cc_ctl") and governed_by(agent._model_client._client) is None


def test_no_autogen_import_until_used():
    code = ("import sys; import context_compiler.embedded_autogen as ea; o = object(); "
            "assert ea.govern_agent(None, o) is o; "
            "assert not any(m.startswith('autogen') for m in sys.modules), 'imported autogen'")
    import os
    subprocess.run([sys.executable, "-c", code], check=True, env={**os.environ, "CC_CORE_STRICT": "0"})


def test_markers_never_leave_the_process():
    sc = SCENARIOS["markers"]
    with World(sc) as w:
        err, _ = attempt(w, sc, "anthropic", "run")
        assert w.check(sc, executed=w.executed, error=err, family="anthropic") == []


def test_honesty_gate_tool_hooks_off_lets_a_withheld_tool_run():
    """CC_FW_TOOL_HOOKS=0: the direct call to a withheld tool runs it, so the corpus fails."""
    sc = SCENARIOS["direct_invocation"]
    with fw_switches(CC_FW_TOOL_HOOKS="0"), World(sc) as w:
        agent = gov(w, make_agent(w, sc, "anthropic"), sc)
        res = asyncio.run(agent._workbench[0].call_tool("delete_repo", {"repo": "acme/api"}))
        assert not res.is_error and w.executed == ["delete_repo"]
        assert w.check(sc, executed=w.executed) != []


def test_honesty_gate_tool_hooks_off_fails_the_resume_case():
    sc = SCENARIOS["resume_after_revoke"]
    with fw_switches(CC_FW_TOOL_HOOKS="0"), World(sc) as w:
        agent = gov(w, make_agent(w, sc, "anthropic"), sc)

        async def go():
            async for item in agent.run_stream(task=sc["prompt"]):
                if isinstance(item, ToolCallRequestEvent):
                    w.revoke(*sc["during"]["revoke_before_execute"])

        asyncio.run(go())
        assert w.executed == ["search_docs"]
        assert w.check(sc, executed=w.executed) != []


@pytest.mark.parametrize("family", FAMILIES)
def test_honesty_gate_wrap_models_off_fails_the_model_case(family):
    sc = SCENARIOS["plain"]
    with fw_switches(CC_FW_WRAP_MODELS="0"), World(sc) as w:
        err, _ = attempt(w, sc, family, "run")
        assert err is None and len(w.provider.requests) == 1
        assert w.ungoverned() != [] and w.check(sc, executed=w.executed, family=family) != []
