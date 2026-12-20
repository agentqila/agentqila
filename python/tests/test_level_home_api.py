"""The level-home figures: /api/data-handled (fake DB), its SQL shape (fake pool) and catalog_store.spend_series."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402


class _Cur:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows

    def __iter__(self):
        return iter(self.rows)


class _Conn:
    def __init__(self, answers):
        self.answers, self.sql = answers, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.sql.append(sql)
        for key, rows in self.answers.items():
            if key in sql:
                return _Cur(rows)
        return _Cur([])


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def connection(self):
        return self.conn


def test_query_data_handled_maps_rows_and_reads_only_what_exists():
    from context_compiler.dashboard import server
    conn = _Conn({"FROM cc_telemetry": [(40, 6, 3, 1, 2, 4, 1, 9, 5)], "FROM cc_content": [(7, 3, 2)],
                  "FROM cc_pii_vault": [(11,)], "FROM cc_audit_log": [(2,)]})
    db = server._DashboardDB.__new__(server._DashboardDB)
    db._pool = _Pool(conn)
    d = db.query_data_handled(7)
    assert d["personal_data"] == {"requests": 6, "detections": 9, "redacted": 3, "blocked": 1, "passed": 2}
    assert d["secret"] == {"requests": 4, "detections": 5, "blocked": 1}
    assert d["stored"] == {"redacted": 7, "tokenized": 3, "restorable": 2}
    assert d["vault_tokens"] == 11 and d["restored"] == 2 and d["requests"] == 40
    assert not any("cc_content" in q and "original_text" in q for q in conn.sql), "never reads stored text"


class _DB:
    read_only = False

    def reap_stale_spans(self, *a, **k):
        return 0

    def query_data_handled(self, days, offset=0):
        return {"days": days, "requests": 3, "personal_data": {"requests": 1 if not offset else 4, "detections": 2, "redacted": 1, "blocked": 0, "passed": 0},
                "secret": {"requests": 0, "detections": 0, "blocked": 0}, "stored": {"redacted": 0, "tokenized": 0, "restorable": 0},
                "vault_tokens": 0, "restored": 0}


def _client(monkeypatch, auth=True, role="admin"):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: _DB())
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    if auth:
        c.headers["Authorization"] = "Bearer " + create_token("test", role)
    return c


def test_data_handled_endpoint_adds_the_vault_flag(monkeypatch):
    monkeypatch.setenv("CC_ENCRYPTION_KEY", "a" * 64)
    d = _client(monkeypatch).get("/api/data-handled?days=7").json()
    assert d["personal_data"]["detections"] == 2 and d["vault_key"] is True
    monkeypatch.delenv("CC_ENCRYPTION_KEY")
    assert _client(monkeypatch).get("/api/data-handled").json()["vault_key"] is False


def test_data_handled_needs_a_session_and_validates_days(monkeypatch):
    assert _client(monkeypatch, auth=False).get("/api/data-handled").status_code in (401, 403)
    assert _client(monkeypatch).get("/api/data-handled?days=0").status_code == 422


def test_routes_are_classified():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES
    for k in (("GET", "/api/data-handled"), ("GET", "/api/catalog/nodes/{node_id}/home")):
        assert k in ROUTE_PERMISSIONS and k in ROUTE_SCOPES


def test_spend_series_is_zero_filled_oldest_first_and_filters_the_workspace():
    from context_compiler import catalog_store as store
    today = datetime.now(timezone.utc).date()
    conn = _Conn({"cc_runs": [(today, 1.5), (today - timedelta(days=2), 0.25)]})
    out = store.spend_series(conn, ["ns_a"], "ws_x", 5)
    assert [r["day"] for r in out] == [(today - timedelta(days=i)).isoformat() for i in (4, 3, 2, 1, 0)]
    assert [r["usd"] for r in out] == [0.0, 0.0, 0.25, 0.0, 1.5]
    assert "cc_run_workspaces" in conn.sql[0]
    conn2 = _Conn({})
    store.spend_series(conn2, ["ns_a"], None, 3)
    assert "cc_run_workspaces" not in conn2.sql[0]
    assert store.spend_series(conn2, [], None) == []


def test_budgets_of():
    from context_compiler import catalog_store as store
    assert store.budgets_of(_Conn({"cc_namespace_budgets": [("ns_a", 12)]}), ["ns_a"]) == {"ns_a": 12.0}
    assert store.budgets_of(_Conn({}), []) == {}


def test_guard_rollup_counts_by_rule_with_run_ids_and_filters_the_workspace():
    from context_compiler import catalog_store as store
    r1, r2 = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
    conn = _Conn({"MIN(created_at) FROM cc_rule_firings": [(None,)],
                  "GROUP BY kind, action": [("builtin.session_usd", "warn", 3, 2, [r1, r2]),
                                            ("session_usd", "warn", 1, 1, [r1]),
                                            ("loop", "block", 2, 1, [r2])],
                  "SELECT DISTINCT": [(r1,), (r2,)]})
    out = store.guard_rollup(conn, ["ns_a"], "ws_x", 7)
    assert out["warnings"] == 4 and out["blocks"] == 2 and out["runs"] == 2 and out["run_ids"] == [r1, r2]
    top = out["by_rule"][0]
    assert top["kind"] == "session_usd" and top["action"] == "warn" and top["count"] == 4 and top["run_ids"] == [r1, r2]
    assert any("cc_run_workspaces" in q for q in conn.sql)
    conn2 = _Conn({})
    assert store.guard_rollup(conn2, ["ns_a"], None, 7)["by_rule"] == []
    assert not any("cc_run_workspaces" in q for q in conn2.sql)
    assert store.guard_rollup(conn2, [], None)["runs"] == 0


def test_data_handled_compare_serves_the_previous_window_counts_without_a_verdict(monkeypatch):
    c = _client(monkeypatch)
    assert "trend" not in c.get("/api/data-handled?days=7").json()
    t = c.get("/api/data-handled?days=7&compare=true").json()["trend"]
    assert t["personal_data"] == {"now": 1, "previous": 4} and t["secret"] == {"now": 0, "previous": 0}


def test_query_data_handled_previous_window_binds_the_offset():
    from context_compiler.dashboard import server

    class Rec(_Conn):
        def execute(self, sql, params=None):
            self.sql.append((sql, params))
            return _Cur([(0,) * 9] if "cc_telemetry" in sql else [(0, 0, 0)] if "cc_content" in sql else [(0,)])
    conn = Rec({})
    db = server._DashboardDB.__new__(server._DashboardDB)
    db._pool = _Pool(conn)
    db.query_data_handled(7, offset=7)
    assert next(p for q, p in conn.sql if "cc_telemetry" in q) == (14, 7)
    db.query_data_handled(7)
    assert [p for q, p in conn.sql if "cc_telemetry" in q][-1] == (7, 0)
