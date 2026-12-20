"""The routes of the scoped pipeline graph (fake DB, canned answers): classification, input checks, scope resolution inside the
caller's run set (404 like an unknown run) and the Rust scope decision. The SQL runs in test_pipeline_scope_pg.py."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler.dashboard import server as srv  # noqa: E402

R1, R2 = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
ROUTES = ("/api/scope/pipeline-graph", "/api/scope/pipeline-fired")
AGENT_ROUTES = ("/api/w/{workspace_id}/agent-registry/{name}/pipeline-graph", "/api/w/{workspace_id}/agent-registry/{name}/pipeline-fired")


class _DB:
    read_only = False

    def __init__(self, visible=(R1,)):
        self.visible, self.calls = set(visible), []

    def reap_stale_spans(self, *a, **k):
        return 0

    def resolve_scope(self, scope, f):
        self.calls.append(("resolve", scope, f))
        return [(r,) for r in scope["runs"] if r in self.visible] or ([(R1,)] if scope["session"] == "sess-1" else [])

    def query_pipeline_graph(self, run_ids, since):
        self.calls.append(("graph", list(run_ids), since))
        return {"requests": 3, "nodes": [], "edges": [], "since": since.isoformat(), "recent": []}

    def query_fired(self, component, actions, since, limit, run_ids=None):
        self.calls.append(("fired", component, list(actions), list(run_ids)))
        return {"requests": [], "runs": [], "unattributed": 0, "truncated": False, "summary": {}}


def _client(monkeypatch, db):
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(srv, "_get_db", lambda dsn: db)
    c = TestClient(srv.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_routes_are_classified_like_their_siblings():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES, WORKSPACE, WS_MEMBER
    for r in ROUTES:
        assert ROUTE_PERMISSIONS[("GET", r)] == "read" and ROUTE_SCOPES[("GET", r)] == WORKSPACE
    for r in AGENT_ROUTES:
        assert ROUTE_PERMISSIONS[("GET", r)] == "read" and ROUTE_SCOPES[("GET", r)] == WS_MEMBER


def test_a_run_scope_resolves_inside_the_callers_run_set_and_reads_the_rust_decided_ids(monkeypatch):
    db = _DB()
    c = _client(monkeypatch, db)
    d = c.get(f"/api/scope/pipeline-graph?run={R1.upper()}&range=7d").json()
    assert d["scope"] == {"kind": "run", "runs": 1, "truncated": False, "state": "ok", "reason": ""}
    assert d["range"] == "7d" and d["graph"]["requests"] == 3
    assert [x for x in db.calls if x[0] == "graph"][0][1] == [R1], "lower-cased by the core"
    db.calls.clear()
    assert c.get("/api/scope/pipeline-graph?session=sess-1").json()["scope"]["kind"] == "session"


def test_unknown_input_is_refused_and_an_invisible_scope_is_404(monkeypatch):
    c = _client(monkeypatch, _DB())
    assert c.get(f"/api/scope/pipeline-graph?run={R2}").status_code == 404
    assert c.get("/api/scope/pipeline-graph?session=other").status_code == 404
    assert c.get("/api/scope/pipeline-graph").status_code == 400
    assert c.get("/api/scope/pipeline-graph?run=nope").status_code == 400
    assert c.get(f"/api/scope/pipeline-graph?run={R1}&range=1y").status_code == 400
    assert c.get(f"/api/scope/pipeline-fired?run={R1}&component=nope").status_code == 400
    assert c.get(f"/api/scope/pipeline-fired?run={R1}&component=log_collapse&action=nope").status_code == 400
    assert c.get(f"/api/scope/pipeline-fired?run={R2}&component=log_collapse").status_code == 404


def test_the_click_through_gets_the_scopes_runs_only(monkeypatch):
    db = _DB()
    c = _client(monkeypatch, db)
    d = c.get(f"/api/scope/pipeline-fired?run={R1}&component=log_collapse&range=24h").json()
    assert d["component"] == "log_collapse" and d["requests"] == []
    assert [x for x in db.calls if x[0] == "fired"][0][3] == [R1]


def test_a_failing_read_is_a_fixed_message(monkeypatch):
    db = _DB()
    db.query_pipeline_graph = lambda *a: (_ for _ in ()).throw(RuntimeError("password=hunter2"))
    r = _client(monkeypatch, db).get(f"/api/scope/pipeline-graph?run={R1}")
    assert r.status_code == 503 and "hunter2" not in r.text
