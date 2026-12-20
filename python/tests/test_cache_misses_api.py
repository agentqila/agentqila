"""GET /api/cache-misses: the route over a fake DB, its classification (read, workspace scope) and the method's
mapping over canned rows. The numbers are computed in SQL (checked on a scratch database in test_cache_misses_pg)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

R1 = "00000000-0000-4000-8000-000000000001"


class _DB:
    read_only = False
    calls: list = []

    def reap_stale_spans(self, *a, **k):
        return 0

    def cache_miss_summary(self, range_id="7d", block_at=1.0, runs_filter=None, now=None):
        _DB.calls.append((range_id, block_at, runs_filter))
        return {"range": range_id, "block_at": block_at, "by_cause": [], "top_conversations": [], "by_action": {}}


def _client(monkeypatch, auth=True, role="viewer"):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    _DB.calls = []
    monkeypatch.setattr(server, "_get_db", lambda dsn: _DB())
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    if auth:
        c.headers["Authorization"] = "Bearer " + create_token("test", role)
    return c


def test_endpoint_passes_range_and_limit_and_needs_a_session(monkeypatch):
    d = _client(monkeypatch).get("/api/cache-misses?range=24h&block_at=2.5").json()
    assert d["range"] == "24h" and d["block_at"] == 2.5 and _DB.calls[0][2] is None
    assert _client(monkeypatch, auth=False).get("/api/cache-misses").status_code in (401, 403)
    assert _client(monkeypatch).get("/api/cache-misses?range=90d").status_code == 422
    assert _client(monkeypatch).get("/api/cache-misses?block_at=-1").status_code == 422


def test_route_is_classified_read_and_workspace_scoped():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES, WORKSPACE
    k = ("GET", "/api/cache-misses")
    assert ROUTE_PERMISSIONS[k] == "read" and ROUTE_SCOPES[k] == WORKSPACE


class _Cur:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


class _Conn:
    def __init__(self, answers):
        self.answers, self.sql = answers, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.sql.append((sql, params))
        for key, rows in self.answers.items():
            if key in sql:
                return _Cur(rows)
        return _Cur([])


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def connection(self):
        return self.conn


def test_method_maps_rows_filters_the_workspace_and_reads_no_content():
    from context_compiler.dashboard import server
    conn = _Conn({"GROUP BY cause": [("system_changed", 3, 4.5, 1_200_000, 0, 2, 1, 1.5, 2), ("first_request", 9, 0.0, 0, 0, 0, 0, 0.0, 0)],
                  "GROUP BY conversation_id": [("c1", 3, 4.5, 1_200_000, "system_changed", R1)],
                  "GROUP BY action": [("warned", 3), ("allowed", 9)]})
    db = server._DashboardDB.__new__(server._DashboardDB)
    db._pool = _Pool(conn)
    now = datetime(2026, 11, 4, tzinfo=timezone.utc)
    out = db.cache_miss_summary("24h", 2.0, runs_filter={"workspace": "ws_x", "namespaces": ["ns_a"]}, now=now)
    assert out["by_cause"][0] == {"cause": "system_changed", "count": 3, "extra_usd": 4.5, "tokens": 1_200_000,
                                  "unpriced": 0, "would_block": 2, "observed": 1, "observed_usd": 1.5, "still_hit": 2}
    assert out["top_conversations"][0]["run_id"] == R1 and out["by_action"] == {"warned": 3, "allowed": 9}
    assert out["block_at"] == 2.0
    assert "cc_run_workspaces" in conn.sql[0][0] and conn.sql[0][1]["scope_workspace"] == "ws_x"
    assert conn.sql[0][1]["block_at"] == 2.0


def test_table_is_classified_run_scoped_content_free_and_erased_and_purged():
    from context_compiler import rls, workspace_erase
    from context_compiler.metrics.postgres import RETENTION_TABLES, SCHEMA_SQL
    assert rls.TENANCY["cc_cache_misses"] == "run"
    assert "cc_cache_misses" in workspace_erase._BY_RUN
    assert ("cc_cache_misses", "created_at") in RETENTION_TABLES
    ddl = SCHEMA_SQL.split("CREATE TABLE IF NOT EXISTS cc_cache_misses", 1)[1].split(");", 1)[0]
    assert not any(w in ddl for w in ("content", "text", "message", "body", "prompt"))
