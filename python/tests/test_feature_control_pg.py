"""Admin feature switches through the real app (scratch Postgres, never ccdb): audit first, env locks, kill switches,
the second approver in shared mode (and the audited single-admin opt-in), narrowing per scope, and that a fresh install
changes nothing until a switch is used. Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
pytest.importorskip("fastapi")

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import instance_settings as iset  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, local_client, make_user, remote_client  # noqa: E402


def _prepare(monkeypatch, shared: bool):
    from context_compiler.metrics.postgres import SCHEMA_SQL
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    for n in iset.defs():
        monkeypatch.delenv(n, raising=False)
    monkeypatch.delenv("CC_FEATURES_SOLO_APPROVAL", raising=False)
    monkeypatch.setenv("CC_INSTALL_MODE", "shared" if shared else "local")
    iset.set_snapshot({})
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    return SCHEMA_SQL


def _schema(psycopg, dsn, schema_sql):
    with psycopg.connect(dsn) as conn:
        conn.execute(schema_sql)
        store.ensure_schema(conn)
        store.apply_r2_migration(conn, [("root", "admin", True)])
        conn.commit()


@pytest.fixture(params=["local", "shared"])
def world(request, monkeypatch):
    import psycopg
    shared = request.param == "shared"
    schema_sql = _prepare(monkeypatch, shared)
    with scratch_dsn("cc_test_feat") as dsn:
        _schema(psycopg, dsn, schema_sql)
        app = server.create_app(dsn)
        a, b, v = make_user(app, Role.ADMIN), make_user(app, Role.ADMIN), make_user(app, Role.VIEWER)
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(u.name, r, True) for u, r in ((a, Role.ADMIN), (b, Role.ADMIN), (v, Role.VIEWER))], complete=False)
            conn.commit()
        client = remote_client(app) if shared else local_client(app)
        yield SimpleNamespace(app=app, dsn=dsn, client=client, a=auth(a.token), b=auth(b.token), viewer=auth(v.token), shared=shared,
                              names=(a.name, b.name), psycopg=psycopg)
    iset.set_snapshot({})


def rows(w, sql, args=()):
    with w.psycopg.connect(w.dsn) as c:
        return c.execute(sql, args).fetchall()


def audit(w, action):
    return [json.loads(r[0] or "{}") for r in rows(w, "SELECT detail FROM cc_audit_log WHERE action = %s ORDER BY 1", (action,))]


def switch(w, who, **body):
    return w.client.post("/api/features/switch", json=body, headers=who)


def test_only_an_admin_reaches_the_routes(world):
    w = world
    for method, path, body in (("get", "/api/features/control", None), ("post", "/api/features/plan", {"id": "judges_rules", "desired": "on"}),
                               ("post", "/api/features/switch", {"id": "incident_detector", "desired": "on", "confirm": True}),
                               ("post", "/api/features/kill", {"id": "judges_rules"}), ("get", "/api/features/requests", None)):
        r = getattr(w.client, method)(path, headers=w.viewer, **({"json": body} if body else {}))
        assert r.status_code == 403, (path, r.status_code)
    assert w.client.get("/api/features/control").status_code in (401, 403)
    assert w.client.get("/api/features/control", headers=w.a).status_code == 200


def test_a_fresh_install_changes_nothing_until_a_switch_is_used(world):
    w = world
    c = w.client.get("/api/features/control", headers=w.a).json()
    st = w.client.get("/api/features/state", headers=w.a).json()["states"]
    assert [r["state"] for r in c["rows"]] == st, "the page and the state route answer from the same Rust function"
    assert c["pending_count"] == 0 and c["shared"] is w.shared
    assert rows(w, "SELECT count(*) FROM cc_feature_state")[0][0] == 0
    ids = {r["id"]: r for r in c["rows"]}
    assert ids["audit_viewer"]["control"]["scopes"] == [] and ids["incident_detector"]["control"]["scopes"][0] == "instance"
    assert ids["judges_rules"]["why"] and "off" in ids["judges_rules"]["why"].lower()
    assert c["pillars"][0] == "Compression"


def test_switch_needs_confirmation_then_applies_audit_first(world):
    w = world
    pr = w.client.post("/api/features/plan", json={"id": "incident_detector", "desired": "on"}, headers=w.a)
    assert pr.status_code == 200, pr.text
    p = pr.json()
    assert p["ok"] and p["writes"] == [{"kind": "setting", "feature_id": "incident_detector", "name": "CC_ANOMALY", "value": "on"}]
    r = switch(w, w.a, id="incident_detector", desired="on")
    assert r.status_code == 422 and r.json()["error"] == "confirmation_required"
    assert iset.effective("CC_ANOMALY") == "off"
    r = switch(w, w.a, id="incident_detector", desired="on", confirm=True)
    assert r.status_code == 200 and r.json()["applied"] is True, r.text
    assert iset.effective("CC_ANOMALY") == "on"
    d = audit(w, "feature.set")
    assert d and d[0]["feature"] == "incident_detector" and d[0]["actor"] == w.names[0] and d[0]["approval"] == "not_required"
    state = {s["id"]: s for s in w.client.get("/api/features/state", headers=w.a).json()["states"]}["incident_detector"]
    assert state["enabled"] is True
    again = switch(w, w.a, id="incident_detector", desired="on", confirm=True).json()
    assert again["noop"] is True


def test_audit_failure_refuses_the_change(world, monkeypatch):
    w = world

    def boom(*a, **k):
        raise RuntimeError("audit down")
    monkeypatch.setattr(w.app.state.database(), "log_audit", boom)
    r = switch(w, w.a, id="incident_detector", desired="on", confirm=True)
    assert r.status_code == 503 and "audit" in r.json()["error"]
    assert iset.effective("CC_ANOMALY") == "off", "audit first: nothing changed"
    assert rows(w, "SELECT count(*) FROM cc_feature_state")[0][0] == 0
    r = w.client.post("/api/features/kill", json={"id": "judges_rules"}, headers=w.a)
    assert r.status_code == 503 and iset.effective("CC_JUDGES_KILL") == "off"
    r = switch(w, w.a, id="quality_monitor", desired="off", confirm=True)  # a narrowing too
    assert r.status_code == 503 and rows(w, "SELECT count(*) FROM cc_feature_state")[0][0] == 0


def test_env_locked_row_is_not_switchable(world, monkeypatch):
    w = world
    monkeypatch.setenv("CC_LOCAL_WORKSPACES", "on")
    c = {r["id"]: r for r in w.client.get("/api/features/control", headers=w.a).json()["rows"]}["local_workspaces"]
    assert c["control"]["locked"] is True and c["control"]["locked_by"] == "CC_LOCAL_WORKSPACES"
    r = switch(w, w.a, id="local_workspaces", desired="off", confirm=True)
    assert r.status_code == 409 and r.json()["plan"]["blocks"][0]["code"] == "env_locked"
    assert not audit(w, "feature.set")


def test_cascade_is_previewed_and_applied_together(world):
    w = world
    assert switch(w, w.a, id="local_workspaces", desired="off", confirm=True).status_code == 200
    p = w.client.post("/api/features/plan", json={"id": "workspace_token_enforcement", "desired": "on"}, headers=w.a).json()
    assert [c["id"] for c in p["cascades"] if c["action"] == "enable"] == ["local_workspaces"] and p["needs_approval"] is True
    if w.shared:
        return  # the risky part of this flow is the approval test below
    r = switch(w, w.a, id="workspace_token_enforcement", desired="on", confirm=True)
    assert r.status_code == 200, r.text
    assert iset.effective("CC_LOCAL_WORKSPACES") == "on" and iset.effective("CC_LOCAL_TOKEN_ENFORCEMENT") == "require_token"
    assert [d for d in audit(w, "feature.set") if d["feature"] == "workspace_token_enforcement"][0]["cascades"] == ["local_workspaces"]


def test_kill_switch_needs_no_approval_and_is_audited(world):
    w = world
    r = w.client.post("/api/features/kill", json={"id": "judges_rules"}, headers=w.a)
    assert r.status_code == 200 and r.json()["applied"] is True, r.text
    assert iset.effective("CC_JUDGES_KILL") == "on"
    assert audit(w, "feature.kill")[0]["kill"] is True
    r = w.client.post("/api/features/kill", json={"id": "audit_viewer"}, headers=w.a)
    assert r.status_code == 409 and r.json()["plan"]["blocks"][0]["code"] == "not_switchable"


def test_risky_needs_second_approver_on_a_shared_install(world):
    w = world
    r = switch(w, w.a, id="judges_rules", desired="on", confirm=True)
    if not w.shared:  # a local single-user install: the confirmation dialog is the approval
        assert r.status_code == 200 and iset.effective("CC_JUDGES_RULES") == "on"
        assert audit(w, "feature.set")[0]["approval"] == "confirmation"
        return
    assert r.status_code == 202 and r.json()["pending"] is True, r.text
    rid = r.json()["request"]["request_id"]
    assert iset.effective("CC_JUDGES_RULES") == "off", "nothing changes while it waits"
    assert audit(w, "feature.request")
    dup = switch(w, w.a, id="judges_rules", desired="on", confirm=True)
    assert dup.status_code == 409 and dup.json()["error"] == "already_pending"
    own = w.client.post(f"/api/features/requests/{rid}/approve", headers=w.a)
    assert own.status_code == 403 and own.json()["error"] == "self_approval"
    assert iset.effective("CC_JUDGES_RULES") == "off"
    ok = w.client.post(f"/api/features/requests/{rid}/approve", headers=w.b)
    assert ok.status_code == 200 and ok.json()["applied"] is True, ok.text
    assert iset.effective("CC_JUDGES_RULES") == "on"
    ap = audit(w, "feature.approve")[0]
    assert ap["requested_by"] == w.names[0] and ap["actor"] == w.names[1] and ap["approval"] == "approved"
    assert w.client.post(f"/api/features/requests/{rid}/approve", headers=w.b).status_code == 409
    # turning it OFF never needs approval
    assert switch(w, w.a, id="judges_rules", desired="off", confirm=True).status_code == 200


def test_reject_and_cancel(world):
    w = world
    if not w.shared:
        return
    r1 = switch(w, w.a, id="judges_rules", desired="on", confirm=True).json()["request"]["request_id"]
    assert w.client.post(f"/api/features/requests/{r1}/reject", headers=w.a).status_code == 403  # own request: cancel instead
    rej = w.client.post(f"/api/features/requests/{r1}/reject", json={"note": "not now"}, headers=w.b)
    assert rej.status_code == 200 and rej.json()["request"]["state"] == "rejected"
    r2 = switch(w, w.a, id="judges_rules", desired="on", confirm=True).json()["request"]["request_id"]
    assert w.client.post(f"/api/features/requests/{r2}/cancel", headers=w.b).status_code == 403
    assert w.client.post(f"/api/features/requests/{r2}/cancel", headers=w.a).json()["request"]["state"] == "cancelled"
    assert iset.effective("CC_JUDGES_RULES") == "off"
    assert sorted(x["state"] for x in w.client.get("/api/features/requests", headers=w.a).json()["requests"]) == ["cancelled", "rejected"]


def test_scopes_only_narrow(world):
    w = world
    if not w.shared:
        r = switch(w, w.a, id="quality_monitor", desired="off", scope="org", confirm=True)
        assert r.status_code == 409  # one scope on a local install
        return
    r = switch(w, w.a, id="quality_monitor", desired="off", scope="org", confirm=True)
    assert r.status_code == 200, r.text
    assert rows(w, "SELECT scope_kind, state FROM cc_feature_state WHERE feature_id = 'quality_monitor' AND state = 'active'") == [("org", "active")]
    s = {x["id"]: x for x in w.client.get("/api/features/control?org_id=org_default", headers=w.a).json()["rows"]}["quality_monitor"]
    assert s["state"]["reason"] == "disabled_by_scope" and s["control"]["narrowed_by"] == "org"
    r = switch(w, w.a, id="quality_monitor", desired="on", scope="workspace", workspace_id="ws_default", confirm=True)
    assert r.status_code == 409 and r.json()["plan"]["blocks"][0]["code"] == "override_not_allowed"  # the organization has not allowed overriding
    assert w.client.post("/api/features/override", json={"id": "quality_monitor", "override_at": "workspace", "confirm": True}, headers=w.a).status_code == 200
    r = switch(w, w.a, id="quality_monitor", desired="on", scope="workspace", workspace_id="ws_default", confirm=True)
    assert r.status_code == 409 and r.json()["plan"]["blocks"][0]["code"] == "not_narrowing"
    assert switch(w, w.a, id="quality_monitor", desired="on", scope="org", confirm=True).status_code == 200
    assert rows(w, "SELECT state FROM cc_feature_state WHERE feature_id = 'quality_monitor' AND scope_kind = 'org' AND state IN ('active','lifted')") == [("lifted",)]
    # an instance narrowing also reaches /api/features/state for every caller
    assert switch(w, w.a, id="quality_monitor", desired="off", confirm=True).status_code == 200
    st = {x["id"]: x for x in w.client.get("/api/features/state", headers=w.viewer).json()["states"]}["quality_monitor"]
    assert st["enabled"] is False and st["reason"] == "disabled_by_install"


def override(w, who, **body):
    return w.client.post("/api/features/override", json=body, headers=who)


def feature_row(w, fid, query=""):
    return {x["id"]: x for x in w.client.get("/api/features/control" + query, headers=w.a).json()["rows"]}[fid]


def test_the_organization_delegates_overriding_and_stale_overrides_are_kept_until_cleared(world):
    w = world
    if not w.shared:
        assert override(w, w.a, id="quality_monitor", override_at="department", confirm=True).status_code == 409  # nothing below the install
        return
    # default: a workspace may not override; install-locked features never can
    r = switch(w, w.a, id="quality_monitor", desired="off", scope="workspace", workspace_id="ws_default", confirm=True)
    assert r.status_code == 409 and r.json()["plan"]["blocks"][0]["code"] == "override_not_allowed"
    assert override(w, w.a, id="modern_ui", override_at="department", confirm=True).status_code == 409
    assert override(w, w.a, id="quality_monitor", override_at="workspace").status_code == 422  # needs confirmation
    assert override(w, w.a, id="quality_monitor", override_at="everyone", confirm=True).status_code == 409
    r = override(w, w.a, id="quality_monitor", override_at="workspace", confirm=True)
    assert r.status_code == 200 and r.json()["applied"], r.text
    assert audit(w, "feature.override")[0]["writes"] == [{"kind": "override", "feature_id": "quality_monitor", "override_at": "workspace"}]
    assert override(w, w.a, id="quality_monitor", override_at="workspace", confirm=True).json()["noop"] is True
    c = feature_row(w, "quality_monitor")
    assert c["override_at"] == "workspace" and c["set_at"] == "organization" and c["suggested_override"] == "workspace"
    # a workspace override now narrows the feature for that workspace
    assert switch(w, w.a, id="quality_monitor", desired="off", scope="workspace", workspace_id="ws_default", confirm=True).status_code == 200
    st = feature_row(w, "quality_monitor", "?workspace_id=ws_default")
    assert st["state"]["enabled"] is False and st["control"]["narrowed_by"] == "workspace" and len(st["overrides"]["active"]) == 1
    # narrowing the delegation keeps the row, ignores it, reports it; only an explicit clear removes it
    assert override(w, w.a, id="quality_monitor", override_at="none", confirm=True).status_code == 200
    st = feature_row(w, "quality_monitor", "?workspace_id=ws_default")
    assert st["state"]["enabled"] is True and len(st["overrides"]["stale"]) == 1
    assert w.client.get("/api/features/control", headers=w.a).json()["stale_total"] == 1
    assert override(w, w.a, id="quality_monitor", override_at="workspace", confirm=True).status_code == 200  # widening restores it
    assert feature_row(w, "quality_monitor", "?workspace_id=ws_default")["state"]["enabled"] is False
    assert override(w, w.a, id="quality_monitor", override_at="none", confirm=True).status_code == 200
    assert w.client.post("/api/features/overrides/clear", json={"id": "quality_monitor"}, headers=w.a).status_code == 422
    r = w.client.post("/api/features/overrides/clear", json={"id": "quality_monitor", "confirm": True}, headers=w.a)
    assert r.status_code == 200 and r.json()["cleared"] == 1
    assert audit(w, "feature.override_clear")
    assert rows(w, "SELECT state FROM cc_feature_state WHERE feature_id = 'quality_monitor' AND scope_kind = 'workspace' AND state = 'active'") == []
    # a risky feature's delegation needs a second approver
    r = override(w, w.a, id="judges_rules", override_at="department", confirm=True)
    assert r.status_code == 202 and r.json()["pending"], r.text
    rid = r.json()["request"]["request_id"]
    assert w.client.post(f"/api/features/requests/{rid}/approve", headers=w.a).status_code == 403  # not the requester
    assert w.client.post(f"/api/features/requests/{rid}/approve", headers=w.b).status_code == 200
    assert feature_row(w, "judges_rules")["override_at"] == "department"
    assert override(w, w.viewer, id="quality_monitor", override_at="none", confirm=True).status_code in (401, 403)


def test_the_single_admin_escape_hatch_is_opt_in_and_loudly_audited(monkeypatch):
    import psycopg
    schema_sql = _prepare(monkeypatch, True)
    with scratch_dsn("cc_test_feat") as dsn:
        _schema(psycopg, dsn, schema_sql)
        app = server.create_app(dsn)
        a = make_user(app, Role.ADMIN)
        admins = [u for u in app.state.users.list_users() if u["role"] == "admin" and u["active"]]
        client = remote_client(app)
        h = auth(a.token)
        rid = client.post("/api/features/switch", json={"id": "judges_rules", "desired": "on", "confirm": True}, headers=h).json()["request"]["request_id"]
        refused = client.post(f"/api/features/requests/{rid}/approve", headers=h)
        assert refused.status_code == 403 and refused.json()["error"] == "self_approval", "off by default"
        monkeypatch.setenv("CC_FEATURES_SOLO_APPROVAL", "1")
        again = client.post(f"/api/features/requests/{rid}/approve", headers=h)
        if len(admins) == 1:
            assert again.status_code == 200 and again.json()["marker"].startswith("SELF-APPROVED")
            with psycopg.connect(dsn) as c:
                d = json.loads(c.execute("SELECT detail FROM cc_audit_log WHERE action = 'feature.approve'").fetchone()[0])
            assert d["approval"] == "solo_override" and d["marker"].startswith("SELF-APPROVED")
        else:
            assert again.status_code == 403, "more than one administrator: the escape hatch does not apply"
        iset.set_snapshot({})
