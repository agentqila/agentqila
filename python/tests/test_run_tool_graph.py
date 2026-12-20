"""GET /api/runs/{id}/tool-graph: the endpoint (fake DB) and the row mapping of query_run_tool_graph (fake pool)."""
from __future__ import annotations

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
CHILD = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


class FakeDB:
    read_only = False

    def reap_stale_spans(self, *a, **k):
        return 0

    def query_run_tool_graph(self, run_id):
        return None if run_id != RUN else {"run_id": RUN, "rows": [], "truncated": False}


def _client(monkeypatch, db):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_endpoint_ids_and_not_found(monkeypatch):
    c = _client(monkeypatch, FakeDB())
    assert c.get(f"/api/runs/{RUN}/tool-graph").json()["run_id"] == RUN
    assert c.get("/api/runs/not-a-uuid/tool-graph").status_code == 400
    assert c.get(f"/api/runs/{CHILD}/tool-graph").status_code == 404


def test_route_is_read_and_run_scoped():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES
    key = ("GET", "/api/runs/{run_id}/tool-graph")
    assert ROUTE_PERMISSIONS[key] == "read"
    assert ROUTE_SCOPES[key] == ROUTE_SCOPES[("GET", "/api/runs/{run_id}/agents")]


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


class _Conn:
    def __init__(self, rows):
        self.rows, self.sql = rows, None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.sql = sql
        return _Result(self.rows)


def test_rows_map_to_calls_percentiles_and_error_rate():
    from context_compiler.dashboard import server
    rows = [(RUN, "mcp__github__create_issue", "github", "tool", 4, 1, 10.04, 20.0, 29.96, 30.0, 1, 2),
            (RUN, "", "github", "server", 4, 1, 10.0, 20.0, 30.0, 30.0, 1, 2),
            (CHILD, "Bash", "", "tool", 3, 0, None, None, None, None, 0, 0)]
    db = server._DashboardDB.__new__(server._DashboardDB)
    conn = _Conn(rows)
    db._pool = type("P", (), {"connection": lambda self: conn})()
    db._run_family = lambda c, rid, spend=False: [(RUN,), (CHILD,)]
    out = db.query_run_tool_graph(RUN)
    assert out["run_id"] == RUN and not out["truncated"]
    a, srv, bash = out["rows"]
    assert (a["calls"], a["open"], a["p99_ms"], a["error_rate"], a["server"]) == (4, 1, 30.0, 0.5, "github")
    assert srv["group"] == "server" and srv["name"] == ""
    assert bash["p50_ms"] is None and bash["error_rate"] is None  # no ended calls: unknown, never 0
    assert "'mcp__'" in conn.sql
