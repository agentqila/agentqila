"""S4b on a scratch Postgres database (never ccdb): the floor's people SQL and the wired reads, end to end below the HTTP
layer (the real _DashboardDB.query_clients / query_models_summary and cost_api.workspace_cost / org_cost), in an
aggregate_only workspace. Pseudonyms are stand-in text (the floor only counts distinct values)."""
from __future__ import annotations

import json
import time
import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
psycopg = pytest.importorskip("psycopg")

from context_compiler import catalog, cost_api, privacy_stage  # noqa: E402
from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import telemetry_rules as tr  # noqa: E402
from context_compiler.dashboard.server import _DashboardDB  # noqa: E402
from context_compiler.metrics.postgres import SCHEMA_SQL  # noqa: E402

WS, MIN = "ws_ao", 5
#: client -> (model, people): "big" and "mid" clear the floor of 5, "small" (2 people) does not.
GROUPS = {"big": ("claude-opus-5-5", range(0, 7)), "mid": ("claude-sonnet-5-5", range(10, 16)),
          "small": ("rare-model", range(20, 22))}


def _profile(mode):
    return {"version": 1, "catalog_version": str(tr.options()["catalog_version"]), "mode": mode, "min_group_size": MIN}


def _setup(dsn, groups=GROUPS, mode="aggregate_only"):
    with psycopg.connect(dsn) as conn:
        conn.execute(SCHEMA_SQL)
        store.ensure_schema(conn)
        conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES (%s, %s, %s)",
                     (WS, catalog.ORG_DEFAULT, "AO"))
        conn.execute("INSERT INTO cc_workspace_settings (workspace_id, settings) VALUES (%s, jsonb_build_object("
                     "'telemetry_schema', %s::jsonb))", (WS, json.dumps(_profile(mode))))
        for client, (model, people) in groups.items():
            for i in people:
                rid = str(uuid.uuid4())
                conn.execute("INSERT INTO cc_runs (run_id, title, client, model, started_at, requests) "
                             "VALUES (%s, 't', %s, %s, NOW(), 1)", (rid, client, model))
                conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id, attributed_at) "
                             "VALUES (%s, %s, %s, NOW())", (rid, WS, f"pseudo{i:04d}"))
                for _ in range(2):
                    conn.execute("INSERT INTO cc_llm_usage (model, input_tokens, output_tokens, run_id, request_id) "
                                 "VALUES (%s, 100, 10, %s, %s)", (model, rid, str(uuid.uuid4())))
        conn.commit()
    privacy_stage._reset_for_tests()


@pytest.fixture
def world():
    with scratch_dsn("cc_gfloor") as dsn:
        yield dsn


def _db(dsn):
    from psycopg_pool import ConnectionPool
    db = _DashboardDB.__new__(_DashboardDB)
    db._pool = ConnectionPool(dsn, min_size=1, max_size=2, open=True)
    return db


def test_clients_floor_pg(world):
    _setup(world)
    db = _db(world)
    out = {c["client"]: c for c in db.query_clients(24, {"group_floor": MIN})}
    std = {c["client"]: c for c in db.query_clients(24, None)}
    assert sorted(std) == ["big", "mid", "small"]
    assert "small" not in out and "(hidden)" in out  # one hidden group also hides the smallest visible (mid)
    assert sum(c["runs"] for c in out.values()) == sum(c["runs"] for c in std.values())
    assert sum(c["calls"] for c in out.values()) == sum(c["calls"] for c in std.values())


def test_clients_one_person_shows_nothing_pg(world):
    _setup(world, {"big": ("m", range(0, 1))})
    assert _db(world).query_clients(24, {"group_floor": MIN}) == []


def test_models_summary_floor_pg(world):
    _setup(world)
    db = _db(world)
    std = db.query_models_summary("24h", None)
    out = db.query_models_summary("24h", {"group_floor": MIN})
    names = [m["model"] for m in out["models"]]
    assert "rare-model" not in names and "(hidden)" in names
    assert sum(m["calls"] for m in out["models"]) == sum(m["calls"] for m in std["models"])
    assert out["totals"]["requests"] == std["totals"]["requests"]
    assert out["series"]["points"] == [] and out["series"]["top"] == []  # no time series in this mode


def test_models_summary_small_workspace_pg(world):
    _setup(world, {"big": ("m", range(0, 2))})
    out = _db(world).query_models_summary("24h", {"group_floor": MIN})
    assert out["models"] == [] and out["totals"]["cost"] is None


def test_workspace_cost_floor_pg(world):
    _setup(world)
    with psycopg.connect(world) as c:
        out = cost_api.workspace_cost(c, WS, "period", time.time())
    names = [m["model"] for m in out["models"]]
    assert "rare-model" not in names and "(hidden)" in names and "principals" not in out
    assert out["daily"] == [] and out["requests"] == 30  # headline unchanged (15 runs x 2 calls)
    assert sum(m["requests"] for m in out["models"]) == 30
    assert "rare-model" not in [m["model"] for m in out["by_model"]]


def test_workspace_cost_small_population_withheld_pg(world):
    _setup(world, {"big": ("m", range(0, 2))})
    with psycopg.connect(world) as c:
        out = cost_api.workspace_cost(c, WS, "period", time.time())
    assert out["requests"] is None and out["spend_usd"] is None and out["budget"] is None
    assert out["reconciliation"] is None and out["models"] == [] and out["daily"] == []


def test_org_cost_floor_and_small_pg(world):
    _setup(world)
    with psycopg.connect(world) as c:
        out = cost_api.org_cost(c, "period", time.time())
    row = next(r for r in out["workspaces"] if r["workspace_id"] == WS)
    assert row["requests"] == 30 and row["daily"] == []
    assert "rare-model" not in [m["model"] for m in row["by_model"]]
    assert out["totals"]["requests"] == 30
    assert "rare-model" not in [m["model"] for m in out["totals"]["by_model"]]


def test_org_cost_small_population_withheld_pg(world):
    _setup(world, {"big": ("m", range(0, 2))})
    with psycopg.connect(world) as c:
        out = cost_api.org_cost(c, "period", time.time())
    row = next(r for r in out["workspaces"] if r["workspace_id"] == WS)
    assert row["requests"] is None and out["totals"]["requests"] is None


def test_llm_usage_floor_pg(world):
    _setup(world)
    db = _db(world)
    std = db.query_llm_usage(24, None)
    out = db.floor_llm_usage(std, 24, None, MIN)
    names = [m["model"] for m in out["models"]]
    assert "rare-model" not in names and "(hidden)" in names and out["hourly"] == []
    assert sum(m["requests"] for m in out["models"]) == sum(m["requests"] for m in std["models"])
    assert out["totals"]["requests"] == std["totals"]["requests"]


def test_llm_usage_small_workspace_pg(world):
    _setup(world, {"big": ("m", range(0, 2))})
    db = _db(world)
    out = db.floor_llm_usage(db.query_llm_usage(24, None), 24, None, MIN)
    assert out["models"] == [] and out["totals"]["requests"] is None


def test_org_cost_fails_closed_when_the_aggregate_only_list_was_never_read_pg(world):
    _setup(world)

    class Broken:
        def __init__(self, c):
            self.c = c

        def execute(self, sql, *a, **k):
            if "FROM cc_workspace_settings" in sql and "->> 'mode'" in sql:
                raise RuntimeError("down")
            return self.c.execute(sql, *a, **k)

    with psycopg.connect(world) as c:
        privacy_stage._reset_for_tests()
        out = cost_api.org_cost(Broken(c), "period", time.time())
    assert out["totals"]["requests"] is None
    assert all(r["requests"] is None for r in out["workspaces"])


def test_people_do_not_count_rows_before_the_pseudonymous_interval_pg(world, monkeypatch):
    """One person with a RAW row (stored before the mode switch) and a pseudonym row (after it), same day: one person."""
    from context_compiler import group_floor_wire as gfw
    groups = {"big": ("claude-opus-5-5", range(0, 7)), "mid": ("claude-sonnet-5-5", range(10, 16)),
              "g": ("m-g", range(30, 33))}  # 3 pseudonymous people
    _setup(world, groups)
    with psycopg.connect(world) as conn:
        d0 = "date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"
        conn.execute(f"INSERT INTO cc_privacy_audit (workspace_id, actor, kind, before_digest, after_digest, mode_after, ts) "
                     f"VALUES (%s, 'a', %s, 'b', 'c', 'aggregate_only', {d0} + interval '2 minutes')", (WS, tr.AUDIT_KIND))
        conn.execute(f"UPDATE cc_run_workspaces SET attributed_at = {d0} + interval '3 minutes'")
        for kind, pid, at in (("raw", "alice", "1 minute"), ("pseudo", "pseudoalice", "3 minutes")):
            rid = str(uuid.uuid4())
            conn.execute("INSERT INTO cc_runs (run_id, title, client, model, started_at, requests) VALUES (%s, 't', 'g', 'm-g', NOW(), 1)", (rid,))
            conn.execute(f"INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id, attributed_at) "
                         f"VALUES (%s, %s, %s, {d0} + interval '{at}')", (rid, WS, pid))
        conn.commit()
    db = _db(world)
    out = {c["client"] for c in db.query_clients(24, {"group_floor": MIN})}
    assert "g" not in out  # 3 pseudonymous people + alice once = 4 < 5
    monkeypatch.setattr(gfw, "interval_starts", lambda conn: {})  # control: unrestricted, alice counts twice (5)
    assert "g" in {c["client"] for c in db.query_clients(24, {"group_floor": MIN})}


def _audit(conn, mode_after, ago="1 hour"):
    conn.execute("INSERT INTO cc_privacy_audit (workspace_id, actor, kind, before_digest, after_digest, mode_after, ts) "
                 "VALUES (%s, 'a', %s, 'b', 'c', %s, NOW() - %s::interval)", (WS, tr.AUDIT_KIND, mode_after, ago))
    conn.commit()


def test_untrusted_history_counts_nobody_and_hides_everything_pg(world):
    """An audit row with no mode_after: the history cannot be trusted, so no row counts as a person (fail closed)."""
    from context_compiler import group_floor_wire as gfw
    _setup(world)
    with psycopg.connect(world) as conn:
        _audit(conn, None)
        starts = gfw.interval_starts(conn)
    assert WS in starts and starts[WS] > __import__("datetime").datetime.now(__import__("datetime").timezone.utc) \
        - __import__("datetime").timedelta(minutes=1)
    assert _db(world).query_clients(24, {"group_floor": MIN}) == []


def test_degraded_profile_without_an_audit_row_hides_everything_pg(world):
    from context_compiler import group_floor_wire as gfw
    _setup(world)
    with psycopg.connect(world) as conn:
        conn.execute("UPDATE cc_workspace_settings SET settings = jsonb_build_object('telemetry_schema', "
                     "'[1, 2]'::jsonb) WHERE workspace_id = %s", (WS,))
        conn.commit()
        privacy_stage._reset_for_tests()
        assert WS in gfw.interval_starts(conn)
    privacy_stage._reset_for_tests()
    assert _db(world).query_clients(24, {"group_floor": MIN}) == []


def test_valid_profile_without_an_audit_row_stays_unrestricted_pg(world):
    from context_compiler import group_floor_wire as gfw
    _setup(world)
    with psycopg.connect(world) as conn:
        assert gfw.interval_starts(conn) == {}
