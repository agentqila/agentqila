"""Compliance frameworks: the routes. Rust decides (`cc_compliance`, through `compliance_core`): the framework packs, which control
passes, readiness, whether an attestation is valid, the CSV. This module collects evidence from modules that already compute it
(`compliance_evidence`), moves rows (`compliance_store`) and decides WHO may act on WHICH scope.

Readiness against the controls we can check from this install; not a certification, an audit opinion or legal advice. A control
that was not assessed is never counted as compliant.

- `GET  /api/compliance/frameworks?scope_kind=&scope_id=` -> the frameworks (shipped and coming), whether each is enabled at the
  scope, its latest scan summary, and the scopes the caller may administer.
- `POST /api/compliance/frameworks` `{framework, scope_kind, scope_id?, enabled}` -> enable or disable one framework at a scope.
- `POST /api/compliance/scan` `{framework, scope_kind, scope_id?}` -> runs a scan (enabled frameworks only), stores it, returns it.
- `GET  /api/compliance/scan?framework=&scope_kind=&scope_id=&limit=` -> the scan history and the latest full result.
- `POST /api/compliance/attest` `{framework, control_id, scope_kind, scope_id?, outcome?, note, expires_at?}` -> a manual attestation.
- `GET  /api/posture/agentic?scope_kind=&scope_id=` -> the agentic security posture: criteria with status and evidence, and the ten risks rolled up (Rust). A criteria check, not a framework.
- `POST /api/posture/agentic/attest` `{control_id, scope_kind, scope_id?, outcome?, note, expires_at?}` -> a manual criterion's attestation.
- `GET  /api/compliance/report?framework=&scope_kind=&scope_id=&format=json|csv|html` -> the latest scan as JSON, CSV or a printable page.

Who may act: an organization admin on any scope; a department or workspace admin on their own scope in a shared install (the same
Rust scope decision the access reviews use). The instance scope (`system`) is for organization admins. Every change writes its
audit row FIRST (`compliance.enable|disable|scan|attest`) and is NOT applied when the row cannot be written. The feature is off
until an administrator turns on `compliance_frameworks`; the routes answer 404 until then. Errors are fixed messages."""
from __future__ import annotations

import html
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import access_review_store as ars
from context_compiler import compliance_core as cc
from context_compiler import compliance_evidence as evidence
from context_compiler import compliance_store as store
from context_compiler.catalog_api import _bad, _json_body, _principal_dict

logger = logging.getLogger("context_compiler.compliance_api")

FLAG = "CC_COMPLIANCE_FRAMEWORKS"
ID = re.compile(r"^[A-Za-z0-9_.@:-]{1,80}$")
FRAMEWORK = re.compile(r"^[a-z0-9_]{2,30}$")
CONTROL = re.compile(r"^[a-z0-9_.-]{3,80}$")
FRAMEWORK_BODY = {"framework", "scope_kind", "scope_id", "enabled"}
SCAN_BODY = {"framework", "scope_kind", "scope_id"}
ATTEST_BODY = {"framework", "control_id", "scope_kind", "scope_id", "outcome", "note", "expires_at"}
ROUTES = (("GET", "/api/compliance/frameworks"), ("POST", "/api/compliance/frameworks"), ("GET", "/api/compliance/scan"),
          ("POST", "/api/compliance/scan"), ("POST", "/api/compliance/attest"), ("GET", "/api/compliance/report"), ("GET", "/api/posture/agentic"), ("POST", "/api/posture/agentic/attest"))
ATTEST_STATUS = {"unknown_control": 404, "not_attestable": 409}


def parse_expiry(v: Any) -> Optional[int]:
    """None for no expiry, the epoch seconds of a valid ISO date or time; raises ValueError otherwise."""
    if v is None or v == "":
        return None
    if not isinstance(v, str):
        raise ValueError("expires_at")
    t = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    return int((t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp())


def register_routes(app: Any, get_db: Callable[[], Any], audit_strict: Callable, proxy_status: Optional[Callable[[], Optional[dict]]] = None) -> None:
    from fastapi.responses import JSONResponse, Response
    from context_compiler import catalog, workspace_api
    from context_compiler.dashboard import permissions
    from context_compiler.delegation_api import facts_of_actor

    h = workspace_api.register_routes(app, get_db, None, helpers_only=True)

    def shared() -> bool:
        return getattr(app.state, "install_mode", "local") == "shared"

    def hierarchy() -> bool:
        return shared() or bool(h.features())

    def feature_off():
        from context_compiler import instance_settings as iset
        try:
            on = iset.flag_on(FLAG)
        except Exception:  # noqa: BLE001
            on = False
        return None if on else _bad(404, "compliance_frameworks_off")

    def db_or_refusal(write: bool):
        db = get_db()
        if db is None or not hasattr(db, "compliance_connection"):
            return None, _bad(503, "compliance needs the database")
        if write and getattr(db, "read_only", False):
            return None, _bad(503, "no writable database: compliance cannot be changed")
        return db, None

    def actor_of(request: Request) -> str:
        return str((getattr(request.state, "user", None) or {}).get("sub") or _principal_dict().get("sub") or "unknown")

    # ---- who may act on which scope ----

    def actor_facts(conn: Any) -> dict:
        f = facts_of_actor(conn, h)
        sc = f["scopes"]
        return {"sub": f["sub"], "org_admin": permissions.org_admin(f["role"]), "department_admin": sorted(sc["department_admin"]),
                "workspace_admin": sorted(sc["workspace_admin"])}

    def may(conn: Any, kind: str, sid: str) -> bool:
        if permissions.org_admin(str(_principal_dict().get("role") or "")):
            return True
        if kind in ("system", "org") or not hierarchy():
            return False
        try:
            dept = ars.department_of(conn, sid) if kind == "workspace" else ""
            got = ars.create_check(actor_facts(conn), {"kind": kind, "id": sid, "department_id": dept}, "compliance", [])
        except Exception as e:  # noqa: BLE001 - no answer is never an allow
            logger.warning("compliance scope decision failed: %s", type(e).__name__)
            return False
        return bool(got.get("allowed"))

    def resolve(conn: Any, kind: str, sid: str):
        """((kind, id, org_id, workspace_id), None) or (None, error response)."""
        if kind == "system":
            return ("system", "", "", None), None
        if kind not in ("org", "department", "workspace"):
            return None, _bad(422, "scope_kind must be system, org, department or workspace")
        if not hierarchy():
            return None, _bad(409, "scope_unavailable")
        if not isinstance(sid, str) or not ID.match(sid):
            return None, _bad(422, "scope_id is required")
        org = catalog.ORG_DEFAULT
        if kind == "workspace":
            r = conn.execute("SELECT org_id FROM cc_workspaces WHERE workspace_id = %s", (sid,)).fetchone()
            if not r:
                return None, _bad(404, "no such scope")
            org = r[0]
        elif kind == "department":
            r = conn.execute("SELECT org_id FROM cc_departments WHERE department_id = %s", (sid,)).fetchone()
            if not r:
                return None, _bad(404, "no such scope")
            org = r[0]
        elif sid != org:
            return None, _bad(404, "no such scope")
        return (kind, sid, org, sid if kind == "workspace" else None), None

    def scoped(conn: Any, kind: str, sid: str):
        """(scope, None) when the caller may act on it, else (None, error response)."""
        scope, err = resolve(conn, kind, sid)
        if err is not None:
            return None, err
        if not may(conn, scope[0], scope[1]):
            return None, _bad(403, "you do not administer this scope")
        return scope, None

    def default_scope() -> tuple:
        return ("org", catalog.ORG_DEFAULT) if shared() else ("system", "")

    def known(framework: Any):
        if not isinstance(framework, str) or not FRAMEWORK.match(framework):
            return None, _bad(422, "framework is required")
        fw = next((f for f in cc.frameworks()["frameworks"] if f["id"] == framework), None)
        if fw is None:
            return None, _bad(404, "unknown framework")
        return fw, None

    async def audited(request: Request, actor: str, action: str, target: str, detail: dict):
        try:
            await audit_strict(actor, action, target, request, detail=json.dumps(detail, sort_keys=True, default=str)[:4000])
        except Exception:
            return _bad(503, "the change could not be audit-logged, so it was not applied")
        return None

    async def body_of(request: Request, allowed: set):
        body, err = await _json_body(request)
        if err is not None:
            return None, err
        if not isinstance(body, dict) or not set(body) <= allowed:
            return None, _bad(400, "unknown field in the request")
        return body, None

    def my_scopes(conn: Any) -> list:
        """The scopes the caller may administer, for the page's picker: [{kind, id, label}]."""
        out: list = []
        org_admin = permissions.org_admin(str(_principal_dict().get("role") or ""))
        if org_admin:
            out.append({"kind": "org" if shared() else "system", "id": catalog.ORG_DEFAULT if shared() else "",
                        "label": "Whole organization" if shared() else "This install"})
        if not hierarchy():
            return out
        if org_admin:
            for r in conn.execute("SELECT department_id, name FROM cc_departments ORDER BY name LIMIT 200").fetchall():
                out.append({"kind": "department", "id": r[0], "label": f"Department: {r[1]}"})
            for r in conn.execute("SELECT workspace_id, name FROM cc_workspaces ORDER BY name LIMIT 200").fetchall():
                out.append({"kind": "workspace", "id": r[0], "label": f"Workspace: {r[1]}"})
            return out
        f = actor_facts(conn)
        for did in f["department_admin"][:100]:
            r = conn.execute("SELECT name FROM cc_departments WHERE department_id = %s", (did,)).fetchone()
            out.append({"kind": "department", "id": did, "label": f"Department: {r[0] if r else did}"})
        for wid in f["workspace_admin"][:100]:
            r = conn.execute("SELECT name FROM cc_workspaces WHERE workspace_id = %s", (wid,)).fetchone()
            out.append({"kind": "workspace", "id": wid, "label": f"Workspace: {r[0] if r else wid}"})
        return out

    def scope_arg(kind: str, sid: str) -> tuple:
        if not kind:
            return default_scope()
        return kind, sid

    # ---- routes ----

    @app.get("/api/compliance/frameworks")
    async def get_frameworks(request: Request, scope_kind: str = "", scope_id: str = ""):
        if feature_off():
            return feature_off()
        db, err = db_or_refusal(False)
        if err is not None:
            return err
        kind, sid = scope_arg(scope_kind, scope_id)

        def read():
            with db.compliance_connection() as conn:
                try:
                    scopes = my_scopes(conn)
                    if not scopes:
                        return _bad(403, "you do not administer a scope")
                    scope, e = scoped(conn, kind, sid)
                    if e is not None:
                        return e
                    en, last = store.enabled_map(conn, scope), store.latest_summaries(conn, scope)
                finally:
                    conn.rollback()
            rows = []
            for f in cc.frameworks()["frameworks"]:
                rows.append({**f, "enabled": bool(en.get(f["id"], {}).get("enabled")) and f["status"] == "available",
                             "changed_by": en.get(f["id"], {}).get("changed_by"), "changed_at": en.get(f["id"], {}).get("changed_at"),
                             "latest": last.get(f["id"])})
            return {"scope": {"kind": scope[0], "id": scope[1]}, "scopes": scopes, "shared": shared(), "frameworks": rows,
                    "disclaimer": cc.frameworks()["disclaimer"]}
        out = await run_in_threadpool(read)
        return out if isinstance(out, Response) else JSONResponse(out)

    @app.post("/api/compliance/frameworks")
    async def post_frameworks(request: Request):
        if feature_off():
            return feature_off()
        db, err = db_or_refusal(True)
        if err is not None:
            return err
        body, err = await body_of(request, FRAMEWORK_BODY)
        if err is not None:
            return err
        fw, err = known(body.get("framework"))
        if err is not None:
            return err
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            return _bad(422, "enabled must be true or false")
        if enabled and fw["status"] != "available":
            return _bad(409, "framework_coming_soon")
        kind, sid = scope_arg(str(body.get("scope_kind") or ""), str(body.get("scope_id") or ""))

        def find():
            with db.compliance_connection() as conn:
                try:
                    return scoped(conn, kind, sid)
                finally:
                    conn.rollback()
        scope, err = await run_in_threadpool(find)
        if err is not None:
            return err
        actor = actor_of(request)
        err = await audited(request, actor, "compliance.enable" if enabled else "compliance.disable", fw["id"],
                            {"framework": fw["id"], "scope": scope[0], "scope_id": scope[1], "actor": actor})
        if err is not None:
            return err

        def write():
            with db.compliance_connection() as conn:
                store.set_enabled(conn, fw["id"], scope, enabled, actor)
                conn.commit()
        try:
            await run_in_threadpool(write)
        except Exception as e:  # noqa: BLE001
            logger.warning("compliance enable failed after its audit row: %s", type(e).__name__)
            return _bad(503, "the change could not be stored")
        return JSONResponse({"framework": fw["id"], "enabled": enabled, "scope": {"kind": scope[0], "id": scope[1]}})

    def run_scan(conn: Any, scope: tuple, framework: str, now: int) -> dict:
        extra = None
        if proxy_status is not None:
            try:
                extra = proxy_status()
            except Exception:  # noqa: BLE001
                extra = None
        ev = evidence.collect(conn, org_id=scope[2], workspace_id=scope[3] or "", shared=shared(), proxy_status=extra)
        return cc.scan(framework, ev, store.attestations(conn, framework, scope), now)

    @app.post("/api/compliance/scan")
    async def post_scan(request: Request):
        if feature_off():
            return feature_off()
        db, err = db_or_refusal(True)
        if err is not None:
            return err
        body, err = await body_of(request, SCAN_BODY)
        if err is not None:
            return err
        fw, err = known(body.get("framework"))
        if err is not None:
            return err
        if fw["status"] != "available":
            return _bad(409, "framework_coming_soon")
        kind, sid = scope_arg(str(body.get("scope_kind") or ""), str(body.get("scope_id") or ""))

        def find():
            with db.compliance_connection() as conn:
                try:
                    scope, e = scoped(conn, kind, sid)
                    if e is not None:
                        return None, e
                    if not store.is_enabled(conn, fw["id"], scope):
                        return None, _bad(409, "framework_not_enabled")
                    return scope, None
                finally:
                    conn.rollback()
        scope, err = await run_in_threadpool(find)
        if err is not None:
            return err
        actor = actor_of(request)
        scan_id = store.new_scan_id()
        err = await audited(request, actor, "compliance.scan", fw["id"], {"framework": fw["id"], "scope": scope[0], "scope_id": scope[1],
                                                                          "scan_id": scan_id, "actor": actor})
        if err is not None:
            return err

        def work():
            with db.compliance_connection() as conn:
                try:
                    result = run_scan(conn, scope, fw["id"], int(time.time()))
                    store.save_scan(conn, scan_id, scope, result, actor)
                    conn.commit()
                    return result
                except Exception:
                    conn.rollback()
                    raise
        try:
            result = await run_in_threadpool(work)
        except Exception as e:  # noqa: BLE001
            logger.warning("compliance scan failed: %s", type(e).__name__)
            return _bad(503, "the scan could not be run")
        return JSONResponse({**result, "scan_id": scan_id, "scope": {"kind": scope[0], "id": scope[1]}})

    @app.get("/api/compliance/scan")
    async def get_scan(request: Request, framework: str = "", scope_kind: str = "", scope_id: str = "", limit: int = 20):
        if feature_off():
            return feature_off()
        db, err = db_or_refusal(False)
        if err is not None:
            return err
        fw, err = known(framework)
        if err is not None:
            return err
        kind, sid = scope_arg(scope_kind, scope_id)

        def read():
            with db.compliance_connection() as conn:
                try:
                    scope, e = scoped(conn, kind, sid)
                    if e is not None:
                        return e
                    return {"framework": fw["id"], "scope": {"kind": scope[0], "id": scope[1]},
                            "history": store.history(conn, fw["id"], scope, limit), "latest": store.latest(conn, fw["id"], scope),
                            "attestations": store.attestations(conn, fw["id"], scope)[:200]}
                finally:
                    conn.rollback()
        out = await run_in_threadpool(read)
        return out if isinstance(out, Response) else JSONResponse(out)

    @app.post("/api/compliance/attest")
    async def post_attest(request: Request):
        if feature_off():
            return feature_off()
        db, err = db_or_refusal(True)
        if err is not None:
            return err
        body, err = await body_of(request, ATTEST_BODY)
        if err is not None:
            return err
        fw, err = known(body.get("framework"))
        if err is not None:
            return err
        control = body.get("control_id")
        if not isinstance(control, str) or not CONTROL.match(control):
            return _bad(422, "control_id is required")
        try:
            expires = parse_expiry(body.get("expires_at"))
        except ValueError:
            return _bad(422, "expires_at must be an ISO date or time")
        actor, now = actor_of(request), int(time.time())
        outcome = str(body.get("outcome") or "attested")
        note = str(body.get("note") or "").strip()
        verdict = cc.check_attestation(fw["id"], {"control_id": control, "by": actor, "note": note, "outcome": outcome, "expires_at": expires}, now)
        if not verdict.get("ok"):
            code = str(verdict.get("code") or "invalid")
            return JSONResponse(status_code=ATTEST_STATUS.get(code, 422), content={"error": code})
        kind, sid = scope_arg(str(body.get("scope_kind") or ""), str(body.get("scope_id") or ""))

        def find():
            with db.compliance_connection() as conn:
                try:
                    return scoped(conn, kind, sid)
                finally:
                    conn.rollback()
        scope, err = await run_in_threadpool(find)
        if err is not None:
            return err
        att_id = store.new_attestation_id()
        err = await audited(request, actor, "compliance.attest", control, {"framework": fw["id"], "control": control, "scope": scope[0],
                                                                           "scope_id": scope[1], "outcome": outcome, "expires_at": expires,
                                                                           "attestation_id": att_id, "actor": actor})
        if err is not None:
            return err

        def write():
            with db.compliance_connection() as conn:
                store.add_attestation(conn, att_id, fw["id"], scope, control, outcome, note, actor, now, expires)
                conn.commit()
        try:
            await run_in_threadpool(write)
        except Exception as e:  # noqa: BLE001
            logger.warning("compliance attestation failed after its audit row: %s", type(e).__name__)
            return _bad(503, "the attestation could not be stored")
        return JSONResponse(status_code=201, content={"attestation_id": att_id, "control_id": control, "outcome": outcome,
                                                      "expires_at": expires, "scope": {"kind": scope[0], "id": scope[1]}})

    # ---- agentic security posture: a criteria check, NOT a compliance framework (always on; only attestations are stored) ----
    POSTURE = "agentic_posture"
    LEGACY = "owasp_agentic_2026"  # attestations made while the OWASP list was a framework; criteria list them as legacy ids
    POSTURE_ATTEST_BODY = {"control_id", "scope_kind", "scope_id", "outcome", "note", "expires_at"}

    @app.get("/api/posture/agentic")
    async def get_posture(request: Request, scope_kind: str = "", scope_id: str = ""):
        db, err = db_or_refusal(False)
        if err is not None:
            return err
        kind, sid = scope_arg(scope_kind, scope_id)

        def read():
            with db.compliance_connection() as conn:
                try:
                    scope, e = scoped(conn, kind, sid)
                    if e is not None:
                        return e
                    extra = None
                    if proxy_status is not None:
                        try:
                            extra = proxy_status()
                        except Exception:  # noqa: BLE001
                            extra = None
                    ev = evidence.collect(conn, org_id=scope[2], workspace_id=scope[3] or "", shared=shared(), proxy_status=extra)
                    atts = store.attestations(conn, POSTURE, scope) + store.attestations(conn, LEGACY, scope)
                    return {**cc.posture_scan(ev, atts, int(time.time())), "scope": {"kind": scope[0], "id": scope[1]}, "shared": shared()}
                finally:
                    conn.rollback()
        try:
            out = await run_in_threadpool(read)
        except Exception as e:  # noqa: BLE001
            logger.warning("posture scan failed: %s", type(e).__name__)
            return _bad(503, "the posture check could not be run")
        return out if isinstance(out, Response) else JSONResponse(out)

    @app.post("/api/posture/agentic/attest")
    async def post_posture_attest(request: Request):
        db, err = db_or_refusal(True)
        if err is not None:
            return err
        body, err = await body_of(request, POSTURE_ATTEST_BODY)
        if err is not None:
            return err
        control = body.get("control_id")
        if not isinstance(control, str) or not CONTROL.match(control):
            return _bad(422, "control_id is required")
        try:
            expires = parse_expiry(body.get("expires_at"))
        except ValueError:
            return _bad(422, "expires_at must be an ISO date or time")
        actor, now = actor_of(request), int(time.time())
        outcome = str(body.get("outcome") or "attested")
        note = str(body.get("note") or "").strip()
        verdict = cc.posture_check_attestation({"control_id": control, "by": actor, "note": note, "outcome": outcome, "expires_at": expires}, now)
        if not verdict.get("ok"):
            code = str(verdict.get("code") or "invalid")
            return JSONResponse(status_code=ATTEST_STATUS.get(code, 422), content={"error": code})
        kind, sid = scope_arg(str(body.get("scope_kind") or ""), str(body.get("scope_id") or ""))

        def find():
            with db.compliance_connection() as conn:
                try:
                    return scoped(conn, kind, sid)
                finally:
                    conn.rollback()
        scope, err = await run_in_threadpool(find)
        if err is not None:
            return err
        att_id = store.new_attestation_id()
        err = await audited(request, actor, "posture.attest", control, {"posture": POSTURE, "control": control, "scope": scope[0], "scope_id": scope[1],
                                                                        "outcome": outcome, "expires_at": expires, "attestation_id": att_id, "actor": actor})
        if err is not None:
            return err

        def write():
            with db.compliance_connection() as conn:
                store.add_attestation(conn, att_id, POSTURE, scope, control, outcome, note, actor, now, expires)
                conn.commit()
        try:
            await run_in_threadpool(write)
        except Exception as e:  # noqa: BLE001
            logger.warning("posture attestation failed after its audit row: %s", type(e).__name__)
            return _bad(503, "the attestation could not be stored")
        return JSONResponse(status_code=201, content={"attestation_id": att_id, "control_id": control, "outcome": outcome, "expires_at": expires,
                                                      "scope": {"kind": scope[0], "id": scope[1]}})

    def printable(scan: dict) -> str:
        e = html.escape
        rows = "".join(
            f"<tr><td>{e(str(c['reference']))}</td><td>{e(str(c['title']))}</td><td>{e(str(c['status']).replace('_', ' '))}</td>"
            f"<td>{e(str(c['why']))}</td></tr>" for c in scan.get("controls", []))
        when = datetime.fromtimestamp(int(scan.get("scanned_at") or 0), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>" + e(str(scan.get("name"))) + " readiness</title>"
                "<style>body{font:14px system-ui,sans-serif;margin:2rem;color:#111}table{border-collapse:collapse;width:100%}"
                "td,th{border:1px solid #bbb;padding:.35rem .5rem;text-align:left;vertical-align:top}th{background:#eee}</style></head><body>"
                f"<h1>{e(str(scan.get('name')))} readiness: {int(scan.get('readiness_pct') or 0)}%</h1><p>Scanned {e(when)}. "
                f"{e(str(scan.get('disclaimer')))}</p><table><thead><tr><th>Reference</th><th>Control</th><th>Status</th><th>Why</th></tr></thead>"
                f"<tbody>{rows}</tbody></table></body></html>")

    @app.get("/api/compliance/report")
    async def get_report(request: Request, framework: str = "", scope_kind: str = "", scope_id: str = "", format: str = "json"):
        if feature_off():
            return feature_off()
        db, err = db_or_refusal(False)
        if err is not None:
            return err
        fw, err = known(framework)
        if err is not None:
            return err
        if format not in ("json", "csv", "html"):
            return _bad(422, "format must be json, csv or html")
        kind, sid = scope_arg(scope_kind, scope_id)

        def read():
            with db.compliance_connection() as conn:
                try:
                    scope, e = scoped(conn, kind, sid)
                    if e is not None:
                        return e
                    scan = store.latest(conn, fw["id"], scope)
                    return _bad(404, "no_scan_yet") if scan is None else {**scan, "scope": {"kind": scope[0], "id": scope[1]}}
                finally:
                    conn.rollback()
        out = await run_in_threadpool(read)
        if isinstance(out, Response):
            return out
        name = f"compliance-{fw['id']}-{out['scan_id']}"
        if format == "csv":
            return Response(content=cc.csv(out), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})
        if format == "html":
            return Response(content=printable(out), media_type="text/html; charset=utf-8", headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"})
        return JSONResponse(out)
