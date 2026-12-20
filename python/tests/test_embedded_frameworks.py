"""The framework middleware's shared glue (context_compiler.embedded_frameworks) and the scenario harness
(tests/fw_harness.py, tests/data/fw_scenarios.json) — C3 R5, plan 2026-10-24 Task 3.

Pinned here:
  - `tool_key` maps a framework tool (and its MCP server) to the key the model sees, and nothing else;
  - refusal texts carry the code only, whatever the refusal held;
  - `ensure_governed` refuses an unwrapped client and one governed by another runtime (`model_ungoverned`);
  - `check_requires` refuses (`unsupported_framework_version`) naming the missing item, never half-attaches;
  - local mode (`rt=None`) hands the framework object back unchanged;
  - `check_tool` never allows a tool whose verdict cannot be had;
  - the bindings enter the right scope (person, run, conversation digest), and never put a thread id in a record;
  - every scenario plays through the reference loop (a plain wrapped client + the glue) to its expectations on
    Anthropic and OpenAI chat, and the G11 test switches make the expectations fail when governance is off."""
from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

import pytest

anthropic = pytest.importorskip("anthropic")
openai = pytest.importorskip("openai")

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fw_harness as h  # noqa: E402
from fw_harness import MARKERS, SCENARIOS, World, fw_switches, run_reference  # noqa: E402

from context_compiler import embedded  # noqa: E402
from context_compiler import embedded_frameworks as fw  # noqa: E402
from context_compiler.embedded import Refused, ToolVerdict  # noqa: E402

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")
#: fw + BLAKE3-keyed(derive_key("context-compiler conversation-id v1", vault), "langgraph\0t-1"), as in
#: test_embedded_run_binding.py (the harness world uses the same golden vault key)
CONVERSATION_VECTOR = "fwe1849dab70e65b260410c6df342ff8"


@pytest.fixture
def w():
    with World() as world:
        yield world


# ---- tool_key ----

@pytest.mark.parametrize("name,server,key", [
    ("search_docs", None, "search_docs"),
    ("search_docs", "", "search_docs"),
    ("read", "files", "mcp__files__read"),
    ("mcp__files__read", "files", "mcp__files__read"),      # already the model's name: kept
    ("mcp__files__read", None, "mcp__files__read"),
    ("mcp__other__read", "files", "mcp__files__mcp__other__read"),  # another server's prefix is not ours to strip
    ("Bash", None, "Bash"),
    ("not a key!", None, "not a key!"),                       # validity is the core's to decide (invalid_tool)
    ("read", "my-server", "mcp__my-server__read"),
])
def test_tool_key_mapping(name, server, key):
    assert fw.tool_key(name, server) == key


def test_tool_key_types():
    with pytest.raises(TypeError):
        fw.tool_key(None)
    with pytest.raises(TypeError):
        fw.tool_key("x", 3)


def test_an_invalid_key_is_withheld_by_the_core_not_passed(w):
    check = fw.check_tool(w.rt, fw.tool_key("not a key!"))
    assert (check.allowed, check.code) == (False, "invalid_tool")


# ---- refusal texts ----

def test_refusal_texts_carry_only_the_code():
    v = ToolVerdict(False, "no_grant", "withheld", "req_1")
    assert fw.refusal_for(v) == "AgentQila refused this tool call (no_grant)."
    r = Refused("policy_unavailable", 503, body={"error": {"message": "secret prompt text"}})
    assert fw.refusal_for(r) == "AgentQila refused this tool call (policy_unavailable)."
    assert fw.refusal_for("acting_required") == "AgentQila refused this tool call (acting_required)."
    # a code that is not a plain code never reaches the text
    for odd in ("ccmarkerprompt <b>", "x" * 65, "A", "", "no grant"):
        assert fw.refusal_for(odd) == "AgentQila refused this tool call (refused)."
    assert fw.REFUSAL_TEXT.format(code="x") == "AgentQila refused this tool call (x)."
    with pytest.raises(TypeError):
        fw.refusal_for(3)


# ---- ensure_governed, wrap_client ----

def test_ensure_governed_accepts_only_this_runtimes_clients(w):
    governed = w.anthropic()
    assert fw.ensure_governed(w.rt, governed) is governed
    assert fw.ensure_governed(w.rt, w.openai()) is not None
    http = w.rt.governed_http("anthropic")
    assert fw.ensure_governed(w.rt, http) is http
    with pytest.raises(Refused) as e:
        fw.ensure_governed(w.rt, w.anthropic(wrap=False))
    assert (e.value.code, e.value.status) == ("model_ungoverned", 400)
    assert "not governed" in e.value.body["error"]["message"]
    with pytest.raises(Refused) as e:
        fw.ensure_governed(w.rt, object())
    assert e.value.code == "model_ungoverned"
    with World() as other:
        foreign = other.anthropic()
        with pytest.raises(Refused) as e:
            fw.ensure_governed(w.rt, foreign)
        assert e.value.code == "model_ungoverned" and "another runtime" in e.value.body["error"]["message"]
    assert w.rt.status()["errors"]["model_ungoverned"] == 3
    assert w.provider.requests == []


def test_wrap_client_wraps_and_the_switch_turns_it_off(w):
    client = fw.wrap_client(w.rt, w.anthropic(wrap=False), require_acting=True)
    assert h.embedded_clients.governed_by(client) is w.rt
    with fw_switches(CC_FW_WRAP_MODELS="0"):
        bare = fw.wrap_client(w.rt, w.anthropic(wrap=False))
        assert h.embedded_clients.governed_by(bare) is None
        assert fw.ensure_governed(w.rt, bare) is bare  # the per-call check is off with it
    with pytest.raises(Refused):
        fw.ensure_governed(w.rt, bare)


def test_switches_are_read_only_with_the_test_flag(monkeypatch):
    monkeypatch.setenv("CC_FW_TOOL_HOOKS", "0")
    monkeypatch.setenv("CC_FW_WRAP_MODELS", "0")
    monkeypatch.delenv("CC_FW_TEST_SWITCHES", raising=False)
    assert fw.tool_hooks_enabled() and fw.wrap_models_enabled()
    monkeypatch.setenv("CC_FW_TEST_SWITCHES", "yes")
    assert fw.tool_hooks_enabled() and fw.wrap_models_enabled()
    monkeypatch.setenv("CC_FW_TEST_SWITCHES", "1")
    assert not fw.tool_hooks_enabled() and not fw.wrap_models_enabled()


# ---- check_requires, SUPPORTED ----

def test_check_requires_names_the_missing_item():
    ok = ["json:dumps", "logging:Logger.info", ("a predicate", lambda: True)]
    assert fw.check_requires("nothing", ok) == {}
    cases = [("json:not_there", "json:not_there"), ("no_such_module_xyz:Thing", "no_such_module_xyz:Thing"),
             ("logging:Logger.no_attr", "logging:Logger.no_attr"),
             (("hook accepts wrap_tool_call", lambda: False), "hook accepts wrap_tool_call"),
             (("raises", lambda: 1 / 0), "raises")]
    for item, label in cases:
        with pytest.raises(Refused) as e:
            fw.check_requires("langchain", ok + [item, "json:loads"])
        assert (e.value.code, e.value.status) == ("unsupported_framework_version", 400)
        assert e.value.missing == label and e.value.integration == "langchain"
        assert label in str(e.value) and label in e.value.body["error"]["message"]


def test_supported_window_warns_and_still_attaches(monkeypatch, caplog):
    monkeypatch.setitem(fw.SUPPORTED, "probe", {"pytest": {"min": None, "latest": "0.0.1"},
                                               "not-installed-pkg-xyz": {"min": "1.0", "latest": "2.0"}})
    with caplog.at_level(logging.WARNING, logger=fw.logger.name):
        got = fw.check_requires("probe", [])
    assert got["pytest"] and got["not-installed-pkg-xyz"] is None
    assert any("outside the tested window" in r.getMessage() for r in caplog.records)
    assert set(fw.SUPPORTED) >= {"langchain", "openai-agents", "claude-agent", "strands"}
    for packages in fw.SUPPORTED.values():
        for window in packages.values():
            assert set(window) == {"min", "latest"} and window["latest"]


# ---- local mode ----

def test_local_mode_returns_the_object_unchanged(caplog):
    agent = object()
    with caplog.at_level(logging.INFO, logger=fw.logger.name):
        assert fw.local_passthrough(agent, "govern_probe_once") is agent
        assert fw.local_passthrough(agent, "govern_probe_once") is agent
    assert sum("local mode" in r.getMessage() for r in caplog.records) == 1  # logged once


def test_the_glue_module_imports_without_a_runtime():
    import subprocess
    code = ("import sys; from context_compiler import embedded_frameworks as fw; o = object(); "
            "assert fw.local_passthrough(o, 'x') is o; "
            "assert 'anthropic' not in sys.modules and 'openai' not in sys.modules; print('ok')")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert out.stdout.strip() == "ok", out.stderr[-2000:]


# ---- runs, conversations, bindings ----

def test_new_run_ids_are_core_ids():
    a, b = fw.new_run_id(), fw.new_run_id()
    assert a != b and a.startswith("fw_") and len(a) == 35 and embedded.ok_id(a)


def test_conversation_for_is_the_cores_keyed_digest(w):
    assert fw.conversation_for(w.rt, "langgraph", "t-1") == CONVERSATION_VECTOR
    assert fw.conversation_for(w.rt, "strands", "t-1") != CONVERSATION_VECTOR  # the framework separates
    assert embedded.conversation_valid(fw.conversation_for(w.rt, "langgraph", "user@example.com"))
    for bad in ("", "x" * 1025):
        with pytest.raises(ValueError):
            fw.conversation_for(w.rt, "langgraph", bad)
    with pytest.raises(TypeError):
        fw.conversation_for(w.rt, "langgraph", None)


def test_binding_validation_and_repr(w):
    with pytest.raises(ValueError):
        fw.Binding(user_token="not a token")
    with pytest.raises(ValueError):
        fw.Binding(conversation="a b")
    with pytest.raises(TypeError):
        fw.Binding(project=3)
    with pytest.raises(TypeError):
        fw.Binding(context_source="nope")
    b = fw.Binding(user_token=w.person, thread="user@example.com")
    assert w.person not in repr(b) and "example" not in repr(b)
    assert b.requires_person and fw.Binding(context_source=lambda c: None).requires_person
    assert not fw.Binding(project="prj_team", thread="t").requires_person


def test_binding_resolve_lays_the_per_run_context_over(w):
    static = fw.Binding(user_token=w.person, project="prj_team", conversation="conv_static",
                        context_source=lambda ctx: ctx.get("cc"))
    assert static.resolve(None) is static
    assert static.resolve({"other": 1}) is static
    per_run = static.resolve({"cc": {"project": "prj_personal_fin", "thread": "t-9"}})
    assert (per_run.user_token, per_run.project, per_run.thread, per_run.conversation) == (
        w.person, "prj_personal_fin", "t-9", None)  # a per-run thread drops the static conversation
    bo = w.cp.token("bo")
    assert static.resolve({"cc": {"user_token": bo}}).user_token == bo
    with pytest.raises(TypeError):
        static.resolve({"cc": ["not", "a", "mapping"]})


def test_binding_scope_enters_person_run_and_conversation(w):
    run = fw.new_run_id()
    with fw.Binding(user_token=w.person, project="prj_team", thread="t-1").scope(w.rt, "langgraph", run):
        now = embedded._ACTING.get()
        assert (now.user_token, now.project, now.run) == (w.person, "prj_team", run)
        assert now.conversation == CONVERSATION_VECTOR
        w.rt.tool_call("search_docs")
    with fw.Binding(conversation="conv_explicit", thread="t-1").scope(w.rt, "langgraph"):
        assert embedded._ACTING.get().conversation == "conv_explicit"  # an explicit conversation wins
    assert embedded._ACTING.get().user_token is None  # left
    rec = w.records("tool_decision", "execute")[0]
    assert rec["run_id"] == run and rec["chain"] == ["ana", "fin"]


def test_binding_ascope_follows_await_and_fetches_off_the_loop(w):
    async def go():
        assert not w.rt.inline_ok(None)  # cold: the digest's bundle fetch runs in a worker thread
        async with fw.Binding(user_token=w.person, thread="t-1").ascope(w.rt, "langgraph", "run_async"):
            await asyncio.sleep(0)
            now = embedded._ACTING.get()
            return now.user_token, now.run, now.conversation

    assert asyncio.run(go()) == (w.person, "run_async", CONVERSATION_VECTOR)


def test_a_scope_with_no_bundle_leaves_the_refusal_to_the_call(w):
    w.cp.down = True
    with fw.Binding(user_token=w.person, thread="t-1").scope(w.rt, "langgraph", "run_down"):
        assert embedded._ACTING.get().conversation is None
        with pytest.raises(anthropic.APIStatusError) as e:  # the call refuses, in the SDK's own error class
            w.anthropic().messages.create(model=h.ANTH_MODEL, max_tokens=5, messages=[{"role": "user", "content": "x"}])
        assert isinstance(e.value, Refused) and e.value.code == "policy_unavailable"
    assert w.provider.requests == []


# ---- check_tool ----

def test_check_tool_allows_withholds_and_fails_closed(w):
    ok = fw.check_tool(w.rt, "search_docs")
    assert ok.allowed and ok.text is None and ok.verdict.code == "grant" and ok.error is None
    no = fw.check_tool(w.rt, "delete_repo")
    assert not no.allowed and no.text == "AgentQila refused this tool call (no_grant)."
    mcp = fw.check_tool(w.rt, fw.tool_key("read", "files"))
    assert mcp.allowed and mcp.code == "grant"  # granted by its server
    person = fw.check_tool(w.rt, "search_docs", require_acting=True)
    assert (person.allowed, person.code) == (False, "acting_required") and person.error is not None
    w.drop_bundles()
    w.cp.down = True
    down = fw.check_tool(w.rt, "search_docs")
    assert (down.allowed, down.code, down.verdict) == (False, "policy_unavailable", None)
    assert down.text == "AgentQila refused this tool call (policy_unavailable)."
    assert w.execute_records() == [["search_docs", "allowed"], ["delete_repo", "withheld"],
                                   ["mcp__files__read", "allowed"]]


def test_acheck_tool(w):
    async def go():
        with w.rt.acting_as(user_token=w.person):
            return await fw.acheck_tool(w.rt, "search_docs", require_acting=True), await fw.acheck_tool(
                w.rt, "delete_repo")

    ok, no = asyncio.run(go())
    assert ok.allowed and not no.allowed and no.code == "no_grant"


def test_the_tool_hook_switch(w):
    with fw_switches(CC_FW_TOOL_HOOKS="0"):
        assert fw.check_tool(w.rt, "delete_repo") == fw.ToolCheck(True, "switched_off")
        assert asyncio.run(fw.acheck_tool(w.rt, "delete_repo")).allowed
    assert w.execute_records() == []  # nothing was asked
    assert not fw.check_tool(w.rt, "delete_repo").allowed


# ---- the harness ----

@pytest.mark.parametrize("family", ["anthropic", "openai"])
@pytest.mark.parametrize("name", list(SCENARIOS))
def test_every_scenario_plays_to_its_expectations(name, family):
    sc = SCENARIOS[name]
    with World(sc) as world:
        out = run_reference(world, sc, family)
        assert world.check(sc, executed=world.executed, error=out.error, family=family) == []
        assert out.executed == world.executed


@pytest.mark.parametrize("family", ["anthropic", "openai"])
@pytest.mark.parametrize("name", ["tool_withheld_by_reply_gate", "parallel_tools"])
def test_a_streamed_reply_gate_counts_as_withholding(name, family):
    """A streamed reply records its gate decision as direction `stream` (not `reply`); `reply_withheld` accepts both
    (found by Task 4: LangGraph's messages stream streams every model call)."""
    sc = {**SCENARIOS[name], "stream": True}
    with World(sc) as world:
        out = run_reference(world, sc, family)
        assert world.check(sc, executed=world.executed, error=out.error, family=family) == []
        assert any(r["direction"] == "stream" for r in world.records("tool_decision"))


def test_the_scripts_are_complete():
    assert list(SCENARIOS) == [
        "plain", "tool_allowed", "tool_withheld_by_reply_gate", "resume_after_revoke", "direct_invocation", "mcp_tool",
        "parallel_tools", "stream", "stream_moderation_block", "refused_model_call", "control_plane_down_expired",
        "placement_off", "swap_to_ungoverned_model", "lost_identity_thread", "markers"]
    for sc in SCENARIOS.values():
        assert set(sc) >= {"name", "about", "prompt", "person", "thread", "tools", "replies", "expect"}
        for key in sc["tools"]:
            assert key in h.TOOLS
        for reply in sc["replies"]:
            assert set(reply) <= {"text", "tool_calls", "usage"}
    assert set(MARKERS) == {"prompt", "tool_args", "tool_output", "thread"}
    mk = SCENARIOS["markers"]
    blob = str(mk)
    assert all(m in blob for m in MARKERS.values())


@pytest.mark.parametrize("family", ["anthropic", "openai"])
def test_the_provider_renders_json_and_sse_the_sdks_parse(w, family):
    w.provider.push({"text": "a", "tool_calls": [{"id": "c1", "name": "search_docs", "args": {"q": "x"}}]},
                    {"text": "b", "tool_calls": [{"id": "c2", "name": "search_docs", "args": {"q": "y"}}]})
    tools = h.tool_specs(["search_docs"], family)
    whole = h._model_call(family, w.client(family), [{"role": "user", "content": "hi"}], tools, False)
    streamed = h._model_call(family, w.client(family), [{"role": "user", "content": "hi"}], tools, True)
    for reply, text, arg in ((whole, "a", "x"), (streamed, "b", "y")):
        _, calls, got = h._assistant_turn(family, reply)
        assert got == text and calls == [{"id": calls[0]["id"], "name": "search_docs", "args": {"q": arg}}]
    assert [r.stream for r in w.provider.requests] == [False, True]
    assert [r.family for r in w.provider.requests] == [family, family]
    assert w.ungoverned() == [] and all(r.request_id for r in w.provider.requests)
    h._model_call(family, w.client(family), [{"role": "user", "content": "hi"}], [], False)
    assert w.provider.extra == 1  # the script ran out: the default answer


def test_ungoverned_requests_are_caught(w):
    h._model_call("anthropic", w.anthropic(wrap=False), [{"role": "user", "content": "hi"}], [], False)
    h._model_call("anthropic", w.anthropic(), [{"role": "user", "content": "hi"}], [], False)
    assert [r.request_id is None for r in w.provider.requests] == [True, False]
    assert len(w.ungoverned()) == 1
    assert w.check({"expect": {}}, executed=[]) == ["ungoverned provider requests: 1"]


def test_revoke_moves_the_epoch_and_the_runtime_refetches(w):
    with w.rt.acting_as(user_token=w.person):
        assert fw.check_tool(w.rt, "search_docs").allowed
    fetched = w.cp.calls["/api/runtime/policy"]
    w.revoke("search_docs", "mcp__files__read")
    assert w.cp.calls["/api/runtime/policy"] > fetched and w.cp.auth_epoch == 2
    with w.rt.acting_as(user_token=w.person):
        assert fw.check_tool(w.rt, "search_docs").code == "no_grant"
        assert fw.check_tool(w.rt, fw.tool_key("read", "files")).code == "no_grant"
        assert fw.check_tool(w.rt, "delete_repo").code == "no_grant"
    assert w.cp.calls["/api/runtime/policy"] == fetched + 1  # (the person's bundle; the app's was never held)


def test_the_world_runs_as_the_app_service_principal_and_the_person(w):
    w.rt.tool_call("search_docs")
    with w.rt.acting_as(user_token=w.person):
        w.rt.tool_call("search_docs")
    assert w.cp.calls["/oauth/token"] == 1  # the app's credential is a service principal
    assert [r["chain"] for r in w.records("tool_decision")] == [["fin"], ["ana", "fin"]]
    with World(credential="token") as tok:
        tok.rt.tool_call("search_docs")
        assert tok.cp.calls["/oauth/token"] == 0


def test_marker_scan_has_a_positive_control(w):
    w.rt.tool_call("search_docs")
    hits = w.marker_hits({"key": "search_docs", "absent": MARKERS["prompt"]})
    assert hits["key"] > 0 and hits["absent"] == 0  # the scan sees uploaded bytes (a tool key is in them)
    assert any(r.get("kind") == "tool_decision" for b in w.uploaded() for r in b["records"])


def test_the_honesty_switches_make_the_expectations_fail():
    """G11 in miniature: with tool checks off the revoked tool runs; with model wrapping off requests are ungoverned."""
    sc = SCENARIOS["resume_after_revoke"]
    with fw_switches(CC_FW_TOOL_HOOKS="0"), World(sc) as world:
        out = run_reference(world, sc, "anthropic")
        bad = world.check(sc, executed=world.executed, error=out.error)
        assert "search_docs executed" in bad
    sc = SCENARIOS["tool_allowed"]
    with fw_switches(CC_FW_WRAP_MODELS="0"), World(sc) as world:
        out = run_reference(world, sc, "openai")
        bad = world.check(sc, executed=world.executed, error=out.error)
        assert "ungoverned provider requests: 2" in bad


def test_no_thread_id_or_token_reaches_the_control_plane(w):
    sc = SCENARIOS["markers"]
    with World(sc) as world:
        out = run_reference(world, sc, "anthropic")
        assert out.error is None
        world.flush()
        blob = world.sent_bytes()
        assert world.person.encode() not in blob.replace(b"x-cc-user-token: " + world.person.encode(), b"")
        assert MARKERS["thread"].encode() not in blob

