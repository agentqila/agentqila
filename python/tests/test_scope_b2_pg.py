"""The run / runs / session scope on a scratch Postgres database: rule firings (list and analytics), the Security reads
(safety, moderation) and the scope's root-run list, in local mode and with a workspace run set (shared mode)."""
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
    with scratch_dsn("cc_scope_b2") as d:
        with psycopg.connect(d) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            ids = {k: str(uuid.uuid4()) for k in ("a", "a_sub", "b", "other")}

            def run(key, parent, session, title, tool_use="", turns=3):
                c.execute("INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, session_id, client, title, model,"
                          " started_at, ended_at, requests, turns, input_tokens, output_tokens, cost_usd)"
                          " VALUES (%s, %s, %s, %s, 'claude-code', %s, 'm', %s, %s, 2, %s, 10, 5, 0.1)",
                          (ids[key], ids.get(parent), tool_use, session, title, now - timedelta(hours=2),
                           now - timedelta(hours=1), turns))
            run("a", None, "sess-1", "first")
            run("a_sub", "a", "", "sub", tool_use="tu1", turns=1)
            run("b", None, "sess-1", "second", turns=7)
            run("other", None, "sess-2", "elsewhere")

            def fire(rule, key, mode="enforce", root=None, minutes=1):
                rid = ids[key] if key else None
                c.execute("INSERT INTO cc_rule_firings (created_at, rule_id, run_id, root_run_id, mode, trigger, actions)"
                          " VALUES (%s, %s, %s, %s, %s, 'before_request', %s)",
                          (now - timedelta(minutes=minutes), rule, rid, ids[root] if root else rid, mode,
                           json.dumps([{"action": "warn", "outcome": "done"}])))
            fire("r.loop", "a")
            fire("r.loop", "a_sub", root="a")      # a subagent firing belongs to its root run's scope
            fire("r.loop", "b", mode="shadow")
            fire("r.pii", "other")
            fire("r.nort", None)                   # no run: overall only

            def tel(key, pii=0, secrets=0, blocked=False, guard=False):
                c.execute("INSERT INTO cc_telemetry (packet_id, agent_id, environment, timestamp, input_tokens, output_tokens,"
                          " compression_ratio, quality_score, latency_ms, pii_count, secrets_count, blocked, source_type,"
                          " source_name, guardrail_triggered, run_id) VALUES (%s, 'ag', 'dev', %s, 1, 1, 0.5, %s, 1, %s, %s,"
                          " %s, 'tool', 'x', %s, %s)",
                          (str(uuid.uuid4()), now - timedelta(days=3), 0.5 if blocked else 1.0, pii, secrets, blocked, guard,
                           ids[key] if key else None))
            tel("a", pii=2, secrets=1)
            tel("a_sub", pii=1, blocked=True, guard=True)
            tel("b", pii=4)
            tel("other", pii=100)
            tel(None, pii=1000)                     # no run id: never part of a scope
            c.execute("INSERT INTO cc_guardrail_events (agent_id, timestamp, rule_name, action_taken, source_type, run_id)"
                      " VALUES ('ag', %s, 'rule-x', 'block', 'tool', %s)", (now, ids["a"]))
            c.commit()
        yield _DashboardDB(d), ids, d, now


def test_firings_of_a_run_include_its_subagent_runs_and_nothing_else(world):
    db, ids, _, _ = world
    a_ids = [ids["a"], ids["a_sub"]]
    rows = db.rule_firings(None, None, 100, run_ids=a_ids)
    assert sorted(r["run_id"] for r in rows) == sorted(a_ids) and {r["rule_id"] for r in rows} == {"r.loop"}
    assert len(db.rule_firings(None, None, 100)) == 5, "overall is unchanged"
    assert len(db.rule_firings(None, None, 100, run_ids=[ids["b"], ids["other"]])) == 2
    assert db.rule_firings("r.pii", None, 100, run_ids=a_ids) == []


def test_analytics_scoped_counts_only_the_scope_and_names_its_runs(world):
    db, ids, _, now = world
    out = db.rule_firing_analytics("7d", runs_filter={"run_ids": [ids["a"], ids["a_sub"], ids["b"]]}, now=now)
    assert out["total"]["count"] == 3 and out["total"]["unlinked"] == 0
    assert out["total"]["run_ids"] == sorted([ids["a"], ids["b"]]), "grouped under the root run"
    assert [r["rule_id"] for r in out["top_rules"]] == ["r.loop"]
    assert {c["key"] for c in out["by_mode"]} == {"enforce", "shadow"}
    assert [r["run_id"] for r in out["top_runs"]][0] == ids["a"]
    overall = db.rule_firing_analytics("7d", now=now)
    assert overall["total"]["count"] == 5 and overall["total"]["unlinked"] == 1


def test_analytics_in_shared_mode_scope_cannot_widen_the_run_set(world):
    import psycopg
    db, ids, dsn, now = world
    with psycopg.connect(dsn) as c:
        cat = store.create_catalog(c, "Finance", "setup")
        ns = store.create_namespace(c, cat, "Payroll", "setup")
        store.assign_runs(c, ns, [ids["a"]], "setup")
        c.commit()
    mine = {"workspace": "ws_default", "namespaces": [ns], "org_wide": False}
    rows = db.resolve_scope({"runs": [ids["a"], ids["other"]], "session": ""}, mine)
    assert {str(r[0]) for r in rows} == {ids["a"], ids["a_sub"]}, "the run outside the run set is dropped before any read"
    out = db.rule_firing_analytics("7d", runs_filter={"run_ids": [str(r[0]) for r in rows]}, now=now)
    assert out["total"]["count"] == 2


def test_safety_of_a_scope_sums_only_rows_that_carry_its_run_ids(world):
    db, ids, _, _ = world
    out = db.query_safety(run_ids=[ids["a"], ids["a_sub"]])
    assert (out["total_pii"], out["total_secrets"], out["blocks"], out["guardrail_count"]) == (3, 1, 1, 1)
    assert out["scope"]["runs_in_scope"] == 2 and out["scope"]["runs_with_rows"] == 2 and out["scope"]["lifetime"] is True
    assert {r["run_id"]: r["pii"] for r in out["scope"]["runs"]} == {ids["a"]: 2, ids["a_sub"]: 1}
    assert [e["rule_name"] for e in out["guardrail_events"]] == ["rule-x"] and out["guardrail_events"][0]["run_id"] == ids["a"]
    both = db.query_safety(run_ids=[ids["a"], ids["a_sub"], ids["b"], ids["other"]])
    assert both["total_pii"] == 107, "the row with no run id (1000) is never counted in a scope"
    assert db.query_safety(run_ids=[ids["b"]])["guardrail_events"] == []
    assert db.query_safety()["total_pii"] == 0, "overall stays the last 24 hours (the seeded rows are 3 days old)"


def test_moderation_of_a_scope(world):
    db, ids, _, _ = world
    out = db.query_moderation(run_ids=[ids["a"], ids["a_sub"]])
    assert out["total_scanned"] == 2 and out["total_blocked"] == 1 and out["scope"]["runs_with_rows"] == 2
    assert db.query_moderation(run_ids=[ids["b"]])["total_blocked"] == 0


def test_scope_runs_lists_the_root_runs_with_turns_and_subagent_counts(world):
    db, ids, _, _ = world
    out = db.query_scope_runs({"runs": [], "session": "sess-1"})
    assert out["runs_total"] == 2 and out["family_count"] == 3 and out["kind"] == "session"
    by = {r["run_id"]: r for r in out["runs"]}
    assert set(by) == {ids["a"], ids["b"]} and by[ids["a"]]["subagents"] == 1 and by[ids["b"]]["turns"] == 7
    assert by[ids["a"]]["session_id"] == "sess-1" and by[ids["a"]]["title"] == "first"
    one = db.query_scope_runs({"runs": [ids["a_sub"]], "session": ""})
    assert [r["run_id"] for r in one["runs"]] == [ids["a_sub"]]
    assert db.query_scope_runs({"runs": [str(uuid.uuid4())], "session": ""}) is None
    nothing = {"workspace": "ws_default", "namespaces": [], "org_wide": False}
    assert db.query_scope_runs({"runs": [], "session": "sess-1"}, nothing) is None
