"""The shared run / runs / session scope on the analytic reads: /api/compression-scope, /api/scope/sessions and the
?run= ?runs= ?session= params of the series endpoints (fake DB, canned rows). The SQL runs in
test_compression_scope_pg.py."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler.dashboard import server as srv  # noqa: E402

R1, R2 = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"


class _DB:
    read_only = False

    def __init__(self, visible=(R1,)):
        self.visible, self.calls = set(visible), []

    def reap_stale_spans(self, *a, **k):
        return 0

    def resolve_scope(self, scope, f):
        self.calls.append(("resolve", scope, f))
        return [(r,) for r in scope["runs"] if r in self.visible] or ([(R1,)] if scope["session"] == "sess-1" else [])

    def query_compression_breakdown(self, range_id, f):
        self.calls.append(("breakdown", range_id, f))
        return {"by_agent": []}

    def query_series(self, metric, range_id, f):
        self.calls.append(("series", metric, range_id, f))
        return {"metric": metric, "points": []}

    def query_compression_scope(self, scope, f):
        self.calls.append(("scope", scope, f))
        return {"run_count": 1} if any(r in self.visible for r in scope["runs"]) or scope["session"] == "sess-1" else None

    def query_scope_sessions(self, q, limit, f):
        self.calls.append(("sessions", q, limit, f))
        return {"sessions": [], "runs_without_session": 2, "runs_total": 5}


def _client(monkeypatch, db):
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(srv, "_get_db", lambda dsn: db)
    from _dash import LOCAL  # an allowed Host, as the dashboard now requires
    c = TestClient(srv.create_app(""), raise_server_exceptions=False, **LOCAL)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_routes_are_classified():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES, WORKSPACE
    for k in (("GET", "/api/compression-scope"), ("GET", "/api/scope/sessions")):
        assert ROUTE_PERMISSIONS[k] == "read" and ROUTE_SCOPES[k] == WORKSPACE


def test_scoped_series_read_gets_the_resolved_run_ids(monkeypatch):
    db = _DB()
    c = _client(monkeypatch, db)
    assert c.get(f"/api/compression-breakdown?range=24h&run={R1}").json() == {"by_agent": []}
    assert db.calls[1] == ("breakdown", "24h", {"run_ids": [R1]})
    db.calls.clear()
    assert c.get("/api/compression-breakdown?range=24h&session=sess-1").status_code == 200
    assert db.calls[0][1] == {"runs": [], "session": "sess-1"}
    db.calls.clear()
    assert c.get("/api/compression-breakdown?range=24h").status_code == 200
    assert db.calls == [("breakdown", "24h", None)], "no scope: local mode reads exactly as before"


def test_a_scope_that_resolves_to_no_visible_run_is_404_and_bad_input_400(monkeypatch):
    c = _client(monkeypatch, _DB())
    assert c.get(f"/api/compression-breakdown?run={R2}").status_code == 404
    assert c.get("/api/compression-breakdown?session=other").status_code == 404
    assert c.get("/api/compression-breakdown?run=not-an-id").status_code == 400
    assert c.get("/api/compression-breakdown?session=a%20b").status_code == 400
    assert c.get(f"/api/compression-breakdown?run={R1}&session=sess-1").status_code == 400
    db = _DB(visible=(R1, R2))
    c = _client(monkeypatch, db)
    assert c.get(f"/api/series?metric=tokens_saved&range=7d&runs={R1},{R2}").json()["metric"] == "tokens_saved"
    assert db.calls[-1] == ("series", "tokens_saved", "7d", {"run_ids": [R1, R2]})


def test_compression_scope_endpoint(monkeypatch):
    db = _DB()
    c = _client(monkeypatch, db)
    assert c.get(f"/api/compression-scope?run={R1}").json() == {"run_count": 1}
    assert c.get("/api/compression-scope?session=sess-1").json() == {"run_count": 1}
    assert c.get(f"/api/compression-scope?run={R2}").status_code == 404
    assert c.get("/api/compression-scope").status_code == 400
    assert c.get("/api/compression-scope?run=zzz").status_code == 400


def test_sessions_endpoint_passes_the_search(monkeypatch):
    db = _DB()
    c = _client(monkeypatch, db)
    d = c.get("/api/scope/sessions?q=abc&limit=10").json()
    assert d["runs_without_session"] == 2 and db.calls[-1] == ("sessions", "abc", 10, None)
    assert c.get("/api/scope/sessions?limit=500").status_code == 422


def test_series_scope_builds_the_run_id_filter_with_the_whole_life():
    db = srv._DashboardDB.__new__(srv._DashboardDB)
    sql, params = db._series_scope({"run_ids": [R1, R2], "workspace": "w", "namespaces": ["n"]})
    assert "scope_ids" in sql and params["scope_ids"] == [R1, R2] and params["since"].year == 2000
    assert db._series_scope(None) is None
