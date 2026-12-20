"""GET /api/runs/{id}/lineage: the endpoint (fake DB), access/scope consistency and the row mapping of query_run_lineage (fake pool)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
CHILD = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


class FakeDB:
    read_only = False

    def alert_job_connection(self):
        raise RuntimeError("no database")

    def reap_stale_spans(self, *a, **k):
        return 0

    def query_run_lineage(self, run_id):
        return None if run_id != RUN else {"run_id": RUN, "nodes": [], "truncated": False, "summary": {"total_nodes": 0}}


def _client(monkeypatch, db):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_endpoint_ids_and_not_found(monkeypatch):
    c = _client(monkeypatch, FakeDB())
    assert c.get(f"/api/runs/{RUN}/lineage").json()["run_id"] == RUN
    assert c.get("/api/runs/not-a-uuid/lineage").status_code == 400
    assert c.get(f"/api/runs/{CHILD}/lineage").status_code == 404


def test_route_is_read_and_scoped_like_the_other_run_routes():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES
    key = ("GET", "/api/runs/{run_id}/lineage")
    assert ROUTE_PERMISSIONS[key] == "read"
    assert ROUTE_SCOPES[key] == ROUTE_SCOPES[("GET", "/api/runs/{run_id}/agents")]


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


class _Conn:
    def __init__(self, rows):
        self.rows, self.sql, self.params = rows, None, None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.sql, self.params = sql, params
        return _Result(self.rows)


def test_rows_map_to_nodes_transformations_and_summary():
    from context_compiler.dashboard import server
    ts = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)
    rows = [("tool", "Read", 1000, 600, 4, 3, 0, 0, False, ts, ["EMAIL", "PHONE"]),
            ("mcp", "pay-ledger", 500, 500, 2, 0, 1, 1, True, ts, []),
            ("user", "prompt", 100, 100, 1, 0, 0, 0, None, None, None)]
    db = server._DashboardDB.__new__(server._DashboardDB)
    conn = _Conn(rows)
    db._pool = type("P", (), {"connection": lambda self: conn})()
    db._run_ids = lambda c, rid: [RUN, CHILD]
    out = db.query_run_lineage(RUN)
    assert out["run_id"] == RUN and not out["truncated"]
    read, mcp, user = out["nodes"]
    assert read["source"] == "tool/Read" and read["transformations"] == ["compressed", "pii_detected"]
    assert read["pii_types"] == ["EMAIL", "PHONE"] and read["rows"] == 4
    assert mcp["transformations"] == ["redacted", "blocked"] and mcp["secrets_count"] == 1 and mcp["blocked_count"] == 1
    assert user["transformations"] == [] and user["timestamp"] == "" and user["pii_types"] == []
    assert out["summary"] == {"total_nodes": 3, "total_original_tokens": 1600, "total_current_tokens": 1200, "savings_pct": 25.0}
    assert conn.params == {"ids": [RUN, CHILD]} and "run_id = ANY" in conn.sql


def test_unknown_run_is_none():
    from context_compiler.dashboard import server
    db = server._DashboardDB.__new__(server._DashboardDB)
    db._pool = type("P", (), {"connection": lambda self: _Conn([])})()
    db._run_ids = lambda c, rid: []
    assert db.query_run_lineage(RUN) is None
