"""Workflow route behavior over real PostgreSQL. Test-only middleware supplies authenticated context;
the production middleware and scope-map invariants are covered by the dashboard suites.
"""
import json
from types import SimpleNamespace
import uuid

import pytest
from _scratch_pg import requires_postgres
from test_workflow_store_pg import dsn, snapshot  # noqa: F401
from context_compiler import workflow_api, privacy_mode as pm, key_management as km
from context_compiler.dashboard import access, scope
from test_workbench import capture, provider, reviewed  # noqa: F401

pytestmark = requires_postgres


@pytest.fixture
def api(dsn, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from psycopg_pool import ConnectionPool
    monkeypatch.setenv("CC_WORKFLOW_VERSION_KEY", "11" * 32)
    monkeypatch.setenv("CC_ENCRYPTION_KEY", "22" * 32)
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    monkeypatch.setenv("CC_PRIVACY_MODE", "standard")
    monkeypatch.delenv("CC_WORKBENCH_API_KEY", raising=False)
    pm.set_resolver(pm.PrivacyResolver()); km.set_ring(None)
    pool = ConnectionPool(dsn, min_size=1, max_size=2, timeout=5, kwargs={"connect_timeout": 5}, check=ConnectionPool.check_connection)
    app, audits, state = FastAPI(), [], {"audit_fails": False}
    @app.middleware("http")
    async def test_context(request, call_next):
        who = access._principal.set({"sub": request.headers.get("x-test-user", "author"), "role": request.headers.get("x-test-role", "operator")})
        ws = scope._scope.set({"workspace": request.headers.get("x-test-workspace", "ws_api")})
        try:
            return await call_next(request)
        finally:
            scope._scope.reset(ws); access._principal.reset(who)
    async def audit(*args):
        if state["audit_fails"]:
            raise RuntimeError("do not leak private audit failure text")
        audits.append(args[:3])
    workflow_api.register_routes(app, lambda: SimpleNamespace(_pool=pool), audit)

    def manual_policy():  # no row = manual; fixture teardown runs even when a test fails midway (slice 5 isolation fix)
        with pool.connection() as conn:
            conn.execute("DELETE FROM cc_workflow_approval_policy WHERE workspace_id='ws_api'")
            conn.commit()
    manual_policy()
    try:
        with TestClient(app) as client:
            yield client, audits, state
    finally:
        manual_policy()
        pool.close(); pm.set_resolver(pm.PrivacyResolver()); km.set_ring(None)


def test_capture_review_new_revision_and_access_controls(api, snapshot):
    client, audits, state = api
    workflow = str(uuid.uuid4()); base = f"/api/workbench/workflows/{workflow}/versions"
    result = client.post(base, json={"snapshot": snapshot, "capture_content": True})
    assert result.status_code == 200, result.text
    row = result.json(); url = base + "/" + row["version_id"]
    assert "private" not in result.text and result.headers["cache-control"] == "no-store"
    assert client.get(url).json().get("snapshot") is None
    revealed = client.get(url + "?content=1")
    assert revealed.status_code == 200 and revealed.json()["snapshot"] == snapshot
    assert client.get(url + "?content=1", headers={"x-test-role": "viewer"}).status_code == 403
    assert client.post(url + "/review").status_code == 403
    assert client.post(url + "/review", headers={"x-test-user": "reviewer"}).status_code == 200
    updated = client.post(base, json={"snapshot": snapshot, "capture_content": True, "parent_version": row["version_id"]})
    assert updated.status_code == 200 and updated.json()["reviewer_ref"] is None
    assert client.post(base, json={"snapshot": snapshot}).status_code == 409
    assert client.get(url, headers={"x-test-workspace": "ws_foreign"}).status_code == 404
    assert client.delete(url + "/content").status_code == 403  # operator is not config admin
    assert "private" not in json.dumps(audits)
    state["audit_fails"] = True
    denied = client.get(url + "?content=1")
    assert denied.status_code == 503 and "snapshot" not in denied.text and "private" not in denied.text


def test_metadata_default_explicit_content_permission_and_encryption_required(api, snapshot, monkeypatch):
    client, _, _ = api
    base = f"/api/workbench/workflows/{uuid.uuid4()}/versions"
    row = client.post(base, json={"snapshot": snapshot}).json()
    assert row["captures_content"] is False
    assert client.get(base + "/" + row["version_id"] + "?content=1").status_code == 404
    assert client.post(base, json={"snapshot": snapshot}, headers={"x-test-role": "viewer"}).status_code == 403
    monkeypatch.delenv("CC_ENCRYPTION_KEY")
    base = f"/api/workbench/workflows/{uuid.uuid4()}/versions"
    assert client.post(base, json={"snapshot": snapshot, "capture_content": True}).status_code == 503


def test_report_revision_reference_and_content_deletion(api, snapshot):
    client, _, _ = api
    workflow = str(uuid.uuid4()); base = f"/api/workbench/workflows/{workflow}/versions"
    row = client.post(base, json={"snapshot": snapshot, "capture_content": True}).json()
    url = base + "/" + row["version_id"]
    report = {"workflow_reference": {"workflow_id": workflow, "version_id": row["version_id"], "digest": row["digest"]}, "response": "private result"}
    assert client.post(url + "/experiments", json={"digest": row["digest"], "report": report}).status_code == 403
    assert client.post(url + "/review", headers={"x-test-user": "reviewer"}).status_code == 200
    bad = client.post(url + "/experiments", json={"digest": row["digest"], "report": {}})
    assert bad.status_code == 409
    saved = client.post(url + "/experiments", json={"digest": row["digest"], "report": report})
    assert saved.status_code == 200
    read = client.get(url + "/experiments/" + saved.json()["experiment_id"])
    assert read.json()["report"]["response"] == "private result"
    assert client.delete(url + "/content", headers={"x-test-role": "admin"}).status_code == 200
    assert client.get(url + "?content=1").status_code == 404
    assert client.get(url).status_code == 200


# Auto workflow capture slice 4: approval only at promotion (Q5).
def _capture(dsn, workflow, tools, ws="ws_api"):
    import psycopg
    from context_compiler import workflow_store as storage
    body = {"model": "claude-x", "system": "Be brief.", "tools": tools, "messages": [{"role": "user", "content": "x"}]}
    with psycopg.connect(dsn) as conn:
        with conn.transaction():
            return storage.Store(conn, ws).capture(workflow, "anthropic", body, "metadata", request_id=uuid.uuid4().hex)["version_id"]


def _audit_rows(dsn, action):
    import psycopg
    with psycopg.connect(dsn) as conn:
        return conn.execute("SELECT actor, resource_id, detail FROM cc_audit_log WHERE action=%s ORDER BY id", (action,)).fetchall()


def test_manual_approval_unlocks_promotion_of_that_digest_only(api, dsn):
    client, _, _ = api
    workflow = str(uuid.uuid4()); base = f"/api/workbench/workflows/{workflow}/versions"
    v1 = _capture(dsn, workflow, [{"name": "read"}])
    v2 = _capture(dsn, workflow, [{"name": "read"}, {"name": "write"}])
    assert client.get(base).status_code == 200  # capture and versioning needed no approval
    state = client.get(f"{base}/{v1}/approval").json()
    assert state["policy"] == "manual" and state["approval"] is None and "rule" not in state
    refused = client.post(f"{base}/{v1}/promote", json={"target": "baseline"})
    assert refused.status_code == 403 and refused.json()["error"] == "workflow_approval_required"
    assert client.post(f"{base}/{v1}/promote", json={"target": "production"}).status_code == 422
    assert client.post(f"{base}/{v1}/approve", headers={"x-test-role": "viewer"}).status_code == 403
    ok = client.post(f"{base}/{v1}/approve", headers={"x-test-user": "alice"})
    assert ok.status_code == 200 and ok.json()["approval"]["approver_ref"] and ok.json()["approval"]["digest"] == ok.json()["digest"]
    assert client.post(f"{base}/{v1}/approve", headers={"x-test-user": "bob"}).status_code == 409  # one approval per version
    promoted = client.post(f"{base}/{v1}/promote", json={"target": "regression_case"}, headers={"x-test-user": "carol"})
    assert promoted.status_code == 200 and promoted.json()["promotions"][0]["target"] == "regression_case"
    # v1's approval does not unlock v2 (another digest)
    assert client.post(f"{base}/{v2}/promote", json={"target": "baseline"}).json()["error"] == "workflow_approval_required"
    rows = _audit_rows(dsn, "workflow.approve")
    mine = [r for r in rows if r[1] == v1]
    assert mine and mine[-1][0] == "alice" and '"approved_by": "principal"' in mine[-1][2]
    promo = [r for r in _audit_rows(dsn, "workflow.promote") if r[1] == v1]
    assert promo[-1][0] == "carol" and "regression_case" in promo[-1][2]


def test_rule_policy_is_admin_only_and_approves_only_without_new_tools_or_mcp_servers(api, dsn):
    client, _, _ = api
    assert client.put("/api/workbench/workflow-approval-policy", json={"policy": "rule"}).status_code == 403
    assert client.put("/api/workbench/workflow-approval-policy", json={"policy": "auto"}, headers={"x-test-role": "admin"}).status_code == 422
    put = client.put("/api/workbench/workflow-approval-policy", json={"policy": "rule"}, headers={"x-test-role": "admin"}).json()
    assert put["policy"] == "rule" and put["options"] == ["manual", "rule"]  # the choices come from the store's list
    policy_audit = _audit_rows(dsn, "workflow.approval_policy.set")
    assert policy_audit and '"new": "rule"' in policy_audit[-1][2]
    workflow = str(uuid.uuid4()); base = f"/api/workbench/workflows/{workflow}/versions"
    tools = [{"name": "read"}, {"name": "mcp__git__log"}]
    v1 = _capture(dsn, workflow, tools)
    # no approved version yet: the rule cannot approve, a person must
    first = client.post(f"{base}/{v1}/promote", json={"target": "baseline"})
    assert first.status_code == 403
    assert client.get(f"{base}/{v1}/approval").json()["rule"]["reason"] == "no_approved_version"
    assert client.post(f"{base}/{v1}/approve", headers={"x-test-user": "alice"}).status_code == 200
    # same tools, changed system prompt is not part of this test's body; a changed settings value makes a new version
    import psycopg
    from context_compiler import workflow_store as storage
    with psycopg.connect(dsn) as conn:
        with conn.transaction():
            v2 = storage.Store(conn, "ws_api").capture(workflow, "anthropic", {"model": "claude-x", "system": "Be thorough.", "tools": tools, "messages": []},
                                                        "metadata", request_id=uuid.uuid4().hex)["version_id"]
    auto = client.post(f"{base}/{v2}/promote", json={"target": "release_gate"})
    assert auto.status_code == 200, auto.text
    assert auto.json()["approval"]["rule_id"] == "same-agent-no-new-tools-v1" and auto.json()["approval"]["approver_ref"] is None
    rule_rows = [r for r in _audit_rows(dsn, "workflow.approve") if r[1] == v2]
    assert rule_rows[-1][0] == "rule:same-agent-no-new-tools-v1"
    v3 = _capture(dsn, workflow, tools + [{"name": "write"}])
    assert client.post(f"{base}/{v3}/promote", json={"target": "baseline"}).status_code == 403
    assert client.get(f"{base}/{v3}/approval").json()["rule"]["reason"] == "new_tools"
    v4 = _capture(dsn, workflow, [{"name": "read"}, {"name": "mcp__git__log"}, {"name": "mcp__web__get"}])
    assert client.post(f"{base}/{v4}/promote", json={"target": "baseline"}).status_code == 403
    assert client.get(f"{base}/{v4}/approval").json()["rule"]["approve"] is False
    assert client.put("/api/workbench/workflow-approval-policy", json={"policy": "manual"}, headers={"x-test-role": "admin"}).status_code == 200


def test_rule_falls_back_to_manual_for_a_version_without_a_definition_record(api, dsn, snapshot):
    client, _, _ = api
    client.put("/api/workbench/workflow-approval-policy", json={"policy": "rule"}, headers={"x-test-role": "admin"})
    workflow = str(uuid.uuid4()); base = f"/api/workbench/workflows/{workflow}/versions"
    v1 = client.post(base, json={"snapshot": snapshot}).json()["version_id"]  # supplied: no record
    assert client.post(f"{base}/{v1}/approve", headers={"x-test-user": "alice"}).status_code == 200
    v2 = client.post(base, json={"snapshot": snapshot, "parent_version": v1}).json()["version_id"]
    assert client.get(f"{base}/{v2}/approval").json()["rule"]["reason"] == "definition_record_missing"
    assert client.post(f"{base}/{v2}/promote", json={"target": "baseline"}).status_code == 403
    client.put("/api/workbench/workflow-approval-policy", json={"policy": "manual"}, headers={"x-test-role": "admin"})


def test_concurrent_approve_race_returns_409_not_503(api, dsn, monkeypatch):
    client, _, _ = api
    workflow = str(uuid.uuid4()); base = f"/api/workbench/workflows/{workflow}/versions"
    v1 = _capture(dsn, workflow, [{"name": "read"}])
    assert client.post(f"{base}/{v1}/approve", headers={"x-test-user": "alice"}).status_code == 200
    from context_compiler import workflow_store
    monkeypatch.setattr(workflow_store.Store, "_approval", lambda self, version: None)  # the loser passed the check first
    lost = client.post(f"{base}/{v1}/approve", headers={"x-test-user": "bob"})
    assert lost.status_code == 409 and lost.json()["error"] == "workflow_revision_conflict_reload"
def test_authenticated_recorded_replay_and_release_evidence_are_encrypted(api, snapshot, capture, provider, monkeypatch):
    from context_compiler import workbench
    client, audits, _ = api
    capture["workspace"] = "ws_api"; capture["endpoint"] = provider[0]
    # Model a separate local operator adapter; all API calls below remain shared-mode.
    with monkeypatch.context() as local:
        local.setenv("CC_INSTALL_MODE", "local")
        case, review, key = reviewed(capture)
        report = workbench.experiment(case,review,key,allow_content=True,allow_model_calls=True,record_transcript=True)
    snapshot["case"] = case
    snapshot["messages"] = [{"role":"user","content":case["input"]}]
    workflow = str(uuid.uuid4()); base = f"/api/workbench/workflows/{workflow}/versions"
    created = client.post(base, json={"snapshot":snapshot,"capture_content":True})
    assert created.status_code == 200, created.text
    row = created.json()
    url = base + "/" + row["version_id"]
    assert client.post(url+"/review",headers={"x-test-user":"reviewer"}).status_code == 200
    report["workflow_reference"] = {"workflow_id":workflow,"version_id":row["version_id"],"digest":row["digest"]}
    saved = client.post(url+"/experiments",json={"digest":row["digest"],"report":report}).json()
    path = url+"/experiments/"+saved["experiment_id"]+"/replay"
    assert client.post(path,json={"arm":"candidate","trial":0},headers={"x-test-role":"viewer"}).status_code == 403
    assert client.post(path,json={"arm":"candidate","trial":0},headers={"x-test-workspace":"foreign"}).status_code == 404
    before = len(provider[1])
    replay = client.post(path,json={"arm":"candidate","trial":0})
    assert replay.status_code == 200, replay.text
    assert replay.json()["result"]["network_calls"] == 0 and len(provider[1]) == before
    sources = [{"workflow_id":workflow,"version_id":row["version_id"],"experiment_id":saved["experiment_id"]}]
    result = client.post(url+"/release-evidence",json={"sources":sources,"criteria":{"minimum_cases":3}})
    assert result.status_code == 200, result.text
    assert result.json()["result"]["status"] == "refused"
    assert result.json()["result"]["promotion_allowed"] is False
    assert "insufficient_distinct_cases" in result.json()["result"]["missing"]
    assert capture["input"] not in result.text and audits
