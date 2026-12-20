"""Widget scope gaps (the wiring agent's report), on a seeded scratch Postgres with two workspaces (Finance and
ws_default) plus calls that belong to no run:

1. the org level: an org admin's `scope: "org"` query covers every workspace of the caller's scope, and its totals equal the
   Control Tower roll-up (plus the unattributed row) and the account Cost totals; anyone else is refused;
2. `unattributed_calls` / `unattributed_cost_usd`: install-wide, equal to the Classic Overview's figure for the same scope;
3. the sub-lines of the curated tiles equal the Classic inputs (misses, share of input, subagent runs, previous deltas)."""
from __future__ import annotations

from datetime import timedelta

import pytest

from _widget_seed import requires_postgres, seeded

pytest.importorskip("fastapi")
from context_compiler import cost_api, monitoring, widget_spec, widgets_api as wa  # noqa: E402
from context_compiler.dashboard import server as srv  # noqa: E402

pytestmark = requires_postgres


@pytest.fixture(scope="module")
def world():
    with seeded() as (dsn, ids):
        yield dsn, srv._DashboardDB(dsn), ids


def org(ids, workspaces=None):
    return {"workspace": "", "namespaces": [], "org_wide": True,
            "workspaces": workspaces if workspaces is not None else [ids["workspace"], "ws_default"]}


def ask(db, ids, spec, f=None, extra=None):
    flt = {"since": ids["since"].isoformat(), "until": (ids["now"] + timedelta(minutes=1)).isoformat(), **(extra or {})}
    status, p = wa.query(db, {"spec": {"id": "w", "kind": "stat", **spec}, "filter": flt}, f, ids["now"])
    assert status == 200, p
    assert p["error"] is None, p
    return p


def one(p):
    assert len(p["rows"]) == 1, p["rows"]
    return p["rows"][0]["value"]


# --- 1. the org level ------------------------------------------------------------------------------------------------

def test_org_totals_equal_the_control_tower_roll_up_and_the_account_cost(world):
    import psycopg
    dsn, db, ids = world
    f = org(ids)
    with psycopg.connect(dsn) as c:
        ct = monitoring.gather(c, [ids["workspace"], "ws_default"], [ids["application"]], "30d", now=ids["now"].timestamp(), local=True)
        cost = cost_api.org_cost(c, "30d", ids["now"].timestamp())
    rows = ct["workspaces"]
    assert one(ask(db, ids, {"metric": "runs"}, f)) == sum(r["runs"] for r in rows.values()) == 3
    assert one(ask(db, ids, {"metric": "failed_runs"}, f)) == sum(r["failed"] for r in rows.values()) == 2
    assert one(ask(db, ids, {"metric": "blocked"}, f)) == sum(r["denied"] for r in rows.values()) == 7
    t = cost["totals"]
    assert one(ask(db, ids, {"metric": "spend"}, f)) == pytest.approx(t["spend_usd"], abs=1e-6)
    assert one(ask(db, ids, {"metric": "requests"}, f)) == t["requests"] == 8
    assert one(ask(db, ids, {"metric": "cache_savings_usd"}, f)) == pytest.approx(t["cache_savings_usd"], abs=1e-6)
    # by workspace: each workspace's row of the Cost page, and the calls with no run are the page's unattributed row
    by = {r["key"]: r["value"] for r in ask(db, ids, {"kind": "bar", "metric": "spend", "dimension": "workspace", "chart_type": "bar"}, f)["rows"]}
    for row in cost["workspaces"]:
        if row["spend_usd"]:
            assert by[row["workspace_id"]] == pytest.approx(row["spend_usd"], abs=1e-6)
    assert by["unattributed"] == pytest.approx(cost["unattributed"]["spend_usd"], abs=1e-6)
    assert by["unattributed"] > 0
    # the daily series and the roll-up's per-workspace spend of the month
    month = ask(db, ids, {"kind": "bar", "metric": "spend", "dimension": "workspace", "chart_type": "bar", "window": "month"}, f, {"since": None, "until": None})
    for wid, r in rows.items():
        assert {x["key"]: x["value"] for x in month["rows"]}.get(wid, 0.0) == pytest.approx(r["spent_micros"] / 1_000_000, abs=1e-6)


def test_the_org_level_is_the_callers_workspaces_not_the_install(world):
    dsn, db, ids = world
    only = org(ids, [ids["workspace"]])  # a caller whose scope is one workspace: not the whole install
    assert one(ask(db, ids, {"metric": "runs"}, only)) == 2
    assert one(ask(db, ids, {"metric": "runs"}, org(ids, ["ws_default"]))) == 1
    # a workspace the scope does not hold is refused, `unattributed` and its own workspaces are named freely
    status, p = wa.query(db, {"spec": {"id": "w", "kind": "stat", "metric": "runs", "filter": {"workspace": ["ws_other"]}}, "filter": {}}, only, ids["now"])
    assert status == 403 and p["error"] == "workspace_not_in_scope"
    assert one(ask(db, ids, {"metric": "runs", "filter": {"workspace": [ids["workspace"]]}}, org(ids))) == 2


def test_the_org_level_runs_table_lists_every_workspaces_runs(world):
    dsn, db, ids = world
    p = ask(db, ids, {"kind": "table", "source": "runs", "limit": 10, "sort": "cost_desc"}, org(ids))
    assert len(p["rows"]) == 3
    p = ask(db, ids, {"kind": "table", "source": "runs", "limit": 10, "sort": "cost_desc"}, org(ids, [ids["workspace"]]))
    assert len(p["rows"]) == 2


def test_the_scope_key_is_validated(world):
    dsn, db, ids = world
    status, p = wa.query(db, {"spec": {"id": "w", "kind": "stat", "metric": "runs"}, "filter": {"scope": "everything"}}, None, ids["now"])
    assert status == 422 and p["error"] == "invalid_filter"


# --- 2. unattributed calls -------------------------------------------------------------------------------------------

def test_unattributed_is_install_wide_and_equals_classic_in_every_scope(world):
    import psycopg
    dsn, db, ids = world
    with psycopg.connect(dsn) as c:
        namespaces = [r[0] for r in c.execute("SELECT namespace_id FROM cc_namespaces").fetchall()] + ["ns_unassigned"]
    for org_wide in (True, False):
        f = {"workspace": ids["workspace"], "namespaces": namespaces, "org_wide": org_wide}
        classic = db.query_overview(ids["since"], f)
        for metric, field in (("unattributed_calls", "llm_calls"), ("unattributed_cost_usd", "cost_usd")):
            p = ask(db, ids, {"metric": metric}, f)
            if org_wide:  # Classic shows the install-wide part to an org-wide viewer: the widget shows the same number
                assert one(p) == pytest.approx(classic["unattributed"][field], abs=1e-6) and one(p) > 0, metric
            else:  # Classic leaves the part out (org_only); the widget has nothing to show, never a made-up 0
                assert "unattributed" not in classic and "unattributed" in classic["org_only"]
                assert p["rows"] == [] and p["empty"] is True, metric
    # unscoped (local mode) it is the Overview's own figure
    ov = db.query_overview(ids["since"])
    assert one(ask(db, ids, {"metric": "unattributed_calls"})) == ov["unattributed"]["llm_calls"] == 2
    # and at the org level
    assert one(ask(db, ids, {"metric": "unattributed_calls"}, org(ids))) == 2


def test_the_unattributed_metrics_say_install_wide_and_take_no_workspace_filter(world):
    from context_compiler import metric_defs
    for key in ("unattributed_calls", "unattributed_cost_usd"):
        d = metric_defs.definition(key)
        assert "nstall-wide" in d["tooltip"] and "workspace" not in d["filters"] and "workspace" not in d["dimensions"], key
    dsn, db, ids = world
    p = ask(db, ids, {"metric": "unattributed_calls"}, None, {"workspace": [ids["workspace"]]})
    assert p["ignored_filters"] == ["workspace"] and one(p) == 2, "a workspace in the bar is reported as ignored, never silently dropped"


# --- 3. the sub-lines of the curated tiles ---------------------------------------------------------------------------

def curated_tile(page, wid):
    d = widget_spec.curated_by_key(page)
    spec = next(w for w in d["widgets"] if w["id"] == wid)
    return {k: v for k, v in spec.items() if k not in ("pos", "size", "region", "testid", "title", "link", "no_data")}


def test_every_curated_tile_sub_equals_the_classic_input(world):
    dsn, db, ids = world
    ov = db.query_overview(ids["since"])
    expect = {
        "tile_spend": {"requests": ov["spend"]["requests"], "cache_savings_usd": ov["spend"]["cache_savings"],
                       "unattributed_cost_usd": ov["unattributed"]["cost_usd"]},
        "tile_cache_hit": {"cache_misses": ov["cache"]["misses"], "cache_miss_cost_usd": ov["cache"]["miss_cost_usd"]},
        "tile_compression": {"compression_savings_usd": ov["compression"]["usd_saved"],
                             "compression_share_of_input": ov["compression"]["pct_of_input"] / 100},
        "tile_runs": {"failed_runs": ov["safety"]["failed_runs"], "subagent_runs": ov["runs"]["subagents"],
                      "side_calls": ov["runs"]["side_calls"], "requests_in_runs": ov["runs"]["requests"],
                      "sent_requests": ov["runs"]["sent_requests"]},
        "tile_safety": {"blocked": ov["safety"]["blocked"], "pipeline_errors": ov["observability"]["errors"]},
        "tile_unattributed": {"unattributed_cost_usd": ov["unattributed"]["cost_usd"]},
    }
    # the seed must make the figures non-trivial, so a pass is not a pass over zeros
    assert ov["cache"]["misses"] > 0 and ov["runs"]["subagents"] == 1 and ov["unattributed"]["cost_usd"] > 0
    assert 0 < ov["compression"]["pct_of_input"] < 100
    for wid, subs in expect.items():
        spec = curated_tile("overview", wid)
        assert set(spec["subs"]) == set(subs), wid
        p = ask(db, ids, spec)
        for key, want in subs.items():
            got = p["subs"][key]
            assert got["value"] == pytest.approx(want, abs=5e-4 if key == "compression_share_of_input" else 1e-6), (wid, key)
            assert got["label"] and got["value_kind"], "Rust owns label and format kind"


def test_a_compare_tile_returns_the_previous_window_of_its_subs_and_their_share(world):
    import psycopg
    dsn, db, ids = world
    spec = curated_tile("control_tower", "ct_tile_runs")
    assert spec["compare"] == "previous_window" and spec["subs"] == ["failed_runs"]
    p = ask(db, ids, spec)
    with psycopg.connect(dsn) as c:
        ins = monitoring.insights(c, [ids["workspace"], "ws_default"], "30d", now=ids["now"].timestamp(), local=True)
    failed = p["subs"]["failed_runs"]
    assert failed["value"] == 2 and failed["previous"] == ins["previous"]["failed"] == 1
    assert p["previous"][0]["value"] == ins["previous"]["runs"] == 1
    assert failed["share_of_value"] == pytest.approx(2 / 3), "failed as a share of the runs: the tile's `2 failed (67%)`"
    # a tile with no compare carries no previous
    assert "previous" not in ask(db, ids, curated_tile("overview", "tile_runs"))["subs"]["failed_runs"]
