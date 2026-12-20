"""The PARTIAL execution view of a proxy-served run (context_compiler.exec_proxy through exec_tree.tree and
GET /api/runs/{id}/execution): built in memory from the facts the proxy recorded (runs, usage rows, tool spans, tool
decisions), the same reducer and shapes as the embedded view, basis `proxy`, never complete, never an approval or a
retry, nothing of another workspace. Postgres tests run on a scratch database (the shared-mode world of
test_workspace_scope)."""
from __future__ import annotations

import json
import uuid

import pytest

from _scratch_pg import requires_postgres

pytest.importorskip("fastapi")

from test_workspace_scope import _get, ws_world  # noqa: E402,F401
from test_exec_api import _seed as seed_embedded  # noqa: E402

MODEL = "claude-sonnet-4-5"
NS = {}  # workspace id -> its namespace (set by the world fixture)


def _core_fn():
    from context_compiler import exec_tree
    fn = exec_tree._fn()
    if fn is None:
        pytest.skip("core without exec_tree")
    return fn


def _run(conn, ws=None, parent=None, path="proxy", label="", typ=""):
    rid = str(uuid.uuid4())
    conn.execute("INSERT INTO cc_runs (run_id, parent_run_id, client, title, agent_name, agent_type, path, errors) "
                 "VALUES (%s, %s, 'claude-code', 'synthetic', %s, %s, %s, 0)", (rid, parent, label, typ, path))
    if ws:  # attributed the way the fixture's own runs are: a workspace row, and the namespace the workspace is bound to
        from context_compiler import catalog_store as store
        store.assign_runs(conn, NS[ws], [rid], "setup")
        conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id) VALUES (%s, %s, 'seed')",
                     (rid, ws))
    return rid


def _usage(conn, rid, req=None, inp=1000, out=100, completion="complete", sec=0, model=MODEL):
    req = req or str(uuid.uuid4())
    conn.execute("INSERT INTO cc_llm_usage (created_at, model, input_tokens, output_tokens, request_id, run_id, "
                 "latency_ms, completion) VALUES (now() + make_interval(secs => %s), %s, %s, %s, %s, %s, 500, %s)",
                 (sec, model, inp, out, req, rid, completion))
    return req


def _tool(conn, rid, name, completed=None, closed=True, sec=0):
    conn.execute("INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, kind, name, task_completed, "
                 "metadata) VALUES (%s, 'h', now() + make_interval(secs => %s), "
                 "CASE WHEN %s THEN now() + make_interval(secs => %s + 2) END, %s, 'tool', %s, %s, '{}'::jsonb)",
                 (str(uuid.uuid4()), sec, closed, sec, rid, name, completed))


def _decision(conn, ws, rid, tool, outcome="withheld"):
    conn.execute("INSERT INTO cc_tool_access_decisions (request_id, run_id, workspace_id, phase, tool, outcome, "
                 "reason, policy_version) VALUES (%s, %s, %s, 'request', %s, %s, 'policy', 1)",
                 (str(uuid.uuid4()), rid, ws, tool, outcome))


@pytest.fixture
def world(ws_world):  # noqa: F811
    """root > {child A (2 calls, a failed Bash then an ok Read, a withheld tool), child B (1 call, an open tool, a call
    that failed)}; child A > grandchild; a replayed usage row (same request id); a foreign-workspace child of the
    root (its usage and tool must never show); a childless run; a run with no facts; an unrelated sup run."""
    import psycopg
    w = ws_world
    NS.update({w.ws_fin: w.fin_ns, w.ws_sup: w.sup_ns})
    with psycopg.connect(w.dsn) as conn:
        root = _run(conn, w.ws_fin, label="", typ="")
        a = _run(conn, parent=root, typ="explore")
        b = _run(conn, parent=root, typ="general")
        g = _run(conn, parent=a, typ="search")
        foreign = _run(conn, w.ws_sup, parent=root, typ="spy")
        w.reqs = {"root": [_usage(conn, root, inp=2000, out=200)],
                  "a": [_usage(conn, a, sec=1), _usage(conn, a, sec=2, inp=500, out=50)],
                  "b": [_usage(conn, b, sec=3), ],
                  "g": [_usage(conn, g, sec=4, completion="failed")]}
        _usage(conn, a, req=w.reqs["a"][0], sec=1)  # replayed row: the same physical request
        w.bad_req = w.reqs["b"][0]
        w.foreign_req = _usage(conn, foreign, inp=7777, out=7777)
        _tool(conn, a, "Bash", completed=False, sec=5)
        _tool(conn, a, "Read", completed=True, sec=6)
        _tool(conn, b, "Edit", closed=False, sec=7)
        _tool(conn, b, "Grep", completed=None, sec=8)  # ended, no recorded result
        _tool(conn, foreign, "Leak", completed=True)
        _decision(conn, w.ws_fin, a, "WebFetch")
        solo = _run(conn, w.ws_fin)
        w.solo_req = _usage(conn, solo)
        empty = _run(conn, w.ws_fin)
        hybrid = _run(conn, w.ws_fin, path="hybrid")
        _usage(conn, hybrid)
        conn.commit()
    w.ids = SimpleNamespace_(root=root, a=a, b=b, g=g, foreign=foreign, solo=solo, empty=empty, hybrid=hybrid)
    return w


class SimpleNamespace_:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _view(w, run, who="fin", ws=None, query=""):
    r = _get(w, who, f"/api/runs/{run}/execution{query}", ws or w.ws_fin)
    assert r.status_code == 200, r.text
    return r.json()


def _by(d):
    return {n["exec_id"]: n for n in d["nodes"]}


# -- reducer pass-through (no database) --------------------------------------------------------------------------

def test_the_reducer_passes_basis_proxy_through_and_counts_one_call_once():
    fn = _core_fn()
    ev = lambda i, x, ty, ph, p=None, **k: {"event_id": i, "ts": 1000 + int(i[1:]), "exec_id": x, "type": ty,  # noqa: E731
                                            "phase": ph, "basis": "proxy", **({"parent_exec_id": p} if p else {}), **k}
    out = json.loads(fn(json.dumps({
        "events": [ev("e1", "r", "workflow", "started"), ev("e2", "m", "model_call", "started", "r", request_id="q"),
                   ev("e3", "m", "model_call", "succeeded", "r", request_id="q")],
        "usage": [{"request_id": "q", "exec_id": "m", "cost_usd": 0.5, "input_tokens": 3, "output_tokens": 4,
                   "cost_basis": "measured"}] * 2, "decisions": []})))
    assert {n["basis"] for n in out["nodes"]} == {"proxy"}
    assert out["rollup"]["usage"]["requests"] == 1 and out["rollup"]["usage"]["cost_usd"] == 0.5


def test_the_ingest_spec_does_not_accept_basis_proxy_from_an_upload():
    from context_compiler import embedded_core
    rec = {"kind": "exec", "v": 1, "event_id": "e1", "run_id": "run_1", "ts": 1, "exec_id": "x", "type": "tool",
           "phase": "started", "basis": "proxy"}
    out = embedded_core.handle("ingest_check", batch=[rec], facts={"org": "org_default", "workspace": "w",
                                                                     "principal": "p", "chain": ["p"]})
    assert not out.get("accepted"), out


# -- the proxy view ------------------------------------------------------------------------------------------------

@requires_postgres
def test_the_view_holds_exactly_the_recorded_runs_calls_tools_and_denials(world):
    w, i = world, world.ids
    d = _view(w, i.root)
    assert d["source"] == "proxy" and d["schema"] == "cc/exec-tree/v1" and d["root"] == f"run:{i.root}"
    by = _by(d)
    runs = {k: v for k, v in by.items() if k.startswith("run:")}
    assert set(runs) == {f"run:{x}" for x in (i.root, i.a, i.b, i.g)}  # the foreign child (and its subtree) is absent
    assert by[f"run:{i.root}"]["type"] == "workflow"
    assert all(runs[f"run:{x}"]["type"] == "agent" for x in (i.a, i.b, i.g))
    assert by[f"run:{i.a}"]["parent"] == f"run:{i.root}" and by[f"run:{i.g}"]["parent"] == f"run:{i.a}"
    assert by[f"run:{i.a}"]["label"] == "explore"
    calls = [n for n in d["nodes"] if n["type"] == "model_call"]
    assert len(calls) == 5  # 1 root + 2 a + 1 b + 1 g; the replayed row is not a second node
    assert {n["request_id"] for n in calls} == {r for v in w.reqs.values() for r in v}
    assert {n["parent"] for n in calls} == {f"run:{x}" for x in (i.root, i.a, i.b, i.g)}
    tools = {n["label"]: n for n in d["nodes"] if n["type"] == "tool"}
    assert set(tools) == {"Bash", "Read", "Edit", "Grep", "WebFetch"}
    assert tools["Bash"]["status"] == "failed" and tools["Read"]["status"] == "succeeded"
    assert tools["Edit"]["status"] == "incomplete" and tools["Grep"]["status"] == "incomplete"  # no recorded result
    assert tools["WebFetch"]["status"] == "denied" and tools["WebFetch"]["policy_outcome"] == "withheld"
    assert tools["Bash"]["parent"] == f"run:{i.a}" and tools["Edit"]["parent"] == f"run:{i.b}"
    assert {n["basis"] for n in d["nodes"]} == {"proxy"}


@requires_postgres
def test_a_failure_is_only_what_a_fact_says_failed(world):
    d = _view(world, world.ids.root)
    failed = {n["exec_id"] for n in d["nodes"] if n["status"] == "failed"}
    assert failed == {f"req:{world.reqs['g'][0]}"} | {n["exec_id"] for n in d["nodes"] if n.get("label") == "Bash"}
    assert d["recorded_failures"] == 2
    assert all(n["status"] != "failed" for n in d["nodes"] if n["type"] in ("workflow", "agent"))  # no inferred failure


@requires_postgres
def test_the_view_is_never_complete_and_says_what_it_does_not_see(world):
    d = _view(world, world.ids.root)
    cov = d["coverage"]
    assert cov["ratio"] < 1 and cov["with_terminal"] < cov["nodes"]
    assert "Partial view from the proxy" in cov["partial_reason"]
    assert d["not_observed"] == ["teams", "approvals", "retries", "tool_outcomes", "application_steps"]
    assert d["not_observed_note"] and d["cost_note"]
    # runs have no recorded end
    assert all(n["status"] == "incomplete" for n in d["nodes"] if n["type"] in ("workflow", "agent"))
    # even a run of one successful call stays partial: its run node has no end
    solo = _view(world, world.ids.solo)
    assert solo["coverage"]["ratio"] < 1 and solo["source"] == "proxy"


@requires_postgres
def test_no_approval_team_retry_or_attempt_is_ever_invented(world):
    d = _view(world, world.ids.root, query="?limit=1000")
    assert {n["type"] for n in d["nodes"]} <= {"workflow", "agent", "model_call", "tool"}
    assert all(n["attempts"] == [] and not n["recovered_failure"] and n["approvals"] == [] for n in d["nodes"])
    assert d["rollup"]["recovered_failures"] == 0 and d["rollup"]["attempts"] == 0
    for q in ("?type=approval", "?type=team", "?retries=yes", "?retries=recovered", "?approval=approved",
              "?approval=waiting"):
        assert _view(world, world.ids.root, query=q)["nodes"] == [], q


@requires_postgres
def test_cost_rolls_up_once_per_unique_request_and_reconciles(world):
    from context_compiler import spend as sp
    import psycopg
    w, i = world, world.ids
    d = _view(w, i.root, query="?limit=1000")
    uniq = {r for v in w.reqs.values() for r in v}
    roll = d["rollup"]["usage"]
    assert roll["requests"] == len(uniq) == 5
    with psycopg.connect(w.dsn) as conn:
        fam = sp.spend(conn, sp.FAMILY_PRE, "'f'", {"ids": [i.root, i.a, i.b, i.g]})["f"]
        per_row = sp.spend(conn, sp.FAMILY_PRE, "m.id::text", {"ids": [i.root, i.a, i.b, i.g]})
        first = conn.execute("SELECT DISTINCT ON (request_id) id FROM cc_llm_usage WHERE run_id = ANY(%s::uuid[]) "
                             "ORDER BY request_id, id", ([i.root, i.a, i.b, i.g],)).fetchall()
    once = sum(per_row[str(r[0])]["cost_usd"] for r in first)  # each physical request priced once, by the pages' rules
    assert once > 0 and roll["cost_usd"] == pytest.approx(once, rel=1e-9)
    # the existing pages price every stored row; the replayed row is one extra, which the proxy view counts once
    assert fam["requests"] == 6 and roll["requests"] == 5 and fam["cost_usd"] > roll["cost_usd"]
    selfs = [n["self_usage"] for n in d["nodes"]]
    assert sum(u["requests"] for u in selfs) == roll["requests"]
    assert sum(u.get("cost_usd") or 0 for u in selfs) == pytest.approx(roll["cost_usd"], rel=1e-9)
    by = _by(d)
    assert by[f"run:{i.root}"]["rollup_usage"]["cost_usd"] == pytest.approx(roll["cost_usd"], rel=1e-9)
    assert by[f"run:{i.root}"]["self_usage"]["requests"] == 0  # structure itself is not billed
    assert d["cost_basis"] == "measured"


@requires_postgres
def test_another_workspaces_runs_never_leak(world):
    w, i = world, world.ids
    d = _view(w, i.root, query="?limit=1000")
    text = json.dumps(d)
    assert i.foreign not in text and w.foreign_req not in text and "Leak" not in text and "spy" not in text
    assert d["rollup"]["usage"]["input_tokens"] < 7777
    # the other workspace's own view is its own; asking for the fin root from there reads as the run detail does
    missing = _get(w, "sup", f"/api/runs/{uuid.uuid4()}/execution", w.ws_sup)
    got = _get(w, "sup", f"/api/runs/{i.root}/execution", w.ws_sup)
    assert got.status_code == missing.status_code == 404 and got.content == missing.content


@requires_postgres
def test_a_run_with_no_children_and_a_run_with_no_facts(world):
    solo = _view(world, world.ids.solo)
    assert sorted(n["type"] for n in solo["nodes"]) == ["model_call", "workflow"] and solo["rollup"]["usage"]["requests"] == 1
    empty = _view(world, world.ids.empty)  # the proxy recorded nothing: nothing recorded, not an empty proxy tree
    assert empty["source"] == "none" and empty["nodes"] == [] and "not_observed" not in empty


@requires_postgres
def test_embedded_and_hybrid_runs_keep_their_own_records(world):
    import psycopg
    w = world
    with psycopg.connect(w.dsn) as conn:
        seed_embedded(conn, w.ws_fin, w.ids.solo)  # the run now has embedded events as well as proxy facts
        conn.commit()
    d = _view(w, w.ids.solo, query="?limit=1000")
    assert d["source"] == "embedded" and d["coverage"]["nodes"] == 8 and "not_observed" not in d
    assert "proxy" not in {n["basis"] for n in d["nodes"]}
    h = _view(w, w.ids.hybrid)  # hybrid, no events: the proxy adds nothing
    assert h["source"] == "none" and h["nodes"] == []


@requires_postgres
def test_nothing_is_stored_and_the_page_params_still_work(world):
    import psycopg
    w = world
    d1 = _view(w, w.ids.root)
    seen, cur = [], ""
    while True:
        p = _view(w, w.ids.root, query=f"?limit=4&cursor={cur}")
        seen += [n["exec_id"] for n in p["nodes"]]
        cur = p["page"]["next"]
        if not cur:
            break
    assert len(seen) == len(set(seen)) == d1["coverage"]["nodes"]
    with psycopg.connect(w.dsn) as conn:
        assert conn.execute("SELECT count(*) FROM cc_exec_events").fetchone()[0] == 0
