"""The execution-tree read model (plan Task 4): events written through the ingest path, read back on a NEW connection
through `exec_tree.tree`, reduced by the Rust core. Postgres tests run on a scratch database."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

from context_compiler import embedded_core, exec_tree, runtime_api

WS = "ws_agents"
FACTS = {"org": "org_default", "workspace": WS, "principal": "fin", "chain": ["fin"]}
T0 = 1_800_000_000_000


@pytest.fixture
def pg():
    import psycopg
    from context_compiler import catalog_store as store
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_extree") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES (%s, 'org_default', 'A') "
                         "ON CONFLICT DO NOTHING", (WS,))
            conn.commit()
        yield dsn, psycopg


def write(conn, batch):
    out = embedded_core.handle("ingest_check", batch=batch, facts=FACTS)
    assert out.get("ok") is True and not out["refused"], out
    b = runtime_api._Batch(conn, SimpleNamespace(workspace=WS, credential_id=None, principal="p_test"), "host1", time.time())
    assert [b.write(r) for r in out["accepted"]] == [None] * len(out["accepted"])


_n = [0]


def ev(exec_id, phase, type="tool", dt=0, **kw):
    _n[0] += 1
    return {"kind": "exec", "v": 1, "event_id": f"ev{_n[0]}", "run_id": "run_1", "ts": T0 + dt, "exec_id": exec_id,
            "type": type, "phase": phase, **kw}


def workflow(n_agents=5):
    """root workflow > n agents; agent a0 has a tool that fails once then succeeds, a1 a denied tool."""
    out = [ev("wf", "started", "workflow"), ev("wf", "succeeded", "workflow", dt=900)]
    for i in range(n_agents):
        out += [ev(f"a{i}", "started", "agent", dt=10 + i, parent_exec_id="wf", label=f"agent{i}"),
                ev(f"a{i}", "succeeded", "agent", dt=800 + i, parent_exec_id="wf")]
    out += [ev("t1", "started", "tool", dt=20, parent_exec_id="a0", op_id="op1", attempt=1, tool="db",
               retry_layer="tool"),
            ev("t1", "failed", "tool", dt=30, parent_exec_id="a0", op_id="op1", attempt=1, error_class="Timeout",
               duration_ms=10),
            ev("t1", "started", "tool", dt=40, parent_exec_id="a0", op_id="op1", attempt=2, tool="db"),
            ev("t1", "succeeded", "tool", dt=50, parent_exec_id="a0", op_id="op1", attempt=2, duration_ms=10),
            ev("t2", "denied", "tool", dt=25, parent_exec_id="a1", tool="shell", policy_request_id="pol1"),
            ev("m1", "started", "model_call", dt=15, parent_exec_id="a0", request_id="req1"),
            ev("m1", "succeeded", "model_call", dt=18, parent_exec_id="a0", request_id="req1")]
    return out


def read(dsn, psycopg, **kw):
    with psycopg.connect(dsn) as conn:  # a fresh connection each time: nothing cached in the writer
        return exec_tree.tree(conn, WS, "run_1", **kw)


@requires_postgres
def test_restart_readback_gives_the_same_tree(pg):
    dsn, psycopg = pg
    with psycopg.connect(dsn) as conn:
        write(conn, workflow())
        conn.commit()
    a = read(dsn, psycopg)
    b = read(dsn, psycopg)
    assert a == b and a["schema"] == "cc/exec-tree/v1" and a["available"] is True
    assert a["coverage"]["nodes"] == 9 and a["coverage"]["with_terminal"] == 9
    assert a["coverage"]["missing_parent"] == 0 and a["cost_basis"] and a["cost_note"]
    by = {n["exec_id"]: n for n in a["nodes"]}
    assert by["t1"]["status"] == "succeeded" and by["t1"]["recovered_failure"] is True and len(by["t1"]["attempts"]) == 2
    assert by["t2"]["status"] == "denied" and by["t2"]["executed"] is False


@requires_postgres
def test_replayed_and_shuffled_uploads_give_the_same_tree(pg):
    dsn, psycopg = pg
    events = workflow()
    with psycopg.connect(dsn) as conn:
        write(conn, list(reversed(events)))  # children before parents, terminal before start
        write(conn, events)                  # and the same events again
        conn.commit()
    got = read(dsn, psycopg)
    with psycopg.connect(dsn) as conn:
        conn.execute("DELETE FROM cc_exec_events")
        write(conn, events)
        conn.commit()
    assert got == read(dsn, psycopg) and got["coverage"]["nodes"] == 9


@requires_postgres
def test_pagination_returns_every_node_once(pg):
    dsn, psycopg = pg
    with psycopg.connect(dsn) as conn:
        write(conn, workflow())
        conn.commit()
    seen, cursor, pages = [], None, 0
    while True:
        p = read(dsn, psycopg, limit=4, cursor=cursor)
        seen += [n["exec_id"] for n in p["nodes"]]
        pages += 1
        assert p["coverage"]["nodes"] == 9  # coverage always describes the whole run
        cursor = p["page"]["next"]
        if cursor is None:
            break
    assert pages == 3 and len(seen) == 9 and len(set(seen)) == 9
    assert [n["exec_id"] for n in read(dsn, psycopg, limit=1000)["nodes"]] == seen


@requires_postgres
def test_status_failed_still_includes_a_recovered_tool_failure(pg):
    dsn, psycopg = pg
    with psycopg.connect(dsn) as conn:
        write(conn, workflow())
        conn.commit()
    p = read(dsn, psycopg, status="failed")
    assert [n["exec_id"] for n in p["nodes"]] == ["t1"]
    assert p["nodes"][0]["status"] == "succeeded" and p["nodes"][0]["recovered_failure"] is True
    assert p["rollup"]["recovered_failures"] == 1
    assert [n["exec_id"] for n in read(dsn, psycopg, type="agent", limit=2)["nodes"]] == ["a0", "a1"]
    assert [n["exec_id"] for n in read(dsn, psycopg, tool="shell")["nodes"]] == ["t2"]


@requires_postgres
def test_a_run_that_never_ended_is_incomplete_not_success(pg):
    dsn, psycopg = pg
    with psycopg.connect(dsn) as conn:
        write(conn, [ev("wf", "started", "workflow"), ev("a0", "started", "agent", dt=5, parent_exec_id="wf")])
        conn.commit()
    p = read(dsn, psycopg)
    assert {n["status"] for n in p["nodes"]} == {"incomplete"} and p["coverage"]["ratio"] == 0


@requires_postgres
def test_cost_is_joined_from_this_workspaces_charges_once(pg):
    dsn, psycopg = pg
    with psycopg.connect(dsn) as conn:
        write(conn, workflow())
        write(conn, [ev("m2", "succeeded", "model_call", dt=60, parent_exec_id="a1", request_id="req_unpriced")])
        conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_b', 'org_default', 'B')")
        for ws, micros in ((WS, 2_500_000), ("ws_b", 9_000_000)):  # the same request id in another workspace
            conn.execute("INSERT INTO cc_runtime_charges (workspace_id, request_id, period, model, input_tokens, "
                         "output_tokens, micros) VALUES (%s, 'req1', '2026-11', 'm', 100, 50, %s)", (ws, micros))
        conn.commit()
    p = read(dsn, psycopg, limit=1000)
    u = p["rollup"]["usage"]
    assert u["requests"] == 2 and abs(u["cost_usd"] - 2.5) < 1e-9 and u["partial"] is True
    assert u["unknown_cost_requests"] == 1 and p["cost_basis"] == "partial"
    by = {n["exec_id"]: n for n in p["nodes"]}
    assert abs(by["a0"]["rollup_usage"]["cost_usd"] - 2.5) < 1e-9 and by["m1"]["self_usage"]["input_tokens"] == 100


@requires_postgres
def test_a_denied_tool_reads_its_stored_policy_outcome(pg):
    dsn, psycopg = pg
    with psycopg.connect(dsn) as conn:
        write(conn, workflow())
        write(conn, [{"kind": "tool_decision", "request_id": "pol1", "run_id": "run_1", "ts": T0, "key": "shell",
                      "outcome": "withheld", "direction": "request", "reason": "policy", "principal": "fin",
                      "chain": ["fin"]}])
        conn.commit()
    node = {n["exec_id"]: n for n in read(dsn, psycopg)["nodes"]}["t2"]
    assert node["policy_outcome"] == "withheld"


def test_unavailable_core_answers_unavailable(monkeypatch):
    monkeypatch.setattr(exec_tree, "_fn", lambda: None)
    assert exec_tree.tree(None, WS, "run_1") == exec_tree.UNAVAILABLE and not exec_tree.available()


def _relabel(events, fn):
    """The same events with every exec id (and parent) renamed by `fn`, event ids renamed too."""
    out = []
    for e in events:
        e = dict(e)
        e["exec_id"] = fn(e["exec_id"])
        if "parent_exec_id" in e:
            e["parent_exec_id"] = fn(e["parent_exec_id"])
        e["event_id"] = fn("event:" + e["event_id"])
        out.append(e)
    return out


def _shape(tree, names):
    """The tree with exec ids mapped back to the logical names, for comparing runs that used different id schemes."""
    nodes = sorted(({**n, "exec_id": names[n["exec_id"]], "parent_exec_id": names.get(n.get("parent_exec_id"))}
                    for n in tree["nodes"]), key=lambda n: n["exec_id"])
    keep = ("exec_id", "parent_exec_id", "type", "status", "executed", "recovered_failure")
    return [{k: n.get(k) for k in keep} | {"attempts": len(n.get("attempts") or [])} for n in nodes], tree["coverage"]


@requires_postgres
def test_legacy_long_ids_and_compact_ids_fold_to_the_same_tree(pg):
    """Wire compatibility of the compact ids: records written with the old random 32-hex ids are accepted and fold
    identically, and a run mixing both schemes is the same tree."""
    import uuid
    from context_compiler import embedded_exec as xe
    dsn, psycopg = pg
    events = workflow()
    legacy = {}, {}
    names = {}

    def long_id(x):
        return legacy[0].setdefault(x, uuid.uuid4().hex)

    def compact(x):
        return legacy[1].setdefault(x, xe.new_event_id() if x.startswith("event:") else xe.new_exec_id())

    def mixed(x):  # old ids for half of the names, compact for the rest
        return long_id(x) if sum(map(ord, x)) % 2 else compact(x)

    shapes = []
    for fn in (long_id, compact, mixed):
        with psycopg.connect(dsn) as conn:
            conn.execute("DELETE FROM cc_exec_events")
            write(conn, _relabel(events, fn))
            conn.commit()
        names = {fn(n): n for n in {e["exec_id"] for e in events}}
        shapes.append(_shape(read(dsn, psycopg), names))
    assert shapes[0] == shapes[1] == shapes[2] and shapes[0][1]["nodes"] == 9
