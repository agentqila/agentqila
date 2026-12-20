"""Data sources route (plan docs/superpowers/plans/2026-11-05-sources-and-path.md). Registered by dashboard/server.py
with one call (register_routes); the route is in ROUTE_PERMISSIONS (`read`) and ROUTE_SCOPES (`workspace`).

- `GET /api/sources` (read): the state of each place data comes from (proxy, embedded SDK, MCP gateway, A2A gateway,
  OpenTelemetry export, debug mode), the warnings, and the header chip (colour, label, why and since when).

This module only gathers facts: the proxy's /__cc_live, /__cc_ready and /__cc_status (server side, at CC_PROXY_URL as
the Connect route does), the newest usage row and the last five minutes of requests, the embedded hosts of the
workspace, the workspace's placement, the gateways' call counts. What the facts mean (states, warnings, the chip,
silent-after limits) is decided by the Rust core (`_core.sources_verdict`, cc-scale `sources`). A source that cannot be
read yields an unknown fact, never a failure: the verdict then says `not_configured` (never `down`).

Content-free: counts, times, versions, language names and fixed codes. No host id, principal, URL or token.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import _core

logger = logging.getLogger("context_compiler.sources_api")

ROUTES = (("GET", "/api/sources"),)
#: Environment names of the silent-after settings (seconds); the Rust core clamps them and supplies the defaults.
SETTING_ENV = {"proxy_silent_s": "CC_SOURCES_PROXY_SILENT_S", "embedded_silent_s": "CC_SOURCES_EMBEDDED_SILENT_S",
               "gateway_silent_s": "CC_SOURCES_GATEWAY_SILENT_S"}
WINDOW_S = 24 * 3600
RATE_WINDOW_S = 300


def settings_from_env(env: Any) -> dict:
    """The silent-after settings the operator set (a number of seconds); anything else is left out (the default)."""
    out: dict = {}
    for key, name in SETTING_ENV.items():
        raw = (env.get(name) or "").strip()
        try:
            if raw:
                out[key] = float(raw)
        except ValueError:
            pass
    return out


def _http_json(base: str, path: str, timeout: float) -> tuple:
    """(status code, JSON body or None) of a GET on the proxy; (None, None) when it does not answer."""
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(base + path, timeout=timeout) as r:  # noqa: S310 - the operator's own proxy
            body = r.read(2_000_000)
            code = r.status
    except urllib.error.HTTPError as e:
        try:
            body = e.read(2_000_000)
        except Exception:  # noqa: BLE001
            body = b""
        code = e.code
    except Exception:  # noqa: BLE001
        return None, None
    try:
        d = json.loads(body) if body else None
    except ValueError:
        d = None
    return code, d if isinstance(d, dict) else None


def probe_proxy(env: Any, timeout: float = 1.0) -> dict:
    """{reachable, live, ready, ready_checks, status}: the proxy at CC_PROXY_URL (the IPv4 loopback default)."""
    from context_compiler import connect_api
    base = connect_api._own_proxy_url(dict(env))
    out: dict = {"reachable": False, "live": None, "ready": None, "ready_checks": [], "status": None}
    if not base:
        return out
    live, _ = _http_json(base, "/__cc_live", timeout)
    if live is None:
        return out
    out["reachable"], out["live"] = True, live == 200
    code, body = _http_json(base, "/__cc_ready", timeout)
    if code is not None:
        out["ready"] = code == 200
        checks = (body or {}).get("checks")
        out["ready_checks"] = [str(c)[:40] for c in checks][:6] if isinstance(checks, list) else []
    _, st = _http_json(base, "/__cc_status", timeout)
    out["status"] = st
    return out


class _Reader:
    """Fact queries on one connection each. A failed query rolls back and answers None (an unknown fact)."""

    def __init__(self, db: Any, mode: str, workspace: str):
        self.db, self.mode, self.ws = db, mode, workspace
        self.ok = db is not None and hasattr(db, "_pool")

    def _run(self, sql: str, params: Any = (), one: bool = True):
        if not self.ok:
            return None
        try:
            with self.db._pool.connection() as conn:
                try:
                    cur = conn.execute(sql, params)
                    return cur.fetchone() if one else cur.fetchall()
                finally:
                    conn.rollback()
        except Exception as e:  # noqa: BLE001 - a fixed note, never driver text
            logger.warning("sources fact not read: %s", type(e).__name__)
            return None

    def _scope(self, col: str = "run_id") -> tuple:
        """(SQL, params) keeping a usage or run row to this workspace's runs (shared mode); none in local mode."""
        if self.mode != "shared":
            return "", ()
        return f" AND {col} IN (SELECT run_id FROM cc_run_workspaces WHERE workspace_id = %s)", (self.ws,)

    def last_usage(self) -> tuple:
        """(epoch of the newest usage row or None, usage rows in the last five minutes or None, any row ever)."""
        sc, p = self._scope()
        newest = self._run("SELECT EXTRACT(EPOCH FROM created_at)::float8 FROM cc_llm_usage WHERE TRUE" + sc
                           + " ORDER BY created_at DESC LIMIT 1", p)
        if newest is None and not self.ok:
            return None, None, False
        recent = self._run("SELECT COUNT(*) FROM cc_llm_usage WHERE created_at >= NOW() - make_interval(secs => %s)" + sc,
                           (RATE_WINDOW_S, *p))
        return (float(newest[0]) if newest else None, int(recent[0]) if recent else None, bool(newest))

    def embedded_hosts(self) -> Optional[dict]:
        rows = self._run("SELECT sdk_language, sdk_version, EXTRACT(EPOCH FROM last_seen)::float8 FROM cc_runtime_hosts "
                         "WHERE workspace_id = %s", (self.ws,), one=False)
        if rows is None:
            return None
        now = time.time()
        recent = [r for r in rows if now - float(r[2]) <= WINDOW_S]
        return {"hosts_ever": len(rows), "hosts_24h": len(recent),
                "languages": sorted({str(r[0]) for r in recent}), "sdk_versions": sorted({str(r[1]) for r in recent if r[1]})[:8],
                "last_upload_at": max((float(r[2]) for r in rows), default=None)}

    def embedded_calls(self) -> Optional[int]:
        sc, p = self._scope("u.run_id")
        r = self._run("SELECT COUNT(*) FROM cc_llm_usage u JOIN cc_runs k ON k.run_id = u.run_id "
                      "WHERE k.path IN ('embedded', 'hybrid') AND u.created_at >= NOW() - make_interval(secs => %s)" + sc,
                      (WINDOW_S, *p))
        return None if r is None else int(r[0])

    def mcp_calls(self) -> tuple:
        r = self._run("SELECT COALESCE(SUM(count) FILTER (WHERE minute >= NOW() - make_interval(secs => %s)), 0), "
                      "EXTRACT(EPOCH FROM MAX(minute))::float8 FROM cc_tool_access_minutes WHERE workspace_id = %s",
                      (WINDOW_S, self.ws))
        return (None, None) if r is None else (int(r[0]), float(r[1]) if r[1] is not None else None)

    def a2a_calls(self) -> tuple:
        r = self._run("SELECT COUNT(*) FILTER (WHERE created_at >= NOW() - make_interval(secs => %s)), "
                      "EXTRACT(EPOCH FROM MAX(created_at))::float8 FROM cc_a2a_tasks WHERE workspace_id = %s",
                      (WINDOW_S, self.ws))
        return (None, None) if r is None else (int(r[0]), float(r[1]) if r[1] is not None else None)

    def paths_last(self) -> dict:
        """{path: epoch of its newest run activity} for runs that carry a path (NULL runs are not recorded)."""
        sc, p = self._scope("k.run_id")
        rows = self._run("SELECT k.path, EXTRACT(EPOCH FROM MAX(k.ended_at))::float8 FROM cc_runs k WHERE k.path IS NOT NULL"
                         + sc + " GROUP BY k.path", p, one=False)
        return {str(a): float(b) for a, b in (rows or ()) if b is not None}

    def replicas(self) -> Optional[tuple]:
        """(live replicas, ready among them) from the platform tables; shared mode only."""
        if self.mode != "shared" or not hasattr(self.db, "query_dataplane"):
            return None
        try:
            d = self.db.query_dataplane()
        except Exception as e:  # noqa: BLE001
            logger.warning("sources replicas not read: %s", type(e).__name__)
            return None
        live = [r for r in (d.get("replicas") or []) if r.get("live")]
        return len(live), sum(1 for r in live if r.get("ready"))


def gather(env: Any, mode: str, workspace: str, db: Any, probed: dict, now: float, placement: Optional[str],
           placement_known: bool) -> tuple:
    """(facts for the Rust verdict, details for display). `probed` is probe_proxy's answer."""
    from context_compiler import versioning
    rd = _Reader(db, mode, workspace)
    st = probed.get("status") if isinstance(probed.get("status"), dict) else None
    ring = [e for e in ((st or {}).get("recent_clients") or []) if isinstance(e, dict)
            and (mode != "shared" or e.get("workspace") == workspace)]
    ring_ts = [float(e["ts"]) for e in ring if isinstance(e.get("ts"), (int, float))]
    db_last, db_recent, db_any = rd.last_usage()
    last_req = max([t for t in (db_last, max(ring_ts, default=None)) if t is not None], default=None)
    recent = db_recent if db_recent is not None else sum(1 for t in ring_ts if now - t <= RATE_WINDOW_S)
    rpm = round(recent / (RATE_WINDOW_S / 60.0), 2)

    ver = (st or {}).get("version") if isinstance((st or {}).get("version"), dict) else None
    loader = (st or {}).get("loader") if isinstance((st or {}).get("loader"), dict) else None
    reps = rd.replicas()
    proxy = {"reachable": bool(probed.get("reachable")), "live": probed.get("live"), "ready": probed.get("ready"),
             "ready_checks": probed.get("ready_checks") or [], "ever_seen": bool(db_any or ring_ts),
             "last_request_at": last_req, "rpm": rpm,
             "core_match": (ver.get("match") if ver else None),
             "loader_failures": int((loader or {}).get("failures") or 0),
             **({"replicas_total": reps[0], "replicas_ready": reps[1]} if reps else {})}

    supported = mode == "shared" and rd.ok
    hosts = rd.embedded_hosts() if supported else None
    calls = rd.embedded_calls() if supported else None
    embedded = {"supported": supported, "placement": placement if placement_known else None,
                **(hosts or {"hosts_ever": 0, "hosts_24h": 0}), "calls_24h": calls or 0}

    def gw(key: str, reader: Callable[[], tuple]) -> dict:
        s = (st or {}).get(key) if isinstance((st or {}).get(key), dict) else None
        if s is None:
            return {}
        n, last = reader() if s.get("enabled") else (None, None)
        return {"enabled": bool(s.get("enabled")), "start_failed": bool(s.get("start_failed")),
                **({"calls_24h": n} if n is not None else {}), **({"last_call_at": last} if last is not None else {})}

    o = (st or {}).get("otel") if isinstance((st or {}).get("otel"), dict) else None
    dbg = (st or {}).get("debug") if isinstance((st or {}).get("debug"), dict) else None
    facts = {
        "now": now, "settings": settings_from_env(env), "proxy": proxy, "embedded": embedded,
        "mcp": gw("mcp_gateway", rd.mcp_calls), "a2a": gw("a2a_gateway", rd.a2a_calls),
        "otel": ({"known": True, "configured": bool(o.get("enabled")), "available": bool(o.get("available")),
                  "reason": str(o.get("reason") or "")[:60]} if o else {"known": False}),
        "debug": ({"known": True, "enabled": bool(dbg.get("enabled"))} if dbg else {"known": False}),
    }
    # capabilities: a gateway the switchboard has excluded is "excluded" in the verdict (never down, silent or warned about)
    from context_compiler import capabilities
    off = {n: True for n in ("mcp", "a2a") if capabilities.check_gateway(n) is not None}
    if off:
        facts["excluded"] = off
    local = versioning.info()
    details = {
        "proxy": {"version": (ver or {}).get("version") if ver else None, "core": (ver or {}).get("core") if ver else None,
                  "commit": (ver or {}).get("commit") if ver else None, "core_match": proxy["core_match"],
                  "dashboard_version": local["version"], "loader_failures": proxy["loader_failures"],
                  "last_request_at": last_req, "requests_per_min": rpm, "requests_5m": recent,
                  "replicas": ({"live": reps[0], "ready": reps[1]} if reps else None),
                  "upstreams": upstream_lines(st)},
        "embedded": {"placement": embedded["placement"], "hosts_24h": embedded["hosts_24h"], "hosts_ever": embedded["hosts_ever"],
                     "languages": (hosts or {}).get("languages", []), "sdk_versions": (hosts or {}).get("sdk_versions", []),
                     "last_upload_at": (hosts or {}).get("last_upload_at"), "calls_24h": embedded["calls_24h"]},
        "mcp": {"calls_24h": facts["mcp"].get("calls_24h")}, "a2a": {"calls_24h": facts["a2a"].get("calls_24h")},
        "otel": {"level": (o or {}).get("level")},
        "debug": {"held": dbg.get("held") if dbg and isinstance(dbg.get("held"), int) else None},
    }
    paths = rd.paths_last() if rd.ok else {}
    if last_req is not None:
        paths["proxy"] = max(paths.get("proxy", 0.0), last_req)
    return facts, details, paths


def upstream_lines(st: Any) -> list:
    """The proxy's routed upstreams for the Sources view (plan 2026-11-08 S7): one entry per row with its health
    (circuit, last error class, refusal code). [] without a table."""
    up = (st or {}).get("upstreams") if isinstance(st, dict) else None
    rows = (up or {}).get("upstreams") if isinstance(up, dict) else None
    keep = ("id", "host", "family", "circuit", "last_error_class", "refusal")
    return [{k: r.get(k) for k in keep} for r in rows or () if isinstance(r, dict)]


def payload(facts: dict, details: dict, paths: dict, mode: str, workspace: str) -> dict:
    """The route's answer: the Rust verdict with each source's display details, and the newest path seen."""
    v = json.loads(_core.sources_verdict(json.dumps(facts)))
    for s in v.get("sources", []):
        s["detail"] = details.get(s["id"], {})
    via = max(paths.items(), key=lambda kv: kv[1]) if paths else None
    v.update(at=round(facts["now"], 3), mode=mode, workspace=workspace,
             paths={k: round(t, 3) for k, t in sorted(paths.items())},
             last_seen_via=({"path": via[0], "at": round(via[1], 3)} if via else None))
    return v


def register_routes(app: Any, get_db: Callable[[], Any], get_probe: Optional[Callable[[], dict]] = None,
                    clock: Callable[[], float] = time.time) -> None:
    """`get_probe` and `clock` are injectable for tests (default: the proxy over HTTP, the wall clock)."""
    from context_compiler import runtime_store as rs
    probe_of = get_probe or (lambda: probe_proxy(os.environ))

    def mode() -> str:
        return getattr(app.state, "install_mode", "local")

    @app.get("/api/sources")
    async def sources(request: Request):
        from context_compiler.dashboard.scope import request_workspace
        ws = request_workspace(request.headers)

        def build() -> dict:
            db = get_db()
            place, known = None, False
            if mode() == "shared" and db is not None and hasattr(db, "_pool"):
                try:
                    with db._pool.connection() as conn:
                        try:
                            cur = rs.get_runtime(conn, ws)
                        finally:
                            conn.rollback()
                    place, known = (cur or {}).get("placement"), cur is not None
                except Exception as e:  # noqa: BLE001
                    logger.warning("sources placement not read: %s", type(e).__name__)
            embedded_only = getattr(app.state, "execution_mode", None) == "embedded"
            probe = {"reachable": False} if embedded_only else probe_of()
            facts, details, paths = gather(os.environ, mode(), ws, db, probe, clock(), place, known)
            if embedded_only:
                facts.setdefault("excluded", {})["proxy"] = True
            result = payload(facts, details, paths, mode(), ws)
            if embedded_only:
                result["execution_mode"] = "embedded"
                for source in result.get("sources", []):
                    if source["id"] == "proxy":
                        source.update(state="off", reason="not_used", text="Not used in embedded mode. SDK hosts upload directly to this dashboard.")
            return result

        return await run_in_threadpool(build)
