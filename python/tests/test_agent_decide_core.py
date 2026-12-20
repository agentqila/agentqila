"""cc-catalog contract 7 (the A2A gateway's access decision) through the Python binding: every case of
crates/cc-catalog/tests/conformance/agent_decide/*.json statelessly and through a snapshot (the rules of
crates/cc-catalog/tests/agent_decide.rs), and the wrapper (`catalog.agent_decide`, `catalog.namespace_read_for`,
`catalog.core_supports_a2a`) including its closed answers on a core without contract 7."""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

from context_compiler import _core, catalog

DIR = Path(__file__).resolve().parents[2] / "crates/cc-catalog/tests/conformance/agent_decide"
CASES = sorted(DIR.glob("*.json"))
WORLD = ("mode", "nodes", "workspaces", "bindings", "registry", "unregistered", "projects", "assets")


def _contains(got, want) -> bool:
    if isinstance(want, dict):
        return isinstance(got, dict) and all(k in got and _contains(got[k], v) for k, v in want.items())
    return got == want


def _snapshot(req: dict):
    parts = json.dumps({"workspaces": req.get("workspaces", []), "bindings": req.get("bindings", [])})
    tools = None
    if "registry" in req or "unregistered" in req:
        tools = json.dumps({"registry": req.get("registry", []), "unregistered": req.get("unregistered", "allow")})
    projects = json.dumps({"projects": req["projects"]}) if "projects" in req else None
    assets = json.dumps({"assets": req["assets"]}) if "assets" in req else None
    return _core.CatalogSnapshot(req.get("mode", "shared"), json.dumps(req.get("nodes", [])), 1, parts, tools,
                                 projects, assets)


def _through_a_snapshot(req: dict) -> dict:
    try:
        snap = _snapshot(req)
    except ValueError as e:  # a world the snapshot refuses answers its code, as the stateless call does
        return {"ok": False, "error": str(e)}
    return json.loads(snap.handle(json.dumps({k: v for k, v in req.items() if k not in WORLD})))


def test_there_are_at_least_thirty_cases():
    assert len(CASES) >= 30


@pytest.mark.parametrize("path", CASES, ids=lambda p: p.stem)
def test_agent_decide_case_through_the_binding(path):
    case = json.loads(path.read_text(encoding="utf-8"))
    name = case["name"]
    if "request_text" in case:
        text = case["request_text"]
        assert _contains(json.loads(_core.catalog_handle(text)), case["expect"]), name
        dup = '{"v":7,"op":"agent_decide","workspace":"ws_ops","workspace":"ws_ops"}'
        assert _contains(json.loads(_snapshot(json.loads(text)).handle(dup)), case["expect"]), name
        return
    pairs = [(case["request"], case["expect"])] + [(a["request"], a["expect"]) for a in case.get("also") or ()]
    for request, expect in pairs:
        got = json.loads(_core.catalog_handle(json.dumps(request)))
        assert _contains(got, expect), (name, got)
        if expect.get("error") == "missing_mode":
            continue
        snap = _through_a_snapshot(request)
        assert _contains(snap, expect), (name, "snapshot", snap)


NODES = [{"id": "org_default", "name": "Acme"},
         {"id": "cat_ops", "parent": "org_default", "name": "Operations"},
         {"id": "ns_agents", "parent": "cat_ops", "name": "Agents"},
         {"id": "ns_runbooks", "parent": "cat_ops", "name": "Runbooks"}]
WORKSPACES = [{"id": "ws_ops", "name": "Operations"}]
BINDINGS = [{"workspace": "ws_ops", "catalog": "cat_ops"}]
ASSETS = [{"id": "asset_agent_a", "namespace": "ns_agents"}, {"id": "asset_agent_b", "namespace": "ns_agents"}]
MEMBER = [{"workspace": "ws_ops", "ws_role": "user"}]
ALICE = catalog.principal2("alice", "operator", grants=[{"scope": "asset_agent_b", "privilege": "read"}],
                           memberships=MEMBER)
BOT_A = catalog.principal2("asset_agent_a", "operator", kind="agent",
                           grants=[{"scope": "asset_agent_b", "privilege": "read"},
                                   {"scope": "ns_runbooks", "privilege": "read"}], memberships=MEMBER)
STATE = {"asset": "asset_agent_b", "status": "approved", "max_depth": 3}


def _snap():
    return catalog.snapshot("shared", NODES, 7, workspaces=WORKSPACES, bindings=BINDINGS, assets=ASSETS)


def test_the_core_speaks_contract_7():
    assert catalog.A2A_CONTRACT == 7
    assert catalog.core_supports_a2a() is True
    assert 7 in list(_core.catalog_contracts())


def test_agent_decide_through_the_wrapper():
    snap = _snap()
    got = catalog.agent_decide(snap, [ALICE, BOT_A], "ws_ops", STATE)
    assert got["allowed"] is True and got["reason"] == "grant" and got["depth"] == 2
    assert got["chain_failed"] is None and got["effective"]["source"]["on"] == "asset_agent_b"
    assert set(got) == {"allowed", "reason", "chain_failed", "depth", "effective"}
    one = catalog.agent_decide(snap, ALICE, "ws_ops", STATE)  # a principal is a chain of one
    assert one["allowed"] is True and one["depth"] == 1
    pending = catalog.agent_decide(snap, ALICE, "ws_ops", {**STATE, "status": "pending"})
    assert (pending["allowed"], pending["reason"]) == (False, "agent_pending")
    cycle = catalog.agent_decide(snap, [ALICE, BOT_A], "ws_ops", {**STATE, "asset": "asset_agent_a"})
    assert cycle["reason"] == "delegation_cycle"
    stranger = catalog.principal2("bob", "operator", memberships=MEMBER)
    no = catalog.agent_decide(snap, [stranger, BOT_A], "ws_ops", STATE)
    assert (no["allowed"], no["reason"], no["chain_failed"]) == (False, "no_grant", 0)


def test_agent_decide_fails_closed_and_never_raises():
    snap = _snap()
    closed = {"allowed": False, "chain_failed": None, "depth": 0, "effective": None}
    for state, code in [({"status": "approved"}, "missing_asset"),
                        ({"asset": "asset_agent_b", "status": "live"}, "invalid_agent_state"),
                        ({"asset": "asset_agent_b", "status": "approved", "max_depth": 9}, "invalid_agent_state"),
                        ("approved", "invalid_agent_state"),
                        (None, "invalid_agent_state")]:
        assert catalog.agent_decide(snap, ALICE, "ws_ops", state) == {**closed, "reason": code}, state
    assert catalog.agent_decide(object(), ALICE, "ws_ops", STATE) == {**closed, "reason": "engine_error"}
    bad_chain = catalog.agent_decide(snap, [], "ws_ops", STATE)
    assert (bad_chain["allowed"], bad_chain["reason"]) == (False, "invalid_chain")


def test_namespace_read_for_through_the_wrapper():
    snap = _snap()
    ok = catalog.namespace_read_for(snap, BOT_A, "ws_ops", "ns_runbooks")
    assert ok["allowed"] is True and ok["reason"] == "grant"
    assert catalog.namespace_read_for(snap, BOT_A, "ws_ops", "ns_agents")["reason"] == "no_grant"
    assert catalog.namespace_read_for(snap, ALICE, "ws_ops", "ns_runbooks")["reason"] == "not_an_agent"
    assert catalog.namespace_read_for(snap, [ALICE, BOT_A], "ws_ops", "ns_runbooks") == {
        "allowed": False, "reason": "chain_not_supported", "effective": None, "chain_failed": None}
    assert catalog.namespace_read_for(object(), BOT_A, "ws_ops", "ns_runbooks")["reason"] == "engine_error"


def test_a_core_without_contract_7_answers_closed(monkeypatch):
    monkeypatch.setattr(_core, "catalog_contracts", lambda: [1, 2, 3, 4, 5, 6, 8])  # 8 = prompt registry, probed strictly
    import context_compiler
    monkeypatch.setattr(context_compiler, "catalog", catalog)  # restored at teardown, as is sys.modules
    monkeypatch.delitem(sys.modules, "context_compiler.catalog")
    old = importlib.import_module("context_compiler.catalog")
    assert old.core_supports_a2a() is False
    got = old.agent_decide(_snap(), ALICE, "ws_ops", STATE)
    assert got == {"allowed": False, "reason": "unsupported_core", "chain_failed": None, "depth": 0,
                   "effective": None}
    assert old.namespace_read_for(_snap(), BOT_A, "ws_ops", "ns_runbooks")["reason"] == "unsupported_core"


def test_chain_decide_through_the_wrapper():
    """C3 R4 Task 7: a ticket's whole chain decided again, hop by hop."""
    snap = _snap()
    bot_b = catalog.principal2("asset_agent_b", "operator", kind="agent", memberships=MEMBER)
    alice = catalog.principal2("alice", "operator", grants=[{"scope": "asset_agent_a", "privilege": "read"},
                                                            {"scope": "asset_agent_b", "privilege": "read"}],
                               memberships=MEMBER)
    st = {"status": "approved", "max_depth": 3}
    got = catalog.chain_decide(snap, [alice, BOT_A, bot_b], "ws_ops", [None, st, st])
    assert (got["allowed"], got["hop"], got["depth"]) == (True, 2, 2)
    assert set(got) == {"allowed", "reason", "chain_failed", "depth", "effective", "hop"}
    # the origin lost the middle agent: the first hop fails
    no_a = catalog.principal2("alice", "operator", grants=[{"scope": "asset_agent_b", "privilege": "read"}],
                              memberships=MEMBER)
    got = catalog.chain_decide(snap, [no_a, BOT_A, bot_b], "ws_ops", [None, st, st])
    assert (got["allowed"], got["reason"], got["hop"], got["chain_failed"]) == (False, "no_grant", 1, 0)
    # closed answers, never a raise
    assert catalog.chain_decide(snap, [alice, bot_b], "ws_ops", [None])["reason"] == "invalid_chain"
    assert catalog.chain_decide(snap, [alice, bot_b], "ws_ops", [None, {"status": "x"}])["reason"] == \
        "invalid_agent_state"
    assert catalog.chain_decide(snap, "nope", "ws_ops", [None])["reason"] == "invalid_request"
