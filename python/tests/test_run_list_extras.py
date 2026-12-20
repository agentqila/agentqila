"""Runs list: active sessions, origin filter, timeline order, Warnings & guard drill-down (fake DB, pure builders)."""
from __future__ import annotations

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler.dashboard import access  # noqa: E402
from context_compiler.run_active import active_by_run, attach_active, reduce_active  # noqa: E402
from context_compiler.run_timeline import build_timeline  # noqa: E402
from context_compiler.run_warnings import build_warnings  # noqa: E402

RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
OTHER = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


# -- active --
def test_reduce_active_whitelists_and_drops_bad_entries():
    raw = [{"root_run_id": RUN, "expires_in_s": 120, "recache_usd": 1.23456, "conversation": "secret", "model": "m"},
           {"run_id": OTHER, "expires_in_s": "x"}, "junk", {"expires_in_s": 5}, {"root_run_id": OTHER, "expires_in_s": -4}]
    out = reduce_active(raw)
    assert out == [{"root_run_id": RUN, "expires_in_s": 120, "recache_usd": 1.2346},
                   {"root_run_id": OTHER, "expires_in_s": 0, "recache_usd": 0.0}]
    assert reduce_active(None) == [] and reduce_active({"a": 1}) == []


def test_active_by_run_merges_conversations_and_flags_unreachable():
    st = {"reachable": True, "active": [{"root_run_id": RUN, "expires_in_s": 60, "recache_usd": 1.0},
                                        {"root_run_id": RUN, "expires_in_s": 200, "recache_usd": 0.5}]}
    assert active_by_run(st) == {RUN: {"expires_in_s": 200, "recache_usd": 1.5}}
    assert active_by_run({"reachable": True}) == {}
    assert active_by_run({"reachable": False}) is None and active_by_run(None) is None
    runs = [{"run_id": RUN}, {"run_id": OTHER}]
    assert attach_active(runs, st) == "ok"
    assert runs[0]["active"] == {"expires_in_s": 200, "recache_usd": 1.5} and runs[1]["active"] is None
    assert attach_active(runs, {"reachable": False}) == "unavailable" and runs[0]["active"] is None


# -- API --
class FakeDB:
    def __init__(self):
        self.origin = None
        self.order = None

    def reap_stale_spans(self, *a, **k):
        return 0

    def query_runs(self, since, limit, sort, client, origin=""):
        self.origin = origin
        return [{"run_id": RUN, "title": "", "client": "claude_code", "origin": "human"},
                {"run_id": OTHER, "title": "x", "client": "claude_code", "origin": "unknown"}]

    def guard_counts(self, ids):
        return {}

    def query_run_timeline(self, run_id, order="desc"):
        self.order = order
        return {"run_id": run_id, "turns": [], "truncated": False, "events_total": 0}

    def query_run_warning_items(self, run_id, component, offset, limit, subagents=True):
        return {"run_id": run_id, "component": component, "items": [], "has_more": False}

    def query_run_warnings(self, run_id, subagents=True):
        return build_warnings(run_id, {"warnings": 2, "guard_warnings": 1, "guard_blocks": 0}, [], 0, [], [])


def _client(monkeypatch, db):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_list_runs_marks_active_runs_and_reports_an_unreachable_proxy(monkeypatch):
    from context_compiler.dashboard import server
    db = FakeDB()
    c = _client(monkeypatch, db)
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": True, "active": [
        {"root_run_id": RUN, "expires_in_s": 90, "recache_usd": 2.0}]})
    d = c.get("/api/runs").json()
    assert d["proxy_status"] == "ok"
    assert d["runs"][0]["active"] == {"expires_in_s": 90, "recache_usd": 2.0} and d["runs"][1]["active"] is None
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    d = c.get("/api/runs").json()
    assert d["proxy_status"] == "unavailable" and all(r["active"] is None for r in d["runs"])

    def boom():
        raise RuntimeError("down")
    monkeypatch.setattr(server, "_proxy_status", boom)
    assert c.get("/api/runs").json()["proxy_status"] == "unavailable"


def test_origin_filter_is_validated(monkeypatch):
    db = FakeDB()
    c = _client(monkeypatch, db)
    assert c.get("/api/runs?origin=agent_message").status_code == 200 and db.origin == "agent_message"
    assert c.get("/api/runs?origin=bogus").status_code == 400


def test_timeline_order_param_is_validated_and_passed_on(monkeypatch):
    db = FakeDB()
    c = _client(monkeypatch, db)
    assert c.get(f"/api/runs/{RUN}/timeline").status_code == 200 and db.order == "desc"
    assert c.get(f"/api/runs/{RUN}/timeline?order=asc").status_code == 200 and db.order == "asc"
    assert c.get(f"/api/runs/{RUN}/timeline?order=sideways").status_code == 400
    assert c.get(f"/api/runs/{RUN}/timeline?order=").status_code == 400


def test_warnings_route_is_read_permission_and_returns_totals(monkeypatch):
    assert access.ROUTE_PERMISSIONS[("GET", "/api/runs/{run_id}/warnings")] == "read"
    c = _client(monkeypatch, FakeDB())
    d = c.get(f"/api/runs/{RUN}/warnings").json()
    assert d["totals"] == {"warnings": 2, "guard_warnings": 1, "guard_blocks": 0}
    assert c.get("/api/runs/not-a-uuid/warnings").status_code == 400


# -- timeline order --
def _timeline(order):
    reqs = [{"request_id": f"r{i}", "run_id": RUN, "turn_seq": t, "created_at": f"2026-10-11T10:0{i}:00+00:00",
             "model": "m", "traced": True} for i, t in ((1, 1), (2, 1), (3, 2))]
    run = {"run_id": RUN, "title": "t", "started_at": "2026-10-11T10:00:00+00:00", "ended_at": "2026-10-11T10:09:00+00:00"}
    return build_timeline(run, [], reqs, [], {}, order=order)


def test_timeline_order_server_side():
    desc, asc = _timeline("desc"), _timeline("asc")
    assert [t["turn_seq"] for t in desc["turns"]] == [2, 1] and [t["turn_seq"] for t in asc["turns"]] == [1, 2]
    assert [e["request_id"] for e in desc["turns"][1]["events"]] == ["r2", "r1"]
    assert [e["request_id"] for e in asc["turns"][0]["events"]] == ["r1", "r2"]


def test_turn_prompt_kind_rides_on_the_turn():
    from datetime import datetime, timezone
    run = {"run_id": RUN, "title": "t", "started_at": "2026-10-11T10:00:00+00:00", "ended_at": None}
    t0 = datetime(2026, 10, 11, 10, 0, tzinfo=timezone.utc)
    span = ("s", RUN, 1, "run", "run", t0, None, 0, 0, 0, None, None, None, "prompt", None, "continued")
    d = build_timeline(run, [], [{"request_id": "r", "run_id": RUN, "turn_seq": 1, "created_at": t0.isoformat()}], [span], {})
    assert d["turns"][0]["prompt_kind"] == "continued"


# -- warnings: the drill-down totals are the list's numbers --
def test_warnings_builder_keeps_totals_and_accounts_for_the_rest():
    items = [("q1", 1, RUN, "2026-10-11T10:00:00", ["warned"])]
    groups = [("pii", 2, 2, 0, items), ("runaway_guard", 1, 0, 1, []), ("secrets", 1, 0, 1, [])]
    guard_groups = [("builtin.session_usd", 3, "warn", 1, 0.0), ("builtin.session_usd", 3, "block", 1, 1.5)]
    events = [("builtin.session_usd", 3, "block", "q2", 2, RUN, "2026-10-11T10:05:01", 1.5)]
    d = build_warnings(RUN, {"warnings": 5, "guard_warnings": 2, "guard_blocks": 1}, groups, 3, guard_groups, events)
    assert d["totals"] == {"warnings": 5, "guard_warnings": 2, "guard_blocks": 1}
    # every component that warned or blocked is a group, guard components included; counts are the SQL counts
    assert [(g["component"], g["requests"]) for g in d["warnings"]] == [("pii", 2), ("runaway_guard", 1), ("secrets", 1)]
    assert d["ungrouped"] == {"warnings": 2, "guard_warnings": 1, "guard_blocks": 0}
    block = next(g for g in d["guard"] if g["action"] == "block")
    assert (block["rule_id"], block["rule_version"], block["usd"], block["count"]) == ("builtin.session_usd", 3, 1.5, 1)
    assert block["items"][0]["turn_seq"] == 2 and block["items"][0]["request_id"] == "q2"
    assert not any(k in str(d) for k in ("message", "text", "prompt"))  # ids, names, counts, times, dollars only


def test_warnings_and_list_read_the_same_guard_view():
    """The Runs list's Guard column (guard_counts) and the drill-down read one view definition, so counts and
    rows cannot drift apart."""
    from context_compiler.guard_store import ALIAS_COUNTS_SQL, ALIAS_RUN_ROOT_EVENTS_SQL, _FIRING_EVENTS, _OLD_EVENTS
    for sql in (ALIAS_COUNTS_SQL, ALIAS_RUN_ROOT_EVENTS_SQL):
        assert _FIRING_EVENTS in sql and _OLD_EVENTS in sql
    assert "root_run_id = ANY(%(ids)s::uuid[])" in ALIAS_COUNTS_SQL
    assert "root_run_id = %(root)s::uuid" in ALIAS_RUN_ROOT_EVENTS_SQL
    from context_compiler.guard_store import ALIAS_RUN_ROOT_GROUPS_SQL
    assert _FIRING_EVENTS in ALIAS_RUN_ROOT_GROUPS_SQL and _OLD_EVENTS in ALIAS_RUN_ROOT_GROUPS_SQL


def test_the_warnings_total_uses_the_list_columns():
    """Warnings total = warned + blocked summed over the family: the Runs list's own expression and columns."""
    import inspect
    from context_compiler.dashboard import server
    src = inspect.getsource(server._DashboardDB.query_run_warnings)
    assert '_RUN_KEYS.index("warned")' in src and '_RUN_KEYS.index("blocked")' in src and "ALIAS_COUNTS_SQL" in src
    assert "SUM(k.warned + k.blocked) AS warned" in server.RUN_LIST_SQL


def test_warning_items_route_validates_the_component(monkeypatch):
    assert access.ROUTE_PERMISSIONS[("GET", "/api/runs/{run_id}/warnings/{component}")] == "read"
    c = _client(monkeypatch, FakeDB())
    assert c.get(f"/api/runs/{RUN}/warnings/runaway_guard?offset=50").status_code == 200
    assert c.get(f"/api/runs/{RUN}/warnings/bad%20name").status_code == 400
    assert c.get(f"/api/runs/{RUN}/warnings/pii?limit=0").status_code == 422
