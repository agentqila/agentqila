"""The run / runs / session scope on the Security, Guard (firings, analytics, stopped runs), Alerts, Anomalies and Rogue
reads: /api/safety, /api/moderation, /api/rules/firings, /api/rules/analytics, /api/guard/stops, /api/scope/runs
(fake DB, canned rows). The SQL runs in test_scope_b2_pg.py."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler.dashboard import server as srv  # noqa: E402
from _dash import AlertJobsStub  # noqa: E402

R1, R2 = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"


class _DB(AlertJobsStub):
    read_only = False

    def __init__(self, visible=(R1,)):
        self.visible, self.calls = set(visible), []

    def reap_stale_spans(self, *a, **k):
        return 0

    def resolve_scope(self, scope, f):
        self.calls.append(("resolve", scope))
        return [(r,) for r in scope["runs"] if r in self.visible] or ([(R1,)] if scope["session"] == "sess-1" else [])

    def query_safety(self, run_ids=None):
        self.calls.append(("safety", run_ids))
        return {"total_pii": 1}

    def query_moderation(self, run_ids=None):
        self.calls.append(("moderation", run_ids))
        return {"total_scanned": 2}

    def rule_firings(self, rule=None, run=None, limit=100, run_ids=None):
        self.calls.append(("firings", rule, run, limit, run_ids))
        return []

    def rule_firing_analytics(self, range_id="7d", rule=None, runs_filter=None, now=None):
        self.calls.append(("analytics", range_id, rule, runs_filter))
        return {"range": range_id}

    def guard_stops(self):
        return [{"run_id": R1, "stopped_at": "t", "note": ""}, {"run_id": R2, "stopped_at": "t", "note": ""}]

    def query_scope_runs(self, scope, f):
        self.calls.append(("scope-runs", scope))
        return {"runs": [], "runs_total": 0} if any(r in self.visible for r in scope["runs"]) or scope["session"] == "sess-1" else None


def _client(monkeypatch, db):
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(srv, "_get_db", lambda dsn: db)
    c = TestClient(srv.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_new_route_is_classified():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES, WORKSPACE
    k = ("GET", "/api/scope/runs")
    assert ROUTE_PERMISSIONS[k] == "read" and ROUTE_SCOPES[k] == WORKSPACE


def test_unscoped_reads_are_exactly_as_before(monkeypatch):
    db = _DB()
    c = _client(monkeypatch, db)
    assert c.get("/api/safety").json() == {"total_pii": 1}
    assert c.get("/api/moderation").json() == {"total_scanned": 2}
    assert c.get("/api/rules/firings?limit=5").json() == {"firings": []}
    assert c.get("/api/rules/analytics?range=24h").json() == {"range": "24h"}
    assert [x for x in db.calls if x[0] != "resolve"] == [
        ("safety", None), ("moderation", None), ("firings", None, None, 5, None), ("analytics", "24h", None, None)]
    assert not [x for x in db.calls if x[0] == "resolve"], "no scope: nothing is resolved"
    assert len(c.get("/api/guard/stops").json()["stops"]) == 2


def test_a_scope_reaches_every_read_as_resolved_run_ids(monkeypatch):
    db = _DB()
    c = _client(monkeypatch, db)
    assert c.get(f"/api/safety?run={R1}").status_code == 200
    assert c.get("/api/moderation?session=sess-1").status_code == 200
    assert c.get(f"/api/rules/firings?runs={R1}").status_code == 200
    assert c.get(f"/api/rules/analytics?range=7d&run={R1}").status_code == 200
    got = [x for x in db.calls if x[0] != "resolve"]
    assert got == [("safety", [R1]), ("moderation", [R1]), ("firings", None, None, 100, [R1]),
                   ("analytics", "7d", None, {"run_ids": [R1]})]
    assert [s["run_id"] for s in c.get(f"/api/guard/stops?run={R1}").json()["stops"]] == [R1]


def test_a_local_firings_run_param_is_still_the_plain_filter(monkeypatch):
    db = _DB()
    c = _client(monkeypatch, db)
    assert c.get(f"/api/rules/firings?run={R2}").status_code == 200
    assert db.calls == [("firings", None, R2, 100, None)]


def test_a_scope_with_no_visible_run_is_404_and_bad_input_400(monkeypatch):
    c = _client(monkeypatch, _DB())
    for path in ("/api/safety", "/api/moderation", "/api/rules/firings", "/api/rules/analytics", "/api/guard/stops",
                 "/api/scope/runs"):
        # a local ?run= on the firings list is still the plain run filter (an unknown run is an empty list); ?runs= is the scope
        assert c.get(f"{path}?{'runs' if path.endswith('firings') else 'run'}={R2}").status_code == 404, path
        assert c.get(f"{path}?session=other").status_code == 404, path
        assert c.get(f"{path}?run=zzz").status_code == 400, path
        assert c.get(f"{path}?run={R1}&session=sess-1").status_code == 400, path
    assert c.get("/api/scope/runs").status_code == 400


def test_scope_runs_endpoint(monkeypatch):
    db = _DB()
    c = _client(monkeypatch, db)
    assert c.get(f"/api/scope/runs?run={R1}").json() == {"runs": [], "runs_total": 0}
    assert db.calls[-1] == ("scope-runs", {"runs": [R1], "session": ""})
