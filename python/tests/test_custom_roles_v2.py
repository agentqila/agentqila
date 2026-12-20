"""Role-based views P0/P1 without a database: the Rust catalogue and rules through the wrapper, the additive schema text,
the route registries. (The rows and routes against Postgres are `test_custom_roles_v2_pg.py`.)"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import catalog_store, custom_role_store as store, custom_roles_api, rls  # noqa: E402
from context_compiler.dashboard import access, permissions, scope  # noqa: E402


def test_the_schema_op_lists_the_catalogue_presets_levels_and_profile_options():
    s = store.role_schema()
    ids = {c["id"] for c in s["capabilities"]}
    assert {"cost.view_totals", "runs.view_rows", "roles.manage", "users.manage"} <= ids
    assert s["levels"] == ["org", "department", "workspace", "application", "agent", "namespace"]
    assert s["density"] == ["simple", "full"] and [g["id"] for g in s["groups"]] == ["observe", "evaluate", "govern", "connect", "admin"]
    assert not any("content" in i for i in ids), "stored content is never a capability"


def test_every_preset_expands_to_todays_permissions_through_the_wrapper():
    schema = store.role_schema()
    for role in ("admin", "operator", "viewer", "pusher", "custodian"):
        preset = next(p for p in schema["presets"] if p["id"] == role)
        assert frozenset(preset["actions"]) == permissions.permissions_for(role), role


def test_the_save_check_and_reverse_map_are_carried_to_rust():
    role = {"id": "crole_0123456789abcdef", "name": "Finance reviewer", "description": "", "level": "org",
            "capabilities": ["cost.view_totals", "audit.read"], "legacy_actions": [], "profile": {}}
    out = store.save_check(role, {"kind": "org", "id": "org_default"}, [], {"org_admin": True})
    assert out["allowed"] and out["role"]["actions"] == ["read", "audit", "audit.read"]
    assert store.save_check(role, {"kind": "org", "id": "org_default"}, [], {"capabilities": []})["reason"] == "org_roles_admin_only"
    got = store.reverse_map(["read", "audit"], "org")
    assert (got["capabilities"], got["legacy_actions"]) == (["overview.view"], ["audit"])
    assert set(store.expand(got["capabilities"], got["legacy_actions"])) == {"read", "audit"}
    assert store.lockout_check({"org": []})["reason"] == "last_org_admin"
    assert store.assign_check("crole_0123456789abcdef", "application", "application", "user")["allowed"]


def test_the_v2_schema_is_additive_and_the_new_table_is_classified():
    sql = store.SCHEMA_V2
    assert "ADD COLUMN IF NOT EXISTS capabilities" in sql and "CREATE TABLE IF NOT EXISTS cc_role_versions" in sql
    assert "DELETE FROM" not in sql and "DROP TABLE" not in sql
    assert rls.TENANCY["cc_role_versions"] == "org"

    class Rec:
        def __init__(self):
            self.sql = []

        def execute(self, q, params=()):
            self.sql.append(q)
            return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [], rowcount=0)

    c = Rec()
    store.ensure_schema(c)
    assert c.sql[:2] == [store.SCHEMA, store.SCHEMA_V2]
    try:
        catalog_store.ensure_schema(Rec())
    except Exception:  # noqa: BLE001 - later steps may need a real connection
        pass


def test_every_new_route_declares_a_permission_and_a_scope():
    new = [r for r in custom_roles_api.ROUTES if "role-schema" in r[1] or any(x in r[1] for x in ("history", "revert", "archive", "restore", "impact"))]
    assert len(new) == 6
    for method, path in new:
        assert access.ROUTE_PERMISSIONS[(method, path)] == "users", (method, path)
        assert scope.scope_class((method, path)) == scope.ACCOUNT, (method, path)


def test_the_schema_route_is_404_outside_shared_mode_and_static_in_it(monkeypatch):
    app = FastAPI()
    app.state.install_mode = "local"
    monkeypatch.setattr(custom_roles_api.workspace_mode, "workspace_features", lambda a: a.state.install_mode == "shared")
    custom_roles_api.register_routes(app, lambda: None)
    c = TestClient(app)
    assert c.get("/api/account/role-schema").status_code == 404
    app.state.install_mode = "shared"
    monkeypatch.delenv("CC_ROLE_VIEWS", raising=False)
    assert c.get("/api/account/role-schema").status_code == 404  # shared, flag off: the editor surface is not there
    monkeypatch.setenv("CC_ROLE_VIEWS", "on")
    got = c.get("/api/account/role-schema")
    assert got.status_code == 200 and got.json()["ok"] and got.json()["capabilities"]
