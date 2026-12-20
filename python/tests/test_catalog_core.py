"""The C3 catalog decisions through the Python binding: the shared conformance cases, the snapshot, the wrapper's
fail-closed answers and the install mode."""
from __future__ import annotations

import importlib
import json
import sys
import threading
from pathlib import Path

import pytest

from context_compiler import _core, catalog

CASES = sorted((Path(__file__).resolve().parents[2] / "crates" / "cc-catalog" / "tests" / "conformance").glob("*.json"))
NODES = [{"id": "org_default", "name": "Acme"},
         {"id": "cat_finance", "parent": "org_default", "name": "Finance"},
         {"id": "ns_payroll", "parent": "cat_finance", "name": "Payroll"},
         {"id": "cat_support", "parent": "org_default", "name": "Support"},
         {"id": "ns_tier1", "parent": "cat_support", "name": "Tier 1"}]


def _contains(got, want) -> bool:
    if isinstance(want, dict):
        return isinstance(got, dict) and all(k in got and _contains(got[k], v) for k, v in want.items())
    return got == want


def test_the_conformance_cases_exist():
    assert len(CASES) >= 30


def _pairs(path):
    """The case's request and expectation, then every `also` pair."""
    case = json.loads(path.read_text(encoding="utf-8"))
    return case["name"], [(case["request"], case["expect"])] + [(a["request"], a["expect"])
                                                                 for a in case.get("also") or ()]


def _through_a_snapshot(req):
    """The same request against a CatalogSnapshot: the hierarchy (for contract 2 also the workspaces and bindings,
    for contract 3 the registry and its policy, for contract 4 the projects, for contract 5 the assets) moves into the snapshot. A request without `mode` (the token ops)
    goes to an empty shared snapshot, as in the Rust runner (crates/cc-catalog/tests/conformance.rs)."""
    parts = tools = projects = assets = None
    if req.get("v") in (2, 3, 4, 5):
        parts = json.dumps({"workspaces": req.get("workspaces", []), "bindings": req.get("bindings", [])})
    if "registry" in req or "unregistered" in req:
        tools = json.dumps({"registry": req.get("registry", []), "unregistered": req.get("unregistered", "allow")})
    if "projects" in req:
        projects = json.dumps({"projects": req["projects"]})
    if "assets" in req:
        assets = json.dumps({"assets": req["assets"]})
    try:
        snap = _core.CatalogSnapshot(req.get("mode", "shared"), json.dumps(req.get("nodes", [])), 1, parts, tools,
                                     projects, assets)
    except ValueError as e:  # a world the snapshot refuses answers its code, as the stateless call does
        return {"ok": False, "error": str(e)}
    per_call = {k: v for k, v in req.items()
                if k not in ("mode", "nodes", "workspaces", "bindings", "registry", "unregistered", "projects", "assets")}
    return json.loads(snap.handle(json.dumps(per_call)))


@pytest.mark.parametrize("path", CASES, ids=lambda p: p.stem)
def test_conformance_case_through_the_binding(path):
    name, pairs = _pairs(path)
    for request, expect in pairs:
        got = json.loads(_core.catalog_handle(json.dumps(request)))
        assert _contains(got, expect), (name, got)
        snap = _through_a_snapshot(request)
        assert _contains(snap, expect), (name, "snapshot", snap)


def _request(path):
    return json.loads(path.read_text(encoding="utf-8"))["request"]


@pytest.mark.parametrize("path", [p for p in CASES if _request(p).get("v") == 1], ids=lambda p: p.stem)
def test_a_snapshot_gives_the_same_answer_as_the_stateless_call(path):
    req = _request(path)
    snap = catalog.snapshot(req["mode"], req["nodes"], 1)
    per_call = {k: v for k, v in req.items() if k not in ("mode", "nodes")}
    assert json.loads(snap.handle(json.dumps(per_call))) == json.loads(_core.catalog_handle(json.dumps(req)))


def test_finance_cannot_read_support_through_the_wrapper():
    snap = catalog.snapshot("shared", NODES, 3)
    fin = catalog.principal("fin", "operator", [{"scope": "cat_finance", "privilege": "content"}])
    assert catalog.decide(snap, fin, "ns_payroll", "content")["allowed"] is True
    assert catalog.decide(snap, fin, "ns_tier1", "read") == {"allowed": False, "reason": "no_grant",
                                                              "effective": {"privilege": None, "source": None,
                                                                            "capped": False}}
    assert catalog.visible(snap, fin, "org_default", "read") == {"all": False, "namespaces": ["ns_payroll"]}
    assert [n["id"] for n in catalog.tree(snap, fin)] == ["org_default", "cat_finance", "ns_payroll"]
    assert snap.version == 3 and snap.mode == "shared"


def test_errors_are_denials_never_exceptions():
    snap = catalog.snapshot("shared", NODES, 1)
    bad = {"sub": "x", "role": "viewer", "grants": [{"scope": "cat_finance", "privilege": "everything"}]}
    assert catalog.decide(snap, bad, "ns_payroll", "read") == {"allowed": False, "reason": "invalid_request",
                                                                "effective": None}
    assert catalog.visible(snap, bad, "org_default", "read")["namespaces"] == []
    assert catalog.tree(snap, bad) == [] and catalog.effective(snap, bad, "ns_payroll") is None


def test_bad_rows_raise_a_catalog_error_with_the_rust_code():
    with pytest.raises(catalog.CatalogError) as e:
        catalog.snapshot("shared", [{"id": "ns_x", "name": "X"}], 1)
    assert e.value.code == "bad_parent"
    with pytest.raises(catalog.CatalogError):
        catalog.snapshot("everyone", NODES, 1)


def test_install_mode_follows_the_bind_and_refuses_local_off_loopback(monkeypatch):
    monkeypatch.delenv(catalog.MODE_ENV, raising=False)
    assert catalog.resolve_mode(loopback=True) == "local"
    assert catalog.resolve_mode(loopback=False) == "shared"
    monkeypatch.setenv(catalog.MODE_ENV, "local")
    with pytest.raises(catalog.CatalogError) as e:
        catalog.resolve_mode(loopback=False)
    assert e.value.code == "local_mode_off_loopback"
    monkeypatch.setenv(catalog.MODE_ENV, "departments")
    assert catalog.resolve_mode(loopback=True) == "shared"


class _Unserializable:
    pass


def test_non_rust_failures_are_denials_too():
    snap = catalog.snapshot("shared", NODES, 1)
    fin = catalog.principal("fin", "operator", [{"scope": "cat_finance", "privilege": "content"}])
    assert catalog.decide(None, fin, "ns_payroll", "read")["allowed"] is False
    odd = {"sub": _Unserializable(), "role": "viewer", "grants": []}
    assert catalog.decide(snap, odd, "ns_payroll", "read") == {"allowed": False, "reason": "engine_error",
                                                                "effective": None}
    v = catalog.visible(snap, odd, "org_default", "read")
    assert v["all"] is False and v["namespaces"] == []
    assert catalog.visible(None, fin, "org_default", "read")["all"] is False
    assert catalog.effective(None, fin, "ns_payroll") is None and catalog.tree(None, fin) == []


def test_a_non_string_answer_is_unreadable_not_an_exception():
    class Weird:
        def handle(self, request):
            return None
    assert catalog.decide(Weird(), {}, "ns_payroll", "read")["allowed"] is False


def test_only_a_literal_true_allows():
    class Truthy:
        def handle(self, request):
            return json.dumps({"ok": True, "allowed": "yes", "all": 1, "namespaces": ["ns_x"]})
    assert catalog.decide(Truthy(), {}, "ns_x", "read")["allowed"] is False
    assert catalog.visible(Truthy(), {}, "org_default", "read")["all"] is False


def test_bad_inputs_to_snapshot_and_mode_raise_catalog_error():
    for args in (("shared", [_Unserializable()], 1), ("shared", NODES, 2 ** 80), ("shared", NODES, None)):
        with pytest.raises(catalog.CatalogError):
            catalog.snapshot(*args)
    with pytest.raises(catalog.CatalogError):
        catalog.resolve_mode(loopback=True, value=_Unserializable())


# --- contract 2: workspaces, the chain, tokens and the failure limiter (R2) ---------------------------------------

WS_NODES = NODES + [{"id": "cat_legacy", "parent": "org_default", "name": "Legacy"},
                    {"id": "ns_unassigned", "parent": "cat_legacy", "name": "Unassigned"}]
WORKSPACES = [{"id": "ws_fin", "name": "Finance", "status": "active"},
              {"id": "ws_sup", "name": "Support", "status": "active"},
              {"id": "ws_old", "name": "Old finance", "status": "archived"}]
BINDINGS = [{"workspace": "ws_fin", "catalog": "cat_finance", "access": "read_write"},
            {"workspace": "ws_fin", "catalog": "cat_legacy", "access": "read_only"},
            {"workspace": "ws_sup", "catalog": "cat_support", "access": "read_write"},
            {"workspace": "ws_old", "catalog": "cat_finance", "access": "read_write"}]
ANALYST = catalog.principal2("fin-analyst", "operator", grants=[{"scope": "org_default", "privilege": "content"}],
                             memberships=[{"workspace": "ws_fin", "ws_role": "user"}])
#: An agent acting for the analyst: a member of ws_fin, but with no grant of its own.
AGENT = catalog.principal2("asset_bot", "operator", kind="agent",
                           memberships=[{"workspace": "ws_fin", "ws_role": "user"}])
TOKEN_FACTS = {"workspace": "ws_fin", "expires_at": 2_000_000_000, "revoked": False, "principal_status": "active",
               "workspace_status": "active", "memberships": [{"workspace": "ws_fin", "ws_role": "user", "via": None}]}


def _ws_snap():
    return catalog.snapshot("shared", WS_NODES, 4, workspaces=WORKSPACES, bindings=BINDINGS)


def test_the_core_speaks_contract_4():
    assert catalog.CONTRACT_VERSION == 3  # the original contract constant stays 3; PRJ_CONTRACT is 4
    assert list(_core.catalog_contracts()) == [1, 2, 3, 4, 5, 6, 7, 8]
    assert catalog.core_supports_contract() is True


def test_the_wrapper_decides_in_workspaces():
    snap = _ws_snap()
    assert snap.version == 4
    got = catalog.ws_decide(snap, ANALYST, "ws_fin", "ns_payroll", "content")
    assert got["allowed"] is True and got["reason"] == "grant" and got["chain_failed"] is None
    assert catalog.ws_decide(snap, ANALYST, "ws_fin", "ns_tier1", "read")["reason"] == "not_bound"
    assert catalog.ws_decide(snap, ANALYST, "ws_sup", "ns_tier1", "read")["reason"] == "not_member"
    assert catalog.ws_visible(snap, ANALYST, "ws_fin", None, "read") == {"all": False,
                                                                         "namespaces": ["ns_payroll", "ns_unassigned"]}
    assert catalog.ws_visible(snap, ANALYST, "ws_fin", "cat_finance", "read")["namespaces"] == ["ns_payroll"]
    assert catalog.workspaces(snap, ANALYST) == [{"id": "ws_fin", "name": "Finance", "ws_role": "operator"}]  # legacy `user` reads as operator
    assert catalog.ws_admin(snap, ANALYST, "ws_fin") is False
    boss = catalog.principal2("boss", "admin")
    assert catalog.ws_admin(snap, boss, "ws_old") is True
    assert [w["id"] for w in catalog.workspaces(snap, boss)] == ["ws_fin", "ws_sup"]


def test_catalog_where_lists_bindings_the_caller_may_see():
    snap = _ws_snap()
    assert catalog.catalog_where(snap, ANALYST, "ws_fin", "cat_finance") == [
        {"workspace": "ws_fin", "name": "Finance", "status": "active", "access": "read_write"}]
    assert catalog.catalog_where(snap, ANALYST, "ws_sup", "cat_finance") == []
    boss = catalog.principal2("boss", "admin")
    assert [w["workspace"] for w in catalog.catalog_where(snap, boss, "ws_sup", "cat_finance")] == ["ws_fin", "ws_old"]
    bad = catalog.principal2("x", "viewer", grants=[{"scope": "cat_finance", "privilege": "everything"}])
    assert catalog.catalog_where(snap, bad, "ws_fin", "cat_finance") == []
    assert catalog.catalog_where(None, ANALYST, "ws_fin", "cat_finance") == []


def test_a_chain_is_allowed_only_if_every_link_is():
    snap = _ws_snap()
    got = catalog.ws_decide(snap, [ANALYST, AGENT], "ws_fin", "ns_payroll", "read")
    assert (got["allowed"], got["reason"], got["chain_failed"]) == (False, "no_grant", 1)
    assert catalog.ws_visible(snap, [ANALYST, AGENT], "ws_fin", None, "read")["namespaces"] == []
    assert catalog.ws_decide(snap, [ANALYST], "ws_fin", "ns_payroll", "read") == \
        catalog.ws_decide(snap, ANALYST, "ws_fin", "ns_payroll", "read")


def test_ws_errors_are_denials_never_exceptions():
    snap = _ws_snap()
    bad = catalog.principal2("x", "viewer", grants=[{"scope": "cat_finance", "privilege": "everything"}])
    assert catalog.ws_decide(snap, bad, "ws_fin", "ns_payroll", "read") == {
        "allowed": False, "reason": "invalid_request", "effective": None, "chain_failed": None}
    v = catalog.ws_visible(snap, bad, "ws_fin", None, "read")
    assert v["all"] is False and v["namespaces"] == [] and v["error"] == "invalid_request"
    assert catalog.workspaces(snap, bad) == [] and catalog.ws_admin(snap, bad, "ws_fin") is False
    odd = {"sub": _Unserializable(), "role": "viewer"}
    assert catalog.ws_decide(snap, odd, "ws_fin", "ns_payroll", "read")["reason"] == "engine_error"
    assert catalog.ws_decide(None, ANALYST, "ws_fin", "ns_payroll", "read")["allowed"] is False
    assert catalog.ws_visible(None, ANALYST, "ws_fin", None, "read")["namespaces"] == []
    assert catalog.workspaces(None, ANALYST) == [] and catalog.ws_admin(None, ANALYST, "ws_fin") is False

    class Truthy:
        def handle(self, request):
            return json.dumps({"ok": True, "allowed": 1, "admin": "yes", "all": 1, "namespaces": ["ns_x"],
                               "workspaces": "ws_fin"})
    assert catalog.ws_decide(Truthy(), ANALYST, "ws_fin", "ns_x", "read")["allowed"] is False
    assert catalog.ws_admin(Truthy(), ANALYST, "ws_fin") is False
    assert catalog.ws_visible(Truthy(), ANALYST, "ws_fin", None, "read")["all"] is False
    assert catalog.workspaces(Truthy(), ANALYST) == []


def test_bad_workspace_rows_raise_a_catalog_error():
    with pytest.raises(catalog.CatalogError) as e:
        catalog.snapshot("shared", WS_NODES, 1, workspaces=WORKSPACES,
                         bindings=[{"workspace": "ws_nope", "catalog": "cat_finance"}])
    assert e.value.code == "invalid_workspaces"


def test_a_core_without_contract_2_denies_every_ws_call(monkeypatch):
    snap = _ws_snap()
    monkeypatch.delenv("CC_CORE_STRICT", raising=False)
    monkeypatch.setattr(_core, "catalog_contracts", lambda: [1])
    monkeypatch.setattr(catalog, "_SUPPORTED", catalog._handshake())
    assert catalog.core_supports_contract() is False
    denied = {"allowed": False, "reason": "unsupported_core", "effective": None, "chain_failed": None}
    assert catalog.ws_decide(snap, ANALYST, "ws_fin", "ns_payroll", "read") == denied
    assert catalog.ws_visible(snap, ANALYST, "ws_fin", None, "read") == {"all": False, "namespaces": [],
                                                                         "error": "unsupported_core"}
    assert catalog.workspaces(snap, ANALYST) == [] and catalog.ws_admin(snap, ANALYST, "ws_fin") is False
    minted = _core.token_mint()
    facts = dict(TOKEN_FACTS, hash=minted["hash"])
    assert catalog.token_check(minted["token"], facts, 1_900_000_000) == {
        "allowed": False, "reason": "unsupported_core", "token_id": None}
    assert catalog.token_parse(minted["token"]) is None
    with pytest.raises(catalog.CatalogError) as e:
        catalog.token_mint()
    assert e.value.code == "unsupported_core"
    with pytest.raises(catalog.CatalogError):
        catalog.snapshot("shared", WS_NODES, 1, workspaces=WORKSPACES, bindings=BINDINGS)
    assert catalog.FailureLimiter().blocked("10.0.0.1", 0) is True
    # R1 calls keep working on such a core.
    fin = catalog.principal("fin", "operator", [{"scope": "cat_finance", "privilege": "content"}])
    assert catalog.decide(catalog.snapshot("shared", NODES, 1), fin, "ns_payroll", "read")["allowed"] is True
    assert catalog.resolve_mode(loopback=True, value="local") == "local"


def test_strict_mode_refuses_to_import(monkeypatch):
    monkeypatch.setenv("CC_CORE_STRICT", "1")
    monkeypatch.setattr(_core, "catalog_contracts", lambda: [1])
    import context_compiler
    monkeypatch.setattr(context_compiler, "catalog", catalog)  # restored at teardown, as is sys.modules
    monkeypatch.delitem(sys.modules, "context_compiler.catalog")
    with pytest.raises(ImportError, match="contract 3"):
        importlib.import_module("context_compiler.catalog")
    monkeypatch.setattr(_core, "catalog_contracts", lambda: [1, 2, 3, 4])
    with pytest.raises(ImportError, match="contract 5"):
        monkeypatch.delitem(sys.modules, "context_compiler.catalog", raising=False)
        importlib.import_module("context_compiler.catalog")
    monkeypatch.setattr(_core, "catalog_contracts", lambda: [1, 2, 3, 4, 5])
    with pytest.raises(ImportError, match="contract 8"):
        monkeypatch.delitem(sys.modules, "context_compiler.catalog", raising=False)
        importlib.import_module("context_compiler.catalog")
    monkeypatch.setattr(_core, "catalog_contracts", lambda: [1, 2, 3, 4, 5, 8])
    monkeypatch.delitem(sys.modules, "context_compiler.catalog", raising=False)
    mod = importlib.import_module("context_compiler.catalog")
    assert mod.core_supports_contract() is True and mod.core_supports_assets() is True


def test_token_mint_then_check_allows_with_matching_facts():
    minted = catalog.token_mint()
    assert set(minted) == {"token", "token_id", "prefix", "hash"}
    token = minted["token"]
    assert token.startswith("ccwt_" + minted["token_id"] + "_") and minted["prefix"] == "ccwt_" + minted["token_id"]
    assert len(token) == 65 and catalog.token_hash(token) == minted["hash"]
    assert catalog.token_parse(token) == minted["token_id"]
    facts = dict(TOKEN_FACTS, hash=minted["hash"])
    assert catalog.token_check(token, facts, 1_900_000_000) == {"allowed": True, "reason": "allowed",
                                                                 "token_id": minted["token_id"]}
    assert catalog.token_check(token, dict(facts, revoked=True), 1_900_000_000)["reason"] == "token_revoked"
    assert catalog.token_check(token, facts, 2_000_000_000)["reason"] == "token_expired"
    unknown = catalog.token_check(token, None, 1_900_000_000)
    wrong = catalog.token_check(token, dict(facts, hash=catalog.token_hash(catalog.token_mint()["token"])),
                                1_900_000_000)
    assert unknown == wrong == {"allowed": False, "reason": "invalid_credential", "token_id": minted["token_id"]}
    assert catalog.token_mint()["token"] != token


def test_token_parse_never_echoes():
    minted = catalog.token_mint()
    secret = minted["token"].rsplit("_", 1)[1]
    for bad in ("", "hunter2", minted["token"] + "x", minted["token"].upper(), "ccwt_" + secret, None, 42):
        assert catalog.token_parse(bad) is None
        got = catalog.token_check(bad, None, 0)
        assert got["allowed"] is False and got["reason"] == "invalid_credential"
    assert _core.token_parse("hunter2") is None
    raw = _core.token_check(minted["token"], None, 0)
    assert secret not in raw and minted["token"] not in raw
    bad_facts = _core.token_check(minted["token"], '{"hash": "' + secret + '"}', 0)
    assert json.loads(bad_facts) == {"ok": False, "error": "invalid_request"} and secret not in bad_facts
    assert catalog.token_check(minted["token"], {"hash": secret}, 0)["reason"] == "invalid_request"


def test_limiter_blocks_the_21st_failure():
    lim = catalog.FailureLimiter()
    for _ in range(20):
        assert lim.blocked("10.0.0.1", 100) is False
        lim.fail("10.0.0.1", 100)
    assert lim.blocked("10.0.0.1", 100) is False
    lim.fail("10.0.0.1", 100)
    assert lim.blocked("10.0.0.1", 100) is True
    assert lim.blocked("10.0.0.2", 100) is False
    assert lim.blocked("10.0.0.1", 160) is False
    small = catalog.FailureLimiter(per_minute=1, block_s=5, capacity=1)
    small.fail("a", 0)
    small.fail("a", 0)
    assert small.blocked("a", 4) is True and small.blocked("a", 5) is False
    assert catalog.FailureLimiter().blocked(None, 0) is True


def test_the_limiter_is_shared_safely_between_threads():
    lim = _core.FailureLimiter(per_minute=1000, block_s=60, capacity=65536)
    def hammer(i):
        for j in range(250):
            lim.fail(f"10.0.{i}.{j}", 0)
    threads = [threading.Thread(target=hammer, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(lim) == 2000


def test_a_core_without_contract_5_denies_asset_calls(monkeypatch):
    snap = _ws_snap()
    monkeypatch.delenv("CC_CORE_STRICT", raising=False)
    monkeypatch.setattr(_core, "catalog_contracts", lambda: [1, 2, 3, 4])
    monkeypatch.setattr(catalog, "_ASSETS_SUPPORTED", catalog._asset_handshake())
    assert catalog.core_supports_assets() is False
    assert catalog.asset_decide(snap, ANALYST, "ws_fin", "asset_00000000000000a1", "read") == {
        "allowed": False, "reason": "unsupported_core", "effective": None, "chain_failed": None}
    assert catalog.assets_visible(snap, ANALYST, "ws_fin", "ns_payroll", "read") == {
        "all": False, "assets": [], "error": "unsupported_core"}
    with pytest.raises(catalog.CatalogError) as e:
        catalog.snapshot("shared", WS_NODES, 1, workspaces=WORKSPACES, bindings=BINDINGS, assets=[])
    assert e.value.code == "unsupported_core"
    # contracts 1 to 4 keep working
    assert catalog.ws_decide(snap, ANALYST, "ws_fin", "ns_payroll", "read")["reason"] != "unsupported_core"


def test_asset_wrappers_decide_and_fail_closed():
    asset, sibling = "asset_00000000000000a1", "asset_00000000000000a2"
    who = catalog.principal2("ana", "operator", grants=[{"scope": asset, "privilege": "read"}],
                             memberships=[{"workspace": "ws_fin"}])
    snap = catalog.snapshot("shared", WS_NODES, 1, workspaces=WORKSPACES, bindings=BINDINGS,
                            assets=[{"id": asset, "namespace": "ns_payroll"},
                                    {"id": sibling, "namespace": "ns_payroll"}])
    got = catalog.asset_decide(snap, who, "ws_fin", asset, "read")
    assert got["allowed"] is True and got["reason"] == "grant"
    assert catalog.asset_decide(snap, who, "ws_fin", sibling, "read")["allowed"] is False
    assert catalog.asset_decide(snap, who, "ws_fin", asset, "content")["allowed"] is False
    assert catalog.assets_visible(snap, who, "ws_fin", "ns_payroll", "read") == {"all": False, "assets": [asset]}
    # an unknown asset, a bad snapshot object and a bad assets part all deny
    assert catalog.asset_decide(snap, who, "ws_fin", "asset_00000000000000ff", "read")["allowed"] is False
    assert catalog.asset_decide(None, who, "ws_fin", asset, "read")["reason"] == "engine_error"
    assert catalog.assets_visible(None, who, "ws_fin", "ns_payroll", "read") == {
        "all": False, "assets": [], "error": "engine_error"}
    with pytest.raises(catalog.CatalogError) as e:
        catalog.snapshot("shared", WS_NODES, 1, workspaces=WORKSPACES, bindings=BINDINGS,
                         assets=[{"id": "asset_A1", "namespace": "ns_payroll"}])
    assert e.value.code == "invalid_assets"


def test_read_assets_drops_rows_with_a_malformed_asset_id():
    """One malformed row must not deny the whole catalog: only well-formed ids reach the snapshot."""
    from context_compiler import catalog_store

    class _Cur:
        def fetchall(self):
            return [("asset_00000000000000a1", "ns_pay"), ("asset_BAD", "ns_pay"), ("asset_00000000000000a2", "ns_gone")]

    class _Conn:
        def execute(self, *_a, **_k):
            return _Cur()

    out = catalog_store.read_assets(_Conn(), [{"id": "ns_pay", "parent": None, "name": "p"}])
    assert out == [{"id": "asset_00000000000000a1", "namespace": "ns_pay"}]
