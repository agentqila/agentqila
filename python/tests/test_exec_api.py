"""GET /api/runs/{id}/execution and the `execution_summary` of the run detail and delegation answers (embedded
auto-instrumentation Tasks 19, 20, 22): same scope as the run detail, the filters the dashboard sends, nothing existing
dropped, and the cost reconciliation (root rollup == unique charged requests == sum of node self usage).
Postgres tests run on a scratch database (the shared-mode world of test_workspace_scope)."""
from __future__ import annotations

import json
import uuid

import pytest

from _scratch_pg import requires_postgres

pytest.importorskip("fastapi")

from test_workspace_scope import _get, ws_world  # noqa: E402,F401

T0 = 1_800_000_000_000
#: request id -> (micros, input tokens, output tokens); "req_other" is charged in the workspace but not in the run.
CHARGES = {"req1": (2_000_000, 100, 50), "req2": (1_000_000, 200, 80), "req_other": (7_000_000, 999, 999)}
#: Keys of the answers before `execution_summary` existed: none may be dropped or renamed.
DELEGATION_KEYS = {"run_id", "available", "client", "client_label", "root", "family_cost_usd", "family_scope",
                   "family_scope_note", "attribution", "redacted_descendants", "redacted_note", "types",
                   "tool_error_rate_basis", "time", "truncated", "redone_partial", "node_cap"}
DETAIL_KEYS = {"run"}  # plus whatever else the detail carries; see test body
SUMMARY_KEYS = {"nodes", "failed", "recovered_failures", "approvals_pending", "coverage_ratio"}


def _seed(conn, ws, run):
    """wf > team > agent > {model call m1, model call m2 (retried once, one physical request), tool t1 (failed then
    ok), approval ap (waiting)}; plus a sibling agent `bad` that failed."""
    n = [0]

    def ev(xid, phase, ty, dt, parent=None, **fact):
        n[0] += 1
        attempt = fact.pop("attempt", None)
        op = fact.pop("op_id", None)
        conn.execute(
            "INSERT INTO cc_exec_events (workspace_id, event_id, run_id, exec_id, parent_exec_id, type, phase, label, "
            "op_id, attempt, ts, links, fact) VALUES (%s, %s, %s::uuid, %s, %s, %s, %s, NULL, %s, %s, "
            "to_timestamp(%s / 1000.0), '{}', %s::jsonb)",
            (ws, f"{run[:8]}-{n[0]}", run, xid, parent, ty, phase, op, attempt, T0 + dt, json.dumps(fact)))

    ev("wf", "started", "workflow", 0)
    ev("tm", "started", "team", 1, "wf")
    ev("ag", "started", "agent", 2, "tm")
    ev("m1", "started", "model_call", 3, "ag", request_id="req1")
    ev("m1", "succeeded", "model_call", 4, "ag", request_id="req1")
    ev("m2", "started", "model_call", 5, "ag", op_id="op_m2", attempt=1, request_id="req2")
    ev("m2", "failed", "model_call", 6, "ag", op_id="op_m2", attempt=1, request_id="req2", error_class="Timeout")
    ev("m2", "started", "model_call", 7, "ag", op_id="op_m2", attempt=2, request_id="req2")
    ev("m2", "succeeded", "model_call", 8, "ag", op_id="op_m2", attempt=2, request_id="req2")
    ev("t1", "started", "tool", 9, "ag", op_id="op_t1", attempt=1, tool="db")
    ev("t1", "failed", "tool", 10, "ag", op_id="op_t1", attempt=1, error_class="Timeout")
    ev("t1", "started", "tool", 11, "ag", op_id="op_t1", attempt=2, tool="db")
    ev("t1", "succeeded", "tool", 12, "ag", op_id="op_t1", attempt=2)
    ev("ap", "requested", "approval", 13, "ag")
    ev("ap", "waiting", "approval", 14, "ag")
    ev("bad", "started", "agent", 15, "tm")
    ev("bad", "failed", "agent", 16, "tm", error_class="Boom")
    ev("ag", "succeeded", "agent", 20, "tm")
    for rid, (micros, i, o) in CHARGES.items():
        conn.execute("INSERT INTO cc_runtime_charges (workspace_id, request_id, period, model, input_tokens, "
                     "output_tokens, micros) VALUES (%s, %s, '2026-11', 'm', %s, %s, %s) ON CONFLICT DO NOTHING",
                     (ws, rid, i, o, micros))


@pytest.fixture
def world(ws_world):  # noqa: F811
    import psycopg
    w = ws_world
    with psycopg.connect(w.dsn) as conn:
        _seed(conn, w.ws_fin, w.fin[0])
        conn.commit()
    w.run = w.fin[0]
    return w


def _exec(w, who="fin", ws=None, run=None, query=""):
    return _get(w, who, f"/api/runs/{run or w.run}/execution{query}", ws or w.ws_fin)


@requires_postgres
def test_execution_route_returns_the_tree_with_the_filters_the_dashboard_sends(world):
    r = _exec(world)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["schema"] == "cc/exec-tree/v1" and d["coverage"]["nodes"] == 8 and d["matched"] == 8
    assert d["page"]["next"] is None and d["truncated"] is False and d["cost_note"]

    def ids(q):
        x = _exec(world, query=q)
        assert x.status_code == 200, x.text
        return [n["exec_id"] for n in x.json()["nodes"]]
    assert ids("?type=agent") == ["ag", "bad"] and ids("?type=tool") == ["t1"]
    assert set(ids("?status=failed")) == {"m2", "t1", "bad"}  # a recovered failure still matches
    assert ids("?tool=db") == ["t1"]
    assert set(ids("?retries=yes")) == {"m2", "t1"}          # attempts > 1 or a recovered failure
    assert set(ids("?retries=recovered")) == {"m2", "t1"}
    assert ids("?approval=waiting") == ["ap"] and ids("?type=approval&approval=waiting") == ["ap"]
    assert ids("?type=tool&retries=yes&status=failed") == ["t1"]
    assert _exec(world, query="?retries=maybe").status_code == 400
    # paging: every matching node on exactly one page
    seen, cur = [], ""
    while True:
        p = _exec(world, query=f"?limit=3&cursor={cur}").json()
        seen += [n["exec_id"] for n in p["nodes"]]
        cur = p["page"]["next"]
        if not cur:
            break
    assert len(seen) == 8 and len(set(seen)) == 8


@requires_postgres
def test_usage_fields_are_the_ones_the_dashboard_reads(world):
    by = {n["exec_id"]: n for n in _exec(world).json()["nodes"]}
    for key in ("cost_usd", "input_tokens", "output_tokens"):
        assert key in by["m1"]["self_usage"] and key in by["wf"]["rollup_usage"]
    assert by["m1"]["cost_basis"] and by["wf"]["cost_basis"]


@requires_postgres
def test_a_run_outside_the_callers_scope_reads_as_the_run_detail_does(world):
    w = world
    for who, ws in (("sup", w.ws_sup), ("fin", w.ws_sup), ("sup", w.ws_fin)):
        missing = _get(w, who, f"/api/runs/{uuid.uuid4()}/execution", ws)
        got = _exec(w, who, ws)
        detail = _get(w, who, f"/api/runs/{w.run}", ws)
        assert got.status_code == detail.status_code == 404, (who, got.status_code, detail.status_code)
        assert got.content == missing.content == detail.content
    assert _exec(world, run="nope").status_code == 400
    # another workspace's events never leak into a run of this one
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        _seed(conn, w.ws_sup, w.sup[0])
        conn.commit()
    d = _exec(w, "fin", w.ws_fin, run=w.fin[2]).json()  # (fin[1] has a proxy usage row: its partial view is tested in test_exec_proxy)
    assert d["coverage"]["nodes"] == 0 and d["nodes"] == [] and d["source"] == "none"
    assert _exec(w, "sup", w.ws_sup, run=w.sup[0]).json()["coverage"]["nodes"] == 8


@requires_postgres
def test_run_detail_and_delegation_gain_execution_summary_and_lose_nothing(world):
    w = world
    for tail, want in (("", DETAIL_KEYS), ("/delegation", DELEGATION_KEYS)):
        d = _get(w, "fin", f"/api/runs/{w.run}{tail}", w.ws_fin).json()
        assert want <= set(d), want - set(d)
        if not tail:  # the detail's own run object keeps its fields
            assert {"status", "total_cost_usd", "subagents", "total_llm_requests"} <= set(d["run"])
        assert set(d["execution_summary"]) - {"available"} == SUMMARY_KEYS
        s = d["execution_summary"]
        assert s["nodes"] == 8 and s["failed"] == 1 and s["recovered_failures"] == 2 and s["approvals_pending"] == 1
        assert 0 < s["coverage_ratio"] < 1  # wf, tm, ap never ended
    # a run with no execution events: zero, no invented ratio; the other fields are still all there
    d = _get(w, "fin", f"/api/runs/{w.fin[1]}/delegation", w.ws_fin).json()
    assert DELEGATION_KEYS <= set(d) and d["execution_summary"]["nodes"] == 0
    assert d["execution_summary"]["coverage_ratio"] is None


@requires_postgres
def test_cost_reconciles_across_rollup_charges_and_node_self_usage(world):
    import psycopg
    w = world
    d = _exec(w, query="?limit=1000").json()
    nodes = d["nodes"]
    roll = d["rollup"]["usage"]
    with psycopg.connect(w.dsn) as conn:
        rows = conn.execute("SELECT micros, input_tokens, output_tokens FROM cc_runtime_charges WHERE workspace_id = %s "
                            "AND request_id = ANY(%s)", (w.ws_fin, ["req1", "req2"])).fetchall()
        named = conn.execute("SELECT DISTINCT fact->>'request_id' FROM cc_exec_events WHERE workspace_id = %s AND "
                             "run_id = %s::uuid AND fact ? 'request_id'", (w.ws_fin, w.run)).fetchall()
    assert sorted(r[0] for r in named) == ["req1", "req2"]  # the retried call names one physical request
    charged = (sum(r[0] for r in rows) / 1e6, sum(r[1] for r in rows), sum(r[2] for r in rows))
    assert charged == (3.0, 300, 130)  # req_other (another run) is not in it
    assert roll["requests"] == 2  # the retried call is counted once, not per attempt
    assert (roll["cost_usd"], roll["input_tokens"], roll["output_tokens"]) == charged
    selfs = [n["self_usage"] for n in nodes]
    assert (sum(u.get("cost_usd") or 0 for u in selfs), sum(u["input_tokens"] for u in selfs),
            sum(u["output_tokens"] for u in selfs)) == charged
    by = {n["exec_id"]: n for n in nodes}
    assert by["m2"]["self_usage"]["input_tokens"] == 200 and len(by["m2"]["attempts"]) == 2
    for xid in ("wf", "tm", "ag", "bad"):  # structure is not billed: only model calls carry usage
        u = by[xid]["self_usage"]
        assert u.get("cost_usd") in (None, 0) and u["input_tokens"] == 0 and u["output_tokens"] == 0, (xid, u)
    u = by["wf"]["rollup_usage"]
    assert (u["cost_usd"], u["input_tokens"], u["output_tokens"]) == charged
    assert d["cost_basis"] == "measured"
