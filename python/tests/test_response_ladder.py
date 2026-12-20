"""Response ladder by agent criticality: the Rust rules through the binding, the store (versioned, additive), and the
routes GET/PUT /api/anomaly/ladder and PUT /api/anomaly/ladder/org (who may write, audit first, version conflict,
tighten-only). The store and route tests run on a scratch Postgres (CC_TEST_POSTGRES_DSN)."""
from __future__ import annotations

import contextlib
import json
import pathlib

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import response_ladder as rl

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler.dashboard import access, scope, server  # noqa: E402
from context_compiler.dashboard.auth import create_token  # noqa: E402

URL, ORG_URL = "/api/anomaly/ladder", "/api/anomaly/ladder/org"
HIGH_PAUSE = {"tiers": {"high": {"pause": {"mode": "automatic", "after_min": 15}}}}
SCHEMA_SQL = pathlib.Path(rl.__file__).parent.joinpath("metrics", "schema.sql").read_text(encoding="utf8")


def _ddl() -> str:
    start = SCHEMA_SQL.index("CREATE TABLE IF NOT EXISTS cc_response_ladder")
    return SCHEMA_SQL[start:SCHEMA_SQL.index(");", start) + 2]


def test_ensure_schema_ddl_matches_schema_sql():
    squash = lambda t: " ".join(t.replace(";", "").split())
    assert squash(_ddl()) == squash(rl.SCHEMA_SQL)


def test_schema_comes_from_rust_and_defaults_fill_every_cell():
    s = rl.schema()
    assert [t["id"] for t in s["tiers"]] == ["low", "medium", "high", "critical"]
    assert [x["id"] for x in s["steps"]] == ["warn", "pause", "stop"]
    assert s["after_min"] == {"min": 0, "max": 1440, "unit": "minutes"}
    assert "ask_owner" not in s["steps"][0]["modes"] and "ask_owner" in s["steps"][1]["modes"]
    for t in s["tiers"]:
        for st in s["steps"]:
            c = s["defaults"][t["id"]][st["id"]]
            assert c["mode"] in [m["id"] for m in s["modes"]] and isinstance(c["after_min"], int)


def test_validate_refusals_carry_field_and_code():
    with pytest.raises(rl.LadderError) as e:
        rl.validate("org", {"tiers": {"low": {"pause": {"mode": "automatic", "after_min": 99999}}}}, {})
    assert e.value.status == 422 and e.value.errors[0] == {"field": "low.pause.after_min", "code": "out_of_range"}
    with pytest.raises(rl.LadderError) as e:
        rl.validate("workspace", {"tiers": {"high": {"pause": {"mode": "automatic", "after_min": 20}}}}, HIGH_PAUSE)
    assert e.value.errors[0]["code"] == "looser_than_organization"
    with pytest.raises(rl.LadderError) as e:
        rl.validate("org", ["x"], {})
    assert e.value.status == 400
    assert rl.validate("org", HIGH_PAUSE, {}) == HIGH_PAUSE


def test_routes_are_declared_with_permission_and_scope():
    for method, path, perm in (("GET", URL, "read"), ("PUT", URL, "config"), ("PUT", ORG_URL, "config")):
        assert access.ROUTE_PERMISSIONS[(method, path)] == perm
        assert scope.ROUTE_SCOPES[(method, path)] == scope.WORKSPACE


class _Pool:
    def __init__(self, dsn):
        self.dsn = dsn

    @contextlib.contextmanager
    def connection(self):
        import psycopg
        with psycopg.connect(self.dsn) as c:
            yield c


class _DB:
    read_only = False

    def __init__(self, dsn):
        self._pool, self.audits, self.audit_ok = _Pool(dsn), [], True

    def log_audit(self, **kw):
        if not self.audit_ok:
            raise RuntimeError("audit down")
        self.audits.append((kw["action"], kw["resource_id"], kw.get("detail", "")))


@pytest.fixture
def env(monkeypatch):
    import psycopg
    with scratch_dsn("cc_ladder") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(_ddl())
        db = _DB(dsn)
        monkeypatch.setattr(server, "_get_db", lambda d: db)
        app = server.create_app("")
        yield app, db, dsn


def _client(app, role="admin"):
    c = TestClient(app, raise_server_exceptions=False)
    if role == "admin":
        c.headers["Authorization"] = "Bearer " + create_token("test", role)
    else:
        from _dash import make_user
        c.headers["Authorization"] = "Bearer " + make_user(app, role).token
    return c


@requires_postgres
def test_get_returns_defaults_with_source_and_nothing_blank(env):
    app, db, _ = env
    j = _client(app).get(URL).json()
    assert j["workspace"]["version"] == 0 and j["org"]["version"] == 0
    for t in ("low", "medium", "high", "critical"):
        for s in ("warn", "pause", "stop"):
            c = j["effective"][t][s]
            assert c["source"] == "default" and c["mode"] and isinstance(c["after_min"], int)
    assert j["can_edit_workspace"] is True and j["can_edit_org"] is True


@requires_postgres
def test_org_then_workspace_save_audits_versions_and_sources(env):
    app, db, dsn = env
    c = _client(app)
    r = c.put(ORG_URL, json={"expected_version": 0, "config": HIGH_PAUSE})
    assert r.status_code == 200, r.text
    assert r.json()["org"]["version"] == 1 and r.json()["effective"]["high"]["pause"]["source"] == "org"
    assert db.audits and db.audits[0][0] == "response_ladder_change" and "high.pause" in db.audits[0][2]
    ws = {"tiers": {"high": {"pause": {"mode": "automatic", "after_min": 5}}}}
    r = c.put(URL, json={"expected_version": 0, "config": ws})
    assert r.status_code == 200, r.text
    e = r.json()["effective"]["high"]["pause"]
    assert (e["after_min"], e["source"]) == (5, "workspace")
    # looser than the org: refused with the field, nothing stored
    bad = c.put(URL, json={"expected_version": 1, "config": {"tiers": {"high": {"pause": {"mode": "automatic", "after_min": 20}}}}})
    assert bad.status_code == 422 and bad.json()["errors"][0]["code"] == "looser_than_organization"
    # reset to inherit
    r = c.put(URL, json={"expected_version": 1, "config": {}})
    assert r.status_code == 200 and r.json()["effective"]["high"]["pause"]["source"] == "org"
    assert r.json()["workspace"]["version"] == 2


@requires_postgres
def test_stale_version_is_a_409_with_the_current_view(env):
    app, db, _ = env
    c = _client(app)
    assert c.put(URL, json={"expected_version": 0, "config": {}}).status_code == 200
    r = c.put(URL, json={"expected_version": 0, "config": {}})
    assert r.status_code == 409 and r.json()["error"] == "version_conflict" and r.json()["current"]["workspace"]["version"] == 1
    assert c.put(URL, json={"config": {}}).status_code == 400  # a version is required
    assert c.put(URL, json={"expected_version": "1", "config": {}}).status_code == 400


@requires_postgres
def test_org_change_cannot_leave_a_workspace_looser(env):
    app, db, _ = env
    c = _client(app)
    assert c.put(URL, json={"expected_version": 0, "config": {"tiers": {"high": {"pause": {"mode": "ask_owner", "after_min": 20}}}}}).status_code == 200
    r = c.put(ORG_URL, json={"expected_version": 0, "config": HIGH_PAUSE})  # org automatic 15 is stricter than the workspace's
    assert r.status_code == 409 and r.json()["error"] == "workspace_override_looser"
    assert r.json()["errors"][0]["code"] == "looser_than_organization"


@requires_postgres
def test_viewer_reads_but_cannot_write_and_audit_failure_changes_nothing(env):
    app, db, dsn = env
    v = _client(app, "viewer")
    g = v.get(URL).json()
    assert g["can_edit_workspace"] is False and g["can_edit_org"] is False and "workspace admin" in g["edit_note"]
    assert v.put(URL, json={"expected_version": 0, "config": {}}).status_code == 403
    assert v.put(ORG_URL, json={"expected_version": 0, "config": {}}).status_code == 403
    db.audit_ok = False
    a = _client(app)
    assert a.put(URL, json={"expected_version": 0, "config": {}}).status_code == 503
    db.audit_ok = True
    assert a.get(URL).json()["workspace"]["version"] == 0  # nothing was applied


@requires_postgres
def test_non_org_admin_cannot_write_the_org_level(env):
    app, db, _ = env
    op = _client(app, "operator")
    g = op.get(URL).json()
    if g["can_edit_workspace"] and not g["can_edit_org"]:
        r = op.put(ORG_URL, json={"expected_version": 0, "config": HIGH_PAUSE})
        assert r.status_code == 403 and r.json()["error"] == "org_admin_required"
