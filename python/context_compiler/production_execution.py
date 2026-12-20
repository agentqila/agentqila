"""Production-host integration. Invoke on the trusted host, never from a receipt API.

The host executes the selected immutable reference and reports the definition it
actually ran. The assignment is committed before invoking the executor; crashes
and failed executions stay in the denominator rather than disappearing.
"""
import uuid

from context_compiler import workflow_store
from context_compiler.assurance import Refused, native
from context_compiler.assurance_service import Service


def execute(pool, workspace, rollout_id, executor):
    """executor(reference, run_id) -> (result, native definition fingerprint).

    This function is a trusted deployment integration, not an adapter for
    untrusted agent code. Observers authenticate their measurements separately.
    """
    run_id = str(uuid.uuid4())
    with pool.connection() as conn, conn.transaction():
        service = Service(conn,workspace)
        rollout = service.store.get("rollout",rollout_id,lock=True)
        service._current(rollout)
        deployment = service.store.get("deployment",rollout_id)["data"]
        assignment = native("production_assignment",secret=workflow_store.version_key(),workspace=workspace,
            run_id=run_id,rollout_id=rollout_id,rollout=rollout["data"],deployment=deployment,now=service.store.now())
        data = {"run_id":run_id,"rollout_id":rollout_id,"window_id":assignment["window_id"],
            "revision":assignment["reference"]["digest"],"arm":assignment["arm"],"workspace":workspace,
            "deployment_id":assignment["deployment_id"],"producer_origin":deployment["producer_origin"],
            "producer_public_key":deployment["producer_public_key"],"environment":"production","observed":True,
            "complete":False,"started_at":service.store.now()}
        record = service.store.append("execution",run_id,data,"production-host",state="running",retention_days=30)
    try:
        result, fingerprint = executor(assignment["reference"],run_id)
        if fingerprint != assignment["reference"]["fingerprint"]:
            raise Refused("production_execution_revision_mismatch")
    except BaseException:
        with pool.connection() as conn, conn.transaction():
            service = Service(conn,workspace)
            service.store.append("execution",run_id,{**data,"failed":True,"completed_at":service.store.now()},
                "production-host",state="failed",expected_revision=record["revision"],retention_days=30)
        raise
    with pool.connection() as conn, conn.transaction():
        service = Service(conn,workspace)
        service.store.append("execution",run_id,{**data,"complete":True,"completed_at":service.store.now()},
            "production-host",state="complete",expected_revision=record["revision"],retention_days=30)
    return result, run_id
