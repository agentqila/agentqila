"""The thin wrapper over the Rust registry authorisation (cc-catalog::registry): the table is in Rust; this checks the
binding, the fail-closed paths and that the wrapper builds the engine's request from facts only."""
from __future__ import annotations

import json

import pytest

from context_compiler import registry_authz as ra

pytestmark = pytest.mark.skipif(not ra.core_supports_registry(), reason="core without the registry contract")

N = lambda i, p=None: {"id": i, "parent": p, "name": i}  # noqa: E731
NODES = [N("org_default"), N("cat_a", "org_default"), N("ns_a", "cat_a"), N("ns_b", "cat_a"),
         N("org_two"), N("cat_two", "org_two"), N("ns_two", "cat_two")]


def facts(grants=(), **kw):
    return ra.RegistryFacts(nodes=NODES, grants=list(grants), **kw)


def g(holder, scope, effect="allow", kind="user", action=ra.APPROVE, environments=()):
    return {"holder": holder, "holder_kind": kind, "action": action, "scope": scope, "effect": effect,
            "environments": list(environments)}


def actor(sub, role="operator", org="org_default", groups=()):
    return ra.actor_for({"sub": sub, "role": role}, {"org": org, "groups": list(groups)})


def test_actor_comes_from_the_session_and_the_server_never_from_a_body():
    a = ra.actor_for({"sub": "al", "role": "operator", "org": "org_two", "groups": ["grp_x"]}, {"org": "org_default", "groups": ["g1"]})
    assert (a["org"], a["groups"]) == ("org_default", ["g1"]), "org and groups are the server's, not the principal dict's"
    assert ra.actor_for(None)["sub"] == "" and ra.actor_for("x")["role"] == ""


def test_may_approve_through_the_hierarchy_with_deny_winning():
    f = facts([g("al", "cat_a"), g("al", "ns_b", "deny")])
    assert ra.may_approve(actor("al"), "ns_a", f)["allowed"]
    assert ra.may_approve(actor("al"), "ns_b", f)["reason"] == "deny_grant"
    assert ra.may_approve(actor("zed"), "ns_a", f)["reason"] == "no_grant"
    assert ra.may_approve(actor("root", "admin"), "ns_a", f)["reason"] == "role_admin"
    assert ra.may_approve(actor("al", groups=["grp_rev"]), "ns_a", facts([g("grp_rev", "ns_a", kind="group")]))["via"] == "grp_rev"


def test_the_other_actions_need_their_own_grant():
    f = facts([g("al", "ns_a", action=ra.SUBMIT)])
    assert ra.may_submit(actor("al"), "ns_a", f)["allowed"]
    assert not ra.may_approve(actor("al"), "ns_a", f)["allowed"]
    assert not ra.may_revoke(actor("al"), "ns_a", f)["allowed"]
    assert not ra.may_manage_rules(actor("al"), "ns_a", f)["allowed"]
    assert ra.may_manage_rules(actor("root", "admin"), "org_default", f)["allowed"]


def test_environment_and_cross_org():
    f = facts([g("al", "cat_a", environments=["staging"])])
    assert ra.may_approve(actor("al"), "ns_a", f, "staging")["allowed"]
    assert ra.may_approve(actor("al"), "ns_a", f, "prod")["reason"] == "environment_not_granted"
    a = actor("al")
    a["environment"] = "staging"
    assert ra.may_approve(a, "ns_a", facts(), "prod")["reason"] == "environment_mismatch"
    assert ra.may_approve(actor("root", "admin"), "ns_two", f)["reason"] == "cross_org_requires_two_key"


def test_two_key_names_the_missing_key():
    f = facts([g("ann", "cat_a"), g("bob", "cat_two")])
    keys = [{"org": "org_default", "scope": "ns_a", "actor": actor("ann")},
            {"org": "org_two", "scope": "ns_two", "actor": actor("bob", org="org_two")}]
    assert ra.may_approve_cross_org(keys, f)["allowed"]
    r = ra.may_approve_cross_org(keys, facts([g("ann", "cat_a")]))
    assert (r["allowed"], r["missing"]) == (False, ["org_two"])


def test_approver_candidates_feed_the_engine():
    f = facts([g("grp_ns", "ns_a", kind="group"), g("pat", "cat_a")], memberships=[{"group": "grp_ns", "member": "ann"}],
              admins=[{"sub": "root", "org": "org_default"}])
    r = ra.approver_candidates("ns_a", f)
    assert r["groups"] == ["grp_ns"] and r["principals"] == ["pat"] and r["admins"] == ["root"]
    assert r["group_members"] == {"grp_ns": ["ann"]} and r["default_level"] == "ns_a"
    assert ra.approver_candidates("ns_missing", f)["groups"] == []


def test_an_asset_scope_uses_its_namespace():
    f = facts([g("al", "ns_a")], asset_namespaces={"asset_1": "ns_a"})
    assert ra.may_approve(actor("al"), "asset_1", f)["allowed"]
    assert not ra.may_approve(actor("al"), "asset_2", f)["allowed"]


def test_local_mode_follows_the_role():
    assert ra.may_approve(actor("me", "admin"), "", facts(), mode="local")["allowed"]
    assert not ra.may_approve(actor("me", "viewer"), "", facts(), mode="local")["allowed"]


def test_fail_closed_paths(monkeypatch):
    monkeypatch.setattr(ra, "_SUPPORTED", False)
    assert ra.may_approve(actor("root", "admin"), "ns_a", facts())["reason"] == "unsupported_core"
    assert ra.approver_candidates("ns_a", facts())["groups"] == []
    monkeypatch.setattr(ra, "_SUPPORTED", True)
    monkeypatch.setattr(ra._core, "catalog_registry", lambda s: "not json", raising=False)
    assert ra.may_approve(actor("root", "admin"), "ns_a", facts())["reason"] == "engine_error"
    monkeypatch.setattr(ra._core, "catalog_registry", lambda s: json.dumps({"ok": False, "error": "invalid_request"}), raising=False)
    r = ra.may_approve(actor("root", "admin"), "ns_a", facts())
    assert (r["allowed"], r["reason"]) == (False, "invalid_request")
    def boom(s):
        raise RuntimeError("x")
    monkeypatch.setattr(ra._core, "catalog_registry", boom, raising=False)
    assert not ra.may_approve(actor("root", "admin"), "ns_a", facts())["allowed"]
