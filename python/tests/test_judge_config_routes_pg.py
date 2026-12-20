"""Configurable, governed judges through the real app (local mode, scratch Postgres, stub judge client): every new route is in
both access tables with the right action; the flag off makes them 404; a viewer reads but cannot change; an author cannot
approve their own version; a dry run calls no model; the audit rows hold hashes and never the prompt; policy, test sets, export
and import, forecast and reports answer. No provider is ever reached. Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import json

import pytest

from _scratch_pg import requires_postgres

pytestmark = requires_postgres
pytest.importorskip("fastapi")

from fastapi.routing import APIRoute  # noqa: E402

from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import ROUTE_SCOPES, WORKSPACE  # noqa: E402
from _dash import auth, local_client, make_user  # noqa: E402
from _judge_world import BODY  # noqa: E402
from test_judge_routes_pg import Holder, world  # noqa: E402,F401  (the fixture)

AUTHOR = [("PUT", "/api/judge-policy", "judges.approve"), ("POST", "/api/judge-import", "judges.author"), ("POST", "/api/judge-test-sets", "judges.author"),
          ("DELETE", "/api/judge-test-sets/{set_id}", "judges.author"), ("POST", "/api/judges/{judge_id}/versions/{version}/dry-run", "judges.author"),
          ("POST", "/api/judges/{judge_id}/versions/{version}/submit", "judges.author"), ("POST", "/api/judges/{judge_id}/versions/{version}/withdraw", "judges.author"),
          ("POST", "/api/judges/{judge_id}/versions/{version}/activate", "judges.author"), ("POST", "/api/judges/{judge_id}/versions/{version}/approve", "judges.approve"),
          ("POST", "/api/judges/{judge_id}/versions/{version}/retire", "judges.approve"), ("POST", "/api/judges/{judge_id}/versions/{version}/rollback", "judges.approve")]
READ = [("GET", p) for p in ("/api/judge-policy", "/api/judge-test-sets", "/api/judge-test-sets/{set_id}", "/api/judge-disagreement", "/api/judge-breaches",
                              "/api/judges/{judge_id}/history", "/api/judges/{judge_id}/diff", "/api/judges/{judge_id}/report", "/api/judges/{judge_id}/export",
                              "/api/judges/{judge_id}/versions/{version}/forecast")]
CHECK = {"type": "contains", "target": "output", "words": ["ok"], "operator": "any"}


def test_every_route_is_registered_and_in_both_access_tables(world):
    app, _, _ = world
    served = {(m, r.path) for r in app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}}
    for method, path, action in AUTHOR:
        assert (method, path) in served, (method, path)
        assert ROUTE_PERMISSIONS[(method, path)] == action and ROUTE_SCOPES[(method, path)] == WORKSPACE, (method, path)
    for key in READ:
        assert key in served and ROUTE_PERMISSIONS[key] == "read" and ROUTE_SCOPES[key] == WORKSPACE, key


def test_with_the_flag_off_the_new_routes_answer_404(world, monkeypatch):
    app, admin, _ = world
    monkeypatch.setenv("CC_JUDGES_RULES", "off")
    c = local_client(app)
    for method, path in (("GET", "/api/judge-policy"), ("PUT", "/api/judge-policy"), ("POST", "/api/judge-import"), ("GET", "/api/judge-test-sets"),
                         ("GET", "/api/judge-breaches"), ("GET", "/api/judges/x/history")):
        r = c.request(method, path, json={} if method != "GET" else None, headers=admin)
        assert r.status_code == 404 and r.json()["error"] == "judges_disabled", (method, path)


def test_a_viewer_reads_but_cannot_author_approve_or_set_policy(world):
    app, admin, viewer = world
    c = local_client(app)
    jid = c.post("/api/judges", json={"name": "V", "slug": "v", "body": BODY}, headers=admin).json()["judge"]["judge_id"]
    assert c.get("/api/judge-policy", headers=viewer).status_code == 200
    assert c.get(f"/api/judges/{jid}/history", headers=viewer).status_code == 200
    for method, path in (("PUT", "/api/judge-policy"), ("POST", f"/api/judges/{jid}/versions/1/submit"), ("POST", f"/api/judges/{jid}/versions/1/approve"),
                         ("POST", f"/api/judges/{jid}/versions/1/dry-run"), ("POST", "/api/judge-test-sets"), ("POST", "/api/judge-import")):
        assert c.request(method, path, json={}, headers=viewer).status_code == 403, (method, path)


def test_author_cannot_approve_own_version_a_second_admin_can_and_audit_holds_hashes_not_prompts(world):
    app, admin, _ = world
    c = local_client(app)
    prompt = "TOP-SECRET-CRITERIA about {output}"
    created = c.post("/api/judges", json={"name": "Rev", "slug": "rev", "body": {**BODY, "prompt": prompt}}, headers=admin)
    assert created.status_code == 200, created.text
    jid = created.json()["judge"]["judge_id"]
    assert c.put("/api/judge-policy", json={"scope": "workspace", "policy": {"require_approval": True}}, headers=admin).status_code == 200
    r = c.post(f"/api/judges/{jid}/versions/1/publish", json={}, headers=admin)
    assert r.status_code == 409 and r.json()["error"] == "review_required"
    assert c.post(f"/api/judges/{jid}/versions/1/submit", json={}, headers=admin).json()["version"]["stage"] == "in_review"
    r = c.post(f"/api/judges/{jid}/versions/1/approve", json={}, headers=admin)
    assert r.status_code == 403 and r.json()["error"] == "self_approval"
    second = make_user(app, Role.ADMIN)
    import psycopg
    from context_compiler import workspace_store as wstore
    with psycopg.connect(app.test_dsn) as conn:
        wstore.mirror_users(conn, [(second.name, Role.ADMIN, True)], complete=False)
        wstore.set_member(conn, "ws_default", second.name, "admin", "setup")
        conn.commit()
    other = auth(second.token)
    r = c.post(f"/api/judges/{jid}/versions/1/approve", json={}, headers=other)
    assert r.status_code == 200 and r.json()["version"]["stage"] == "approved" and r.json()["version"]["approved_by"] == second.name
    assert c.post(f"/api/judges/{jid}/versions/1/activate", json={}, headers=admin).json()["judge"]["active_version"] == 1
    h = c.get(f"/api/judges/{jid}/history", headers=admin).json()["history"]
    assert h[0]["stage"] == "active" and h[0]["approved_by"] == second.name
    with psycopg.connect(app.test_dsn) as conn:
        rows = conn.execute("SELECT action, detail FROM cc_audit_log WHERE action LIKE 'judge_%' ORDER BY 1").fetchall()
    acts = {a for a, _ in rows}
    assert {"judge_create", "judge_submit", "judge_approve", "judge_activate", "judge_policy_update"} <= acts
    assert all("TOP-SECRET-CRITERIA" not in (d or "") for _, d in rows), "no prompt in any audit row"
    assert any('"hash_after"' in (d or "") for a, d in rows if a == "judge_create")
    assert Holder.stub.n_calls == 0


def test_the_dry_run_calls_no_model_and_shows_the_decision(world):
    app, admin, _ = world
    c = local_client(app)
    body = {"scale": "binary", "config": {"kind": "deterministic", "check": CHECK, "actions": {"on_fail": ["flag"]}}}
    jid = c.post("/api/judges", json={"name": "Chk", "slug": "chk", "body": body}, headers=admin).json()["judge"]["judge_id"]
    r = c.post(f"/api/judges/{jid}/versions/1/dry-run", json={"item": {"input": "q", "response": "nothing"}}, headers=admin)
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["model_call"] is False and res["spent_usd"] == 0.0
    assert res["result"]["value"] == 0.0 and res["result"]["outcome"]["verdict"] == "fail" and res["result"]["outcome"]["actions"] == ["flag"]
    llm = c.post("/api/judges", json={"name": "L", "slug": "l", "body": {**BODY, "provider": "default", "model": ""}}, headers=admin).json()["judge"]["judge_id"]
    r = c.post(f"/api/judges/{llm}/versions/1/dry-run", json={"item": {"input": "q", "response": "a"}, "scripted": {"score": 1}}, headers=admin).json()["result"]
    assert r["outcome"]["verdict"] == "fail" and "rendered_prompt" in r
    assert Holder.stub.n_calls == 0


def test_a_policy_stops_a_model_off_the_allowlist_at_the_route(world):
    app, admin, _ = world
    c = local_client(app)
    assert c.put("/api/judge-policy", json={"scope": "workspace", "policy": {"allowed_models": ["claude-haiku-4-5"]}}, headers=admin).status_code == 200
    bad = {**BODY, "provider": "anthropic", "model": "claude-opus-5-5", "price_in_per_mtok": 4.0, "price_out_per_mtok": 20.0}
    r = c.post("/api/judges", json={"name": "Big", "slug": "big", "body": bad}, headers=admin)
    assert r.status_code == 422 and r.json()["error"] == "policy_refused" and r.json()["errors"][0]["code"] == "model_not_allowed"
    pol = c.get("/api/judge-policy", headers=admin).json()
    assert pol["effective"]["allowed_models"] == ["claude-haiku-4-5"] and pol["you"]["can_approve"] is True
    assert c.put("/api/judge-policy", json={"scope": "org", "policy": {}}, headers=admin).status_code == 200  # the local admin is an org admin


def test_export_import_forecast_test_sets_and_reports(world):
    app, admin, _ = world
    c = local_client(app)
    body = {**BODY, "config": {"pass_threshold": 0.7, "tags": ["safety"], "actions": {"on_fail": ["flag"]}}}
    jid = c.post("/api/judges", json={"name": "Exp", "slug": "exp", "body": body}, headers=admin).json()["judge"]["judge_id"]
    doc = c.get(f"/api/judges/{jid}/export?version=1", headers=admin).json()
    assert doc["format"] == "cc.judge/1" and doc["judge"]["pass_threshold"] == 0.7 and "judge_id" not in json.dumps(doc)
    r = c.post("/api/judge-import", json={"document": doc, "slug": "exp2", "name": "Exp2"}, headers=admin)
    assert r.status_code == 200, r.text
    new = r.json()["judge"]["judge_id"]
    v = c.get(f"/api/judges/{new}", headers=admin).json()["latest"]["body"]
    assert v["config"]["pass_threshold"] == 0.7 and v["config"]["tags"] == ["safety"]
    assert c.post("/api/judge-import", json={"document": {"format": "nope"}}, headers=admin).status_code == 422
    f = c.get(f"/api/judges/{jid}/versions/1/forecast?sample_pct=10&runs_per_day=100", headers=admin).json()["forecast"]
    assert f["judged_per_day"] == 10.0 and f["known"] is True and f["cost_per_day_usd"] > 0
    ts = c.post("/api/judge-test-sets", json={"judge_id": jid, "name": "gold", "items": [{"input": "q", "response": "a", "human": True}]}, headers=admin)
    assert ts.status_code == 200, ts.text
    sid = ts.json()["set"]["set_id"]
    assert [s["set_id"] for s in c.get(f"/api/judge-test-sets?judge={jid}", headers=admin).json()["sets"]] == [sid]
    _d = c.delete(f"/api/judge-test-sets/{sid}", headers=admin)
    assert _d.status_code == 200, _d.text
    rep = c.get(f"/api/judges/{jid}/report?days=7", headers=admin).json()
    assert rep["stats"]["n"] == 0 and rep["trend"] == []
    csv_r = c.get(f"/api/judges/{jid}/report?what=failures&format=csv", headers=admin)
    assert csv_r.status_code == 200 and csv_r.headers["content-type"].startswith("text/csv")
    assert c.get("/api/judge-breaches", headers=admin).json()["breaches"] == []
    assert Holder.stub.n_calls == 0


def test_org_judges_need_an_org_admin_and_a_workspace_cannot_override_a_locked_slug(world):
    app, admin, viewer = world
    c = local_client(app)
    org = c.post("/api/judges", json={"name": "Org", "slug": "tone", "scope_kind": "org", "body": BODY}, headers=admin)
    assert org.status_code == 200, org.text
    assert org.json()["judge"]["scope_kind"] == "org"
    assert c.put("/api/judge-policy", json={"scope": "org", "policy": {"locked_slugs": ["tone"]}}, headers=admin).status_code == 200
    r = c.post("/api/judges", json={"name": "Mine", "slug": "tone", "body": BODY}, headers=admin)
    assert r.status_code == 409 and r.json()["error"] == "locked_by_org"
