"""Catalog writes leave one audit row each, and GET /api/catalog/nodes/{id}/history + `last_change` read them back.
Scratch Postgres only (never ccdb)."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres

pytestmark = requires_postgres
pytest.importorskip("fastapi")

from _c3_world import world, _get  # noqa: E402,F401
from _dash import auth, remote_client  # noqa: E402


def _audit(w, node):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        return conn.execute("SELECT action, resource_id, detail, actor FROM cc_audit_log WHERE resource_id = %s "
                            "AND action LIKE 'catalog_%%' ORDER BY id", (node,)).fetchall()


def test_every_catalog_write_audits_once_and_history_reads_it_back(world):
    w = world
    c = remote_client(w.app)
    h = auth(w.users["admin"].token)
    admin = w.users["admin"].name
    cat = c.post("/api/admin/catalog/catalogs", json={"name": "Hist"}, headers=h).json()["id"]
    tmp = c.post("/api/admin/catalog/namespaces", json={"catalog_id": cat, "name": "Ops team"}, headers=h).json()["id"]
    assert [r[0] for r in _audit(w, cat)] == ["catalog_node_create"]
    create = _audit(w, tmp)[0]
    assert create[:2] == ("catalog_node_create", tmp) and create[2] == f"kind=namespace catalog={cat} name=Ops team"
    assert c.request("DELETE", f"/api/admin/catalog/nodes/{tmp}", json={"confirm": "Ops team"}, headers=h).status_code == 200
    assert _audit(w, tmp)[-1][0] == "catalog_node_delete"

    ns = w.fin_ns  # visible to the admin's workspace (a catalog made now is not bound to it)
    assert c.put(f"/api/admin/catalog/nodes/{ns}/name", json={"name": "Pay"}, headers=h).status_code == 200
    assert c.put(f"/api/admin/catalog/namespaces/{ns}/budget", json={"monthly_usd": 12.5}, headers=h).status_code == 200
    sup = w.users["sup"].name
    assert c.put("/api/admin/catalog/grants", json={"principal": sup, "scope": ns, "privilege": "read"},
                 headers=h).status_code == 200
    assert c.delete(f"/api/admin/catalog/grants?principal={sup}&scope={ns}", headers=h).status_code == 200

    rows = _audit(w, ns)
    actions = [r[0] for r in rows]
    assert actions[:2] == ["catalog_node_rename", "catalog_budget_set"]
    assert actions[-2:] in (["catalog_grant_set", "catalog_grant_revoke"], ["catalog_grant_lower", "catalog_grant_revoke"])
    assert len(rows) == 4 and all(r[3] == admin for r in rows)

    r = c.get(f"/api/catalog/nodes/{ns}/history", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()["history"]
    assert body[0]["action"] == "catalog_grant_revoke" and body[0]["actor"] == admin
    assert body[0]["summary"] == f"Removed access for {sup}"
    assert body[-1]["summary"] == "Renamed to “Pay”"
    assert {"at", "actor", "action", "summary", "detail"} == set(body[0])
    assert any(r["summary"] == "Set the monthly budget to $12.50" for r in body)
    assert any(r["summary"] == f"Gave {sup} read access" for r in body)
    assert len(c.get(f"/api/catalog/nodes/{ns}/history?limit=2", headers=h).json()["history"]) == 2
    assert len(c.get(f"/api/catalog/nodes/{ns}/history?limit=9999", headers=h).json()["history"]) == 4

    node = c.get(f"/api/catalog/nodes/{ns}", headers=h).json()
    assert node["last_change"] == {k: body[0][k] for k in ("actor", "action", "at", "summary")}


def test_runs_assign_row_has_count_and_capped_ids(world):
    w = world
    c = remote_client(w.app)
    h = auth(w.users["admin"].token)
    import psycopg, uuid
    with psycopg.connect(w.dsn) as conn:
        ids = []
        for _ in range(25):
            rid = str(uuid.uuid4())
            conn.execute("INSERT INTO cc_runs (run_id, title, cost_usd) VALUES (%s, 'x', 0)", (rid,))
            ids.append(rid)
        conn.commit()
    assert c.post(f"/api/admin/catalog/namespaces/{w.fin_ns}/runs", json={"run_ids": ids}, headers=h).status_code == 200
    row = [r for r in _audit(w, w.fin_ns) if r[0] == "catalog_runs_assign"][0]
    assert row[2].startswith("count=25 run_ids=") and len(row[2].split("run_ids=")[1].split(",")) == 20
    top = c.get(f"/api/catalog/nodes/{w.fin_ns}/history", headers=h).json()["history"][0]
    assert top["summary"] == "Moved 25 runs here" and top["detail"] == {"count": "25"}


def test_no_rows_means_null_and_empty_and_only_managers_may_read(world):
    w = world
    c = remote_client(w.app)
    h = auth(w.users["admin"].token)
    assert c.get(f"/api/catalog/nodes/{w.sup_ns}/history", headers=h).json() == {"history": []}
    assert c.get(f"/api/catalog/nodes/{w.sup_ns}", headers=h).json()["last_change"] is None
    assert _get(w, "fin", f"/api/catalog/nodes/{w.sup_ns}/history").status_code in (403, 404)
    assert _get(w, "admin", "/api/catalog/nodes/ns_nosuchschema/history").status_code == 404
    assert _get(w, "admin", "/api/catalog/nodes/bad%20id/history").status_code == 400


def test_system_actor_reads_as_the_system(world):
    w = world
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        conn.execute("INSERT INTO cc_audit_log (action, resource_id, detail, actor) VALUES "
                     "('catalog_node_create', %s, 'kind=namespace name=Seeded', 'system')", (w.sup_ns,))
        conn.commit()
    row = _get(w, "admin", f"/api/catalog/nodes/{w.sup_ns}/history").json()["history"][0]
    assert row["actor"] == "the system" and row["summary"] == "Created the namespace “Seeded”"
