"""DELETE /api/admin/catalog/nodes/{node_id}: a catalog or namespace is deleted only when empty, never a system node, only
with its name typed back (confirm), and only by someone Rust lets manage it. Scratch Postgres only (never ccdb)."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres

pytestmark = requires_postgres
pytest.importorskip("fastapi")

from _c3_world import world  # noqa: E402,F401
from _dash import auth, remote_client  # noqa: E402
from context_compiler import catalog_store as store  # noqa: E402


def _delete(w, who, node, body):
    return remote_client(w.app).request("DELETE", f"/api/admin/catalog/nodes/{node}", json=body,
                                        headers=auth(w.users[who].token))


def _exists(w, node):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        return conn.execute("SELECT (SELECT COUNT(*) FROM cc_catalogs WHERE catalog_id = %(n)s)"
                            " + (SELECT COUNT(*) FROM cc_namespaces WHERE namespace_id = %(n)s)", {"n": node}).fetchone()[0] == 1


def _mk(w, admin_post, path, body):
    r = admin_post(path, json=body)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_delete_an_empty_namespace_then_its_empty_catalog(world):
    w = world
    c = remote_client(w.app)
    admin = auth(w.users["admin"].token)
    post = lambda p, json: c.post(p, json=json, headers=admin)  # noqa: E731
    cat = _mk(w, post, "/api/admin/catalog/catalogs", {"name": "Scratch"})
    ns = _mk(w, post, "/api/admin/catalog/namespaces", {"catalog_id": cat, "name": "Tmp"})
    # a catalog with a namespace is not empty
    r = _delete(w, "admin", cat, {"confirm": "Scratch"})
    assert r.status_code == 409 and r.json()["error"] == "not_empty" and r.json()["counts"]["child_namespaces"] == 1
    r = _delete(w, "admin", ns, {"confirm": "Tmp"})
    assert r.status_code == 200 and r.json() == {"ok": True, "deleted": ns, "kind": "namespace", "name": "Tmp"}
    assert not _exists(w, ns) and _exists(w, cat)
    assert _delete(w, "admin", cat, {"confirm": "Scratch"}).status_code == 200
    assert _delete(w, "admin", cat, {"confirm": "Scratch"}).status_code == 404  # already gone


def test_non_empty_namespace_is_refused_with_counts(world):
    w = world
    c = remote_client(w.app)
    admin = auth(w.users["admin"].token)
    c.post("/api/admin/catalog/assets", json={"namespace_id": w.fin_ns, "kind": "agent", "name": "payer"}, headers=admin)
    c.put("/api/admin/catalog/grants", json={"principal": w.users["sup"].name, "scope": w.fin_ns, "privilege": "read"},
          headers=admin)
    r = _delete(w, "admin", w.fin_ns, {"confirm": "Payroll"})
    assert r.status_code == 409 and r.json()["error"] == "not_empty"
    assert r.json()["counts"] == {"runs": 3, "assets": 1, "grants": 1, "child_namespaces": 0, "bindings": 0}


def test_system_nodes_are_refused(world):
    w = world
    for node, name in (("ns_default", "Default"), ("ns_unassigned", "Unassigned"), ("cat_default", "Default"),
                       ("cat_legacy", "Legacy")):
        r = _delete(w, "admin", node, {"confirm": name})
        assert r.status_code == 403 and r.json()["error"] == "system_node", node


def test_confirm_must_match_the_name(world):
    w = world
    c = remote_client(w.app)
    admin = auth(w.users["admin"].token)
    cat = c.post("/api/admin/catalog/catalogs", json={"name": "Typo"}, headers=admin).json()["id"]
    for body in ({}, {"confirm": "typo"}, {"confirm": ""}, {"confirm": 5}):
        r = _delete(w, "admin", cat, body)
        assert r.status_code == 422 and r.json()["error"] == "confirm_mismatch", body
    assert _delete(w, "admin", cat, {"confirm": "Typo"}).status_code == 200


def test_only_a_manager_may_delete_and_bad_ids_are_400(world):
    w = world
    c = remote_client(w.app)
    admin = auth(w.users["admin"].token)
    cat = c.post("/api/admin/catalog/catalogs", json={"name": "Guarded"}, headers=admin).json()["id"]
    for who in ("fin", "sup", "aud"):
        assert _delete(w, who, cat, {"confirm": "Guarded"}).status_code in (403, 404)
    assert _delete(w, "admin", "org_default", {"confirm": "Organization"}).status_code == 400
    assert _delete(w, "admin", "bad id!", {"confirm": "x"}).status_code in (400, 404)
    # still there
    assert _exists(w, cat)


def test_a_budget_goes_with_its_empty_namespace(world):
    w = world
    c = remote_client(w.app)
    admin = auth(w.users["admin"].token)
    cat = c.post("/api/admin/catalog/catalogs", json={"name": "Budgeted"}, headers=admin).json()["id"]
    ns = c.post("/api/admin/catalog/namespaces", json={"catalog_id": cat, "name": "B"}, headers=admin).json()["id"]
    assert c.put(f"/api/admin/catalog/namespaces/{ns}/budget", json={"monthly_usd": 5}, headers=admin).status_code == 200
    assert _delete(w, "admin", ns, {"confirm": "B"}).status_code == 200
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cc_namespace_budgets WHERE namespace_id = %s", (ns,)).fetchone()[0] == 0


def test_node_answer_carries_who_created_it_and_when(world):
    w = world
    from _c3_world import _get
    ns = _get(w, "admin", f"/api/catalog/nodes/{w.fin_ns}").json()
    assert ns["created"]["by"] == "setup" and ns["created"]["at"].startswith("20")
    cat = _get(w, "admin", f"/api/catalog/nodes/{w.fin_cat}").json()
    assert cat["created"]["by"] == "setup"
    assert _get(w, "admin", "/api/catalog/nodes/org_default").json()["created"] is None
