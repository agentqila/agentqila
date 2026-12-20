"""The catalogue SQL (metric_sql) on a scratch Postgres: every metric and dimension the Rust matrix offers runs, and the
catalogue value equals what the existing Overview tile shows for the same window (`test_existing_tile_value_unchanged`)."""
from __future__ import annotations

from datetime import timedelta

import pytest

from _widget_seed import requires_postgres, seeded

pytest.importorskip("fastapi")
from context_compiler import metric_defs, metric_sql  # noqa: E402
from context_compiler.dashboard import server as srv  # noqa: E402

pytestmark = requires_postgres


@pytest.fixture(scope="module")
def world():
    with seeded() as (dsn, ids):
        yield dsn, ids


def value(conn, ids, metric, dimension="none", filters=None, **kw):
    p = metric_sql.plan(metric, dimension, filters, unpriced=_unpriced(conn), **kw)
    params = {"since": ids["since"], "until": ids["now"] + timedelta(minutes=1)}
    for dim, vals in (filters or {}).items():
        params[f"f_{dim}"] = list(vals)
    return metric_sql.run(conn, p, params)


def _unpriced(conn):
    from context_compiler import spend as sp
    return sp.has_unpriced(conn)


def one(rows):
    assert len(rows) == 1, rows
    return rows[0]["value"]


def test_every_metric_and_dimension_the_matrix_offers_runs(world):
    import psycopg
    dsn, ids = world
    with psycopg.connect(dsn) as c:
        for key, d in metric_defs.definitions().items():
            if key == "budget_metered":
                continue  # the ledger takes a period, see below
            for dim in d["dimensions"]:
                rows = value(c, ids, key, dim)
                assert isinstance(rows, list), (key, dim)
            for f in d["filters"]:
                value(c, ids, key, "none", {f: ["zz"]})
        p = metric_sql.plan("budget_metered", "workspace")
        assert c.execute(p["sql"], {"period": "2026-11"}).fetchall() == []


def test_new_metric_values_on_the_seed(world):
    import psycopg
    dsn, ids = world
    with psycopg.connect(dsn) as c:
        assert one(value(c, ids, "runs")) == 3
        assert one(value(c, ids, "failed_runs")) == 2
        assert one(value(c, ids, "blocked")) == 7
        assert one(value(c, ids, "requests")) == 8
        assert one(value(c, ids, "unattributed_calls")) == 2
        assert one(value(c, ids, "tokens_saved")) == 160          # the guard-blocked request saved nothing
        assert one(value(c, ids, "compression_savings_usd")) == pytest.approx(0.85)
        assert one(value(c, ids, "guard_warnings")) == 1
        assert one(value(c, ids, "pipeline_errors")) == 2         # one with a run, one without
        assert 0 <= one(value(c, ids, "cache_hit_rate")) <= 1
        # cache writes cost more than plain input, so with no reads the saving is slightly negative (as the Cost view)
        assert one(value(c, ids, "cache_savings_usd")) < 0
        assert one(value(c, ids, "latency_p95_ms")) > 0
        # a split: runs by workspace (the unattributed root is ws_default), by day
        by_ws = {r["key"]: r["value"] for r in value(c, ids, "runs", "workspace")}
        assert by_ws == {ids["workspace"]: 2, "ws_default": 1}
        assert sum(r["value"] for r in value(c, ids, "runs", "day")) == 3
        # a filter narrows: only the finance workspace's runs
        assert one(value(c, ids, "runs", "none", {"workspace": [ids["workspace"]]})) == 2
        # the family roll-up follows the root: blocked of workspace Finance = a (1) + its child (3) + b (2)
        assert one(value(c, ids, "blocked", "none", {"workspace": [ids["workspace"]]})) == 6


def test_existing_tile_value_unchanged(world):
    """The Overview tiles that now read their expression from the catalogue show what the catalogue query returns."""
    import psycopg
    dsn, ids = world
    ov = srv._DashboardDB(dsn).query_overview(ids["since"])
    with psycopg.connect(dsn) as c:
        assert one(value(c, ids, "pipeline_errors")) == ov["observability"]["errors"] == 2
        assert one(value(c, ids, "latency_p95_ms")) == ov["observability"]["p95_ms"]
        assert one(value(c, ids, "unattributed_calls")) == ov["unattributed"]["llm_calls"] == 2
        assert one(value(c, ids, "requests")) == ov["spend"]["requests"]
        assert one(value(c, ids, "spend")) == pytest.approx(ov["spend"]["cost"])
        assert one(value(c, ids, "cache_savings_usd")) == pytest.approx(ov["spend"]["cache_savings"])
        assert one(value(c, ids, "cache_hit_rate")) == pytest.approx(ov["cache"]["hit_rate"])
        assert one(value(c, ids, "tokens_saved")) == ov["compression"]["tokens_saved"]
        assert one(value(c, ids, "guard_warnings")) == ov["safety"]["warned"]
        assert one(value(c, ids, "failed_runs")) == ov["safety"]["failed_runs"]
        assert one(value(c, ids, "blocked")) == ov["safety"]["blocked"]
        assert one(value(c, ids, "runs")) == ov["runs"]["count"]
