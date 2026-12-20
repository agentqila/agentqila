"""Run ETA, Python side: the thin reader (run_eta.py), the fail-closed paths, and the two routes through the real
app (fake DB, canned aggregate rows). The arithmetic is tested in Rust (cc-analytics eta); this checks the wiring."""
from __future__ import annotations

import time
import uuid

import pytest

from context_compiler import run_eta

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler.dashboard import server as srv  # noqa: E402

pytestmark = pytest.mark.skipif(not run_eta.supported(), reason="the loaded _core has no run-ETA binding")

def _id() -> str:
    return str(uuid.uuid4())


def _row(rid=None, parent="", origin="subagent", client="claude_code", agent="general-purpose", name="",
         start=0.0, dur=100.0, last_ago=10000.0, requests=10, cost=0.5):
    """A cc_runs aggregate row as the SQL returns it: request times every 10 s, ending `last_ago` seconds ago."""
    n = max(1, int(dur // 10))
    end = time.time() - last_ago
    ts = [end - (n - 1 - i) * 10.0 for i in range(n)]
    return (rid or _id(), parent, origin, client, agent, name, start or ts[0], requests, cost, ts, 2.0)


def _history(n=120):
    return [_row(dur=40.0 + 15.0 * i, last_ago=20000.0 + 100.0 * i) for i in range(n)]


class _Cur:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


class _Conn:
    def __init__(self, hist, live, one):
        self.hist, self.live, self.one, self.sql = hist, live, one, []

    def execute(self, sql, params=None):
        self.sql.append((sql, params))
        if "r.started_at >=" in sql:
            return _Cur(self.hist)
        if "r.ended_at >=" in sql:
            return _Cur(self.live)
        return _Cur(self.one)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def connection(self):
        return self.conn


class _DB:
    read_only = False

    def __init__(self, hist=(), live=(), one=()):
        self.conn = _Conn(list(hist), list(live), list(one))
        self._pool = _Pool(self.conn)

    def reap_stale_spans(self, *a, **k):
        return 0


def _client(monkeypatch, db):
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(srv, "_get_db", lambda dsn: db)
    c = TestClient(srv.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_routes_are_classified():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES, RUN, WORKSPACE
    assert ROUTE_PERMISSIONS[("GET", "/api/runs/{run_id}/eta")] == "read"
    assert ROUTE_PERMISSIONS[("GET", "/api/eta/live")] == "read"
    assert ROUTE_SCOPES[("GET", "/api/runs/{run_id}/eta")] == RUN
    assert ROUTE_SCOPES[("GET", "/api/eta/live")] == WORKSPACE


def test_settings_defaults_and_clamps(monkeypatch):
    for k in ("CC_ETA", "CC_ETA_LIVE_WINDOW_S", "CC_ETA_WAITING_WINDOW_S", "CC_ETA_MAX_GAP_S"):
        monkeypatch.delenv(k, raising=False)
    s = run_eta.settings()
    assert s["enabled"] and s["live_window_s"] == 300 and s["max_gap_s"] == 300
    cfg = run_eta.core_config(s)
    assert cfg["maybe_waiting_s"] == 180 and cfg["live_window_s"] == 300
    monkeypatch.setenv("CC_ETA_LIVE_WINDOW_S", "5")
    assert run_eta.settings()["live_window_s"] == 30  # clamped
    monkeypatch.setenv("CC_ETA_LIVE_WINDOW_S", "junk")
    assert run_eta.settings()["live_window_s"] == 300
    monkeypatch.setenv("CC_ETA", "off")
    assert not run_eta.settings()["enabled"]


def test_a_core_without_the_binding_fails_closed(monkeypatch):
    class Old:
        pass

    monkeypatch.setattr(run_eta, "_core", Old())
    monkeypatch.delenv("CC_CORE_STRICT", raising=False)
    assert run_eta._handshake() is False
    monkeypatch.setenv("CC_CORE_STRICT", "1")
    with pytest.raises(ImportError):
        run_eta._handshake()


def test_model_and_estimates_through_the_binding():
    model = run_eta.build_model([dict(zip(("run_id", "parent_run_id", "origin", "client", "agent_type", "name",
                                           "started_at", "requests", "cost_usd", "ts", "last_latency_s"), r))
                                 for r in _history()], time.time())
    assert model.runs == 120
    live = [dict(zip(("run_id", "parent_run_id", "origin", "client", "agent_type", "name", "started_at", "requests",
                      "cost_usd", "ts", "last_latency_s"), _row(dur=100.0, last_ago=15.0)))]
    e = run_eta.estimate(model, live, time.time())[0]
    assert e["state"] == "estimate" and e["activity"] == "computing"
    assert e["p50_s"] > 0 and e["group"].startswith("subagent / claude_code")
    assert e["client"] == "claude_code" and e["requests"] == 10
    assert run_eta.counts([e])["computing"] == 1


def test_run_route_estimate_waiting_and_unavailable(monkeypatch):
    rid = _id()
    db = _DB(hist=_history(), one=[_row(rid=rid, dur=100.0, last_ago=15.0)])
    c = _client(monkeypatch, db)
    d = c.get(f"/api/runs/{rid}/eta").json()
    assert d["eta"]["state"] == "estimate" and d["eta"]["run_id"] == rid
    assert d["model"]["runs"] == 120
    # a run with no request rows has nothing to estimate
    db.conn.one = []
    other = _id()
    assert c.get(f"/api/runs/{other}/eta").json()["eta"] == {"run_id": other, "state": "unavailable",
                                                              "reason": "no_requests"}
    assert c.get("/api/runs/not-an-id/eta").status_code == 400
    # a run silent for ten minutes is waiting: no countdown figures
    rid2 = _id()
    db.conn.one = [_row(rid=rid2, dur=100.0, last_ago=600.0)]
    w = c.get(f"/api/runs/{rid2}/eta").json()["eta"]
    assert w["state"] == "waiting" and w["p50_s"] is None and w["idle_s"] >= 600


def test_run_route_kill_switch_and_errors_fail_closed(monkeypatch):
    rid = _id()
    db = _DB(hist=_history(), one=[_row(rid=rid, last_ago=15.0)])
    c = _client(monkeypatch, db)
    monkeypatch.setenv("CC_ETA", "off")
    assert c.get(f"/api/runs/{rid}/eta").json()["eta"]["reason"] == "disabled"
    assert c.get("/api/eta/live").json() == {"runs": [], "counts": {}, "unavailable": "disabled"}
    monkeypatch.delenv("CC_ETA")

    class Boom(_DB):
        def __init__(self):
            super().__init__()

            class P:
                def connection(self_inner):
                    raise RuntimeError("down")

            self._pool = P()

    c2 = _client(monkeypatch, Boom())
    r = c2.get(f"/api/runs/{_id()}/eta")
    assert r.status_code == 200 and r.json()["eta"]["state"] == "unavailable" and r.json()["eta"]["reason"] == "error"
    r = c2.get("/api/eta/live")
    assert r.status_code == 200 and r.json()["unavailable"] == "error"


def test_live_route_lists_active_runs_with_counts(monkeypatch):
    parent, child = _id(), _id()
    live = [_row(rid=_id(), dur=200.0, last_ago=12.0),
            _row(rid=parent, origin="human", agent="", dur=500.0, last_ago=900.0),  # silent: waiting on its child
            _row(rid=child, parent=parent, dur=60.0, last_ago=20.0),
            _row(rid=_id(), dur=100.0, last_ago=7200.0)]  # beyond the waiting window: not listed
    c = _client(monkeypatch, _DB(hist=_history(), live=live))
    d = c.get("/api/eta/live").json()
    states = {r["run_id"]: r["state"] for r in d["runs"]}
    assert len(d["runs"]) == 3
    assert states[parent] == "waiting_on_subagent"
    assert d["counts"]["computing"] == 2 and d["counts"]["waiting_on_subagent"] == 1
    assert d["window"] == {"live_s": 300.0, "waiting_s": 3600.0}
    assert [r["last_activity"] for r in d["runs"]] == sorted((r["last_activity"] for r in d["runs"]), reverse=True)


def test_fresh_database_shows_zero_estimates(monkeypatch):
    rid = _id()
    c = _client(monkeypatch, _DB(hist=[], live=[_row(rid=rid, last_ago=10.0)], one=[_row(rid=rid, last_ago=10.0)]))
    d = c.get("/api/eta/live").json()
    assert [r["state"] for r in d["runs"]] == ["not_enough_history"]
    assert c.get(f"/api/runs/{rid}/eta").json()["eta"]["state"] == "not_enough_history"


def test_model_and_live_answers_are_cached(monkeypatch):
    rid = _id()
    db = _DB(hist=_history(), live=[_row(rid=rid, last_ago=10.0)])
    c = _client(monkeypatch, db)
    c.get("/api/eta/live")
    c.get("/api/eta/live")
    hist_q = [s for s, _ in db.conn.sql if "r.started_at >=" in s]
    live_q = [s for s, _ in db.conn.sql if "r.ended_at >=" in s]
    assert len(hist_q) == 1 and len(live_q) == 1


def test_shared_mode_sql_is_scoped_to_the_run_set():
    class C:
        def __init__(self):
            self.sql = []

        def execute(self, sql, params=None):
            self.sql.append((sql, params))
            return _Cur([])

    c = C()
    run_eta.history_rows(c, None)
    assert "cc_run_workspaces" not in c.sql[0][0]
    run_eta.history_rows(c, {"workspace": "ws_a", "namespaces": ["ns_1"]})
    sql, params = c.sql[1]
    assert "cc_run_workspaces" in sql and "COALESCE(r.parent_run_id, r.run_id) IN" in sql
    assert params["scope_workspace"] == "ws_a" and params["scope_namespaces"] == ["ns_1"]
    run_eta.live_rows(c, {"workspace": "ws_a", "namespaces": []})
    assert "cc_run_namespaces" in c.sql[2][0]


# running-now-v3: the same spread rule as dashboard/src/ds/eta.js spreadOf (additive field `spread`).
def test_spread_rule_wide_mixed_rough_ok():
    s = run_eta.spread_of
    assert run_eta.WIDE_SPREAD == 5
    assert s({"state": "estimate", "p10_s": 240.0, "p90_s": 1020.0})["verdict"] == "ok"
    w = s({"state": "estimate", "p10_s": 60.0, "p90_s": 3600.0})
    assert w == {"ratio": 60.0, "wide": True, "mixed": False, "verdict": "suppress"}
    assert s({"state": "estimate", "p10_s": 0.0, "p90_s": 100.0})["verdict"] == "suppress"
    assert s({"state": "estimate", "agent_type": "general-purpose", "group_level": 2, "p10_s": 1.0, "p90_s": 2.0})["mixed"] is True
    assert s({"state": "estimate", "p10_s": None, "p90_s": None})["verdict"] == "rough"


def test_estimates_carry_the_spread_field():
    keys = ("run_id", "parent_run_id", "origin", "client", "agent_type", "name", "started_at", "requests", "cost_usd", "ts", "last_latency_s")
    model = run_eta.build_model([dict(zip(keys, r)) for r in _history()], time.time())
    e = run_eta.estimate(model, [dict(zip(keys, _row(dur=100.0, last_ago=15.0)))], time.time())[0]
    assert e["spread"]["verdict"] in ("ok", "rough", "suppress")
