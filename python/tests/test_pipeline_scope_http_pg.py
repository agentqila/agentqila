"""The agent pipeline routes over HTTP on a scratch Postgres (shared mode): a workspace member reads only its own workspace's
runs, a non-member and another workspace's path are refused (leakage), and an unknown agent is an honest empty state."""
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from _scratch_pg import requires_postgres
from test_workspace_api_pg import w, _h  # noqa: F401  (the fixture)
from context_compiler import application_store

pytestmark = requires_postgres


def _conn(w):
    import psycopg
    return psycopg.connect(w.dsn)


def _seed(conn, ws, agent, requests, app="app_1"):
    run = str(uuid.uuid4())
    span = str(uuid.uuid4())
    conn.execute("INSERT INTO cc_runs (run_id, client, started_at) VALUES (%s, 'x', NOW())", (run,))
    conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id) VALUES (%s, %s)", (run, ws))
    conn.execute("INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, kind, name) "
                 "VALUES (%s, 'a', NOW(), NOW(), %s, 'llm', 'x')", (span, run))
    conn.execute("INSERT INTO cc_run_agents (run_id, agent_name, workspace_id, application_id) VALUES (%s, %s, %s, %s)",
                 (run, agent, ws, app))
    for i in range(requests):
        conn.execute("INSERT INTO cc_trace_steps (created_at, request_id, seq, component, action, run_id, span_id, detail) "
                     "VALUES (%s, %s, 1, 'log_collapse', 'applied', %s, %s, '{}')",
                     (datetime.now(timezone.utc) - timedelta(minutes=5), str(uuid.uuid4()), run, span))
    return run


@pytest.fixture
def seeded(w):
    with _conn(w) as conn:
        conn.execute(application_store.SCHEMA)
        from context_compiler import workspace_store as wstore
        other = wstore.create_workspace(conn, "Beta", "", [{"catalog": w.fin_cat, "access": "read_write"}], w.fin_ns, [], [], False, "setup")
        mine = _seed(conn, w.ws, "planner", 2)
        _seed(conn, other, "planner", 5)   # the same agent name in a workspace the caller is not in
        conn.commit()
    w.other = other
    return mine


def test_a_member_reads_only_its_own_workspaces_runs(w, seeded):
    r = w.c.get(f"/api/w/{w.ws}/agent-registry/planner/pipeline-graph?range=all", headers=_h(w, "alice"))
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["scope"]["kind"] == "agent" and d["scope"]["runs"] == 1 and d["graph"]["requests"] == 2
    f = w.c.get(f"/api/w/{w.ws}/agent-registry/planner/pipeline-fired?component=log_collapse", headers=_h(w, "alice")).json()
    assert [x["run_id"] for x in f["runs"]] == [seeded] and len(f["requests"]) == 2


def test_another_workspace_and_a_non_member_are_refused(w, seeded):
    assert w.c.get(f"/api/w/{w.other}/agent-registry/planner/pipeline-graph", headers=_h(w, "alice")).status_code in (403, 404)
    assert w.c.get(f"/api/w/{w.other}/agent-registry/planner/pipeline-fired?component=log_collapse",
                   headers=_h(w, "alice")).status_code in (403, 404)
    assert w.c.get(f"/api/w/{w.ws}/agent-registry/planner/pipeline-graph", headers=_h(w, "out")).status_code in (403, 404)


def test_an_unknown_agent_is_an_empty_state_and_input_is_checked(w, seeded):
    d = w.c.get(f"/api/w/{w.ws}/agent-registry/nobody/pipeline-graph", headers=_h(w, "alice")).json()
    assert d["graph"] is None and d["scope"]["state"] == "empty" and d["scope"]["reason"].startswith("no pipeline data")
    assert w.c.get(f"/api/w/{w.ws}/agent-registry/planner/pipeline-graph?range=forever", headers=_h(w, "alice")).status_code == 400
    assert w.c.get(f"/api/w/{w.ws}/agent-registry/planner/pipeline-fired?component=zzz", headers=_h(w, "alice")).status_code == 400
    assert w.c.get(f"/api/w/{w.ws}/agent-registry/planner/pipeline-graph?application=app_none", headers=_h(w, "alice")).json()["graph"] is None
