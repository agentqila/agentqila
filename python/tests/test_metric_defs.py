"""The catalogue's Python side (cc_observe::metric_defs): the matrix comes from Rust, the SQL is built from the anchor.
No database: these read the compiled core and the generated text."""
from __future__ import annotations

import pytest

from context_compiler import metric_defs, metric_sql

ALL = list(metric_defs.definitions())
NEW = ["cache_hit_rate", "pipeline_errors", "unattributed_calls", "cache_savings_usd", "compression_savings_usd",
       "latency_p95_ms", "guard_warnings"]


def test_the_catalogue_has_the_seven_original_and_the_seven_new_metrics():
    assert {"runs", "failed_runs", "blocked", "requests", "tokens_saved", "spend", "budget_metered"} <= set(ALL)
    assert set(NEW) <= set(ALL) and len(ALL) == 32


def test_every_metric_carries_the_widget_fields_from_rust():
    for key, d in metric_defs.definitions().items():
        assert d["value_kind"] in ("number", "ratio", "usd"), key
        assert "none" in d["dimensions"] and d["chart_types"] and set(d["filters"]) <= set(d["dimensions"]), key


def test_supported_follows_the_rust_matrix():
    assert metric_defs.supported("spend", "model") and metric_defs.supported("spend", "day", "workspace")
    assert not metric_defs.supported("runs", "model")           # model is a usage-row column only
    assert not metric_defs.supported("pipeline_errors", "workspace")
    assert not metric_defs.supported("unattributed_calls", "workspace")
    assert not metric_defs.supported("spend", "pie")
    assert not metric_defs.supported("nope")
    assert not metric_defs.supported("runs", None, "model")


def test_sql_for_uses_root_window_predicate():
    for key in ("runs", "failed_runs", "blocked"):
        sql = metric_defs.sql_for(key)
        assert metric_defs.root_window_predicate("rt", "%(since)s", "%(until)s") in sql
        _no_ancestry(sql)


def _no_ancestry(sql: str) -> None:
    low = sql.lower()
    assert "recursive" not in low and " up(" not in low and "cc_run_ancest" not in low


def test_no_metric_dimension_builds_a_per_span_ancestry_query():
    for key, d in metric_defs.definitions().items():
        for dim in d["dimensions"]:
            _no_ancestry(metric_sql.plan(key, dim)["sql"])


def test_root_runs_window_sql_is_unchanged_for_existing_callers():
    assert metric_defs.root_runs_window_sql("runs", "%(since)s") == (
        "(SELECT run_id FROM cc_runs  WHERE parent_run_id IS NULL AND started_at >= %(since)s)")
    assert metric_defs.family_in_window_sql("runs").endswith("started_at >= %(since)s)")
    with pytest.raises(ValueError):
        metric_defs.root_runs_window_sql("spend")


def test_every_metric_and_dimension_has_a_builder():
    for key, d in metric_defs.definitions().items():
        for dim in d["dimensions"]:
            p = metric_sql.plan(key, dim)
            assert p["sql"].strip() and p["kind"] in ("rows", "spend", "ratio", "sum", "kappa")


def test_a_dimension_the_catalogue_does_not_offer_is_refused_with_a_message():
    with pytest.raises(metric_sql.UnsupportedMetric, match="cannot be split by model"):
        metric_sql.plan("runs", "model")
    with pytest.raises(metric_sql.UnsupportedMetric, match="cannot be filtered by model"):
        metric_sql.plan("runs", "none", {"model": ["x"]})
    with pytest.raises(metric_sql.UnsupportedMetric, match="unknown metric"):
        metric_sql.plan("nope")


def test_filters_become_parameters_never_text():
    p = metric_sql.plan("spend", "day", {"workspace": ["ws_a'; DROP TABLE x;--"], "model": ["m"]})
    assert "DROP" not in p["sql"] and set(p["names"]) == {"f_workspace", "f_model"}


def test_the_shared_expressions_are_used_by_the_overview_sql():
    from context_compiler.dashboard import server as srv
    assert metric_sql.latency_p95_expr("latency_ms") in srv.OVERVIEW_OBS_LATENCY_SQL
    assert metric_sql.pipeline_errors_expr() in srv.OVERVIEW_OBS_REQUESTS_SQL
    assert metric_sql.pipeline_errors_expr() in srv.OVERVIEW_REQUEST_COUNTS_SQL
