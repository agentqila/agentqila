"""S9 population gate: the workspace-level aggregate routes of an aggregate_only workspace with fewer distinct people
than min_group_size are blanked (dashboard tiles) or 403 `aggregate_only_population` (analytics). Custodians exempt;
other modes untouched; any counting error is below the minimum."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres
from test_workspace_scope import ws_world  # noqa: F401
from test_aggregate_only import _get, _prof, _set

from context_compiler import population_gate as pg
from context_compiler.dashboard import scope as scope_mod


def test_blank_keeps_the_shape_and_removes_every_figure():
    out = pg.blank_body({"total": 12, "rate": 0.5, "name": "client-a", "rows": [{"x": 1}], "nested": {"n": 3},
                         "read_only": True})
    assert out == {"total": None, "rate": None, "name": None, "rows": [], "nested": {"n": None}, "read_only": True,
                   "population_floor": {"blanked": True, "reason": "aggregate_only_population"}}


def test_the_floor_decision_is_the_rust_reducer():
    assert pg.below_floor(4, 5) and not pg.below_floor(5, 5) and not pg.below_floor(9, 5)
    assert pg.below_floor(0, 2)


def test_families_and_fail_closed():
    assert pg.family(("GET", "/api/stats")) == "blank" and pg.family(("GET", "/api/moderation")) == "deny"
    assert pg.family(("POST", "/api/stats")) is None and pg.family(("GET", "/api/runs")) is None
    pg._reset_for_tests()
    assert pg.is_below(lambda: None, "w1") is True

    def boom():
        raise RuntimeError("db down")
    assert pg.is_below(boom, "w1") is True


def _people(w, ws, n):
    """The first n runs of `ws` get distinct principals, the rest none."""
    import psycopg
    with psycopg.connect(w.dsn) as c:
        ids = [r[0] for r in c.execute("SELECT run_id FROM cc_run_workspaces WHERE workspace_id = %s ORDER BY run_id",
                                       (ws,)).fetchall()]
        for i, rid in enumerate(ids):
            c.execute("UPDATE cc_run_workspaces SET principal_id = %s, attributed_at = now() WHERE run_id = %s",
                      (f"p{i}" if i < n else None, rid))
        c.commit()
    pg._reset_for_tests()
    return len(ids)


def _min(mode, size):
    p = _prof(mode)
    p["min_group_size"] = size
    return p


@requires_postgres
@pytest.mark.parametrize("size,below", [(5, True), (3, False), (2, False)], ids=["below", "at", "above"])
def test_below_at_and_above_the_floor(ws_world, size, below):  # noqa: F811
    w = ws_world
    assert _people(w, w.ws_fin, 3) >= 3
    _set(w, w.ws_fin, _min("aggregate_only", size))
    r = _get(w, "/api/stats", w.ws_fin)
    assert r.status_code == 200
    assert ("population_floor" in r.json()) is below
    r = _get(w, "/api/moderation", w.ws_fin)
    assert (r.status_code == 403 and r.json() == {"error": "aggregate_only_population"}) is below


@requires_postgres
def test_other_modes_are_untouched_and_custodians_are_exempt(ws_world, monkeypatch):  # noqa: F811
    w = ws_world
    _people(w, w.ws_fin, 1)
    _set(w, w.ws_fin, _min("pseudonymised_controlled", 5))
    assert "population_floor" not in _get(w, "/api/stats", w.ws_fin).json()
    assert _get(w, "/api/moderation", w.ws_fin).status_code != 403
    _set(w, w.ws_fin, _min("aggregate_only", 5))
    assert "population_floor" in _get(w, "/api/stats", w.ws_fin).json()
    assert "population_floor" not in _get(w, "/api/stats", w.ws_sup).json()  # another workspace: standard
    monkeypatch.setattr(scope_mod, "is_custodian", lambda request, workspace: True)
    assert "population_floor" not in _get(w, "/api/stats", w.ws_fin).json()


@requires_postgres
def test_a_counting_error_fails_closed(ws_world, monkeypatch):  # noqa: F811
    w = ws_world
    _people(w, w.ws_fin, 3)
    _set(w, w.ws_fin, _min("aggregate_only", 2))

    def boom(conn, ws):
        raise RuntimeError("x")
    monkeypatch.setattr(pg, "count_people", boom)
    pg._reset_for_tests()
    assert _get(w, "/api/rules/firings", w.ws_fin).json() == {"error": "aggregate_only_population"}
