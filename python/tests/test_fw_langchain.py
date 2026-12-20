"""Governed LangChain v1 + LangGraph (context_compiler.embedded_langchain) with the REAL framework packages over the
fake-provider harness (tests/fw_harness.py) — C3 R5, plan 2026-10-24 Task 4.

Pinned here:
  - every scenario of tests/data/fw_scenarios.json on `create_agent` + `GovernedMiddleware`, with ChatAnthropic and
    ChatOpenAI, through `invoke`, `ainvoke`, `stream(stream_mode="messages")` and `astream_events`;
  - `resume_after_revoke` as a human-in-the-loop interrupt checkpointed in `InMemorySaver` and resumed after the grant
    was revoked (the tool does not run; the run id survives the resume);
  - `direct_invocation` through a hand-built graph whose `governed_tool_node` is fed a crafted `AIMessage.tool_calls`;
  - `swap_to_ungoverned_model` through a middleware that overrides `request.model` (`model_ungoverned`, the provider
    SDK's error class, 0 requests);
  - identity: sync tools in LangChain's executor keep the binding; a model call that loses it (a bare thread, inside a
    tool or a middleware) is refused `acting_required` with nothing attributed to the application alone;
  - LangChain does not retry a refused call: exactly one attempt reaches the governed transport (0 the provider) and
    the provider SDK's error (`PermissionDeniedError` for a 403) comes out of `agent.invoke`, also a `Refused`;
    `governed_retry()` never retries a refusal while LangChain's default `ModelRetryMiddleware` re-asks (each attempt
    refused again, none sent);
  - `govern_chat_model` gives a model its own HTTP client (LangChain caches one per base URL for every model) and
    refuses what it cannot govern; `REQUIRES` names a missing attribute; local mode hands everything back unchanged."""
from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path

import pytest

anthropic = pytest.importorskip("anthropic")
openai = pytest.importorskip("openai")
pytest.importorskip("langchain")
pytest.importorskip("langgraph")
langchain_anthropic = pytest.importorskip("langchain_anthropic")
langchain_openai = pytest.importorskip("langchain_openai")

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fw_harness as h  # noqa: E402
from context_compiler import embedded  # noqa: E402
from context_compiler import embedded_frameworks as fw  # noqa: E402
from context_compiler import embedded_langchain as el  # noqa: E402
from context_compiler.embedded import Refused  # noqa: E402
from context_compiler.embedded_clients import governed_by  # noqa: E402
from context_compiler.embedded_langchain import (  # noqa: E402
    GovernedMiddleware,
    govern_chat_model,
    governed_retry,
    governed_tool_node,
)
from fw_harness import SCENARIOS, TOOLS, World, fw_switches  # noqa: E402
from langchain.agents import create_agent  # noqa: E402
from langchain.agents.middleware import (  # noqa: E402
    AgentMiddleware,
    HumanInTheLoopMiddleware,
    ModelRetryMiddleware,
)
from langchain_anthropic import ChatAnthropic  # noqa: E402
from langchain_core.messages import AIMessage, ToolMessage  # noqa: E402
from langchain_core.tools import StructuredTool, ToolException  # noqa: E402
from langchain_openai import ChatOpenAI  # noqa: E402
from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402
from langgraph.graph import END, START, MessagesState, StateGraph  # noqa: E402
from langgraph.prebuilt import ToolNode  # noqa: E402
from langgraph.types import Command  # noqa: E402

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

FAMILIES = ["anthropic", "openai"]
MODES = ["invoke", "ainvoke", "stream", "astream_events"]
#: create_agent runs every scenario but direct_invocation (no model at all: the hand-built graph below)
AGENT_SCENARIOS = [n for n in SCENARIOS if n != "direct_invocation"]
SDK_ERROR = {"anthropic": anthropic.APIStatusError, "openai": openai.APIStatusError}
DENIED = {"anthropic": anthropic.PermissionDeniedError, "openai": openai.PermissionDeniedError}


# ---- builders ----

def chat_model(w: World, family: str, *, streaming: bool = False, govern: bool = True, **kw):
    """The real LangChain chat model of `family` whose provider clients reach the scripted provider. ChatOpenAI takes
    the HTTP clients as constructor arguments; ChatAnthropic has none, so its two clients are built exactly as it
    builds them (its own `_client_params`: key, URL, headers, max_retries=2) with the harness transport."""
    opt = {"streaming": True} if streaming else {}  # an explicit streaming=False turns LangGraph's streaming off
    if family == "anthropic":
        m = ChatAnthropic(model=h.ANTH_MODEL, api_key="sk-ant-fw", base_url=h.ANTH_URL, max_tokens=256, **opt)
        m.__dict__["_client"] = anthropic.Anthropic(**m._client_params, http_client=w.http_client())
        m.__dict__["_async_client"] = anthropic.AsyncAnthropic(**m._client_params, http_client=w.http_client(True))
    else:
        m = ChatOpenAI(model=h.OPENAI_MODEL, api_key="sk-fw", base_url=h.OPENAI_URL, **opt,
                       http_client=w.http_client(), http_async_client=w.http_client(True))
    return govern_chat_model(w.rt, m, **kw) if govern else m


def lc_tool(w: World, key: str, sc=None, body=None):
    return StructuredTool.from_function(func=body or w.tool_impl(key, sc), name=key,
                                        description=TOOLS[key]["description"], args_schema=TOOLS[key]["parameters"])


def lc_tools(w: World, sc: dict):
    return [lc_tool(w, k, sc) for k in sc["tools"]]


def _rethrow_from_thread(fn):
    box: dict = {}

    def target():  # a bare thread: the context (the binding) is not copied
        try:
            box["value"] = fn()
        except BaseException as e:  # noqa: BLE001
            box["error"] = e

    t = threading.Thread(target=target)
    t.start()
    t.join()
    if "error" in box:
        raise box["error"]
    return box["value"]


class Swapper(AgentMiddleware):
    """Overrides `request.model` (a per-call override, a fallback) with `model`."""

    def __init__(self, model):
        super().__init__()
        self.model = model

    def wrap_model_call(self, request, handler):
        return handler(request.override(model=self.model))

    async def awrap_model_call(self, request, handler):
        return await handler(request.override(model=self.model))


class Hop(AgentMiddleware):
    """Runs the rest of the model call in a bare worker thread that did not copy the context."""

    def wrap_model_call(self, request, handler):
        return _rethrow_from_thread(lambda: handler(request))

    async def awrap_model_call(self, request, handler):
        return _rethrow_from_thread(lambda: asyncio.run(handler(request)))


def drive(agent, inp, config, mode: str, **kw):
    """Run the agent once in `mode`; answers the final state values."""
    if mode == "invoke":
        agent.invoke(inp, config, **kw)
    elif mode == "stream":
        for _ in agent.stream(inp, config, stream_mode="messages", **kw):
            pass
    elif mode == "ainvoke":
        asyncio.run(agent.ainvoke(inp, config, **kw))
    else:
        async def go():
            async for _ in agent.astream_events(inp, config, version="v2", **kw):
                pass
        asyncio.run(go())
    return agent.get_state(config).values


def capture_scopes(w: World) -> list:
    """The `acting_as` scope (person?, run, conversation) in force at each model call's `begin`."""
    seen: list = []
    begin = w.rt.begin

    def observed(path, headers, body, target=None, **kw):
        a = embedded._ACTING.get()
        seen.append((a.user_token is not None, a.run, a.conversation))
        return begin(path, headers, body, target, **kw)

    w.rt.begin = observed
    return seen


def run_agent(w: World, sc: dict, family: str, mode: str, *, governed=None, extra=(), on_tool_refused="result"):
    """Play `sc` through `create_agent` + `GovernedMiddleware` (last). Answers (error or None, the agent, config)."""
    during = sc.get("during") or {}
    model = chat_model(w, family, streaming=bool(sc.get("stream")))
    middleware = list(extra)
    if during.get("swap_model"):
        middleware.append(Swapper(chat_model(w, family, govern=False)))
    if during.get("revoke_before_execute"):
        middleware.append(HumanInTheLoopMiddleware(interrupt_on={k: True for k in sc["tools"]}))
    gm = governed or GovernedMiddleware(w.rt, user_token=w.person if sc["person"] else None,
                                        on_tool_refused=on_tool_refused)
    if during.get("model_call_in") == "bare_thread":
        middleware += [gm, Hop()]  # the hop runs inside the binding: the call it makes has lost it
    else:
        middleware.append(gm)
    agent = create_agent(model, lc_tools(w, sc), middleware=middleware, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": sc["thread"]}}
    w.apply_setup(sc)
    err = None
    try:
        drive(agent, {"messages": [{"role": "user", "content": sc["prompt"]}]}, config, mode)
        if during.get("revoke_before_execute"):
            assert agent.get_state(config).interrupts, "the agent did not stop for approval"
            w.revoke(*during["revoke_before_execute"])
            drive(agent, Command(resume={"decisions": [{"type": "approve"}]}), config, mode)
    except Exception as e:  # noqa: BLE001 - checked against the scenario
        err = e
    return err, agent, config


# ---- the scenario corpus on create_agent ----

@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("family", FAMILIES)
@pytest.mark.parametrize("name", AGENT_SCENARIOS)
def test_every_scenario_on_create_agent(name, family, mode):
    sc = SCENARIOS[name]
    with World(sc) as w:
        scopes = capture_scopes(w)
        err, agent, config = run_agent(w, sc, family, mode)
        assert w.check(sc, executed=w.executed, error=err, family=family) == []
        if w.provider.requests:  # every model call sent ran in the binding: person, the invocation's run, the thread
            conv = fw.conversation_for(w.rt, "langgraph", sc["thread"])
            run = agent.get_state(config).values.get("cc_run_id")
            assert run and scopes and all(s == (sc["person"], run, conv) for s in scopes), scopes
        if sc["expect"].get("model_refusal"):
            assert isinstance(err, SDK_ERROR[family]) and isinstance(err, Refused)  # 3a: the SDK's error, also Refused
        runs = {r.get("run_id") for r in w.records() if r.get("kind") in ("decision", "tool_decision")}
        if w.provider.requests or w.execute_records():
            assert len(runs) == 1 and next(iter(runs)).startswith("fw_")  # one invocation (and its resume), one run
        if sc["person"] and w.provider.requests:
            assert all(r["chain"] == ["ana", "fin"] for r in w.records("decision"))
        if sc.get("stream") or mode in ("stream", "astream_events"):
            assert all(r.stream for r in w.provider.requests)


def test_resume_after_revoke_keeps_the_run_and_refuses_with_the_bundle_held_now():
    sc = SCENARIOS["resume_after_revoke"]
    with World(sc) as w:
        err, agent, config = run_agent(w, sc, "anthropic", "invoke")
        assert err is None and w.executed == []
        msgs = agent.get_state(config).values["messages"]
        refusal = [m for m in msgs if isinstance(m, ToolMessage)]
        assert len(refusal) == 1 and refusal[0].status == "error"
        assert refusal[0].content == "AgentQila refused this tool call (no_grant)."
        assert refusal[0].tool_call_id == "call_rr_1"
        run = agent.get_state(config).values.get("cc_run_id")
        assert run and {r["run_id"] for r in w.records("decision")} == {run}
        assert [r["run_id"] for r in w.records("tool_decision", "execute")] == [run]
        # a new invocation on the same thread is a new run
        w.provider.push({"text": "Again."})
        agent.invoke({"messages": [{"role": "user", "content": "again"}]}, config)
        assert agent.get_state(config).values["cc_run_id"] != run


def test_a_refused_tool_can_end_the_run_instead():
    sc = SCENARIOS["resume_after_revoke"]
    with World(sc) as w:
        err, _, _ = run_agent(w, sc, "openai", "invoke", on_tool_refused="raise")
        assert isinstance(err, Refused) and isinstance(err, ToolException)
        assert (err.code, err.status) == ("no_grant", 403) and w.executed == []
        assert len(w.provider.requests) == 1  # the run ended at the tool


def test_no_verdict_at_tool_time_refuses_the_tool_then_the_next_model_call():
    """FM8: the control plane goes away (bundles expired) while the run waits for approval: the tool does not run,
    and the next model call is refused for the same reason with the provider SDK's error."""
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        model = chat_model(w, "anthropic")
        agent = create_agent(model, lc_tools(w, sc), checkpointer=InMemorySaver(), middleware=[
            HumanInTheLoopMiddleware(interrupt_on={"search_docs": True}), GovernedMiddleware(w.rt, user_token=w.person)])
        config = {"configurable": {"thread_id": "t-fm8"}}
        agent.invoke({"messages": [{"role": "user", "content": sc["prompt"]}]}, config)
        w.expire_bundles()
        w.cp.down = True
        with pytest.raises(anthropic.APIStatusError) as e:
            agent.invoke(Command(resume={"decisions": [{"type": "approve"}]}), config)
        assert isinstance(e.value, Refused) and e.value.code == "policy_unavailable"
        assert w.executed == [] and len(w.provider.requests) == 1
        tm = [m for m in agent.get_state(config).values["messages"] if isinstance(m, ToolMessage)]
        assert tm == [] or tm[0].content.endswith("(policy_unavailable).")


# ---- direct invocation: a hand-built graph ----

def tool_graph(w: World, tools, **kw):
    g = StateGraph(MessagesState)
    g.add_node("tools", governed_tool_node(w.rt, tools, **kw))
    g.add_edge(START, "tools")
    g.add_edge("tools", END)
    return g.compile()


@pytest.mark.parametrize("aio", [False, True])
def test_direct_invocation_through_governed_tool_node(aio):
    sc = SCENARIOS["direct_invocation"]
    with World(sc) as w:
        graph = tool_graph(w, [lc_tool(w, "delete_repo", sc), lc_tool(w, "search_docs", sc)], user_token=w.person)
        calls = [{"id": c["id"], "name": c["name"], "args": c["args"], "type": "tool_call"} for c in sc["direct_tools"]]
        calls.append({"id": "call_di_2", "name": "search_docs", "args": {"q": "x"}, "type": "tool_call"})
        inp = {"messages": [AIMessage(content="", tool_calls=calls)]}
        out = asyncio.run(graph.ainvoke(inp)) if aio else graph.invoke(inp)
        tms = {m.tool_call_id: m for m in out["messages"] if isinstance(m, ToolMessage)}
        assert tms["call_di_1"].status == "error"
        assert tms["call_di_1"].content == "AgentQila refused this tool call (no_grant)."
        assert tms["call_di_2"].status != "error"
        assert w.executed == ["search_docs"] and w.provider.requests == []
        assert sorted(w.execute_records()) == [["delete_repo", "withheld"], ["search_docs", "allowed"]]
        assert all(r["chain"] == ["ana", "fin"] for r in w.records("tool_decision"))


def test_governed_tool_node_raise_mode_and_the_closest_binding():
    with World() as w:
        graph = tool_graph(w, [lc_tool(w, "delete_repo")], on_tool_refused="raise")
        inp = {"messages": [AIMessage(content="", tool_calls=[
            {"id": "c1", "name": "delete_repo", "args": {"repo": "a"}, "type": "tool_call"}])]}
        with pytest.raises(Refused) as e:
            graph.invoke(inp)
        assert isinstance(e.value, ToolException) and e.value.code == "no_grant" and w.executed == []
        # per-run context binds the person; the enclosing acting_as run is the run
        graph = tool_graph(w, [lc_tool(w, "search_docs")])
        with w.rt.acting_as(run="run_outer_1"):
            graph.invoke({"messages": [AIMessage(content="", tool_calls=[
                {"id": "c2", "name": "search_docs", "args": {"q": "a"}, "type": "tool_call"}])]},
                context={"cc": {"user_token": w.person}})
        rec = w.records("tool_decision", "execute")[-1]
        assert (rec["chain"], rec["run_id"], rec["outcome"]) == (["ana", "fin"], "run_outer_1", "allowed")


def test_governed_tool_node_keeps_an_inner_wrapper_inside_the_check():
    seen = []
    with World() as w:
        def inner(request, execute):
            seen.append(request.tool_call["name"])
            return execute(request)

        graph = tool_graph(w, [lc_tool(w, "delete_repo"), lc_tool(w, "search_docs")], wrap_tool_call=inner)
        graph.invoke({"messages": [AIMessage(content="", tool_calls=[
            {"id": "c1", "name": "delete_repo", "args": {"repo": "a"}, "type": "tool_call"},
            {"id": "c2", "name": "search_docs", "args": {"q": "a"}, "type": "tool_call"}])]})
        assert seen == ["search_docs"] and w.executed == ["search_docs"]


# ---- identity across LangChain's threads ----

@pytest.mark.parametrize("family", FAMILIES)
@pytest.mark.parametrize("aio", [False, True])
def test_sync_tools_in_the_executor_keep_the_binding(family, aio):
    """Parallel sync tool calls run in LangChain's executor threads (async: `run_in_executor`): each sees the person,
    the run and the conversation, and a governed model call a tool makes is the person's."""
    seen = []
    with World(replies=[{"tool_calls": [{"id": "p1", "name": "search_docs", "args": {"q": "a"}},
                                        {"id": "p2", "name": "search_docs", "args": {"q": "b"}}]},
                        {"text": "inner answer"}, {"text": "inner answer"}, {"text": "Done."}]) as w:
        model = chat_model(w, family)
        inner = chat_model(w, family)

        def body(q: str) -> str:
            a = embedded._ACTING.get()
            seen.append((threading.get_ident(), a.user_token == w.person, a.run, a.conversation))
            return inner.invoke(q).content  # a sync model call from the tool's thread

        agent = create_agent(model, [lc_tool(w, "search_docs", body=body)],
                             middleware=[GovernedMiddleware(w.rt, user_token=w.person)])
        inp, config = {"messages": [{"role": "user", "content": "go"}]}, {"configurable": {"thread_id": "t-pool"}}
        if aio:
            asyncio.run(agent.ainvoke(inp, config))
        else:
            agent.invoke(inp, config)
        assert len(seen) == 2 and all(s[1] for s in seen) and seen[0][2].startswith("fw_")
        assert len({s[2] for s in seen}) == 1 and seen[0][3] == fw.conversation_for(w.rt, "langgraph", "t-pool")
        assert any(s[0] != threading.main_thread().ident for s in seen) or aio
        assert all(r["chain"] == ["ana", "fin"] for r in w.records("decision")) and len(w.records("decision")) == 4
        assert w.ungoverned() == []


def test_a_model_call_that_lost_the_binding_in_a_tool_thread_is_refused():
    """A tool hands a model call to a bare thread: the person is gone there, and the model (bound to a person by the
    middleware) refuses `acting_required` instead of calling as the application."""
    got = {}
    with World(replies=[{"tool_calls": [{"id": "l1", "name": "search_docs", "args": {"q": "a"}}]},
                        {"text": "Done."}]) as w:
        model = chat_model(w, "anthropic")

        def body(q: str) -> str:
            try:
                _rethrow_from_thread(lambda: model.invoke(q))
            except Exception as e:  # noqa: BLE001
                got["error"] = e
            return "ok"

        agent = create_agent(model, [lc_tool(w, "search_docs", body=body)],
                             middleware=[GovernedMiddleware(w.rt, user_token=w.person)])
        agent.invoke({"messages": [{"role": "user", "content": "go"}]}, {"configurable": {"thread_id": "t-l"}})
        err = got["error"]  # a direct model call (no middleware around it): LangChain's re-raised SDK error
        assert isinstance(err, anthropic.PermissionDeniedError) and not isinstance(err, Refused)
        assert el.refusal_of(err).code == "acting_required"
        assert len(w.provider.requests) == 2  # the agent's two, not the lost one
        assert [r for r in w.records(person=False) if r.get("kind") in ("decision", "usage", "tool_decision")] == []


def test_per_run_context_binds_the_person():
    with World(SCENARIOS["tool_allowed"]) as w:
        sc = SCENARIOS["tool_allowed"]
        model = chat_model(w, "openai")
        assert not model.root_client._client._cc_embedded.require_acting
        agent = create_agent(model, lc_tools(w, sc), middleware=[GovernedMiddleware(w.rt)])
        agent.invoke({"messages": [{"role": "user", "content": sc["prompt"]}]},
                     {"configurable": {"thread_id": "t-ctx"}}, context={"cc": {"user_token": w.person}})
        assert w.check(sc, executed=w.executed) == []
        assert {tuple(r["chain"]) for r in w.records() if "chain" in r} == {("ana", "fin")}
        # the person bound per run made the model require one from then on (FM12)
        assert model.root_client._client._cc_embedded.require_acting
        with pytest.raises(TypeError):
            agent.invoke({"messages": [{"role": "user", "content": "x"}]}, {"configurable": {"thread_id": "t2"}},
                         context={"cc": "not a mapping"})


def test_without_a_person_the_app_principal_is_used_and_nothing_requires_one():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        err, _, _ = run_agent(w, sc, "anthropic", "invoke")
        assert err is None and [r["chain"] for r in w.records("decision")] == [["fin"]]


# ---- no retry of a refusal ----

def _count_attempts(model, family: str, aio: bool = False) -> list:
    """Count every attempt the provider SDK makes through the governed transport (refused or sent)."""
    client = el._sdk_client(model, family, aio)
    http = client._client
    attempts: list = []
    send = http.send
    if aio:
        async def counting(request, *a, **kw):
            attempts.append(request.url.path)
            return await send(request, *a, **kw)
    else:
        def counting(request, *a, **kw):
            attempts.append(request.url.path)
            return send(request, *a, **kw)
    http.send = counting
    return attempts


@pytest.mark.parametrize("family", FAMILIES)
@pytest.mark.parametrize("scenario,status", [("placement_off", 403), ("control_plane_down_expired", 503)])
@pytest.mark.parametrize("aio", [False, True])
def test_langchain_does_not_retry_a_refused_call(family, scenario, status, aio):
    """The pin the Task 2 review carried: a refused call (non-retryable status, `x-should-retry: false`) with the
    clients' default retries (ChatAnthropic max_retries=2, ChatOpenAI the SDK's 2) is attempted exactly once through
    the governed transport, reaches the provider 0 times, and the provider SDK's status error (also `Refused`) comes
    out of `agent.invoke`."""
    sc = SCENARIOS[scenario]
    with World(sc) as w:
        model = chat_model(w, family)
        assert el._sdk_client(model, family, aio).max_retries == 2
        attempts = _count_attempts(model, family, aio)
        agent = create_agent(model, lc_tools(w, sc), middleware=[GovernedMiddleware(w.rt, user_token=w.person)])
        w.apply_setup(sc)
        inp, config = {"messages": [{"role": "user", "content": sc["prompt"]}]}, {"configurable": {"thread_id": "t"}}
        with pytest.raises(SDK_ERROR[family]) as e:
            asyncio.run(agent.ainvoke(inp, config)) if aio else agent.invoke(inp, config)
        err = e.value
        assert isinstance(err, Refused) and err.code == sc["expect"]["model_refusal"]["code"] and err.status == status
        if status == 403:
            assert isinstance(err, DENIED[family])
        assert err.response.headers.get("x-should-retry") == "false"
        assert len(attempts) == 1 and w.provider.requests == []


@pytest.mark.parametrize("family", FAMILIES)
@pytest.mark.parametrize("scenario,default_attempts", [("control_plane_down_expired", 4), ("refused_model_call", 1)])
def test_governed_retry_never_retries_a_refusal(family, scenario, default_attempts):
    """FM23. LangChain's default `ModelRetryMiddleware` classifies by status: a 503 refusal (`policy_unavailable`) is
    retryable to it, so it re-asks (each attempt governed and refused again, none sent); a 400 refusal
    (`budget_exhausted`) is not. `governed_retry()` makes one attempt either way."""
    sc = SCENARIOS[scenario]
    code = sc["expect"]["model_refusal"]["code"]
    for retry, expected in ((governed_retry(max_retries=3, initial_delay=0, on_failure="error"), 1),
                            (ModelRetryMiddleware(max_retries=3, initial_delay=0, on_failure="error"),
                             default_attempts)):
        with World(sc) as w:
            model = chat_model(w, family)
            attempts = _count_attempts(model, family)
            agent = create_agent(model, [], middleware=[retry, GovernedMiddleware(w.rt, user_token=w.person)])
            w.apply_setup(sc)
            with pytest.raises(SDK_ERROR[family]) as e:
                agent.invoke({"messages": [{"role": "user", "content": "hi"}]}, {"configurable": {"thread_id": "t"}})
            assert isinstance(e.value, Refused) and e.value.code == code
            assert len(attempts) == expected and w.provider.requests == []  # re-asked or not, never sent
            assert w.rt.status()["errors"][code] >= expected


def test_governed_retry_predicate():
    mw = governed_retry(max_retries=1)
    assert isinstance(mw, ModelRetryMiddleware)
    assert not mw.retry_on(Refused("budget_exhausted", 429))
    assert mw.retry_on(RuntimeError("flaky")) and not mw.retry_on(KeyboardInterrupt())
    only = governed_retry(retry_on=(TimeoutError,))
    assert only.retry_on(TimeoutError()) and not only.retry_on(RuntimeError())
    with World() as w:  # a refusal that is also the SDK's error is still not retried
        client = w.anthropic()
        w.apply_setup({"setup": {"placement": "proxy_only"}})
        with pytest.raises(anthropic.PermissionDeniedError) as e:
            client.messages.create(model=h.ANTH_MODEL, max_tokens=5, messages=[{"role": "user", "content": "x"}])
        assert not mw.retry_on(e.value)


# ---- swaps, model checks ----

@pytest.mark.parametrize("family", FAMILIES)
def test_a_swapped_model_of_another_runtime_or_class_is_refused(family):
    from langchain_core.language_models.fake_chat_models import FakeListChatModel
    with World() as w, World() as other:
        for bad in (chat_model(other, family), FakeListChatModel(responses=["x"])):
            agent = create_agent(chat_model(w, family), [], middleware=[Swapper(bad), GovernedMiddleware(w.rt)])
            with pytest.raises(Refused) as e:
                agent.invoke({"messages": [{"role": "user", "content": "hi"}]})
            assert e.value.code == "model_ungoverned" and e.value.status == 400
        assert w.provider.requests == [] and other.provider.requests == []


def test_middleware_placed_first_cannot_see_an_inner_swap():
    """Recorded limit (plan section 7): LangChain makes the first middleware the outermost; a swap made inside it is
    invisible to it. Placed last (as documented) it is refused (the scenario corpus)."""
    with World(replies=[{"text": "x"}]) as w:
        agent = create_agent(chat_model(w, "anthropic"), [],
                             middleware=[GovernedMiddleware(w.rt), Swapper(chat_model(w, "anthropic", govern=False))])
        agent.invoke({"messages": [{"role": "user", "content": "hi"}]})
        assert len(w.ungoverned()) == 1


# ---- govern_chat_model ----

@pytest.mark.parametrize("family", FAMILIES)
def test_govern_chat_model_gives_the_model_its_own_http_client(family):
    """LangChain hands every model with the same base URL one cached HTTP client; governing must not govern the
    siblings (nor leave a sibling looking governed)."""
    with World() as w:
        make = (lambda: ChatAnthropic(model=h.ANTH_MODEL, api_key="k", base_url="https://shared.test")) \
            if family == "anthropic" else \
            (lambda: ChatOpenAI(model=h.OPENAI_MODEL, api_key="k", base_url="https://shared.test/v1"))
        a, b = make(), make()
        for aio in (False, True):
            assert el._sdk_client(a, family, aio)._client is el._sdk_client(b, family, aio)._client  # LangChain's cache
        assert govern_chat_model(w.rt, a, require_acting=True) is a
        for aio in (False, True):
            ca, cb = el._sdk_client(a, family, aio), el._sdk_client(b, family, aio)
            assert ca._client is not cb._client and governed_by(ca) is w.rt and governed_by(cb) is None
            assert ca._client._cc_embedded.require_acting
            assert str(ca._client.base_url).startswith("https://shared.test")
            with pytest.raises(Refused):
                fw.ensure_governed(w.rt, cb)
        assert govern_chat_model(w.rt, a) is a  # twice: no change, still requires a person
        assert el._sdk_client(a, family, False)._client._cc_embedded.require_acting


def test_govern_chat_model_refuses_what_it_cannot_govern():
    from langchain_core.language_models.fake_chat_models import FakeListChatModel
    with World() as w:
        with pytest.raises(Refused) as e:
            govern_chat_model(w.rt, FakeListChatModel(responses=["x"]))
        assert (e.value.code, e.value.status) == ("unsupported_client", 400)
        responses = ChatOpenAI(model=h.OPENAI_MODEL, api_key="k", base_url=h.OPENAI_URL, use_responses_api=True)
        with pytest.raises(openai.BadRequestError) as e:
            govern_chat_model(w.rt, responses)
        assert isinstance(e.value, Refused) and e.value.code == "unsupported_client"
        assert governed_by(responses.root_client) is None
        pinned = govern_chat_model(w.rt, ChatOpenAI(model=h.OPENAI_MODEL, api_key="k", base_url=h.OPENAI_URL))
        assert pinned.use_responses_api is False
        pinned.use_responses_api = True  # flipped after attach: refused per call
        agent = create_agent(pinned, [], middleware=[GovernedMiddleware(w.rt)])
        with pytest.raises(openai.BadRequestError) as e:
            agent.invoke({"messages": [{"role": "user", "content": "hi"}]})
        assert e.value.code == "model_ungoverned"
        assert w.provider.requests == []


def test_requires_hold_and_a_renamed_attribute_refuses(monkeypatch):
    found = fw.check_requires("langchain", el.REQUIRES)
    for pkg, window in fw.SUPPORTED["langchain"].items():
        assert found[pkg], pkg  # installed (the window itself is fw_compat's: min and latest both run this)
    monkeypatch.delattr(ChatAnthropic, "_async_client")  # a seeded refactor: the attribute moved
    with World() as w:
        m = ChatAnthropic(model=h.ANTH_MODEL, api_key="k")
        with pytest.raises(Refused) as e:
            govern_chat_model(w.rt, m)
        assert e.value.code == "unsupported_framework_version" and "_async_client" in e.value.missing
        assert governed_by(m._client) is None  # nothing half-governed


# ---- local mode, honesty switches ----

def test_local_mode_hands_everything_back():
    m = ChatAnthropic(model=h.ANTH_MODEL, api_key="k")
    assert govern_chat_model(None, m) is m and "_client" not in m.__dict__
    node = governed_tool_node(None, [StructuredTool.from_function(func=lambda q: q, name="t", description="d")])
    assert type(node) is ToolNode
    with World(replies=[{"tool_calls": [{"id": "x1", "name": "delete_repo", "args": {"repo": "a"}}]},
                        {"text": "ok"}]) as w:
        agent = create_agent(chat_model(w, "anthropic", govern=False), [lc_tool(w, "delete_repo")],
                             middleware=[GovernedMiddleware(None)])
        agent.invoke({"messages": [{"role": "user", "content": "go"}]})
        assert w.executed == ["delete_repo"] and len(w.ungoverned()) == 2 and w.records() == []


def test_the_honesty_switches_make_the_scenarios_fail():
    sc = SCENARIOS["resume_after_revoke"]
    with fw_switches(CC_FW_TOOL_HOOKS="0"), World(sc) as w:
        err, _, _ = run_agent(w, sc, "anthropic", "invoke")
        assert "search_docs executed" in w.check(sc, executed=w.executed, error=err)
    sc = SCENARIOS["tool_allowed"]
    with fw_switches(CC_FW_WRAP_MODELS="0"), World(sc) as w:
        err, _, _ = run_agent(w, sc, "openai", "invoke")
        assert "ungoverned provider requests: 2" in w.check(sc, executed=w.executed, error=err)


def test_the_module_imports_no_framework_until_used():
    import subprocess
    code = ("import sys; import context_compiler.embedded_langchain as el; o = object(); "
            "assert el.govern_chat_model(None, o) is o; "
            "assert not any(m.split('.')[0] in ('langchain', 'langgraph', 'langchain_anthropic', 'langchain_openai') "
            "for m in sys.modules); print('ok')")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False,
                         cwd=str(Path(__file__).resolve().parents[1]))
    assert out.stdout.strip() == "ok", out.stderr[-2000:]
