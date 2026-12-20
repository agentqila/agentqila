"""Run timeline signals: the route (fake DB), the raw-row shaping, and the reconciliation with the Warnings tab, the Runs
list counters and the spend code (the roll-up itself is Rust: `cc_analytics::run_signals`; the tests marked `needs_core`
need a core rebuilt with `_core.run_signals`)."""
from __future__ import annotations

import datetime as dt

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import run_signals as rs  # noqa: E402
from context_compiler import spend as sp  # noqa: E402
from context_compiler.dashboard import access, scope  # noqa: E402
from context_compiler.run_warnings import build_warnings  # noqa: E402

try:
    from context_compiler import _core
    HAS_CORE = hasattr(_core, "run_signals")
except Exception:  # pragma: no cover
    _core, HAS_CORE = None, False
needs_core = pytest.mark.skipif(not HAS_CORE, reason="rebuild the core: _core.run_signals is not in this build")

ROOT = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
SUB = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
REQ1, REQ2 = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
T0 = dt.datetime(2026, 11, 29, 10, 0, tzinfo=dt.timezone.utc)


def _t(m):
    return T0 + dt.timedelta(minutes=m)


def _spend(usd, n):
    s = sp.empty()
    s.update({"cost_usd": usd, "requests": n, "billed_requests": n})
    return s


def fixture() -> dict:
    """A run with a subagent: the cc_runs counters, the per-(run, turn) spend, trace pairs, guard firings."""
    family = [{"run_id": ROOT, "warned": 3, "blocked": 1, "compression_tokens_saved": 700},
              {"run_id": SUB, "warned": 1, "blocked": 0, "compression_tokens_saved": 300}]
    return dict(
        family=family,
        turn_meta=[(1, _t(0), _t(5), 1), (2, _t(10), _t(15), 2)],
        cost={f"{ROOT}|1": _spend(1.5, 3), f"{ROOT}|2": _spend(0.5, 1), f"{SUB}|2": _spend(2.0, 4)},
        saved=[(ROOT, 1, 600), (ROOT, 2, 100), (SUB, 2, 250)],            # 50 tokens of the SUB are not on a turn
        # the trace holds 4 distinct (request, action) pairs; the counters say 5: one request has no trace rows
        safety=[(ROOT, 1, "warned", 2), (ROOT, 2, "blocked", 1), (SUB, 2, "warned", 1)],
        guard=(3, 1, [(ROOT, REQ1, "warn", 2), (ROOT, REQ2, "block", 1), (SUB, None, "warn", 1)], {REQ1: 1, REQ2: 2}),
        quality=[(ROOT, 1, 1.5, 2), (SUB, 2, 0.5, 1)],
        coverage=[(ROOT, 1, 3, 3, 3, 3, 3), (ROOT, 2, 1, 0, 1, 1, 0), (SUB, 2, 4, 0, 0, 4, 0)],
        incidents=[(7, ROOT, "confirmed", _t(2).timestamp(), _t(12).timestamp())],
    )


def build(**over):
    f = {**fixture(), **over}
    return rs.build_input(ROOT, f["family"], f["turn_meta"], cost=f["cost"], saved=f["saved"], safety=f["safety"],
                          guard=f["guard"], quality=f["quality"], coverage=f["coverage"], incidents=f["incidents"])


def node(out, nid):
    return next(n for n in out["nodes"] if n["id"] == nid)


# -- shaping (no core) --
def test_unreadable_sources_are_missing_not_zero():
    inp = build(cost=None, safety=None, guard=None, quality=None, coverage=None, incidents=None)
    for k in ("cost", "safety", "enforcement", "quality", "coverage"):
        assert inp[k] == {"missing": True}
    assert inp["incidents"] is None


def test_headlines_are_the_runs_list_figures():
    inp = build()
    assert inp["safety"]["total"] == {"warned": 4.0, "blocked": 1.0}          # cc_runs warned / blocked over the family
    assert inp["safety"]["run_totals"][SUB] == {"warned": 1.0, "blocked": 0.0}
    assert inp["enforcement"]["total"] == {"warned": 3.0, "blocked": 1.0}     # ALIAS_COUNTS_SQL
    assert inp["cost"]["total"]["saved"] == 1000.0                            # total_compression_tokens_saved
    assert inp["cost"]["total"]["usd"] == pytest.approx(4.0)


def test_cost_cells_sum_to_the_run_pages_spend():
    life = sp.merge(fixture()["cost"].values())
    inp = build()
    assert inp["cost"]["total"]["usd"] == pytest.approx(life["cost_usd"])
    assert sum(c["usd"] for c in inp["cost"]["cells"] if c.get("turn") == 2 and "usd" in c) == pytest.approx(2.5)


def test_request_without_a_trace_turn_stays_unattributed():
    cells = build()["enforcement"]["cells"]
    assert {"run": SUB, "turn": None, "warned": 1.0} in cells
    assert sum(c.get("warned", 0) + c.get("blocked", 0) for c in cells) == 4.0


def test_pairs_the_trace_counts_equal_the_warnings_tab_matched_number():
    matched = sum(c.get("warned", 0) + c.get("blocked", 0) for c in build()["safety"]["cells"])
    w = build_warnings(ROOT, {"warnings": 5, "guard_warnings": 3, "guard_blocks": 1}, [], int(matched), [], [])
    # the Warnings tab's own remainder is the signals' unattributed remainder: headline 5 - matched 4
    assert w["ungrouped"]["warnings"] == 5 - matched == 1


# -- route (fake DB; the roll-up is not involved) --
class FakeDB:
    def __init__(self, fail=False):
        self.fail = fail

    def reap_stale_spans(self, *a, **k):
        return 0

    def query_run_signals(self, run_id):
        if self.fail:
            raise RuntimeError("down")
        return None if run_id.startswith("0000") else {"run_id": run_id, "nodes": [], "reconciliation": {}, "definitions": {}}

    def query_run_incidents(self, run_id):
        return None if run_id.startswith("0000") else {"run_id": run_id, "incidents": [], "truncated": False}

    def query_run_injection(self, run_id):
        return None if run_id.startswith("0000") else {"run_id": run_id, "total": 0, "newest": [], "by_class": {}}


def _client(monkeypatch, db):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_signals_route_is_read_permission_run_scope(monkeypatch):
    assert access.ROUTE_PERMISSIONS[("GET", "/api/runs/{run_id}/signals")] == "read"
    assert scope.ROUTE_SCOPES[("GET", "/api/runs/{run_id}/signals")] == scope.RUN
    c = _client(monkeypatch, FakeDB())
    assert c.get(f"/api/runs/{ROOT}/signals").json()["run_id"] == ROOT
    assert c.get("/api/runs/not-a-uuid/signals").status_code == 400
    assert c.get("/api/runs/00000000-0000-4000-8000-000000000000/signals").status_code == 404


def test_run_incidents_route_is_read_permission_run_scope(monkeypatch):
    assert access.ROUTE_PERMISSIONS[("GET", "/api/runs/{run_id}/incidents")] == "read"
    assert scope.ROUTE_SCOPES[("GET", "/api/runs/{run_id}/incidents")] == scope.RUN
    c = _client(monkeypatch, FakeDB())
    assert c.get(f"/api/runs/{ROOT}/incidents").json()["incidents"] == []
    assert c.get("/api/runs/not-a-uuid/incidents").status_code == 400
    assert c.get("/api/runs/00000000-0000-4000-8000-000000000000/incidents").status_code == 404


def test_run_injection_route_is_read_permission_run_scope(monkeypatch):
    assert access.ROUTE_PERMISSIONS[("GET", "/api/runs/{run_id}/injection")] == "read"
    assert scope.ROUTE_SCOPES[("GET", "/api/runs/{run_id}/injection")] == scope.RUN
    c = _client(monkeypatch, FakeDB())
    assert c.get(f"/api/runs/{ROOT}/injection").json()["total"] == 0
    assert c.get("/api/runs/not-a-uuid/injection").status_code == 400
    assert c.get("/api/runs/00000000-0000-4000-8000-000000000000/injection").status_code == 404


def test_injection_events_sql_never_selects_matched_text():
    from context_compiler.dashboard import server
    sql = server.RUN_INJECTION_EVENTS_SQL.lower()
    assert "detail" not in sql and "matched" not in sql


def test_signals_route_failure_is_an_error_status_not_a_crash(monkeypatch):
    c = _client(monkeypatch, FakeDB(fail=True))
    assert c.get(f"/api/runs/{ROOT}/signals").status_code >= 500


# -- reconciliation with the real core --
@needs_core
def test_every_figure_matches_the_existing_pages():
    out = rs.compute(build())
    agent, t1, t2 = node(out, "agent"), node(out, "turn:1"), node(out, "turn:2")
    # Safety: agent = Runs list Warnings (cc_runs warned + blocked over the family); turns = the trace's pairs
    assert agent["signals"]["safety"]["value"] == 5
    assert (t1["signals"]["safety"]["value"], t2["signals"]["safety"]["value"]) == (2, 2)
    assert node(out, "unattributed:turns")["signals"]["safety"]["value"] == 1       # = Warnings tab `ungrouped.warnings`
    assert node(out, f"run:{SUB}")["signals"]["safety"]["value"] == 1
    # Enforcement: agent = Guard column; turns by the firing's request turn; the request-less firing is the remainder
    assert agent["signals"]["enforcement"]["value"] == 4
    assert (t1["signals"]["enforcement"]["value"], t2["signals"]["enforcement"]["value"]) == (2, 1)
    assert node(out, "unattributed:turns")["signals"]["enforcement"]["value"] == 1
    # Cost: agent = lifetime spend; turn = the run page's turn row
    assert agent["signals"]["cost"]["value"] == pytest.approx(4.0)
    assert t2["signals"]["cost"]["value"] == pytest.approx(2.5)
    assert agent["signals"]["cost"]["parts"]["saved_tokens"] == 1000
    assert node(out, "unattributed:turns")["signals"]["cost"]["parts"]["saved_tokens"] == 50
    for name in ("safety", "enforcement", "cost"):
        r = out["reconciliation"][name]
        assert r["exact_by_turn"] and r["exact_by_run"], (name, r)
        assert r["turn_sum"] + r["turn_unattributed"] == pytest.approx(r["total"])
        assert r["run_sum"] + r["run_unattributed"] == pytest.approx(r["total"])


@needs_core
def test_a_divergence_is_reported_not_hidden():
    # the trace claims more safety pairs than the counters hold: the partition must say it is not exact
    fam = [{**fixture()["family"][0], "warned": 0, "blocked": 0}, {**fixture()["family"][1], "warned": 0}]
    r = rs.compute(build(family=fam))["reconciliation"]["safety"]
    assert not r["exact_by_turn"] and r["note"]


@needs_core
def test_failing_source_gives_chips_without_data():
    out = rs.compute(build(safety=None, incidents=None))
    assert not node(out, "agent")["signals"]["safety"]["has_data"]
    assert not node(out, "agent")["signals"]["incident"]["has_data"]
    assert node(out, "agent")["signals"]["cost"]["has_data"]
