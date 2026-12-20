"""/api/ready against a real (scratch) Postgres database: 503 schema_missing while the core tables are absent, 200 once
the schema is applied. Never ccdb."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from context_compiler.dashboard import server  # noqa: E402
from _dash import remote_client  # noqa: E402
from _scratch_pg import requires_postgres, scratch_dsn  # noqa: E402

pytestmark = requires_postgres


def test_ready_against_a_real_database_without_then_with_the_schema(monkeypatch):
    import psycopg
    from test_rls_inventory_pg import apply_all_schemas
    monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    with scratch_dsn("cc_ready") as dsn:
        db = server._DashboardDB(dsn)  # an empty database: only what the dashboard itself creates
        monkeypatch.setattr(server, "_get_db", lambda d: db)
        c = remote_client(server.create_app("", bind_host="127.0.0.1"))
        with psycopg.connect(dsn, autocommit=True) as conn:
            for t in ("cc_runs", "cc_workspaces"):
                conn.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
        bad = c.get("/api/ready")
        assert bad.status_code == 503 and bad.json()["checks"] == ["schema_missing"]
        with psycopg.connect(dsn, autocommit=True) as conn:
            apply_all_schemas(conn)
        ok = c.get("/api/ready")
        assert ok.status_code == 200 and ok.json()["database"] == "ok" and ok.json()["checks"] == []
        assert isinstance(ok.json()["schema"]["migrations"], int)
        db._pool.close()
