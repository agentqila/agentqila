"""Local mode L4: the client-profile mapping routes, the enforcement setting and the proxy snapshot over a scratch
Postgres (never ccdb): a workspace admin maps a profile, a non-admin cannot, a bad profile or workspace is refused by
Rust, the change is audited, the snapshot decides from the stored rows, flag off refuses the routes."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
pytest.importorskip("fastapi")

import _local_ws_world as lw  # noqa: E402
from context_compiler import local_attribution as la  # noqa: E402


@pytest.fixture(autouse=True)
def _never_the_live_database(monkeypatch):
    for name in ("CC_METRICS_DSN", "CC_PROXY_DSN", "CC_METRICS_DSN_FILE", la.ENFORCEMENT_SETTING):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def dsn():
    with scratch_dsn("cc_lw4") as d:
        yield d


def _new_ws(w, name):
    r = w.client.post("/api/account/workspaces", headers=w.h(w.admin), json={"name": name})
    assert r.status_code == 200, r.text
    return r.json()["id"]


class _Pool:
    def __init__(self, dsn):
        self.dsn = dsn

    def connection(self, timeout=None):
        import psycopg
        return psycopg.connect(self.dsn)


def test_admin_maps_a_profile_and_the_snapshot_decides_from_it(monkeypatch, dsn):
    w = lw.make_world(monkeypatch, dsn)
    second = _new_ws(w, "Second")
    h = w.h(w.admin)
    r = w.client.get(f"/api/w/{second}/attribution", headers=h)
    assert r.status_code == 200, r.text
    state = r.json()
    assert state["enforcement"] == "attribute_only" and state["mappings"] == []
    assert "codex" in state["client_profiles"] and {x["id"] for x in state["workspaces"]} >= {"ws_default", second}
    r = w.client.put(f"/api/w/{second}/attribution/profiles/codex", headers=h, json={})
    assert r.status_code == 200, r.text
    assert w.client.get(f"/api/w/{second}/attribution", headers=h).json()["mappings"][0]["workspace_id"] == second
    audit = lw.sql(dsn, "SELECT action, resource_id FROM cc_audit_log WHERE action = 'client_profile_workspace_set'")
    assert audit and audit[0][1] == second
    attr = la.LocalAttribution(_Pool(dsn))
    d = attr.decide("codex")
    assert (d["workspace"], d["via"]) == (second, "profile")
    assert attr.decide("claude_code")["workspace"] == "ws_default"
    r = w.client.delete(f"/api/w/{second}/attribution/profiles/codex", headers=h)
    assert r.status_code == 200, r.text
    assert w.client.delete(f"/api/w/{second}/attribution/profiles/codex", headers=h).status_code == 404
    assert la.LocalAttribution(_Pool(dsn)).decide("codex")["workspace"] == "ws_default"


def test_rust_refuses_an_unknown_profile(monkeypatch, dsn):
    w = lw.make_world(monkeypatch, dsn)
    r = w.client.put("/api/w/ws_default/attribution/profiles/not-a-profile", headers=w.h(w.admin), json={})
    assert r.status_code == 400 and "unknown_client" in r.text, r.text


def test_a_member_who_is_not_a_workspace_admin_cannot_map(monkeypatch, dsn):
    w = lw.make_world(monkeypatch, dsn)
    viewer = lw.account(w.app, dsn, "viewer", member="viewer")
    h = w.h(viewer)
    assert w.client.get("/api/w/ws_default/attribution", headers=h).status_code == 200
    assert w.client.put("/api/w/ws_default/attribution/profiles/codex", headers=h, json={}).status_code == 403
    assert w.client.delete("/api/w/ws_default/attribution/profiles/codex", headers=h).status_code == 403


def test_the_stored_enforcement_setting_reaches_the_snapshot(monkeypatch, dsn):
    w = lw.make_world(monkeypatch, dsn)
    h = w.h(w.admin)
    r = w.client.put(f"/api/settings/instance/{la.ENFORCEMENT_SETTING}", headers=h, json={"value": "require_token"})
    assert r.status_code == 200, r.text
    assert w.client.get("/api/w/ws_default/attribution", headers=h).json()["enforcement"] == "require_token"
    d = la.start("local", _Pool(dsn)).decide("codex")  # the proxy's start creates the mapping table
    assert (d["allowed"], d["status"], d["reason"]) == (False, 401, "credential_required")
    assert w.client.put(f"/api/settings/instance/{la.ENFORCEMENT_SETTING}", headers=h,
                        json={"value": "strict"}).status_code == 422


def test_flag_off_refuses_the_routes_and_builds_no_proxy_attribution(monkeypatch, dsn):
    w = lw.make_world(monkeypatch, dsn, flag="off")
    r = w.client.get("/api/w/ws_default/attribution", headers=w.h(w.admin))
    assert r.status_code == 404, r.text
    monkeypatch.setenv("CC_LOCAL_WORKSPACES", "off")
    assert la.start("local", _Pool(dsn)) is None
    monkeypatch.delenv("CC_LOCAL_WORKSPACES")
    assert la.start("local", _Pool(dsn)) is not None
