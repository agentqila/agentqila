"""GET /api/catalog/nodes/{id}/people: everyone who can reach a node, with the level and the source Rust's `effective`
answers. Scratch Postgres only (never ccdb)."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres

pytestmark = requires_postgres
pytest.importorskip("fastapi")

from _c3_world import world, _get  # noqa: E402,F401
from _dash import auth, make_user, remote_client  # noqa: E402
from context_compiler import catalog_api  # noqa: E402


def _people(w, who, node):
    r = _get(w, who, f"/api/catalog/nodes/{node}/people")
    assert r.status_code == 200, r.text
    return r.json()


def _by(body):
    return {p["principal"]: p for p in body["people"]}


def test_shared_mode_lists_every_principal_with_rusts_level_and_source(world):
    w = world
    body = _people(w, "admin", w.fin_ns)
    rows = _by(body)
    assert body["truncated"] is False
    admin, fin, aud = rows[w.users["admin"].name], rows[w.users["fin"].name], rows[w.users["aud"].name]
    assert (admin["level"], admin["source"], admin["kind"], admin["role"], admin["active"]) == (
        "manage", "Org role admin", "person", "admin", True)
    assert (fin["level"], fin["source"]) == ("content", "Inherited from Finance")  # content grant on the catalog
    assert aud["level"] == "browse" and aud["source"].startswith("Inherited from ")
    assert w.users["sup"].name not in rows  # read on Support only: it cannot reach Finance's schema
    assert set(admin) >= {"principal", "kind", "name", "role", "level", "source", "active"}


def test_only_someone_who_manages_the_node_may_ask(world):
    w = world
    assert _get(w, "fin", f"/api/catalog/nodes/{w.fin_ns}/people").status_code in (403, 404)
    assert _get(w, "admin", "/api/catalog/nodes/ns_nosuchschema/people").status_code == 404
    assert _get(w, "admin", "/api/catalog/nodes/bad%20id/people").status_code == 400


def test_the_list_is_capped_and_says_so(world, monkeypatch):
    monkeypatch.setattr(catalog_api, "MAX_PEOPLE", 2)
    body = _people(world, "admin", world.fin_ns)
    assert len(body["people"]) == 2 and body["truncated"] is True


def test_local_mode_lists_every_dashboard_account_by_role_and_inactive_ones(world, monkeypatch):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import Role
    w = world
    monkeypatch.setenv("CC_INSTALL_MODE", "local")
    app = server.create_app(w.dsn)
    admin = make_user(app, Role.ADMIN)
    op = make_user(app, Role.OPERATOR)
    viewer = make_user(app, Role.VIEWER)
    gone = make_user(app, Role.VIEWER)
    app.state.users.set_active(gone.name, False)
    r = remote_client(app).get(f"/api/catalog/nodes/{w.fin_ns}/people", headers=auth(admin.token))
    assert r.status_code == 200, r.text
    rows = _by(r.json())
    assert (rows[admin.name]["level"], rows[admin.name]["source"]) == ("manage", "Org role admin")
    assert (rows[op.name]["level"], rows[op.name]["source"]) == ("content", "Org role operator")
    assert (rows[viewer.name]["level"], rows[viewer.name]["source"]) == ("read", "Org role viewer")
    assert rows[gone.name]["active"] is False and rows[gone.name]["level"] == "none"
