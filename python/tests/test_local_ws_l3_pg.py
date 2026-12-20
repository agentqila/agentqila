"""Local mode L3 (plan 2026-11-19-local-mode-l3): applications, projects and tools work in any number of workspaces of a
local install with CC_LOCAL_WORKSPACES on; flag off keeps the old refusals; hosted-only data stays refused with a
specific reason. Scratch Postgres only (never ccdb)."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
pytest.importorskip("fastapi")

import _local_ws_world as lw  # noqa: E402


@pytest.fixture(autouse=True)
def _never_the_live_database(monkeypatch):
    for name in ("CC_METRICS_DSN", "CC_PROXY_DSN", "CC_METRICS_DSN_FILE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def dsn():
    with scratch_dsn("cc_lw3") as d:
        yield d


def _new_ws(w, name):
    r = w.client.post("/api/account/workspaces", headers=w.h(w.admin), json={"name": name})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_applications_and_projects_work_in_every_workspace(monkeypatch, dsn):
    w = lw.make_world(monkeypatch, dsn)
    second = _new_ws(w, "Second")
    h = w.h(w.admin)
    for ws in ("ws_default", second):
        body = {"name": "Support", "environment": "production", "client_profile": "codex"}
        r = w.client.post(f"/api/w/{ws}/applications", headers=h, json=body)
        assert r.status_code == 201, (ws, r.text)
        r = w.client.get(f"/api/w/{ws}/applications", headers=h)
        assert r.status_code == 200 and len(r.json()["applications"]) == 1, (ws, r.text)
        r = w.client.post(f"/api/w/{ws}/projects", headers=h, json={"name": "Team"})
        assert r.status_code == 201, (ws, r.text)
        r = w.client.get(f"/api/w/{ws}/projects", headers=h)
        assert r.status_code == 200 and {p["name"] for p in r.json()["projects"]} >= {"Team"}, (ws, r.text)


def test_a_workspace_member_without_admin_cannot_register(monkeypatch, dsn):
    w = lw.make_world(monkeypatch, dsn)
    viewer = lw.account(w.app, dsn, "viewer", member="viewer")
    r = w.client.post("/api/w/ws_default/applications", headers=w.h(viewer),
                      json={"name": "X", "environment": "production", "client_profile": "codex"})
    assert r.status_code == 403, r.text


def test_flag_off_keeps_the_refusals(monkeypatch, dsn):
    w = lw.make_world(monkeypatch, dsn, flag="off")
    h = w.h(w.admin)
    r = w.client.get("/api/w/ws_default/applications", headers=h)
    assert (r.status_code, r.json()["error"]) == (404, "applications_need_shared_mode")
    r = w.client.get("/api/w/ws_default/projects", headers=h)
    assert (r.status_code, r.json()["error"]) == (404, "projects_need_shared_mode")


def test_hosted_only_data_keeps_a_specific_reason(monkeypatch, dsn):
    w = lw.make_world(monkeypatch, dsn)
    h = w.h(w.admin)
    r = w.client.get("/api/account/workspaces/ws_default/quotas", headers=h)
    assert r.status_code == 404 and r.json()["error"] == "quotas_shared_only"
    assert r.json().get("code") == "needs_hosted_control_plane", r.text
    r = w.client.get("/api/w/ws_default/agents", headers=h)
    assert r.status_code == 404 and r.json().get("code") == "needs_hosted_control_plane", r.text


def test_tools_list_in_a_second_workspace(monkeypatch, dsn):
    w = lw.make_world(monkeypatch, dsn)
    second = _new_ws(w, "Second")
    for ws in ("ws_default", second):
        r = w.client.get(f"/api/w/{ws}/tools", headers=w.h(w.admin))
        assert r.status_code == 200 and "tools" in r.json(), (ws, r.text)
