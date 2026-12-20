"""The run / runs / session scope on the Evaluation, Quality, Reliability, Insights and Context-analytics reads:
/api/stats, /api/spans, /api/llm-usage and /api/scope/runs-behind (fake DB, canned rows). The SQL runs in
test_scope_b3_pg.py; /api/evaluation and /api/reliability are covered in test_compression_scope_api.py."""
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

    def query_stats(self, run_ids=None):
        self.calls.append(("stats", run_ids))
        return {"total_calls": 3}

    def query_spans(self, limit, run_ids=None, with_calls=False, roots=False):
        self.calls.append(("spans", limit, run_ids))
        return []

    def query_llm_usage(self, hours=24, span_id=None, since=None, run_ids=None, clients=None, runs_filter=None):
        self.calls.append(("usage", hours, span_id, run_ids))
        return {"models": []}

    def query_scope_runs_behind(self, scope, metric, f):
        self.calls.append(("behind", metric, scope, f))
        return {"metric": metric, "runs": []} if any(r in self.visible for r in scope["runs"]) or scope["session"] == "sess-1" else None


def _client(monkeypatch, db):
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(srv, "_get_db", lambda dsn: db)
    from _dash import LOCAL
    c = TestClient(srv.create_app(""), raise_server_exceptions=False, **LOCAL)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_route_is_classified():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES, WORKSPACE
    k = ("GET", "/api/scope/runs-behind")
    assert ROUTE_PERMISSIONS[k] == "read" and ROUTE_SCOPES[k] == WORKSPACE


def test_unscoped_reads_are_called_exactly_as_before(monkeypatch):
    db = _DB()
    c = _client(monkeypatch, db)
    assert c.get("/api/stats").json() == {"total_calls": 3}
    assert c.get("/api/spans?limit=20").json() == []
    assert c.get("/api/llm-usage?hours=168").json() == {"models": []}
    assert db.calls == [("stats", None), ("spans", 20, None), ("usage", 168, None, None)]


def test_scoped_reads_get_the_resolved_ids(monkeypatch):
    db = _DB()
    c = _client(monkeypatch, db)
    assert c.get(f"/api/stats?run={R1}").json() == {"total_calls": 3}
    assert c.get(f"/api/spans?limit=20&runs={R1}").json() == []
    assert c.get("/api/llm-usage?hours=168&session=sess-1").json() == {"models": []}
    assert [x for x in db.calls if x[0] != "resolve"] == [("stats", [R1]), ("spans", 20, [R1]), ("usage", 168, None, [R1])]


def test_a_scope_with_no_visible_run_is_404_and_bad_input_400(monkeypatch):
    c = _client(monkeypatch, _DB())
    for path in ("/api/stats", "/api/spans", "/api/llm-usage"):
        assert c.get(f"{path}?run={R2}").status_code == 404
        assert c.get(f"{path}?session=other").status_code == 404
        assert c.get(f"{path}?run=nope").status_code == 400
        assert c.get(f"{path}?run={R1}&session=sess-1").status_code == 400
    assert c.get(f"/api/llm-usage?run={R1}&span_id={R1}").status_code == 400


def test_runs_behind_endpoint(monkeypatch):
    db = _DB()
    c = _client(monkeypatch, db)
    assert c.get(f"/api/scope/runs-behind?metric=evaluation&run={R1}").json() == {"metric": "evaluation", "runs": []}
    assert c.get("/api/scope/runs-behind?metric=reliability&session=sess-1").status_code == 200
    assert c.get(f"/api/scope/runs-behind?metric=evaluation&run={R2}").status_code == 404
    assert c.get("/api/scope/runs-behind?metric=evaluation").status_code == 400
    assert c.get(f"/api/scope/runs-behind?metric=bogus&run={R1}").status_code == 400
    assert c.get("/api/scope/runs-behind?metric=evaluation&run=zzz").status_code == 400
