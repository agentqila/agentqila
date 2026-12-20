"""The privacy-mode API: narrow-only, the manage privilege, the audit row for a weakening, and the run label
(live Postgres via CC_TEST_POSTGRES_DSN)."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from context_compiler import privacy_mode as pm  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402
from _scratch_pg import requires_postgres, scratch_dsn  # noqa: E402

KEY = "ab" * 32
URL = "/api/privacy-mode"


@pytest.fixture
def world(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    monkeypatch.setenv("CC_ENCRYPTION_KEY", KEY)
    monkeypatch.delenv("CC_PRIVACY_MODE", raising=False)
    pm.set_resolver(None)
    with scratch_dsn("cc_priv") as dsn:
        PostgresSink(dsn, pool_size=1).close()  # applies schema.sql
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        yield app, dsn, psycopg
    pm.set_resolver(None)


def _audit(psycopg, dsn):
    with psycopg.connect(dsn) as c:
        return c.execute("SELECT action, resource_id, detail, actor FROM cc_audit_log "
                         "WHERE action LIKE 'privacy_mode%' ORDER BY id").fetchall()


@requires_postgres
def test_get_shows_floor_workspaces_and_key_state(world):
    app, dsn, _ = world
    admin = make_user(app, Role.ADMIN)
    v = remote_client(app).get(URL, headers=auth(admin.token)).json()
    assert v["floor"] == "standard" and v["key_set"] is True and v["modes"] == ["standard", "encrypted", "sealed"]
    assert KEY not in str(v)
    assert v["workspaces"]["ws_default"]["effective"] == "standard"


@requires_postgres
def test_below_floor_refused_with_a_reason_and_weakening_is_audit_logged(world):
    app, dsn, psycopg = world
    admin = make_user(app, Role.ADMIN)
    c = remote_client(app)
    assert c.put(URL, json={"scope": "org", "mode": "encrypted"}, headers=auth(admin.token)).status_code == 200
    r = c.put(URL, json={"scope": "ws_default", "mode": "standard"}, headers=auth(admin.token))
    assert r.status_code == 403 and r.json()["error"] == "below_floor" and "floor" in r.json()["reason"]
    assert c.put(URL, json={"scope": "ws_default", "mode": "sealed"}, headers=auth(admin.token)).json()["change"] == "tighten"
    r = c.put(URL, json={"scope": "ws_default", "mode": "encrypted"}, headers=auth(admin.token))
    assert r.status_code == 200 and r.json()["change"] == "weaken" and r.json()["applies_to"] == "new content only"
    v = c.get(URL, headers=auth(admin.token)).json()
    assert v["floor"] == "encrypted" and v["workspaces"]["ws_default"]["effective"] == "encrypted"
    rows = _audit(psycopg, dsn)
    actions = [a for a, *_ in rows]
    assert "privacy_mode_weaken" in actions and "privacy_mode_refused" in actions
    weaken = next(r for r in rows if r[0] == "privacy_mode_weaken")
    assert weaken[1] == "ws_default" and "from=sealed" in weaken[2] and "to=encrypted" in weaken[2]
    assert weaken[3] == admin.name and KEY not in str(rows)


@requires_postgres
def test_lowering_the_floor_is_a_weakening_and_logged(world):
    app, dsn, psycopg = world
    admin = make_user(app, Role.ADMIN)
    c = remote_client(app)
    c.put(URL, json={"scope": "org", "mode": "sealed"}, headers=auth(admin.token))
    r = c.put(URL, json={"scope": "org", "mode": "standard"}, headers=auth(admin.token))
    assert r.json()["change"] == "weaken"
    assert any(a == "privacy_mode_weaken" and rid == "org" for a, rid, *_ in _audit(psycopg, dsn))


@requires_postgres
def test_manage_privilege_is_required(world):
    app, dsn, _ = world
    viewer, op = make_user(app, Role.VIEWER), make_user(app, Role.OPERATOR)
    c = remote_client(app)
    for u in (viewer, op):
        assert c.put(URL, json={"scope": "org", "mode": "sealed"}, headers=auth(u.token)).status_code == 403
        assert c.get(URL, headers=auth(u.token)).status_code == 200  # reading the mode is for anyone who reads


@requires_postgres
def test_encrypted_needs_the_key_and_bad_input_is_refused(world, monkeypatch):
    app, dsn, _ = world
    admin = make_user(app, Role.ADMIN)
    c = remote_client(app)
    h = auth(admin.token)
    assert c.put(URL, json={"scope": "org", "mode": "loose"}, headers=h).status_code == 400
    assert c.put(URL, json={"scope": "", "mode": "sealed"}, headers=h).status_code == 400
    monkeypatch.delenv("CC_ENCRYPTION_KEY")
    r = c.put(URL, json={"scope": "org", "mode": "encrypted"}, headers=h)
    assert r.status_code == 409 and r.json()["error"] == "key_missing"
    assert c.put(URL, json={"scope": "org", "mode": "sealed"}, headers=h).status_code == 200  # Sealed needs no key


@requires_postgres
def test_every_run_has_a_mode_and_the_stricter_one_wins(world):
    import uuid
    from context_compiler.metrics.postgres import PostgresSink
    app, dsn, psycopg = world
    rid = str(uuid.uuid4())
    sink = PostgresSink(dsn)
    try:
        for mode in ("encrypted", "standard", "sealed", "encrypted"):
            sink.emit_run({"run_id": rid, "requests": 1, "privacy_mode": mode})
        sink.emit_run({"run_id": str(uuid.uuid4()), "requests": 1})  # a delta without the field
        assert sink.flush(10.0)
    finally:
        sink.close()
    with psycopg.connect(dsn) as c:
        rows = dict(c.execute("SELECT run_id::text, privacy_mode FROM cc_runs").fetchall())
        assert all(m in pm.MODES for m in rows.values()) and len(rows) == 2
        assert rows[rid] == "sealed"
        assert c.execute("SELECT COUNT(*) FROM cc_runs WHERE privacy_mode IS NULL").fetchone()[0] == 0
    PostgresSink(dsn, pool_size=1).close()  # the schema applies a second time without change


@requires_postgres
def test_run_api_returns_the_mode(world):
    import uuid
    from context_compiler.metrics.postgres import PostgresSink
    app, dsn, psycopg = world
    admin = make_user(app, Role.ADMIN)
    rid = str(uuid.uuid4())
    sink = PostgresSink(dsn)
    try:
        sink.emit_run({"run_id": rid, "requests": 1, "privacy_mode": "sealed", "title": "[SEALED chars=5 h=000000000000]"})
        assert sink.flush(10.0)
    finally:
        sink.close()
    c = remote_client(app)
    runs = c.get("/api/runs", headers=auth(admin.token)).json()
    runs = runs["runs"] if isinstance(runs, dict) and "runs" in runs else runs
    assert runs and all(r["privacy_mode"] in pm.MODES for r in runs)
    assert next(r for r in runs if r["run_id"] == rid)["privacy_mode"] == "sealed"
    one = c.get(f"/api/runs/{rid}", headers=auth(admin.token))
    assert one.status_code == 200 and "sealed" in one.text
