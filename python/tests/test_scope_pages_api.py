"""The run / runs / session scope on the Overview, FinSecOps, Budget and Compliance reads: /api/scope/summary,
/api/budget-scope and /api/compliance-scope (fake DB, canned answers). The SQL runs in test_scope_pages_pg.py."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler.dashboard import server as srv  # noqa: E402
from _dash import AlertJobsStub  # noqa: E402

R1, R2 = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
ROUTES = ("/api/scope/summary", "/api/budget-scope", "/api/compliance-scope")
METHODS = {"/api/scope/summary": "query_scope_summary", "/api/budget-scope": "query_budget_scope",
           "/api/compliance-scope": "query_compliance_scope"}


class _DB(AlertJobsStub):
    read_only = False

    def __init__(self, visible=(R1,)):
        self.visible, self.calls = set(visible), []

    def reap_stale_spans(self, *a, **k):
        return 0

    def _answer(self, name, scope, f):
        self.calls.append((name, scope, f))
        ok = any(r in self.visible for r in scope["runs"]) or scope["session"] == "sess-1"
        return {"run_count": 1, "runs": [], "runs_total": 0} if ok else None

    def query_scope_summary(self, scope, f):
        return self._answer("summary", scope, f)

    def query_budget_scope(self, scope, f):
        return self._answer("budget", scope, f)

    def query_compliance_scope(self, scope, f):
        return self._answer("compliance", scope, f)


def _client(monkeypatch, db):
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(srv, "_get_db", lambda dsn: db)
    c = TestClient(srv.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_routes_are_classified_read_and_workspace_scoped():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES, WORKSPACE
    for path in ROUTES:
        assert ROUTE_PERMISSIONS[("GET", path)] == "read" and ROUTE_SCOPES[("GET", path)] == WORKSPACE


@pytest.mark.parametrize("path", ROUTES)
def test_a_run_a_few_runs_or_a_session_reach_the_read(monkeypatch, path):
    db = _DB()
    c = _client(monkeypatch, db)
    assert c.get(f"{path}?run={R1}").json()["run_count"] == 1
    assert db.calls[-1][1] == {"runs": [R1], "session": ""}
    assert c.get(f"{path}?runs={R1},{R2}").status_code == 200
    assert db.calls[-1][1] == {"runs": [R1, R2], "session": ""}
    assert c.get(f"{path}?session=sess-1").status_code == 200
    assert db.calls[-1][1] == {"runs": [], "session": "sess-1"}


@pytest.mark.parametrize("path", ROUTES)
def test_nothing_visible_is_404_and_bad_input_is_400(monkeypatch, path):
    c = _client(monkeypatch, _DB())
    assert c.get(f"{path}?run={R2}").status_code == 404
    assert c.get(f"{path}?session=other").status_code == 404
    assert c.get(path).status_code == 400, "these reads exist only for a scope: the overall view is unchanged"
    assert c.get(f"{path}?run=zzz").status_code == 400
    assert c.get(f"{path}?session=a%20b").status_code == 400
    assert c.get(f"{path}?run={R1}&session=sess-1").status_code == 400


def test_the_unscoped_page_reads_are_untouched(monkeypatch):
    """Overall reads keep their own routes and take no scope: /api/overview ignores the scope params."""
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    for k in (("GET", "/api/overview"), ("GET", "/api/safety"), ("GET", "/api/budget"), ("GET", "/api/compliance")):
        assert k in ROUTE_PERMISSIONS
