"""/api/eval/* (plan 2026-11-07, Task 17) on a scratch Postgres: workspace scoping, the client filter, content gating,
cost naming, promotion and labelling. A small app with the real routes; the principal and workspace come from test
headers (the permission and scope tables are checked separately, and by the dashboard route-census tests).
Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import contextlib
import json
import uuid

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from _scratch_pg import requires_postgres, scratch_dsn  # noqa: E402
from context_compiler import eval_api  # noqa: E402
from context_compiler import eval_datasets as ed  # noqa: E402
from context_compiler import eval_judge as ej  # noqa: E402
from context_compiler import eval_runner as er  # noqa: E402

pytestmark = requires_postgres


class _Pool:
    def __init__(self, dsn):
        self.dsn = dsn

    @contextlib.contextmanager
    def connection(self):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as c:
            yield c


class _Db:
    def __init__(self, dsn):
        self._pool = _Pool(dsn)


@contextlib.contextmanager
def world():
    import psycopg
    from context_compiler import catalog_store, runs
    from context_compiler.metrics.postgres import SCHEMA_SQL
    from context_compiler.dashboard import access, scope
    with scratch_dsn("cc_evapi") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
            c.execute(runs.RUN_TABLES_SQL)
            catalog_store.ensure_schema(c)
            c.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_t', 'T') ON CONFLICT DO NOTHING")
            c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_a', 'org_t', 'A'), ('ws_b', 'org_t', 'B') ON CONFLICT DO NOTHING")
        app = FastAPI()

        @app.middleware("http")
        async def ctx(request, call_next):
            perms = request.headers.get("x-perms", "read")
            role = {"read": "viewer", "content": "operator", "write": "operator"}.get(perms, "viewer")
            t1 = access._principal.set({"sub": request.headers.get("x-user", "alice"), "role": role})
            t2 = scope._scope.set({"workspace": request.headers.get("x-ws", "ws_a")})
            try:
                return await call_next(request)
            finally:
                access._principal.reset(t1)
                scope._scope.reset(t2)
        eval_api.register_routes(app, lambda: _Db(dsn))
        yield TestClient(app), dsn


def H(ws="ws_a", perms="read", user="alice"):
    return {"x-ws": ws, "x-perms": perms, "x-user": user}


def test_catalog_selection_filters_production_via_parent_run_and_denies_unattributed_inventory(monkeypatch):
    import psycopg
    from context_compiler.dashboard import scope
    with world() as (client, dsn):
        _prod(dsn, "codex", "visible", "m", .9, 1)
        _prod(dsn, "codex", "hidden", "m", .1, 1)
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("INSERT INTO cc_namespaces(namespace_id,catalog_id,name) VALUES ('ns_other','cat_default','Other')")
            for agent, namespace in (("visible", "ns_default"), ("hidden", "ns_other")):
                parent, child, packet = [str(uuid.uuid4()) for _ in range(3)]
                conn.execute("INSERT INTO cc_runs(run_id) VALUES (%s)", (parent,))
                conn.execute("INSERT INTO cc_runs(run_id,parent_run_id) VALUES (%s,%s)", (child,parent))
                conn.execute("INSERT INTO cc_run_namespaces(run_id,namespace_id,assigned_by) VALUES (%s,%s,'test')", (parent,namespace))
                conn.execute("INSERT INTO cc_run_workspaces(run_id,workspace_id) VALUES (%s,'ws_a')", (parent,))
                conn.execute("INSERT INTO cc_telemetry(packet_id,agent_id,input_tokens,output_tokens,compression_ratio,quality_score,latency_ms,run_id) "
                             "VALUES (%s,%s,1,1,1,1,1,%s)", (packet,agent,child))
                conn.execute("UPDATE cc_eval_scores SET trace_ref=%s WHERE agent=%s", (packet,agent))
                conn.execute("INSERT INTO cc_quality_signals(window_start,scope,workspace_id,run_id,arm,calls) "
                             "VALUES (NOW(),'run','ws_a',%s,'MAIN',%s)", (child,3 if agent == "visible" else 50))
        resolved = {"workspace":"ws_a", "selected":"ns_default", "namespaces":["ns_default"], "org_wide":False}
        monkeypatch.setattr(scope, "current_scope", lambda: resolved)
        monkeypatch.setattr(scope, "workspace_filter", lambda: resolved)
        response = client.get("/api/eval/production", headers=H())
        assert response.status_code == 200, response.text
        assert [row["agent"] for row in response.json()["groups"]] == ["visible"]
        assert response.json()["cbe_status"] == "ok"
        from context_compiler import quality_monitor
        with psycopg.connect(dsn, autocommit=True) as conn:
            monitor = quality_monitor.view(conn, "stale_truncate", "on", "ws_a", hierarchy=resolved)
        assert monitor["arms"]["MAIN"]["calls"] == 3
        assert monitor["switch_scope"] == "installation" and monitor["history"] == []
        blocked = client.get("/api/eval/datasets", headers=H())
        assert blocked.status_code == 200 and blocked.json()["datasets"] == []
        resolved["namespaces"] = []
        assert client.get("/api/eval/production", headers=H()).json()["groups"] == []


def store_for(dsn, ws):
    return er.PgStore(_Pool(dsn).connection, workspace_id=ws)


def test_offline_catalog_ownership_filters_every_read_and_cache(monkeypatch):
    import psycopg
    from context_compiler.dashboard import scope
    with world() as (client, dsn):
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute("INSERT INTO cc_catalogs(catalog_id,org_id,name) VALUES ('cat_test','org_t','Test')")
            c.execute("INSERT INTO cc_namespaces(namespace_id,catalog_id,name) VALUES ('ns_a','cat_test','A'),('ns_b','cat_test','B')")
            c.execute("INSERT INTO cc_workspace_bindings(workspace_id,catalog_id,bound_by) VALUES ('ws_a','cat_test','test')")
        ids = {}
        for ns in ('ns_a', 'ns_b'):
            store = er.PgStore(_Pool(dsn).connection, 'ws_a', namespace_id=ns)
            ds = ed.from_items(ns, [{"item_id":"one", "input":"q", "expected_output":"a"}])
            cfg = er.EvalConfig(dataset=ds, target=er.CallableTarget(lambda text: 'a'), judge=ej.StubRubricJudge(),
                                metrics=['answer_correctness'], workspace_id='ws_a', env={}, git_sha='test')
            run_id = er.start_run(store, cfg)
            er.run(store, run_id, cfg)
            er.add_label(store, run_id, 'one', 'answer_correctness', 1, 'reviewer')
            ids[ns] = run_id
            assert store.get_run(run_id)['namespace_id'] == ns
        resolved = {'workspace':'ws_a','selected':'ns_a','namespaces':['ns_a'],'org_wide':False}
        monkeypatch.setattr(scope, 'current_scope', lambda: resolved)
        monkeypatch.setattr(scope, 'workspace_filter', lambda: resolved)
        for ns, hidden in (('ns_a','ns_b'),('ns_b','ns_a')):
            resolved.update(selected=ns, namespaces=[ns])
            datasets = client.get('/api/eval/datasets', headers=H()).json()['datasets']
            assert [(d['name'], d['namespace_id']) for d in datasets] == [(ns,ns)]
            overview = client.get('/api/eval/overview', headers=H()).json()
            assert overview['datasets']['count'] == 1 and overview['last_run']['run_id'] == ids[ns]
            assert [r['run_id'] for r in client.get('/api/eval/runs',headers=H()).json()['runs']] == [ids[ns]]
            assert client.get('/api/eval/runs/'+ids[hidden],headers=H()).status_code == 404
            assert client.get('/api/eval/labels?run_id='+ids[hidden],headers=H()).status_code == 404
            assert client.get('/api/eval/compare?base='+ids[hidden]+'&cand='+ids[ns],headers=H()).status_code == 404
            assert client.post('/api/eval/labels',headers=H(perms='write'),json={
                'run_id':ids[hidden],'item_id':'one','metric':'answer_correctness','label':1}).status_code == 404
            scoped = er.PgStore(_Pool(dsn).connection, 'ws_a', namespaces=[ns])
            assert len(scoped.list_labels()) == 1
            with pytest.raises(KeyError):
                scoped.get_output(ids[hidden], 'one')
        resolved.update(selected='ns_a', namespaces=[])
        assert client.get('/api/eval/datasets',headers=H()).json()['datasets'] == []
        assert client.get('/api/eval/overview',headers=H()).json()['datasets']['count'] == 0


def test_import_namespace_assignment_and_hidden_version_collision(monkeypatch):
    import psycopg
    from context_compiler.dashboard import scope
    with world() as (client, dsn):
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute("INSERT INTO cc_workspace_bindings(workspace_id,catalog_id,bound_by) VALUES ('ws_a','cat_default','test')")
        resolved = {'workspace':'ws_a','selected':'ns_default','namespaces':['ns_default'],'org_wide':False}
        monkeypatch.setattr(scope,'current_scope',lambda:resolved)
        monkeypatch.setattr(scope,'workspace_filter',lambda:resolved)
        body = {'name':'owned','rows':[{'item_id':'one','input':'q'}]}
        response = client.post('/api/eval/datasets/import',headers=H(perms='write'),json=body)
        assert response.status_code == 200 and response.json()['namespace_id'] == 'ns_default'
        denied = client.post('/api/eval/datasets/import',headers=H(perms='write'),json={**body,'namespace_id':'ns_unassigned'})
        assert denied.status_code == 403
        ds = ed.from_items('owned',[{'item_id':'one','input':'q'}])
        with pytest.raises(er.StoreError):
            er.PgStore(_Pool(dsn).connection,'ws_a').put_dataset(ds,'ws_a')


def make_run(dsn, ws="ws_a", run_id="r1", n=12, extra=("i02",), outputs_wrong=False):
    ds = ed.from_items("g", [{"item_id": f"i{i:02d}", "input": f"question {i}", "expected_output": f"answer {i}",
                              "check": {"type": "exact", "expected": f"answer {i}"}} for i in range(n)])
    out = {i["item_id"]: ("nope" if outputs_wrong else i["expected_output"] + (" and more" if i["item_id"] in extra else "")) for i in ds.items}
    st = store_for(dsn, ws)
    cfg = er.EvalConfig(dataset=ds, target=er.CallableTarget(lambda x: out[next(i["item_id"] for i in ds.items if i["input"] == x)]),
                        judge=ej.StubRubricJudge(), metrics=["reference_check", "answer_correctness"], env={}, git_sha="", run_id=run_id,
                        workspace_id=ws)
    er.run(st, er.start_run(st, cfg), cfg)
    return ds


# --- datasets ------------------------------------------------------------------------------------------------------

def test_datasets_are_imported_listed_and_versioned_per_workspace():
    with world() as (c, dsn):
        rows = [{"question": f"q{i}", "ground_truth": f"a{i}"} for i in range(3)]
        r = c.post("/api/eval/datasets/import", json={"name": "faq", "rows": rows}, headers=H(perms="write"))
        assert r.status_code == 200 and r.json()["items"] == 3 and r.json()["source"] == "ragas"
        v1 = r.json()["version"]
        r2 = c.post("/api/eval/datasets/import", json={"name": "faq", "rows": rows + [{"question": "q9", "ground_truth": "a9"}]}, headers=H(perms="write"))
        assert r2.json()["version"] != v1
        listed = c.get("/api/eval/datasets", headers=H()).json()["datasets"]
        assert [d["version"] for d in listed if d["name"] == "faq"] and len(listed) == 2
        assert len(c.get("/api/eval/datasets/faq/versions", headers=H()).json()["versions"]) == 2
        assert c.get("/api/eval/datasets", headers=H(ws="ws_b")).json()["datasets"] == [], "another workspace sees none"
        assert c.get("/api/eval/datasets/faq/versions", headers=H(ws="ws_b")).status_code == 404


def test_import_errors_are_typed_and_carry_no_content():
    with world() as (c, dsn):
        r = c.post("/api/eval/datasets/import", json={"rows": [{"question": "x"}]}, headers=H(perms="write"))
        assert r.status_code == 422
        r = c.post("/api/eval/datasets/import", json={"name": "d", "rows": [{"item_id": "a", "input": "SECRET-TEXT"}, {"item_id": "a", "input": "dup"}]},
                   headers=H(perms="write"))
        assert r.status_code == 422 and r.json()["error"] == "dataset_invalid" and "SECRET-TEXT" not in r.text
        assert c.post("/api/eval/datasets/import", json={"name": "d", "rows": "no"}, headers=H(perms="write")).status_code == 422
        assert c.post("/api/eval/datasets/import", content=b"not json", headers={**H(perms="write"), "content-type": "application/json"}).status_code == 400
        assert c.post("/api/eval/datasets/import", json={"name": "d", "jsonl": "{bad"}, headers=H(perms="write")).status_code == 422


# --- runs, comparison, cost ----------------------------------------------------------------------------------------

def test_a_run_shows_aggregates_gate_and_the_budget_it_was_charged_to_and_reasons_only_with_content():
    with world() as (c, dsn):
        make_run(dsn)
        d = c.get("/api/eval/runs/r1", headers=H()).json()
        assert {a["metric"] for a in d["aggregates"]} == {"reference_check", "answer_correctness"}
        assert d["gate"]["pass"] is True and d["run"]["judge_model"] == "stub" and "judged by stub" in d["labelling"]
        assert "no judge spend" in d["cost"]["charged_to"] and set(d["cells"][0]) == {"item_id", "metric", "value", "code", "pass"}
        assert "reasons" not in d and "scores" not in d
        with_content = c.get("/api/eval/runs/r1", headers=H(perms="content")).json()
        assert with_content["reasons"], "the judge reasons are content: only with the content permission"
        listed = c.get("/api/eval/runs", headers=H()).json()["runs"]
        assert [r["run_id"] for r in listed] == ["r1"] and listed[0]["spend_usd"] == 0
        assert c.get("/api/eval/runs/r1", headers=H(ws="ws_b")).status_code == 404, "another workspace cannot read the run"


def test_compare_pairs_two_runs_and_refuses_other_workspaces_and_other_datasets():
    with world() as (c, dsn):
        make_run(dsn, run_id="base", n=20, extra=())
        make_run(dsn, run_id="cand", n=20, extra=(), outputs_wrong=True)
        d = c.get("/api/eval/compare?base=base&cand=cand", headers=H()).json()
        assert {x["metric"]: x["verdict"] for x in d["comparisons"]} == {"reference_check": "worse", "answer_correctness": "worse"}
        assert c.get("/api/eval/compare?base=base&cand=cand", headers=H(ws="ws_b")).status_code == 404
        make_run(dsn, run_id="other-ds", n=13)
        assert c.get("/api/eval/compare?base=base&cand=other-ds", headers=H()).status_code == 409
        assert c.get("/api/eval/compare?base=base", headers=H()).status_code == 422


# --- production scores and the client filter -------------------------------------------------------------------------

def _prod(dsn, client, agent, metric, value, n, ws="ws_a"):
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as c:
        for _ in range(n):
            c.execute("""INSERT INTO cc_eval_scores (workspace_id, run_id, item_id, metric, score, unscored, judge_model, judge_provider,
                         rubric_id, rubric_version, dataset_id, dataset_version, cost_usd, trace_ref, client, agent)
                         VALUES (%s,'prod-2026-11-08',%s,%s,%s,false,'j','p','r',1,'d','v',0,%s,%s,%s)""",
                      (ws, uuid.uuid4().hex, metric, value, uuid.uuid4().hex, client, agent))


@pytest.fixture
def fake_clients():
    """The real Rust client filter (release-3 provides `_core.parse_clients`); no stand-in."""
    from context_compiler import _core
    assert hasattr(_core, "parse_clients"), "this core lacks parse_clients: rebuild it"


def test_the_client_filter_narrows_judged_figures_and_the_per_client_counts_partition_the_total(fake_clients):
    with world() as (c, dsn):
        _prod(dsn, "codex", "a1", "answer_correctness", 0.5, 7)
        _prod(dsn, "claude_code", "a1", "answer_correctness", 0.9, 11)
        _prod(dsn, "", "a1", "answer_correctness", 0.7, 3)
        _prod(dsn, "codex", "a1", "answer_correctness", 0.1, 5, ws="ws_b")  # another workspace
        allv = c.get("/api/eval/production", headers=H()).json()
        assert allv["rows_per_client"] == {"codex": 7, "claude_code": 11, "": 3}
        assert all(g["label"] == "judged" for g in allv["groups"])
        parts = [c.get(f"/api/eval/production?clients={k}", headers=H()).json()["rows_per_client"] for k in ("codex", "claude_code", "(unknown)")]
        assert sum(sum(p.values()) for p in parts) == sum(allv["rows_per_client"].values()) == 21
        codex = c.get("/api/eval/production?clients=codex", headers=H()).json()
        assert [g["client"] for g in codex["groups"]] == ["codex"] and codex["groups"][0]["mean"] == pytest.approx(0.5)
        ghost = c.get("/api/eval/production?clients=nobody", headers=H()).json()
        assert ghost["groups"] == [] and ghost["rows_per_client"] == {}, "an unknown token is empty, not the total"
        assert c.get("/api/eval/production?agent=zzz", headers=H()).json()["groups"] == []


def test_a_build_without_the_client_filter_answers_503_only_when_a_filter_is_given(monkeypatch):
    from context_compiler import _core
    monkeypatch.delattr(_core, "parse_clients", raising=False)
    with world() as (c, dsn):
        _prod(dsn, "codex", "a1", "m", 0.5, 2)
        assert c.get("/api/eval/production", headers=H()).status_code == 200
        r = c.get("/api/eval/production?clients=codex", headers=H())
        assert r.status_code == 503 and eval_api.CLIENT_FILTER_UNAVAILABLE in r.text


def test_a_rejected_clients_value_is_422(fake_clients):
    with world() as (c, dsn):
        for bad in ("a" * 33, "a%01b"):
            assert c.get("/api/eval/production?clients=" + bad, headers=H()).status_code == 422


# --- calibration and labels --------------------------------------------------------------------------------------------

def test_the_labelling_queue_is_blind_and_labels_feed_calibration():
    with world() as (c, dsn):
        make_run(dsn)
        q = c.get("/api/eval/labels?run_id=r1", headers=H(perms="content")).json()
        assert q["queue"] and "score" not in json.dumps(q) and "stub" not in json.dumps(q)
        first = q["queue"][0]
        r = c.post("/api/eval/labels", json={"run_id": "r1", "item_id": first["item_id"], "metric": first["metric"], "label": 0},
                   headers=H(perms="write", user="carol"))
        assert r.status_code == 200 and r.json() == {"ok": True}
        cal = c.get("/api/eval/calibration", headers=H()).json()
        g = cal["groups"][0]
        assert (g["n"], g["status"], g["metric"], g["judge_model"]) == (1, "too_few_labels", "answer_correctness", "stub")
        assert cal["min_labels"] == 30 and cal["kappa_bar"] == 0.6
        assert c.get("/api/eval/calibration", headers=H(ws="ws_b")).json()["groups"] == []
        assert c.post("/api/eval/labels", json={"run_id": "r1", "item_id": "nope", "metric": "answer_correctness", "label": 1}, headers=H(perms="write")).status_code == 404
        assert c.post("/api/eval/labels", json={"run_id": "r1", "item_id": first["item_id"], "metric": first["metric"], "label": 7}, headers=H(perms="write")).status_code == 422
        assert c.get("/api/eval/labels?run_id=r1", headers=H(ws="ws_b", perms="content")).status_code == 404
        assert c.get("/api/eval/labels", headers=H(perms="content")).status_code == 422


def test_sealed_workspaces_have_no_labelling_queue(monkeypatch):
    from context_compiler import privacy_mode
    with world() as (c, dsn):
        make_run(dsn)
        monkeypatch.setattr(privacy_mode, "current_mode", lambda ws=None: "sealed")
        q = c.get("/api/eval/labels?run_id=r1", headers=H(perms="content")).json()
        assert q["queue"] == [] and q["reason"] == "sealed"


# --- promoting a trace --------------------------------------------------------------------------------------------------

def _packets(dsn, ws="ws_a"):
    import psycopg
    run = str(uuid.uuid4())
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("INSERT INTO cc_runs (run_id, client) VALUES (%s, 'codex')", (run,))
        c.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id) VALUES (%s, %s)", (run, ws))

        def pk(name, text, source="llm_call"):
            pid = str(uuid.uuid4())
            c.execute("""INSERT INTO cc_telemetry (packet_id, agent_id, input_tokens, output_tokens, compression_ratio, quality_score, latency_ms,
                         source_type, source_name, run_id) VALUES (%s,'agent-a',1,1,1,1,1,%s,%s,%s)""", (pid, source, name, run))
            c.execute("INSERT INTO cc_content (packet_id, original_text, compressed_text, original_tokens, compressed_tokens, source_type, protection)"
                      " VALUES (%s,%s,%s,1,1,%s,'redacted')", (pid, text, text, source))
            return pid
        pk("user_message", "How do I reset it?")
        return pk("assistant_response", "Hold the button.")


def test_promoting_a_trace_needs_content_is_audited_and_makes_a_new_version(monkeypatch):
    with world() as (c, dsn):
        ref = _packets(dsn)
        base = c.post("/api/eval/datasets/import", json={"name": "support", "rows": [{"item_id": "seed", "input": "q"}]}, headers=H(perms="write")).json()
        url = "/api/eval/datasets/support/items/from-trace"
        denied = c.post(url, json={"trace_ref": ref}, headers=H(perms="read"))
        assert denied.status_code == 403 and denied.json()["error"] == "content_privilege_required"
        ok = c.post(url, json={"trace_ref": ref}, headers=H(perms="content", user="dana"))
        assert ok.status_code == 200 and ok.json()["version"] != base["version"]
        assert c.post(url, json={"trace_ref": ref}, headers=H(perms="content")).status_code == 409
        assert c.post(url, json={"trace_ref": str(uuid.uuid4())}, headers=H(perms="content")).status_code == 404
        assert c.post("/api/eval/datasets/nope/items/from-trace", json={"trace_ref": ref}, headers=H(perms="content")).status_code == 404
        import psycopg
        with psycopg.connect(dsn, autocommit=True) as conn:
            rows = conn.execute("SELECT actor, action, resource_id, detail FROM cc_audit_log WHERE action = 'eval_promote_trace'").fetchall()
        assert len(rows) == 1 and rows[0][0] == "dana" and "button" not in rows[0][3] and ref in rows[0][3]
        monkeypatch.setattr(__import__("context_compiler.privacy_mode", fromlist=["x"]), "current_mode", lambda ws=None: "sealed")
        assert c.post(url, json={"trace_ref": ref}, headers=H(perms="content")).status_code == 403


# --- the route tables ---------------------------------------------------------------------------------------------------

def test_every_eval_route_is_in_both_tables_with_the_intended_class():
    from context_compiler.dashboard import access, scope
    app = FastAPI()
    eval_api.register_routes(app, lambda: None)
    routes = {(m, r.path) for r in app.routes for m in getattr(r, "methods", set()) if r.path.startswith("/api/eval") and m not in ("HEAD", "OPTIONS")}
    assert len(routes) == 13  # eleven, the overview read and the agentic-summary read
    for key in routes:
        assert key in access.ROUTE_PERMISSIONS and key in scope.ROUTE_SCOPES, key
        assert scope.ROUTE_SCOPES[key] == scope.WORKSPACE, key
    assert access.ROUTE_PERMISSIONS[("GET", "/api/eval/agentic-summary")] == "read", "counted figures only, no content"
    assert access.ROUTE_PERMISSIONS[("GET", "/api/eval/labels")] == "content"
    assert access.ROUTE_PERMISSIONS[("POST", "/api/eval/datasets/{name}/items/from-trace")] == "content"
    assert access.ROUTE_PERMISSIONS[("POST", "/api/eval/labels")] == "content", "labelling needs the content the queue shows"
    from context_compiler.dashboard.auth import Role
    assert not Role.has_permission("viewer", "content") and Role.has_permission("operator", "content")
    assert {access.ROUTE_PERMISSIONS[k] for k in routes if k[0] == "GET" and "labels" not in k[1]} == {"read"}


def test_the_label_scale_comes_from_the_server_never_from_the_request():
    import psycopg
    with world() as (c, dsn):
        make_run(dsn)
        h = H(perms="content", user="carol")
        body = {"run_id": "r1", "item_id": "i02", "metric": "answer_correctness"}
        assert c.post("/api/eval/labels", json={**body, "label": 4, "kind": "ordinal"}, headers=h).status_code == 422, "a 1-5 label is not accepted by claiming the ordinal scale"
        assert c.post("/api/eval/labels", json={**body, "label": 1, "kind": "ordinal"}, headers=h).status_code == 200
        with psycopg.connect(dsn, autocommit=True) as conn:
            assert conn.execute("SELECT kind, human_label FROM cc_eval_labels").fetchall() == [("binary", 1)]


def test_error_bodies_never_quote_what_the_caller_or_the_rows_held(monkeypatch):
    with world() as (c, dsn):
        make_run(dsn)
        monkeypatch.setattr(er, "review_queue", lambda *a, **k: (_ for _ in ()).throw(ValueError("SECRET row text from a stored output")))
        r = c.get("/api/eval/labels?run_id=r1", headers=H(perms="content"))
        assert r.status_code == 422 and "SECRET" not in r.text and r.json()["error"] == "invalid request"
        monkeypatch.setattr(er, "review_queue", lambda *a, **k: (_ for _ in ()).throw(er.StoreError("lacks SECRET field")))
        r = c.get("/api/eval/labels?run_id=r1", headers=H(perms="content"))
        assert r.status_code == 422 and "SECRET" not in r.text
        r = c.post("/api/eval/labels", json={"run_id": "r1", "item_id": "i02", "metric": "reference_check", "label": 1}, headers=H(perms="content"))
        assert r.status_code == 422 and "mechanical" in r.text, "the fixed label rules are still explained"


def test_the_cbe_estimate_beside_the_judged_figures_is_this_workspaces_only():
    import psycopg
    with world() as (c, dsn):
        run_a, run_b, span_a, span_b = (str(uuid.uuid4()) for _ in range(4))
        with psycopg.connect(dsn, autocommit=True) as conn:
            for run, ws, span, agent in ((run_a, "ws_a", span_a, "agent-a"), (run_b, "ws_b", span_b, "agent-b")):
                conn.execute("INSERT INTO cc_runs (run_id, client) VALUES (%s, 'codex')", (run,))
                conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id) VALUES (%s, %s)", (run, ws))
                conn.execute("INSERT INTO cc_spans (span_id, agent_id, start_time, run_id) VALUES (%s, %s, NOW(), %s)", (span, agent, run))
                for _ in range(3):
                    conn.execute("INSERT INTO cc_cbe_evaluations (packet_id, span_id, agent_id, overall_score, signal_count) VALUES (gen_random_uuid(), %s, %s, 0.8, 1)",
                                 (span, agent))
        a = c.get("/api/eval/production", headers=H(ws="ws_a")).json()["cbe_estimate"]
        b = c.get("/api/eval/production", headers=H(ws="ws_b")).json()["cbe_estimate"]
        assert [x["agent"] for x in a] == ["agent-a"] and [x["agent"] for x in b] == ["agent-b"]
        assert all(x["label"] == "estimate" and x["n"] == 3 for x in a + b)


# --- release-4 review: the CBE comparison is bounded, joined and time-limited -----------------------------------------

def _cbe(dsn, ws, agent, score, span_age_h, eval_age_h=1):
    import psycopg
    span, run = uuid.uuid4(), uuid.uuid4()
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("INSERT INTO cc_spans (span_id, agent_id, start_time, run_id) VALUES (%s, %s, NOW() - make_interval(hours => %s), %s)",
                  (span, agent, span_age_h, run))
        if ws != "ws_default":
            c.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id) VALUES (%s, %s)", (run, ws))
        c.execute("""INSERT INTO cc_cbe_evaluations (packet_id, agent_id, timestamp, overall_score, signal_count, span_id)
                     VALUES (gen_random_uuid(), %s, NOW() - make_interval(hours => %s), %s, 1, %s)""", (agent, eval_age_h, score, span))


def test_the_cbe_comparison_is_the_workspace_s_recent_spans_only():
    with world() as (c, dsn):
        _cbe(dsn, "ws_a", "a1", 0.8, 2)
        _cbe(dsn, "ws_a", "a1", 0.2, 24 * 5)   # its span started long before the window: not read
        _cbe(dsn, "ws_b", "a1", 0.1, 2)        # another workspace
        d = c.get("/api/eval/production", headers=H()).json()
        assert d["cbe_status"] == "ok"
        assert d["cbe_estimate"] == [{"agent": "a1", "mean": pytest.approx(0.8), "n": 1, "label": "estimate"}]


def test_a_cbe_timeout_marks_that_figure_unavailable_and_keeps_the_judged_figures(monkeypatch):
    monkeypatch.setattr(eval_api, "CBE_TIMEOUT_MS", 50)
    monkeypatch.setattr(eval_api, "CBE_SQL", "SELECT 'a1'::text, 0.5::float8, 1::bigint FROM pg_sleep(2) "
                        "WHERE %(hours)s::int > 0 AND %(ws)s::text <> '' AND " + eval_api.REAL_EVAL_SQL.replace("agent_id", "'x'")
                        .replace("overall_score", "0").replace("timestamp >=", "NOW() >="))
    with world() as (c, dsn):
        _prod(dsn, "codex", "a1", "answer_correctness", 0.5, 3)
        r = c.get("/api/eval/production", headers=H())
        assert r.status_code == 200
        d = r.json()
        assert d["cbe_status"] == "unavailable" and d["cbe_estimate"] == []
        assert d["rows_per_client"] == {"codex": 3}


def test_the_first_request_after_start_runs_no_ddl():
    calls = []

    class Db(_Db):
        def _ensure_eval_schema(self):
            calls.append("ddl")
    with world() as (c, dsn):
        import psycopg
        with psycopg.connect(dsn, autocommit=True) as k:
            er.ensure_schema(k)  # what the dashboard start did
        app = FastAPI()
        db = Db(dsn)
        eval_api.register_routes(app, lambda: db)
        TestClient(app).get("/api/eval/datasets")
        assert calls == [], "a request ran the schema step"
# --- the Evaluation front door: GET /api/eval/overview (counts only) ----------------------------------------------------

def _alert(dsn, ws, source="eval", days_ago=0):
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("INSERT INTO cc_quality_alerts (agent_id, timestamp, recent_avg, baseline_avg, delta_pct, recent_count, baseline_count, window_minutes, baseline_hours, source, workspace_id, metric) VALUES ('a', NOW() - make_interval(days => %s), 0.5, 0.8, -30, 10, 10, 60, 24, %s, %s, 'm')",
                  (days_ago, source, ws))


def test_overview_of_an_empty_install_has_zeros_and_unknowns_not_invented_figures():
    with world() as (c, dsn):
        d = c.get("/api/eval/overview", headers=H()).json()
        assert d["datasets"] == {"count": 0, "items": 0, "latest": []} and d["runs"] == {"count": 0}
        assert d["last_run"] is None and d["compare"] is None
        assert d["calibration"]["groups"] == [] and d["calibration"]["min_labels"] == 30
        assert d["production"]["state"] == "not_running" and d["production"]["cap_usd"] == 1.0
        assert d["drift"]["alerts_7d"] == 0 and d["as_of"]
        import psycopg
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("DROP TABLE cc_quality_alerts")
        import context_compiler.eval_api as api
        api.OVERVIEW_TTL_S = 0
        try:
            assert c.get("/api/eval/overview", headers=H()).json()["drift"]["alerts_7d"] is None, "no alert table: unknown, not zero"
        finally:
            api.OVERVIEW_TTL_S = 15.0


def test_overview_reads_the_last_run_its_gate_the_latest_comparison_and_the_judge():
    with world() as (c, dsn):
        make_run(dsn, run_id="r1")
        d = c.get("/api/eval/overview", headers=H()).json()
        assert d["datasets"]["count"] == 1 and d["datasets"]["items"] == 12 and d["datasets"]["latest"][0]["name"] == "g"
        lr = d["last_run"]
        assert lr["run_id"] == "r1" and lr["dataset_name"] == "g" and lr["judge_model"] == "stub" and lr["status"] == "complete"
        assert 0 < lr["pass_rate"] < 1 and lr["judged_cells"] == 24 and lr["gate_pass"] is True and lr["gate_default"] is True
        assert any(r["metric"] == "answer_correctness" and r["version"] >= 1 for r in lr["rubrics"])
        assert d["compare"] is None, "one run: nothing to compare against"
        g = d["calibration"]["groups"]
        assert [(x["judge_model"], x["metric"], x["n"], x["status"]) for x in g] == [("stub", "answer_correctness", 0, "too_few_labels")]
        # a worse second run on the same dataset content is the latest comparison, and becomes the last run
        make_run(dsn, run_id="r2", outputs_wrong=True)
        import context_compiler.eval_api as api
        api.OVERVIEW_TTL_S = 0
        try:
            d2 = c.get("/api/eval/overview", headers=H()).json()
        finally:
            api.OVERVIEW_TTL_S = 15.0
        assert d2["last_run"]["run_id"] == "r2" and d2["compare"]["verdict"] == "worse" and d2["compare"]["base_run_id"] == "r1"
        assert d2["runs"]["count"] == 2


def test_overview_labels_move_the_calibration_count_and_nothing_but_counts_leave():
    with world() as (c, dsn):
        make_run(dsn)
        first = c.get("/api/eval/labels?run_id=r1", headers=H(perms="content")).json()["queue"][0]
        c.post("/api/eval/labels", json={"run_id": "r1", "item_id": first["item_id"], "metric": first["metric"], "label": 1}, headers=H(perms="write"))
        d = c.get("/api/eval/overview", headers=H()).json()
        assert [x["n"] for x in d["calibration"]["groups"]] == [1]
        body = json.dumps(d)
        assert "question 0" not in body and "answer 0" not in body, "no dataset content in the overview"


def test_overview_is_workspace_scoped_and_ignores_production_runs_for_the_last_run():
    from datetime import datetime, timezone
    with world() as (c, dsn):
        make_run(dsn, run_id="r1")
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        make_run(dsn, run_id=f"prod-{day}-aaaa1111")
        a = c.get("/api/eval/overview", headers=H(ws="ws_a")).json()
        assert a["last_run"]["run_id"] == "r1" and a["runs"]["count"] == 1, "a production sampling run is not an evaluation run"
        assert a["production"]["state"] == "ran" and a["production"]["runs_today"] == 1
        b = c.get("/api/eval/overview", headers=H(ws="ws_b")).json()
        assert b["datasets"]["count"] == 0 and b["last_run"] is None and b["production"]["state"] == "not_running" and b["calibration"]["groups"] == []


def test_overview_counts_only_this_workspaces_eval_alerts_of_the_last_7_days():
    with world() as (c, dsn):
        _alert(dsn, "ws_a")
        _alert(dsn, "ws_a", days_ago=30)  # too old
        _alert(dsn, "ws_a", source="cbe")  # not an eval alert
        _alert(dsn, "ws_b")
        assert c.get("/api/eval/overview", headers=H(ws="ws_a")).json()["drift"] == {"alerts_7d": 1}
        assert c.get("/api/eval/overview", headers=H(ws="ws_b")).json()["drift"] == {"alerts_7d": 1}
        assert c.get("/api/eval/overview", headers=H(ws="ws_c")).json()["drift"] == {"alerts_7d": 0}


def test_overview_is_a_cached_read_only_get():
    import context_compiler.eval_api as api
    with world() as (c, dsn):
        first = c.get("/api/eval/overview?junk=1", headers=H()).json()
        assert first["datasets"]["count"] == 0
        make_run(dsn)
        again = c.get("/api/eval/overview", headers=H()).json()
        assert again["as_of"] == first["as_of"] and again["last_run"] is None, "served from the 15 s cache"
        assert c.get("/api/eval/overview", headers=H(ws="ws_b")).json()["as_of"] != first["as_of"], "the cache is per workspace"
        api.OVERVIEW_TTL_S = 0
        try:
            assert c.get("/api/eval/overview", headers=H()).json()["last_run"]["run_id"] == "r1"
        finally:
            api.OVERVIEW_TTL_S = 15.0
        assert c.post("/api/eval/overview", headers=H()).status_code == 405


def test_overview_answers_a_timeout_instead_of_hanging_and_does_not_cache_it(monkeypatch):
    import context_compiler.eval_api as api
    with world() as (c, dsn):
        orig = er.PgStore.list_datasets

        def slow(self):
            with self.connection() as conn:
                conn.execute("SELECT pg_sleep(3)")
            return orig(self)
        monkeypatch.setattr(er.PgStore, "list_datasets", slow)
        monkeypatch.setattr(api, "READ_TIMEOUT_MS", 150)
        r = c.get("/api/eval/overview", headers=H())
        assert r.status_code == 200 and r.json()["available"] is False and r.json()["timed_out"] is True and "10 s" in r.json()["reason"]
        monkeypatch.setattr(er.PgStore, "list_datasets", orig)
        assert c.get("/api/eval/overview", headers=H()).json()["datasets"]["count"] == 0, "the timeout answer was not cached"


def test_overview_needs_a_database():
    app = __import__("fastapi").FastAPI()
    eval_api.register_routes(app, lambda: None)
    r = TestClient(app).get("/api/eval/overview")
    assert r.status_code == 503 and "needs the database" in r.json()["error"]


def test_overview_is_registered_with_a_read_permission_and_workspace_scope():
    from context_compiler.dashboard import access, scope
    assert access.ROUTE_PERMISSIONS[("GET", "/api/eval/overview")] == "read"
    assert scope.ROUTE_SCOPES[("GET", "/api/eval/overview")] == scope.WORKSPACE


# --- review fixes for the front door ----------------------------------------------------------------------------------

def test_overview_gate_is_unknown_unless_the_run_completed():
    import psycopg
    import context_compiler.eval_api as api
    with world() as (c, dsn):
        make_run(dsn)
        assert c.get("/api/eval/overview", headers=H()).json()["last_run"]["gate_pass"] is True
        for status in ("failed", "capped", "running"):
            with psycopg.connect(dsn, autocommit=True) as conn:
                conn.execute("UPDATE cc_eval_runs SET status = %s WHERE run_id = 'r1'", (status,))
            api.OVERVIEW_TTL_S = 0
            try:
                lr = c.get("/api/eval/overview", headers=H()).json()["last_run"]
            finally:
                api.OVERVIEW_TTL_S = 15.0
            assert lr["status"] == status and lr["gate_pass"] is None, status


def test_overview_production_day_is_named_and_utc():
    from datetime import datetime, timezone
    with world() as (c, dsn):
        p = c.get("/api/eval/overview", headers=H()).json()["production"]
        assert p["day"] == datetime.now(timezone.utc).strftime("%Y-%m-%d") and p["day_basis"] == "UTC"


def test_overview_cache_is_cleared_by_import_labels_and_promote():
    with world() as (c, dsn):
        assert c.get("/api/eval/overview", headers=H()).json()["datasets"]["count"] == 0
        r = c.post("/api/eval/datasets/import", json={"name": "faq", "rows": [{"question": "q", "ground_truth": "a"}]}, headers=H(perms="write"))
        assert r.status_code == 200
        assert c.get("/api/eval/overview", headers=H()).json()["datasets"]["count"] == 1, "import clears the cache"
        make_run(dsn)
        c.get("/api/eval/overview", headers=H())  # cache filled with zero labels
        first = c.get("/api/eval/labels?run_id=r1", headers=H(perms="content")).json()["queue"][0]
        assert c.post("/api/eval/labels", json={"run_id": "r1", "item_id": first["item_id"], "metric": first["metric"], "label": 1}, headers=H(perms="write")).status_code == 200
        assert [g["n"] for g in c.get("/api/eval/overview", headers=H()).json()["calibration"]["groups"]] == [1], "a label clears the cache"
        # a refused write leaves the cache alone
        before = c.get("/api/eval/overview", headers=H()).json()["as_of"]
        assert c.post("/api/eval/labels", json={"run_id": "r1", "item_id": "nope", "metric": "answer_correctness", "label": 1}, headers=H(perms="write")).status_code == 404
        assert c.get("/api/eval/overview", headers=H()).json()["as_of"] == before


def test_overview_cache_is_cleared_after_promoting_a_trace():
    with world() as (c, dsn):
        ref = _packets(dsn)
        c.post("/api/eval/datasets/import", json={"name": "support", "rows": [{"item_id": "seed", "input": "q"}]}, headers=H(perms="write"))
        assert c.get("/api/eval/overview", headers=H()).json()["datasets"]["latest"][0]["items"] == 1
        r = c.post("/api/eval/datasets/support/items/from-trace", json={"trace_ref": ref}, headers=H(perms="content"))
        assert r.status_code == 200, r.text
        assert c.get("/api/eval/overview", headers=H()).json()["datasets"]["latest"][0]["items"] == 2
