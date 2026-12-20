"""Key management (BYOK) routes and rotation on a scratch Postgres database, shared mode, with a fake key service (no
network, no real KMS): org admins only; configure probes the key before writing; rotation re-wraps stored content
without touching the data; disable / enable are audit-logged and fail closed; going back to local is refused while
envelope content remains; answers carry key references, never keys or text."""
from __future__ import annotations

import time
import uuid
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
pytest.importorskip("fastapi")

from fastapi.routing import APIRoute  # noqa: E402

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import key_api, key_management as km, privacy_mode as pm  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402
from test_key_management import FakeKms, LOCAL_KEY  # noqa: E402

CANARY = "ZEBRA-CANARY-7731 quarterly plan for the Falcon account"
PATH = "/api/account/key-management"
ARN = "arn:aws:kms:eu-west-1:111122223333:key/abcd"
ARN2 = "arn:aws:kms:eu-west-1:111122223333:key/efgh"


class W(SimpleNamespace):
    def __repr__(self):  # a failing assert prints its fixtures: never the DSN
        return "W"


@pytest.fixture
def w(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    monkeypatch.setenv("CC_ENCRYPTION_KEY", LOCAL_KEY)
    with scratch_dsn("cc_kms") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            conn.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        kms = {ARN: FakeKms(ARN), ARN2: FakeKms(ARN2)}
        ring = km.KeyRing(lambda: psycopg.connect(dsn), factory=lambda kind, ref, cfg: kms[ref], row_ttl=0.0)
        km.set_ring(ring)
        pm.set_resolver(None)
        app = server.create_app(dsn)
        roles = {"admin": Role.ADMIN, "viewer": Role.VIEWER}
        users = {n: make_user(app, r) for n, r in roles.items()}
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(users[n].name, r, True) for n, r in roles.items()], complete=False)
            conn.commit()
        yield W(app=app, dsn=dsn, users=users, c=remote_client(app), kms=kms, ring=ring, seen=[])
        km.set_ring(None)
        pm.CURRENT_WORKSPACE.set(None)


def call(w, who, method, path, body=None):
    kw = {"headers": auth(w.users[who].token)}
    if body is not None:
        kw["json"] = body
    r = w.c.request(method, path, **kw)
    w.seen.append(r.text)
    return r


def sql(w, q, args=()):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        cur = conn.execute(q, args)
        rows = cur.fetchall() if cur.description else []
        conn.commit()
        return rows


def audit(w, action):
    return sql(w, "SELECT actor, resource_id, detail FROM cc_audit_log WHERE action = %s ORDER BY id", (action,))


def seed_content(w, n=3):
    """n stored content rows written through the privacy path, as the proxy would (workspace ws_default)."""
    pm.CURRENT_WORKSPACE.set("ws_default")
    ids = []
    for i in range(n):
        o, c, prot = pm.protect_pair(f"original {i} {CANARY}", f"compressed {i}", "encrypted")
        pid = str(uuid.uuid4())
        sql(w, "INSERT INTO cc_content (packet_id, original_text, compressed_text, original_tokens, compressed_tokens, "
               "source_type, protection) VALUES (%s, %s, %s, 1, 1, 'test', %s)", (pid, o, c, prot))
        sql(w, "INSERT INTO cc_telemetry (packet_id, agent_id, input_tokens, output_tokens, compression_ratio, "
               "quality_score, latency_ms) VALUES (%s, 'a', 1, 1, 1, 1, 1)", (pid,))  # the link the tenant policy reads
        ids.append(pid)
    pm.CURRENT_WORKSPACE.set(None)
    return ids


def test_key_removal_refuses_retained_encrypted_rule_history(w):
    from context_compiler import workflow_store
    assert call(w, "admin", "PUT", PATH, {"provider":"aws", "key_ref":ARN}).status_code == 200
    token = workflow_store.seal({"private": CANARY}, "ws_default", "rule_revision/" + "a"*64)
    sql(w, "INSERT INTO cc_rule_versions (digest,rule_id,rule_version,ciphertext) VALUES (%s,%s,1,%s)", ("a"*64, "test-key-removal", token))
    response = call(w, "admin", "PUT", PATH, {"provider":"local"})
    assert response.status_code == 409 and response.json()["error"] == "envelope_data_remains"
    assert call(w, "admin", "GET", PATH).json()["provider"] == "aws"

    response = call(w, "admin", "PUT", PATH, {"provider":"azure", "key_ref":"https://example.vault.azure.net/keys/test"})
    assert response.status_code == 409 and response.json()["error"] == "envelope_provider_change_refused"
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        ambient = km.CURRENT_ORG.set("org_other")
        try:
            assert km._retained_workflow_envelopes(conn, w.ring, "org_default")
            assert not km._retained_workflow_envelopes(conn, w.ring, "org_other")
        finally:
            km.CURRENT_ORG.reset(ambient)


def test_rotation_rewraps_workflow_reports_and_rule_history_without_changing_payload(w, monkeypatch):
    import psycopg
    from context_compiler import workflow_store as workflows
    monkeypatch.setenv("CC_WORKFLOW_VERSION_KEY", "11" * 32)
    workflow = str(uuid.uuid4())
    with psycopg.connect(w.dsn) as conn:
        history = workflows.Store(conn, "ws_default")
        revision = history.append(workflow, None, {"schema":1,"messages":[{"role":"user","content":CANARY}],"events":[],"configuration":{},"case":None}, "author", capture_content=True)
        version = revision["version_id"]
        history.review(workflow, version, "reviewer")
        report = {"workflow_reference":{"workflow_id":workflow,"version_id":version,"digest":revision["digest"]},"private":CANARY}
        experiment = history.experiment(workflow, version, revision["digest"], report, "operator")["experiment_id"]
        token = workflows.seal({"private":CANARY}, "ws_default", "rule_revision/"+"a"*64)
        conn.execute("INSERT INTO cc_rule_versions(digest,rule_id,rule_version,ciphertext) VALUES (%s,'rotation-test',1,%s)", ("a"*64,token))
    before = {table:sql(w, f"SELECT ciphertext FROM {table}")[0][0] for table in ("cc_workflow_artifacts","cc_workflow_experiments","cc_rule_versions")}
    assert call(w,"admin","PUT",PATH,{"provider":"aws","key_ref":ARN}).status_code == 200
    with psycopg.connect(w.dsn) as locked:
        locked.execute("SELECT 1 FROM cc_workflow_artifacts FOR UPDATE")
        refused = call(w,"admin","POST",PATH+"/rotate",{"limit":1})
        assert refused.status_code == 503
        assert sql(w,"SELECT ciphertext FROM cc_workflow_artifacts")[0][0] == before["cc_workflow_artifacts"]
        locked.rollback()
    cursor, total = "", 0
    for _ in range(10):
        response = call(w,"admin","POST",PATH+"/rotate",{"after":cursor,"limit":1})
        assert response.status_code == 200, response.text
        batch = response.json();total += batch["rewrapped"]
        assert batch["failed"] == 0
        if not batch["more"]: break
        cursor = batch["last"]
    else: pytest.fail("rotation did not finish")
    assert total == 3
    for table, old in before.items():
        new = sql(w,f"SELECT ciphertext FROM {table}")[0][0]
        assert new != old and new.split(":")[-1] == old.split(":")[-1]
        assert CANARY not in new
    retained = {table:sql(w,f"SELECT ciphertext FROM {table}")[0][0] for table in before}
    w.kms[ARN].state = "disabled"
    failed = call(w,"admin","POST",PATH+"/rotate",{"key_ref":ARN2}).json()
    assert failed["failed"] == 3 and failed["rewrapped"] == 0
    assert {table:sql(w,f"SELECT ciphertext FROM {table}")[0][0] for table in before} == retained
    stale = call(w,"admin","POST",PATH+"/rotate",{"after":cursor})
    assert stale.status_code == 409 and stale.json()["error"] == "rotation_revision_conflict_restart"
    w.kms[ARN].state = "active"
    repaired = call(w,"admin","POST",PATH+"/rotate",{}).json()
    assert repaired["rewrapped"] == 3 and repaired["failed"] == 0 and not repaired["more"]
    with psycopg.connect(w.dsn) as conn:
        history = workflows.Store(conn,"ws_default")
        assert history.get(workflow,version,content=True)["snapshot"]["messages"][0]["content"] == CANARY
        assert history.get_experiment(workflow,version,experiment)["report"] == report
        with pytest.raises(psycopg.Error):
            conn.execute("UPDATE cc_rule_versions SET rule_version=2 WHERE digest=%s",("a"*64,))
    assert CANARY not in " ".join(w.seen)


def test_rotation_rewraps_assurance_without_changing_revision_or_plaintext_metadata(w,monkeypatch):
    import psycopg
    from context_compiler.assurance_store import Store
    monkeypatch.setenv("CC_WORKFLOW_VERSION_KEY","11"*32)
    assert call(w,"admin","PUT",PATH,{"provider":"aws","key_ref":ARN}).status_code==200
    object_id=str(uuid.uuid4())
    with psycopg.connect(w.dsn) as conn:
        row=Store(conn,"ws_default").append("observer",object_id,{"private":CANARY},"author",state="pending")
        before=conn.execute("SELECT ciphertext FROM cc_assurance_records WHERE record_id=%s",(row["record_id"],)).fetchone()[0]
    response=call(w,"admin","POST",PATH+"/rotate",{"key_ref":ARN2})
    assert response.status_code==200,response.text
    assert response.json()["rewrapped"]==1
    with psycopg.connect(w.dsn) as conn:
        after=conn.execute("SELECT ciphertext FROM cc_assurance_records WHERE record_id=%s",(row["record_id"],)).fetchone()[0]
        assert after!=before and after.split(":")[-1]==before.split(":")[-1]
        assert Store(conn,"ws_default").get("observer",object_id)==row
        assert CANARY not in after
        with pytest.raises(psycopg.Error):
            conn.execute("UPDATE cc_assurance_records SET state='active' WHERE record_id=%s",(row["record_id"],))
    assert CANARY not in " ".join(w.seen)


def test_local_workflow_envelopes_survive_cloud_configuration_and_respect_disable(w):
    from context_compiler import workflow_store
    token = workflow_store.seal({"private": CANARY}, "ws_default", "migration-test")
    assert call(w, "admin", "PUT", PATH, {"provider":"aws", "key_ref":ARN}).status_code == 200
    assert workflow_store.open_sealed(token, "ws_default", "migration-test") == {"private": CANARY}
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        assert km.disable(conn, w.ring, "org_default", "test")
        conn.commit()
    with pytest.raises(workflow_store.Refused, match="decryption_unavailable"):
        workflow_store.open_sealed(token, "ws_default", "migration-test")


def test_every_route_is_served_and_in_both_tables(w):
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ACCOUNT, ROUTE_SCOPES
    served = {(m, r.path) for r in w.app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}}
    assert set(key_api.ROUTES) <= served
    assert all(ROUTE_PERMISSIONS[r] == "config" and ROUTE_SCOPES[r] == ACCOUNT for r in key_api.ROUTES)


def test_only_org_admins_reach_the_routes(w):
    for m, p in key_api.ROUTES:
        assert call(w, "viewer", m, p, {} if m != "GET" else None).status_code == 403, (m, p)
    r = call(w, "admin", "GET", PATH)
    assert r.status_code == 200
    body = r.json()
    assert (body["provider"], body["health"], body["envelope"], body["local_key_set"]) == ("local", "local", False, True)


def test_configure_probes_the_key_then_writes_and_audits(w):
    assert call(w, "admin", "PUT", PATH, {"provider": "aws", "key_ref": "has space"}).json()["error"] == "bad_key_ref"
    assert call(w, "admin", "PUT", PATH, {"provider": "oracle", "key_ref": ARN}).json()["error"] == "bad_provider"
    w.kms[ARN].state = "disabled"
    r = call(w, "admin", "PUT", PATH, {"provider": "aws", "key_ref": ARN})
    assert (r.status_code, r.json()["error"]) == (409, "key_disabled")
    assert sql(w, "SELECT count(*) FROM cc_org_keys")[0][0] == 0, "a key that does not answer is not written"
    w.kms[ARN].state = "active"
    r = call(w, "admin", "PUT", PATH, {"provider": "aws", "key_ref": ARN, "region": "eu-west-1"})
    assert r.status_code == 200 and r.json()["provider"] == "aws"
    st = call(w, "admin", "GET", PATH).json()
    assert (st["provider"], st["key_ref"], st["status"], st["health"], st["envelope"]) == ("aws", ARN, "active", "ok", True)
    assert st["service"]["state"] == "active" and st["service"]["key_id"] == ARN
    assert audit(w, "key_configure")[0][1] == "org_default" and ARN in audit(w, "key_configure")[0][2]
    assert audit(w, "key_configure_refused"), "the refusal is audit-logged"


def test_key_operations_have_durable_org_scoped_content_free_audit(w):
    assert call(w, "admin", "PUT", PATH, {"provider": "aws", "key_ref": ARN}).status_code == 200
    token = km.encrypt_for("ws_default", CANARY)
    assert km.decrypt_value(token, workspace="ws_default") == CANARY
    assert km.decrypt_value(token, workspace="ws_default") == CANARY
    rows = sql(w, "SELECT action, org_id, detail FROM cc_audit_log WHERE action IN ('key_wrap', 'key_unwrap')")
    assert any(action == "key_wrap" for action, _, _ in rows)
    assert any(action == "key_unwrap" for action, _, _ in rows)
    assert all(org == "org_default" for _, org, _ in rows)
    assert CANARY not in repr(rows)
    assert w.ring.counts["audit:failed"] == 0


def test_rotation_rewraps_stored_content_without_touching_the_data(w):
    call(w, "admin", "PUT", PATH, {"provider": "aws", "key_ref": ARN})
    ids = seed_content(w, 3)
    before = {r[0]: r[1:] for r in sql(w, "SELECT packet_id::text, original_text, compressed_text FROM cc_content")}
    assert all(v[0].startswith("ccenc2:") for v in before.values())
    first = call(w, "admin", "GET", PATH).json()  # counted in the background (dashboard/count_cache.py)
    assert first["counts_state"] in ("computing", "fresh")
    for _ in range(100):
        st = call(w, "admin", "GET", PATH).json()
        if st["counts_state"] == "fresh":
            break
        time.sleep(0.05)
    assert (st["envelope_rows"], st["counts_state"]) == (3, "fresh") and st["counts_at"]
    w.kms[ARN].version = 2  # the key service rotated: new wraps use version 2
    r = call(w, "admin", "POST", PATH + "/rotate", {})
    assert r.status_code == 200, r.text
    out = r.json()
    assert (out["rewrapped"], out["failed"], out["more"], out["key_version"]) == (3, 0, False, 2)
    after = {r[0]: r[1:] for r in sql(w, "SELECT packet_id::text, original_text, compressed_text FROM cc_content")}
    for pid in ids:
        for b, a in zip(before[pid], after[pid]):
            pb, pa = b.split(":"), a.split(":")
            assert pa[2] == "2" and pb[2] == "1" and pa[3] != pb[3], "new key version, new wrapped data key"
            assert pa[4] == pb[4], "the data ciphertext is byte for byte the same"
    pm.CURRENT_WORKSPACE.set("ws_default")
    assert pm.decrypt(after[ids[0]][0], workspace="ws_default", column=km.COL_ORIGINAL).endswith(CANARY)
    pm.CURRENT_WORKSPACE.set(None)
    assert audit(w, "key_rotate") and "rewrapped=3" in audit(w, "key_rotate")[0][2]


def test_rotation_in_bounded_passes_and_to_a_new_key(w):
    call(w, "admin", "PUT", PATH, {"provider": "aws", "key_ref": ARN})
    seed_content(w, 5)
    first = call(w, "admin", "POST", PATH + "/rotate", {"key_ref": ARN2, "limit": 2}).json()
    assert (first["rewrapped"], first["more"], first["key_ref"]) == (2, True, ARN2)
    second = call(w, "admin", "POST", PATH + "/rotate", {"limit": 2, "after": first["last"]}).json()
    third = call(w, "admin", "POST", PATH + "/rotate", {"limit": 2, "after": second["last"]}).json()
    assert (second["rewrapped"], third["rewrapped"], third["more"]) == (2, 1, False)
    assert {r[0].split(":")[1] for r in sql(w, "SELECT original_text FROM cc_content")} == {
        __import__("base64").b64encode(ARN2.encode()).decode()}, "every value now names the new key"
    w.kms[ARN].state = "destroyed"  # the old key can go: nothing depends on it
    w.ring.invalidate()
    pm.CURRENT_WORKSPACE.set("ws_default")
    assert pm.protect_text(CANARY, "encrypted").startswith("ccenc2:")
    pm.CURRENT_WORKSPACE.set(None)


def test_rotation_refuses_without_an_envelope_key(w):
    r = call(w, "admin", "POST", PATH + "/rotate", {})
    assert (r.status_code, r.json()["error"]) == (409, "no_envelope_key")


def test_owner_rotation_filters_foreign_org_before_scanning_or_returning_cursors(w, monkeypatch):
    import psycopg
    from context_compiler import workflow_store
    monkeypatch.setenv("CC_WORKFLOW_VERSION_KEY", "11"*32)
    sql(w,"INSERT INTO cc_organizations(org_id,name) VALUES ('org_other','Other')")
    sql(w,"INSERT INTO cc_workspaces(workspace_id,org_id,name) VALUES ('ws_other','org_other','Other')")
    foreign_run, foreign_packet = str(uuid.uuid4()), "00000000-0000-4000-8000-000000000001"
    sql(w,"INSERT INTO cc_run_workspaces(run_id,workspace_id) VALUES (%s,'ws_other')",(foreign_run,))
    foreign_token = workflow_store.seal({"private":CANARY},"ws_other",km.COL_ORIGINAL)
    foreign_compressed = workflow_store.seal({"private":CANARY},"ws_other",km.COL_COMPRESSED)
    sql(w,"INSERT INTO cc_content(packet_id,original_text,compressed_text,original_tokens,compressed_tokens,source_type,protection) VALUES (%s,%s,%s,1,1,'test','encrypted')",(foreign_packet,foreign_token,foreign_compressed))
    sql(w,"INSERT INTO cc_telemetry(packet_id,agent_id,input_tokens,output_tokens,compression_ratio,quality_score,latency_ms,run_id) VALUES (%s,'a',1,1,1,1,1,%s)",(foreign_packet,foreign_run))
    with psycopg.connect(w.dsn) as conn:
        workflow_store.Store(conn,"ws_other").append(str(uuid.uuid4()),None,
            {"schema":1,"messages":[{"role":"user","content":CANARY}],"events":[],"configuration":{},"case":None},"author",capture_content=True)
    artifact = sql(w,"SELECT ciphertext FROM cc_workflow_artifacts")[0][0]
    assert call(w,"admin","PUT",PATH,{"provider":"aws","key_ref":ARN}).status_code == 200
    seed_content(w,1)
    response = call(w,"admin","POST",PATH+"/rotate",{})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["scanned"] == result["rewrapped"] == 1 and result["skipped"] == result["failed"] == 0
    assert foreign_packet not in response.text and "ws_other" not in response.text
    assert sql(w,"SELECT original_text FROM cc_content WHERE packet_id=%s",(foreign_packet,))[0][0] == foreign_token
    assert sql(w,"SELECT ciphertext FROM cc_workflow_artifacts")[0][0] == artifact


def test_disable_shreds_enable_restores_both_audited(w):
    call(w, "admin", "PUT", PATH, {"provider": "aws", "key_ref": ARN})
    ids = seed_content(w, 1)
    stored = sql(w, "SELECT original_text FROM cc_content WHERE packet_id::text = %s", (ids[0],))[0][0]
    r = call(w, "admin", "POST", PATH + "/disable")
    assert (r.status_code, r.json()["status"]) == (200, "disabled")
    assert audit(w, "key_disable")
    assert call(w, "admin", "GET", PATH).json()["health"] == "disabled"
    pm.CURRENT_WORKSPACE.set("ws_default")
    assert pm.protect_text(CANARY, "encrypted") == pm.UNAVAILABLE and pm.protect_pair("a", "b", "encrypted") is None
    with pytest.raises(ValueError, match=r"key_disabled: .*unreadable"):
        pm.decrypt(stored, workspace="ws_default", column=km.COL_ORIGINAL)
    assert call(w, "admin", "POST", PATH + "/rotate", {}).json()["error"] == "key_disabled"
    assert call(w, "admin", "POST", PATH + "/enable").json()["status"] == "active"
    assert pm.decrypt(stored, workspace="ws_default", column=km.COL_ORIGINAL).endswith(CANARY)
    pm.CURRENT_WORKSPACE.set(None)
    assert audit(w, "key_enable")


def test_revoking_the_key_in_the_key_service_is_reported(w):
    call(w, "admin", "PUT", PATH, {"provider": "aws", "key_ref": ARN})
    w.kms[ARN].state = "destroyed"
    st = call(w, "admin", "GET", PATH).json()
    assert st["health"] == "revoked" and st["service"]["state"] == "destroyed"


def test_switch_with_no_key_row_is_409_and_local_is_refused_while_envelope_data_remains(w):
    assert call(w, "admin", "POST", PATH + "/disable").status_code == 409
    call(w, "admin", "PUT", PATH, {"provider": "aws", "key_ref": ARN})
    seed_content(w, 1)
    r = call(w, "admin", "PUT", PATH, {"provider": "local"})
    assert (r.status_code, r.json()["error"]) == (409, "envelope_data_remains")
    sql(w, "DELETE FROM cc_content")
    assert call(w, "admin", "PUT", PATH, {"provider": "local"}).status_code == 200
    assert call(w, "admin", "GET", PATH).json()["provider"] == "local"


def test_no_answer_or_audit_row_carries_a_key_or_text(w):
    call(w, "admin", "PUT", PATH, {"provider": "aws", "key_ref": ARN})
    seed_content(w, 1)
    call(w, "admin", "POST", PATH + "/rotate", {})
    call(w, "admin", "GET", PATH)
    audits = repr(sql(w, "SELECT detail FROM cc_audit_log"))
    for blob in (*w.seen, audits):
        assert "CANARY" not in blob and "Falcon" not in blob and LOCAL_KEY not in blob
