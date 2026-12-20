"""The shared run / session scope on the Evaluation, Reliability, Quality, Insights and Context-analytics reads, on a
scratch Postgres database: query_stats, query_spans, query_llm_usage, query_evaluation, query_reliability and
query_scope_runs_behind, in local mode and with a workspace run set (shared mode)."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store

pytestmark = requires_postgres


@pytest.fixture
def world():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    from context_compiler.dashboard.server import _DashboardDB
    now = datetime.now(timezone.utc)
    with scratch_dsn("cc_scope_b3") as d:
        with psycopg.connect(d) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            ids = {k: str(uuid.uuid4()) for k in ("a", "a_sub", "b", "other")}
            spans = {k: str(uuid.uuid4()) for k in ("a", "b", "other")}

            def run(key, parent, session, title, tool_use=""):
                c.execute("INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, session_id, client, title, model,"
                          " started_at, ended_at, requests) VALUES (%s, %s, %s, %s, 'claude-code', %s, 'm', %s, %s, 2)",
                          (ids[key], ids.get(parent), tool_use, session, title, now - timedelta(hours=2), now - timedelta(hours=1)))
            run("a", None, "sess-1", "first")
            run("a_sub", "a", "", "sub", tool_use="tu1")
            run("b", None, "sess-1", "second")
            run("other", None, "sess-2", "elsewhere")

            for k in ("a", "b", "other"):
                c.execute("INSERT INTO cc_spans (span_id, agent_id, start_time, run_id) VALUES (%s, %s, %s, %s)",
                          (spans[k], "agent-" + k, now - timedelta(hours=2), ids[k]))
            # an old span of run a, outside the 24 h window: a scope reads the run's whole life
            c.execute("INSERT INTO cc_spans (span_id, agent_id, start_time, run_id) VALUES (%s, 'agent-a', %s, %s)",
                      (str(uuid.uuid4()), now - timedelta(days=9), ids["a"]))

            def tele(key, quality, tin, tout, when=None):
                c.execute("INSERT INTO cc_telemetry (packet_id, agent_id, timestamp, input_tokens, output_tokens, compression_ratio,"
                          " quality_score, latency_ms, run_id, span_id) VALUES (%s, %s, %s, %s, %s, 0.5, %s, 1, %s, %s)",
                          (str(uuid.uuid4()), "agent-" + key, when or now - timedelta(hours=1), tin, tout, quality, ids[key], spans.get(key)))
            tele("a", 0.9, 100, 40)
            tele("a", 0.7, 100, 60, when=now - timedelta(days=9))  # outside 24 h
            tele("a_sub", 0.5, 50, 10)
            tele("b", 0.6, 200, 100)
            tele("other", 0.1, 999, 1)

            def ev(key, score, agent="agent-x"):
                c.execute("INSERT INTO cc_cbe_evaluations (agent_id, timestamp, overall_score, run_id) VALUES (%s, %s, %s, %s)",
                          (agent, now - timedelta(hours=1), score, ids[key]))
            ev("a", 0.9, "agent-a")
            ev("a_sub", 0.5, "agent-sub")
            ev("b", 0.6, "agent-a")
            ev("other", 0.1, "agent-o")

            def fwd(key, status, action="forwarded"):
                c.execute("INSERT INTO cc_trace_steps (created_at, request_id, seq, component, action, run_id, detail)"
                          " VALUES (%s, %s, 1, 'forward', %s, %s, %s)",
                          (now - timedelta(hours=1), str(uuid.uuid4()), action, ids[key], json.dumps({"status": status})))
            fwd("a", 200)
            fwd("a", 500)
            fwd("a_sub", 429)
            fwd("b", 200)
            fwd("other", 200)
            fwd("other", 200)

            def use(key, model, tin, tout):
                c.execute("INSERT INTO cc_llm_usage (created_at, agent_id, model, input_tokens, output_tokens, run_id)"
                          " VALUES (%s, 'x', %s, %s, %s, %s)", (now - timedelta(hours=1), model, tin, tout, ids[key]))
            use("a", "claude-sonnet-4-5", 1000, 100)
            use("a_sub", "claude-sonnet-4-5", 500, 50)
            use("b", "claude-haiku-4-5", 300, 30)
            use("other", "claude-sonnet-4-5", 7000, 700)
            c.commit()
        yield _DashboardDB(d), ids, spans, d


def _fam(db, ids, *keys):
    return [str(r[0]) for r in db.resolve_scope({"runs": [ids[k] for k in keys], "session": ""})]


def test_stats_unscoped_is_the_last_24_hours_and_scoped_is_the_runs_whole_life(world):
    db, ids, _, _ = world
    assert db.query_stats()["total_calls"] == 4
    one = db.query_stats(_fam(db, ids, "a"))  # a and its subagent, including the 9-day-old packet
    assert one["total_calls"] == 3 and one["tokens_saved"] == 100 + 100 + 50 - 40 - 60 - 10
    assert db.query_stats(_fam(db, ids, "b"))["total_calls"] == 1
    assert db.query_stats(_fam(db, ids, "a", "b"))["total_calls"] == 4


def test_spans_are_the_spans_recorded_for_the_runs(world):
    db, ids, spans, _ = world
    assert len(db.query_spans(50)) == 4
    got = db.query_spans(50, _fam(db, ids, "a"))
    assert spans["a"] in {s["span_id"] for s in got} and len(got) == 2 and all(s["agent_id"] == "agent-a" for s in got)
    assert db.query_spans(1, _fam(db, ids, "a"))[0]["span_id"] == spans["a"], "newest first, limit kept"
    assert {s["span_id"] for s in db.query_spans(50, _fam(db, ids, "b"))} == {spans["b"]}


def test_llm_usage_is_the_runs_rows_only(world):
    db, ids, _, _ = world
    u = db.query_llm_usage(168, None, run_ids=_fam(db, ids, "a"))
    assert u["totals"]["requests"] == 2 and u["totals"]["input_tokens"] == 1500
    assert [m["model"] for m in u["models"]] == ["claude-sonnet-4-5"]
    both = db.query_llm_usage(168, None, run_ids=_fam(db, ids, "a", "b"))
    assert both["totals"]["requests"] == 3 and {m["model"] for m in both["models"]} == {"claude-sonnet-4-5", "claude-haiku-4-5"}
    assert db.query_llm_usage(168)["totals"]["requests"] == 4, "overall read unchanged"


def test_evaluation_and_reliability_of_a_scope_match_the_runs(world):
    db, ids, _, _ = world
    f = {"run_ids": _fam(db, ids, "a")}
    ev = db.query_evaluation("24h", f)
    assert ev["scored"] == 2 and ev["avg_score"] == pytest.approx(0.7, abs=1e-3) and ev["drift_alerts"] is None
    assert {a["agent_id"] for a in ev["by_agent"]} == {"agent-a", "agent-sub"}
    rel = db.query_reliability("24h", f)
    assert rel["requests"] == 3 and rel["failed"] == 2 and rel["rate_limited"] == 1 and rel["server_errors"] == 1
    assert db.query_reliability("24h", None)["requests"] == 6


def test_runs_behind_lists_each_root_run_with_its_facts_and_sums_to_the_figure(world):
    db, ids, _, _ = world
    out = db.query_scope_runs_behind({"runs": [], "session": "sess-1"}, "evaluation")
    assert out["run_count"] == 2 and out["family_count"] == 3 and out["total"] == 3
    by = {r["run_id"]: r for r in out["runs"]}
    assert by[ids["a"]]["scored"] == 2 and by[ids["a"]]["subagents"] == 1 and by[ids["a"]]["avg_score"] == pytest.approx(0.7)
    assert by[ids["b"]]["scored"] == 1
    assert [r["run_id"] for r in out["runs"]][0] == ids["a"], "most facts first"
    ev = db.query_evaluation("24h", {"run_ids": _fam(db, ids, "a", "b")})
    assert ev["scored"] == out["total"], "the list adds up to the page figure"
    rel = db.query_scope_runs_behind({"runs": [ids["a"]], "session": ""}, "reliability")
    assert rel["runs"][0]["requests"] == 3 and rel["runs"][0]["failed"] == 2
    tel = db.query_scope_runs_behind({"runs": [ids["a"]], "session": ""}, "telemetry")
    assert tel["runs"][0]["packets"] == 3 and tel["runs"][0]["avg_quality"] == pytest.approx((0.9 + 0.7 + 0.5) / 3, abs=1e-3)
    use = db.query_scope_runs_behind({"runs": [ids["a"]], "session": ""}, "usage")
    assert use["runs"][0]["calls"] == 2 and use["runs"][0]["input_tokens"] == 1500
    assert db.query_scope_runs_behind({"runs": [str(uuid.uuid4())], "session": ""}, "usage") is None


def test_shared_mode_keeps_only_runs_inside_the_run_set(world):
    import psycopg
    db, ids, _, dsn = world
    with psycopg.connect(dsn) as c:
        cat = store.create_catalog(c, "Finance", "setup")
        ns = store.create_namespace(c, cat, "Payroll", "setup")
        store.assign_runs(c, ns, [ids["a"]], "setup")
        c.commit()
    mine = {"workspace": "ws_default", "namespaces": [ns], "org_wide": False}
    nothing = {"workspace": "ws_default", "namespaces": [], "org_wide": False}
    assert db.query_scope_runs_behind({"runs": [], "session": "sess-1"}, "evaluation", mine)["run_count"] == 1
    assert db.query_scope_runs_behind({"runs": [ids["b"]], "session": ""}, "evaluation", mine) is None
    assert db.query_scope_runs_behind({"runs": [ids["other"]], "session": ""}, "usage", mine) is None
    assert db.query_scope_runs_behind({"runs": [ids["a"]], "session": ""}, "usage", nothing) is None
