"""Assurance boundaries on owned disposable Postgres; all deployment/observer services are fakes."""
import json
import time
import uuid
from types import SimpleNamespace

import pytest
from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import key_management as km, privacy_mode as pm, workflow_store as ws
from context_compiler.assurance import Refused, native, sign
from context_compiler.assurance_service import Service, document
from context_compiler.assurance_store import Store, Conflict
from test_rls_inventory_pg import apply_all_schemas

pytestmark = requires_postgres


@pytest.fixture(scope="module")
def pool():
    import psycopg
    from psycopg_pool import ConnectionPool
    with scratch_dsn("cc_assurance") as dsn:
        with psycopg.connect(dsn,autocommit=True) as conn:
            apply_all_schemas(conn)
            apply_all_schemas(conn)  # migration and ticket lineage are idempotent
            from context_compiler import catalog_store
            catalog_store.apply_r2_migration(conn,[])
        with ConnectionPool(dsn,min_size=1,max_size=4) as pool:
            yield pool


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    monkeypatch.setenv("CC_WORKFLOW_VERSION_KEY","11"*32)
    monkeypatch.setenv("CC_ENCRYPTION_KEY","22"*32)
    monkeypatch.setenv("CC_ASSURANCE_SIGNING_KEY","33"*32)
    monkeypatch.setenv("CC_INSTALL_ID","install_a")
    monkeypatch.setenv("CC_PRIVACY_MODE","standard")
    km.set_ring(None); pm.set_resolver(pm.PrivacyResolver())
    yield
    km.set_ring(None); pm.set_resolver(pm.PrivacyResolver())


def propose_root(s, kind="observer", key=b"q"*32, categories=None):
    config = {"origin":"independent-"+key.hex()[:4],"public_key":native("public_key",secret=key)["public_key"],
              "categories":categories or ["quality"]}
    if kind=="replay_profile":
        config = {"origin":"adapter","image":"sha256:"+"a"*64,"timeout_s":5}
    row = s.propose(kind,config,"root-author")
    return s.registry_action(kind,row["object_id"],row["revision"],"approve","root-reviewer")


def test_revisions_expiry_do_not_resurrect_or_reset_and_ciphertext_hides_canary(pool):
    with pool.connection() as conn, conn.transaction():
        store = Store(conn,"ws_default")
        object_id = str(uuid.uuid4())
        original = store.append("observer",object_id,{"private":"ASSURANCE-PRIVATE-CANARY"},"a",state="active")
        # A past expiry is configured on insertion, with the SQL clock controlled for
        # this test only. Metadata is immutable afterwards.
        conn.execute("ALTER TABLE cc_assurance_records DISABLE TRIGGER cc_assurance_records_rewrap")
        latest = store.append("observer",object_id,{"withdrawn":True},"b",state="revoked",expected_revision=original["revision"],retention_days=1)
        conn.execute("UPDATE cc_assurance_records SET expires_at=NOW()-INTERVAL '1 second' WHERE record_id=%s",(latest["record_id"],))
        conn.execute("ALTER TABLE cc_assurance_records ENABLE TRIGGER cc_assurance_records_rewrap")
        assert object_id not in [r["object_id"] for r in store.listing("observer")]
        with pytest.raises(KeyError): store.get("observer",object_id)
        ws.purge_expired(conn)
        with pytest.raises(KeyError): store.get("observer",object_id)
        with pytest.raises(Conflict): store.append("observer",object_id,{},"a",state="pending")
        next_row = store.append("observer",object_id,{},"a",state="pending",expected_revision=latest["revision"])
        assert next_row["epoch"]==3
        raw = conn.execute("SELECT to_jsonb(t)::text FROM cc_assurance_records t WHERE object_id=%s",(object_id,)).fetchall()
        assert "ASSURANCE-PRIVATE-CANARY" not in repr(raw)
        assert store.get("observer",object_id)["epoch"]==3


def test_registry_requires_distinct_principal_and_revocation_invalidates(pool):
    with pool.connection() as conn, conn.transaction():
        s = Service(conn,"ws_default")
        row = s.propose("replay_profile",{"origin":"adapter","image":"sha256:"+"a"*64,"timeout_s":5},"author")
        with pytest.raises(Refused): s.registry_action("replay_profile",row["object_id"],row["revision"],"approve","author")
        row = s.registry_action("replay_profile",row["object_id"],row["revision"],"approve","reviewer")
        assert s.active("replay_profile",row["object_id"])[1]["timeout_s"]==5
        row = s.registry_action("replay_profile",row["object_id"],row["revision"],"revoke","author")
        with pytest.raises(Refused): s.active("replay_profile",row["object_id"])


def test_nonce_replay_is_durable_and_workspace_scoped(pool):
    nonce = str(uuid.uuid4())
    with pool.connection() as conn, conn.transaction():
        Store(conn,"ws_default").consume("issuer","peer_call",nonce,int(time.time())+60)
    with pool.connection() as conn, conn.transaction():
        with pytest.raises(Refused,match="replay_detected"):
            Store(conn,"ws_default").consume("issuer","peer_call",nonce,int(time.time())+60)


def captured(s, system):
    workflow = str(uuid.uuid4())
    row = s.workflows.capture(workflow,"anthropic",{"model":"fake","system":system,"tools":[],"messages":[]},
        "metadata",request_id=str(uuid.uuid4()))
    s.workflows.approve(workflow,row["version_id"],"independent-reviewer")
    return {"workflow_id":workflow,"version_id":row["version_id"]}


def rollout(s):
    keys = {}
    for i, category in enumerate(("quality","security","cost","reliability","deployment")):
        key = bytes([i+40])*32
        row = propose_root(s,key=key,categories=[category])
        keys[category]=(row["object_id"],key)
    row = s.plan_rollout(captured(s,"candidate"),captured(s,"baseline"),
        {"minimum_samples":20,"window_seconds":900,"minimum_quality_ppm":900000,"minimum_success_ppm":950000,
         "max_cost_ratio_ppm":1100000,"max_latency_ratio_ppm":1200000,"certificate_ttl_s":300},
        [keys[c][0] for c in ("quality","security","cost","reliability")],keys["deployment"][0],"rollout-admin")
    return row,keys


def deploy(s,row,keys):
    observer,key = keys["deployment"]
    data = row["data"]
    revision=data["baseline"]["digest"] if row["state"]=="rollback_required" else data["candidate"]["digest"]
    body = document({"schema":1,"rollout_id":row["object_id"],"window_id":data["window_id"],"revision":revision,
        "deployment_id":str(uuid.uuid4()),"percent":0 if row["state"]=="rollback_required" else data["percent"],"environment":"production","observed_at":s.store.now(),
        "producer_origin":"fake-owned-deployment","producer_public_key":native("public_key",secret=b"z"*32)["public_key"]})
    token = sign("deployment_observation","ws_default",row["object_id"],revision,"install_a",body,key,
        issuer=observer,now=s.store.now())
    s.deployment(row["object_id"],observer,token,body,"observer-transport")
    return s.store.get("rollout",row["object_id"])


def test_observations_cannot_invent_executions_and_drift_requires_rollback(pool,monkeypatch):
    clock = [int(time.time())]
    monkeypatch.setattr(Store,"now",lambda _:clock[0])
    with pool.connection() as conn, conn.transaction():
        s = Service(conn,"ws_default")
        row,keys = rollout(s)
        row = s.rollout_action(row["object_id"],row["revision"],"start","admin")
        row = deploy(s,row,keys)
        run = str(uuid.uuid4()); observer,key = keys["quality"]
        observation = {"schema":1,"run_id":run,"rollout_id":row["object_id"],"window_id":row["data"]["window_id"],
            "revision":row["data"]["candidate"]["digest"],"arm":"candidate","category":"quality","measured_at":clock[0],"value":1,"latency_ms":1}
        body = document(observation)
        token = sign("production_outcome","ws_default",run,observation["revision"],"install_a",body,key,issuer=observer,now=clock[0])
        with pytest.raises(KeyError): s.observation(row["object_id"],observer,token,body,"transport")
        root = s.store.get("observer",observer)
        s.registry_action("observer",observer,root["revision"],"revoke","admin")
        refused = s.rollout_action(row["object_id"],row["revision"],"advance","admin")
        assert refused["state"]=="rollback_required"
        with pytest.raises((Refused,KeyError)): s.certificate(row["object_id"],row["data"]["candidate"]["workflow_id"],row["data"]["candidate"]["version_id"])
        deploy(s,refused,keys)
        rolled_back=s.rollout_action(refused["object_id"],refused["revision"],"rollback_confirm","admin")
        assert rolled_back["state"]=="rolled_back"


def test_host_crash_stays_in_assignment_inventory(pool):
    from context_compiler.production_execution import execute
    with pool.connection() as conn, conn.transaction():
        s = Service(conn,"ws_default"); row,keys = rollout(s)
        row = s.rollout_action(row["object_id"],row["revision"],"start","admin")
        deploy(s,row,keys)
    def crash(reference,run):
        raise RuntimeError("fake owned deployment failed")
    with pytest.raises(RuntimeError): execute(pool,"ws_default",row["object_id"],crash)
    with pool.connection() as conn, conn.transaction():
        s = Service(conn,"ws_default")
        rows = [r for r in s._all("execution",20000) if r["data"]["rollout_id"]==row["object_id"]]
        assert len(rows)==1 and rows[0]["state"]=="failed" and not rows[0]["data"]["complete"]


def test_staged_owned_deployment_certifies_then_expires_and_keeps_approval_gate(pool,monkeypatch):
    from context_compiler import production_execution as host
    clock=[int(time.time())]
    monkeypatch.setattr(Store,"now",lambda _:clock[0])
    with pool.connection() as conn, conn.transaction():
        s=Service(conn,"ws_default");row,keys=rollout(s)
        candidate=row["data"]["candidate"]
        with pytest.raises(ws.Refused,match="certificate_required"):
            s.workflows.promote(candidate["workflow_id"],candidate["version_id"],"production","admin")
        row=s.rollout_action(row["object_id"],row["revision"],"start","admin")
    for stage in range(5):
        with pool.connection() as conn, conn.transaction():
            s=Service(conn,"ws_default");row=deploy(s,row,keys)
            deployment=s.store.get("deployment",row["object_id"])["data"]
        for arm in (["candidate"] if stage==4 else ["baseline","candidate"]):
            for _ in range(20):
                # Deterministic test sampling only. Real hosts generate their run
                # UUID inside execute(); receipt clients cannot choose it.
                while True:
                    run_id=str(uuid.uuid4())
                    assignment=native("production_assignment",secret=ws.version_key(),workspace="ws_default",run_id=run_id,
                        rollout_id=row["object_id"],rollout=row["data"],deployment=deployment,now=clock[0])
                    if assignment["arm"]==arm: break
                monkeypatch.setattr(host,"uuid",SimpleNamespace(uuid4=lambda:run_id))
                result,actual_run=host.execute(pool,"ws_default",row["object_id"],lambda reference,r:("fake observed result",reference["fingerprint"]))
                assert actual_run==run_id
                with pool.connection() as conn, conn.transaction():
                    s=Service(conn,"ws_default")
                    for category in ("quality","security","cost","reliability"):
                        observer,key=keys[category]
                        body=document({"schema":1,"run_id":run_id,"rollout_id":row["object_id"],"window_id":row["data"]["window_id"],
                            "revision":assignment["reference"]["digest"],"arm":arm,"category":category,"measured_at":clock[0],
                            "value":100 if category=="cost" else 1,"latency_ms":10})
                        token=sign("production_outcome","ws_default",run_id,assignment["reference"]["digest"],"install_a",body,key,
                            issuer=observer,now=clock[0])
                        assert s.observation(row["object_id"],observer,token,body,"fake-observer-transport")["verified"]
        clock[0]+=900
        with pool.connection() as conn, conn.transaction():
            s=Service(conn,"ws_default")
            row=s.rollout_action(row["object_id"],row["revision"],"advance","admin")
            assert row["state"]==("certified" if stage==4 else "canary")
    with pool.connection() as conn, conn.transaction():
        s=Service(conn,"ws_default")
        assert s.certificate(row["object_id"],candidate["workflow_id"],candidate["version_id"])["certified"]
        assert s.workflows.promote(candidate["workflow_id"],candidate["version_id"],"production","admin",rollout_id=row["object_id"])["promoted"]
        audit=conn.execute("SELECT detail FROM cc_audit_log WHERE action='workflow.promote' AND resource_id=%s ORDER BY id DESC LIMIT 1",
                           (candidate["version_id"],)).fetchone()[0]
        audit=json.loads(audit) if isinstance(audit,str) else audit
        assert audit["target"]=="production" and audit["certificate_id"]==row["object_id"] and audit["approved_by"] in ("principal","rule")
        clock[0]+=301
        with pytest.raises(Refused,match="expired"):
            s.certificate(row["object_id"],candidate["workflow_id"],candidate["version_id"])
        clock[0]-=301
        s.workflows.set_approval_policy("rule","admin")
        with pytest.raises(Refused,match="policy_changed"):
            s.certificate(row["object_id"],candidate["workflow_id"],candidate["version_id"])
        s.workflows.set_approval_policy("manual","admin")


def test_api_auth_audit_scope_and_provenance_fields(pool,monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from context_compiler import assurance_api
    from context_compiler.dashboard import access,scope
    app = FastAPI(); audits=[]
    @app.middleware("http")
    async def context(request,call_next):
        a=access._principal.set({"sub":request.headers.get("x-user","author"),"role":request.headers.get("x-role","admin")})
        w=scope._scope.set({"workspace":request.headers.get("x-workspace","ws_default")})
        try: return await call_next(request)
        finally: access._principal.reset(a);scope._scope.reset(w)
    async def audit(*args): audits.append(args[:3])
    assurance_api.register_routes(app,lambda:SimpleNamespace(_pool=pool),audit)
    with TestClient(app) as client:
        path="/api/assurance/registry/replay_profile"
        config={"origin":"adapter","image":"sha256:"+"a"*64,"timeout_s":5}
        assert client.post(path,json={"config":config},headers={"x-role":"viewer"}).status_code==403
        row=client.post(path,json={"config":config}).json()
        object_id=row["object_id"]
        assert client.get("/api/assurance/replay_profile/"+object_id,headers={"x-workspace":"ws_foreign"}).status_code==404
        assert client.post(path+"/"+object_id+"/approve",json={"revision":row["revision"]}).status_code==422
        assert client.post(path+"/"+object_id+"/approve",json={"revision":row["revision"]},headers={"x-user":"reviewer"}).status_code==200
        assert client.post("/api/assurance/receipts/outcome/"+object_id,json={"observed":True}).status_code==422
        assert client.get("/api/assurance/execution").headers["cache-control"]=="no-store"
        assert "sha256" not in json.dumps(audits)
