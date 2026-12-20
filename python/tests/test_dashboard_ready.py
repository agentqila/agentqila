"""Dashboard liveness and readiness for an orchestrator or balancer: /api/live and /api/ready answer without a sign-in;
/api/ready is 200 only when the database answers, the schema is applied and the native core binding is usable, and
names the failing check by code (never an error text, DSN or credential)."""
from __future__ import annotations

import contextlib

import pytest

pytest.importorskip("fastapi")

from context_compiler.dashboard import server  # noqa: E402
from _dash import remote_client  # noqa: E402


class _Cur:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _Conn:
    def __init__(self, n, tables, boom):
        self._n, self._tables, self._boom = n, tables, boom

    def execute(self, sql, *a):
        if self._boom:
            raise self._boom
        if "to_regclass" in sql:
            return _Cur((self._tables,) * 3)
        return _Cur((self._n,))

    def rollback(self):
        pass


class FakeDB:
    read_only = False

    def __init__(self, migrations=3, boom=None, tables=True):
        self.migrations, self.boom, self.tables = migrations, boom, tables
        self._pool = self

    @contextlib.contextmanager
    def connection(self, timeout=None):
        yield _Conn(self.migrations, self.tables, self.boom)


def _app(monkeypatch, db=None, core="match"):
    monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    from context_compiler import _build
    monkeypatch.setattr(_build, "status", lambda: {"status": core})
    return server.create_app("", bind_host="127.0.0.1")


def test_live_and_ready_need_no_sign_in(monkeypatch):
    c = remote_client(_app(monkeypatch, FakeDB()))
    assert c.get("/api/live").json() == {"live": True}
    r = c.get("/api/ready")
    assert r.status_code == 200
    assert r.json() == {"ready": True, "checks": [], "database": "ok", "schema": {"migrations": 3}, "core": "match"}


def test_ready_without_a_database_skips_the_database_checks(monkeypatch):
    r = remote_client(_app(monkeypatch, None)).get("/api/ready")
    assert r.status_code == 200 and r.json()["database"] == "not_configured" and r.json()["checks"] == []


def test_ready_is_503_when_the_database_is_unreachable_and_leaks_no_error_text(monkeypatch):
    db = FakeDB(boom=RuntimeError("could not connect to server: password=hunter2 host=10.0.0.5"))
    c = remote_client(_app(monkeypatch, db))
    r = c.get("/api/ready")
    assert r.status_code == 503 and r.json()["checks"] == ["database_unreachable"]
    assert "hunter2" not in r.text and "10.0.0.5" not in r.text
    assert c.get("/api/live").status_code == 200  # alive, just not ready


def test_ready_is_503_when_the_schema_is_not_applied(monkeypatch):
    r = remote_client(_app(monkeypatch, FakeDB(tables=False))).get("/api/ready")
    assert r.status_code == 503 and r.json()["checks"] == ["schema_missing"]


def test_ready_is_503_when_the_core_binding_is_incompatible(monkeypatch):
    r = remote_client(_app(monkeypatch, FakeDB(), core="incompatible")).get("/api/ready")
    assert r.status_code == 503 and r.json()["checks"] == ["core_unavailable"] and r.json()["core"] == "incompatible"


def test_the_dashboard_pool_validates_connections_on_checkout(monkeypatch):
    """A connection that died with a restarted database is replaced on checkout (docs/deployment/customer-guide.md,
    "Postgres failover"; measured end to end by scripts/pg_restart_check.py)."""
    psycopg_pool = pytest.importorskip("psycopg_pool")
    if not hasattr(psycopg_pool.ConnectionPool, "check_connection"):
        pytest.skip("psycopg_pool < 3.2")
    seen = {}

    class Stop(Exception):
        pass

    def fake_pool(dsn, **kw):
        seen.update(kw)
        raise Stop

    fake_pool.check_connection = psycopg_pool.ConnectionPool.check_connection
    monkeypatch.setattr(psycopg_pool, "ConnectionPool", fake_pool)
    with pytest.raises(Stop):
        server._DashboardDB("postgresql://x@127.0.0.1:1/none")
    assert seen["check"] is not None


def test_the_per_address_rate_limit_is_settable_and_probes_are_never_throttled(monkeypatch):
    from context_compiler.dashboard.auth import Role
    from _dash import auth, make_user
    monkeypatch.setenv("CC_DASHBOARD_RATE_LIMIT_PER_MIN", "3")
    app = _app(monkeypatch, None)
    c = remote_client(app)
    h = auth(make_user(app, Role.VIEWER).token)
    codes = [c.get("/api/health", headers=h).status_code for _ in range(5)]
    assert codes[:3] == [200, 200, 200] and codes[3] == 429
    assert all(c.get("/api/ready").status_code == 200 for _ in range(10))  # public: a probe is never throttled
    monkeypatch.setenv("CC_DASHBOARD_RATE_LIMIT_PER_MIN", "nonsense")
    assert server._rate_limit_per_min() == 5000
