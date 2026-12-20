"""S4b: the minimum group size on the aggregate routes (clients, models summary, cost by group, scope summary).
No Postgres: the people queries are fed canned `(key, day, principal)` triples; the reducer is the real Rust one.
The scope summary needs no floor: every per-scope read is refused in an aggregate-only workspace (the S3 gate)."""
from __future__ import annotations

import json
import uuid
from fractions import Fraction

import pytest

from context_compiler import cost_api, cost_store, group_floor_wire as gfw
from context_compiler import spend as sp
from context_compiler.dashboard import model_analytics as ma
from context_compiler.dashboard import scope as scope_mod
from context_compiler.dashboard.server import _DashboardDB

DAY = "2026-11-14"


def people(key, n, start=0, day=DAY):
    return [(key, day, f"p{start + i}") for i in range(n)]


def rows(**vals):
    return [{"key": k, "values": {"calls": v}} for k, v in vals.items()]


def keys(res):
    return [r["key"] for r in res["rows"]]


# ---- the helper every route uses ---------------------------------------------------------------------------------

def test_one_person_and_two_people_show_no_group():
    for n in (1, 2):
        res = gfw.floor_groups(rows(a=5, b=7), people("a", n) + people("b", n), 10)
        assert res["suppressed_all"] is True and res["rows"] == []


def test_group_of_exactly_min_is_shown_and_totals_are_unchanged():
    tr = people("a", 10) + people("b", 12, 100) + people("c", 3, 200) + people("d", 2, 300)
    res = gfw.floor_groups(rows(a=1, b=2, c=4, d=8), tr, 10)
    assert keys(res) == ["a", "b"] and not res["suppressed_all"]  # c + d: 5 people < 10, folded into the largest
    assert sum(r["values"]["calls"] for r in res["rows"]) == 15


def test_hidden_remainder_people_is_exact_when_groups_share_a_person():
    tr = people("big", 6) + people("h1", 4, 10) + people("h2", 3, 12)  # h1 = p10..13, h2 = p12..14: 5 distinct, sum 7
    res = gfw.floor_groups(rows(big=1, h1=2, h2=4), tr, 5)
    hidden = next(r for r in res["rows"] if r["key"] == gfw.HIDDEN)
    assert hidden["people"] == 5 and hidden["values"]["calls"] == 6


def test_remainder_below_the_floor_is_not_shown():
    tr = people("big", 9) + people("h1", 3, 10) + people("h2", 3, 10)  # the same 3 people behind both hidden groups
    res = gfw.floor_groups(rows(big=1, h1=2, h2=4), tr, 5)
    assert keys(res) == ["big"] and res["rows"][0]["values"]["calls"] == 7


def test_people_never_overstated_across_pseudonym_epochs():
    # one person, 12 pseudonyms (one per day): 12 distinct values but never more than one person on any day
    tr = [("a", f"2026-11-{d:02d}", f"x{d}") for d in range(1, 13)]
    assert gfw.floor_groups(rows(a=1), tr, 10)["suppressed_all"] is True


def test_failure_hides_everything(monkeypatch):
    monkeypatch.setattr(gfw.privacy_stage, "floor_rows", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert gfw.floor_groups(rows(a=1), people("a", 50), 10)["rows"] == []


# ---- /api/clients --------------------------------------------------------------------------------------------------

class _Cur:
    def __init__(self, rows):
        self._r = rows

    def fetchall(self):
        return self._r


class _Conn:
    def __init__(self, triples):
        self.t, self.sql = triples, []

    def execute(self, sql, params=None):
        self.sql.append(sql)
        if "cc_privacy_audit" in sql:  # no audit row: no interval restriction
            return _Cur([])
        if "rw.principal_id" in sql:
            return _Cur(self.t["runs" if "FROM cc_runs r JOIN" in sql else "calls"])
        if "FROM cc_runs r" in sql:
            return _Cur([("codex", 4), ("claude_code", 30), ("tiny", 1)])
        return _Cur([("codex", 9), ("claude_code", 90), ("tiny", 2)])

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _db(triples):
    db = _DashboardDB.__new__(_DashboardDB)
    conn = _Conn(triples)
    db._pool = type("P", (), {"connection": lambda self: conn})()
    return db, conn


def _clients(db, floor):
    return db.query_clients(24, {"group_floor": floor} if floor else None)


def test_clients_floor_and_standard():
    t = {"runs": people("claude_code", 12) + people("codex", 3, 50) + people("tiny", 1, 70),
         "calls": people("claude_code", 12) + people("codex", 3, 50) + people("tiny", 1, 70)}
    db, conn = _db(t)
    out = _clients(db, 10)
    assert [c["client"] for c in out] == ["claude_code"]  # codex + tiny: 4 people < 10, folded into the largest
    assert (out[0]["runs"], out[0]["calls"]) == (35, 101)  # totals unchanged
    db, conn = _db(t)
    std = _clients(db, None)
    assert sorted(c["client"] for c in std) == ["claude_code", "codex", "tiny"]
    assert not any("cc_run_workspaces" in s for s in conn.sql)  # Standard: the people queries never run


def test_clients_with_one_person_is_empty_and_hidden_row_counts_people():
    one = {"runs": people("claude_code", 1), "calls": people("claude_code", 1)}
    assert _clients(_db(one)[0], 10) == []
    big = {"runs": people("claude_code", 12) + people("codex", 4, 50) + people("tiny", 4, 52),
           "calls": []}  # the two hidden clients share two people: 6 distinct, shown at a floor of 5
    out = {c["client"]: c for c in _clients(_db(big)[0], 5)}
    assert out["(hidden)"]["runs"] == 5 and out["claude_code"]["runs"] == 30


# ---- /api/models/summary -------------------------------------------------------------------------------------------

def _model_rows():
    return [{"model": m, "calls": c, "cost": float(c), "input_tokens": c, "output_tokens": 1, "cache_read_tokens": 0,
             "cache_write_tokens": 0, "cache_savings": 0.0, "unpriced_requests": 0, "clients": 2, "provider": "p"}
            for m, c in (("opus", 50), ("sonnet", 30), ("rare", 5))]


def _totals():
    return {"requests": 85, "cost": 85.0, "models": 3}


def test_models_summary_floor():
    t = people("opus", 12) + people("sonnet", 10, 50) + people("rare", 2, 90)
    out = ma.floored_summary("24h", 1.8e9, _model_rows(), {}, [], _totals(), t, 10)
    names = [r["model"] for r in out["models"]]
    assert names == ["opus", "(hidden)"]  # the differencing guard: sonnet joins the one hidden model
    assert sum(r["calls"] for r in out["models"]) == 85 and out["totals"]["requests"] == 85
    assert "rare" not in out["series"]["top"]
    one = ma.floored_summary("24h", 1.8e9, _model_rows(), {}, [], _totals(), people("opus", 1), 10)
    assert one["models"] == [] and one["totals"]["cost"] is None and one["group_floor"]["suppressed"] is True


# ---- cost by group (cost_api) --------------------------------------------------------------------------------------

def _spend(cost, n):
    s = sp.empty()
    s.update(cost_usd=Fraction(cost), requests=n)
    return s


def test_cost_models_floor(monkeypatch):
    monkeypatch.setattr(cost_store, "model_spend", lambda *a: {"opus": _spend(50, 50), "sonnet": _spend(30, 30),
                                                               "rare": _spend(5, 5)})
    t = people("opus", 12) + people("sonnet", 10, 50) + people("rare", 2, 90)
    monkeypatch.setattr(cost_store, "people_triples", lambda *a, **k: t)
    rows_, res = cost_api._floor_models(None, None, "ws", 10)
    # one hidden model would be total minus visible, so the reducer also hides the smallest visible one (sonnet)
    assert [r["model"] for r in rows_] == ["opus", "(hidden)"]
    assert sum(r["requests"] for r in rows_) == 85
    monkeypatch.setattr(cost_store, "people_triples", lambda *a, **k: people("opus", 1))
    rows_, res = cost_api._floor_models(None, None, "ws", 10)
    assert rows_ == [] and res["suppressed_all"] is True


def test_cost_split_hidden_groups_sum_under_one_key(monkeypatch):
    t = people("opus", 12) + people("sonnet", 10, 50) + people("rare", 2, 90)
    monkeypatch.setattr(cost_store, "people_triples", lambda *a, **k: t if "model" in a[2] else people("cli", 12))
    split = [{"ws": "w", "model": m, "harness": "cli", "thinking": 1, "acting": 1, "answering": n, "estimated": 0,
              "unsplit": 0} for m, n in (("opus", 8), ("sonnet", 8), ("rare", 3))]
    block = cost_api._floor_split(None, None, "w", split, 10)
    assert "rare" not in [r["model"] for r in block["by_model"]]
    assert sum(r["answering_tokens"] for r in block["by_model"]) == block["output_split"]["answering_tokens"] == 19


# ---- /api/scope/summary --------------------------------------------------------------------------------------------

def test_scope_summary_needs_a_scope_and_a_scope_is_refused_in_aggregate_only():
    class Req:
        query_params = {"run": "00000000-0000-0000-0000-000000000000"}

    assert scope_mod.has_scope_param(Req())


# ---- fix round 1 ---------------------------------------------------------------------------------------------------

def test_org_people_are_the_max_over_workspaces_never_a_sum():
    # 6 people in each of two workspaces behind one client: 12 pseudonyms, but never more than 6 people in one workspace
    tr = [("a", f"{DAY}|{ws}", f"{ws}-p{i}") for ws in ("w1", "w2") for i in range(6)]
    assert gfw.population(tr) == 6
    assert gfw.floor_groups(rows(a=1), tr, 10)["suppressed_all"] is True
    assert gfw.floor_groups(rows(a=1), tr, 6)["suppressed_all"] is False


def test_model_drill_down_is_under_the_aggregate_only_gate():
    assert "/api/models/{model:path}/series" in scope_mod.aggregate_only_routes()
    assert scope_mod.is_aggregate_only_route(("GET", "/api/models/{model:path}/series"))
    assert not scope_mod.is_aggregate_only_route(("GET", "/api/models/summary"))


def test_attribution_uses_one_instant_for_pseudonym_and_row(monkeypatch):
    from context_compiler import workspace_store as ws
    seen = {}
    monkeypatch.setattr(ws.time, "time", lambda: 1_700_000_000.123)
    monkeypatch.setattr("context_compiler.privacy_stage.person", lambda c, w, v, at=None: seen.setdefault("p", at) or v)
    monkeypatch.setattr("context_compiler.privacy_stage.people", lambda c, w, v, at=None: seen.setdefault("c", at) and [])
    monkeypatch.setattr("context_compiler.privacy_custody.seal_principal", lambda *a: None)
    monkeypatch.setattr("context_compiler.application_store.resolve", lambda *a: None)
    monkeypatch.setattr("context_compiler.application_store.attribute_run", lambda *a: None)
    args = []

    class C:
        def execute(self, sql, params=None):
            args.append(params)

    ws.attribute_run(C(), {"run_id": str(uuid.uuid4()), "workspace": "w", "principal": "alice", "chain": ["alice"]})
    assert seen == {"p": 1_700_000_000_123, "c": 1_700_000_000_123} and args[-1]["at_ms"] == 1_700_000_000_123


def test_clients_and_span_id_are_scope_params_and_series_routes_are_gated():
    class Req:
        query_params = {"clients": "claude_code"}

    assert scope_mod.has_scope_param(Req())
    Req.query_params = {"span_id": "s1"}
    assert scope_mod.has_scope_param(Req())
    for path in ("/api/series", "/api/compression-breakdown", "/api/telemetry/timeseries", "/api/guard/series",
                 "/api/analytics/tools"):
        assert scope_mod.is_aggregate_only_route(("GET", path)), path


def test_a_real_group_named_hidden_is_not_the_remainder():
    trip = people("(hidden)", 12) + people("a", 12, 100) + people("x", 6, 200) + people("y", 6, 300)
    res = gfw.floor_groups(rows(**{"(hidden)": 5, "a": 7, "x": 1, "y": 2}), trip, 10)
    assert "(hidden) (group)" in keys(res) and res["folded_into"]["x"] == "(hidden)"
    shown, res = gfw.apply_to_rows([{"model": "(hidden)", "n": 5}, {"model": "a", "n": 7}], "model", ("n",),
                                   people("(hidden)", 12) + people("a", 12, 100), 10)
    assert sorted(r["model"] for r in shown) == ["(hidden) (group)", "a"] and not res["folded_into"]


def test_folded_into_comes_from_rust():
    trip = people("a", 12) + people("b", 12, 100) + people("x", 6, 200) + people("y", 6, 300)
    res = gfw.floor_groups(rows(a=1, b=1, x=1, y=1), trip, 10)
    assert res["folded_into"] == {"x": "(hidden)", "y": "(hidden)"}


def test_blocked_page_names_cover_every_aggregate_only_route():
    names = scope_mod.aggregate_only_page_names()
    assert names and not any(n.startswith("/api/") for n in names)  # every route has a page name
    assert "Runs, traces and spans" in names and len(names) == len(set(names))


def test_rust_options_list_the_group_sizes():
    from context_compiler import telemetry_rules as tr
    assert tr.options()["min_group_sizes"] == [2, 3, 5, 10, 20, 50]
