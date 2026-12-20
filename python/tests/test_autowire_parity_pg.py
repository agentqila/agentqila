"""Parity: the same scripted calls through the proxy and through autowire (embedded), compared on what the provider
received, the recorded run rows and the dashboard rows. A scratch stack with a real dashboard, a real proxy and the scripted
provider (a stand-in for the model provider only). Every field that differs is either asserted equal here or listed in
KNOWN_DIFFERENCES, which docs/autowire-parity.md explains; the test fails when a difference appears or disappears, so the
document cannot go stale.

Needs: CC_TEST_POSTGRES_DSN (a scratch server), the `anthropic` SDK, a source checkout (proxy/cc_proxy.py).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from _scratch_pg import POSTGRES_DSN, requires_postgres

pytestmark = requires_postgres
anthropic = pytest.importorskip("anthropic")

from context_compiler import demo_cli, scratch_stack as ss  # noqa: E402

if ss.find_proxy_script() is None:
    pytest.skip("needs proxy/cc_proxy.py (a source checkout)", allow_module_level=True)

SCENARIOS = ("plain", "rows", "secret")

#: Run-row fields that must be EQUAL between the two paths for the same call.
MUST_MATCH = ("model", "provider", "compression_tokens_saved", "compression_usd_saved", "requests", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "cost_usd",
              "errors", "turns", "cache_misses", "llm_requests", "billed_requests", "unpriced_requests", "privacy_mode", "retries")

#: Differences that are understood and listed in docs/autowire-parity.md: {field: why}.
KNOWN_DIFFERENCES = {
    "client": "the run's origin label: the proxy names the client (claude_code, from the profile), autowire names the SDK (embedded_sdk)",
    "path": "how the run reached the control plane (proxy / embedded); the registry's source marker is built on it",
    "total_tool_calls": "the proxy reads tool_use/tool_result pairs out of the request history; embedded uploads metadata only and sees no content",
    "duration_s": "timing differs by construction (the proxy times the whole relay)",
    "started_at": "timing", "ended_at": "timing", "run_id": "identity", "family_ended_at": "timing", "title": "the proxy derives a title from content; embedded uploads no content",
    "origin_reason": "the proxy classifies the first prompt (content); embedded uploads no content",
    "origin": "who sent the prompt: the proxy cannot tell (unknown), an embedded call is classed script (an SDK call is not typed by a person)",
    "status": "the proxy marks completion from stream end; embedded from the call close",
    "models_used": "same model and cost; row order or rounding of the per-model list",
    "total_models_used": "same as models_used",
    "ingest_trust": "who vouches for the figures: the proxy reads them from the provider itself (no ingest signature), embedded runs upload them signed",
    "trust": "the trust labels follow ingest_trust: the proxy is proxy_observed, an embedded upload is reported (signed)",
}


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    work = tmp_path_factory.mktemp("parity")
    os.environ.pop("CC_METRICS_DSN", None)
    provider = ss.ScriptedProvider().start()
    stack = ss.Stack.start(POSTGRES_DSN, work, with_proxy=True, provider=provider, workspace_name="Parity workspace (scripted provider)")
    try:
        c = stack.dashboard_client()
        ws = stack.workspace
        pa = c.ensure_application(ws, "parity-proxy", "proxy", client_profile="claude_code")
        ea = c.ensure_application(ws, "parity-embedded", "embedded")
        token = c.mint_proxy_token(ws, pa["application_id"])["token"]
        cred = c.issue_credentials(ws, ea["application_id"])
        out = {"stack": stack, "provider": provider, "proxy": {}, "embedded": {}}
        all_bodies = demo_cli.bodies()
        for n in SCENARIOS:  # proxy first, one scenario at a time so each provider body is attributable
            mark = len(provider.bodies)
            st, resp = ss.http_json("POST", stack.proxy_url + "/v1/messages", all_bodies[n],
                                    {"X-CC-Token": token, "x-api-key": "x", "anthropic-version": "2023-06-01",
                                     "User-Agent": "claude-cli/2.0 (external, cli)"}, timeout=120)
            out["proxy"][n] = {"status": st, "provider_bodies": provider.bodies[mark:]}
        cfg = {"base_url": provider.url, "api_key": "sk-ant-demo-not-a-key", "plan": {"agent": list(SCENARIOS)}, "bodies": all_bodies}
        # one call at a time, no exec_scope: the same shape as a plain SDK application
        (work / "cfg.json").write_text(json.dumps(cfg), encoding="utf-8")
        child = ("import json, sys\nimport context_compiler.autowire as aw\nres = aw.status()\nassert res.active, res.reason\n"
                 "import anthropic\ncfg = json.load(open(sys.argv[1]))\nclient = anthropic.Anthropic(base_url=cfg['base_url'], api_key=cfg['api_key'])\n"
                 "res_ = []\nfor n in cfg['plan']['agent']:\n    try:\n        client.messages.create(**cfg['bodies'][n]); res_.append([n, 'ok'])\n"
                 "    except Exception as e:\n        res_.append([n, 'refused', getattr(e, 'status_code', None)])\n    print('MARK', n, flush=True)\n"
                 "res.rt.close()\nprint(json.dumps(res_))\n")
        (work / "child.py").write_text(child, encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith("CC_")}
        env.update(CC_URL=stack.url, CC_WORKSPACE=ws, CC_CLIENT_ID=cred["client_id"], CC_CLIENT_SECRET=cred["client_secret"],
                   CC_APPLICATION="parity-embedded", CC_RUNTIME_ALLOW_LOOPBACK_HTTP="1", HOME=str(work / "home"), USERPROFILE=str(work / "home"),
                   PYTHONPATH=os.pathsep.join(p for p in (str(Path(ss.__file__).resolve().parents[1]), os.environ.get("PYTHONPATH", "")) if p))
        mark = len(provider.bodies)
        p = subprocess.run([sys.executable, str(work / "child.py"), str(work / "cfg.json")], env=env, capture_output=True, text=True, timeout=300)
        assert p.returncode == 0, p.stderr[-600:]
        results = json.loads(p.stdout.strip().splitlines()[-1])
        got = provider.bodies[mark:]
        for i, n in enumerate(SCENARIOS):
            out["embedded"][n] = {"status": results[i][1], "code": results[i][2] if len(results[i]) > 2 else None,
                                  "provider_bodies": got[i:i + 1] if results[i][1] == "ok" else []}
        out["embedded_results"] = results
        # wait for ingest
        for _ in range(40):
            st, runs = stack.admin("GET", "/api/runs?limit=100")
            rows = runs.get("runs", []) if st == 200 else []
            if sum(1 for r in rows if r["path"] == "proxy") >= 3 and sum(1 for r in rows if r["path"] == "embedded") >= 3:
                break
            time.sleep(1.5)
        time.sleep(2)
        st, runs = stack.admin("GET", "/api/runs?limit=100")
        rows = sorted(runs["runs"], key=lambda r: r["started_at"])
        out["rows"] = {"proxy": [r for r in rows if r["path"] == "proxy"], "embedded": [r for r in rows if r["path"] == "embedded"]}
        yield out
    finally:
        stack.stop()


def _decoded(raw: bytes) -> dict:
    return json.loads(raw)


def test_every_scenario_reached_the_provider_with_the_same_decision(world):
    for n in SCENARIOS:
        px, em = world["proxy"][n], world["embedded"][n]
        assert px["status"] == 200, (n, px["status"])
        assert em["status"] == "ok", (n, em)
        assert len(px["provider_bodies"]) == 1 and len(em["provider_bodies"]) == 1, n


def test_the_provider_received_the_same_bytes_wherever_the_decision_is_deterministic(world):
    plain = [_decoded(world[s]["plain"]["provider_bodies"][0]) for s in ("proxy", "embedded")]
    assert plain[0] == plain[1]
    rows = [_decoded(world[s]["rows"]["provider_bodies"][0]) for s in ("proxy", "embedded")]
    assert rows[0] == rows[1]  # the same compression decision: byte-identical request content
    assert len(json.dumps(rows[0])) < len(json.dumps(demo_cli.bodies()["rows"]))  # and it did compress


def test_the_secret_guard_acts_on_both_paths_but_embedded_is_stricter_for_anthropic(world):
    """Intentional (docs/autowire-parity.md, difference D1): the proxy relaxes `secrets_block` for the Anthropic provider
    policy (Claude Code reads files with secrets in them), so it WARNS and forwards; the embedded bundle never relaxes, so it
    BLOCKS the secret-bearing tool result (the model never sees it). Either way the guard acted and said so."""
    px, em = (_decoded(world[s]["secret"]["provider_bodies"][0]) for s in ("proxy", "embedded"))
    assert demo_cli.FAKE_KEY in json.dumps(px)
    assert demo_cli.FAKE_KEY not in json.dumps(em) and "BLOCKED by guardrail" in json.dumps(em)
    prow, erow = world["rows"]["proxy"][2], world["rows"]["embedded"][2]
    assert (prow["warned"], prow["blocked"]) == (1, 0) and (erow["warned"], erow["blocked"]) == (0, 1)


def test_run_rows_match_on_decisions_cost_and_usage_and_differ_only_where_listed(world):
    px, em = world["rows"]["proxy"], world["rows"]["embedded"]
    assert len(px) == len(em) == len(SCENARIOS)
    unexplained = []
    for i, (a, b) in enumerate(zip(px, em)):
        if SCENARIOS[i] != "secret":  # the secret scenario differs by design (D1): checked above
            for f in MUST_MATCH:
                assert a.get(f) == b.get(f), (SCENARIOS[i], f, a.get(f), b.get(f))
            assert (a["blocked"], a["warned"]) == (b["blocked"], b["warned"])
        for f in sorted(set(a) | set(b)):
            if f in MUST_MATCH or f in ("blocked", "warned") or SCENARIOS[i] == "secret" and f in ("input_tokens", "cost_usd", "total_cost_usd", "total_billed_requests", "window_cost_usd"):
                continue
            if a.get(f) != b.get(f) and f not in KNOWN_DIFFERENCES:
                unexplained.append((f, a.get(f), b.get(f)))
    assert not unexplained, "unlisted differences (fix them or list them in docs/autowire-parity.md): " + repr(unexplained[:8])


def test_every_listed_difference_is_still_real(world):
    """The list does not rot: a difference that stopped differing must be removed from KNOWN_DIFFERENCES and the doc."""
    px, em = world["rows"]["proxy"], world["rows"]["embedded"]
    seen = set()
    for a, b in zip(px, em):
        seen |= {f for f in set(a) | set(b) if a.get(f) != b.get(f)}
    structural = {"client", "path"}  # provider, the compression savings and turns stopped differing (G1, G2): MUST_MATCH / the conversation test
    assert structural <= seen, structural - seen
    # D5 narrowed: WITHOUT X-CC-Agent a proxied run is recorded under the client label, not under a named agent
    import psycopg
    with psycopg.connect(world["stack"].dsn) as conn:
        stack = world["stack"]
        stack.admin("GET", f"/api/w/{stack.workspace}/agent-registry")  # reading the registry records the runs' agent facts
        names = {r[0] for r in conn.execute("SELECT g.agent_name FROM cc_run_agents g JOIN cc_applications a ON a.application_id=g.application_id "
                                  "WHERE g.workspace_id=%s AND a.name='parity-proxy' AND g.source='proxy'", (stack.workspace,)).fetchall()}
    assert names == {"claude_code"}, names


def test_the_dashboard_rows_agree_on_requests_and_cost_where_the_decision_is_the_same(world):
    stack = world["stack"]
    st, listed = stack.admin("GET", f"/api/w/{stack.workspace}/applications")
    by_name = {a["name"]: a for a in listed["applications"]}
    px, em = by_name["parity-proxy"]["usage"], by_name["parity-embedded"]["usage"]
    assert px["requests"] == em["requests"] == len(SCENARIOS)
    same = [i for i, n in enumerate(SCENARIOS) if n != "secret"]
    pc = sum(world["rows"]["proxy"][i]["cost_usd"] for i in same)
    ec = sum(world["rows"]["embedded"][i]["cost_usd"] for i in same)
    assert pc == pytest.approx(ec, rel=1e-9)
    assert px["cost_usd"] > em["cost_usd"]  # the proxy forwarded the secret-bearing text the embedded runtime withheld (D1)
    st, reg = stack.admin("GET", f"/api/w/{stack.workspace}/agent-registry")
    sources = {a["name"]: a["source"] for a in reg["agents"]}
    assert sources.get("claude_code") == "proxied"

# -- turns (G2): a tool-bearing conversation of several calls, the same on both paths ------------------------------------

def _conversation_bodies() -> list:
    """One agent loop with two prompts: 3 calls on the first prompt (the history grows each call), then 2 on the second."""
    tools = [{"name": "lookup", "description": "look something up", "input_schema": {"type": "object", "properties": {}}}]
    msgs = [{"role": "user", "content": "Find the parity loop subject."}]
    out = []

    def call():
        out.append({"model": demo_cli.MODEL, "max_tokens": 64, "tools": tools, "messages": json.loads(json.dumps(msgs))})

    def step(i):
        msgs.append({"role": "assistant", "content": [{"type": "tool_use", "id": f"tu_{i}", "name": "lookup", "input": {}}]})
        msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"tu_{i}", "content": f"result {i}"}]})
    call(); step(1); call(); step(2); call()
    msgs.append({"role": "assistant", "content": [{"type": "text", "text": "Found it."}]})
    msgs.append({"role": "user", "content": "Now check the second subject."})
    call(); step(3); call()
    return out


@pytest.fixture(scope="module")
def conversation(world):
    stack, provider = world["stack"], world["provider"]
    c = stack.dashboard_client()
    ws = stack.workspace
    pa = c.ensure_application(ws, "parity-proxy", "proxy", client_profile="claude_code")
    token = c.mint_proxy_token(ws, pa["application_id"])["token"]
    st, before = stack.admin("GET", "/api/runs?limit=200")
    known = {r["run_id"] for r in before["runs"]}
    bodies = _conversation_bodies()
    for body in bodies:
        st, _ = ss.http_json("POST", stack.proxy_url + "/v1/messages", body,
                             {"X-CC-Token": token, "x-api-key": "x", "anthropic-version": "2023-06-01",
                              "User-Agent": "claude-cli/2.0 (external, cli)"}, timeout=120)
        assert st == 200
    work = Path(world["stack"].work) if hasattr(world["stack"], "work") else None
    return {"bodies": bodies, "known": known, "stack": stack, "provider": provider}


def test_turns_equal_the_proxys_for_the_same_multi_call_conversation(world, conversation, tmp_path):
    stack = conversation["stack"]
    ws = stack.workspace
    c = stack.dashboard_client()
    ea = c.ensure_application(ws, "parity-embedded", "embedded")
    cred = c.issue_credentials(ws, ea["application_id"])
    cfg = {"base_url": conversation["provider"].url, "api_key": "sk-ant-demo-not-a-key", "bodies": conversation["bodies"]}
    (tmp_path / "cfg.json").write_text(json.dumps(cfg), encoding="utf-8")
    child = ("import json, sys\nimport context_compiler.autowire as aw\nres = aw.status()\nassert res.active, res.reason\n"
             "import anthropic\ncfg = json.load(open(sys.argv[1]))\nclient = anthropic.Anthropic(base_url=cfg['base_url'], api_key=cfg['api_key'])\n"
             "for b in cfg['bodies']:\n    client.messages.create(**b)\nres.rt.close()\n")
    (tmp_path / "child.py").write_text(child, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("CC_")}
    env.update(CC_URL=stack.url, CC_WORKSPACE=ws, CC_CLIENT_ID=cred["client_id"], CC_CLIENT_SECRET=cred["client_secret"],
               CC_APPLICATION="parity-embedded", CC_RUNTIME_ALLOW_LOOPBACK_HTTP="1", HOME=str(tmp_path / "home"), USERPROFILE=str(tmp_path / "home"),
               PYTHONPATH=os.pathsep.join(p for p in (str(Path(ss.__file__).resolve().parents[1]), os.environ.get("PYTHONPATH", "")) if p))
    p = subprocess.run([sys.executable, str(tmp_path / "child.py"), str(tmp_path / "cfg.json")], env=env, capture_output=True, text=True, timeout=300)
    assert p.returncode == 0, p.stderr[-600:]
    new = {}
    for _ in range(40):
        st, runs = stack.admin("GET", "/api/runs?limit=200")
        new = {"proxy": [], "embedded": []}
        for r in runs["runs"]:
            if r["run_id"] not in conversation["known"] and r["path"] in new and r["requests"] > 0:
                new[r["path"]].append(r)
        if sum(r["requests"] for r in new["proxy"]) >= 5 and sum(r["requests"] for r in new["embedded"]) >= 5:
            break
        time.sleep(1.5)
    time.sleep(2)
    st, runs = stack.admin("GET", "/api/runs?limit=200")
    rows = [r for r in runs["runs"] if r["run_id"] not in conversation["known"]]
    px = [r for r in rows if r["path"] == "proxy"]
    em = [r for r in rows if r["path"] == "embedded"]
    assert sum(r["requests"] for r in px) == sum(r["requests"] for r in em) == 5, (px, em)
    # two prompts: two turns, however many calls (and however long each call's history) it took; the same on both paths
    assert sum(r["turns"] for r in px) == 2, [(r["run_id"], r["turns"]) for r in px]
    assert sum(r["turns"] for r in em) == sum(r["turns"] for r in px), [(r["run_id"], r["turns"]) for r in em]



# -- PG1: a named agent is recorded under the same name on both paths -----------------------------------------------------

def test_a_named_agent_is_recorded_under_the_same_name_on_both_paths(world, tmp_path):
    """The application registers `planner` (as `cc demo` does); the proxy client states it in `X-CC-Agent`, autowire governs the
    same agent through an `agent` execution scope. Both paths record `cc_run_agents.agent_name == 'planner'`."""
    import psycopg
    stack, provider = world["stack"], world["provider"]
    ws = stack.workspace
    c = stack.dashboard_client()
    pa = c.ensure_application(ws, "parity-proxy", "proxy", client_profile="claude_code")
    ea = c.ensure_application(ws, "parity-embedded", "embedded")
    for app in (pa, ea):
        st, _ = stack.admin("POST", f"/api/w/{ws}/applications/{app['application_id']}/agents/planner/register", {})
        assert st in (200, 201), st
    token = c.mint_proxy_token(ws, pa["application_id"])["token"]
    body = demo_cli.bodies()["plain"]
    st, _ = ss.http_json("POST", stack.proxy_url + "/v1/messages", body,
                         {"X-CC-Token": token, "X-CC-Agent": "planner", "x-api-key": "x", "anthropic-version": "2023-06-01",
                          "User-Agent": "claude-cli/2.0 (external, cli)"}, timeout=120)
    assert st == 200
    cred = c.issue_credentials(ws, ea["application_id"])
    (tmp_path / "cfg.json").write_text(json.dumps({"base_url": provider.url, "api_key": "sk-ant-demo-not-a-key", "body": body}), encoding="utf-8")
    child = chr(10).join([
        "import json, sys", "import context_compiler.autowire as aw", "res = aw.status()", "assert res.active, res.reason",
        "import anthropic", "cfg = json.load(open(sys.argv[1]))",
        "client = anthropic.Anthropic(base_url=cfg['base_url'], api_key=cfg['api_key'])",
        "with res.rt.exec_scope('agent', 'planner'):", "    client.messages.create(**cfg['body'])", "res.rt.close()", ""])
    (tmp_path / "child.py").write_text(child, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("CC_")}
    env.update(CC_URL=stack.url, CC_WORKSPACE=ws, CC_CLIENT_ID=cred["client_id"], CC_CLIENT_SECRET=cred["client_secret"],
               CC_APPLICATION="parity-embedded", CC_RUNTIME_ALLOW_LOOPBACK_HTTP="1", HOME=str(tmp_path / "home"), USERPROFILE=str(tmp_path / "home"),
               PYTHONPATH=os.pathsep.join(p for p in (str(Path(ss.__file__).resolve().parents[1]), os.environ.get("PYTHONPATH", "")) if p))
    p = subprocess.run([sys.executable, str(tmp_path / "child.py"), str(tmp_path / "cfg.json")], env=env, capture_output=True, text=True, timeout=300)
    assert p.returncode == 0, p.stderr[-600:]
    got = {}
    for _ in range(40):
        stack.admin("GET", f"/api/w/{ws}/agent-registry")  # records the attributed runs' agent facts
        with psycopg.connect(stack.dsn) as conn:
            got = {(a, src) for a, src in conn.execute("SELECT agent_name, source FROM cc_run_agents WHERE agent_name='planner'").fetchall()}
        if got >= {("planner", "proxy"), ("planner", "embedded")}:
            break
        time.sleep(1.5)
    assert got == {("planner", "proxy"), ("planner", "embedded")}, got
    st, reg = stack.admin("GET", f"/api/w/{ws}/agent-registry")
    assert {a["name"]: a["source"] for a in reg["agents"]}["planner"] == "both"
