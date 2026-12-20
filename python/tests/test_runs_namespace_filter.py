"""GET /api/runs?namespace=<ns_id>: the root runs behind a schema's count, only narrowing the caller's scope. Scratch
Postgres only (never ccdb)."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres

pytestmark = requires_postgres
pytest.importorskip("fastapi")

from _c3_world import world, _get  # noqa: E402,F401
from _dash import auth, make_user, remote_client  # noqa: E402
from context_compiler import catalog_store as store  # noqa: E402


def _ids(w, who, ns):
    r = _get(w, who, f"/api/runs?namespace={ns}")
    assert r.status_code == 200, r.text
    return {x["run_id"] for x in r.json()["runs"]}


def test_shared_mode_narrows_to_the_schema_and_matches_its_count(world):
    w = world
    assert _ids(w, "admin", w.fin_ns) == set(w.fin)  # the subagent is not a root run; counts match the tree's
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        assert store.namespace_summary(conn, [w.fin_ns], "ws_default")[w.fin_ns]["runs"] == len(w.fin)
    assert _ids(w, "admin", "ns_unassigned") == set(w.legacy)
    assert _ids(w, "fin", w.fin_ns) == set(w.fin)


def test_never_widens_and_does_not_leak(world):
    w = world
    assert _ids(w, "fin", w.sup_ns) == set()  # fin has no grant on Support: empty, not an error
    assert _ids(w, "sup", w.fin_ns) == set()
    assert _ids(w, "admin", "ns_nosuchschema") == set()  # unknown: empty
    assert _get(w, "fin", "/api/runs?namespace=ns_x'%3B--").status_code == 400
    assert _get(w, "fin", f"/api/runs?namespace={w.fin_cat}").status_code == 400  # a catalog id is not a schema
    assert _get(w, "admin", "/api/runs?namespace=ns_a&limit=1000").status_code == 200


def test_local_mode_uses_rust_read_decision_then_the_same_join(world, monkeypatch):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import Role
    w = world
    monkeypatch.setenv("CC_INSTALL_MODE", "local")
    app = server.create_app(w.dsn)
    admin = make_user(app, Role.ADMIN)
    c = remote_client(app)
    r = c.get(f"/api/runs?namespace={w.fin_ns}", headers=auth(admin.token))
    assert r.status_code == 200, r.text
    assert {x["run_id"] for x in r.json()["runs"]} == set(w.fin)
    assert c.get("/api/runs?namespace=ns_nosuchschema", headers=auth(admin.token)).json()["runs"] == []
