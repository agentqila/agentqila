"""GET /api/runs/heatmap?kind=agents|subagents: fake DB, and the real app (TestClient) with a fake pool."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from test_runs_api import CHILD, RUN, FakeDB, _client, _run  # noqa: E402


class HeatDB(FakeDB):
    def query_runs(self, since, limit, sort, client, origin="", **kw):
        self.calls.append(("runs", limit, client, origin))
        return [{**_run(), "subagents": 1, "agent_name": "planner", "origin": "human"}]

    def query_subagent_runs(self, roots):
        self.calls.append(("subs", [r["run_id"] for r in roots]))
        return [{**_run(CHILD, RUN, tool_use_id="toolu_A", agent_name="explorer", agent_type="Explore", origin="subagent"),
                 "side_call": False, "parent_agent": "planner", "parent_client": "claude_code", "parent_title": "x"}]

    def guard_counts(self, ids):
        return {}


def test_agents_kind_is_the_runs_payload(monkeypatch):
    db = HeatDB()
    r = _client(monkeypatch, db).get("/api/runs/heatmap")
    assert r.status_code == 200
    body = r.json()
    assert [x["run_id"] for x in body["runs"]] == [RUN] and "kind" not in body
    assert not any(c[0] == "subs" for c in db.calls)


def test_subagents_kind_reads_children_of_the_scoped_roots(monkeypatch):
    db = HeatDB()
    r = _client(monkeypatch, db).get("/api/runs/heatmap?kind=subagents&limit=50&client=claude_code")
    assert r.status_code == 200
    body = r.json()
    assert body["kind"] == "subagents" and body["roots"] == 1
    assert body["runs"][0]["parent_agent"] == "planner" and body["runs"][0]["agent_type"] == "Explore"
    assert ("subs", [RUN]) in db.calls and ("runs", 50, "claude_code", "") in db.calls


def test_unknown_kind_is_a_400(monkeypatch):
    r = _client(monkeypatch, HeatDB()).get("/api/runs/heatmap?kind=nope")
    assert r.status_code == 400


def test_heatmap_needs_sign_in(monkeypatch):
    c = _client(monkeypatch, HeatDB(), auth=False)
    assert c.get("/api/runs/heatmap?kind=subagents").status_code in (401, 403)


def test_route_is_declared_before_the_run_id_route(monkeypatch):
    """/api/runs/heatmap must not be read as a run id."""
    r = _client(monkeypatch, HeatDB()).get("/api/runs/heatmap")
    assert r.status_code == 200 and "runs" in r.json()


def test_query_subagent_runs_shapes_rows(monkeypatch):
    """The real DB method with a fake pool: children get spend, side_call, and the parent's name."""
    from datetime import datetime, timezone
    from context_compiler.dashboard import server

    t = datetime(2026, 10, 10, 10, tzinfo=timezone.utc)
    vals = {"run_id": CHILD, "parent_run_id": RUN, "tool_use_id": "", "session_id": "", "client": "claude_code",
            "provider": "anthropic", "title": "t", "cwd": "", "model": "m", "started_at": t, "ended_at": t,
            "agent_name": "", "agent_type": "Explore", "origin": "subagent", "origin_sender": "", "privacy_mode": "standard"}
    row = tuple(vals.get(k, 0) for k in server._RUN_KEYS)

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class Pool:
        def connection(self):
            return Conn()

    class Cur:
        def fetchall(self):
            return [row]

    db = server._DashboardDB.__new__(server._DashboardDB)
    db._pool = Pool()
    monkeypatch.setattr(db, "_runs_query", lambda conn, sql, params: Cur())
    monkeypatch.setattr(server._DashboardDB, "_with_spend",
                        staticmethod(lambda conn, rows: [list(r) + [{"cost_usd": 0.5}] for r in rows]))
    root = {**_run(), "agent_name": "planner", "origin": "human"}
    out = db.query_subagent_runs([root])
    assert len(out) == 1
    d = out[0]
    assert d["run_id"] == CHILD and d["side_call"] is True and d["parent_agent"] == "planner"
    assert d["total_cost_usd"] == 0.5 and d["agent_type"] == "Explore"
    # a root that is itself origin=subagent is a row too, and no query runs when there are no roots
    orphan = {**_run(), "origin": "subagent"}
    assert [x["run_id"] for x in db.query_subagent_runs([orphan])][0] == RUN
    assert db.query_subagent_runs([]) == []


def test_context_diff_previous_with_a_missing_or_invalid_id_is_a_400_not_a_crash(monkeypatch):
    c = _client(monkeypatch, HeatDB())
    for url in ("/api/context-diff/previous", "/api/context-diff/previous?request_id=not-a-uuid"):
        r = c.get(url)
        assert r.status_code == 400 and r.json() == {"error": "invalid id"}


def test_context_diff_previous_without_a_database_is_a_503(monkeypatch):
    r = _client(monkeypatch, None).get("/api/context-diff/previous?request_id=" + CHILD)
    assert r.status_code == 503 and r.json() == {"error": "No database"}
