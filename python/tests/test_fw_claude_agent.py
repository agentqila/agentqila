"""Governed Claude Agent SDK (context_compiler.embedded_claude_agent) — C3 R5, plan 2026-10-24 Task 9.

Unit tests (no CLI): the options transformation, the hook merge order, the hook's deny shape, the detection arithmetic,
local mode, the refusals at attach.

`slow` tests drive the REAL Claude Code CLI bundled with `claude-agent-sdk` (skipped when it does not start) through the
relay (Task 8) to a real HTTP fake provider (the fw_harness scripted provider): every CLI model request must pass the
relay (`w.ungoverned() == []`), a withheld tool is stripped by the request gate / replaced by the reply gate, a tool
revoked after a deferral is denied by the hook, an in-process SDK MCP server's tool is checked as `mcp__<server>__<tool>`,
a refused model call surfaces as `Refused` (also `ClaudeSDKError`), and a CLI redirected around the relay by a settings
file is detected after the turn. `test_cli_default_traffic_inventory` records every path / host the CLI used.

The CLI runs with a temporary `CLAUDE_CONFIG_DIR` and cwd and a fake API key; nothing of the user's is read or written."""
from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

claude_agent_sdk = pytest.importorskip("claude_agent_sdk")
pytest.importorskip("anthropic")

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fw_harness as h  # noqa: E402
from claude_agent_sdk import (  # noqa: E402
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ClaudeSDKError,
    HookMatcher,
    ResultMessage,
    SystemMessage,
    create_sdk_mcp_server,
    tool,
)
from context_compiler import embedded_claude_agent as eca  # noqa: E402
from context_compiler import embedded_frameworks as fw  # noqa: E402
from context_compiler import embedded_relay  # noqa: E402
from context_compiler.embedded import Refused  # noqa: E402
from context_compiler.embedded_claude_agent import (  # noqa: E402
    GovernedClaudeSDKClient,
    GovernedOptions,
    govern_options,
    governed_query,
)
from fw_harness import World  # noqa: E402
from test_embedded_relay import Upstream  # noqa: E402

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

CLI_TOOLS = {"Read": "granted", "Bash": "withheld"}


# ---- a world whose bundle knows the CLI's own tool names ----

def cli_bundle_tools(withheld: tuple = ()) -> dict:
    """The harness bundle plus `Read` (granted) and `Bash` (withheld `no_grant`)."""
    out = h.bundle_tools_base(withheld)
    no = {"reason": "no_grant", "chain_failed": 0}
    out["exact"][h.tool_digest(h.WORKSPACE, "Read")] = {"allowed": True, "reason": "grant"}
    out["exact"][h.tool_digest(h.WORKSPACE, "Bash")] = dict(no)
    for key in withheld:   # a revoke of a CLI tool
        if key in CLI_TOOLS:
            out["exact"][h.tool_digest(h.WORKSPACE, key)] = dict(no)
    return out


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(h, "bundle_tools_base", h.bundle_tools, raising=False)
    monkeypatch.setattr(h, "bundle_tools", cli_bundle_tools)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-fake-for-the-cli-test")
    monkeypatch.delenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", raising=False)
    with World(replies=[]) as w:
        yield w


def new_options(tmp_path, **kw) -> ClaudeAgentOptions:
    cfg = tmp_path / "claude-config"
    cwd = tmp_path / "cwd"
    cfg.mkdir(exist_ok=True)
    cwd.mkdir(exist_ok=True)
    env = {"CLAUDE_CONFIG_DIR": str(cfg), **kw.pop("env", {})}
    kw.setdefault("system_prompt", "Be brief.")
    kw.setdefault("max_turns", 6)
    kw.setdefault("setting_sources", [])
    return ClaudeAgentOptions(env=env, cwd=str(cwd), **kw)


def fake_result(**usage) -> ResultMessage:
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                         session_id="s", usage=usage or None)


def run(coro):
    return asyncio.run(coro)


# =============================== unit tests (no CLI) ===============================

def test_requires_hold_for_the_installed_sdk():
    found = fw.check_requires(eca.INTEGRATION, eca.REQUIRES)
    assert found["claude-agent-sdk"]


def test_options_transformation(world, monkeypatch, tmp_path):
    for k in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"):
        monkeypatch.setenv(k, "1")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://llm.example.test/anthropic")
    app_hook = HookMatcher(matcher="Bash", hooks=[lambda *a: None])
    other = HookMatcher(matcher=None, hooks=[lambda *a: None])
    opts = new_options(tmp_path, env={"FOO": "bar", "CLAUDE_CODE_USE_BEDROCK": "1"},
                       hooks={"PreToolUse": [app_hook], "PostToolUse": [other]})
    before_env, before_hooks = dict(opts.env), {k: list(v) for k, v in opts.hooks.items()}
    with govern_options(world.rt, opts, user_token=world.person, project="p1") as go:
        assert isinstance(go, GovernedOptions) and go.options is not opts
        e = go.options.env
        assert e["ANTHROPIC_BASE_URL"] == go.relay.url and e["ANTHROPIC_BASE_URL"].startswith("http://127.0.0.1:")
        assert e["FOO"] == "bar" and e["CLAUDE_CONFIG_DIR"] == opts.env["CLAUDE_CONFIG_DIR"]
        for k in eca.PROVIDER_SWITCHES:
            assert e[k] == ""
        assert e[eca.QUIET] == "1"
        # the hook: appended LAST on PreToolUse, no matcher; the application's own hooks untouched and in order
        pre = go.options.hooks["PreToolUse"]
        assert pre[0] is app_hook and len(pre) == 2 and pre[1].matcher is None
        assert pre[1].hooks == [go.pre_tool_use]
        assert go.options.hooks["PostToolUse"] == [other]
        # the application's own object is not modified
        assert opts.env == before_env and {k: list(v) for k, v in opts.hooks.items()} == before_hooks
        # a session id is known up front (the conversation of the first model call)
        assert go.options.session_id and opts.session_id is None
        assert go.relay.port > 0 and "127.0.0.1" in go.relay.url


def test_quiet_traffic_is_the_applications_choice(world, monkeypatch, tmp_path):
    with govern_options(world.rt, new_options(tmp_path, env={eca.QUIET: "0"})) as go:
        assert go.options.env[eca.QUIET] == "0"
    monkeypatch.setenv(eca.QUIET, "0")
    with govern_options(world.rt, new_options(tmp_path)) as go:
        assert eca.QUIET not in go.options.env


def test_session_ids(world, tmp_path):
    sid = "11111111-2222-3333-4444-555555555555"
    with govern_options(world.rt, new_options(tmp_path, session_id=sid)) as go:
        assert go.options.session_id == sid
    with govern_options(world.rt, new_options(tmp_path, resume=sid)) as go:
        assert go.options.session_id is None and go.options.resume == sid
        assert go._seen_session == sid
    with govern_options(world.rt, new_options(tmp_path, continue_conversation=True)) as go:
        assert go.options.session_id is None and go._seen_session is None


def test_default_options_are_accepted(world):
    with govern_options(world.rt, None) as go:
        assert isinstance(go.options, ClaudeAgentOptions)


@pytest.mark.parametrize("key", ["ANTHROPIC_BASE_URL", "anthropic_base_url"])
def test_options_setting_the_base_url_are_refused(world, tmp_path, key):
    live = list(embedded_relay._LIVE)
    with pytest.raises(Refused) as ei:
        govern_options(world.rt, new_options(tmp_path, env={key: "http://127.0.0.1:1"}))
    assert ei.value.code == "model_ungoverned" and isinstance(ei.value, ClaudeSDKError)
    assert list(embedded_relay._LIVE) == live   # no relay was started for it


@pytest.mark.parametrize("settings", ['{"env": {"ANTHROPIC_BASE_URL": "http://x"}}', '{"apiKeyHelper": "echo k"}',
                                      '{"env": {"CLAUDE_CODE_USE_BEDROCK": "1"}}'])
def test_inline_settings_that_redirect_are_refused(world, tmp_path, settings):
    with pytest.raises(Refused) as ei:
        govern_options(world.rt, new_options(tmp_path, settings=settings))
    assert ei.value.code == "model_ungoverned"


def test_a_proxy_url_upstream_is_embedded_behind_proxy(world, monkeypatch, tmp_path):
    world.cp.bundle_body = {**world.cp.bundle_body, "proxy_urls": ["https://cc-proxy.example.test"]}
    world.drop_bundles()
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://cc-proxy.example.test")
    with pytest.raises(Refused) as ei:
        govern_options(world.rt, new_options(tmp_path))
    assert ei.value.code == "embedded_behind_proxy" and isinstance(ei.value, ClaudeSDKError)
    assert ei.value.component == "middleware"


def test_not_an_options_object_is_refused(world):
    with pytest.raises(Refused) as ei:
        govern_options(world.rt, {"env": {}})
    assert ei.value.code == "unsupported_client"


def test_bad_on_tool_refused(world):
    with pytest.raises(ValueError):
        govern_options(world.rt, None, on_tool_refused="ignore")


def test_custom_transport_is_refused(world):
    async def go():
        async for _ in governed_query(world.rt, prompt="x", transport=object()):
            pass
    with pytest.raises(Refused) as ei:
        run(go())
    assert ei.value.code == "unsupported_client"
    with pytest.raises(Refused):
        GovernedClaudeSDKClient(world.rt, None, transport=object())


def test_a_missing_structural_assumption_refuses(world, monkeypatch):
    monkeypatch.setattr(eca, "REQUIRES", eca.REQUIRES + ["claude_agent_sdk:NoSuchThing"])
    with pytest.raises(Refused) as ei:
        govern_options(world.rt, None)
    assert ei.value.code == "unsupported_framework_version" and ei.value.missing == "claude_agent_sdk:NoSuchThing"


def test_local_mode_hands_everything_back(tmp_path):
    opts = new_options(tmp_path)
    assert govern_options(None, opts) is opts
    c = GovernedClaudeSDKClient(None, opts)
    assert isinstance(c, ClaudeSDKClient) and c.options is opts and c.governed is None


def test_the_client_is_a_claude_sdk_client(world):
    c = GovernedClaudeSDKClient(world.rt, None, user_token=world.person)
    try:
        assert isinstance(c, ClaudeSDKClient) and isinstance(c, GovernedClaudeSDKClient)
        assert c.governed is not None and c.options is c.governed.options
    finally:
        c.governed.close()


def test_relay_closed_when_connect_fails(world, tmp_path):
    async def go():
        c = GovernedClaudeSDKClient(world.rt, new_options(tmp_path, cli_path=str(tmp_path / "no-such-cli")))
        relay = c.governed.relay
        with pytest.raises(Exception):
            await c.connect()
        return relay
    relay = run(go())
    assert relay._closed
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", relay.port), timeout=1)


# ---- the hook ----

def call_hook(go, tool, **extra):
    data = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {}, "tool_use_id": "t1", **extra}
    return run(go.pre_tool_use(data, "t1", {"signal": None}))


def deny_shape(text, stop=False):
    out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                  "permissionDecisionReason": text}}
    if stop:
        out["continue_"] = False
        out["stopReason"] = text
    return out


def test_hook_allows_by_saying_nothing(world, tmp_path):
    """A granted tool: `{}` — never an explicit `allow`, which would override the application's own permission rules."""
    with govern_options(world.rt, new_options(tmp_path), user_token=world.person) as go:
        assert call_hook(go, "search_docs") == {}
        assert call_hook(go, "Read") == {}
        assert call_hook(go, "mcp__files__read") == {}   # granted by its server
    assert world.execute_records() == [["search_docs", "allowed"], ["Read", "allowed"],
                                       ["mcp__files__read", "allowed"]]


def test_hook_denies_a_withheld_tool_with_the_code_only(world, tmp_path):
    with govern_options(world.rt, new_options(tmp_path), user_token=world.person) as go:
        out = call_hook(go, "delete_repo", tool_input={"repo": "ccmarkerargs2b8e44"})
    assert out == deny_shape("AgentQila refused this tool call (no_grant).")
    assert "ccmarkerargs2b8e44" not in json.dumps(out)
    assert world.execute_records() == [["delete_repo", "withheld"]]


def test_hook_check_is_the_one_run_of_the_turn_and_the_session_conversation(world, tmp_path):
    with govern_options(world.rt, new_options(tmp_path), user_token=world.person) as go:
        run_id = go.begin_turn()
        call_hook(go, "search_docs")
        call_hook(go, "search_docs")
        recs = world.records("tool_decision", "execute")
        assert len(recs) == 2 and {r.get("run_id") for r in recs} <= {run_id, None}
        assert go.run == run_id and go.begin_turn() != run_id
    assert go._seen_session == go.options.session_id


def test_hook_stops_the_run_when_no_verdict_can_be_had(world, tmp_path):
    """No bundle at all (control plane down, every held bundle expired): FM8, the tool is denied and the run stops."""
    with govern_options(world.rt, new_options(tmp_path), user_token=world.person) as go:
        world.apply_setup({"setup": {"control_plane": "down", "bundles": "expired"}})
        out = call_hook(go, "search_docs")
    assert out == deny_shape("AgentQila refused this tool call (policy_unavailable).", stop=True)


def test_hook_requires_the_person_it_was_bound_with(world, tmp_path):
    with govern_options(world.rt, new_options(tmp_path)) as go:   # no person: the application's own principal
        assert call_hook(go, "search_docs") == {}
    with govern_options(world.rt, new_options(tmp_path), user_token=world.person) as go:
        assert go._binding.requires_person
        assert call_hook(go, "search_docs") == {}


def test_hook_never_raises(world, tmp_path):
    with govern_options(world.rt, new_options(tmp_path), user_token=world.person) as go:
        assert call_hook(go, None) == deny_shape("AgentQila refused this tool call (invalid_tool).")
        world.rt.close()
        out = call_hook(go, "search_docs")
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny" and out["continue_"] is False


def test_hook_with_the_test_switch_off_allows(world, tmp_path):
    with h.fw_switches(CC_FW_TOOL_HOOKS="0"):
        with govern_options(world.rt, new_options(tmp_path), user_token=world.person) as go:
            assert call_hook(go, "delete_repo") == {}


def test_on_tool_refused_raise_ends_the_turn_with_the_refusal(world, tmp_path):
    with govern_options(world.rt, new_options(tmp_path), user_token=world.person, on_tool_refused="raise") as go:
        go.begin_turn()
        out = call_hook(go, "delete_repo")
        assert out["continue_"] is False and out["hookSpecificOutput"]["permissionDecision"] == "deny"
        with pytest.raises(Refused) as ei:
            run(go.finish_turn(fake_result()))
        assert isinstance(ei.value, ClaudeSDKError) and ei.value.result is not None
        go.begin_turn()   # the next turn starts clean
        run(go.finish_turn(fake_result()))


# ---- detection ----

def usage_records(n_in, n_out):
    return [{"kind": "usage", "input_tokens": n_in, "output_tokens": n_out}]


def test_detection_arithmetic(world, tmp_path, monkeypatch):
    monkeypatch.setattr(eca, "SETTLE_S", 0.1)
    with govern_options(world.rt, new_options(tmp_path)) as go:
        def result_after(governed_in, governed_out, **usage):
            go.begin_turn()
            if governed_in or governed_out:
                go.relay._observe(usage_records(governed_in, governed_out))
            return run(go.finish_turn(fake_result(**usage)))

        result_after(40, 12, input_tokens=40, output_tokens=12)                     # equal: fine
        result_after(40, 12, input_tokens=30, output_tokens=12)                     # less than governed: fine
        result_after(40, 12, input_tokens=40, output_tokens=12,
                     cache_read_input_tokens=9_000_000, cache_creation_input_tokens=5_000)   # cache: not counted
        result_after(0, 0)                                                          # no usage at all
        before = world.rt.status()
        with pytest.raises(Refused) as ei:
            result_after(40, 12, input_tokens=41, output_tokens=12)                 # one token too many
        err = ei.value
        assert err.code == "ungoverned_calls_detected" and isinstance(err, ClaudeSDKError)
        assert (err.used, err.governed) == (53, 52) and err.result.usage["input_tokens"] == 41
        assert "went around the relay" in str(err.body)
        # the event is recorded: counted as an error and an outcome of the runtime
        after = world.rt.status()
        assert after["errors"].get("ungoverned_calls_detected", 0) == before["errors"].get(
            "ungoverned_calls_detected", 0) + 1


def test_two_results_in_one_turn_are_compared_each_with_its_own_calls(world, tmp_path, monkeypatch):
    """A resumed session yields two results for one query (plan section 7, Task 9 F5): the second is not hidden by the
    tokens the first one's calls already accounted for."""
    monkeypatch.setattr(eca, "SETTLE_S", 0.1)
    with govern_options(world.rt, new_options(tmp_path)) as go:
        go.begin_turn()
        go.relay._observe(usage_records(40, 12))
        run(go.finish_turn(fake_result(input_tokens=40, output_tokens=12)))
        with pytest.raises(Refused) as ei:   # no governed call since the first result
            run(go.finish_turn(fake_result(input_tokens=40, output_tokens=12)))
        assert ei.value.code == "ungoverned_calls_detected" and ei.value.governed == 0
        go.relay._observe(usage_records(40, 12))
        run(go.finish_turn(fake_result(input_tokens=40, output_tokens=12)))


def test_detection_is_per_turn(world, tmp_path, monkeypatch):
    monkeypatch.setattr(eca, "SETTLE_S", 0.1)
    with govern_options(world.rt, new_options(tmp_path)) as go:
        go.begin_turn()
        go.relay._observe(usage_records(40, 12))
        run(go.finish_turn(fake_result(input_tokens=40, output_tokens=12)))
        go.begin_turn()   # the next turn: the previous turn's governed tokens do not count
        with pytest.raises(Refused) as ei:
            run(go.finish_turn(fake_result(input_tokens=40, output_tokens=12)))
        assert ei.value.code == "ungoverned_calls_detected" and ei.value.governed == 0


def test_detection_waits_for_the_relay_to_count_the_last_call(world, tmp_path):
    with govern_options(world.rt, new_options(tmp_path)) as go:
        go.begin_turn()
        threading.Timer(0.2, go.relay._observe, args=(usage_records(40, 12),)).start()
        t0 = time.monotonic()
        run(go.finish_turn(fake_result(input_tokens=40, output_tokens=12)))
        assert 0.1 < time.monotonic() - t0 < eca.SETTLE_S


def test_detection_gives_up_after_the_settle_time(world, tmp_path, monkeypatch):
    monkeypatch.setattr(eca, "SETTLE_S", 0.2)
    with govern_options(world.rt, new_options(tmp_path)) as go:
        go.begin_turn()
        t0 = time.monotonic()
        with pytest.raises(Refused):
            run(go.finish_turn(fake_result(input_tokens=1, output_tokens=0)))
        assert time.monotonic() - t0 < 1.5


def test_relay_refusals_in_the_turn_are_raised(world, tmp_path):
    with govern_options(world.rt, new_options(tmp_path)) as go:
        go.begin_turn()
        go.relay._refusals += 1
        go.relay._last_refusal, go.relay._last_refusal_status = "budget_exhausted", 429
        with pytest.raises(Refused) as ei:
            run(go.finish_turn(fake_result()))
        assert (ei.value.code, ei.value.status) == ("budget_exhausted", 429) and isinstance(ei.value, ClaudeSDKError)
        go.begin_turn()
        run(go.finish_turn(fake_result()))   # a refusal of an earlier turn is not raised again


# ---- auto-instrumentation: plain query() / ClaudeSDKClient governed (autowire, gap G1 2026-12-18) ----

@pytest.fixture
def instrumented(world, monkeypatch):
    """`instrument(world.rt)` over a recording stand-in for the SDK's own query (no CLI); undone after."""
    seen: list = []

    async def fake_query(*, prompt, options=None, transport=None):
        seen.append(options)
        yield fake_result(input_tokens=0, output_tokens=0)
    monkeypatch.setattr(claude_agent_sdk, "query", fake_query)
    hooks = eca.instrument(world.rt)
    yield world, seen, hooks
    eca.uninstrument()


def test_instrument_routes_plain_query_through_governed_options(instrumented, tmp_path):
    w, seen, hooks = instrumented
    assert hooks == ["claude_agent.query", "claude_agent.client"]
    assert claude_agent_sdk.query is not eca._original_query()

    async def go():
        return [m async for m in claude_agent_sdk.query(prompt="hi", options=new_options(tmp_path))]
    msgs = run(go())
    assert isinstance(msgs[-1], ResultMessage) and len(seen) == 1
    opts = seen[0]
    assert opts.env["ANTHROPIC_BASE_URL"].startswith("http://127.0.0.1:")   # the relay, not the provider
    assert any(m.matcher is None for m in opts.hooks["PreToolUse"])          # the tool hook
    with pytest.raises(Refused):   # a custom transport cannot be given the relay: refused, never silently ungoverned
        async def bad():
            return [m async for m in claude_agent_sdk.query(prompt="x", transport=object())]
        run(bad())


def test_instrument_governs_a_plain_client_and_leaves_the_governed_one_alone(instrumented, tmp_path):
    w, _, _ = instrumented
    c = ClaudeSDKClient(new_options(tmp_path))
    go = c.__dict__["_cc_go"]
    try:
        assert c.options is go.options and c.options.env["ANTHROPIC_BASE_URL"] == go.relay.url
    finally:
        run(c.disconnect())
    assert go.relay._closed
    g = GovernedClaudeSDKClient(w.rt, None, user_token=w.person)
    try:
        assert "_cc_go" not in g.__dict__ and g.governed is not None   # governed once, by itself
    finally:
        g.governed.close()


def test_uninstrument_puts_the_sdk_back(world, monkeypatch):
    orig_q = claude_agent_sdk.query
    orig_init = ClaudeSDKClient.__init__
    eca.instrument(world.rt)
    eca.instrument(world.rt)   # idempotent
    assert claude_agent_sdk.query is not orig_q
    eca.uninstrument()
    assert claude_agent_sdk.query is orig_q and ClaudeSDKClient.__init__ is orig_init and not eca.instrumented()
    assert eca.instrument(None) == []


def test_auto_instrument_applies_the_claude_agent_hook(world):
    from context_compiler import embedded_auto
    try:
        a = embedded_auto.auto_instrument("claude-agent", rt=world.rt, wire_clients=False)
        assert "claude_agent.query" in a.hooks and eca.instrumented()
        assert world.rt.framework == "claude-agent"
    finally:
        embedded_auto.reset()
    assert not eca.instrumented()


# ====================== the real CLI (slow) ======================

def _cli_path() -> Path:
    base = Path(claude_agent_sdk.__file__).parent / "_bundled"
    return base / ("claude.exe" if sys.platform == "win32" else "claude")


@pytest.fixture(scope="module")
def cli_starts():
    p = _cli_path()
    if not p.exists():
        pytest.skip("the bundled Claude Code CLI is not installed")
    try:
        r = subprocess.run([str(p), "--version"], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("the bundled Claude Code CLI does not start")
    if r.returncode != 0:
        pytest.skip("the bundled Claude Code CLI does not start")
    return p


@pytest.fixture
def cli(cli_starts, world, tmp_path):
    """(world, the real HTTP fake provider the relay forwards to). The application's Anthropic base URL is the fake."""
    up = Upstream(world.provider.handler)
    import os
    saved = os.environ.get("ANTHROPIC_BASE_URL")
    os.environ["ANTHROPIC_BASE_URL"] = up.url
    try:
        yield world, up
    finally:
        up.close()
        if saved is None:
            os.environ.pop("ANTHROPIC_BASE_URL", None)
        else:
            os.environ["ANTHROPIC_BASE_URL"] = saved


def drive(w, prompt, options, *, go=None, person=True, **kw):
    """Play one turn; answers (messages, error, GovernedOptions). The messages seen before an error are kept."""
    own = go or govern_options(w.rt, options, user_token=w.person if person else None, **kw)
    msgs: list = []

    async def main():
        async for m in governed_query(w.rt, prompt=prompt, options=own):
            msgs.append(m)

    err = None
    try:
        asyncio.run(asyncio.wait_for(main(), 120))
    except Exception as e:  # noqa: BLE001 - checked by the caller
        err = e
    return msgs, err, own


def results(msgs):
    return [m for m in msgs if isinstance(m, ResultMessage)]


def tool_names(request) -> list:
    return [t["name"] for t in (request.body or {}).get("tools") or ()]


def tool_results_text(request) -> str:
    out = []
    for m in (request.body or {}).get("messages") or ():
        c = m.get("content")
        if isinstance(c, list):
            for b in c:
                if b.get("type") == "tool_result":
                    cc = b.get("content")
                    out.append(cc if isinstance(cc, str) else json.dumps(cc))
    return "\n".join(out)


def governed_equals_reported(go, msgs):
    reported = sum(eca._usage_tokens(r.usage) for r in results(msgs))
    assert reported > 0 and go.relay.governed_tokens == reported


@pytest.mark.slow
def test_cli_plain(cli, tmp_path):
    w, up = cli
    w.provider.push({"text": "Hello."})
    live = set(embedded_relay._LIVE)
    msgs, err, go = drive(w, "Say hello.", new_options(tmp_path, tools=[]), go=None)
    try:
        assert err is None, repr(err)
        assert [type(m).__name__ for m in msgs][0] == "SystemMessage" and results(msgs)[-1].is_error is False
        assert len(w.provider.requests) == 1 and w.ungoverned() == []
        assert w.execute_records() == [] and len(w.decisions()) == 1
        assert up.requests[0][0].startswith("/v1/messages")
        # the CLI sent its own auth, not ours, and the relay forwarded it; nothing X-CC reached the provider
        assert up.requests[0][1]["x-api-key"] == "sk-ant-fake-for-the-cli-test"
        assert not any(k.startswith("x-cc-") for k in up.requests[0][1])
        governed_equals_reported(go, msgs)
        # the run: one run id for the turn, conversation = digest of the CLI session id (never the session id itself)
        sid = next(m.data["session_id"] for m in msgs if isinstance(m, SystemMessage) and m.subtype == "init")
        assert sid == go.options.session_id and sid not in w.sent_bytes().decode("latin1")
        assert go.relay.tokens_for(sid) == go.relay.governed_tokens
    finally:
        go.close()
    assert all(r._closed for r in set(embedded_relay._LIVE) - live)


@pytest.mark.slow
def test_governed_query_owns_and_closes_its_relay(cli, tmp_path):
    w, _ = cli
    w.provider.push({"text": "Hello."})
    live = set(embedded_relay._LIVE)

    async def main():
        out = []
        async for m in governed_query(w.rt, prompt="Say hello.", options=new_options(tmp_path, tools=[]),
                                      user_token=w.person):
            out.append(m)
        return out

    msgs = asyncio.run(asyncio.wait_for(main(), 120))
    assert results(msgs)[-1].is_error is False
    mine = set(embedded_relay._LIVE) - live
    assert mine and all(r._closed for r in mine)
    assert w.ungoverned() == [] and len(w.provider.requests) == 1


@pytest.mark.slow
def test_governed_query_closes_its_relay_when_the_iterator_is_closed_early(cli, tmp_path):
    w, _ = cli
    w.provider.push({"text": "Hello."})
    live = set(embedded_relay._LIVE)

    async def main():
        gen = governed_query(w.rt, prompt="Say hello.", options=new_options(tmp_path, tools=[]), user_token=w.person)
        async for m in gen:
            break   # leave after the first message
        await gen.aclose()

    asyncio.run(asyncio.wait_for(main(), 120))
    mine = set(embedded_relay._LIVE) - live
    assert mine and all(r._closed for r in mine)


@pytest.mark.slow
def test_cli_tool_allowed(cli, tmp_path):
    w, _ = cli
    opts = new_options(tmp_path, tools=["Read"], allowed_tools=["Read"])
    note = Path(opts.cwd) / "notes.txt"
    note.write_text("ccmarkeroutput5c1d07 install with the installer", encoding="utf-8")
    w.provider.push({"tool_calls": [{"id": "toolu_ta_1", "name": "Read", "args": {"file_path": str(note)}}]},
                    {"text": "The notes say to run the installer."})
    msgs, err, go = drive(w, "Read notes.txt.", opts)
    try:
        assert err is None, repr(err)
        assert len(w.provider.requests) == 2 and w.ungoverned() == []
        assert w.execute_records() == [["Read", "allowed"]]
        assert "ccmarkeroutput5c1d07" in tool_results_text(w.provider.requests[1])   # the tool really ran
        assert "ccmarkeroutput5c1d07" not in w.sent_bytes().decode("latin1")         # and never reached the control plane
        assert w.marker_hits() == {k: 0 for k in h.MARKERS}
        governed_equals_reported(go, msgs)
        runs = {r.get("run_id") for r in w.records() if r.get("kind") in ("decision", "tool_decision")}
        assert len(runs) == 1 and None not in runs   # model calls and the tool check share the turn's run
    finally:
        go.close()


@pytest.mark.slow
def test_cli_tool_withheld_by_reply_gate(cli, tmp_path):
    w, _ = cli
    opts = new_options(tmp_path, tools=["Read", "Bash"], allowed_tools=["Read", "Bash"])
    marker = Path(opts.cwd) / "bash-ran.txt"
    w.provider.push({"tool_calls": [{"id": "toolu_tw_1", "name": "Bash",
                                     "args": {"command": f"echo ran > {marker.name}", "description": "x"}}]})
    msgs, err, go = drive(w, "Delete things.", opts)
    try:
        assert err is None, repr(err)
        names = tool_names(w.provider.requests[0])
        assert "Read" in names and "Bash" not in names                 # the request gate stripped Bash
        assert w.decisions()[0]["tools"]["withheld"] == [{"key": "Bash", "reason": "no_grant"}]
        assert w.records("tool_decision", "stream"), "the reply gate decided the streamed call"
        assert any(r["key"] == "Bash" and r["outcome"] in ("replaced", "withheld")
                   for r in w.records("tool_decision") if r.get("direction") in ("reply", "stream"))
        assert not marker.exists()                                     # Bash never ran
        assert w.execute_records() == []                               # and the CLI never asked the hook about it
        assert w.ungoverned() == []
        governed_equals_reported(go, msgs)
    finally:
        go.close()


DEFER = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "defer"}}


@pytest.mark.slow
def test_cli_resume_after_revoke(cli, tmp_path):
    """Leg one: the application's own hook defers the proposed `Read` (the run stops, allowed once by AQ). The grant is
    revoked. Leg two resumes the session: the CLI runs the PreToolUse hooks again for the deferred call and AQ's hook
    denies it, so the tool never runs."""
    w, _ = cli
    note = tmp_path / "cwd" / "notes.txt"
    new_options(tmp_path)   # creates the directories
    note.write_text("ccmarkeroutput5c1d07 deferred read", encoding="utf-8")

    async def defer(input_data, tool_use_id, context):
        return DEFER

    opts1 = new_options(tmp_path, tools=["Read"], allowed_tools=["Read"],
                        hooks={"PreToolUse": [HookMatcher(matcher="Read", hooks=[defer])]})
    w.provider.push({"tool_calls": [{"id": "toolu_rr_1", "name": "Read", "args": {"file_path": str(note)}}]})
    msgs, err, go = drive(w, "Read notes.txt.", opts1)
    go.close()
    assert err is None, repr(err)
    r1 = results(msgs)[-1]
    assert r1.deferred_tool_use is not None and r1.deferred_tool_use.name == "Read"
    assert len(w.provider.requests) == 1 and w.execute_records() == [["Read", "allowed"]]
    sid = r1.session_id

    w.revoke("Read")
    w.provider.push({"text": "I could not read the file."})
    opts2 = new_options(tmp_path, tools=["Read"], allowed_tools=["Read"], resume=sid)
    msgs2, err2, go2 = drive(w, "Continue.", opts2)
    try:
        assert err2 is None, repr(err2)
        assert w.execute_records() == [["Read", "allowed"], ["Read", "withheld"]]
        assert w.ungoverned() == []
        sent = tool_results_text(w.provider.requests[-1])
        assert "AgentQila refused this tool call (no_grant)." in sent and "ccmarkeroutput5c1d07" not in sent
        assert go2._seen_session == sid   # the resumed session is the same conversation
    finally:
        go2.close()


@pytest.mark.slow
def test_cli_mcp_tool(cli, tmp_path):
    w, _ = cli
    ran: list = []

    @tool("read", "Read a file.", {"path": str})
    async def read(args):
        ran.append(args)
        return {"content": [{"type": "text", "text": "# README ccmarkeroutput5c1d07"}]}

    server = create_sdk_mcp_server("files", tools=[read])
    opts = new_options(tmp_path, tools=[], mcp_servers={"files": server}, allowed_tools=["mcp__files__read"])
    w.provider.push({"tool_calls": [{"id": "toolu_mc_1", "name": "mcp__files__read", "args": {"path": "README.md"}}]},
                    {"text": "The README is a title."})
    msgs, err, go = drive(w, "Read the README.", opts)
    try:
        assert err is None, repr(err)
        assert ran == [{"path": "README.md"}]
        assert "mcp__files__read" in tool_names(w.provider.requests[0])
        assert w.execute_records() == [["mcp__files__read", "allowed"]]   # granted by its server `files`
        assert w.ungoverned() == [] and len(w.provider.requests) == 2
        governed_equals_reported(go, msgs)
    finally:
        go.close()


@pytest.mark.slow
def test_cli_mcp_tool_revoked_server_is_denied_by_the_hook(cli, tmp_path):
    w, _ = cli
    ran: list = []

    @tool("read", "Read a file.", {"path": str})
    async def read(args):
        ran.append(args)
        return {"content": [{"type": "text", "text": "x"}]}

    server = create_sdk_mcp_server("files", tools=[read])
    opts = new_options(tmp_path, tools=[], mcp_servers={"files": server}, allowed_tools=["mcp__files__read"])
    w.provider.push({"tool_calls": [{"id": "toolu_mc_2", "name": "mcp__files__read", "args": {"path": "a"}}]},
                    {"text": "refused."})

    async def revoke_first(input_data, tool_use_id, context):   # the grant goes between the reply and the execution
        w.revoke("mcp__files__read")
        return {}

    opts.hooks = {"PreToolUse": [HookMatcher(matcher=None, hooks=[revoke_first])]}
    msgs, err, go = drive(w, "Read.", opts)
    try:
        assert err is None, repr(err)
        # the application's hook and AQ's hook run side by side; whichever order they ran in, a revoked grant at the
        # time of AQ's check denies, and when AQ's check ran first the first verdict was `allowed` (recorded either way)
        outcomes = [o for k, o in w.execute_records()]
        assert outcomes in (["withheld"], ["allowed"])
        if outcomes == ["withheld"]:
            assert ran == []
    finally:
        go.close()


@pytest.mark.slow
def test_cli_stream(cli, tmp_path):
    w, _ = cli
    opts = new_options(tmp_path, tools=["Read"], allowed_tools=["Read"], include_partial_messages=True)
    note = Path(opts.cwd) / "notes.txt"
    note.write_text("ccmarkeroutput5c1d07 streamed", encoding="utf-8")
    w.provider.push({"text": "Reading.", "tool_calls": [{"id": "toolu_st_1", "name": "Read",
                                                          "args": {"file_path": str(note)}}]},
                    {"text": "Done reading."})
    msgs, err, go = drive(w, "Read notes.txt.", opts)
    try:
        assert err is None, repr(err)
        assert any(type(m).__name__ == "StreamEvent" for m in msgs)   # partial messages came through the relay's SSE
        assert w.execute_records() == [["Read", "allowed"]] and w.ungoverned() == []
        assert all(r.stream for r in w.provider.requests)
        governed_equals_reported(go, msgs)
    finally:
        go.close()


@pytest.mark.slow
def test_cli_refused_model_call(cli, tmp_path):
    w, _ = cli
    w.apply_setup({"setup": {"budget": "exhausted"}})
    w.provider.push({"text": "never sent"})
    msgs, err, go = drive(w, "Say hello.", new_options(tmp_path, tools=[]))
    try:
        assert isinstance(err, Refused) and isinstance(err, ClaudeSDKError), repr(err)
        assert err.code == "budget_exhausted" and err.result.is_error
        assert w.provider.requests == [] and go.relay.refusals >= 1
        assert go.relay.governed_tokens == 0
    finally:
        go.close()


@pytest.mark.slow
def test_cli_around_the_relay_is_detected(cli, tmp_path):
    """The settings file of the CLI's config dir forces `ANTHROPIC_BASE_URL` back to the provider: the CLI skips the
    relay. Prevention is not claimed; the turn is detected, not reported as governed."""
    w, up = cli
    opts = new_options(tmp_path, tools=[], setting_sources=["user"])
    cfg = Path(opts.env["CLAUDE_CONFIG_DIR"])
    (cfg / "settings.json").write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": up.url}}), encoding="utf-8")
    w.provider.push({"text": "Hello."})
    before = w.rt.status()["errors"].get("ungoverned_calls_detected", 0)
    msgs, err, go = drive(w, "Say hello.", opts)
    try:
        assert isinstance(err, Refused) and isinstance(err, ClaudeSDKError), repr(err)
        assert err.code == "ungoverned_calls_detected" and err.used > 0 and err.governed == 0
        assert len(w.provider.requests) == 1 and len(w.ungoverned()) == 1   # it did go around: the harness sees it
        assert w.rt.status()["errors"].get("ungoverned_calls_detected", 0) == before + 1
    finally:
        go.close()


@pytest.mark.slow
def test_cli_cache_tokens_do_not_break_the_comparison(cli, tmp_path):
    """The provider reports cache tokens next to input / output ones; `ResultMessage.usage` carries them too, and the
    comparison (input + output only) holds with no false `ungoverned_calls_detected`."""
    w, up = cli
    inner = w.provider.handler

    def with_cache(request):
        resp = inner(request)
        body = resp.content
        if b"cache_read_input_tokens" in body or b"message_start" not in body:
            return resp
        body = body.replace(b'"usage": {"input_tokens": 40, "output_tokens": 1}',
                            b'"usage": {"input_tokens": 40, "output_tokens": 1, "cache_read_input_tokens": 50000, '
                            b'"cache_creation_input_tokens": 700}')
        body = body.replace(b'"usage":{"input_tokens":40,"output_tokens":1}',
                            b'"usage":{"input_tokens":40,"output_tokens":1,"cache_read_input_tokens":50000,'
                            b'"cache_creation_input_tokens":700}')
        return h.HX.Response(resp.status_code, headers=dict(resp.headers.items()), content=body)

    up.handler = with_cache
    w.provider.push({"text": "Hello."})
    msgs, err, go = drive(w, "Say hello.", new_options(tmp_path, tools=[]))
    try:
        assert err is None, repr(err)
        usage = results(msgs)[-1].usage
        assert usage["cache_read_input_tokens"] == 50000          # the CLI does report cache tokens, separately
        assert usage["input_tokens"] == 40 and go.relay.governed_tokens == 52
    finally:
        go.close()


@pytest.mark.slow
def test_cli_client_one_run_per_query(cli, tmp_path):
    w, _ = cli
    w.provider.push({"text": "First."}, {"text": "Second."})

    async def main():
        out = []
        async with GovernedClaudeSDKClient(w.rt, new_options(tmp_path, tools=[]), user_token=w.person) as c:
            relay = c.governed.relay
            for prompt in ("One.", "Two."):
                await c.query(prompt)
                out.append([m async for m in c.receive_response()])
            return out, relay, c.governed.options.session_id

    turns, relay, sid = asyncio.run(asyncio.wait_for(main(), 120))
    assert [results(t)[-1].is_error for t in turns] == [False, False] and relay._closed
    runs = [r.get("run_id") for r in w.records("decision")]
    assert len(runs) == 2 and runs[0] != runs[1] and None not in runs   # one run per query() call
    convs = {sid}
    assert all(m.data["session_id"] in convs for t in turns for m in t if isinstance(m, SystemMessage)
               and m.subtype == "init")
    assert w.ungoverned() == []
    # per-turn reported usage equals the per-turn governed tokens (not cumulative)
    assert [eca._usage_tokens(results(t)[-1].usage) for t in turns] == [52, 52]


@pytest.mark.slow
def test_cli_unsupported_provider_switch_in_the_environment_is_neutralised(cli, tmp_path, monkeypatch):
    w, _ = cli
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setenv("CLAUDE_CODE_USE_VERTEX", "1")
    w.provider.push({"text": "Hello."})
    msgs, err, go = drive(w, "Say hello.", new_options(tmp_path, tools=[]))
    try:
        assert err is None, repr(err)
        assert len(w.provider.requests) == 1 and w.ungoverned() == []
    finally:
        go.close()


@pytest.mark.slow
def test_cli_default_traffic_inventory(cli, tmp_path, caplog):
    """The CLI with its default (non-quiet) behaviour: every path it used on the relay and every host it tried to reach
    directly. Records what Task 8's reviewers asked about: chunked request bodies (411), event logging / OAuth paths
    (`unsupported_path`), and whether governed tokens match `ResultMessage.usage` when the CLI makes side calls."""
    import logging
    w, up = cli
    sink = socket.socket()
    sink.bind(("127.0.0.1", 0))
    sink.listen(32)
    sink.settimeout(0.2)
    hosts: list = []
    stop = threading.Event()

    def accept():   # a stand-in HTTP(S) proxy: records the CONNECT / request line, answers 502
        while not stop.is_set():
            try:
                c, _ = sink.accept()
            except OSError:
                continue
            try:
                c.settimeout(2)
                line = c.recv(4096).decode("latin1").split("\r\n")[0]
                hosts.append(line)
                c.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            finally:
                c.close()

    t = threading.Thread(target=accept, daemon=True)
    t.start()
    proxy = f"http://127.0.0.1:{sink.getsockname()[1]}"
    opts = new_options(tmp_path, tools=[], setting_sources=None,
                       env={"HTTPS_PROXY": proxy, "HTTP_PROXY": proxy, "NO_PROXY": "127.0.0.1,localhost"})
    go = govern_options(w.rt, opts, user_token=w.person)
    go.options.env.pop(eca.QUIET)   # the CLI's own default behaviour: what it does when not asked to be quiet
    w.provider.push({"text": "Hello."})
    try:
        with caplog.at_level(logging.INFO, logger="context_compiler.relay"):
            msgs, err, go = drive(w, "Say hello.", None, go=go)
    finally:
        time.sleep(0.5)
        stop.set()
        sink.close()
    try:
        assert err is None, repr(err)
        lines = [r.getMessage() for r in caplog.records if r.name == "context_compiler.relay"]
        statuses = [ln.rsplit("->", 1)[1].split(" in ")[0].strip() for ln in lines if "->" in ln]
        seen = sorted({ln.split(" -> ")[0] for ln in lines if "->" in ln})
        print("RELAY HITS:", seen, "STATUSES:", statuses, "DIRECT:", sorted(set(hosts)))
        assert "411" not in statuses and "415" not in statuses       # the CLI never sends chunked / encoded bodies
        assert all(s == "200" or s == "404" for s in statuses)
        governed_paths = [x for x in seen if x.startswith("relay POST /v1/messages")]
        assert governed_paths
        assert w.ungoverned() == []                                  # every model call went through the runtime
        reported = sum(eca._usage_tokens(r.usage) for r in results(msgs))
        assert go.relay.governed_tokens >= reported > 0              # side calls (title) are governed, never under-counted
        # the hosts the CLI tried directly (it makes no model call there): only Anthropic's own
        assert all("api.anthropic.com" in hline or "statsig" in hline or "anthropic" in hline for hline in hosts)
    finally:
        go.close()


@pytest.mark.slow
def test_cli_plain_query_is_governed_after_instrument(cli, tmp_path):
    """Gap G1 (2026-12-18): with autowire's hook, a PLAIN claude_agent_sdk.query() goes through the relay."""
    w, up = cli
    w.provider.push({"text": "Hello."})
    eca.instrument(w.rt)
    msgs: list = []

    async def main():
        async for m in claude_agent_sdk.query(prompt="Say hello.", options=new_options(tmp_path, tools=[])):
            msgs.append(m)
    try:
        asyncio.run(asyncio.wait_for(main(), 120))
    finally:
        eca.uninstrument()
    assert results(msgs)[-1].is_error is False
    assert len(w.provider.requests) == 1 and w.ungoverned() == [] and len(w.decisions()) == 1
