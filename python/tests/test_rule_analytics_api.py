"""GET /api/rules/analytics: the route over a fake DB (canned answer), and the method's mapping over canned rows."""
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

    def rule_firing_analytics(self, range_id="7d", rule=None, runs_filter=None, now=None):
        _DB.calls.append((range_id, rule, runs_filter))
        return {"range": range_id, "rule": rule, "total": {"count": 2, "run_ids": [R1]}, "top_rules": []}


def _client(monkeypatch, auth=True, role="viewer"):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    _DB.calls = []
    monkeypatch.setattr(server, "_get_db", lambda dsn: _DB())
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    if auth:
        c.headers["Authorization"] = "Bearer " + create_token("test", role)
    return c


def test_endpoint_passes_range_and_rule_and_needs_a_session(monkeypatch):
    d = _client(monkeypatch).get("/api/rules/analytics?range=24h&rule=builtin.loop").json()
    assert d["range"] == "24h" and d["rule"] == "builtin.loop" and d["total"]["run_ids"] == [R1]
    assert _DB.calls[0][2] is None   # local mode: no workspace filter
    assert _client(monkeypatch, auth=False).get("/api/rules/analytics").status_code in (401, 403)
    assert _client(monkeypatch).get("/api/rules/analytics?range=90d").status_code == 422


def test_route_is_classified_read_and_workspace_scoped():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES, WORKSPACE
    k = ("GET", "/api/rules/analytics")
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
    now = datetime(2026, 11, 3, tzinfo=timezone.utc)
    conn = _Conn({"FROM f\n": [], "COUNT(*) FILTER (WHERE created_at >= %(since)s),": [(5, 3, 2, 4, 1, 2, [R1])],
                  "GROUP BY c.rule_id HAVING COUNT(*) FILTER (WHERE c.created_at >= %(since)s) > 0\n": [],
                  "SELECT DISTINCT rule_id": [("builtin.loop",)]})
    conn.answers["x.rule_id"] = [("builtin.loop", "Loop", 5, 3, 2, 100.0, 1, 2, [R1], 4, 25.0)]
    db = server._DashboardDB.__new__(server._DashboardDB)
    db._pool = _Pool(conn)
    db._rules_entries = lambda c: [{"rule": {"id": "builtin.loop"}, "active": True},
                                   {"rule": {"id": "custom.idle"}, "active": True},
                                   {"rule": {"id": "custom.off"}, "active": False}]
    out = db.rule_firing_analytics("24h", runs_filter={"workspace": "ws_x", "namespaces": ["ns_a"]}, now=now)
    assert out["total"] == {"count": 5, "enforce": 3, "shadow": 2, "previous": 4, "unlinked": 1, "runs": 2,
                            "run_ids": [R1]}
    assert out["top_rules"][0]["change_pct"] == 25.0 and out["top_rules"][0]["run_ids"] == [R1]
    assert out["never_fired_rules"] == ["custom.idle"] and out["unit"] == "hour"
    assert all("cc_run_workspaces" in q for q, _ in conn.sql[:1])
    assert conn.sql[0][1]["scope_workspace"] == "ws_x"
    assert not any("matched" in q for q, _ in conn.sql), "matched values are never read"
