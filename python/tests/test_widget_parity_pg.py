"""Widget parity: a widget shows the same number as the existing view of that figure for the same window and scope.

One seeded scratch database (roots, a sub-agent run, an unattributed run, usage with and without runs, blocked and
failed steps, an out-of-window run). Each figure is read through the widget query (`widgets_api.query`, the same code
the dashboard route runs) and compared with the Overview tile, the Control Tower figure and the Cost page total. A
mismatch is fixed in the catalogue SQL, never by loosening a test.

There is no exception any more (design 15, call 13): the Control Tower's "Saved by compression" tile reads the same
per-request facts over the same range as the Overview and the widget."""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from _widget_seed import requires_postgres, seeded

pytest.importorskip("fastapi")
from context_compiler import cost_api, monitoring, widgets_api as wa  # noqa: E402
from context_compiler.dashboard import server as srv  # noqa: E402

pytestmark = requires_postgres


@pytest.fixture(scope="module")
def world():
    import psycopg
    with seeded() as (dsn, ids):
        with psycopg.connect(dsn) as c:
            # the lifetime counters the Control Tower's old savings tile read: only the root runs, not the window facts
            c.execute("UPDATE cc_runs SET compression_tokens_saved = 40, compression_usd_saved = 0.2 WHERE run_id = %s", (ids["a"],))
            # previous window: the root run is clean, its sub-agent failed and was blocked (the family figure counts it,
            # a root-only count does not); current window: a side call (a child no tool call started) of run b
            c.execute("UPDATE cc_runs SET errors = 0 WHERE run_id = %s", (ids["old"],))
            for rid, parent, tool, started, errors, blocked in (
                    (str(uuid.uuid4()), ids["old"], "toolu_old", ids["now"] - timedelta(days=40, minutes=-1), 1, 4),
                    (str(uuid.uuid4()), ids["b"], "", ids["now"] - timedelta(hours=4, minutes=-1), 0, 0)):
                c.execute("""INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, title, model, started_at, ended_at, requests,
                             errors, blocked, cost_usd) VALUES (%s, %s, %s, 't', 'm', %s, %s, 0, %s, %s, 0)""",
                          (rid, parent, tool, started, started + timedelta(minutes=1), errors, blocked))
            c.commit()
        db = srv._DashboardDB(dsn)
        yield dsn, db, ids, db.query_overview(ids["since"])


def value(db, ids, metric, **spec):
    status, p = wa.query(db, {"spec": {"id": "w", "kind": "stat", "metric": metric, **spec},
                              "filter": {"since": ids["since"].isoformat(), "until": (ids["now"] + timedelta(minutes=1)).isoformat()}},
                         None, ids["now"])
    assert status == 200 and p["error"] is None, p
    assert len(p["rows"]) == 1, p["rows"]
    return p["rows"][0]["value"]


#: widget metric -> how the Overview tile reaches the same figure
OVERVIEW = {
    "runs": lambda ov: ov["runs"]["count"],
    "failed_runs": lambda ov: ov["safety"]["failed_runs"],
    "blocked": lambda ov: ov["safety"]["blocked"],
    "requests": lambda ov: ov["spend"]["requests"],
    "tokens_saved": lambda ov: ov["compression"]["tokens_saved"],
    "spend": lambda ov: ov["spend"]["cost"],
    "cache_hit_rate": lambda ov: ov["cache"]["hit_rate"],
    "cache_savings_usd": lambda ov: ov["spend"]["cache_savings"],
    "compression_savings_usd": lambda ov: ov["compression"]["usd_saved"],
    "unattributed_calls": lambda ov: ov["unattributed"]["llm_calls"],
    "pipeline_errors": lambda ov: ov["observability"]["errors"],
    "latency_p95_ms": lambda ov: ov["observability"]["p95_ms"],
    "guard_warnings": lambda ov: ov["safety"]["warned"],
    # the sub-line figures of the Overview tiles
    "cache_misses": lambda ov: ov["cache"]["misses"],
    "cache_miss_cost_usd": lambda ov: ov["cache"]["miss_cost_usd"],
    "subagent_runs": lambda ov: ov["runs"]["subagents"],
    "requests_in_runs": lambda ov: ov["runs"]["requests"],
    "unattributed_cost_usd": lambda ov: ov["unattributed"]["cost_usd"],
    "compression_share_of_input": lambda ov: ov["compression"]["pct_of_input"] / 100,
    # the Overview figures the widget did not carry before
    "spend_in_runs": lambda ov: ov["spend"]["in_runs_usd"],
    "side_calls": lambda ov: ov["runs"]["side_calls"],
    "sent_requests": lambda ov: ov["runs"]["sent_requests"],
    "safety_events": lambda ov: ov["safety"]["warned"] + ov["safety"]["blocked"],  # the Safety tile's headline
}
#: the Overview rounds the share to one decimal of a percent
TOLERANCE = {"compression_share_of_input": 5e-4}


@pytest.mark.parametrize("metric", sorted(OVERVIEW))
def test_widget_value_equals_overview_tile(world, metric):
    dsn, db, ids, ov = world
    assert value(db, ids, metric) == pytest.approx(OVERVIEW[metric](ov), abs=TOLERANCE.get(metric, 1e-6)), metric


def test_the_seed_has_every_kind_of_row_the_parity_needs(world):
    """So a parity pass is not a pass over zeros."""
    dsn, db, ids, ov = world
    assert ov["runs"]["count"] == 3 and ov["runs"]["subagents"] == 1 and ov["unattributed"]["llm_calls"] == 2
    assert ov["safety"]["blocked"] == 7 and ov["safety"]["failed_runs"] == 2 and ov["observability"]["errors"] == 2
    assert ov["compression"]["tokens_saved"] == 160 and ov["spend"]["requests"] == 8 and ov["observability"]["p95_ms"] > 0
    assert value(db, ids, "runs", filter={"workspace": [ids["workspace"]]}) == 2, "the out-of-window run never counts"


def test_widget_value_equals_control_tower_figure(world):
    import psycopg
    dsn, db, ids, ov = world
    ws = [ids["workspace"], "ws_default"]
    with psycopg.connect(dsn) as c:
        ct = monitoring.gather(c, ws, [ids["application"]], "30d", now=ids["now"].timestamp(), local=True)
        rows = ct["workspaces"]
        month_start = ids["now"].replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        # Control Tower tile Runs, its failed delta and Denied calls: the roll-up of the workspaces' rows
        assert value(db, ids, "runs") == sum(r["runs"] for r in rows.values())
        assert value(db, ids, "failed_runs") == sum(r["failed"] for r in rows.values())
        assert value(db, ids, "blocked") == sum(r["denied"] for r in rows.values())
        # per workspace too: the widget split equals each row
        status, p = wa.query(db, {"spec": {"id": "w", "kind": "bar", "metric": "runs", "dimension": "workspace", "chart_type": "bar"},
                                  "filter": {"since": ids["since"].isoformat(), "until": (ids["now"] + timedelta(minutes=1)).isoformat()}},
                             None, ids["now"])
        assert status == 200 and {r["key"]: r["value"] for r in p["rows"]} == {w: r["runs"] for w, r in rows.items()}
        # Spend this month: the widget pinned to the month, split by workspace, equals each roll-up row's priced spend of
        # the budget month. The roll-up covers workspaces only; the widget total also holds the calls with no run
        # (`unattributed`), as the Overview and Cost totals do, so total == roll-up + unattributed.
        status, p = wa.query(db, {"spec": {"id": "w", "kind": "bar", "metric": "spend", "dimension": "workspace", "chart_type": "bar",
                                           "window": "month"}, "filter": {}}, None, ids["now"])
        assert status == 200 and p["window"]["pinned"] == "month" and p["window"]["since"].startswith(month_start.strftime("%Y-%m-01"))
        by = {r["key"]: r["value"] for r in p["rows"]}
        for wid, r in rows.items():
            assert by.get(wid, 0.0) == pytest.approx(r["spent_micros"] / 1_000_000, abs=1e-6), wid
        total = wa.query(db, {"spec": {"id": "w", "kind": "stat", "metric": "spend", "window": "month"}, "filter": {}}, None, ids["now"])[1]
        assert total["rows"][0]["value"] == pytest.approx(sum(by.values()), abs=1e-6)
        assert by.get("unattributed", 0.0) == pytest.approx(total["rows"][0]["value"] - sum(r["spent_micros"] for r in rows.values()) / 1_000_000, abs=1e-6)
        # the previous-window delta: widget `previous` equals the Control Tower's own previous counts
        ins = monitoring.insights(c, ws, "30d", now=ids["now"].timestamp(), local=True)
        status, p = wa.query(db, {"spec": {"id": "w", "kind": "stat", "metric": "runs", "compare": "previous_window"},
                                  "filter": {"since": ids["since"].isoformat(), "until": (ids["now"] + timedelta(minutes=1)).isoformat()}},
                             None, ids["now"])
        assert (p["previous"][0]["value"] if p["previous"] else 0) == ins["previous"]["runs"] == 1
        # Saved by compression follows the global range, and the Control Tower reads the same per-request facts now (it
        # used to read the root runs' lifetime counters: 40 here): widget == Overview == Control Tower
        assert value(db, ids, "tokens_saved") == ov["compression"]["tokens_saved"] == ins["savings"]["tokens_saved"] == 160
        assert value(db, ids, "compression_savings_usd") == pytest.approx(ins["savings"]["usd_saved"], abs=1e-4)
        assert ins["savings"]["tokens_saved"] != 40, "the run counters are not read"


def previous(db, ids, metric):
    status, p = wa.query(db, {"spec": {"id": "w", "kind": "stat", "metric": metric, "compare": "previous_window"},
                              "filter": {"window": "30d"}}, None, ids["now"])
    assert status == 200 and p["error"] is None, p
    return p["rows"][0]["value"] if p["rows"] else 0, (p["previous"][0]["value"] if p["previous"] else 0)


def test_previous_window_deltas_equal_the_control_tower_insights(world):
    """The Control Tower's `previous` counts and the widget's `previous` use one definition: root runs that started in
    the previous window, failed = the family errored, denied = the family's blocked calls (the insights used to count the
    root row only: 0 failed and 9 denied here instead of 1 and 13)."""
    import psycopg
    dsn, db, ids, ov = world
    with psycopg.connect(dsn) as c:
        ins = monitoring.insights(c, [ids["workspace"], "ws_default"], "30d", now=ids["now"].timestamp(), local=True)
        ct = monitoring.gather(c, [ids["workspace"], "ws_default"], [], "30d", now=ids["now"].timestamp(), local=True)
    assert ins["previous"] == {"runs": 1, "failed": 1, "denied": 9 + 4}, "the seed must make the family differ from the root"
    for metric, key, cur in (("runs", "runs", "runs"), ("failed_runs", "failed", "failed"), ("blocked", "denied", "denied")):
        now_v, prev_v = previous(db, ids, metric)
        assert prev_v == ins["previous"][key], metric
        assert now_v == sum(r[cur] for r in ct["workspaces"].values()), metric


def test_the_safety_headline_is_warned_plus_blocked_with_honest_shares(world):
    dsn, db, ids, ov = world
    spec = {"id": "w", "kind": "stat", "metric": "safety_events", "subs": ["blocked", "pipeline_errors"]}
    status, p = wa.query(db, {"spec": spec, "filter": {"since": ids["since"].isoformat(), "until": (ids["now"] + timedelta(minutes=1)).isoformat()}},
                         None, ids["now"])
    assert status == 200 and p["error"] is None, p
    head = p["rows"][0]["value"]
    assert head == ov["safety"]["warned"] + ov["safety"]["blocked"] == 8
    assert p["subs"]["blocked"]["value"] == ov["safety"]["blocked"] == 7
    assert p["subs"]["pipeline_errors"]["value"] == ov["observability"]["errors"]
    assert p["subs"]["blocked"]["share_of_value"] == pytest.approx(7 / 8)
    # a share only where the sub is the same kind of thing and no more than the whole: 7 blocked over 2 pipeline errors
    # is not a share, and 5 sub-agent events over a count of runs (another unit) is not one either
    status, q = wa.query(db, {"spec": {"id": "w", "kind": "stat", "metric": "pipeline_errors", "subs": ["blocked", "guard_warnings"]},
                              "filter": {"window": "30d"}}, None, ids["now"])
    assert q["subs"]["blocked"]["value"] == 7 and "share_of_value" not in q["subs"]["blocked"]
    assert q["subs"]["guard_warnings"]["share_of_value"] == pytest.approx(1 / 2)
    status, r = wa.query(db, {"spec": {"id": "w", "kind": "stat", "metric": "runs", "subs": ["subagent_runs", "failed_runs"]},
                              "filter": {"window": "30d"}}, None, ids["now"])
    assert "share_of_value" not in r["subs"]["subagent_runs"] and r["subs"]["failed_runs"]["share_of_value"] == pytest.approx(2 / 3)


def test_control_tower_spend_tile_is_the_workspace_roll_up_with_the_unattributed_apart(world):
    import psycopg
    from context_compiler import widget_spec
    dsn, db, ids, ov = world
    with psycopg.connect(dsn) as c:
        ct = monitoring.gather(c, [ids["workspace"], "ws_default"], [], "30d", now=ids["now"].timestamp(), local=True)
    roll_up = sum(r["spent_micros"] for r in ct["workspaces"].values()) / 1_000_000
    spec = next(w for w in widget_spec.curated_by_key("control_tower")["widgets"] if w["id"] == "ct_tile_spend")
    assert spec["metric"] == "spend_in_runs" and spec["subs"] == ["unattributed_cost_usd", "budget_metered"]
    status, p = wa.query(db, {"spec": {k: v for k, v in spec.items() if k in ("id", "kind", "metric", "subs", "window")}, "filter": {}},
                         None, ids["now"])
    assert status == 200 and p["error"] is None, p
    assert roll_up > 0 and p["rows"][0]["value"] == pytest.approx(roll_up, abs=1e-6)
    un = p["subs"]["unattributed_cost_usd"]["value"]
    assert un > 0, "the seed has unattributed calls"
    assert "share_of_value" not in p["subs"]["budget_metered"], "metered budget is another unit"
    total = wa.query(db, {"spec": {"id": "w", "kind": "stat", "metric": "spend", "window": "month"}, "filter": {}}, None, ids["now"])[1]
    assert total["rows"][0]["value"] == pytest.approx(roll_up + un, abs=1e-6), "total spend = roll-up + unattributed"


def test_widget_value_equals_account_cost_spend(world):
    import psycopg
    dsn, db, ids, ov = world
    with psycopg.connect(dsn) as c:
        cost = cost_api.org_cost(c, "30d", ids["now"].timestamp())
    t = cost["totals"]
    assert value(db, ids, "spend") == pytest.approx(t["spend_usd"], abs=1e-6)
    assert value(db, ids, "requests") == t["requests"]
    assert value(db, ids, "cache_savings_usd") == pytest.approx(t["cache_savings_usd"], abs=1e-6)
    assert value(db, ids, "compression_savings_usd") == pytest.approx(t["compression_savings_usd"], abs=1e-6)
    # by workspace: the widget split equals the Cost page's rows (the unattributed rows are the page's own row)
    status, p = wa.query(db, {"spec": {"id": "w", "kind": "bar", "metric": "spend", "dimension": "workspace", "chart_type": "bar"},
                              "filter": {"since": ids["since"].isoformat(), "until": (ids["now"] + timedelta(minutes=1)).isoformat()}},
                         None, ids["now"])
    by = {r["key"]: r["value"] for r in p["rows"]}
    for row in cost["workspaces"]:
        if row["spend_usd"]:
            assert by[row["workspace_id"]] == pytest.approx(row["spend_usd"], abs=1e-6)
    assert by.get("unattributed", 0) == pytest.approx(cost["unattributed"]["spend_usd"], abs=1e-6)
    # the daily chart: the widget's day series sums to the Cost page's daily series
    status, p = wa.query(db, {"spec": {"id": "w", "kind": "series", "metric": "spend", "dimension": "day", "chart_type": "line"},
                              "filter": {"since": ids["since"].isoformat(), "until": (ids["now"] + timedelta(minutes=1)).isoformat()}},
                         None, ids["now"])
    daily = {}
    for r in cost["workspaces"] + [cost["unattributed"]]:
        for d in r["daily"]:
            daily[d["day"]] = daily.get(d["day"], 0) + d["spend_usd"]
    assert {r["key"]: r["value"] for r in p["rows"]} == pytest.approx(daily, abs=1e-6)


def test_every_metric_of_the_catalogue_is_compared_somewhere(world):
    from context_compiler import metric_defs
    # the judge metrics (design 2026-11-21) have no Overview/Cost/Control Tower counterpart to compare with: they read the
    # judge tables only, and test_metric_sql_judges_pg checks each against the stored rows
    judge = {m for m in metric_defs.definitions() if m.startswith("judge_")}
    assert judge and set(metric_defs.definitions()) - {"budget_metered"} - judge == set(OVERVIEW)


def test_budget_metered_equals_the_monitoring_ledger_figure(world):
    import psycopg
    dsn, db, ids, ov = world
    period = ids["now"].strftime("%Y-%m")
    with psycopg.connect(dsn) as c:
        c.execute("INSERT INTO cc_budget_ledger (workspace_id, period, replica_id, usd_micros, requests) VALUES (%s, %s, 'r1', 2500000, 3)",
                  (ids["workspace"], period))
        c.commit()
        ct = monitoring.gather(c, [ids["workspace"]], [], "30d", now=ids["now"].timestamp(), local=True)
    status, p = wa.query(db, {"spec": {"id": "w", "kind": "stat", "metric": "budget_metered", "window": "month"}, "filter": {}}, None, ids["now"])
    assert status == 200 and p["rows"][0]["value"] == pytest.approx(ct["workspaces"][ids["workspace"]]["metered_micros"] / 1_000_000)
    assert p["rows"][0]["value"] == 2.5
