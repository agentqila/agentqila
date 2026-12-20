"""Provider keys for the connect flow: GET /api/connect/provider-keys, PUT / DELETE /api/connect/provider-keys/{family}
(config permission, org scope). Registered by dashboard/server.py with one call. A key is accepted on PUT, sealed and
stored; no response and no audit row ever holds it (the audit detail is {family, hint}). The audit row is written FIRST:
if it cannot be written the key is not stored (503)."""
from __future__ import annotations

import json
import logging
from typing import Any, Callable

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import provider_keys as pk

logger = logging.getLogger("context_compiler.provider_keys_api")

ROUTES = (("GET", "/api/connect/provider-keys"), ("PUT", "/api/connect/provider-keys/{family}"),
          ("DELETE", "/api/connect/provider-keys/{family}"), ("POST", "/api/connect/provider-keys/check"))


def fetch_proxy_status() -> Any:
    """The proxy's /__cc_status through the Connect page's reader, or None when it does not answer."""
    from context_compiler import connect_api
    return connect_api.fetch_status(timeout=1.0)


MODES = ("auto", "on", "off")
FAMILY_STATES = ("set", "unset", "unreadable")


def _proxy_entry(replica: str, sk: Any) -> Any:
    """One `proxies` entry from a published `stored_keys` object, rebuilt from fixed words only (an unexpected value
    reads as `unknown`, an unexpected family is dropped), so nothing else a row might carry can reach the answer."""
    if not isinstance(sk, dict):
        return None
    fams_in = sk.get("families") if isinstance(sk.get("families"), dict) else {}
    fams = {f["id"]: (fams_in.get(f["id"]) if fams_in.get(f["id"]) in FAMILY_STATES else "unknown")
            for f in pk.families() if f["id"] in fams_in}
    reason = sk.get("reason")
    mode = sk.get("mode")
    mode = mode if mode in MODES else "auto"  # a missing or unknown mode reads as auto (an older proxy had no mode)
    own_in = sk.get("own_keys") if isinstance(sk.get("own_keys"), dict) else {}
    own = {f: own_in[f] for f in fams if isinstance(own_in.get(f), bool)}  # absent: an older proxy did not say
    in_use = {f: (_in_use(mode, fams[f] == "set", own[f]) if f in own else "unknown") for f in fams}
    return {"replica": str(replica)[:120], "mode": mode, "live": True,
            "readable": bool(sk.get("readable")), "reason": reason[:200] if isinstance(reason, str) else None,
            "families": fams, "own_keys": own, "in_use": in_use}


IN_USE = ("stored", "env", "none", "row")


def _in_use(mode: str, stored_set: bool, own_key: bool) -> str:
    """Which key this proxy sends for a family (no row credential): the Rust rule over its mode, whether it can open a
    stored key and whether it has its own key. A word only; anything unexpected reads `unknown`."""
    from context_compiler import _core
    try:
        w = _core.provider_key_pick_source_mode(mode, False, bool(stored_set), bool(own_key))
    except Exception:  # noqa: BLE001 - a stale core: unknown, never an error
        return "unknown"
    return w if w in IN_USE else "unknown"


def proxies_from(rows: Any, status: Any) -> list:
    """`proxies` for GET /api/connect/provider-keys: the live replica rows that carry stored-key state (heartbeat
    within scale.LIVE_S; stale rows are not listed); when there are none (local mode, one proxy, column missing), one
    entry `local` from the proxy status the dashboard reads; [] when nothing is known. Never raises."""
    from context_compiler import scale
    out = []
    try:
        for r in rows or []:
            age = r.get("age_s") if isinstance(r, dict) else None
            if age is None or not (0 <= float(age) <= scale.LIVE_S + 0.5):
                continue
            e = _proxy_entry(r.get("replica"), r.get("stored_keys"))
            if e:
                out.append(e)
        if not out and isinstance(status, dict):
            e = _proxy_entry("local", status.get("stored_keys"))
            if e:
                out.append(e)
    except Exception:  # noqa: BLE001
        return out
    return out


def can_read_from(proxies: list) -> Any:
    """False if any listed proxy in mode `auto` or `on` cannot read stored keys at all or has a saved key it cannot
    open (another unlock key, or a damaged value); proxies in mode `off` are ignored (they chose not to read). None
    when nothing is known (no proxies, or only `off` ones); else True."""
    counted = [p for p in proxies or [] if p.get("mode") != "off"]
    if not counted:
        return None
    if any(not p.get("readable") or "unreadable" in (p.get("families") or {}).values() for p in counted):
        return False
    return True


def proxy_can_read(proxies: Any = None) -> Any:
    """True/False/None as can_read_from, over `proxies` (GET's list) or, when not given, the one proxy status this
    dashboard reads. Never raises."""
    try:
        if proxies is None:
            proxies = proxies_from(None, fetch_proxy_status())
        return can_read_from(proxies)
    except Exception:  # noqa: BLE001
        return None


def register_routes(app: Any, get_db: Callable[[], Any], audit: Callable[..., Any],
                    shared: Callable[[], bool] = lambda: False) -> None:
    def _shared() -> bool:
        try:
            return bool(shared())
        except Exception:  # noqa: BLE001
            return False

    def writable() -> bool:
        db = get_db()
        return bool(db) and not getattr(db, "read_only", False)

    def answer() -> dict:
        db = get_db()
        try:
            fams = db.provider_keys_status() if db is not None and hasattr(db, "provider_keys_status") else pk.status(None)
        except Exception as e:  # noqa: BLE001 - a fixed note, never driver text
            logger.warning("provider keys not read: %s", type(e).__name__)
            fams = pk.status(None)
        return {"families": fams, "can_store": pk.why_not(writable()) is None, "why_not": pk.why_not(writable())}

    def one(family: str) -> dict:
        return next(f for f in answer()["families"] if f["family"] == family)

    def err(code: int, msg: str, reason: str) -> JSONResponse:
        return JSONResponse(status_code=code, content={"error": msg, "reason": reason})

    def known(family: str) -> bool:
        return family in {f["id"] for f in pk.families()}

    @app.get("/api/connect/provider-keys")
    async def get_provider_keys():
        def build() -> dict:
            rows = None
            db = get_db()
            try:
                if db is not None and hasattr(db, "provider_keys_proxies"):
                    rows = db.provider_keys_proxies()
            except Exception as e:  # noqa: BLE001 - unknown, never an error
                logger.warning("proxy stored-key state not read: %s", type(e).__name__)
            proxies = proxies_from(rows, None)
            if not proxies:  # no live replica row carries the state: the one proxy this dashboard reads
                try:
                    proxies = proxies_from(None, fetch_proxy_status())
                except Exception:  # noqa: BLE001
                    proxies = []
                if proxies and _shared():
                    # shared mode, yet no live replica row carries the state: the proxies are not reporting, so this
                    # is only the one proxy this dashboard reads; the page says so instead of a plain `local`
                    proxies = [{**p, "fallback": True} for p in proxies]
            return {**answer(), "proxies": proxies, "proxy_can_read": proxy_can_read(proxies)}
        return await run_in_threadpool(build)

    @app.put("/api/connect/provider-keys/{family}")
    async def put_provider_key(family: str, request: Request):
        try:
            body = await request.json()
        except Exception:
            return err(400, 'send {"key": "..."}', "bad_body")
        if not isinstance(body, dict) or not isinstance(body.get("key"), str) or len(body["key"]) > 2_000:
            return err(400, 'send {"key": "..."} (at most 2 kB)', "bad_body")
        if not writable():
            return err(503, "no writable database: a key cannot be stored", "no_database")
        import os
        from context_compiler import _core
        ok, res = _core.provider_key_normalize(family, body["key"])  # refuse a bad key before anything is sealed
        if not ok:
            return err(422, res, res)
        try:
            _core.provider_key_seal(family, res, (os.environ.get("CC_ENCRYPTION_KEY") or "").strip() or None)
        except ValueError:
            return err(409, "set CC_ENCRYPTION_KEY (64 hex characters) before storing a provider key", "encryption_key_missing")
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")
        try:
            await audit(actor, "provider_key_set", family, request,
                        detail=json.dumps({"family": family, "hint": _core.provider_key_hint(res)}, sort_keys=True))
        except Exception:
            return err(503, "the change could not be audit-logged, so it was not applied", "audit_failed")
        try:
            await run_in_threadpool(lambda: get_db().provider_key_save(family, res, actor))
        except Exception as e:  # noqa: BLE001
            logger.warning("provider key not stored: %s", type(e).__name__)
            return err(503, "the key could not be stored", "store_failed")
        return await run_in_threadpool(lambda: one(family))

    @app.post("/api/connect/provider-keys/check")
    async def check_provider_key(request: Request):
        """One read-only authenticated call with a typed key, or the stored one. No audit row; the key is never echoed."""
        try:
            body = await request.json()
        except Exception:
            return err(400, 'send {"family": "...", "key": "..."}', "bad_body")
        if not isinstance(body, dict) or not isinstance(body.get("family"), str) \
                or not (body.get("key") is None or isinstance(body.get("key"), str)) or len(body.get("key") or "") > 2_000:
            return err(400, 'send {"family": "...", "key": "..."} (key optional, at most 2 kB)', "bad_body")
        family = body["family"]
        if not known(family):
            return err(422, "Unknown provider family.", "Unknown provider family.")
        key = body.get("key")
        if key:
            from context_compiler import _core
            ok, res = _core.provider_key_normalize(family, key)
            if not ok:
                return err(422, res, res)
            key = res
        else:
            db = get_db()
            try:
                key = await run_in_threadpool(lambda: db.provider_key_open(family)) if db is not None else None
            except Exception as e:  # noqa: BLE001
                logger.warning("stored provider key not read: %s", type(e).__name__)
                key = None
            if not key:
                return err(404, "No key is stored for this provider; paste one to check it.", "no_key")
        from context_compiler import provider_key_check
        return await run_in_threadpool(lambda: provider_key_check.check(family, key))

    @app.delete("/api/connect/provider-keys/{family}")
    async def delete_provider_key(family: str, request: Request):
        if not writable():
            return err(503, "no writable database: a key cannot be removed", "no_database")
        if not known(family):
            return err(422, "Unknown provider family.", "Unknown provider family.")
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")
        try:
            await audit(actor, "provider_key_clear", family, request, detail=json.dumps({"family": family}, sort_keys=True))
        except Exception:
            return err(503, "the change could not be audit-logged, so it was not applied", "audit_failed")
        try:
            await run_in_threadpool(lambda: get_db().provider_key_clear(family, actor))
        except Exception as e:  # noqa: BLE001
            logger.warning("provider key not removed: %s", type(e).__name__)
            return err(503, "the key could not be removed", "store_failed")
        return await run_in_threadpool(lambda: one(family))
