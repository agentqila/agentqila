"""Routing and clients (Connect > Routing, docs/handoff/routing-page). Registered by dashboard/server.py with one call.

- `GET /api/connect/routing` (read, org scope): the effective client profiles (the table the Rust core holds, through
  `client_profiles.effective`, the same call `cc config show` uses), whether each comes from the built-in table or the
  operator's `CC_CLIENTS_FILE`, recent requests per profile (the proxy's own ring of recent requests, resolved to a
  profile by the core's `clients_resolve`), and the upstream routing the proxy reports in /__cc_status (`upstreams`,
  absent when routed mode is off). Read-only: nothing here changes a setting.

This module interprets no profile field: it copies them, drops anything credential-shaped (`safe_text`, `safe_host`)
and counts. The proxy status is read server side (CC_PROXY_URL, as the Sources route does), never from the browser.
The answer is install-wide and cached CACHE_S seconds. A table that cannot be read answers {available: false, reason}.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
import urllib.parse
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool

from context_compiler import client_profiles

logger = logging.getLogger("context_compiler.dashboard.routing_api")

ROUTES = (("GET", "/api/connect/routing"),)
CACHE_S = 15
BUILT_IN = ("claude_code", "codex", "embedded_sdk")  # cc_policy::clients::Table::builtin order
_HOST = re.compile(r"^[A-Za-z0-9.\-]{1,253}(:[0-9]{1,5})?$|^\[[0-9A-Fa-f:.]{2,45}\](:[0-9]{1,5})?$")
_TEXT = re.compile(r"^[A-Za-z0-9_.:/\-]{0,80}$")
_SECRETISH = re.compile(r"((?<![A-Za-z])sk-|key-|bearer|token|secret|passw|ghp_|xox[abp]-|AKIA|ccwt_)", re.IGNORECASE)

_lock = threading.Lock()
_cache: dict = {}


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def safe_host(h: Any) -> Optional[str]:
    """A host[:port] as shown; anything with userinfo, a path, a query or an odd character is dropped (None)."""
    s = str(h or "").strip()
    return s if s and _HOST.match(s) and not _SECRETISH.search(s) else None


def safe_text(v: Any) -> Optional[str]:
    """A short identifier-like value (an id, a mode, a `ref:<name>` reference); credential-shaped or odd text is None."""
    if v is None:
        return None
    s = str(v)
    if not _TEXT.match(s) or _SECRETISH.search(s) or re.search(r"[A-Za-z0-9]{32,}", s):
        return None
    return s


def safe_ref(v: Any) -> Optional[str]:
    """An upstream id or auth reference: `safe_text`, and never path-like (a leading '/' or more than one '/')."""
    s = safe_text(v)
    if s is None or s.startswith("/") or s.count("/") > 1:
        return None
    return s


def file_label(path: Any) -> Optional[str]:
    """The base name of a configured file (either separator); a secret-looking name reads '(file)'; unset: None."""
    p = str(path or "").strip()
    if not p:
        return None
    return safe_text(re.split(r"[\\/]", p)[-1]) or "(file)"


def _list(v: Any, n: int = 16) -> list:
    return [t for t in (safe_text(x) for x in (v or [])[:n]) if t is not None] if isinstance(v, list) else []


def read_status(env: Any) -> Optional[dict]:
    """The proxy's /__cc_status (dict), or None when it does not answer. One second, server side."""
    from context_compiler import connect_api
    from context_compiler.sources_api import _http_json
    base = connect_api._own_proxy_url(dict(env))
    if not base:
        return None
    code, body = _http_json(base, "/__cc_status", 1.0)
    return body if code == 200 and isinstance(body, dict) else None


_PROTECTION_VALUES = {"privacy_mode": ("standard", "encrypted", "sealed"), "content_storage": ("on", "off"),
                      "debug_logs": ("on", "off"), "workflow_capture": ("off", "metadata", "content")}


def _protection(v: Any) -> dict:
    """A profile's protection object (or the core's computed levels) with only the known fields and values from
    their closed lists; a missing or unknown one reads None (inherit)."""
    v = v if isinstance(v, dict) else {}
    return {k: (v.get(k) if v.get(k) in ok else None) for k, ok in _PROTECTION_VALUES.items()}


def _profile(p: dict, source: str) -> dict:
    tools, mcp, agents = p.get("tools") or {}, p.get("mcp") or {}, p.get("agents") or {}
    m = p.get("match") or {}
    return {
        "id": safe_text(p.get("id")), "source": source, "level": safe_text(p.get("level")),
        "content_storage": p.get("content_storage") if isinstance(p.get("content_storage"), bool) else None,
        "debug_logs": p.get("debug_logs") if isinstance(p.get("debug_logs"), bool) else None,
        "protection": _protection(p.get("protection")), "protection_levels": _protection(p.get("protection_levels")),
        "prompt_scoring": safe_text(p.get("prompt_scoring")),
        "tools": {"mode": safe_text(tools.get("mode")), "additional_tools": safe_text(tools.get("additional_tools")),
                  "allow": len(tools.get("allow") or [])},
        "mcp": {"mode": safe_text(mcp.get("mode")), "servers": len(mcp.get("servers") or [])},
        "agents": {"reach": safe_text(agents.get("reach")), "max_depth": agents.get("max_depth")
                   if isinstance(agents.get("max_depth"), int) else None,
                   "peers": safe_text((agents.get("peers") or {}).get("reach"))},
        "upstream": safe_ref(p.get("upstream")), "auth": safe_ref(p.get("auth")),
        "unknown_items": p.get("unknown_items_effective") if p.get("unknown_items_effective") in ("refuse", "scan_and_forward") else None,
        "match": {"routes": _list(m.get("routes")), "user_agent": _list(m.get("user_agent"))},
    }


_TOKEN = re.compile(r"^[a-z0-9_]{1,40}$")
_VERSION = re.compile(r"^[0-9][0-9.]{0,19}$")


def _unknown_items(st: Optional[dict]) -> Optional[dict]:
    """The proxy's /__cc_status.unknown_items (decision W20), re-checked: type tokens, client ids, versions, actions,
    counts and times only (anything else is dropped). None when the proxy status is unknown or has no such block."""
    u = (st or {}).get("unknown_items")
    if not isinstance(u, dict):
        return None
    tok = lambda v: v if isinstance(v, str) and _TOKEN.match(v) else None  # noqa: E731
    ver = lambda v: v if isinstance(v, str) and _VERSION.match(v) else None  # noqa: E731
    num = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) else None  # noqa: E731
    items = [{"type": tok(r.get("type")), "direction": r.get("direction") if r.get("direction") in ("request", "reply") else None,
              "action": r.get("action") if r.get("action") in ("forwarded", "refused", "withheld") else None,
              "client": tok(r.get("client")), "client_version": ver(r.get("client_version")),
              "count": num(r.get("count")), "last_seen": num(r.get("last_seen"))}
             for r in (u.get("items") or [])[:200] if isinstance(r, dict) and tok(r.get("type"))]
    versions = [{"client": tok(r.get("client")), "client_version": ver(r.get("client_version")), "first_seen": num(r.get("first_seen"))}
                for r in (u.get("versions") or [])[:200] if isinstance(r, dict) and tok(r.get("client")) and ver(r.get("client_version"))]
    return {"kill_switch": u.get("kill_switch") is True, "items": items, "versions": versions}


def _activity(ring: Optional[list]) -> Optional[dict]:
    """{profile id: {recent, last_seen}} over the proxy's ring of recent requests; None when the ring is unknown."""
    if ring is None:
        return None
    out: dict = {}
    for e in ring:
        if not isinstance(e, dict) or not isinstance(e.get("ts"), (int, float)):
            continue
        route = str(e.get("route") or "").split("?", 1)[0].rstrip("/") or "/"
        try:
            r = client_profiles.resolve(route, str(e.get("client") or "").lower())
            cid = "default" if r.get("matched_by") == "default" else (r.get("client") or "default")
        except Exception:  # noqa: BLE001
            continue
        a = out.setdefault(cid, {"recent": 0, "last_seen": None})
        a["recent"] += 1
        a["last_seen"] = max(a["last_seen"] or 0.0, float(e["ts"]))
    return out


def build(env: Any, status: Optional[dict], mode: str = "local", db_last: Optional[dict] = None) -> dict:
    """The route's answer from the effective table, the proxy status (None: not answering) and the environment."""
    try:
        eff = client_profiles.effective()
        builtin = client_profiles.builtin_digest()
        audit = client_profiles.last_audit()
    except Exception as e:  # noqa: BLE001 - a fixed reason, never the error text
        logger.warning("routing: client table not read: %s", type(e).__name__)
        return {"available": False, "reason": "client_table_unreadable"}
    st = status if isinstance(status, dict) else None
    path = (env.get("CC_CLIENTS_FILE") or "").strip() or (client_profiles.clients_path() or "")  # env, else the managed file
    from_file = eff.get("digest") != builtin
    ring = st.get("recent_clients") if st is not None and isinstance(st.get("recent_clients"), list) else None
    if st is not None and ring is None:
        ring = []
    act = _activity(ring)

    def src(cid: str) -> str:
        if not from_file:
            return "built_in"
        return "built_in_and_file" if cid in BUILT_IN else "file"

    clients = []
    labels = client_profiles.builtin_labels()
    table = eff.get("clients") or {}
    for cid in sorted(table, key=lambda k: (k not in BUILT_IN, BUILT_IN.index(k) if k in BUILT_IN else 0, k)):
        row = _profile(table[cid], src(cid))
        row["label"] = labels.get(cid)  # display name of a built-in (from the core), None for a file profile
        row["activity"] = None if act is None else act.get(cid, {"recent": 0, "last_seen": None})
        row["last_recorded"] = (db_last or {}).get(cid)
        clients.append(row)
    op_default = bool(eff.get("operator_default"))
    d = _profile(eff.get("default_client") or {}, "file" if op_default else "built_in")
    d.update(id="default", applies=op_default,
             activity=None if act is None else act.get("default", {"recent": 0, "last_seen": None}))
    d["last_recorded"] = (db_last or {}).get("default")
    clients.append(d)

    proxy_digest = ((st or {}).get("clients") or {}).get("digest") if st is not None else None
    up = st.get("upstreams") if st is not None else None
    if st is None:
        routing: dict = {"mode": "unknown"}
    elif isinstance(up, dict):
        rows = [{"id": safe_text(r.get("id")), "family": safe_text(r.get("family")), "host": safe_host(r.get("host")),
                 "enabled": r.get("enabled") if isinstance(r.get("enabled"), bool) else None,
                 "circuit": safe_text(r.get("circuit")), "last_error_class": safe_text(r.get("last_error_class")),
                 "refusal": safe_text(r.get("refusal"))}
                for r in (up.get("upstreams") or []) if isinstance(r, dict)]
        rr = up.get("upstream_rows_refused") if isinstance(up.get("upstream_rows_refused"), dict) else {}
        reasons = {k: int(v) for k, v in (rr.get("reasons") or {}).items() if safe_text(k) and isinstance(v, int)}
        ver = up.get("version") if isinstance(up.get("version"), str) and re.fullmatch(r"sha256:[0-9a-f]{64}", up["version"]) else None
        routing = {"mode": "routed", "ok": up.get("ok") if isinstance(up.get("ok"), bool) else None,
                   "version": ver, "source": up.get("source") if up.get("source") in ("env", "managed") else None,
                   "issues": _list(up.get("issues")), "upstreams": rows,
                   "refused": {"count": int(rr.get("count") or 0), "reasons": reasons}}
    else:
        routing = {"mode": "single"}
    if routing["mode"] != "routed":
        raw = (env.get("CC_UPSTREAM") or "https://api.anthropic.com").strip()
        try:
            host = safe_host(urllib.parse.urlsplit(raw).netloc.rsplit("@", 1)[-1])
        except ValueError:
            host = None
        routing["single"] = {"host": host, "from": "dashboard_environment"}
    routing["codex_routed"] = True if routing["mode"] == "routed" else (False if routing["mode"] == "single" else None)
    return {
        "available": True, "at": round(time.time(), 3), "mode": mode,
        "proxy": {"reachable": st is not None},
        "table": {"file_configured": bool(path), "file_name": file_label(path),
                  "from_file": from_file, "digest": safe_text(eff.get("digest")),
                  "matches_proxy": None if not proxy_digest else proxy_digest == eff.get("digest"),
                  "last_audit": ({"ok": bool(audit.get("ok")),
                                  "issues": _list([i.get("code") for i in audit.get("issues", []) if isinstance(i, dict)])}
                                 if isinstance(audit, dict) else None)},
        "default_applied": op_default, "clients": clients,
        "activity_window": None if ring is None else {"requests": len(ring)}, "routing": routing,
        "unknown_items": _unknown_items(st),
    }


def _last_recorded(db: Any, mode: str) -> Optional[dict]:
    """{client: epoch seconds of the newest recorded run activity}: the database's answer when the proxy's own ring is
    unavailable. Single-user (local) installs only: a shared install's runs belong to many workspaces. None: unknown."""
    if mode != "local" or db is None or not hasattr(db, "_pool"):
        return None
    try:
        with db._pool.connection() as conn:
            try:
                rows = conn.execute("SELECT client, EXTRACT(EPOCH FROM MAX(ended_at)) FROM cc_runs GROUP BY client").fetchall()
            finally:
                conn.rollback()
    except Exception as e:  # noqa: BLE001 - a fixed note, never driver text
        logger.warning("routing: last recorded activity not read: %s", type(e).__name__)
        return None
    return {str(c): round(float(t), 3) for c, t in rows if c and t is not None}


def register_routes(app: Any, clock: Callable[[], float] = time.monotonic, get_db: Optional[Callable[[], Any]] = None) -> None:
    def mode() -> str:
        return getattr(app.state, "install_mode", "local")

    @app.get("/api/connect/routing")
    async def connect_routing():
        def answer() -> dict:
            key = mode()
            now = clock()
            with _lock:
                hit = _cache.get(key)
                if hit is not None and now - hit[0] < CACHE_S:
                    return hit[1]
            client_profiles.reload_if_changed()
            out = build(os.environ, read_status(os.environ), key, _last_recorded(get_db() if get_db else None, key))
            with _lock:
                _cache[key] = (now, out)
            return out

        return await run_in_threadpool(answer)
