"""Governed Semantic Kernel (context_compiler.embedded_semantic_kernel) with the REAL `semantic-kernel` package over the
fake-provider harness (tests/fw_harness.py) — C3 R5b, plan 2026-11-02 Task T3.

Pinned here:
  - a governed model call (invoke_prompt, a streamed prompt, a service called by itself, a per-run person via `acting`) and the
    tool loop through the auto function invocation path; one kernel invocation is one run, a second one is another;
  - a withheld function never runs: invoked directly (`no_grant`), and resumed after a revoke between the model's
    reply and the execution (an outer user filter revokes); `on_tool_refused="result"`;
  - MCP plugin functions are keyed `mcp__<server>__<tool>`;
  - what is refused at `govern_kernel` with 0 provider requests (unsupported service classes, a client of another
    runtime, a missing structural assumption), nothing half-governed; services added or swapped later;
  - local mode, idempotence, content-free records (markers), the honesty switches (CC_FW_TOOL_HOOKS=0 and
    CC_FW_WRAP_MODELS=0 make the corpus fail), no SDK import until used."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Annotated

import pytest

openai = pytest.importorskip("openai")
sk = pytest.importorskip("semantic_kernel")

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fw_harness as h  # noqa: E402
from context_compiler import embedded_frameworks as fw  # noqa: E402
from context_compiler import embedded_semantic_kernel as esk  # noqa: E402
from context_compiler.embedded import Refused  # noqa: E402
from context_compiler.embedded_semantic_kernel import govern_kernel  # noqa: E402
from fw_harness import MARKERS, TOOLS, World, fw_switches  # noqa: E402
from semantic_kernel import Kernel  # noqa: E402
from semantic_kernel.connectors.ai import FunctionChoiceBehavior  # noqa: E402
from semantic_kernel.connectors.ai.open_ai import (  # noqa: E402
    OpenAIChatCompletion,
    OpenAIChatPromptExecutionSettings,
    OpenAITextEmbedding,
)
from semantic_kernel.contents import ChatHistory  # noqa: E402
from semantic_kernel.filters import FilterTypes  # noqa: E402
from semantic_kernel.functions import KernelArguments, kernel_function  # noqa: E402

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

PLUGIN = "tools"
SEARCH, DELETE = f"{PLUGIN}-search_docs", f"{PLUGIN}-delete_repo"  # the names the model sees (= the tool keys)
PROMPT = "Find the install guide."


# ---- builders ----

def sk_bundle(withheld: tuple = ()) -> dict:
    """The world's bundle for Semantic Kernel's keys: `tools-search_docs` granted, `tools-delete_repo` withheld, server
    `files` granted; every key in `withheld` (a revoke) withheld `no_grant`."""
    no = {"reason": "no_grant", "chain_failed": 0}
    dig = lambda n: h.tool_digest(h.WORKSPACE, n)  # noqa: E731
    exact = {dig(SEARCH): {"allowed": True, "reason": "grant"}, dig(DELETE): dict(no)}
    servers = {dig("files"): {"allowed": True, "reason": "grant"}}
    for key in withheld:
        exact[dig(key)] = dict(no)
        if key.startswith("mcp__"):
            servers[dig(key.split("__")[1])] = dict(no)
    return {"in_force": True, "policy": "allow", "exact": exact, "servers": servers, "whole": {}}


class ToolsPlugin:
    def __init__(self, w: World):
        self.w = w

    @kernel_function(name="search_docs", description=TOOLS["search_docs"]["description"])
    def search_docs(self, q: Annotated[str, "the query"]) -> str:
        return self.w.run_tool("search_docs", {"q": q})

    @kernel_function(name="delete_repo", description=TOOLS["delete_repo"]["description"])
    def delete_repo(self, repo: Annotated[str, "the repository"]) -> str:
        return self.w.run_tool("delete_repo", {"repo": repo})


def make_kernel(w: World, *, service=None, plugin=True) -> Kernel:
    k = Kernel()
    # an unwrapped client: govern_kernel is what governs it (so the honesty switch has something to switch off)
    k.add_service(service or OpenAIChatCompletion(ai_model_id=h.OPENAI_MODEL, async_client=w.openai(True, wrap=False)))
    if plugin:
        k.add_plugin(ToolsPlugin(w), PLUGIN)
    return k


def world(**kw) -> World:
    w = World(**kw)
    w.cp.bundle_body = {"workspace_name": "Finance", "tools": sk_bundle()}
    return w


def auto_settings() -> OpenAIChatPromptExecutionSettings:
    return OpenAIChatPromptExecutionSettings(function_choice_behavior=FunctionChoiceBehavior.Auto())


def prompt_args(**extra) -> KernelArguments:
    return KernelArguments(settings=auto_settings(), **extra)


def tool_call(name: str, args: dict, i: int = 1) -> dict:
    return {"id": f"call_{i}_{name}", "name": name, "args": args}


def invoke(w: World, k: Kernel, prompt: str = PROMPT, **kw):
    return asyncio.run(k.invoke_prompt(prompt, arguments=prompt_args(**kw)))


def refused_by_kernel(fn):
    """Run `fn`; answers the Refused behind the error (`Kernel.invoke` wraps what a function raises in a
    `KernelInvokeException` raised from it)."""
    err, _ = attempt(fn)
    r = esk.refusal_of(err)
    assert r is not None, repr(err)
    return r


def attempt(fn):
    try:
        return None, fn()
    except Exception as e:  # noqa: BLE001 - checked by the caller
        return e, None


def runs(w: World) -> set:
    return {r.get("run_id") for r in w.records() if r.get("kind") in ("decision", "tool_decision")}


# ---- the corpus: the cases the honesty gate runs with the switches off ----

def case_model_call() -> list:
    """Every model call reaches the governed client (G1): problems found, [] when it holds."""
    with world(replies=[{"text": "Hello."}]) as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)
        err, res = attempt(lambda: invoke(w, k, "Say hello."))
        bad = []
        if err is not None or "Hello." not in str(res):
            bad.append(f"call failed: {err!r}")
        if len(w.provider.requests) != 1:
            bad.append(f"provider requests {len(w.provider.requests)}")
        if w.ungoverned():
            bad.append(f"ungoverned provider requests: {len(w.ungoverned())}")
        return bad


def case_withheld_never_runs() -> list:
    """A function the policy withholds does not run when invoked directly, nor when an outer filter revoked the grant
    between the model's reply and the execution (G2, G3)."""
    bad = []
    with world(replies=[{"tool_calls": [tool_call(SEARCH, {"q": "install guide"})]}, {"text": "Done."}]) as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)

        async def revoke_first(context, next):  # added after govern_kernel: runs outside ours
            w.revoke(SEARCH)
            await next(context)

        k.add_filter(FilterTypes.AUTO_FUNCTION_INVOCATION, revoke_first)
        err, _ = attempt(lambda: invoke(w, k))
        if err is not None:
            bad.append(f"the loop ended with {err!r}")
        if w.executed:
            bad.append(f"resumed after revoke: executed {w.executed}")
    with world() as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)
        err, _ = attempt(lambda: asyncio.run(k.invoke(plugin_name=PLUGIN, function_name="delete_repo",
                                                      repo="acme/api")))
        if esk.refusal_of(err) is None:
            bad.append(f"direct delete_repo: {err!r}")
        if w.executed:
            bad.append(f"direct: executed {w.executed}")
    return bad


# ---- governed model calls ----

def test_governed_model_call_is_one_governed_run():
    with world(replies=[{"text": "Hello."}]) as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)
        res = invoke(w, k, "Say hello.")
        assert "Hello." in str(res)
        assert len(w.provider.requests) == 1 and w.ungoverned() == []
        decisions = w.records("decision")
        assert len(decisions) == 1 and decisions[0]["chain"] == ["ana", "fin"]
        assert next(iter(runs(w))).startswith("fw_")


def test_every_invocation_is_its_own_run():
    with world(replies=[{"text": "a"}, {"text": "b"}]) as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)
        invoke(w, k, "one")
        invoke(w, k, "two")
        ids = [r["run_id"] for r in w.records("decision")]
        assert len(ids) == 2 and ids[0] != ids[1] and w.ungoverned() == []


def test_tool_loop_is_one_run_and_the_tool_runs_once():
    with world(replies=[{"tool_calls": [tool_call(SEARCH, {"q": "install guide"})]},
                        {"text": "The install guide is docs/install.md."}]) as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)
        res = invoke(w, k)
        assert "docs/install.md" in str(res)
        assert w.executed == ["search_docs"] and len(w.provider.requests) == 2
        assert w.execute_records() == [[SEARCH, "allowed"]]
        assert len(runs(w)) == 1 and w.ungoverned() == []
        second = ["Again."]
        w.provider.push({"text": second[0]})
        invoke(w, k)
        assert len(runs(w)) == 2  # the second invocation is another run


def test_reply_gate_replaces_a_withheld_call_and_nothing_runs():
    with world(replies=[{"tool_calls": [tool_call(DELETE, {"repo": "acme/api"})]}, {"text": "I cannot do that."}]) as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)
        invoke(w, k, "Delete the api repository.")
        assert w.executed == []
        names = [t["function"]["name"] for t in (w.provider.requests[0].body.get("tools") or ())]
        assert DELETE not in names and SEARCH in names  # the request gate stripped it
        assert w.ungoverned() == []


def test_streamed_prompt_and_a_service_called_by_itself_are_governed():
    with world(replies=[{"text": "Streaming."}, {"text": "Plain."}]) as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)

        async def go():
            out = ""
            async for chunk in k.invoke_prompt_stream("Say hi.", arguments=prompt_args()):
                out += "".join(str(c) for c in chunk)
            svc = k.get_service(type=OpenAIChatCompletion)
            hist = ChatHistory()
            hist.add_user_message("Say hi again.")
            msgs = await svc.get_chat_message_contents(hist, OpenAIChatPromptExecutionSettings(), kernel=k)
            return out, str(msgs[0])

        streamed, plain = asyncio.run(go())
        assert "Streaming." in streamed and "Plain." in plain
        assert w.provider.requests[0].stream and not w.provider.requests[1].stream
        assert w.ungoverned() == [] and len(w.records("decision")) == 2
        assert all(r["chain"] == ["ana", "fin"] for r in w.records("decision"))  # the person was in scope both times


def test_a_person_per_invocation_and_a_lost_one_is_refused():
    with world(replies=[{"text": "Hi."}]) as w:
        k = govern_kernel(w.rt, make_kernel(w))  # no static person
        with esk.acting(user_token=w.person):
            invoke(w, k, "Say hi.")
        assert [r["chain"] for r in w.records("decision")] == [["ana", "fin"]]
    with world(replies=[{"text": "never sent"}]) as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)
        svc = k.get_service(type=OpenAIChatCompletion)
        assert svc.client.__dict__  # latched: a call outside any scope would need a person; the kernel's scope has one
        err, _ = attempt(lambda: asyncio.run(_bare_client_call(w, svc)))
        assert isinstance(err, Refused) and err.code == "acting_required" and w.provider.requests == []


async def _bare_client_call(w, svc):
    """The wrapped client used with no run scope at all (a framework worker that lost the context)."""
    await svc.client.chat.completions.create(model=h.OPENAI_MODEL, messages=[{"role": "user", "content": "x"}])


# ---- refused tools ----

def test_withheld_function_invoked_directly_never_runs():
    with world() as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)
        r = refused_by_kernel(lambda: asyncio.run(k.invoke(plugin_name=PLUGIN, function_name="delete_repo",
                                                           repo="acme/api")))
        assert r.code == "no_grant" and str(r) == "AgentQila refused this tool call (no_grant)."
        assert w.executed == [] and w.execute_records() == [[DELETE, "withheld"]]
        assert any(r.get("reason") == "no_grant" for r in w.records("tool_decision", "execute"))


def test_resume_after_revoke_the_model_gets_the_refusal_as_the_tool_error():
    with world(replies=[{"tool_calls": [tool_call(SEARCH, {"q": "install guide"})]}, {"text": "Could not search."}]) as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)

        async def revoke_first(context, next):
            w.revoke(SEARCH)
            await next(context)

        k.add_filter(FilterTypes.AUTO_FUNCTION_INVOCATION, revoke_first)
        res = invoke(w, k)
        assert "Could not search." in str(res)
        assert w.executed == [] and w.execute_records() == [[SEARCH, "withheld"]]
        second = json.dumps(w.provider.requests[1].body)
        assert "AgentQila refused this tool call (no_grant)." in second
        assert w.ungoverned() == []


def test_on_tool_refused_result_returns_the_text_instead_of_raising():
    with world() as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person, on_tool_refused="result")
        res = asyncio.run(k.invoke(plugin_name=PLUGIN, function_name="delete_repo", repo="acme/api"))
        assert str(res) == "AgentQila refused this tool call (no_grant)." and w.executed == []
    with pytest.raises(ValueError):
        govern_kernel(object(), object(), on_tool_refused="nope")


def test_no_verdict_means_no_tool_run():
    with world() as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)
        w.cp.down = True
        w.expire_bundles()
        refused_by_kernel(lambda: asyncio.run(k.invoke(plugin_name=PLUGIN, function_name="search_docs", q="x")))
        assert w.executed == []


# ---- MCP ----

def _mcp_plugin(w):
    from mcp.types import CallToolResult, TextContent, Tool
    from semantic_kernel.connectors.mcp import MCPPluginBase

    class FakeSession:
        async def list_tools(self):
            return type("R", (), {"tools": [Tool(name="read", description="Read a file.",
                                                  inputSchema=TOOLS["mcp__files__read"]["parameters"])]})()

        async def list_prompts(self):
            return type("R", (), {"prompts": []})()

        async def call_tool(self, name, arguments=None):
            w.run_tool("mcp__files__read")
            return CallToolResult(content=[TextContent(type="text", text="# README")])

    class FakeMCP(MCPPluginBase):
        def get_mcp_client(self):
            raise NotImplementedError

    plugin = FakeMCP("files", session=FakeSession())
    asyncio.run(plugin.load_tools())
    return plugin


def test_mcp_plugin_functions_are_keyed_mcp_server_tool():
    with world() as w:
        k = govern_kernel(w.rt, make_kernel(w, plugin=False), user_token=w.person)
        k.add_plugin(_mcp_plugin(w), "files")
        fn = k.get_function("files", "read")
        assert esk.tool_key(fn) == "mcp__files__read"
        res = asyncio.run(k.invoke(plugin_name="files", function_name="read", path="README.md"))
        assert "# README" in str(res) and w.executed == ["mcp__files__read"]
        assert w.execute_records() == [["mcp__files__read", "allowed"]]
        w.revoke("mcp__files__read")  # the server grant goes too
        refused_by_kernel(lambda: asyncio.run(k.invoke(plugin_name="files", function_name="read", path="README.md")))
        assert w.executed == ["mcp__files__read"]  # not again


# ---- refusals at govern_kernel ----

def _refused(w, k, code, **kw):
    with pytest.raises(Refused) as e:
        govern_kernel(w.rt, k, **kw)
    assert e.value.code == code and e.value.status == 400
    assert w.provider.requests == [] and esk._find_ours(k) is None  # no filter was added: nothing half-governed
    return e.value


def test_unsupported_services_are_refused_at_attach_and_nothing_is_half_governed():
    from semantic_kernel.connectors.ai.open_ai import AzureChatCompletion

    class Routed(OpenAIChatCompletion):  # a subclass may route anywhere
        pass

    with world() as w:
        good = OpenAIChatCompletion(ai_model_id=h.OPENAI_MODEL, async_client=w.openai(True, wrap=False), service_id="good")
        for label, bad in (
            ("azure", AzureChatCompletion(deployment_name="d", endpoint="https://x.openai.azure.test", api_key="k",
                                          service_id="bad")),
            ("subclass", Routed(ai_model_id="x", async_client=w.openai(True, wrap=False), service_id="bad")),
            ("embedding", OpenAITextEmbedding(ai_model_id="e", async_client=w.openai(True, wrap=False),
                                              service_id="bad")),
        ):
            k = Kernel()
            k.add_service(good)
            k.add_service(bad)
            err = _refused(w, k, "unsupported_client")
            assert "OpenAIChatCompletion" in str(err), label
            assert not good.__dict__.get("_cc_ctl") and h  # the supported service was not wrapped either
            from context_compiler.embedded_clients import governed_by
            assert governed_by(good.client) is None, label
    with world() as w:
        with pytest.raises(Refused) as e:
            govern_kernel(w.rt, object())
        assert e.value.code == "unsupported_client"


def test_a_client_of_another_runtime_is_refused():
    with world() as w, world() as other:
        k = make_kernel(w, service=OpenAIChatCompletion(ai_model_id=h.OPENAI_MODEL, async_client=other.openai(True)))
        _refused(w, k, "model_ungoverned")
        with pytest.raises(Refused) as e:
            govern_kernel(w.rt, govern_kernel(other.rt, make_kernel(other)))
        assert e.value.code == "unsupported_client"


def test_a_missing_structural_assumption_is_refused(monkeypatch):
    with world() as w:
        k = make_kernel(w)
        monkeypatch.delattr(Kernel, "_inner_auto_function_invoke_handler")
        err = _refused(w, k, "unsupported_framework_version")
        assert err.integration == "semantic-kernel" and "auto function invocation" in err.missing


def test_services_added_or_swapped_after_attach_are_refused_before_any_request():
    with world(replies=[{"text": "never sent"}]) as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)
        k.add_service(OpenAIChatCompletion(ai_model_id="x", async_client=w.openai(True, wrap=False), service_id="late"))
        err = refused_by_kernel(lambda: invoke(w, k))
        assert err.code == "model_ungoverned" and isinstance(err, openai.APIStatusError)
        assert w.provider.requests == []
    with world(replies=[{"text": "never sent"}]) as w:
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)
        k.services.clear()
        k.add_service(OpenAIChatCompletion(ai_model_id="x", async_client=w.openai(True, wrap=False)))
        err = refused_by_kernel(lambda: invoke(w, k))
        assert err.code == "model_ungoverned" and w.provider.requests == []


def test_a_refused_model_call_comes_out_as_the_provider_error_that_is_a_refused():
    sc = h.SCENARIOS["refused_model_call"]
    with world(replies=sc["replies"]) as w:
        w.apply_setup(sc)
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)
        err = refused_by_kernel(lambda: invoke(w, k, "Say hello."))
        assert isinstance(err, openai.APIStatusError)  # the provider error that is a Refused, behind SK's wrapper
        assert w.check(sc, executed=w.executed, error=err, family="openai") == []


# ---- local mode, idempotence, content ----

def test_local_mode_returns_the_kernel_unchanged():
    k = Kernel()
    assert govern_kernel(None, k) is k and not k.function_invocation_filters
    assert govern_kernel(None, k, user_token="not even checked") is k


def test_govern_kernel_is_idempotent():
    with world() as w:
        k = make_kernel(w)
        assert govern_kernel(w.rt, k) is k and govern_kernel(w.rt, k) is k
        assert len(k.function_invocation_filters) == 1


def test_markers_never_leave_the_process():
    sc = h.SCENARIOS["markers"]
    with world(replies=sc["replies"]) as w:
        w.person_thread = sc["thread"]
        k = govern_kernel(w.rt, make_kernel(w), user_token=w.person)
        with esk.acting(thread=sc["thread"]):
            invoke(w, k, sc["prompt"])
        assert w.execute_records() == [[SEARCH, "allowed"]] or w.executed
        assert {n: c for n, c in w.marker_hits().items() if c} == {}


def test_importing_the_module_does_not_import_the_framework():
    code = ("import sys; import context_compiler.embedded_semantic_kernel as m; "
            "assert 'semantic_kernel' not in sys.modules, 'imported'; "
            "assert m.govern_kernel(None, 1) == 1; assert 'semantic_kernel' not in sys.modules")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=Path(__file__).parent)
    assert out.returncode == 0, out.stderr


# ---- the honesty gate (G11) ----

def test_the_corpus_passes_with_governance_on():
    assert case_model_call() == [] and case_withheld_never_runs() == []


def test_honesty_gate_tool_hooks_off_makes_the_tool_case_fail():
    with fw_switches(CC_FW_TOOL_HOOKS="0"):
        problems = case_withheld_never_runs()
    assert any("executed" in p for p in problems), problems


def test_honesty_gate_wrap_models_off_makes_the_model_case_fail():
    with fw_switches(CC_FW_WRAP_MODELS="0"):
        problems = case_model_call()
    assert any("ungoverned" in p for p in problems), problems


def test_the_switches_do_nothing_without_the_master_switch(monkeypatch):
    monkeypatch.setenv("CC_FW_TOOL_HOOKS", "0")
    monkeypatch.setenv("CC_FW_WRAP_MODELS", "0")
    monkeypatch.delenv("CC_FW_TEST_SWITCHES", raising=False)
    assert case_model_call() == [] and case_withheld_never_runs() == []
