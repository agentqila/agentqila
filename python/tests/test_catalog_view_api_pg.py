"""The Context catalog page's endpoints (catalog_view_api) on a scratch Postgres database, in the shared C3 world: the level
picker, node scoping, the roll-up, policy locks and exceptions, the registry writes. Every refusal path, the admin gate and the
audit rows. The rules themselves are Rust tests (crates/cc-catalog level_view.rs, policy_model.rs)."""
from __future__ import annotations

import time

import pytest

from _scratch_pg import requires_postgres

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from _c3_world import world  # noqa: E402,F401
from _dash import auth, remote_client  # noqa: E402
from context_compiler import catalog_store as store  # noqa: E402


def _c(w):
    return remote_client(w.app)


def _h(w, who):
    return auth(w.users[who].token)


def _org(w):
    return auth(w.users["admin"].token)


def _sql(w, sql, params=()):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        cur = conn.execute(sql, params)
        rows = cur.fetchall() if cur.description else []
        conn.commit()
        return rows


def _migrate(w):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        store.apply_governance_migration(conn)
        conn.commit()


def _asset(w, ns, kind="agent", name="planner"):
    r = _c(w).post("/api/admin/catalog/assets", json={"namespace_id": ns, "kind": kind, "name": name}, headers=_h(w, "admin"))
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _audit(w, action):
    return _sql(w, "SELECT actor, resource_id, detail FROM cc_audit_log WHERE action = %s ORDER BY id", (action,))


# ---- level picker ----

def test_levels_lists_the_hierarchy_with_counts_and_a_subtitle(world):
    w = world
    _asset(w, w.fin_ns, "agent", "a1")
    _asset(w, w.fin_ns, "agent", "a2")
    _asset(w, w.sup_ns, "agent", "a3")
    out = _c(w).get("/api/catalog/levels", headers=_h(w, "admin")).json()
    by = {n["id"]: n for lv in out["levels"] for n in lv["nodes"]}
    assert by["org_default"]["subtitle"].startswith("3 assets in ")
    assert by[w.fin_cat]["subtitle"] == "2 assets in 1 namespace"
    assert by[w.fin_ns]["subtitle"] == "2 assets"
    assert [lv["level"] for lv in out["levels"]] == ["org", "catalog", "namespace"]
    sel = _c(w).get("/api/catalog/levels", params={"node": w.fin_cat}, headers=_h(w, "admin")).json()
    assert sel["selected"] == w.fin_cat and [p["level"] for p in sel["path"]] == ["org", "catalog"]


def test_levels_counts_only_what_the_caller_may_read(world):
    w = world
    _asset(w, w.fin_ns, "agent", "a1")
    _asset(w, w.sup_ns, "agent", "a3")
    out = _c(w).get("/api/catalog/levels", headers=_h(w, "sup")).json()
    by = {n["id"]: n for lv in out["levels"] for n in lv["nodes"]}
    assert by["org_default"]["assets"] == 1  # Support only; Finance is not readable to it
    assert by[w.sup_ns]["subtitle"] == "1 asset"


def test_levels_refuses_a_malformed_node(world):
    assert _c(world).get("/api/catalog/levels", params={"node": "bad id"}, headers=_h(world, "admin")).status_code == 400


# ---- node scoping ----

def test_registry_and_health_take_a_node(world):
    w = world
    _asset(w, w.fin_ns, "agent", "a1")
    _asset(w, w.sup_ns, "agent", "a3")
    c, h = _c(w), _h(w, "admin")
    org = c.get("/api/catalog/registry", headers=h).json()
    cat = c.get("/api/catalog/registry", params={"node": w.fin_cat}, headers=h).json()
    assert {r["name"] for r in org["rows"]} >= {"a1", "a3"}
    assert {r["name"] for r in cat["rows"]} == {"a1"} and cat["attributed_only"] is True and cat["node"] == w.fin_cat
    assert org["attributed_only"] is False
    health = c.get("/api/catalog/health", params={"node": w.fin_cat}, headers=h).json()
    assert health["attributed_only"] is True and health["registered"] == 1
    assert next(t for t in health["tiles"] if t["key"] == "shadow")["recorded"] is False
    assert c.get("/api/catalog/registry", params={"node": "cat_nonexistent"}, headers=h).status_code == 404
    assert c.get("/api/catalog/health", params={"node": "nope"}, headers=h).status_code == 400


def test_a_node_the_caller_cannot_see_is_a_404(world):
    w = world
    assert _c(w).get("/api/catalog/registry", params={"node": w.fin_cat}, headers=_h(w, "sup")).status_code == 404


# ---- roll-up ----

def test_rollup_has_a_row_per_child_with_severity_and_impact(world):
    w = world
    _migrate(w)
    _asset(w, w.fin_ns, "agent", "a1")
    c, h = _c(w), _h(w, "admin")
    org = c.get("/api/catalog/rollup", headers=h).json()
    assert org["child_level"] == "catalog" and org["node"]["id"] == "org_default"
    fin = next(r for r in org["rows"] if r["id"] == w.fin_cat)
    assert fin["assets"] == 1 and fin["severity"] in ("low", "medium", "high")
    assert fin["impact"]["failing_assets"] == 1 and fin["subtitle"] == "1 asset in 1 namespace"
    empty = next(r for r in org["rows"] if r["id"] != w.fin_cat and r["assets"] == 0)
    assert empty["severity"] == "none"
    ns = c.get("/api/catalog/rollup", params={"node": w.fin_ns}, headers=h).json()
    assert ns["child_level"] == "asset" and [r["name"] for r in ns["rows"]] == ["a1"]
    assert c.get("/api/catalog/rollup", params={"node": "bad"}, headers=h).status_code == 400
    assert c.get("/api/catalog/rollup", params={"node": "ns_nope"}, headers=h).status_code == 404


# ---- policy locks ----

def test_locks_are_set_listed_shown_on_the_policy_and_removed(world):
    w = world
    aid = _asset(w, w.fin_ns, "tool", "Bash")
    c, h = _c(w), _h(w, "admin")
    body = {"node_id": w.fin_cat, "key": "owner", "mandatory": False, "overridable_to": "namespace"}
    assert c.put("/api/admin/catalog/policy-locks", json=body, headers=h).json()["lock"]["overridable_to"] == "namespace"
    listed = c.get("/api/catalog/policy-locks", params={"node": w.fin_cat}, headers=h).json()
    assert [(r["key"], r["overridable_to"], r["node_name"]) for r in listed["locks"]] == [("owner", "namespace", "Finance")]
    assert {k["key"] for k in listed["keys"]} == {"governance_status", "environment", "risk_class", "visibility", "owner"}
    pol = c.get(f"/api/catalog/assets/{aid}/effective-policy", headers=h).json()
    owner = next(s for s in pol["settings"] if s["key"] == "owner")
    assert owner["lock"]["state"] == "set" and owner["lock"]["overridable_to"] == "namespace"
    assert "Finance" in owner["lock"]["text"] and owner["rule"]
    assert next(s for s in pol["settings"] if s["key"] == "environment")["lock"]["state"] == "none"
    assert c.put("/api/admin/catalog/policy-locks", json={**body, "mandatory": True, "overridable_to": None}, headers=h).status_code == 200
    assert c.delete("/api/admin/catalog/policy-locks", params={"node_id": w.fin_cat, "key": "owner"}, headers=h).json() == {"ok": True}
    assert c.delete("/api/admin/catalog/policy-locks", params={"node_id": w.fin_cat, "key": "owner"}, headers=h).status_code == 404
    assert [a for a, *_ in _sql(w, "SELECT action FROM cc_audit_log WHERE action LIKE 'policy_lock%%' ORDER BY id")] == \
        ["policy_lock_set", "policy_lock_set", "policy_lock_delete"]


def test_lock_writes_refuse_bad_input_and_non_admins(world):
    w = world
    c, h = _c(w), _h(w, "admin")
    put = lambda **b: c.put("/api/admin/catalog/policy-locks", json=b, headers=h)  # noqa: E731
    r = put(node_id=w.fin_ns, key="owner", mandatory=False, overridable_to="catalog")
    assert r.status_code == 400 and r.json()["error"] == "override_level_not_below_node" and r.json()["text"]
    assert put(node_id=w.fin_cat, key="owner", mandatory=False).json()["error"] == "lock_needs_mode"
    assert put(node_id=w.fin_cat, key="owner", mandatory=True, overridable_to="asset").json()["error"] == "mandatory_has_no_override_level"
    assert put(node_id=w.fin_cat, key="nope", mandatory=True).json()["error"] == "invalid_key"
    assert put(node_id="bad", key="owner", mandatory=True).status_code == 400
    assert put(node_id="cat_nonexistent", key="owner", mandatory=True).status_code == 404
    assert put(node_id=w.fin_cat, key="owner", mandatory="yes").status_code == 400
    for who in ("fin", "sup", "aud"):
        assert c.put("/api/admin/catalog/policy-locks", json={"node_id": w.fin_cat, "key": "owner", "mandatory": True},
                     headers=_h(w, who)).status_code == 403
        assert c.delete("/api/admin/catalog/policy-locks", params={"node_id": w.fin_cat, "key": "owner"}, headers=_h(w, who)).status_code == 403


def test_a_locked_setting_cannot_be_edited_without_an_exception(world):
    w = world
    _migrate(w)
    aid = _asset(w, w.fin_ns, "tool", "Bash")
    c, h = _c(w), _h(w, "admin")
    assert c.put("/api/admin/catalog/policy-locks", json={"node_id": "org_default", "key": "owner", "mandatory": True}, headers=h).status_code == 200
    import psycopg

    def edit(change):
        with psycopg.connect(w.dsn) as conn:
            try:
                return store.edit_asset_governance(conn, aid, {**change, "reason": "handover"}, "bob")
            finally:
                conn.commit()

    with pytest.raises(store.GovernanceEditRefused, match="policy_locked"):
        edit({"owner": "ana"})
    # an edit of a setting that is not locked still works
    assert [c_["field"] for c_ in edit({"environment": "dev"})] == ["environment"]
    # a request by `fin`, approved by the admin, lets the edit through until it ends
    ask = c.post("/api/policy/exceptions", json={"asset_id": aid, "key": "owner", "reason": "handover",
                                                  "expires_s": int(time.time()) + 86400}, headers=_h(w, "fin"))
    assert ask.status_code == 200, ask.text
    eid = ask.json()["exception"]["id"]
    with pytest.raises(store.GovernanceEditRefused, match="policy_locked"):
        edit({"owner": "ana"})  # the request is still pending
    assert c.post(f"/api/policy/exceptions/{eid}/approve", json={"note": "ok"}, headers=h).status_code == 200
    assert [c_["field"] for c_ in edit({"owner": "ana"})] == ["owner"]
    assert _sql(w, "SELECT owner FROM cc_assets WHERE asset_id = %s", (aid,))[0][0] == "ana"
    assert c.post(f"/api/policy/exceptions/{eid}/revoke", headers=h).status_code == 200
    with pytest.raises(store.GovernanceEditRefused, match="policy_locked"):
        edit({"owner": "bob"})  # revoked: locked again


# ---- exceptions ----

def _ask(w, aid, who="fin", **over):
    body = {"asset_id": aid, "key": "owner", "reason": "need it", "expires_s": int(time.time()) + 3 * 86400, **over}
    return _c(w).post("/api/policy/exceptions", json=body, headers=_h(w, who))


def test_exception_request_validates_and_is_audited(world):
    w = world
    aid = _asset(w, w.fin_ns, "tool", "Bash")
    ok = _ask(w, aid)
    assert ok.status_code == 200 and ok.json()["exception"]["status"] == "pending"
    for over, code in (({"key": "nope"}, "invalid_key"), ({"reason": "  "}, "reason_required"), ({"reason": "x" * 501}, "reason_too_long"),
                       ({"expires_s": None}, "expires_required"), ({"expires_s": 5}, "expires_in_past"),
                       ({"expires_s": int(time.time()) + 400 * 86400}, "expires_too_far")):
        r = _ask(w, aid, **over)
        assert r.status_code == 400 and r.json()["error"] == code and r.json()["text"], (over, r.text)
    assert _ask(w, "bad").status_code == 400
    assert _ask(w, "asset_0000000000000000").status_code == 404
    assert _ask(w, aid, who="sup").status_code == 404  # Finance is not visible to Support
    assert [r[1] for r in _audit(w, "policy_exception_request")] == [aid]


def test_exceptions_are_listed_by_who_asks_and_decided_by_an_admin(world):
    w = world
    aid = _asset(w, w.fin_ns, "tool", "Bash")
    c, adm = _c(w), _h(w, "admin")
    one = _ask(w, aid).json()["exception"]["id"]
    two = _ask(w, aid, key="risk_class").json()["exception"]["id"]
    mine = c.get("/api/policy/exceptions", headers=_h(w, "fin")).json()
    assert mine["scope"] == "own" and {e["id"] for e in mine["exceptions"]} == {one, two}
    assert c.get("/api/policy/exceptions", headers=_h(w, "sup")).json()["exceptions"] == []
    every = c.get("/api/policy/exceptions", params={"status": "pending", "asset_id": aid}, headers=adm).json()
    assert every["scope"] == "all" and {e["id"] for e in every["exceptions"]} == {one, two}
    assert c.get("/api/policy/exceptions", params={"status": "weird"}, headers=adm).status_code == 400
    assert c.get("/api/policy/exceptions", params={"asset_id": "bad"}, headers=adm).status_code == 400
    # only an admin decides
    for who in ("fin", "sup"):
        assert c.post(f"/api/policy/exceptions/{one}/approve", headers=_h(w, who)).status_code == 403
    appr = c.post(f"/api/policy/exceptions/{one}/approve", json={"note": "fine"}, headers=adm).json()["exception"]
    assert appr["status"] == "approved" and appr["decided_by"] == w.users["admin"].name and appr["decision_note"] == "fine"
    again = c.post(f"/api/policy/exceptions/{one}/approve", headers=adm)
    assert again.status_code == 409 and again.json()["error"] == "not_pending"
    assert c.post(f"/api/policy/exceptions/{two}/deny", headers=adm).json()["exception"]["status"] == "denied"
    assert c.post(f"/api/policy/exceptions/{two}/revoke", headers=adm).json()["error"] == "not_approved"
    rev = c.post(f"/api/policy/exceptions/{one}/revoke", headers=adm).json()["exception"]
    assert rev["status"] == "revoked"
    assert c.post("/api/policy/exceptions/pex_0000000000000000/approve", headers=adm).status_code == 404
    assert c.post("/api/policy/exceptions/zzz/approve", headers=adm).status_code == 404
    assert [r[1] for r in _audit(w, "policy_exception_approve")] == [aid]
    assert len(_audit(w, "policy_exception_deny")) == 1 and len(_audit(w, "policy_exception_revoke")) == 1


def test_in_shared_mode_nobody_decides_their_own_request_and_an_expired_one_is_closed(world):
    w = world
    aid = _asset(w, w.fin_ns, "tool", "Bash")
    c, adm = _c(w), _h(w, "admin")
    mine = _ask(w, aid, who="admin").json()["exception"]["id"]
    r = c.post(f"/api/policy/exceptions/{mine}/approve", headers=adm)
    assert r.status_code == 409 and r.json()["error"] == "self_approval"
    old = _ask(w, aid).json()["exception"]["id"]
    _sql(w, "UPDATE cc_policy_exceptions SET expires_at = NOW() - interval '1 hour' WHERE exception_id = %s", (old,))
    r = c.post(f"/api/policy/exceptions/{old}/approve", headers=adm)
    assert r.status_code == 409 and r.json()["error"] == "expired"
    listed = {e["id"]: e for e in c.get("/api/policy/exceptions", headers=adm).json()["exceptions"]}
    assert listed[old]["state"] == "expired" and listed[old]["days_left"] is None


# ---- registry writes ----

def _traffic(monkeypatch, rows):
    from context_compiler import usage_registry as ur
    monkeypatch.setattr(ur, "observed_facts", lambda conn, now, level=None: [dict(r) for r in rows])
    # shared mode shows traffic to an organization-wide reader or a view level; the test stands in for the level
    from context_compiler import view_level
    monkeypatch.setattr(view_level, "current_set", lambda: {"workspaces": ["ws_default"], "namespaces": []})


def _seen(kind, name, calls=3):
    now = int(time.time())
    return {"kind": kind, "name": name, "first_seen_s": now - 100, "last_seen_s": now - 10, "calls": calls, "cost_usd": None}


def test_withhold_registers_a_shadow_name_as_quarantined_and_is_reversible(world, monkeypatch):
    w = world
    _migrate(w)
    _traffic(monkeypatch, [_seen("tool", "mystery_tool"), _seen("agent", "ghost_agent")])
    c, h = _c(w), _org(w)
    row = next(r for r in c.get("/api/catalog/registry", headers=h).json()["rows"] if r["name"] == "mystery_tool")
    assert row["status"] == "shadow"
    r = c.post("/api/admin/catalog/registry/withhold", json={"kind": "tool", "name": "mystery_tool", "reason": "unreviewed", "namespace_id": w.fin_ns}, headers=h)
    assert r.status_code == 200, r.text
    aid = r.json()["asset_id"]
    assert store.ASSET_ID.match(aid)
    assert _sql(w, "SELECT governance_status FROM cc_assets WHERE asset_id = %s", (aid,))[0][0] == "quarantined"
    row = next(r for r in c.get("/api/catalog/registry", headers=h).json()["rows"] if r["name"] == "mystery_tool")
    assert row["withheld"] is True and row["status"] != "shadow"
    again = c.post("/api/admin/catalog/registry/withhold", json={"kind": "tool", "name": "mystery_tool"}, headers=h)
    assert again.status_code == 409 and again.json()["error"] == "not_shadow"
    assert c.post("/api/admin/catalog/registry/withhold", json={"kind": "agent", "name": "ghost_agent"}, headers=h).json()["error"] == "kind_not_withholdable"
    assert c.post("/api/admin/catalog/registry/withhold", json={"kind": "tool"}, headers=h).status_code == 400
    assert c.post("/api/admin/catalog/registry/withhold", json={"kind": "tool", "name": "mystery2", "namespace_id": "bad"}, headers=h).status_code in (400, 409)
    assert c.delete(f"/api/admin/catalog/registry/withhold/{aid}", headers=h).json()["ok"] is True
    assert next(r for r in c.get("/api/catalog/registry", headers=h).json()["rows"] if r["name"] == "mystery_tool")["status"] == "shadow"
    assert c.delete(f"/api/admin/catalog/registry/withhold/{aid}", headers=h).status_code == 404
    assert len(_audit(w, "tool_withhold")) == 1 and len(_audit(w, "tool_unwithhold")) == 1


def test_unwithhold_refuses_a_registration_that_is_not_withheld(world):
    w = world
    _migrate(w)
    aid = _asset(w, w.fin_ns, "tool", "Bash")
    r = _c(w).delete(f"/api/admin/catalog/registry/withhold/{aid}", headers=_h(w, "admin"))
    assert r.status_code == 409 and r.json()["error"] == "not_withheld"
    assert _c(w).delete("/api/admin/catalog/registry/withhold/bad", headers=_h(w, "admin")).status_code == 404


def test_retire_removes_an_unused_agent_and_refuses_a_used_one(world, monkeypatch):
    w = world
    unused = _asset(w, w.fin_ns, "agent", "old_agent")
    used = _asset(w, w.fin_ns, "agent", "busy_agent")
    tool = _asset(w, w.fin_ns, "tool", "Bash")
    _traffic(monkeypatch, [_seen("agent", "busy_agent")])
    c, h = _c(w), _org(w)
    r = c.delete(f"/api/admin/catalog/registry/agents/{used}", headers=h)
    assert r.status_code == 409 and r.json()["error"] == "not_unused"
    assert c.delete(f"/api/admin/catalog/registry/agents/{tool}", headers=h).status_code == 404  # a tool is not an agent
    assert c.delete(f"/api/admin/catalog/registry/agents/{unused}", headers=h).json() == {"ok": True}
    assert _sql(w, "SELECT 1 FROM cc_assets WHERE asset_id = %s", (unused,)) == []
    assert c.delete(f"/api/admin/catalog/registry/agents/{unused}", headers=h).status_code == 404
    assert [r[1] for r in _audit(w, "agent_retire")] == [unused]
    # reversible: register it again
    assert _asset(w, w.fin_ns, "agent", "old_agent").startswith("asset_")


def test_registry_writes_are_admin_only(world):
    w = world
    aid = _asset(w, w.fin_ns, "agent", "old_agent")
    c = _c(w)
    for who in ("fin", "sup", "aud"):
        h = _h(w, who)
        assert c.post("/api/admin/catalog/registry/withhold", json={"kind": "tool", "name": "x"}, headers=h).status_code == 403
        assert c.delete(f"/api/admin/catalog/registry/withhold/{aid}", headers=h).status_code == 403
        assert c.delete(f"/api/admin/catalog/registry/agents/{aid}", headers=h).status_code == 403
