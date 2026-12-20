"""The widget query (widgets_api.query) on a scratch Postgres: a spec in, rows out; never an empty body for a failure;
the caller's scope limits the rows; the SQL uses the root window and no per-span ancestry."""
from __future__ import annotations

from datetime import timedelta

import pytest

from _widget_seed import requires_postgres, seeded

pytest.importorskip("fastapi")
from context_compiler import metric_sql, widgets_api as wa  # noqa: E402
from context_compiler.dashboard import server as srv  # noqa: E402

pytestmark = requires_postgres


@pytest.fixture(scope="module")
def world():
    with seeded() as (dsn, ids):
        yield srv._DashboardDB(dsn), ids


def window(ids):
    return {"since": ids["since"].isoformat(), "until": (ids["now"] + timedelta(minutes=1)).isoformat()}


def ask(db, ids, spec, extra=None, f=None, now=None, **kw):
    body = {"spec": spec, "filter": {**window(ids), **(extra or {})}}
    return wa.query(db, body, f, now or ids["now"], **kw)


def test_a_stat_returns_the_catalogue_value_and_its_definition(world):
    db, ids = world
    status, p = ask(db, ids, {"id": "a", "kind": "stat", "metric": "runs"})
    assert status == 200 and p["error"] is None and p["empty"] is False
    assert p["rows"] == [{"key": "", "value": 3}]
    assert p["metric"]["key"] == "runs" and p["metric"]["value_kind"] == "number" and "label" in p["metric"]
    assert p["as_of"] and p["window"]["since"]


def test_subs_compare_trend_and_breakdown(world):
    db, ids = world
    status, p = ask(db, ids, {"id": "a", "kind": "stat", "metric": "runs", "subs": ["failed_runs", "requests"],
                              "compare": "previous_window", "trend": True})
    assert status == 200
    assert p["subs"]["failed_runs"]["value"] == 2 and p["subs"]["requests"]["value"] == 8
    assert p["previous"] == [{"key": "", "value": 1}], "the 30 days before the window hold the run from 40 days ago"
    assert sum(r["value"] for r in p["trend"]) == 3 and all(len(r["key"]) == 10 for r in p["trend"])
    status, p = ask(db, ids, {"id": "b", "kind": "series", "metric": "spend", "dimension": "day", "chart_type": "stacked_bar",
                              "breakdown": "model"})
    assert status == 200 and p["rows"] and all({"key", "series", "value"} <= set(r) for r in p["rows"])
    assert {r["series"] for r in p["rows"]} == {"claude-opus-5-5", "claude-sonnet-5-5"}
    status, p = ask(db, ids, {"id": "c", "kind": "bar", "metric": "tokens_saved", "dimension": "agent", "chart_type": "bar"})
    assert status == 200 and sum(r["value"] for r in p["rows"]) == 160


def test_the_runs_table_and_pinned_month(world):
    db, ids = world
    status, p = ask(db, ids, {"id": "t", "kind": "table", "source": "runs", "limit": 2, "sort": "cost_desc"})
    assert status == 200 and len(p["rows"]) == 2 and "run_id" in p["rows"][0]
    status, p = ask(db, ids, {"id": "m", "kind": "stat", "metric": "spend", "window": "month"}, extra={"window": "24h"})
    assert status == 200 and p["window"]["pinned"] == "month" and p["window"]["since"].startswith(f"{ids['now'].year}-{ids['now'].month:02d}-01")


def test_empty_window_is_empty_not_an_error(world):
    db, ids = world
    far = {"since": "2001-01-01T00:00:00+00:00", "until": "2001-02-01T00:00:00+00:00"}
    status, p = wa.query(db, {"spec": {"id": "a", "kind": "stat", "metric": "runs"}, "filter": far}, None, ids["now"])
    assert status == 200 and p["error"] is None and p["rows"] == [] and p["empty"] is True


def test_timeout_returns_error_not_empty(world, monkeypatch):
    db, ids = world
    monkeypatch.setattr(wa, "STATEMENT_TIMEOUT_MS", 50)
    real = metric_sql.plan

    def slow(*a, **k):
        p = real(*a, **k)
        return {**p, "sql": "SELECT '' AS key, 1 FROM pg_sleep(3)", "kind": "rows", "names": []}
    monkeypatch.setattr(metric_sql, "plan", slow)
    status, p = ask(db, ids, {"id": "a", "kind": "stat", "metric": "runs"})
    assert status == 200 and p["error"]["code"] == "timeout" and "stopped" in p["error"]["message"]
    assert p["rows"] == [] and p["empty"] is False, "a timeout is not the 'needs data' state"
    # the connection is usable again afterwards
    monkeypatch.setattr(metric_sql, "plan", real)
    monkeypatch.setattr(wa, "STATEMENT_TIMEOUT_MS", 15000)
    assert ask(db, ids, {"id": "a", "kind": "stat", "metric": "runs"})[1]["rows"][0]["value"] == 3


def test_a_failing_query_reports_query_failed(world, monkeypatch):
    db, ids = world
    real = metric_sql.plan
    monkeypatch.setattr(metric_sql, "plan", lambda *a, **k: {**real(*a, **k), "sql": "SELECT nope FROM no_such_table", "kind": "rows"})
    status, p = ask(db, ids, {"id": "a", "kind": "stat", "metric": "runs"})
    assert status == 200 and p["error"]["code"] == "query_failed" and p["rows"] == [] and p["empty"] is False
    assert "no_such_table" not in str(p), "the SQL error text is logged, never shown"


def test_scope_filter_applied(world):
    db, ids = world
    mine = {"workspace": ids["workspace"], "namespaces": ["ns_unassigned"], "org_wide": False}
    spec = {"id": "a", "kind": "stat", "metric": "runs"}
    # the caller's own run set: only the Finance runs (a, b), not the unattributed ws_default one
    status, p = ask(db, ids, spec, f=mine)
    assert status == 200 and p["rows"][0]["value"] == 2
    # naming another workspace is refused: a refusal and no rows, never that workspace's numbers
    status, p = ask(db, ids, spec, extra={"workspace": ["ws_default"]}, f=mine)
    assert status == 403 and p["error"] == "workspace_not_in_scope" and "rows" not in p
    status, p = ask(db, ids, {**spec, "filter": {"workspace": ["ws_default"]}}, f=mine)
    assert status == 403
    # a caller who resolved nothing sees nothing (never everything)
    status, p = ask(db, ids, spec, f={"workspace": "ws_none", "namespaces": [], "org_wide": False})
    assert status == 200 and p["rows"] == [] and p["empty"] is True
    # usage figures are limited to the run set too: the unattributed calls and ws_default usage are not Finance's
    status, p = ask(db, ids, {"id": "u", "kind": "stat", "metric": "requests"}, f=mine)
    assert status == 200 and p["rows"][0]["value"] == 5


def test_global_filters_and_what_cannot_be_filtered(world):
    db, ids = world
    status, p = ask(db, ids, {"id": "a", "kind": "stat", "metric": "runs"}, extra={"workspace": [ids["workspace"]], "agent": ["x"]})
    assert status == 200 and p["rows"][0]["value"] == 2 and p["ignored_filters"] == ["agent"], "an unfiltered axis is reported"
    status, p = ask(db, ids, {"id": "a", "kind": "stat", "metric": "requests"}, extra={"agent": ["agent"]})
    assert status == 200 and p["rows"][0]["value"] == 8 and p["ignored_filters"] == []
    status, p = ask(db, ids, {"id": "a", "kind": "stat", "metric": "requests"}, extra={"agent": ["nobody"]})
    assert status == 200 and p["rows"] == [] and p["empty"] is True
    status, p = ask(db, ids, {"id": "a", "kind": "stat", "metric": "runs"}, extra={"workspace": "ws_x"})
    assert status == 422 and p["error"] == "invalid_filter"


def test_invalid_input_is_refused_with_readable_messages(world):
    db, ids = world
    assert ask(db, ids, {"id": "a", "kind": "stat", "metric": "nope"})[0] == 422
    status, p = ask(db, ids, {"id": "a", "kind": "bar", "metric": "runs", "dimension": "model", "chart_type": "bar"})
    assert status == 422 and "cannot be split by model" in p["message"] and p["errors"]
    assert wa.query(db, {"nope": 1}, None)[0] == 422 and wa.query(db, [], None)[0] == 422
    assert wa.query(db, {"spec": {"id": "a", "kind": "stat", "metric": "runs"}, "extra": 1}, None)[0] == 422
    status, p = wa.query(db, {"spec": {"id": "a", "kind": "stat", "metric": "runs"}, "filter": {"window": "9d"}}, None, ids["now"])
    assert status == 422 and p["error"] == "invalid_window"
    status, p = wa.query(db, {"spec": {"id": "a", "kind": "stat", "metric": "runs"}, "filter": {"since": "x", "until": "y"}}, None, ids["now"])
    assert status == 422


def test_no_per_span_ancestry_subquery():
    for scoped in (False, True):
        for key, d in __import__("context_compiler.metric_defs", fromlist=["x"]).definitions().items():
            for dim in d["dimensions"]:
                sql = metric_sql.plan(key, dim, scoped=scoped)["sql"].lower()
                assert "recursive" not in sql and "ancest" not in sql, (key, dim, scoped)
                if "cc_runs rt" in sql:
                    assert "rt.parent_run_id is null and rt.started_at >= %(since)s" in sql


def test_errors_are_not_cached_and_answers_are_(world):
    db, ids = world
    calls = []

    def cache(route, query, ttl, compute, f=None):
        calls.append(route)
        return compute()
    body = {"spec": {"id": "a", "kind": "stat", "metric": "runs"}, "filter": {"window": "30d"}}
    s1, p1 = wa.query(db, body, None, ids["now"], cache=cache)
    assert s1 == 200 and calls == ["/api/widgets/query"] and p1["rows"][0]["value"] == 3
    # an explicit since/until (an exact window) bypasses the bucketed cache
    ask(db, ids, {"id": "a", "kind": "stat", "metric": "runs"}, cache=cache)
    assert calls == ["/api/widgets/query"]


def test_csv_of_an_answer(world):
    db, ids = world
    _, p = ask(db, ids, {"id": "b", "kind": "series", "metric": "runs", "dimension": "day", "chart_type": "bar"})
    text = wa.to_csv(p)
    assert text.splitlines()[0] == "key,value" and text.splitlines()[1].endswith(",3")
    _, p = ask(db, ids, {"id": "b", "kind": "series", "metric": "spend", "dimension": "day", "chart_type": "stacked_bar", "breakdown": "model"})
    assert wa.to_csv(p).splitlines()[0] == "key,series,value"
    _, p = ask(db, ids, {"id": "t", "kind": "table", "source": "runs", "limit": 3})
    assert "run_id" in wa.to_csv(p).splitlines()[0]
    assert wa._cell("=cmd|' /C calc'!A0").startswith("'") and wa._cell("plain") == "plain"


def test_every_advertised_dimension_and_filter_produces_executable_sql(world):
    """The schema never over-promises: each (metric, dimension), (metric, filter) and (metric, dimension, breakdown) the
    Rust matrix offers builds SQL that runs on the database (unscoped and scoped) and uses no recursive or per-span ancestry
    query. A dimension a metric cannot compute must be removed from the Rust matrix, not left to fail at run time."""
    from context_compiler import widget_spec
    db, ids = world
    s = widget_spec.schema()
    dims = {d["key"]: d for d in s["dimensions"]}
    scoped_f = {"workspace": ids["workspace"], "namespaces": ["ns_unassigned"], "org_wide": False}
    org_f = {"workspace": "", "namespaces": [], "org_wide": True, "workspaces": [ids["workspace"], "ws_default"]}
    win = wa.resolve_window({"window": "30d"}, {}, ids["now"])
    checked = 0
    with db._pool.connection() as conn:
        for m in s["metrics"]:
            combos = [(d, {}, None) for d in m["dimensions"]]
            combos += [("none", {f: ["x"]}, None) for f in m["filters"]]
            cats = [d for d in m["dimensions"] if not dims[d]["time"] and d != "none"]
            combos += [(t, {}, c) for t in ("day",) if t in m["dimensions"] for c in cats]
            for dim, flt, bd in combos:
                for f in (None, scoped_f, org_f):
                    p = metric_sql.plan(m["key"], dim, flt, f is not None, breakdown=bd,
                                        org=bool(f and f.get("workspaces") is not None), org_wide=bool(f and f["org_wide"]))
                    low = p["sql"].lower()
                    assert "recursive" not in low, (m["key"], dim, flt, bd)
                    params = wa._params(win, win["since"], win["until"], flt, f)
                    try:
                        metric_sql.run(conn, p, params)
                    except Exception as e:  # noqa: BLE001
                        pytest.fail(f"{m['key']} by {dim} filter {list(flt)} breakdown {bd} (scoped={f is not None}): {e}")
                    finally:
                        conn.rollback()
                    checked += 1
    assert checked > 300
    # the schema lists what the SQL can compute, and nothing the builder refuses
    for m in s["metrics"]:
        for d in dims:
            if d not in m["dimensions"]:
                with pytest.raises(metric_sql.UnsupportedMetric):
                    metric_sql.plan(m["key"], d)
        for f in ("workspace", "application", "agent", "model", "client", "namespace"):
            if f not in m["filters"]:
                with pytest.raises(metric_sql.UnsupportedMetric):
                    metric_sql.plan(m["key"], "none", {f: ["x"]})
