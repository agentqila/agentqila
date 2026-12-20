"""Extensions: the admin routes (tracks E10/E13). Admin only (`config`), scope class org. Rust decides, this moves rows.

- `GET  /api/extensions/schema`: the closed vocabularies (kinds, permissions, pack sections, endpoints) the Admin form renders.
- `GET  /api/extensions`: installs with their permission review, integrity label, enabled scopes, requests, and the two flags.
- `POST /api/extensions/validate` `{manifest}`: validate, classify and verify without storing anything.
- `POST /api/extensions/install` `{manifest, files?}`: validate, verify, decide, then store (an existing id is an UPDATE: only the
  permission difference is re-reviewed; widening switches it off until reviewed and, if risky, approved again).
- `POST /api/extensions/{id}/review|enable|disable|remove|kill|unkill`, `POST /api/extensions/requests/{state_id}/approve|reject`.
- `GET  /api/extensions/provides`: what enabled packs provide (connector presets, dashboards, widgets).

Every change writes its audit row FIRST (`extension.install|update|review|enable|request|approve|reject|disable|remove|kill|unkill`)
and is NOT applied when the row cannot be written. Errors are fixed messages; a secret value never appears (manifests hold
references only). Enabling a risky extension on a shared install waits for a second administrator (the feature-switch rule)."""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import ext_core as xc
from context_compiler import ext_store as xs
from context_compiler.catalog_api import _bad, _json_body

logger = logging.getLogger("context_compiler.ext_api")

EXT_ID = re.compile(r"^[a-z0-9-]{2,40}[.][a-z0-9-]{2,40}$")
STATE_ID = re.compile(r"^es_[0-9a-f]{24}$")
ID = re.compile(r"^[A-Za-z0-9_.@:-]{1,80}$")
SOLO_ENV = "CC_FEATURES_SOLO_APPROVAL"
TRUST_ENV = "CC_EXT_TRUSTED_KEYS"
UNSIGNED_ENV = "CC_EXT_ALLOW_UNSIGNED"
BODY = {"manifest", "files", "scope", "org_id", "department_id", "workspace_id", "confirm", "note"}
ROUTES = (("GET", "/api/extensions/schema"), ("GET", "/api/extensions"), ("GET", "/api/extensions/provides"),
          ("POST", "/api/extensions/validate"), ("POST", "/api/extensions/install"),
          ("POST", "/api/extensions/{extension_id}/review"), ("POST", "/api/extensions/{extension_id}/enable"),
          ("POST", "/api/extensions/{extension_id}/disable"), ("POST", "/api/extensions/{extension_id}/remove"),
          ("POST", "/api/extensions/{extension_id}/kill"), ("POST", "/api/extensions/{extension_id}/unkill"),
          ("POST", "/api/extensions/requests/{state_id}/approve"), ("POST", "/api/extensions/requests/{state_id}/reject"))


def trusted_keys(env: Optional[dict] = None) -> dict:
    """`key_id=public_key_hex,...` from the environment: the publisher keys this install trusts."""
    out = {}
    for part in str((env if env is not None else os.environ).get(TRUST_ENV, "")).split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() and v.strip():
                out[k.strip()] = v.strip()
    return out


SEED_TRUST = "CC_EXT_TRUST_BUNDLED_SEED"


def seed_trusted(manifest: Any, env: Optional[dict] = None) -> bool:
    """Rust (`community_seed_member`) decides: the manifest is one of the bundled seed's items, unchanged, AND the instance setting
    'trust bundled community seed' is on. Default off."""
    from context_compiler import instance_settings as iset
    e = env if env is not None else os.environ
    try:
        return bool(xc.op("community_seed_member", {"manifest": manifest, "setting": str(iset.effective(SEED_TRUST, e))})["trusted"])
    except Exception:  # noqa: BLE001 - an unreadable setting is "not trusted"
        return False


def _truthy(name: str, env: Optional[dict] = None) -> bool:
    return str((env if env is not None else os.environ).get(name, "")).strip().lower() in ("1", "true", "yes", "on")


def review(manifest: dict, files: Optional[dict] = None, env: Optional[dict] = None) -> dict:
    """validate + classify + verify, no storage: what the review dialog shows."""
    v = xc.op("validate", {"manifest": manifest})
    out = {"ok": v["ok"], "problems": v["problems"]}
    if v["ok"]:
        ver = xc.op("verify", {"manifest": manifest, "files": files, "trusted": trusted_keys(env)})
        out.update({"summary": v["summary"], "classify": xc.op("classify", {"permissions": v["summary"]["permissions"]}), "integrity": ver,
                    "applies": xc.op("pack_applies", {"manifest": manifest}) if v["summary"]["kind"] == "pack" else None})
        out["ok"] = bool(ver["ok"])
    return out


def register_routes(app: Any, get_db: Callable[[], Any], audit_strict: Callable, admins: Callable[[], int]) -> None:
    from fastapi.responses import JSONResponse

    def shared() -> bool:
        return getattr(app.state, "install_mode", "local") == "shared"

    def db_or_refusal(write: bool):
        db = get_db()
        if db is None or not hasattr(db, "extension_connection"):
            return None, _bad(503, "extensions need the database")
        if write and getattr(db, "read_only", False):
            return None, _bad(503, "no writable database: extensions cannot be changed")
        return db, None

    def actor_of(request: Request) -> str:
        return str((getattr(request.state, "user", None) or {}).get("sub") or "unknown")

    async def body_of(request: Request):
        body, err = await _json_body(request)
        if err is not None:
            return None, err
        if not isinstance(body, dict) or not set(body) <= BODY:
            return None, _bad(400, "unknown field in the request")
        return body, None

    def resolve_scope(db: Any, scope: str, body: dict):
        if scope == "instance":
            return ("system", "", "", None), None
        if not shared():
            return None, _bad(409, "scope_unavailable")
        from context_compiler import catalog
        if scope == "org":
            org = str(body.get("org_id") or catalog.ORG_DEFAULT)
            return (("org", org, org, None), None) if ID.match(org) else (None, _bad(422, "bad org_id"))
        if scope == "department":  # the department rung: scope_id is the department id
            dep = str(body.get("department_id") or "")
            if not ID.match(dep):
                return None, _bad(422, "department_id is required for a department scope")
            with db.extension_connection() as c:
                r = c.execute("SELECT org_id FROM cc_departments WHERE department_id = %s AND status = 'active'", (dep,)).fetchone()
                c.rollback()
            return (("department", dep, r[0], None), None) if r else (None, _bad(404, "no such department"))
        ws = str(body.get("workspace_id") or "")
        if not ID.match(ws):
            return None, _bad(422, "workspace_id is required for a workspace scope")
        with db.extension_connection() as c:
            r = c.execute("SELECT org_id FROM cc_workspaces WHERE workspace_id = %s", (ws,)).fetchone()
            c.rollback()
        return (("workspace", ws, r[0], ws), None) if r else (None, _bad(404, "no such workspace"))

    def lifecycle_input(inst: dict, action: str, **extra) -> dict:
        ver = xc.op("verify", {"manifest": inst["manifest"], "trusted": trusted_keys()})
        hash_ok = bool(ver["hash_ok"]) and ver["content_hash"] == inst["content_hash"]
        return {"action": action, "status": inst["status"], "kind": inst["kind"], "risky": inst["risky"], "shared": shared(),
                "hash_ok": hash_ok, "signature": ver["signature"] if hash_ok else "invalid", "allow_unsigned": _truthy(UNSIGNED_ENV),
                "seed_trusted": seed_trusted(inst["manifest"]), "flags": xc.flags(os.environ, shared()), "active_admins": admins(), "solo_optin": _truthy(SOLO_ENV), **extra}

    async def audited(request: Request, actor: str, action: str, target: str, detail: dict):
        try:
            await audit_strict(actor, action, target, request, detail=json.dumps(detail, sort_keys=True, default=str)[:4000])
        except Exception:
            return _bad(503, "the change could not be audit-logged, so it was not applied")
        return None

    def refuse(d: dict):
        status = {"feature_off": 404, "remote_feature_off": 409, "not_installed": 404, "self_approval": 403}.get(d.get("code"), 409)
        return JSONResponse(status_code=status, content={"error": d.get("code"), "message": d.get("words", ""), "decision": d})

    def load(db: Any, ext_id: str):
        if not EXT_ID.match(ext_id):
            return None, _bad(404, "not_installed")
        with db.extension_connection() as c:
            inst = xs.get_install(c, ext_id)
            c.rollback()
        if inst is None or inst["status"] == "removed":
            return None, _bad(404, "not_installed")
        return inst, None

    def view(inst: dict, rows: list) -> dict:
        cl = xc.op("classify", {"permissions": inst["permissions"]})
        ver = xc.op("verify", {"manifest": inst["manifest"], "trusted": trusted_keys()})
        return {**{k: inst[k] for k in ("extension_id", "name", "version", "kind", "publisher", "status", "risky", "signature", "content_hash",
                                        "reviewed_by", "reviewed_at", "installed_by", "installed_at")},
                "permissions": cl.get("items", []), "egress_hosts": cl.get("egress_hosts", []), "integrity": ver,
                "enabled": [{"scope": xs.LEVEL_OF[r["scope_kind"]], "scope_id": r["scope_id"], "by": r["decided_by"], "at": r["decided_at"]} for r in rows],
                "label": ver["label"]}

    @app.get("/api/extensions/schema")
    def get_schema(request: Request):
        return JSONResponse(xc.schema())

    @app.get("/api/extensions")
    def get_list(request: Request):
        db, err = db_or_refusal(False)
        if err is not None:
            return err
        with db.extension_connection() as c:
            installs = xs.list_installs(c)
            enabled = {i["extension_id"]: xs.enabled_rows(c, i["extension_id"]) for i in installs}
            reqs = xs.list_requests(c)
            c.rollback()
        return JSONResponse({"shared": shared(), "flags": xc.flags(os.environ, shared()), "solo_optin": _truthy(SOLO_ENV),
                             "extensions": [view(i, enabled[i["extension_id"]]) for i in installs], "requests": reqs,
                             "pending_count": sum(1 for r in reqs if r["state"] == "pending")})

    @app.get("/api/extensions/provides")
    def get_provides(request: Request):
        db, err = db_or_refusal(False)
        if err is not None:
            return err
        out: dict = {"connector_presets": [], "dashboards": [], "widgets": [], "stored_only": {"judges": [], "rule_packs": []}}
        with db.extension_connection() as c:
            for i in xs.list_installs(c):
                if i["kind"] != "pack" or i["status"] != "enabled":
                    continue
                for sec, items in (i["manifest"].get("provides") or {}).items():
                    tgt = out.get(sec) if sec in out else out["stored_only"].get(sec)
                    if tgt is not None:
                        tgt.extend({**it, "extension_id": i["extension_id"]} for it in items)
            c.rollback()
        return JSONResponse(out)

    @app.post("/api/extensions/validate")
    async def post_validate(request: Request):
        body, err = await body_of(request)
        if err is not None:
            return err
        if not isinstance(body.get("manifest"), dict):
            return _bad(422, 'send {"manifest": {...}}')
        files = body.get("files") if isinstance(body.get("files"), dict) else None
        return JSONResponse(await run_in_threadpool(lambda: review(body["manifest"], files)))

    @app.post("/api/extensions/install")
    async def post_install(request: Request):
        db, err = db_or_refusal(True)
        if err is not None:
            return err
        body, err = await body_of(request)
        if err is not None:
            return err
        manifest = body.get("manifest")
        if not isinstance(manifest, dict):
            return _bad(422, 'send {"manifest": {...}}')
        files = body.get("files") if isinstance(body.get("files"), dict) else None
        rv = await run_in_threadpool(lambda: review(manifest, files))
        if not rv.get("summary"):
            return JSONResponse(status_code=422, content={"error": "invalid_manifest", "problems": rv["problems"]})
        sm, ver = rv["summary"], rv["integrity"]
        from context_compiler import community_api  # a revoked id/version/hash is never installed (spec 2026-11-23, D7)
        rev = await run_in_threadpool(lambda: community_api.check_revoked(sm["id"], sm["version"], sm["content_hash"]))
        if rev.get("revoked"):
            return JSONResponse(status_code=409, content={"error": "revoked", "message": "This extension was revoked by the community registry: "
                                                         + str(rev.get("reason") or "no reason given")[:300]})
        actor = actor_of(request)
        with db.extension_connection() as c:
            old = xs.get_install(c, sm["id"])
            c.rollback()
        updating = old is not None and old["status"] != "removed"
        d = xc.op("lifecycle", {"action": "update" if updating else "install", "status": old["status"] if old else "", "kind": sm["kind"], "new_kind": sm["kind"],
                                "risky": sm["risky"], "shared": shared(), "hash_ok": ver["hash_ok"] and ver["files_ok"], "signature": ver["signature"],
                                "allow_unsigned": _truthy(UNSIGNED_ENV), "seed_trusted": seed_trusted(manifest),
                                "flags": xc.flags(os.environ, shared()), "old_version": old["version"] if old else "", "new_version": sm["version"],
                                "old_permissions": old["permissions"] if old else [], "new_permissions": sm["permissions"]})
        if not d["allowed"]:
            return refuse(d)
        e = await audited(request, actor, "extension.update" if updating else "extension.install", sm["id"],
                          {"version": sm["version"], "kind": sm["kind"], "risky": sm["risky"], "signature": ver["signature"], "hash": sm["content_hash"],
                           "permissions": sm["permissions"], "from": old["version"] if old else None, "actor": actor,
                           "bundled_seed_trust": bool(shared() and ver["signature"] == "unsigned" and not _truthy(UNSIGNED_ENV) and seed_trusted(manifest))})
        if e is not None:
            return e

        def store():
            with db.extension_connection() as c:
                inst = xs.save_install(c, sm, manifest, status=d["new_status"], signature=ver["signature"], actor=actor)
                if updating and d["new_status"] != old["status"]:
                    xs.disable_all(c, sm["id"], actor)
                c.commit()
                return inst
        try:
            inst = await run_in_threadpool(store)
        except Exception as ex:
            logger.warning("extension install failed after its audit row: %s", type(ex).__name__)
            return _bad(503, "the extension could not be stored")
        return JSONResponse({"installed": True, "updated": updating, "decision": d, "extension": view(inst, []), "review": rv})

    async def simple(request: Request, ext_id: str, action: str):
        """review / disable / remove / kill / unkill."""
        db, err = db_or_refusal(True)
        if err is not None:
            return err
        body, err = await body_of(request)
        if err is not None:
            return err
        inst, err = await run_in_threadpool(lambda: load(db, ext_id))
        if err is not None:
            return err
        actor = actor_of(request)
        scope_word = str(body.get("scope") or "all")
        sc = None
        if action == "disable" and scope_word != "all":
            sc, err = resolve_scope(db, scope_word, body)
            if err is not None:
                return err
        with db.extension_connection() as c:
            levels = xs.enabled_levels(c, ext_id)
            c.rollback()
        d = xc.op("lifecycle", lifecycle_input(inst, action, enabled_scopes=levels, scope=scope_word if sc is None else scope_word))
        if not d["allowed"]:
            return refuse(d)
        e = await audited(request, actor, f"extension.{action}", ext_id, {"before": inst["status"], "after": d["new_status"], "scope": scope_word, "actor": actor,
                                                                           "note": str(body.get("note") or "")[:300]})
        if e is not None:
            return e

        def apply():
            with db.extension_connection() as c:
                if action == "disable" and sc is not None:
                    xs.disable_scope(c, ext_id, sc[0], sc[1], actor)
                    xs.set_status(c, ext_id, "enabled" if xs.enabled_rows(c, ext_id) else "disabled", actor)
                else:
                    if action in ("disable", "remove", "kill"):
                        xs.disable_all(c, ext_id, actor)
                    xs.set_status(c, ext_id, d["new_status"], actor, reviewed=(action == "review"))
                c.commit()
        try:
            await run_in_threadpool(apply)
        except Exception as ex:
            logger.warning("extension %s failed after its audit row: %s", action, type(ex).__name__)
            return _bad(503, "the change could not be stored")
        return JSONResponse({"ok": True, "action": action, "status": d["new_status"], "decision": d})

    async def make_simple(request: Request, extension_id: str, action: str):
        return await simple(request, extension_id, action)

    for action in ("review", "disable", "remove", "kill", "unkill"):
        def _h(a: str):
            async def handler(request: Request, extension_id: str):
                return await make_simple(request, extension_id, a)
            return handler
        app.add_api_route(f"/api/extensions/{{extension_id}}/{action}", _h(action), methods=["POST"])

    async def enable_or_approve(request: Request, db: Any, inst: dict, sc: tuple, actor: str, approver: str, state_id: str, note: str):
        with db.extension_connection() as c:
            levels = xs.enabled_levels(c, inst["extension_id"])
            c.rollback()
        d = xc.op("lifecycle", lifecycle_input(inst, "enable", enabled_scopes=levels, scope=xs.LEVEL_OF[sc[0]], requester=actor, approver=approver))
        return d

    @app.post("/api/extensions/{extension_id}/enable")
    async def post_enable(request: Request, extension_id: str):
        db, err = db_or_refusal(True)
        if err is not None:
            return err
        body, err = await body_of(request)
        if err is not None:
            return err
        inst, err = await run_in_threadpool(lambda: load(db, extension_id))
        if err is not None:
            return err
        scope = str(body.get("scope") or "instance")
        if scope not in ("instance", "org", "department", "workspace"):
            return _bad(422, 'send {"scope": "instance"|"org"|"department"|"workspace", "confirm": true}')
        sc, err = resolve_scope(db, scope, body)
        if err is not None:
            return err
        if body.get("confirm") is not True:
            return _bad(422, "confirmation_required")
        actor = actor_of(request)
        d = await enable_or_approve(request, db, inst, sc, actor, "", "", "")
        note = str(body.get("note") or "")[:300]
        if d.get("code") == "pending":
            with db.extension_connection() as c:
                dup = xs.pending_for(c, extension_id, sc[0], sc[1])
                c.rollback()
            if dup:
                return JSONResponse(status_code=409, content={"error": "already_pending", "request": dup})
            e = await audited(request, actor, "extension.request", extension_id, {"scope": scope, "scope_id": sc[1], "permissions": inst["permissions"], "actor": actor, "note": note})
            if e is not None:
                return e

            def make():
                with db.extension_connection() as c:
                    r = xs.create_state(c, extension_id, sc, state="pending", risky=True, actor=actor, note=note)
                    c.commit()
                    return r
            try:
                req = await run_in_threadpool(make)
            except Exception as ex:
                logger.warning("extension request failed: %s", type(ex).__name__)
                return _bad(503, "the request could not be stored")
            return JSONResponse(status_code=202, content={"applied": False, "pending": True, "request": req, "decision": d})
        if not d["allowed"]:
            return refuse(d)
        e = await audited(request, actor, "extension.enable", extension_id, {"scope": scope, "scope_id": sc[1], "risky": inst["risky"], "actor": actor,
                                                                              "approval": (d.get("approval") or {}).get("code", ""), "marker": d.get("marker", "")})
        if e is not None:
            return e

        def apply():
            with db.extension_connection() as c:
                r = xs.create_state(c, extension_id, sc, state="enabled", risky=bool(inst["risky"]), actor=actor,
                                    approval_code=(d.get("approval") or {}).get("code", ""), note=note)
                xs.set_status(c, extension_id, "enabled", actor)
                c.commit()
                return r
        try:
            st = await run_in_threadpool(apply)
        except Exception as ex:
            logger.warning("extension enable failed after its audit row: %s", type(ex).__name__)
            return _bad(503, "the change could not be stored (it may already be enabled here)")
        return JSONResponse({"applied": True, "state": st, "decision": d})

    async def decide_request(request: Request, state_id: str, approve: bool):
        db, err = db_or_refusal(True)
        if err is not None:
            return err
        if not STATE_ID.match(state_id):
            return _bad(404, "no such request")
        body, err = await body_of(request)
        if err is not None:
            return err
        actor = actor_of(request)
        with db.extension_connection() as c:
            st = xs.get_state(c, state_id)
            c.rollback()
        if st is None or st["state"] != "pending":
            return _bad(404, "no such pending request")
        inst, err = await run_in_threadpool(lambda: load(db, st["extension_id"]))
        if err is not None:
            return err
        note = str(body.get("note") or "")[:300]
        if not approve:
            e = await audited(request, actor, "extension.reject", st["extension_id"], {"request": state_id, "actor": actor, "note": note})
            if e is not None:
                return e

            def rej():
                with db.extension_connection() as c:
                    r = xs.decide(c, state_id, "rejected", actor, note)
                    c.commit()
                    return r
            return JSONResponse({"applied": False, "request": await run_in_threadpool(rej)})
        sc = (st["scope_kind"], st["scope_id"], st["org_id"], st["workspace_id"])
        d = await enable_or_approve(request, db, inst, sc, st["requested_by"], actor, state_id, note)
        if not d["allowed"]:
            return refuse(d)
        e = await audited(request, actor, "extension.approve", st["extension_id"], {"request": state_id, "requested_by": st["requested_by"], "actor": actor,
                                                                                     "approval": d["approval"]["code"], "marker": d.get("marker", "")})
        if e is not None:
            return e

        def ok():
            with db.extension_connection() as c:
                r = xs.decide(c, state_id, "enabled", actor, note, d["approval"]["code"])
                if r is not None:
                    xs.set_status(c, st["extension_id"], "enabled", actor)
                c.commit()
                return r
        r = await run_in_threadpool(ok)
        if r is None:
            return _bad(409, "that request was decided by someone else")
        return JSONResponse({"applied": True, "request": r, "decision": d})

    @app.post("/api/extensions/requests/{state_id}/approve")
    async def post_approve(request: Request, state_id: str):
        return await decide_request(request, state_id, True)

    @app.post("/api/extensions/requests/{state_id}/reject")
    async def post_reject(request: Request, state_id: str):
        return await decide_request(request, state_id, False)
