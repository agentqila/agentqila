"""Authenticated, workspace-scoped assurance control plane. No execution provenance ingestion."""
import os
import uuid

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import privacy_mode, workflow_store
from context_compiler.assurance import Refused
from context_compiler.assurance_store import Conflict, KINDS
from context_compiler.assurance_service import Service
from context_compiler.dashboard import access, scope
from context_compiler.eval_api import _body


def register_routes(app, get_db, audit):
    async def handle(request, operation, *, permission="read", content=False, write=False):
        principal = access.current_principal() or {}
        actor = str(principal.get("sub") or principal.get("username") or "")
        if not actor or not access.can(permission) or (write and not access.can("write")) or (content and not access.can("content")):
            return JSONResponse({"error":"assurance_permission_required"},403)
        workspace = (scope.current_scope() or {}).get("workspace")
        if not workspace:
            if os.environ.get("CC_INSTALL_MODE","")=="shared":
                return JSONResponse({"error":"assurance_workspace_required"},422)
            workspace = "ws_default"
        if privacy_mode.current_mode(workspace)=="sealed":
            return JSONResponse({"error":"assurance_refused_sealed"},403)
        db = get_db()
        if db is None or not hasattr(db,"_pool") or (write and getattr(db,"read_only",False)):
            return JSONResponse({"error":"assurance_storage_unavailable"},503)
        try:
            if write or content:
                await audit(actor,"assurance_access_attempt","assurance",request,"authorized assurance operation")
            def go():
                with db._pool.connection() as conn, conn.transaction():
                    conn.execute("SET LOCAL statement_timeout='15s'")
                    conn.execute("SET LOCAL lock_timeout='3s'")
                    return operation(Service(conn,workspace),actor)
            return JSONResponse(await run_in_threadpool(go),headers={"Cache-Control":"no-store"})
        except (Conflict,workflow_store.Conflict):
            return JSONResponse({"error":"assurance_revision_conflict"},409)
        except KeyError:
            return JSONResponse({"error":"assurance_object_unavailable"},404)
        except (Refused,workflow_store.Refused) as error:
            return JSONResponse({"error":str(error)},422)
        except (ValueError,TypeError):
            return JSONResponse({"error":"invalid_assurance_request"},422)
        except Exception:
            return JSONResponse({"error":"assurance_operation_unavailable"},503)

    async def fields(request, expected):
        body, error = await _body(request,limit=4*1024*1024)
        if error is not None:
            return None,error
        if type(body) is not dict or set(body)!=set(expected):
            return None,JSONResponse({"error":"invalid_assurance_fields"},422)
        return body,None

    @app.get("/api/assurance/{kind}")
    async def listing(request:Request,kind:str):
        if kind not in KINDS:
            return JSONResponse({"error":"invalid_assurance_kind"},422)
        return await handle(request,lambda s,a:{"records":s.store.listing(kind)})

    @app.get("/api/assurance/{kind}/{object_id}")
    async def record(request:Request,kind:str,object_id:str):
        if kind not in KINDS:
            return JSONResponse({"error":"invalid_assurance_kind"},422)
        return await handle(request,lambda s,a:s.store.get(kind,str(uuid.UUID(object_id))),
            permission="config" if kind in ("peer","observer","replay_profile") else "content",content=True)

    @app.post("/api/assurance/registry/{kind}")
    async def propose(request:Request,kind:str):
        body,error = await fields(request,("config",))
        if error is not None: return error
        return await handle(request,lambda s,a:s.propose(kind,body["config"],a),permission="config",write=True)

    @app.post("/api/assurance/registry/{kind}/{object_id}/{action}")
    async def registry_action(request:Request,kind:str,object_id:str,action:str):
        body,error = await fields(request,("revision",))
        if error is not None: return error
        return await handle(request,lambda s,a:s.registry_action(kind,str(uuid.UUID(object_id)),body["revision"],action,a),permission="config",write=True)

    @app.post("/api/assurance/replay/{workflow_id}/{version_id}")
    async def replay(request:Request,workflow_id:str,version_id:str):
        body,error = await fields(request,("profile_id",))
        if error is not None: return error
        return await handle(request,lambda s,a:s.replay(str(uuid.UUID(workflow_id)),str(uuid.UUID(version_id)),str(uuid.UUID(body["profile_id"])),a),content=True,write=True)

    @app.post("/api/assurance/rollouts")
    async def plan(request:Request):
        body,error = await fields(request,("candidate","baseline","policy","observers","deployment_observer"))
        if error is not None: return error
        return await handle(request,lambda s,a:s.plan_rollout(**body,actor=a),permission="config",write=True)

    @app.post("/api/assurance/peers")
    async def peer(request:Request):
        body,error = await fields(request,("config",))
        if error is not None: return error
        return await handle(request,lambda s,a:s.propose_peer(body["config"],a),permission="config",write=True)

    @app.post("/api/assurance/peers/{object_id}/proof")
    async def proof(request:Request,object_id:str):
        return await handle(request,lambda s,a:s.peer_proof(str(uuid.UUID(object_id))),permission="config",write=True)

    @app.post("/api/assurance/peers/{object_id}/{action}")
    async def peer_action(request:Request,object_id:str,action:str):
        body,error = await fields(request,("revision","proof") if action=="confirm" else ("revision",))
        if error is not None: return error
        return await handle(request,lambda s,a:s.peer_action(str(uuid.UUID(object_id)),body["revision"],action,a,body.get("proof")),permission="config",write=True)

    @app.post("/api/assurance/rollouts/{object_id}/{action}")
    async def rollout_action(request:Request,object_id:str,action:str):
        body,error = await fields(request,("revision",))
        if error is not None: return error
        return await handle(request,lambda s,a:s.rollout_action(str(uuid.UUID(object_id)),body["revision"],action,a),permission="config",write=True)

    @app.post("/api/assurance/receipts/{kind}/{object_id}")
    async def receipt(request:Request,kind:str,object_id:str):
        body,error = await fields(request,("observer_id","token","body"))
        if error is not None: return error
        if kind not in ("deployment","outcome") or not isinstance(body["body"],str):
            return JSONResponse({"error":"invalid_assurance_receipt"},422)
        return await handle(request,lambda s,a:(s.deployment if kind=="deployment" else s.observation)(
            str(uuid.UUID(object_id)),str(uuid.UUID(body["observer_id"])),body["token"],body["body"],a),write=True)
