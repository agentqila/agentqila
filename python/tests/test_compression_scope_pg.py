"""The shared run / session scope on a scratch Postgres database: _DashboardDB.resolve_scope, query_compression_scope,
query_scope_sessions and the scoped series reads, in local mode and with a workspace run set (shared mode)."""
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
    with scratch_dsn("cc_scope") as d:
        with psycopg.connect(d) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            ids = {k: str(uuid.uuid4()) for k in ("a", "a_sub", "b", "other", "nosess")}

            def run(key, parent, session, saved, title, client="claude-code", minutes=0, tool_use=""):
                c.execute("INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, session_id, client, title, model,"
                          " started_at, ended_at, requests, input_tokens, cache_read_tokens, output_tokens,"
                          " compression_tokens_saved, compression_tokens_added, compression_usd_saved)"
                          " VALUES (%s, %s, %s, %s, %s, %s, 'm', %s, %s, 2, %s, 0, 5, %s, 1, %s)",
                          (ids[key], ids.get(parent), tool_use, session, client, title,
                           now - timedelta(hours=2) + timedelta(minutes=minutes), now - timedelta(hours=1) + timedelta(minutes=minutes),
                           1000, saved, saved * 0.001))
            run("a", None, "sess-1", 300, "first prompt")
            run("a_sub", "a", "", 100, "sub", tool_use="tu1")  # a subagent follows its parent's session
            run("b", None, "sess-1", 50, "second conversation", minutes=30)
            run("other", None, "sess-2", 900, "elsewhere", client="codex")
            run("nosess", None, "", 7, "no session recorded")

            def step(run_key, comp, action, before, after, saved=None, agent="ag-" + "x"):
                detail = {"usd_saved": 0.01}
                if saved is not None:
                    detail.update(compression_tokens_saved=saved, compression_usd_saved=saved * 0.001)
                c.execute("INSERT INTO cc_trace_steps (created_at, request_id, seq, component, action, run_id, agent_id,"
                          " tokens_before, tokens_after, detail) VALUES (%s, %s, 1, %s, %s, %s, %s, %s, %s, %s)",
                          (now - timedelta(hours=1), str(uuid.uuid4()), comp, action, ids[run_key], agent, before, after,
                           json.dumps(detail)))
            step("a", "log_collapse", "applied", 500, 200, saved=300, agent="agent-a")
            step("a_sub", "dedup", "applied", 200, 100, saved=100, agent="agent-sub")
            step("b", "log_collapse", "applied", 100, 50, saved=50, agent="agent-a")
            step("other", "log_collapse", "applied", 1000, 100, saved=900, agent="agent-o")
            c.commit()
        yield _DashboardDB(d), ids, d


def test_a_run_is_summed_with_its_subagent_runs_and_lists_the_run_behind_it(world):
    db, ids, _ = world
    out = db.query_compression_scope({"runs": [ids["a"]], "session": ""})
    assert out["compression"]["tokens_saved"] == 400 and out["compression"]["tokens_added"] == 2
    assert out["run_count"] == 1 and out["family_count"] == 2 and out["lifetime"] is True
    assert [r["run_id"] for r in out["runs"]] == [ids["a"]] and out["runs"][0]["subagents"] == 1
    assert out["runs"][0]["tokens_saved"] == 400
    stages = {n["id"]: n for n in out["graph"]["nodes"] if n["id"] in ("log_collapse", "dedup")}
    assert stages["log_collapse"]["tokens_saved"] == 300 and stages["dedup"]["tokens_saved"] == 100
    assert {a["agent_id"]: a["tokens_saved"] for a in out["by_agent"]} == {"agent-a": 300, "agent-sub": 100}


def test_a_session_is_the_sum_of_its_runs_and_nothing_else(world):
    db, ids, _ = world
    out = db.query_compression_scope({"runs": [], "session": "sess-1"})
    assert out["compression"]["tokens_saved"] == 450 and out["run_count"] == 2 and out["family_count"] == 3
    assert {r["run_id"] for r in out["runs"]} == {ids["a"], ids["b"]}
    assert [r["tokens_saved"] for r in out["runs"]] == [400, 50]  # largest first
    assert out["without_session"] == 0
    assert db.query_compression_scope({"runs": [], "session": "nope"}) is None
    assert db.query_compression_scope({"runs": [str(uuid.uuid4())], "session": ""}) is None


def test_the_overall_total_equals_the_sum_of_every_session_and_the_unplaced_runs(world):
    db, ids, _ = world
    every = [s["tokens_saved"] for s in db.query_scope_sessions()["sessions"]]
    assert sorted(every) == [450, 900]
    d = db.query_scope_sessions()
    assert d["runs_without_session"] == 1 and d["runs_total"] == 4


def test_the_session_picker_lists_recent_first_and_searches(world):
    db, ids, _ = world
    d = db.query_scope_sessions()
    s1 = next(s for s in d["sessions"] if s["session_id"] == "sess-1")
    assert s1["runs"] == 2 and s1["run_family"] == 3 and s1["client"] == "claude-code" and s1["title"] == "first prompt"
    assert [s["session_id"] for s in db.query_scope_sessions("codex")["sessions"]] == ["sess-2"]
    assert [s["session_id"] for s in db.query_scope_sessions("second conv")["sessions"]] == ["sess-1"]
    assert db.query_scope_sessions("100%_")["sessions"] == [], "like wildcards are matched literally"


def test_scoped_series_reads_use_the_resolved_ids(world):
    db, ids, _ = world
    f = {"run_ids": [ids["a"], ids["a_sub"]]}
    by = db.query_compression_breakdown("24h", f)
    assert sum(a["tokens_saved"] for a in by["by_agent"]) == 400
    sr = db.query_series("tokens_saved", "30d", f)
    assert sum(p["value"] for p in sr["points"]) == 400
    unscoped = db.query_series("tokens_saved", "30d", None)
    assert sum(p["value"] for p in unscoped["points"]) == 1350


def test_shared_mode_scope_keeps_only_runs_inside_the_run_set(world):
    import psycopg
    db, ids, dsn = world
    with psycopg.connect(dsn) as c:
        cat = store.create_catalog(c, "Finance", "setup")
        ns = store.create_namespace(c, cat, "Payroll", "setup")
        store.assign_runs(c, ns, [ids["a"], ids["b"]], "setup")
        c.commit()
    mine = {"workspace": "ws_default", "namespaces": [ns], "org_wide": False}
    nothing = {"workspace": "ws_default", "namespaces": [], "org_wide": False}
    assert len(db.resolve_scope({"runs": [], "session": "sess-1"}, mine)) == 3
    assert db.resolve_scope({"runs": [], "session": "sess-2"}, mine) == []
    assert db.resolve_scope({"runs": [ids["other"]], "session": ""}, mine) == []
    assert db.resolve_scope({"runs": [ids["a"]], "session": ""}, nothing) == []
    assert db.query_compression_scope({"runs": [], "session": "sess-2"}, mine) is None
    assert [s["session_id"] for s in db.query_scope_sessions("", 50, mine)["sessions"]] == ["sess-1"]
    assert db.query_scope_sessions("", 50, nothing)["sessions"] == []
