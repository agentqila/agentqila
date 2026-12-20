"""Authenticated workflow history. Content opt-in, workspace isolation and audit before disclosure."""
import os
import uuid

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.requests import Request

from context_compiler import privacy_mode, workflow_store as storage
from context_compiler.assurance import Refused as AssuranceRefused
from context_compiler.dashboard import access, scope
from context_compiler.eval_api import _body


REFUSED_403 = ("distinct_authenticated_reviewer_required", "workflow_revision_review_required", "workflow_content_refused_sealed",
               "workflow_approval_required", "workflow_approval_digest_mismatch", "workflow_approval_invalid",
               "production_certificate_required", "production_certificate_invalid_or_expired", "production_evidence_invalidated",
               "production_artifact_changed", "production_policy_changed", "assurance_registry_not_active")


def register_routes(app, get_db, audit):
    from context_compiler import workflow_maintenance
    workflow_maintenance.register(app, get_db)
    async def handle(request, operation, *, body=None, content=False, write=False):
        principal = access.current_principal() or {}
        actor = str(principal.get("sub") or principal.get("username") or "")
        if not actor or not access.can("read") or (write and not access.can("write")) or (content and not access.can("content")):
            return JSONResponse({"error": "workflow_permission_required"}, 403)
        current = scope.current_scope() or {}
        workspace = current.get("workspace")
        if not workspace:
            if os.environ.get("CC_INSTALL_MODE", "").strip().lower() == "shared":
                return JSONResponse({"error": "workflow_workspace_required"}, 422)
            workspace = "ws_default"
        if content and privacy_mode.current_mode(workspace) == "sealed":
            return JSONResponse({"error": "workflow_content_refused_sealed"}, 403)
        db = get_db()
        if db is None or not hasattr(db, "_pool") or (write and getattr(db, "read_only", False)):
            return JSONResponse({"error": "workflow_storage_unavailable"}, 503)
        try:
            params = {k: str(uuid.UUID(v)) for k, v in request.path_params.items()}
            if body is not None and type(body) is not dict:
                raise ValueError("invalid_body")
            # An attempt record, not a claim that a mutation already succeeded.
            if content or write:
                await audit(actor, "workflow_access_attempt", params.get("workflow_id", "workflow"), request, "authorized workflow operation")
            def go():
                with db._pool.connection() as conn:
                    with conn.transaction():
                        store = storage.Store(conn, workspace)
                        if write:
                            store.expire()
                        return operation(store, params, actor, workspace)
            return JSONResponse(await run_in_threadpool(go), headers={"Cache-Control": "no-store"})
        except storage.Conflict:
            return JSONResponse({"error": "workflow_revision_conflict_reload"}, 409)
        except KeyError:
            return JSONResponse({"error": "workflow_not_found_or_content_expired"}, 404)
        except (storage.Refused,AssuranceRefused) as error:
            code = str(error)
            status = 403 if code in REFUSED_403 else 422 if code in ("invalid_approval_policy", "invalid_promotion_target") else 503
            return JSONResponse({"error": code}, status)
        except ValueError:
            return JSONResponse({"error": "invalid_workflow_request_or_crypto_unavailable"}, 422)
        except Exception as error:
            # a concurrent approve/promote lost the race on a primary key: the caller reloads, as for any conflict
            if getattr(error, "sqlstate", None) == "23505":
                return JSONResponse({"error": "workflow_revision_conflict_reload"}, 409)
            return JSONResponse({"error": "workflow_operation_unavailable"}, 503)

    @app.get("/api/workbench/workflows")
    async def workflows(request: Request):
        return await handle(request, lambda s, p, a, w: {"workspace": w, "workflows": s.list()})

    @app.get("/api/workbench/workflows/{workflow_id}/versions")
    async def versions(request: Request):
        return await handle(request, lambda s, p, a, w: {"versions": s.versions(p["workflow_id"])})

    @app.post("/api/workbench/workflows/{workflow_id}/versions")
    async def append(request: Request):
        body, error = await _body(request)
        if error is not None:
            return error
        if set(body) - {"snapshot", "parent_version", "capture_content", "retention_days"} or type(body.get("capture_content", False)) is not bool:
            return JSONResponse({"error": "invalid_workflow_fields"}, 422)
        days = body.get("retention_days", 30)
        if type(days) is not int or not 1 <= days <= 365:
            return JSONResponse({"error": "invalid_workflow_retention"}, 422)
        try:
            parent = str(uuid.UUID(body["parent_version"])) if body.get("parent_version") else None
        except (ValueError, TypeError, AttributeError):
            return JSONResponse({"error": "invalid_workflow_parent"}, 422)
        return await handle(request, lambda s, p, a, w: s.append(p["workflow_id"], parent, body["snapshot"], a,
            capture_content=body.get("capture_content", False), retention_days=days), body=body,
            content=body.get("capture_content", False), write=True)

    @app.get("/api/workbench/workflows/{workflow_id}/versions/{version_id}")
    async def version(request: Request):
        content = request.query_params.get("content") == "1"
        return await handle(request, lambda s, p, a, w: s.get(p["workflow_id"], p["version_id"], content=content), content=content)

    @app.post("/api/workbench/workflows/{workflow_id}/versions/{version_id}/review")
    async def review(request: Request):
        return await handle(request, lambda s, p, a, w: s.review(p["workflow_id"], p["version_id"], a), content=True, write=True)

    @app.get("/api/workbench/workflows/{workflow_id}/versions/{version_id}/compare")
    async def compare(request: Request):
        return await handle(request, lambda s, p, a, w: s.compare(p["workflow_id"], p["version_id"], str(uuid.UUID(request.query_params.get("other", "")))), content=True)

    # Auto workflow capture (slice 3): content-free views. Ids, counts, digests and fixed codes only.
    @app.get("/api/workbench/workflows/{workflow_id}/versions/{version_id}/definition-diff")
    async def definition_diff(request: Request):
        return await handle(request, lambda s, p, a, w: s.definition_diff(p["workflow_id"], p["version_id"], str(uuid.UUID(request.query_params.get("other", "")))))

    @app.get("/api/workbench/runs/{run_id}/workflow-version")
    async def run_version(request: Request):
        return await handle(request, lambda s, p, a, w: {"versions": s.run_versions(p["run_id"])})

    @app.get("/api/workbench/workflow-capture/notices")
    async def capture_notices(request: Request):
        return await handle(request, lambda s, p, a, w: {"notices": s.capture_notices()})

    @app.delete("/api/workbench/workflows/{workflow_id}/versions/{version_id}/content")
    async def delete(request: Request):
        if not access.can("config"):
            return JSONResponse({"error": "workflow_config_permission_required"}, 403)
        return await handle(request, lambda s, p, a, w: s.delete_content(p["workflow_id"], p["version_id"]), write=True)

    @app.get("/api/workbench/workflows/{workflow_id}/versions/{version_id}/experiments")
    async def experiments(request: Request):
        return await handle(request, lambda s, p, a, w: {"experiments": s.experiments(p["workflow_id"], p["version_id"])})

    @app.post("/api/workbench/workflows/{workflow_id}/versions/{version_id}/experiments")
    async def attach(request: Request):
        body, error = await _body(request)
        if error is not None:
            return error
        if set(body) != {"digest", "report"} or not isinstance(body["report"], dict):
            return JSONResponse({"error": "invalid_workflow_experiment"}, 422)
        return await handle(request, lambda s, p, a, w: s.experiment(p["workflow_id"], p["version_id"], body["digest"], body["report"], a), body=body, content=True, write=True)

    @app.get("/api/workbench/workflows/{workflow_id}/versions/{version_id}/experiments/{experiment_id}")
    async def experiment(request: Request):
        return await handle(request, lambda s, p, a, w: s.get_experiment(p["workflow_id"], p["version_id"], p["experiment_id"]), content=True)

    # Auto workflow capture (slice 4): approval only at promotion. Ids, digests and fixed codes only.
    @app.get("/api/workbench/workflows/{workflow_id}/versions/{version_id}/approval")
    async def approval_state(request: Request):
        return await handle(request, lambda s, p, a, w: s.approval_state(p["workflow_id"], p["version_id"]))

    @app.post("/api/workbench/workflows/{workflow_id}/versions/{version_id}/approve")
    async def approve(request: Request):
        return await handle(request, lambda s, p, a, w: s.approve(p["workflow_id"], p["version_id"], a), write=True)

    @app.post("/api/workbench/workflows/{workflow_id}/versions/{version_id}/promote")
    async def promote(request: Request):
        body, error = await _body(request)
        if error is not None:
            return error
        if set(body) not in ({"target"},{"target","rollout_id"}) or body["target"] not in storage.PROMOTION_TARGETS:
            return JSONResponse({"error": "invalid_promotion_target"}, 422)
        if (body["target"]=="production") != ("rollout_id" in body):
            return JSONResponse({"error":"production_rollout_reference_required"},422)
        return await handle(request, lambda s, p, a, w: s.promote(p["workflow_id"], p["version_id"], body["target"], a,
            rollout_id=str(uuid.UUID(body["rollout_id"])) if body.get("rollout_id") else None), body=body, write=True)

    @app.get("/api/workbench/workflow-approval-policy")
    async def approval_policy(request: Request):
        # The choices come with the value (the store's closed list), so the dashboard copies no list.
        return await handle(request, lambda s, p, a, w: {**s.approval_policy(), "options": list(storage.APPROVAL_POLICIES)})

    @app.put("/api/workbench/workflow-approval-policy")
    async def set_approval_policy(request: Request):
        if not access.can("config"):
            return JSONResponse({"error": "workflow_config_permission_required"}, 403)
        body, error = await _body(request)
        if error is not None:
            return error
        if set(body) != {"policy"} or body["policy"] not in storage.APPROVAL_POLICIES:
            return JSONResponse({"error": "invalid_approval_policy"}, 422)
        return await handle(request, lambda s, p, a, w: {**s.set_approval_policy(body["policy"], a), "options": list(storage.APPROVAL_POLICIES)}, body=body, write=True)

    @app.post("/api/workbench/workflows/{workflow_id}/versions/{version_id}/experiments/{experiment_id}/replay")
    async def replay(request: Request):
        body, error = await _body(request)
        if error is not None:
            return error
        if set(body) != {"arm", "trial"}:
            return JSONResponse({"error": "invalid_replay_fields"}, 422)
        return await handle(request, lambda s, p, a, w: s.replay_experiment(p["workflow_id"], p["version_id"], p["experiment_id"], body["arm"], body["trial"], a), body=body, content=True, write=True)

    @app.post("/api/workbench/workflows/{workflow_id}/versions/{version_id}/release-evidence")
    async def release_evidence(request: Request):
        body, error = await _body(request)
        if error is not None:
            return error
        if set(body) != {"sources", "criteria"}:
            return JSONResponse({"error": "invalid_release_fields"}, 422)
        return await handle(request, lambda s, p, a, w: s.release_evidence(p["workflow_id"], p["version_id"], body["sources"], body["criteria"], a), body=body, content=True, write=True)
