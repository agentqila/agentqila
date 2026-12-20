"""Key management routes (BYOK, plan 2026-11-04-kms-byok): which key service key protects an org's stored content, its
status, rotation and the off switch. Registered by dashboard/server.py with one call (register_routes); every route is
in ROUTE_PERMISSIONS (`config`, the manage privilege) and ROUTE_SCOPES (`account`: org admins only).

- `GET  /api/account/key-management`: provider, key id (a reference, never a secret), version, status, the key
  service's own state (live call), rotation time, recent activity, and how much stored content is under each form of
  encryption. Optional `?org_id=` for the platform operator (the default org's admin); anyone else sees their own org.
- `PUT  /api/account/key-management {provider, key_ref, region?}`: point the org at a key. The key must answer and wrap
  and unwrap a probe data key first; `provider: "local"` goes back to the installation key (refused 409 while envelope
  content remains).
- `POST /api/account/key-management/rotate {key_ref?, limit?, after?}`: re-wrap stored data keys under the current key
  (no data re-encrypted); `more: true` means call again with `after` = `last`.
- `POST /api/account/key-management/disable` and `/enable`: the application-level off switch. Disabled: reads and
  writes of that org's envelope content refuse `key_disabled`; cached data keys are dropped. (Disabling the key in the
  customer's own key service has the same effect once the short data-key cache expires.)

Every write is audit-logged (actor, org, provider, key reference, counts and codes; never a key, a data key or text).
Errors are fixed codes with a clear reason."""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import key_management as km
from context_compiler.catalog_api import _bad, _json_body, _principal_dict

logger = logging.getLogger("context_compiler.key_api")

Audit = Callable[[str, str, str, Any, str], Awaitable[None]]  # (actor, action, resource, request, detail)

PATH = "/api/account/key-management"
ROUTES = (("GET", PATH), ("PUT", PATH), ("POST", PATH + "/rotate"), ("POST", PATH + "/disable"),
          ("POST", PATH + "/enable"))


def _org_for(request: Request) -> tuple:
    """(org_id, None) or (None, error response): the caller's org. The platform operator (default org's admin, or local
    mode) may name `?org_id=`; an org's own admin is held to their org."""
    from context_compiler import rls
    from context_compiler.dashboard.scope import current_scope
    want = (request.query_params.get("org_id") or "").strip()
    orgs = rls.audit_org_filter(current_scope())
    if orgs is None:
        return want or km.ORG_DEFAULT, None
    if want and want not in orgs:
        return None, _bad(404, "no such organization")
    if want:
        return want, None
    if len(orgs) == 1:
        return orgs[0], None
    return km.ORG_DEFAULT, None


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Audit] = None) -> None:
    def me() -> str:
        return str(_principal_dict().get("sub") or "unknown")

    async def log(action: str, org: str, request: Request, detail: str) -> None:
        if audit is not None:
            try:
                await audit(me(), action, org, request, detail)
            except Exception:  # noqa: BLE001 - the write is already committed; the next call shows the state
                logger.warning("key management audit write failed for %s", action)

    def writable():
        db = get_db()
        if db is None:
            return None, _bad(503, "No database")
        if getattr(db, "read_only", False):
            return None, _bad(403, "dashboard is read-only")
        return db, None

    def refusal(e: km.KeyConfigError):
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=e.status, content={"error": e.code, "reason": e.reason})

    @app.get(PATH)
    async def get_key_management(request: Request):
        org, err = _org_for(request)
        if err is not None:
            return err
        db = get_db()
        if db is None:
            return {"org_id": org, "provider": "local", "key_ref": "", "key_version": 1, "status": "active",
                    "envelope": False, "health": "local", "providers": list(km.PROVIDERS), "local_key_set": False,
                    "activity": {}, "recent": [], "envelope_rows": 0, "legacy_rows": 0}

        cached = getattr(db, "key_row_counts", None)
        # The row counts come from the dashboard's background cache (dashboard/count_cache.py), never a scan of
        # cc_content on this request; the reads that remain are bounded by a short statement_timeout.
        counts = cached() if callable(cached) else None

        def work():
            with db._pool.connection() as conn:
                try:
                    conn.execute(f"SET LOCAL statement_timeout = '{getattr(db, 'REQUEST_TIMEOUT', '5s')}'")
                    return km.status(conn, km.get_ring(), org, counts=counts)
                finally:
                    conn.rollback()
        try:
            return await run_in_threadpool(work)
        except Exception as e:  # noqa: BLE001 - driver text can carry the DSN
            logger.warning("key management status failed: %s", type(e).__name__)
            return _bad(503, "key management status unavailable")

    @app.put(PATH)
    async def put_key_management(request: Request):
        org, err = _org_for(request)
        if err is not None:
            return err
        db, err = writable()
        if err is not None:
            return err
        body, err = await _json_body(request)
        if err is not None:
            return err
        provider = str(body.get("provider") or "").strip().lower()
        key_ref = str(body.get("key_ref") or "")
        cfg = {"region": body["region"]} if isinstance(body.get("region"), str) else {}

        def work():
            with db._pool.connection() as conn:
                r = km.configure(conn, km.get_ring(), org, provider=provider, key_ref=key_ref, config=cfg, actor=me())
                conn.commit()
                return r
        try:
            r = await run_in_threadpool(work)
        except km.KeyConfigError as e:
            await log("key_configure_refused", org, request, f"provider={provider[:8]}; code={e.code}")
            return refusal(e)
        except Exception as e:  # noqa: BLE001
            logger.warning("key management configure failed: %s", type(e).__name__)
            return _bad(503, "key configuration unavailable")
        await log("key_configure", org, request,
                  f"from={r.get('from')}; to={r['provider']}; key={str(r.get('key_ref', ''))[:200]}")
        return r

    @app.post(PATH + "/rotate")
    async def rotate_key(request: Request):
        org, err = _org_for(request)
        if err is not None:
            return err
        db, err = writable()
        if err is not None:
            return err
        body, err = await _json_body(request)
        if err is not None:
            body = {}
        try:
            limit = int(body.get("limit") or 1000)
        except (TypeError, ValueError):
            return _bad(400, "limit must be a number")
        key_ref, after = str(body.get("key_ref") or ""), str(body.get("after") or "")
        if len(after)>128:
            return _bad(400, "invalid rotation cursor")

        def work():
            from context_compiler import rls
            # Authorized org-admin operation: tenant roles cannot mutate immutable
            # history. Every rotation query still checks this explicit org owner.
            with rls.bypass(), db._pool.connection() as conn:
                r = km.rotate(conn, km.get_ring(), org, actor=me(), key_ref=key_ref, limit=limit, after=after)
                conn.commit()
                return r
        try:
            if audit is not None:
                await audit(me(), "key_rotate_attempt", org, request, "authorized envelope rotation")
            r = await run_in_threadpool(work)
        except km.KeyConfigError as e:
            await log("key_rotate_refused", org, request, f"code={e.code}")
            return refusal(e)
        except Exception as e:  # noqa: BLE001
            logger.warning("key rotation failed: %s", type(e).__name__)
            return _bad(503, "key rotation unavailable")
        await log("key_rotate", org, request,
                  f"version={r['key_version']}; rewrapped={r['rewrapped']}; failed={r['failed']}; more={r['more']}")
        return r

    def switch(name: str, fn: Callable[..., bool], action: str):
        async def handler(request: Request):
            org, err = _org_for(request)
            if err is not None:
                return err
            db, err = writable()
            if err is not None:
                return err

            def work():
                with db._pool.connection() as conn:
                    ok = fn(conn, km.get_ring(), org, me())
                    conn.commit()
                    return ok
            # the record comes first for a disable: no off switch without an audit row
            if action == "key_disable" and audit is not None:
                try:
                    await audit(me(), action, org, request, "requested")
                except Exception:  # noqa: BLE001
                    return _bad(503, "audit unavailable; the key was not disabled")
            try:
                ok = await run_in_threadpool(work)
            except Exception as e:  # noqa: BLE001
                logger.warning("key %s failed: %s", name, type(e).__name__)
                return _bad(503, "key switch unavailable")
            if not ok:
                return _bad(409, "this org has no key service key; nothing to " + name)
            if action != "key_disable":
                await log(action, org, request, "ok")
            return {"org_id": org, "status": "disabled" if name == "disable" else "active"}
        handler.__name__ = f"key_{name}"
        return handler

    app.post(PATH + "/disable")(switch("disable", km.disable, "key_disable"))
    app.post(PATH + "/enable")(switch("enable", km.enable, "key_enable"))
