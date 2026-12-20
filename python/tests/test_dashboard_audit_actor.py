"""Every audit row has an actor (spec S4), and the actor migration is idempotent."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402
from _scratch_pg import requires_postgres, scratch_dsn  # noqa: E402

ZERO = "00000000-0000-0000-0000-000000000000"


class AuditDB:
    read_only = False

    def __init__(self):
        self.rows = []

    def reap_stale_spans(self, *a, **k):
        return 0

    def log_audit(self, **kw):
        self.rows.append(kw)

    def guard_settings(self):
        from context_compiler.guard_store import settings_rows
        return settings_rows([])

    def reset_guard_setting(self, scope):
        return None

    def query_content(self, packet_id):
        return None


@pytest.fixture
def setup(monkeypatch):
    db = AuditDB()
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    return server.create_app(""), db


def test_allowed_write_is_audited_with_its_actor_and_outcome(setup):
    app, db = setup
    a = make_user(app, Role.ADMIN)
    assert remote_client(app).delete("/api/guard/settings/session_usd", headers=auth(a.token)).status_code == 200
    row = [r for r in db.rows if r["action"] == "DELETE /api/guard/settings/{scope}"][-1]
    assert row["actor"] == a.name and row["detail"] == "status=200"
    assert row["resource_id"] == "/api/guard/settings/session_usd" and row["ip_address"] == "203.0.113.7"


def test_refused_writes_are_audited_with_the_actor_or_anonymous(setup):
    app, db = setup
    v = make_user(app, Role.VIEWER)
    c = remote_client(app)
    assert c.post("/api/admin/purge", headers=auth(v.token)).status_code == 403
    assert c.post("/api/admin/purge").status_code == 401
    purge = [r for r in db.rows if r["action"] == "POST /api/admin/purge"]
    assert [(r["actor"], r["detail"]) for r in purge] == [(v.name, "status=403"), ("anonymous", "status=401")]


def test_content_view_is_audited_with_the_reader(setup):
    app, db = setup
    o = make_user(app, Role.OPERATOR)
    remote_client(app).get(f"/api/content/{ZERO}", headers=auth(o.token))
    assert [r["actor"] for r in db.rows if r["action"] == "view_content"] == [o.name]


def test_sign_ins_and_failed_sign_ins_are_audited(setup):
    app, db = setup
    v = make_user(app, Role.VIEWER)
    c = remote_client(app)
    c.post("/api/auth/login", json={"username": v.name, "password": "wrong-wrong-wrong"})
    c.post("/api/auth/login", json={"username": v.name, "password": v.password})
    got = [(r["action"], r["actor"]) for r in db.rows if r["action"] in ("login", "login_failed")]
    assert got == [("login_failed", "anonymous"), ("login", v.name)]
    assert f"username={v.name}" in [r for r in db.rows if r["action"] == "login_failed"][0]["detail"]


def test_audit_rows_never_carry_passwords_tokens_or_bodies(setup):
    app, db = setup
    v = make_user(app, Role.VIEWER)
    c = remote_client(app)
    c.post("/api/auth/login", json={"username": v.name, "password": "wrong-wrong-wrong"})
    c.post("/api/auth/login", json={"username": v.name, "password": v.password})
    c.post("/api/admin/purge", headers=auth(v.token), json={"secret": "body-marker-xyz"})
    blob = repr(db.rows)
    for secret in ("wrong-wrong-wrong", v.password, v.token, "body-marker-xyz"):
        assert secret not in blob


def test_anonymous_read_refusals_are_aggregated_but_write_refusals_are_not(setup):
    app, db = setup
    c = remote_client(app)
    for _ in range(5):
        assert c.get("/api/audit").status_code == 401
    for _ in range(3):
        assert c.post("/api/admin/purge").status_code == 401
    assert len([r for r in db.rows if r["action"] == "GET /api/audit"]) == 1
    assert len([r for r in db.rows if r["action"] == "POST /api/admin/purge"]) == 3


def test_authenticated_read_refusals_are_each_recorded(setup):
    app, db = setup
    v = make_user(app, Role.VIEWER)
    c = remote_client(app)
    for _ in range(3):
        assert c.get("/api/audit", headers=auth(v.token)).status_code == 403
    assert [r["actor"] for r in db.rows if r["action"] == "GET /api/audit"] == [v.name] * 3


def test_audit_failure_never_breaks_the_request_or_the_refusal(monkeypatch, setup):
    app, db = setup

    def boom(**kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "log_audit", boom)
    v = make_user(app, Role.VIEWER)
    c = remote_client(app)
    assert c.post("/api/admin/purge", headers=auth(v.token)).status_code == 403
    assert c.post("/api/admin/purge").status_code == 401
    assert c.post("/api/auth/login", json={"username": v.name, "password": v.password}).status_code == 200


def test_pushes_are_not_audited_and_every_row_has_an_actor(setup):
    app, db = setup
    from _dash import local_client
    local_client(app).post("/api/push", json={"type": "x"})
    assert not [r for r in db.rows if "push" in r["action"]]
    assert db.rows == [] or all(r["actor"] for r in db.rows)


def test_read_only_dashboard_writes_no_audit_rows(monkeypatch):
    db = AuditDB()
    db.read_only = True
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    app = server.create_app("")
    v = make_user(app, Role.VIEWER)
    remote_client(app).post("/api/admin/purge", headers=auth(v.token))
    assert db.rows == []


@requires_postgres
def test_actor_migration_is_idempotent_and_every_row_has_an_actor():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    with scratch_dsn() as dsn:
        with psycopg.connect(dsn) as conn:  # the table as it was before this change, with one old row
            conn.execute("""CREATE TABLE cc_audit_log (id BIGSERIAL PRIMARY KEY,
                timestamp TIMESTAMPTZ NOT NULL DEFAULT NOW(), action VARCHAR(50) NOT NULL, resource_id VARCHAR(255),
                ip_address VARCHAR(45), user_agent VARCHAR(500), detail TEXT)""")
            conn.execute("INSERT INTO cc_audit_log (action) VALUES ('view_content')")
            conn.commit()
        for _ in range(2):  # the second start must change nothing and not fail
            _DashboardDB(dsn)._pool.close()
        db = _DashboardDB(dsn)
        try:
            db.log_audit(action="view_content", resource_id="p1", ip_address="127.0.0.1", user_agent="t",
                         actor="alice")
            rows = db.query_audit(10)
            assert sorted(r["actor"] for r in rows) == ["alice", "unknown"]
            with psycopg.connect(dsn) as conn:
                assert conn.execute("SELECT username FROM cc_audit_log WHERE actor='alice'").fetchone()[0] == "alice"
        finally:
            db._pool.close()


@requires_postgres
def test_schema_sql_applies_twice_and_has_the_actor_column():
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    with scratch_dsn() as dsn:
        for _ in range(2):
            PostgresSink(dsn).close()
        with psycopg.connect(dsn) as conn:
            col = conn.execute("""SELECT is_nullable, column_default FROM information_schema.columns
                WHERE table_name = 'cc_audit_log' AND column_name = 'actor'""").fetchone()
        assert col is not None and col[0] == "NO" and "unknown" in col[1]


def test_actor_index_is_built_concurrently_not_in_schema_sql():
    from pathlib import Path
    from context_compiler import runs
    assert ("CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_audit_actor ON cc_audit_log (actor)"
            in runs.RUN_INDEX_STATEMENTS)
    schema = (Path(server.__file__).parent.parent / "metrics" / "schema.sql").read_text(encoding="utf-8")
    assert "CREATE INDEX IF NOT EXISTS idx_audit_actor" not in schema


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    from context_compiler.dashboard import access
    c = Clock()
    monkeypatch.setattr(access, "_now", c)
    return c


def test_varied_paths_do_not_defeat_aggregation_and_a_summary_follows(setup, clock):
    app, db = setup
    c = remote_client(app)
    for i in range(50):
        assert c.get(f"/api/content/id-{i}").status_code == 401
    anon = [r for r in db.rows if r["actor"] == "anonymous"]
    assert len(anon) == 1 and anon[0]["resource_id"] == "/api/content/{packet_id}"
    assert "id-7" not in repr(db.rows)
    clock.t += 61
    c.get("/api/content/again")
    anon = [r for r in db.rows if r["actor"] == "anonymous"]
    assert len(anon) <= 3 and any(r["detail"].startswith("count=50 ") for r in anon)


def test_evicted_key_writes_its_summary(clock):
    import asyncio
    from types import SimpleNamespace
    from context_compiler.dashboard.access import RefusalAggregator
    agg = RefusalAggregator(cap=2, clock=clock)
    req = SimpleNamespace(client=SimpleNamespace(host="1.1.1.1"), headers={})
    for _ in range(4):
        agg.offer("p1", "GET /a", "/a", req, "status=401")
    agg.offer("p2", "GET /a", "/a", req, "status=401")
    out = agg.offer("p3", "GET /a", "/a", req, "status=401")  # cap 2: p1 is evicted and flushed
    assert [r[3] for r in out if r[3].startswith("count=")] == ["count=4 suppressed=3"]
    assert len(agg._keys) == 2


def test_failed_sign_ins_are_throttled_with_a_counted_overflow(setup, clock):
    app, db = setup
    c = remote_client(app)
    from context_compiler.catalog import FailureLimiter
    app.state.signin_limiter = FailureLimiter(per_minute=1000)  # this test is about the audit overflow, not the F-03 block
    for _ in range(20):
        assert c.post("/api/auth/login", json={"username": "nobody", "password": "x" * 12}).status_code == 401
    assert len([r for r in db.rows if r["action"] == "login_failed"]) == 5
    clock.t += 61
    c.post("/api/auth/login", json={"username": "nobody", "password": "x" * 12})
    rows = [r for r in db.rows if r["action"] == "login_failed"]
    assert len(rows) <= 7 and any(r["detail"] == "count=20 suppressed=15" for r in rows)


def test_failed_sign_in_username_is_sanitised(setup):
    app, db = setup
    remote_client(app).post("/api/auth/login", json={"username": "a\nb\x1b[31m", "password": "x" * 12})
    assert [r["detail"] for r in db.rows if r["action"] == "login_failed"] == ["username=a?b?[31m"]


def test_write_whose_handler_raises_is_recorded_as_500(monkeypatch, setup):
    from context_compiler.dashboard import access
    app, db = setup
    monkeypatch.setitem(access.ROUTE_PERMISSIONS, ("POST", "/api/_boom"), "write")

    @app.post("/api/_boom")
    async def boom():
        raise RuntimeError("handler failed")

    a = make_user(app, Role.ADMIN)
    assert remote_client(app).post("/api/_boom", headers=auth(a.token)).status_code == 500
    rows = [r for r in db.rows if r["action"] == "POST /api/_boom"]
    assert [(r["actor"], r["detail"]) for r in rows] == [(a.name, "status=500")]
