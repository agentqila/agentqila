"""Judges, rules, collections and the execution log through the real app (local mode, scratch Postgres, stub judge client):
every route is in both access tables; the flag off makes them all 404; a viewer reads but cannot change; an admin runs the
lifecycle; a judge test is capped like a rule (hard stop), obeys the kill switch and the content gate, and the log never
returns judged text. No provider is ever reached: the engine's live factory is replaced by the stub. Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import json

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from fastapi.routing import APIRoute  # noqa: E402

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import judge_engine as je  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import ROUTE_SCOPES, WORKSPACE  # noqa: E402
from _dash import auth, local_client, make_user  # noqa: E402
from _judge_world import BODY  # noqa: E402

READ = [("GET", "/api/judges/schema"), ("GET", "/api/judges"), ("GET", "/api/judges/{judge_id}"), ("GET", "/api/judges/{judge_id}/calibration"),
        ("GET", "/api/judge-rules"), ("GET", "/api/judge-rules/{rule_id}"), ("POST", "/api/judge-rules/preview"),
        ("GET", "/api/judge-collections"), ("GET", "/api/judge-collections/{collection_id}"),
        ("GET", "/api/judge-executions"), ("GET", "/api/judge-spend")]
CONFIG = [("POST", "/api/judges"), ("PATCH", "/api/judges/{judge_id}"), ("POST", "/api/judges/{judge_id}/versions"),
          ("PATCH", "/api/judges/{judge_id}/versions/{version}"), ("POST", "/api/judges/{judge_id}/versions/{version}/publish"),
          ("POST", "/api/judges/{judge_id}/fork"), ("POST", "/api/judges/{judge_id}/versions/{version}/test"),
          ("POST", "/api/judge-rules"), ("PATCH", "/api/judge-rules/{rule_id}"), ("DELETE", "/api/judge-rules/{rule_id}"),
          ("POST", "/api/judge-rules/{rule_id}/{action}"), ("POST", "/api/judge-collections"),
          ("POST", "/api/judge-collections/{collection_id}/versions"), ("PATCH", "/api/judge-collections/{collection_id}/versions/{version}"),
          ("POST", "/api/judge-collections/{collection_id}/versions/{version}/publish"), ("POST", "/api/judge-collections/{collection_id}/apply"),
          ("POST", "/api/judge-executions/{execution_id}/retry")]
KEY = "CC_TEST_JUDGE_ROUTES_KEY"


class Holder:
    stub = None


@pytest.fixture
def world(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    monkeypatch.setenv("CC_JUDGES_RULES", "on")
    monkeypatch.setenv("CC_JUDGES_ALLOW_STUB", "1")
    monkeypatch.delenv("CC_JUDGES_KILL", raising=False)
    monkeypatch.setenv(KEY, "not-a-key")
    monkeypatch.setenv("CC_PROXY_STORE_CONTENT", "1")
    monkeypatch.setenv("CC_EVAL_JUDGING_CEILING", "content")
    Holder.stub = je.StubJudgeClient(cost_usd=0.2)
    monkeypatch.setattr(je, "default_client_factory", lambda body, ctx: Holder.stub)
    with scratch_dsn("cc_judge_api") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            store.apply_r2_migration(conn, [("root", "admin", True)])
            conn.commit()
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": True, "recording": {"store_content": True, "debug_log": False}})
        app = server.create_app(dsn)
        app.test_dsn = dsn
        admin, viewer = make_user(app, Role.ADMIN), make_user(app, Role.VIEWER)
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(admin.name, Role.ADMIN, True), (viewer.name, Role.VIEWER, True)], complete=False)
            wstore.set_member(conn, "ws_default", admin.name, "admin", "setup")
            wstore.set_member(conn, "ws_default", viewer.name, "user", "setup")
            settings = {"evaluation_judging": "content", "judge_provider": "openai_compatible", "judge_model": "fake", "judge_base_url": "http://127.0.0.1:9",
                        "judge_price_in": "100", "judge_price_out": "100", "judge_key_env": KEY}
            conn.execute("INSERT INTO cc_eval_judging_settings (workspace_id, settings) VALUES ('ws_default', %s::jsonb) ON CONFLICT (workspace_id) DO UPDATE SET settings = EXCLUDED.settings",
                         (json.dumps(settings),))
            conn.commit()
        yield app, auth(admin.token), auth(viewer.token)


def mk_judge(c, admin, slug="helpful"):
    r = c.post("/api/judges", json={"name": slug.title(), "slug": slug, "body": BODY}, headers=admin)
    assert r.status_code == 200, r.text
    jid = r.json()["judge"]["judge_id"]
    assert c.post(f"/api/judges/{jid}/versions/1/publish", json={}, headers=admin).status_code == 200
    return jid


def test_every_route_is_registered_and_in_both_access_tables(world):
    app, _, _ = world
    served = {(m, r.path) for r in app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}}
    for key in READ + CONFIG:
        assert key in served, key
        assert key in ROUTE_PERMISSIONS and key in ROUTE_SCOPES and ROUTE_SCOPES[key] == WORKSPACE, key
    assert all(ROUTE_PERMISSIONS[k] == "read" for k in READ) and all(ROUTE_PERMISSIONS[k] == "config" for k in CONFIG)


def test_with_the_flag_off_every_route_answers_404_and_nothing_runs(world, monkeypatch):
    app, admin, viewer = world
    monkeypatch.setenv("CC_JUDGES_RULES", "off")
    c = local_client(app)
    for method, path, body in (("GET", "/api/judges/schema", None), ("GET", "/api/judges", None), ("GET", "/api/judge-rules", None),
                               ("GET", "/api/judge-executions", None), ("GET", "/api/judge-spend", None),
                               ("POST", "/api/judges", {"name": "x", "slug": "x", "body": BODY}), ("POST", "/api/judge-rules/preview", {})):
        r = c.request(method, path, json=body, headers=admin)
        assert r.status_code == 404 and r.json()["error"] == "judges_disabled", (method, path, r.status_code)
    assert Holder.stub.n_calls == 0


def test_a_viewer_reads_but_cannot_change(world):
    app, admin, viewer = world
    c = local_client(app)
    jid = mk_judge(c, admin)
    for method, path, body in (("POST", "/api/judges", {"name": "y", "slug": "y", "body": BODY}), ("PATCH", f"/api/judges/{jid}", {"rev": 1, "name": "z"}),
                               ("POST", f"/api/judges/{jid}/versions/1/test", {"items": [{"item_id": "a", "input": "q", "response": "a"}]}),
                               ("POST", "/api/judge-rules", {}), ("POST", "/api/judge-collections", {})):
        assert c.request(method, path, json=body, headers=viewer).status_code == 403, (method, path)
    for path in ("/api/judges/schema", "/api/judges", f"/api/judges/{jid}", "/api/judge-rules", "/api/judge-collections", "/api/judge-executions", "/api/judge-spend"):
        assert c.get(path, headers=viewer).status_code == 200, path
    assert Holder.stub.n_calls == 0


def test_the_schema_route_feeds_every_dropdown_from_rust(world):
    app, admin, _ = world
    s = local_client(app).get("/api/judges/schema", headers=admin).json()
    assert s["scales"] == ["binary", "ordinal_1_5", "unit_0_1"] and "run_completed" in s["triggers"] and "stub" in s["providers"]
    assert s["limits"]["default_rule_cap_usd"] == 2.0 and s["limits"]["default_workspace_cap_usd"] == 5.0 and s["kill_switch"] is False
    assert "json_correctness" in s["free_metrics"] and s["can_write"] is True
    assert s["judging_mode"] == "content"  # the mode in force, not the privacy mode
    jid = mk_judge(local_client(app), admin)
    row = [j for j in local_client(app).get("/api/judges", headers=admin).json()["judges"] if j["judge_id"] == jid][0]
    assert row["spend_7d_usd"] == 0 and row["calibration"]["status"] == "uncalibrated" and row["calibration"]["labels"] == 0


def test_judge_lifecycle_versions_and_the_archive_guard(world):
    app, admin, _ = world
    c = local_client(app)
    bad = c.post("/api/judges", json={"name": "Bad", "slug": "bad", "body": {**BODY, "scale": "0-10", "prompt": "{nope}"}}, headers=admin)
    assert bad.status_code == 422 and {e["code"] for e in bad.json()["errors"]} >= {"bad_scale", "unknown_placeholder"}
    jid = mk_judge(c, admin)
    d = c.get(f"/api/judges/{jid}", headers=admin).json()
    assert d["versions"][0]["state"] == "published" and len(d["versions"][0]["body_hash"]) == 64
    assert c.patch(f"/api/judges/{jid}/versions/1", json={"body": BODY}, headers=admin).status_code == 409  # frozen
    v2 = c.post(f"/api/judges/{jid}/versions", json={"from_version": 1}, headers=admin).json()["version"]
    assert v2["version"] == 2 and v2["state"] == "draft"
    r = c.post("/api/judge-rules", json={"name": "support", "sample_pct": 5, "daily_cap_usd": 2.0, "target_kind": "judge", "target_id": jid, "target_version": 1,
                                         "filters": {"agents": ["bot"]}}, headers=admin)
    assert r.status_code == 200, r.text
    rid = r.json()["rule"]["rule_id"]
    assert r.json()["rule"]["enabled"] is False  # a new rule starts off
    assert c.post(f"/api/judge-rules/{rid}/enable", json={}, headers=admin).json()["rule"]["enabled"] is True
    rev = c.get(f"/api/judges/{jid}", headers=admin).json()["judge"]["rev"]  # creating a version bumps it
    arch = c.patch(f"/api/judges/{jid}", json={"rev": rev, "status": "archived"}, headers=admin)
    assert arch.status_code == 409 and arch.json()["error"] == "in_use" and arch.json()["errors"][0]["rule_id"] == rid
    assert c.patch(f"/api/judges/{jid}", json={"rev": 1, "name": "stale"}, headers=admin).status_code == 409


def test_a_workspace_admin_cannot_read_or_change_another_workspaces_objects_or_built_ins(world):
    app, admin, _ = world
    c = local_client(app)
    jid = mk_judge(c, admin)
    import psycopg
    with psycopg.connect(app.test_dsn) as conn:
        conn.execute("INSERT INTO cc_judge_rules (rule_id, name, scope_kind, scope_id, org_id, workspace_id, enabled, sample_pct, target_kind, target_id, target_version, daily_cap_usd) "
                     "VALUES ('r_other', 'x', 'workspace', 'ws_other', 'org_x', 'ws_other', false, 5, 'judge', %s, 1, 2.0)", (jid,))
        conn.execute("INSERT INTO cc_judges (judge_id, slug, name, scope_kind, scope_id, org_id, workspace_id) VALUES ('j_other', 'other', 'Other', 'workspace', 'ws_other', 'org_x', 'ws_other')")
        conn.commit()
    for method, path, body in (("GET", "/api/judge-rules/r_other", None), ("POST", "/api/judge-rules/r_other/enable", {}), ("DELETE", "/api/judge-rules/r_other", None),
                               ("PATCH", "/api/judge-rules/r_other", {"rev": 1, "daily_cap_usd": 1000}), ("GET", "/api/judges/j_other", None),
                               ("PATCH", "/api/judges/j_other", {"rev": 1, "name": "mine now"}), ("POST", "/api/judges/j_other/versions/1/publish", {}),
                               ("POST", "/api/judges/j_other/versions/1/test", {"items": [{"item_id": "a", "input": "q", "response": "a"}]})):
        assert c.request(method, path, json=body, headers=admin).status_code == 404, (method, path)
    assert Holder.stub.n_calls == 0
    builtin = c.get("/api/judges", headers=admin).json()["judges"]
    sysj = [j for j in builtin if j["scope_kind"] == "system"]
    assert sysj, "built-ins are seeded on first use"
    assert c.patch(f"/api/judges/{sysj[0]['judge_id']}", json={"rev": 1, "name": "x"}, headers=admin).status_code == 409


def test_the_stub_provider_is_not_offered_in_a_normal_install(world, monkeypatch):
    app, admin, _ = world
    monkeypatch.delenv("CC_JUDGES_ALLOW_STUB")
    c = local_client(app)
    assert "stub" not in c.get("/api/judges/schema", headers=admin).json()["providers"]
    r = c.post("/api/judges", json={"name": "S", "slug": "s", "body": BODY}, headers=admin)
    assert r.status_code == 422 and r.json()["errors"][0]["field"] == "provider"


def test_preview_writes_nothing_and_a_rule_needs_a_cap(world):
    app, admin, _ = world
    c = local_client(app)
    jid = mk_judge(c, admin)
    p = c.post("/api/judge-rules/preview", json={"sample_pct": 5, "daily_cap_usd": 2.0, "target_kind": "judge", "target_id": jid, "target_version": 1}, headers=admin).json()
    assert p["known_price"] is True and "judged_per_day" in p and "privacy_statement" in p
    assert c.get("/api/judge-rules", headers=admin).json()["rules"] == []
    nocap = c.post("/api/judge-rules", json={"name": "n", "sample_pct": 5, "target_kind": "judge", "target_id": jid, "target_version": 1}, headers=admin)
    assert nocap.status_code == 422 and any(e["code"] == "bad_cap" for e in nocap.json()["errors"])
    too_wide = c.post("/api/judge-rules", json={"name": "n", "sample_pct": 80, "daily_cap_usd": 1, "target_kind": "judge", "target_id": jid, "target_version": 1}, headers=admin)
    assert too_wide.status_code == 200  # no eligible traffic: the preview costs $0 a day, so the 25% ceiling does not apply (Rust covers the over-ceiling case)


def test_a_judge_test_is_capped_by_the_hard_stop_and_the_log_holds_no_text(world):
    app, admin, _ = world
    c = local_client(app)
    jid = mk_judge(c, admin)
    canary = "CANARY-route-5521"
    items = [{"item_id": f"i{i}", "input": f"q {canary}", "response": f"a {canary}"} for i in range(12)]
    r = c.post(f"/api/judges/{jid}/versions/1/test", json={"items": items}, headers=admin)
    assert r.status_code == 200, r.text
    res = r.json()["results"]
    # $2 default cap, $0.2 settled per call: exactly ten calls, then the gate says no before any further call
    assert Holder.stub.n_calls == 10 and sum(1 for x in res if x["state"] == "done") == 10
    assert [x["code"] for x in res if x["state"] == "skipped_budget"] == ["rule_cap", "rule_cap"]
    assert canary not in r.text
    log = c.get("/api/judge-executions?limit=50", headers=admin)
    assert log.status_code == 200 and log.json()["total"] == 12 and canary not in log.text
    assert not any(k in log.json()["executions"][0] for k in ("input", "output", "response", "reason", "prompt"))
    spend = c.get("/api/judge-spend", headers=admin).json()
    assert abs(spend["workspace"]["spent_usd"] - 2.0) < 1e-6 and spend["cap_events"][0]["code"] == "rule_cap"
    csv_ = c.get("/api/judge-executions?format=csv", headers=admin)
    assert csv_.status_code == 200 and csv_.text.startswith("execution_id") and canary not in csv_.text


def test_the_kill_switch_and_the_content_gate_stop_a_judge_test_before_any_call(world, monkeypatch):
    app, admin, _ = world
    c = local_client(app)
    jid = mk_judge(c, admin)
    items = [{"item_id": "a", "input": "q", "response": "a"}]
    monkeypatch.setenv("CC_JUDGES_KILL", "on")
    r = c.post(f"/api/judges/{jid}/versions/1/test", json={"items": items}, headers=admin).json()
    assert r["results"][0]["state"] == "skipped_kill_switch" and Holder.stub.n_calls == 0
    monkeypatch.delenv("CC_JUDGES_KILL")
    import psycopg
    with psycopg.connect(app.test_dsn) as conn:
        conn.execute("UPDATE cc_eval_judging_settings SET settings = jsonb_set(settings, '{evaluation_judging}', '\"metadata\"') WHERE workspace_id = 'ws_default'")
        conn.commit()
    r = c.post(f"/api/judges/{jid}/versions/1/test", json={"items": items}, headers=admin).json()
    assert r["results"][0]["state"] == "skipped_judging_off" and Holder.stub.n_calls == 0


def test_collections_over_http_apply_gives_a_verdict_and_counts_every_score(world):
    app, admin, _ = world
    c = local_client(app)
    a, b = mk_judge(c, admin, "alpha"), mk_judge(c, admin, "beta")
    members = [{"kind": "judge", "id": a, "version": 1, "pass_bar": 0.5, "weight": 1}, {"kind": "judge", "id": b, "version": 1, "pass_bar": 0.5, "weight": 1},
               {"kind": "metric", "id": "json_correctness", "pass_bar": 1.0, "weight": 1}]
    assert c.post("/api/judge-collections", json={"name": "Dup", "slug": "dup", "members": [members[0], members[0]]}, headers=admin).status_code == 422
    col = c.post("/api/judge-collections", json={"name": "Support", "slug": "support", "members": members}, headers=admin).json()["collection"]
    cid = col["collection_id"]
    assert c.post(f"/api/judge-collections/{cid}/versions/1/publish", json={}, headers=admin).status_code == 200
    Holder.stub._cost = 0.01
    items = [{"item_id": f"i{i}", "input": "q", "response": "a"} for i in range(5)]
    r = c.post(f"/api/judge-collections/{cid}/apply", json={"version": 1, "items": items}, headers=admin)
    assert r.status_code == 200, r.text
    out = r.json()
    assert Holder.stub.n_calls == 10 and [j["scored"] for j in out["judges"]] == [5, 5]  # 5 items x 2 judges
    assert out["verdict"]["pass"] is False and out["verdict"]["members"][2]["pass"] is None  # the free metric has no score here: not a pass
    assert out["free_metrics"][0]["metric"] == "json_correctness"
    import psycopg
    with psycopg.connect(app.test_dsn) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cc_judge_executions WHERE trigger = 'collection_apply'").fetchone()[0] == 10
        assert conn.execute("SELECT COUNT(*) FROM cc_eval_scores WHERE collection_id = %s", (cid,)).fetchone()[0] == 10
