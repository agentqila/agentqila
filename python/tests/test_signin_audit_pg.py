"""GET /api/auth/audit is durable: sign-in events are cc_audit_log rows (user, address, outcome, reason; never the
password), read back org-filtered; the in-memory buffer answers only when there is no database."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, local_client, make_user  # noqa: E402
from _scratch_pg import requires_postgres, scratch_dsn  # noqa: E402

PASSWORD = "wrong-password-marker-9917"


def _app(dsn):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as conn:  # the proxy creates the schema; the dashboard expects it
        conn.execute(SCHEMA_SQL)
        conn.commit()
    return server.create_app(dsn)


@requires_postgres
def test_sign_ins_survive_a_restart_and_never_hold_the_password():
    with scratch_dsn("cc_sia") as dsn:
        app = _app(dsn)
        a = make_user(app, Role.ADMIN)
        c = local_client(app)
        assert c.post("/api/auth/login", json={"username": a.name, "password": a.password}).status_code == 200
        assert c.post("/api/auth/login", json={"username": a.name, "password": PASSWORD}).status_code == 401
        got = c.get("/api/auth/audit", headers=auth(a.token)).json()
        assert {e["action"] for e in got} >= {"login", "login_failed"}
        # a second dashboard process on the same database: the in-memory buffer is empty, the rows are not
        app2 = _app(dsn)
        b = make_user(app2, Role.ADMIN)
        again = local_client(app2).get("/api/auth/audit", headers=auth(b.token)).json()
        assert {e["action"] for e in again} >= {"login", "login_failed"}
        failed = next(e for e in again if e["action"] == "login_failed")
        assert failed["username"] == a.name and failed["ip"] and "timestamp" in failed
        assert PASSWORD not in repr(again)


@requires_postgres
def test_two_orgs_see_only_their_own_sign_ins():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    with scratch_dsn("cc_sib") as dsn:
        import psycopg as _pg
        from context_compiler.metrics.postgres import SCHEMA_SQL
        with _pg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            conn.commit()
        db = _DashboardDB(dsn)
        try:
            with psycopg.connect(dsn) as conn:
                for org, who in (("org_a", "ann"), ("org_b", "bob")):
                    conn.execute("INSERT INTO cc_audit_log (action, actor, username, ip_address, org_id) "
                                 "VALUES ('login', %s, %s, '10.0.0.1', %s)", (who, who, org))
                conn.execute("INSERT INTO cc_audit_log (action, actor, username, org_id) "
                             "VALUES ('view_content', 'ann', 'ann', 'org_a')")  # not a sign-in
                conn.commit()
            assert {e["username"] for e in db.query_signins(50, ["org_a"])} == {"ann"}
            assert {e["username"] for e in db.query_signins(50, ["org_b"])} == {"bob"}
            assert {e["username"] for e in db.query_signins(50, None)} == {"ann", "bob"}
            assert db.query_signins(50, []) == []
        finally:
            db._pool.close()


def test_without_a_database_the_in_memory_buffer_answers(monkeypatch):
    monkeypatch.setattr(server, "_get_db", lambda dsn: None)
    app = server.create_app("")
    a = make_user(app, Role.ADMIN)
    c = local_client(app)
    assert c.post("/api/auth/login", json={"username": a.name, "password": a.password}).status_code == 200
    got = c.get("/api/auth/audit", headers=auth(a.token)).json()
    assert [e["action"] for e in got] == ["login"]
