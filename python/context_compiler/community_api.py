"""Community catalog: the thin host half (spec 2026-11-23). Rust (`cc_ext::community`, through `ext_core.op`) decides everything: index
validation, trust tier, revocation, the card's risk and state. This module only reads the environment, reads the installed rows and,
when ALL of these hold, fetches the remote index: `CC_EXTENSIONS_REMOTE` is on, `CC_COMMUNITY_INDEX_URL` is set, its host is in
`CC_COMMUNITY_INDEX_HOSTS`, and the Rust egress check passes. Anything else shows the bundled seed (offline-first).

- `GET /api/community/catalog?kind=&tier=&q=`: the cards, each with computed tier, permissions and risk, state (available,
  installed, update_available, incompatible, revoked), plus `offline`, `note`, the flags and the closed vocabularies.
- Install is NOT here: the UI posts the entry's manifest to `POST /api/extensions/install` (the same review, integrity checks,
  audit and lifecycle). `check_revoked` is the one hook that route calls."""
from __future__ import annotations

import json
import os
import time
from typing import Any, Callable, Mapping, Optional

from starlette.requests import Request

from context_compiler import ext_core as xc
from context_compiler.catalog_api import _bad
from context_compiler.ext_api import trusted_keys

URL_ENV = "CC_COMMUNITY_INDEX_URL"
HOSTS_ENV = "CC_COMMUNITY_INDEX_HOSTS"
KEYS_ENV = "CC_COMMUNITY_REGISTRY_KEYS"
TTL_S = 3600
FETCH_TIMEOUT_S = 5.0
MAX_INDEX_BYTES = 2 * 1024 * 1024
NOTES = {
    "": "",
    "remote_off": "Showing the bundled catalog. Turn on remote extensions and set a community index URL to also fetch the public one.",
    "no_url": "Showing the bundled catalog. No community index URL is set.",
    "host_not_allowed": "Showing the bundled catalog. The community index host is not in the egress allowlist or was refused.",
    "fetch_failed": "Showing the bundled catalog. The community index could not be fetched.",
    "remote_rejected": "Showing the bundled catalog. The community index was refused (invalid or its signature did not verify).",
}
_cache: dict = {"at": 0.0, "key": "", "index": None, "revoked": []}


def registry_keys(env: Optional[Mapping[str, str]] = None) -> dict:
    """`key_id=public_key_hex,...`: the registry keys this install trusts to sign an index."""
    out = {}
    for part in str((env if env is not None else os.environ).get(KEYS_ENV, "")).split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() and v.strip():
                out[k.strip()] = v.strip()
    return out


def _hosts(env: Mapping[str, str]) -> list:
    return [h.strip() for h in str(env.get(HOSTS_ENV, "")).split(",") if h.strip()]


def _fetch(env: Mapping[str, str], shared: bool, call: Callable, now: float) -> tuple:
    """(index or None, reason). The reason is a key of NOTES; "" means a remote index is in hand."""
    if not xc.flags(env, shared).get("extensions_remote"):
        return None, "remote_off"
    url = str(env.get(URL_ENV, "")).strip()
    if not url:
        return None, "no_url"
    if not xc.op("remote_egress", {"hosts": _hosts(env), "url": url, "shared": shared}).get("ok"):
        return None, "host_not_allowed"
    key = url
    if _cache["index"] is not None and _cache["key"] == key and now - _cache["at"] < TTL_S:
        return _cache["index"], ""
    status, text, _ms = call("GET", url, {}, "", FETCH_TIMEOUT_S, max_bytes=MAX_INDEX_BYTES + 1)
    if status != 200 or len(text) > MAX_INDEX_BYTES:
        return None, "fetch_failed"
    try:
        idx = json.loads(text)
    except ValueError:
        return None, "remote_rejected"
    return idx, ""


def build_catalog(installed: list, flt: dict, *, env: Optional[Mapping[str, str]] = None, shared: Optional[bool] = None,
                  call: Optional[Callable] = None, now: Optional[float] = None) -> dict:
    """The catalog answer: Rust's `community_catalog` over the remote index when one is in hand and accepted, else the seed."""
    env = os.environ if env is None else env
    sh = xc.shared_mode() if shared is None else bool(shared)
    t = time.time() if now is None else now
    reg, trusted = registry_keys(env), trusted_keys(dict(env))
    common = {"registry_keys": reg, "trusted": trusted, "installed": installed, "filter": flt}
    remote, reason = _fetch(env, sh, call or xc.http_call, t)
    out = None
    if remote is not None:
        cat = xc.op("community_catalog", {"index": remote, "source": "remote", **common})
        if cat["problems"] or cat["index_signature"] == "invalid":
            reason = "remote_rejected"
        else:
            out = cat
            _cache.update(at=_cache["at"] if _cache["index"] is remote else t, key=str(env.get(URL_ENV, "")).strip(), index=remote,
                          revoked=(remote.get("revoked") or []) if cat["index_trusted"] else [])
    if out is None:
        out = xc.op("community_catalog", {"index": xc.op("community_seed"), "source": "bundled", "extra_revoked": _cache["revoked"], **common})
    out.update({"offline": out["source"] == "bundled", "note": NOTES.get(reason if out["source"] == "bundled" else "", ""),
                "offline_reason": reason if out["source"] == "bundled" else "", "flags": xc.flags(env, sh), "schema": xc.op("community_schema")})
    return out


def check_revoked(extension_id: str, version: str, content_hash: str) -> dict:
    """`{revoked, reason?, at?}` against the seed's list and the last trusted remote list. Used by the install route."""
    seed = xc.op("community_seed")
    return xc.op("community_revoked", {"revoked": list(seed.get("revoked") or []) + list(_cache["revoked"]), "id": extension_id,
                                       "version": version, "content_hash": content_hash})


def register_routes(app: Any, get_db: Callable[[], Any]) -> None:
    from fastapi.responses import JSONResponse
    from context_compiler import ext_store as xs

    @app.get("/api/community/catalog")
    def get_catalog(request: Request):
        q = request.query_params
        sch = xc.op("community_schema")
        kind, tier, text = q.get("kind", ""), q.get("tier", ""), q.get("q", "").strip()
        if kind and kind not in {k["id"] for k in sch["kinds"]}:
            return _bad(422, "unknown kind")
        if tier and tier not in {t["id"] for t in sch["tiers"]}:
            return _bad(422, "unknown tier")
        if len(text) > 100:
            return _bad(422, "search text is at most 100 characters")
        installed: list = []
        db = get_db()
        if db is not None and hasattr(db, "extension_connection"):
            try:
                with db.extension_connection() as c:
                    installed = [{"id": i["extension_id"], "version": i["version"], "content_hash": i["content_hash"], "status": i["status"]}
                                 for i in xs.list_installs(c)]
                    c.rollback()
            except Exception:
                installed = []
        return JSONResponse(build_catalog(installed, {"kind": kind, "tier": tier, "q": text}))
