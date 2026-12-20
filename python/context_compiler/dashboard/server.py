"""FastAPI dashboard server — REST analytics + SSE real-time events."""
from __future__ import annotations
import asyncio
import contextlib
import json
import logging
import mimetypes
import os
import re
import threading
import time
import uuid as _uuid
from collections import OrderedDict
from datetime import datetime as _dt, timezone as _tz
from pathlib import Path
from typing import Any, Callable, Optional

from context_compiler import metric_defs as _metric_defs
from context_compiler import metric_sql as _metric_sql
from context_compiler.eval_scope import AVG_HALLUCINATION_SQL, REAL_EVAL_SQL
from context_compiler.metrics.postgres import SCHEMA_LOCK_SQL
from context_compiler.runs import OBSERVE_COMPONENTS as _OBSERVE_COMPONENTS, RUN_TABLES_SQL
from context_compiler.trace import (ACTIONS as _TRACE_ACTIONS, COMPONENT_IDS as _TRACE_IDS,
                                    COMPONENTS as _TRACE_COMPONENTS, FIRED_ACTIONS as _FIRED_ACTIONS,
                                    stage_summary,
                                    TRACE_TABLE_DDL, build_graph)
from context_compiler.trace_content import steps_for_packet
from context_compiler.span_ingest import STEP_ORDER_SQL

logger = logging.getLogger("context_compiler.dashboard")

try:
    from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Query, Request, Response
    from fastapi.staticfiles import StaticFiles
    from fastapi.responses import HTMLResponse, FileResponse
    from starlette.concurrency import run_in_threadpool
    from starlette.responses import StreamingResponse
    HAS_FASTAPI = True
except ImportError:
    HAS_FASTAPI = False

try:
    from context_compiler import _core
except ImportError:  # pragma: no cover
    _core = None

# The rule builder's WebAssembly: some Windows registries map .wasm to nothing (StaticFiles would send text/plain).
mimetypes.add_type("application/wasm", ".wasm")

STATIC_DIR = Path(__file__).parent / "static"

# ── Auth config: read per app in create_app (dashboard/security.py, auth.py, access.py) ──


class SSEManager:
    """Manages SSE connections for real-time event broadcasting.

    A subscriber is unscoped (local mode: every event, unchanged) or scoped (shared mode: `access` is
    `{"workspaces": [...], "org_wide": bool, "version": int}`, see scope.stream_access). An event is tagged with its
    workspace (`tag`: a workspace id, or None for an unattributed event). A scoped subscriber receives the events of
    its workspaces, and the unattributed ones only when it is org-wide; a malformed tag matches nobody. Before each
    delivery the subscribers' access is re-resolved when the hierarchy version moved (`version_of`, `resolve`: both
    blocking, run in a thread); an access that cannot be resolved is empty (fail closed) and retried next time."""

    def __init__(self) -> None:
        self._subs: list[dict] = []
        self.version_of: Optional[Callable[[], Optional[int]]] = None
        self.resolve: Optional[Callable[[dict], dict]] = None

    def subscribe(self, principal: Optional[dict] = None, access: Optional[dict] = None, *,
                  scoped: bool = False) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._subs.append({"q": q, "scoped": scoped, "principal": principal,
                           "access": access if scoped and access is not None else None})
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs = [x for x in self._subs if x["q"] is not q]

    @staticmethod
    def _allowed(sub: dict, tag: Optional[str]) -> bool:
        if not sub["scoped"]:
            return True
        access = sub["access"] or {}
        if tag is None:
            return bool(access.get("org_wide"))
        return tag in (access.get("workspaces") or ())

    async def _refresh(self) -> None:
        scoped = [x for x in self._subs if x["scoped"]]
        if not scoped:
            return
        try:
            now = await run_in_threadpool(self.version_of) if self.version_of else None
        except Exception:
            now = None
        for sub in scoped:
            have = (sub["access"] or {}).get("version")
            if now is not None and have == now:
                continue
            try:
                if self.resolve is None or sub["principal"] is None:
                    raise RuntimeError("no resolver")
                sub["access"] = await run_in_threadpool(self.resolve, sub["principal"])
            except Exception:
                sub["access"] = {"workspaces": [], "org_wide": False, "version": None}  # nothing, retried next time

    @property
    def has_scoped(self) -> bool:
        return any(x["scoped"] for x in self._subs)

    async def broadcast(self, data: dict, tags: Any = None) -> None:
        """Send data to the connected clients, removing dead connections. `tags` is the event's workspace (a str or
        None) for a single event, or a list parallel to `data["events"]` for a batch; omitted, every event is
        unattributed. A batch is split per subscriber: each gets the events it may see, as one batch."""
        if self.has_scoped:
            await self._refresh()
        batch = data.get("type") == "batch" and isinstance(data.get("events"), list)
        events = data["events"] if batch else None
        if batch and not isinstance(tags, list):
            tags = [tags] * len(events)
        dead = []
        for sub in list(self._subs):
            if not sub["scoped"]:
                out = data
            elif batch:
                kept = [e for e, t in zip(events, tags) if self._allowed(sub, t)]
                if not kept:
                    continue
                out = data if len(kept) == len(events) else {**data, "events": kept}
            elif self._allowed(sub, tags):
                out = data
            else:
                continue
            try:
                sub["q"].put_nowait(out)
            except Exception:
                dead.append(sub["q"])
        for q in dead:
            self.unsubscribe(q)

    @property
    def count(self) -> int:
        return len(self._subs)


class ConnectionManager:
    """Manages WebSocket connections for bidirectional communication (breakpoints)."""

    def __init__(self) -> None:
        self._connections: list[WebSocket] = []

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self._connections.append(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self._connections = [c for c in self._connections if c is not ws]

    async def broadcast(self, data: dict) -> None:
        """Send data to all connected clients, removing dead connections."""
        dead = []
        for ws in self._connections:
            try:
                await ws.send_json(data)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)

    @property
    def count(self) -> int:
        return len(self._connections)


# ── Claude Code session handoff reports ───────────────────────
_HANDOFF_CACHE: dict = {}
_HANDOFF_CACHE_MAX = 20
_HANDOFF_LOCK = threading.Lock()
_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)


def _claude_projects_root() -> Path:
    """Transcript root: cc.config.json "claude_projects_dir", else ~/.claude/projects."""
    candidates = [
        Path.cwd() / "cc.config.json",
        Path(__file__).parent.parent.parent.parent / "cc.config.json",
        Path.home() / ".cc.config.json",
    ]
    for cfg in candidates:
        try:
            if cfg.exists():
                val = json.loads(cfg.read_text(encoding="utf-8")).get("claude_projects_dir", "")
                if isinstance(val, str) and val:
                    return Path(val).expanduser()
        except Exception:
            pass
    return Path.home() / ".claude" / "projects"


def _title_text(obj) -> str:
    """Title candidate from one transcript line, or "" if it is not a real user prompt."""
    if not isinstance(obj, dict) or obj.get("type") != "user" or obj.get("isMeta") is True:
        return ""
    msg = obj.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, list):
        content = " ".join(
            b["text"] for b in content
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        )
    if not isinstance(content, str):
        return ""
    text = " ".join(_REMINDER_RE.sub("", content).split())
    if text.startswith(("<command-name>", "<command-message>", "<local-command")):
        return ""
    return text


def _session_title(path: Path) -> str:
    """First user message of a transcript, read from at most the first 50 lines."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            read = 0
            for _ in range(50):
                line = f.readline(1 << 20)
                read += len(line)
                if not line or read > (2 << 20):
                    break
                try:
                    text = _title_text(json.loads(line))
                except Exception:
                    continue
                if text:
                    return text[:100]
    except Exception:
        pass
    return ""


def _safe_segment(seg: str) -> bool:
    return bool(seg) and seg not in (".", "..") and not any(c in seg for c in ("/", chr(92), chr(0), ":"))


def _monotonic() -> float:
    import time
    return time.monotonic()


def _subagents_dir(path: Path):
    """<transcript stem>/subagents, resolved; None if it would lead outside the projects root."""
    try:
        root = _claude_projects_root().resolve()
        d = (path.parent / path.stem / "subagents").resolve()
        d.relative_to(root)
        return d
    except (OSError, ValueError):
        return None


def _time_key(value) -> float:
    """A report timestamp as epoch seconds (0.0 when missing or unparsable), for newest-first ordering."""
    from context_compiler.runs import _parse_ts
    dt = _parse_ts(value) if value else None
    return dt.timestamp() if dt else 0.0


def _newest_first_report(result: dict) -> dict:
    """The handoff report with its time-based lists newest first: handoffs and stale reads by read time, agents
    (report and session) by start. Stable for equal times. Mutates and returns `result`."""
    rep = result.get("report")
    if isinstance(rep, dict):
        for key, field in (("handoffs", "read_time"), ("stale", "read_time"), ("agents", "start")):
            if isinstance(rep.get(key), list):
                rep[key] = sorted(rep[key], key=lambda x: -_time_key(x.get(field) if isinstance(x, dict) else None))
    sess = result.get("session")
    if isinstance(sess, dict) and isinstance(sess.get("agents"), list):
        sess["agents"] = sorted(sess["agents"], key=lambda x: -_time_key(x.get("start") if isinstance(x, dict) else None))
    return result


def _handoff_report_for(path: Path, st) -> dict:
    """Rust handoff report for a transcript, LRU-cached on the transcript's and its subagent files'
    mtime/size. {"error": ...} on failure (never cached)."""
    key = str(path)
    sub_dir = _subagents_dir(path)
    sub_sig = []
    try:
        # Meta files link subagents to their parent, so they change the report too.
        files = [*sub_dir.glob("agent-*.jsonl"), *sub_dir.glob("agent-*.meta.json")] if sub_dir else []
        for sf in sorted(files):
            ss = sf.stat()
            sub_sig.append((sf.name, ss.st_mtime_ns, ss.st_size))
    except OSError:
        pass
    sig = (st.st_mtime_ns, st.st_size, tuple(sub_sig))
    with _HANDOFF_LOCK:
        hit = _HANDOFF_CACHE.get(key)
        if hit and hit[0] == sig:
            _HANDOFF_CACHE[key] = _HANDOFF_CACHE.pop(key)  # refresh recency
            return hit[1]
    if _core is None:
        return {"error": "native extension unavailable"}
    try:
        result = json.loads(_core.handoff_report(key))
        stats = result.get("session", {}).get("stats", {})
        if stats.get("lines", 0) and stats.get("bad_lines", 0) >= stats.get("lines", 0):
            result = {"error": "no valid transcript lines"}
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as e:  # includes pyo3 PanicException
        result = {"error": str(e) or type(e).__name__}
    if "error" in result:
        return result  # not cached: a transient failure should be retried next time
    result = _newest_first_report(result)
    with _HANDOFF_LOCK:
        _HANDOFF_CACHE.pop(key, None)
        _HANDOFF_CACHE[key] = (sig, result)
        while len(_HANDOFF_CACHE) > _HANDOFF_CACHE_MAX:
            _HANDOFF_CACHE.pop(next(iter(_HANDOFF_CACHE)))
    return result


def _find_transcript(session_id: str):
    """<projects root>/<project>/<session_id>.jsonl, or None. Never leaves the projects root."""
    if not isinstance(session_id, str) or not _UUID_RE.fullmatch(session_id):
        return None
    try:
        root = _claude_projects_root().resolve()
        projects = sorted(root.iterdir(), key=lambda d: d.name)
    except OSError:
        return None
    for proj in projects:
        try:
            if not _safe_segment(proj.name) or not proj.is_dir():
                continue
            p = proj / f"{session_id}.jsonl"
            if p.is_file():
                rp = p.resolve()
                rp.relative_to(root)  # a project dir (symlink/junction) leading outside the root
                return rp
        except (OSError, ValueError):
            continue  # unreadable or escaping folder: skip it, keep looking
    return None


def _subagent_tool_ids(path: Path) -> dict:
    """Transcript subagent id -> the toolUseId that spawned it (from agent-<id>.meta.json)."""
    out = {}
    sub_dir = _subagents_dir(path)
    if sub_dir is None:
        return out
    try:
        metas = sorted(sub_dir.glob("agent-*.meta.json"))
    except OSError:
        return out
    for m in metas:
        try:
            v = json.loads(m.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        tid = v.get("toolUseId") if isinstance(v, dict) else None
        if isinstance(tid, str) and tid:
            out[m.name[len("agent-"):-len(".meta.json")]] = tid
    return out


def _agent_entry(r: dict) -> dict:
    return {k: r.get(k) for k in ("run_id", "title", "tool_use_id", "requests", "cost_usd", "cache_misses",
                                  "warned", "blocked", "errors", "started_at", "ended_at")}


def _run_handoffs_payload(info: dict, db) -> dict:
    """Agents & Handoffs tab: transcript report (when found) joined to the run's proxy agents, plus notes.
    Callers run this inside _run_call, so an unexpected error is a fixed 503."""
    from context_compiler.runs import handoff_notes
    run, children = info["run"], info["children"]
    agent_runs = {"main": _agent_entry(run)}
    out = {"run_id": run["run_id"], "transcript": False, "reason": "", "report": None, "agent_runs": agent_runs,
           "proxy_agents": [_agent_entry(run)] + [_agent_entry(c) for c in children], "notes": [],
           "truncated": bool(info.get("truncated"))}
    if run.get("parent_run_id"):
        out["reason"] = "this is a subagent run; its parent run shows the session's agents and handoffs"
        return out
    if not _is_uuid(run.get("session_id") or ""):
        out["reason"] = "no Claude Code session id for this run, so there is no transcript to read (proxy data only)"
        return out
    path = _find_transcript(run["session_id"])
    if path is None:
        out["reason"] = "transcript not found under the Claude projects folder (deleted, or recorded on another machine)"
        return out
    try:
        report = _handoff_report_for(path, path.stat())
    except OSError:
        report = {"error": "unreadable"}
    if "error" in report:
        out["reason"] = "transcript could not be analysed"
        return out
    by_tool = {c["tool_use_id"]: c for c in children if c.get("tool_use_id")}
    for agent_id, tid in _subagent_tool_ids(path).items():
        if tid in by_tool:
            agent_runs[agent_id] = _agent_entry(by_tool[tid])
    session = report.get("session") or {}
    agents = [a for a in session.get("agents") or [] if isinstance(a, dict)]
    labels = {a.get("id"): a.get("label") or a.get("id") for a in agents if isinstance(a.get("id"), str)}
    handoffs = (report.get("report") or {}).get("handoffs") or []
    notes = handoff_notes(handoffs, {k: v["run_id"] for k, v in agent_runs.items()}, info["requests"], labels)
    # Decision 7: cwd is filled lazily here, and never by a read-only dashboard.
    if not run.get("cwd") and db is not None and not getattr(db, "read_only", False):
        cwd = next((a.get("cwd") for a in agents if a.get("id") == "main" and a.get("cwd")), "")
        if cwd:
            try:
                db.set_run_cwd(run["run_id"], str(cwd)[:1000])
            except Exception as e:
                logger.warning("run cwd not stored: %s", type(e).__name__)
    out.update(transcript=True, report=report, notes=notes)
    return out


def _install_mode(bind_host: str) -> str:
    """`local` or `shared` (cc-catalog decides from CC_INSTALL_MODE and the bind address). `local` on a non-loopback
    bind refuses to start."""
    from context_compiler import catalog
    from context_compiler.dashboard.security import InsecureStartup, is_loopback_host
    try:
        return catalog.resolve_mode(is_loopback_host(bind_host))
    except catalog.CatalogError:
        raise InsecureStartup(f"{catalog.MODE_ENV}=local serves one person on loopback, but this dashboard binds "
                              f"{bind_host}. Set {catalog.MODE_ENV}=shared (or unset it) for a shared install.") from None


def _workspace_ui(bind_host: str, install_mode: str, iset: Any) -> bool:
    """Whether the workspace hierarchy is on for this install (always in shared mode; in local mode unless
    CC_LOCAL_WORKSPACES is off). The one decision is Rust's (cc-catalog `mode` op); the raw value is the environment's,
    else the stored Settings value, else the default. Any failure reads as off (the single implicit workspace)."""
    from context_compiler import catalog
    from context_compiler.dashboard.security import is_loopback_host
    try:
        caps = catalog.resolve_capabilities(is_loopback_host(bind_host), workspaces=iset.effective(catalog.LOCAL_WORKSPACES_ENV))
    except catalog.CatalogError:
        return False
    return caps["mode"] == install_mode and caps["workspaces_enabled"]


def data_handled_trend(now: dict, prev: dict) -> dict:
    """The Trend column of the Data handled strip: {"personal_data" | "secret": {"now", "previous"}}, the requests
    that carried the class in the current window and in the same-length window before it. No verdict is drawn here
    (rising / flat is not decided in Python); the strip shows both counts."""
    return {k: {"now": int(now[k]["requests"]), "previous": int(prev[k]["requests"])} for k in ("personal_data", "secret")}


#: How long a verification walk's answer is reused by GET /api/audit/verify.
AUDIT_VERIFY_TTL_S = 15.0


def create_app(dsn: str = "", *, bind_host: str | None = None) -> Any:
    """Create the FastAPI dashboard application. `bind_host` is the address uvicorn binds (main() passes --host;
    default CC_DASHBOARD_HOST, else 127.0.0.1). It decides whether loopback conveniences apply and whether the start
    is refused for missing credentials (dashboard/security.py)."""
    if not HAS_FASTAPI:
        raise ImportError(
            "Dashboard requires FastAPI. "
            "Install with: pip install agentqila[dashboard]"
        )
    import sys

    from context_compiler.dashboard.auth import UserStore
    from context_compiler.dashboard.security import (PUBLIC_URL_ENV, check_startup, client_ip, host_allowlist,
                                                     public_url, trusted_proxies, users_path)

    bind_host = bind_host or os.environ.get("CC_DASHBOARD_HOST", "").strip() or "127.0.0.1"
    allowed_hosts = host_allowlist(bind_host)  # first: a refusal must not follow a generated password
    public = public_url()  # read once; an invalid value refuses the start
    users = UserStore(users_path())
    first_password = users.ensure_admin(bind_host)
    check_startup(bind_host, users)
    install_mode = _install_mode(bind_host)
    if first_password:
        print("\n  Dashboard admin password (shown once): " + first_password
              + "\n  Sign in as 'admin'. Lost it? Run: cc-dashboard --reset-admin-password\n",
              file=sys.stderr, flush=True)

    # No unauthenticated API map (/docs, /redoc, /openapi.json).
    app = FastAPI(title="AgentQila Dashboard", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.users = users
    app.state.trusted_proxies = trusted_proxies()  # F-09; read once, a bad list refuses the start
    from context_compiler import outbound_url as _outbound
    try:
        _outbound.validate_outbound_proxy()  # CC_OUTBOUND_PROXY, checked once at start
    except _outbound.OutboundUrlError as e:
        from context_compiler.dashboard.security import InsecureStartup
        raise InsecureStartup(str(e)) from None
    app.state.bind_host = bind_host
    app.state.install_mode = install_mode
    app.state.public_url = public
    if public is None and install_mode == "shared":
        logger.warning("%s is not set: sign-in redirects, device-login links, SCIM locations and cookie Secure flags "
                       "follow each request's own URL. Set it to the address browsers use (behind a proxy, the "
                       "proxy's https address).", PUBLIC_URL_ENV)

    # CORS only for origins listed in CC_DASHBOARD_CORS_ORIGINS (the Vite dev server proxies /api: same origin).
    sse_manager = SSEManager()
    _db = _get_db(dsn)

    # Admin-editable instance settings (instance_settings.py): the stored values load once here; the restart ones
    # (anomaly, CORS, token lifetime) take effect from this load, so a change made later waits for a restart.
    from context_compiler import instance_settings as _iset
    try:
        _iset.start(_db.instance_settings_load() if _db is not None else {})
    except Exception as e:  # no database, or the table is not there yet: environment and defaults only
        logger.info("instance settings: stored values not loaded (%s)", type(e).__name__)
        _iset.start({})
    try:
        from context_compiler.dashboard import auth as _auth_mod
        _auth_mod.TOKEN_EXPIRY_HOURS = int(_iset.effective("CC_TOKEN_EXPIRY_HOURS"))
    except ValueError:
        pass  # a bad environment value: keep the import-time value
    app.state.workspace_ui = _workspace_ui(bind_host, install_mode, _iset)  # CC_LOCAL_WORKSPACES, decided by Rust
    app.state.database = lambda: _db  # the dashboard's database handle (None without one); test helpers enrol accounts through it
    cors_origins = [o.strip() for o in _iset.effective("CC_DASHBOARD_CORS_ORIGINS").split(",") if o.strip()]
    if cors_origins:
        try:
            from fastapi.middleware.cors import CORSMiddleware
            app.add_middleware(CORSMiddleware, allow_origins=cors_origins, allow_methods=["*"], allow_headers=["*"])
        except ImportError:
            pass

    def _content_workspace(packet_id):
        """The stored content row's workspace (its vault scope's prefix, C3 R3 SO24), or None."""
        fn = getattr(_db, "content_workspace", None)
        return fn(packet_id) if callable(fn) else None

    if install_mode == "shared" and hasattr(_db, "use_tenant_role"):
        _db.use_tenant_role()  # SO23: refuses the start (RlsRoleRequired) without the tenant role
    app.state.rls_status = dict(getattr(_db, "rls_status", None) or {}) if install_mode == "shared" else None
    if _db is not None and not getattr(_db, "read_only", True) and hasattr(_db, "mirror_users"):
        _db.mirror_users(users, migrate=True)  # the one-time R2 migration (spec 4.4) and the user mirror
        if install_mode == "local" and app.state.workspace_ui and hasattr(_db, "local_workspaces_upgrade"):
            _db.local_workspaces_upgrade(users)  # every local account a member of ws_default, a workspace admin there

    # Self-healing cleanup for spans stuck "LIVE" by a process that was
    # forcefully killed before it could close its own span (see
    # _DashboardDB.reap_stale_spans's docstring for why this can't be fixed
    # on the client side at all). Runs once at startup so every dashboard
    # restart cleans up after any crashes since the last run, then every 15
    # minutes while the dashboard stays up so it doesn't require a restart
    # to take effect. A read-only dashboard writes nothing, so neither the
    # reaper nor the quality-drift alert writer runs there.
    if _db and not getattr(_db, "read_only", False):
        try:
            reaped = _db.reap_stale_spans()
            if reaped:
                logger.info("Reaped %d stale span(s) on startup", reaped)
        except Exception:
            logger.warning("Startup span reaper failed", exc_info=True)

        @app.on_event("startup")
        async def _periodic_span_reaper() -> None:
            async def _loop():
                while True:
                    await asyncio.sleep(15 * 60)
                    try:
                        reaped = _db.reap_stale_spans()
                        if reaped:
                            logger.info("Reaped %d stale span(s)", reaped)
                    except Exception:
                        logger.warning("Periodic span reaper failed", exc_info=True)
            asyncio.create_task(_loop())

        # Hourly rollup of the trace steps (dashboard/rollup.py): a background thread in this process rolls the
        # closed hours and re-rolls the last few (late rows) every CC_ROLLUP_REFRESH_S seconds (default 300). An
        # advisory lock lets only one replica do it. CC_ROLLUP=0 turns the rollup (writer and readers) off.
        @app.on_event("startup")
        async def _trace_rollup_refresh() -> None:
            from context_compiler.dashboard import rollup as _rollup
            if _rollup.enabled() and hasattr(_db, "rollup_connection"):
                app.state.rollup_stop = _rollup.start_refresh_thread(_db.rollup_connection)

        @app.on_event("shutdown")
        async def _trace_rollup_stop() -> None:
            stop = getattr(app.state, "rollup_stop", None)
            if stop is not None:
                stop.set()

        # Stuck agents and tool calls (stuck_alerts.py): every CC_STUCK_INTERVAL_S seconds (default 60, jittered),
        # off with CC_STUCK=off. One replica per tick (try-advisory lock). Only this process checks: with just the
        # proxy running, no stuck alert fires.
        @app.on_event("startup")
        async def _periodic_stuck_check() -> None:
            from context_compiler import stuck_alerts as _sa
            if not _sa.install_config()["enabled"]:
                return
            import random as _random

            async def _loop():
                from starlette.concurrency import run_in_threadpool
                notifier = _sa.make_notifier()
                while True:
                    await asyncio.sleep(_sa.interval_s() * (0.8 + 0.4 * _random.random()))
                    try:
                        await run_in_threadpool(lambda: _db.run_stuck_check(notifier))
                    except Exception:
                        logger.warning("Periodic stuck check failed", exc_info=True)
            asyncio.create_task(_loop())

        # Automated quality-drift gate: periodically compares each agent's
        # recent CBE overall_score average against an earlier baseline and
        # logs + records an alert when it drops more than the threshold —
        # turns "someone has to go look at cc_cbe_evaluations" into an
        # actual, queryable alarm. Does not run at startup (there's rarely
        # enough fresh data yet); first check happens after the initial
        # delay below, then every `_QUALITY_CHECK_INTERVAL_MIN` minutes.
        _QUALITY_CHECK_INTERVAL_MIN = 15

        @app.on_event("startup")
        async def _periodic_quality_drift_check() -> None:
            async def _loop():
                while True:
                    await asyncio.sleep(_QUALITY_CHECK_INTERVAL_MIN * 60)
                    try:
                        alerts = _db.check_quality_drift()
                        for alert in alerts:
                            if not _db.record_quality_alert(alert):
                                continue  # another replica wrote this window's alert
                            logger.warning(
                                "Quality drift detected for agent %r: recent avg %.3f vs baseline %.3f (down %.1f%%, %d recent / %d baseline samples)",
                                alert["agent_id"], alert["recent_avg"], alert["baseline_avg"],
                                alert["delta_pct"], alert["recent_count"], alert["baseline_count"],
                            )
                    except Exception:
                        logger.warning("Periodic quality-drift check failed", exc_info=True)
                    try:  # judged production scores: a second source, its own failure never stops the CBE check
                        for alert in _db.check_eval_drift():
                            if _db.record_quality_alert(alert):
                                logger.warning(
                                    "Judged-quality drift for client %r agent %r metric %r: recent %.3f vs baseline %.3f (down %.1f points)",
                                    alert["client"], alert["agent_id"], alert["metric"], alert["recent_avg"],
                                    alert["baseline_avg"], alert["delta_pct"])
                    except Exception:
                        logger.warning("Periodic eval-drift check failed", exc_info=True)
            asyncio.create_task(_loop())

    # Short-lived cache for 24h global aggregates. Live events can trigger
    # many refetches in a burst; this keeps them from re-running the scans.
    # Entries are (stored_at, ttl, value); expired ones are dropped on every store so
    # the cache cannot grow without bound.
    _ttl_cache: dict = {}
    _ttl_lock = threading.Lock()
    app.state.ttl_cache = _ttl_cache

    _cached_flights: dict = {}

    def _cached(key: str, ttl: float, compute):
        """`compute()` cached for `ttl` under `key` (callers put workspace / filter / floor in the key), SINGLE
        FLIGHT: concurrent misses on one key run `compute` once and the others read its value. A failure is never
        stored: a waiter whose leader failed tries itself, one at a time."""
        def hit():
            h = _ttl_cache.get(key)
            return (True, h[2]) if h and _monotonic() - h[0] < h[1] else (False, None)

        with _ttl_lock:
            found, v = hit()
            if found:
                return v
            flight = _cached_flights.setdefault(key, threading.Lock())
        with flight:  # per key, outside _ttl_lock: a slow query must not block other keys
            with _ttl_lock:
                found, v = hit()
            if found:
                return v
            value = compute()
            with _ttl_lock:
                now = _monotonic()
                for k in [k for k, e in _ttl_cache.items() if now - e[0] >= e[1]]:
                    del _ttl_cache[k]
                    if k != key:
                        _cached_flights.pop(k, None)
                _ttl_cache[key] = (now, ttl, value)
            return value

    app.state.cached = _cached

    _flight_locks: dict = {}
    _last_good: dict = {}

    class _Failed:
        """A cached failure: refreshes within its TTL fail fast instead of re-running a full scan."""

    _swr_threads: list = []  # background refreshes (kept for tests to join)
    app.state.swr_threads = _swr_threads

    def _cached_single(key: str, ttl: float, compute, fail_ttl: float = ADVISOR_SCAN_FAIL_TTL_S,
                       wait_s: float = ADVISOR_SCAN_WAIT_S, stale_max_s: float = ADVISOR_SCAN_STALE_MAX_S,
                       swr: bool = False):
        """(value, stale): _cached with single flight. Concurrent misses on `key` run `compute` once; the others
        wait up to wait_s for it, then get the last good value (stale=True) or fail. A failure is cached for
        fail_ttl; during it the last good value is served (stale=True). A last good value older than stale_max_s
        is never served: the call fails instead. With `swr`, an expired entry that has a last good value inside stale_max_s
        is answered with that value (stale=True) while one background thread refreshes it."""
        def hit():
            with _ttl_lock:
                h = _ttl_cache.get(key)
                if h and _monotonic() - h[0] < h[1]:
                    return True, h[2]
            return False, None

        def last_good(why: str):
            g = _last_good.get(key)
            if g is not None and _monotonic() - g[0] < stale_max_s:
                return g[1], True
            _last_good.pop(key, None)
            raise RuntimeError(why)

        def serve(v):
            return last_good("cached failure") if isinstance(v, _Failed) else (v, False)

        def refresh(lock):
            """Run `compute` and cache it (or its failure); the caller holds `lock`, released here."""
            try:
                try:
                    value, ttl_used = compute(), ttl
                    _last_good[key] = (_monotonic(), value)
                except Exception as e:
                    logger.warning("%s failed: %s", key, type(e).__name__)
                    value, ttl_used = _Failed(), fail_ttl
                with _ttl_lock:
                    now = _monotonic()
                    for k in [k for k, e in _ttl_cache.items() if now - e[0] >= e[1]]:
                        del _ttl_cache[k]
                    _ttl_cache[key] = (now, ttl_used, value)
                return value
            finally:
                lock.release()

        found, v = hit()
        if found:
            return serve(v)
        with _ttl_lock:
            lock = _flight_locks.setdefault(key, threading.Lock())
        g = _last_good.get(key)
        if swr and g is not None and _monotonic() - g[0] < stale_max_s:
            # stale-while-revalidate: answer with the last good value at once and refresh in the background, one
            # refresh at a time (a refresh already running owns the lock)
            if lock.acquire(blocking=False):
                t = threading.Thread(target=refresh, args=(lock,), name="swr-" + key, daemon=True)
                _swr_threads.append(t)
                del _swr_threads[:-8]
                t.start()
            return g[1], True
        if not lock.acquire(timeout=wait_s):
            return last_good("scan in flight")
        found, v = hit()  # filled by the flight we waited for
        if found:
            lock.release()
            return serve(v)
        return serve(refresh(lock))

    # The heavy read routes go through one ReadCache (single flight, stale-while-revalidate, size bound,
    # invalidation on writes; the key and freshness rules are Rust: dashboard/read_cache.py). A read whose key
    # cannot be built bypasses it.
    from context_compiler.dashboard import read_cache as _rcm
    app.state.read_cache = _rcm.ReadCache()
    app.add_middleware(_rcm.InvalidateOnWrite, cache_of=lambda: app.state.read_cache)
    READ_SWR_S = float(os.environ.get("CC_READ_CACHE_SWR_S", "0") or 0)

    def _rc(route: str, query: dict, ttl: float, compute, f: Optional[dict] = None, org_only: bool = False):
        parts = _rcm.parts_for(install_mode, route, query, f, org_only=org_only)
        return app.state.read_cache.get(parts, ttl, compute, swr_s=READ_SWR_S)

    async def _audit_write(actor: str, action: str, resource_id: str, request: Request, detail: str = "") -> None:
        """One cc_audit_log row, always with an actor (security plan S4). Never raises (use `_audit_write_strict` where
        the action must not happen without its record); a failure is logged at error level and counted
        (`audit_chain.failures()`), not silently dropped. A read-only dashboard writes nothing."""
        if not _db or getattr(_db, "read_only", False):
            return
        from starlette.concurrency import run_in_threadpool
        try:
            await run_in_threadpool(lambda: _db.log_audit(
                action=action, resource_id=resource_id,
                ip_address=client_ip(request),
                user_agent=request.headers.get("user-agent", "")[:500], actor=actor or "unknown", detail=detail))
        except Exception as e:
            from context_compiler import audit_chain as _ac
            _ac.note_failure(action, e)

    async def _audit_write_strict(actor: str, action: str, resource_id: str, request: Request, detail: str = "") -> None:
        """Like `_audit_write`, but raises when the row cannot be written (used where data must not be released
        without a record)."""
        if not _db or getattr(_db, "read_only", False):
            raise RuntimeError("audit unavailable")
        from starlette.concurrency import run_in_threadpool
        if not action.startswith("connector."):
            # a fail-closed audit sink whose backlog is at capacity: no audited action proceeds until it drains (Rust decides the gate)
            from context_compiler import integrations_worker as _iw
            if await run_in_threadpool(_iw.gate_refuses, _db):
                raise RuntimeError("audit sink backlog full (fail-closed)")
        try:
            await run_in_threadpool(lambda: _db.log_audit(
                action=action, resource_id=resource_id,
                ip_address=client_ip(request),
                user_agent=request.headers.get("user-agent", "")[:500], actor=actor or "unknown", detail=detail))
        except Exception as e:
            from context_compiler import audit_chain as _ac
            _ac.note_failure(action, e)  # error-level log and counter; the caller still sees the exception and refuses
            raise

    # ── Access control: authenticate, authorize (deny by default), audit — dashboard/access.py ──
    from starlette.responses import JSONResponse as _JSONResponse

    from context_compiler.dashboard.access import AccessControl, HostAllowlist

    from context_compiler.dashboard.scope import ScopeGuard
    from context_compiler.catalog_store import SnapshotCache

    app.state.catalog_cache = SnapshotCache(install_mode)  # one Rust snapshot per hierarchy version, shared with the API
    # Added before AccessControl, so it runs inside it (the principal is known): shared mode scopes reads per namespace.
    from context_compiler.dashboard.capability_gate import CapabilityGate
    app.add_middleware(CapabilityGate, get_db=lambda: _db, shared=lambda: app.state.install_mode == "shared")  # innermost: an excluded optional feature's routes answer capability_excluded
    # a local install with the workspace hierarchy on decides membership on the shared path: its own snapshot cache
    app.state.workspace_cache = SnapshotCache("shared") if install_mode == "local" and app.state.workspace_ui else None
    app.add_middleware(ScopeGuard, routes_app=app, mode=install_mode, get_db=lambda: _db, cache=app.state.catalog_cache,
                       workspaces=app.state.workspace_ui, ws_cache=app.state.workspace_cache)
    app.add_middleware(AccessControl, routes_app=app, users=users, bind_host=bind_host, delegated=True,
                       api_key=os.environ.get("CC_DASHBOARD_API_KEY", ""),
                       push_token=os.environ.get("CC_DASHBOARD_PUSH_TOKEN", ""),
                       audit=_audit_write, rate_limit_per_min=_rate_limit_per_min())
    from context_compiler.dashboard.access import BodyLimit
    app.add_middleware(BodyLimit)  # outside authentication: no route reads a body over CC_DASHBOARD_MAX_BODY_BYTES (413)
    app.add_middleware(HostAllowlist, allowed=allowed_hosts)  # added last = outermost: before authentication
    from context_compiler.dashboard.access import cookie_secure_scope
    from context_compiler.dashboard.security import SecurityHeaders
    app.add_middleware(SecurityHeaders, https=lambda scope: cookie_secure_scope(app, scope))  # F-02: on every reply
    if os.environ.get("CC_DASHBOARD_GZIP", "1") != "0":
        # Outermost: JSON answers over 1 KB leave compressed when the browser accepts it (a run list or cache-health answer is
        # 100-200 KB and compresses to a tenth). The live stream (text/event-stream) is never compressed; /assets already is.
        from starlette.middleware.gzip import GZipMiddleware
        app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)

    # ── Audit log helper ──────────────────────────────────────────

    async def _audit_log(action: str, resource_id: str, request: Request):
        """Audit a read of sensitive data by the signed-in principal."""
        u = getattr(request.state, "user", None)
        actor = str(u.get("sub") or "unknown") if isinstance(u, dict) else "unknown"
        await _audit_write(actor, action, resource_id, request)

    # ── Static files ──────────────────────────────────────────────

    @app.get("/", response_class=HTMLResponse)
    async def index():
        index_path = STATIC_DIR / "index.html"
        if index_path.exists():
            # no-cache: after a rebuild the browser must fetch the page that names the new bundle
            return HTMLResponse(index_path.read_text(encoding="utf-8"), headers={"Cache-Control": "no-cache"})
        return HTMLResponse("<h1>AgentQila Dashboard</h1><p>Static files not found.</p>")

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
        # Serve React build assets (JS/CSS bundles at /assets/)
        assets_dir = STATIC_DIR / "assets"
        if assets_dir.exists():
            from .static_assets import HashedAssets
            app.mount("/assets", HashedAssets(directory=str(assets_dir)), name="assets")

    # ── SSE real-time events ──────────────────────────────────────

    def _stream_version() -> Optional[int]:
        if _db is None:
            return None
        from context_compiler import catalog_store
        with _db._pool.connection() as conn:
            v = catalog_store.hierarchy_version(conn)
            conn.rollback()
        return v

    def _stream_resolve(principal: dict) -> dict:
        from context_compiler.dashboard.scope import resolve_stream
        if _db is None:
            raise RuntimeError("no database")
        return resolve_stream(_db, app.state.catalog_cache, principal)

    sse_manager.version_of = _stream_version
    sse_manager.resolve = _stream_resolve

    _EV_RUN_KEYS = ("run_id", "root_run_id")
    _ev_run_ws: dict = {}  # run id -> workspace (hits only: a run is attributed once and for all)

    def _event_tags(events: list) -> list:
        """Each event's workspace for the live stream: the one it carries (`workspace_id`, stamped by the pusher; a
        malformed one matches nobody), else its run's (a subagent run follows its root run's, as cc_runs_in), else
        None: unattributed (no run, an unknown run, a run with no workspace)."""
        from context_compiler import catalog_store as store
        from context_compiler.dashboard.scope import workspace_id as _ws_id
        tags: list = []
        lookups: dict = {}
        for e in events:
            raw = e.get("workspace_id") or e.get("workspace")
            if isinstance(raw, str) and raw.strip():
                tags.append(_ws_id(raw))
                continue
            rid = next((str(e[k]) for k in _EV_RUN_KEYS if e.get(k)), "")
            if rid and _UUID_RE.fullmatch(rid):
                tags.append(("run", rid))
                lookups[rid] = _ev_run_ws.get(rid)
            else:
                tags.append(None)
        missing = [r for r, w in lookups.items() if w is None]
        if missing and _db is not None:
            try:
                with _db._pool.connection() as conn:
                    for rid in missing:
                        row = conn.execute(store.RUN_WORKSPACE_SQL, {"id": rid}).fetchone()
                        if row:
                            lookups[rid] = row[0]
                            if len(_ev_run_ws) >= 4096:
                                _ev_run_ws.clear()
                            _ev_run_ws[rid] = row[0]
                    conn.rollback()
            except Exception:
                pass  # an unreadable lookup leaves the event unattributed
        return [lookups.get(t[1]) if isinstance(t, tuple) else t for t in tags]

    async def _broadcast_scoped(data: dict) -> None:
        """Broadcast to the live stream; with scoped (shared mode) subscribers each event carries its workspace."""
        if not sse_manager.has_scoped:
            await sse_manager.broadcast(data)
            return
        batch = data.get("type") == "batch" and isinstance(data.get("events"), list)
        events = data["events"] if batch else [data]
        tags = await run_in_threadpool(_event_tags, events)
        await sse_manager.broadcast(data, tags if batch else tags[0])

    @app.get("/api/events")
    async def sse_events(request: Request):
        from context_compiler.dashboard.scope import current_scope
        sc = current_scope()
        if install_mode == "shared" and (sc is None or "stream" not in sc):
            queue = sse_manager.subscribe(scoped=True, access={"workspaces": [], "org_wide": False, "version": None})
        elif sc is not None and "stream" in sc:  # shared mode: the workspaces the principal works in
            queue = sse_manager.subscribe(getattr(request.state, "user", None), sc["stream"], scoped=True)
        else:  # local mode: every event to every subscriber
            queue = sse_manager.subscribe()

        async def event_stream():
            try:
                while True:
                    data = await queue.get()
                    yield f"data: {json.dumps(data)}\n\n"
            except asyncio.CancelledError:
                pass
            finally:
                sse_manager.unsubscribe(queue)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ── REST analytics endpoints ──────────────────────────────────

    @app.get("/api/stats")
    def get_stats(run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800),
                        session: str = Query(default="", max_length=64)):
        """Summary stats for the dashboard header (last 24 hours). With ?run= ?runs= ?session=: the telemetry of those
        runs' whole life (shared scope, docs/handoff/c3-ui-compression-scope/shared-scope.md)."""
        if not _db:
            return {"error": "No database configured"}
        bad, sc = _scope_request(run, runs, session)
        if bad:
            return bad
        if sc is None:
            return _db.query_stats()
        return _series_endpoint("stats", lambda f: _db.query_stats(f["run_ids"]), sc)

    @app.get("/api/telemetry")
    async def get_telemetry(
        request: Request,
        limit: int = Query(default=100, le=1000),
        agent_id: str = Query(default=""),
        source_type: str = Query(default=""),
    ):
        """Recent telemetry packets."""
        await _audit_log("list_telemetry", "", request)
        if not _db:
            return []
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(_db.query_telemetry, limit=limit, agent_id=agent_id, source_type=source_type)

    @app.get("/api/telemetry/timeseries")
    def get_timeseries(
        metric: str = Query(default="compression_ratio"),
        interval: str = Query(default="1h"),
        hours: int = Query(default=24),
    ):
        """Time series data for charts."""
        if not _db:
            return []
        allowed_metrics = {
            "compression_ratio", "quality_score", "latency_ms",
            "input_tokens", "output_tokens", "pii_count",
        }
        if metric not in allowed_metrics:
            return {"error": f"Invalid metric. Allowed: {sorted(allowed_metrics)}"}
        return _db.query_timeseries(metric=metric, interval=interval, hours=hours)

    @app.get("/api/agents")
    def get_agents():
        """Per-agent stats."""
        if not _db:
            return []
        return _db.query_agents()

    @app.get("/api/safety")
    def get_safety(run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800),
                   session: str = Query(default="", max_length=64)):
        """PII and guardrail summary: the last 24 hours overall, or (?run= ?runs= ?session=) the lifetime of those runs
        from the rows that carry a run id, with the runs behind the figures."""
        bad, sc = _scope_request(run, runs, session)
        if bad:
            return bad
        if sc is not None:
            return _series_endpoint("safety", lambda f: _db.query_safety(run_ids=f["run_ids"]), sc)
        if not _db:
            return {}
        from context_compiler import view_level as _vl
        level = _vl.current_set()
        if level is not None:  # a department's or the org's run set (X-CC-Level): 24 h of the rows placed in those runs
            d, err = _run_call(_db, lambda: _rc("/api/safety", {}, 15, lambda: _db.query_safety(runs_filter=level), f=level))
            return err or {**d, **_vl.label(level)}
        return _rc("/api/safety", {}, 15, _db.query_safety, org_only=True)

    @app.get("/api/data-handled")
    def get_data_handled(days: int = Query(default=7, ge=1, le=30), compare: bool = Query(default=False)):
        """The 'Data handled' strip: what the pattern rules found in traffic, how it was handled, and the vault's use.
        Org-wide (the telemetry rows carry no run key); detected by pattern rules, not a legal classification."""
        if not _db:
            return {}
        d, err = _run_call(_db, lambda: _rc("/api/data-handled", {"days": days}, 15, lambda: _db.query_data_handled(days), org_only=True))
        if err:
            return err
        out = {**d, "vault_key": _vault_key_present()}
        if compare:
            # The same counts for the `days` before this window: the Trend column (an overall total, as the rest)
            prev, perr = _run_call(_db, lambda: _rc("/api/data-handled", {"days": days, "part": "prev"}, 15,
                                                    lambda: _db.query_data_handled(days, offset=days), org_only=True))
            if perr is None:
                out["trend"] = data_handled_trend(d, prev)
        return out

    @app.get("/api/alerts/stuck")
    def get_stuck_alerts(state: str = Query(default="open", pattern="^(open|resolved)$"),
                         days: int = Query(default=7, ge=1, le=30), clients: str = Query(default="", max_length=600)):
        """Stuck agents, tool calls and model calls (stuck_alerts.py): the open episodes, or those resolved within
        `days`. Workspace-scoped: shared mode keeps the caller's workspace's rows only; local mode lists every
        workspace's, labelled. Cached 15 s per workspace, clients, state and days."""
        bad, cl = parse_client_param(clients)
        if bad:
            return bad
        return _series_endpoint(f"stuck-alerts:{state}:{days}", lambda f: _db.query_stuck_alerts(state, days, f),
                                clients=cl)

    def _stuck_workspace() -> str:
        from context_compiler.stuck_alerts import WS_DEFAULT as _WSD
        f = _workspace_runs_filter()
        return str((f or {}).get("workspace") or _WSD)

    def _ws_settings_access(request: Request):
        """(workspace, readable, writable, refusal) for the per-workspace settings routes (stuck alerts, readiness,
        protection). Local mode: the default workspace; writable = the role's `config`. Shared mode: the workspace
        must be named in X-CC-Workspace (absent or blank: 403 workspace_required, never ws_default) and the caller
        must work in it (scope.is_member: an existing workspace of the caller's own org, directly, by group or as
        its org admin); a typo id and another org's id get the same 403 workspace_not_in_scope. Writable also needs
        workspace admin (catalog.ws_admin, which includes the org admin) and the role's `config`."""
        from starlette.responses import JSONResponse as _JR
        from context_compiler.dashboard.auth import Role as _Role
        u = getattr(request.state, "user", None) or {}
        has_config = bool(u) and _Role.has_permission(str(u.get("role") or ""), "config")
        if app.state.install_mode != "shared":
            return _stuck_workspace(), True, has_config, None
        raw = request.headers.get("x-cc-workspace")
        if raw is None or not str(raw).strip():
            return None, False, False, _JR(status_code=403, content={
                "error": "workspace_required", "reason": "name the workspace (X-CC-Workspace) for this setting"})
        from context_compiler import catalog as _cat
        from context_compiler.dashboard import scope as _scope_mod
        sc = _scope_mod.current_scope() or {}
        ws = str(sc.get("workspace") or "").strip()
        snap, who2 = sc.get("snapshot"), sc.get("principal2")
        member = bool(ws) and snap is not None and isinstance(who2, dict) and _scope_mod.is_member(snap, who2, ws)
        if member and _db is not None:  # an org admin reaches every active workspace: not another org's
            try:
                with _db._pool.connection() as conn:  # owner: other orgs' ids; tenant role: RLS hides them
                    outside = _scope_mod.other_org_workspaces(conn, who2)
                    seen = conn.execute("SELECT 1 FROM cc_workspaces WHERE workspace_id = %s", (ws,)).fetchone()
                    conn.rollback()
                member = seen is not None and ws not in outside
            except Exception:
                member = False  # cannot tell: refuse (fail closed)
        if not member:
            return None, False, False, _JR(status_code=403, content={
                "error": "workspace_not_in_scope", "reason": "that workspace is not one you work in"})
        return ws, True, has_config and _cat.ws_admin(snap, who2, ws), None

    def _scoped_workspace(request: Request, write: bool = False):
        """(workspace, None) or (None, 403 response); `write` also needs workspace admin + `config`."""
        from starlette.responses import JSONResponse as _JR
        ws, _readable, writable, refused = _ws_settings_access(request)
        if refused is not None:
            return None, refused
        if write and not writable:
            return None, _JR(status_code=403, content={"error": "ws_admin_required",
                                                       "reason": "changing workspace settings needs workspace admin"})
        return ws, None

    @app.get("/api/alerts/stuck/settings")
    def get_stuck_settings(request: Request):
        """The stuck-alert settings of the caller's workspace: install defaults, its override, the effective values and
        the limits (a workspace may only tighten; no threshold above 25 minutes)."""
        ws, refused = _scoped_workspace(request)
        if refused is not None:
            return refused
        d, err = _run_call(_db, lambda: _db.stuck_settings_view(ws))
        return err or d

    @app.put("/api/alerts/stuck/settings")
    async def put_stuck_settings(request: Request):
        """Replace the caller's workspace override (JSON settings object; {} clears it). Validated by the core (only
        tighten, names validated, within bounds): 422 with every refused field. The audit row is written first; the
        change is not applied when it cannot be recorded."""
        import json as _json
        from starlette.concurrency import run_in_threadpool
        from starlette.responses import JSONResponse as _JR
        if not _db or getattr(_db, "read_only", False):
            return _bad(503, "no writable database: stuck-alert settings cannot be changed")
        ws, refused = _scoped_workspace(request, write=True)
        if refused is not None:
            return refused
        try:
            body = await request.json()
        except Exception:
            return _bad(400, "send a JSON object of settings")
        if not isinstance(body, dict) or len(_json.dumps(body)) > 20_000:
            return _bad(400, "send a JSON object of settings (at most 20 kB)")
        from context_compiler import stuck_alerts as _sa
        try:
            pre = _sa.resolve(body)
        except RuntimeError as e:
            return _bad(503, str(e))
        if not pre.get("ok"):
            errs = pre.get("errors") or []
            forbid = [e.split(":", 1)[1].split("(")[0].strip() for e in errs if str(e).startswith("install_forbids")]
            return _JR(status_code=422, content={"error": "install_forbids" if forbid else "invalid settings",
                                                 "fields": forbid, "errors": errs})
        u =getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")
        try:
            await _audit_write_strict(actor, "stuck_settings_change", ws, request,
                                      detail=_json.dumps(body, sort_keys=True)[:2000])
        except Exception:
            return _bad(503, "the change could not be audit-logged, so it was not applied")
        r = await run_in_threadpool(lambda: _db.stuck_settings_save(ws, body, actor))
        if not r.get("ok"):
            return _JR(status_code=422, content={"error": "invalid settings", "errors": r.get("errors")})
        with _ttl_lock:
            for k in [k for k in _ttl_cache if str(k).startswith("stuck-alerts:")]:
                del _ttl_cache[k]
        return await run_in_threadpool(lambda: _db.stuck_settings_view(ws))

    @app.get("/api/settings/readiness")
    def get_readiness_settings(request: Request):
        """Task readiness settings of the caller's workspace (B9): the install mode and the locked minimum, the
        workspace override, the effective mode and the scope that set it."""
        ws, refused = _scoped_workspace(request)
        if refused is not None:
            return refused
        d, err = _run_call(_db, lambda: _db.readiness_settings_view(ws))
        return err or d

    @app.put("/api/settings/readiness")
    async def put_readiness_settings(request: Request):
        """Replace the caller's workspace readiness override ({"mode": ...}; {} clears it). Below the install minimum
        is refused (422 install_forbids). Audited first; not applied when the audit row cannot be written."""
        import json as _json
        from starlette.concurrency import run_in_threadpool
        from starlette.responses import JSONResponse as _JR
        from context_compiler.readiness import config as _rc
        if not _db or getattr(_db, "read_only", False):
            return _bad(503, "no writable database: readiness settings cannot be changed")
        ws, refused = _scoped_workspace(request, write=True)
        if refused is not None:
            return refused
        try:
            body = await request.json()
        except Exception:
            return _bad(400, "send a JSON object of settings")
        if not isinstance(body, dict) or len(_json.dumps(body)) > 2_000:
            return _bad(400, "send a JSON object of settings (at most 2 kB)")
        errs = _rc.validate_override(body, _rc.install_config().minimum)
        if errs:
            forbid = any(str(e).startswith("install_forbids") for e in errs)
            return _JR(status_code=422, content={"error": "install_forbids" if forbid else "invalid settings",
                                                 "errors": errs})
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")
        try:
            await _audit_write_strict(actor, "readiness_settings_change", ws, request,
                                      detail=_json.dumps(body, sort_keys=True)[:2000])
        except Exception:
            return _bad(503, "the change could not be audit-logged, so it was not applied")
        r = await run_in_threadpool(lambda: _db.readiness_settings_save(ws, body, actor))
        if not r.get("ok"):
            return _JR(status_code=422, content={"error": "invalid settings", "errors": r.get("errors")})
        return await run_in_threadpool(lambda: _db.readiness_settings_view(ws))

    # ---- Settings > Evaluation: the judging switch (eval_judging.py; Rust registry cc-safety eval_judging) ----------
    def _judging_inputs(ws: str):
        """(privacy mode, content storage on or None, org ceiling) of one workspace: the Protection resolver's answer."""
        from context_compiler import eval_judging as _ejs, instance_settings as _is, protection_settings as _pset
        st = _proxy_status() or {}
        floor = _pset.install_floor(st.get("recording") if st.get("reachable") else None)
        org, row = _db.protection_rows(ws)
        mode, store = _ejs.protection_context(floor, org, row)
        return mode, store, _is.effective("CC_EVAL_JUDGING_CEILING")

    @app.get("/api/settings/evaluation")
    def get_evaluation_settings(request: Request):
        """The judging switch of the caller's workspace: the three-way mode, every setting with its source and lock,
        the mode actually in force (and why it was lowered), the content blockers, the price, today's spend against the
        cap, the last scheduler run, and whether the key variable is set (never the key)."""
        ws, refused = _scoped_workspace(request)
        if refused is not None:
            return refused
        if not _db:
            return _bad(503, "no database: evaluation settings unavailable")
        mode, store, ceiling = _judging_inputs(ws)
        can = _ws_settings_access(request)[2]
        d, err = _run_call(_db, lambda: _db.eval_judging_view(ws, mode, store, ceiling, can))
        return err or d

    @app.put("/api/settings/evaluation")
    async def put_evaluation_settings(request: Request):
        """Change judging settings ({"values": {name: value | null}}; null reverts one). Validated and gated in Rust: a
        change to `content` is refused (422 content_not_allowed, with the exact reasons) when the privacy mode is Sealed,
        content storage is off, the price is unknown, the key variable is not set or the org ceiling is lower. Audited first
        (action evaluation_judging_change): nothing changes when the audit row cannot be written. Needs workspace admin +
        the config privilege."""
        import json as _json
        from starlette.concurrency import run_in_threadpool
        from starlette.responses import JSONResponse as _JR
        from context_compiler import eval_judging as _ejs
        if not _db or getattr(_db, "read_only", False):
            return _bad(503, "no writable database: evaluation settings cannot be changed")
        ws, refused = _scoped_workspace(request, write=True)
        if refused is not None:
            return refused
        try:
            body = await request.json()
        except Exception:
            return _bad(400, 'send {"values": {...}}')
        vals = body.get("values") if isinstance(body, dict) else None
        if not isinstance(vals, dict) or not vals or len(_json.dumps(body)) > 4_000:
            return _bad(400, 'send {"values": {name: value}} (at most 4 kB)')
        mode, store, ceiling = await run_in_threadpool(lambda: _judging_inputs(ws))
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")
        try:  # a dry run first: an invalid or refused change is answered before anything is audited or written
            await run_in_threadpool(lambda: _db.eval_judging_save(ws, vals, actor, mode, store, ceiling, dry_run=True))
        except _ejs.JudgingError as e:
            return _JR(status_code=e.status, content={"error": e.code, "errors": e.errors})
        try:
            await _audit_write_strict(actor, "evaluation_judging_change", ws, request, detail=_json.dumps(vals, sort_keys=True)[:2000])
        except Exception:
            return _bad(503, "the change could not be audit-logged, so it was not applied")
        try:
            await run_in_threadpool(lambda: _db.eval_judging_save(ws, vals, actor, mode, store, ceiling))
        except _ejs.JudgingError as e:
            return _JR(status_code=e.status, content={"error": e.code, "errors": e.errors})
        return await run_in_threadpool(lambda: _db.eval_judging_view(ws, mode, store, ceiling, True))

    @app.post("/api/eval/judge/test")
    async def post_eval_judge_test(request: Request):
        """Test judge: ONE tiny capped call (at most 24 output tokens, a fixed 'ping' prompt, no stored content) with the
        workspace's resolved judge settings; answers latency, tokens and cost. Workspace admin + config, one call per 10 s,
        audited first. The only place a judge is called on a click."""
        from starlette.concurrency import run_in_threadpool
        from context_compiler import eval_judging as _ejs, instance_settings as _is
        if not _db or getattr(_db, "read_only", False):
            return _bad(503, "no writable database: the judge cannot be tested")
        ws, refused = _scoped_workspace(request, write=True)
        if refused is not None:
            return refused
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")
        try:
            await _audit_write_strict(actor, "evaluation_judge_test", ws, request, detail="{}")
        except Exception:
            return _bad(503, "the test could not be audit-logged, so it was not run")

        def go():
            values = _db.eval_judging_values(ws, _is.effective("CC_EVAL_JUDGING_CEILING"))
            return _ejs.run_judge_test(values, os.environ)
        return await run_in_threadpool(go)

    from context_compiler import probe_api as _probe_api  # safety probes (E4): library, runs, compare; the run is audited first
    _probe_api.register_routes(app, lambda: _db, _scoped_workspace, _audit_write_strict, _bad)
    from context_compiler import eval_pipeline_api as _pipe_api  # async evaluation pipeline (E8): coverage, status, retry, jobs
    _pipe_api.register_routes(app, lambda: _db, _audit_write_strict, _scoped_workspace, _judging_inputs,
                              lambda: getattr(app.state, "eval_pipeline", None))
    from context_compiler import judge_api as _judge_api  # judges, rules, collections, execution log (flag judges_rules; 404 while it is off)
    _judge_api.register_routes(app, lambda: _db, _audit_write_strict, _scoped_workspace, _judging_inputs,
                               lambda: getattr(app.state, "judge_engine", None))
    from context_compiler import integrations_api as _integrations_api  # connector framework (flag connectors; 404 while it is off)
    _integrations_api.register_routes(app, lambda: _db, _audit_write_strict)

    @app.on_event("startup")
    async def _connector_delivery_worker() -> None:
        """The connector delivery loop (E5): ships audit events and guard decisions to enabled sinks and alerts to enabled alert
        connectors. Idle (one cheap query every few seconds) until a connector is enabled; CC_CONNECTOR_WORKER=0 turns it off."""
        if os.environ.get("CC_CONNECTOR_WORKER", "").strip() == "0" or _db is None or not hasattr(_db, "_pool"):
            return
        from context_compiler import integrations_worker as _iw
        worker = _iw.DeliveryWorker(lambda: _db._pool.connection())
        app.state.connector_worker = worker
        worker.start()

    @app.on_event("shutdown")
    async def _connector_delivery_worker_stop() -> None:
        w = getattr(app.state, "connector_worker", None)
        if w is not None:
            w.stop()
    from context_compiler import models_api as _models_api  # model connections and role bindings (E16)
    _models_api.register_routes(app, lambda: _db, _audit_write_strict, _scoped_workspace, _judging_inputs)
    from context_compiler import enforcement_coverage_api as _coverage_api  # enforcement coverage (flag enforcement_coverage, default on; 404 while off)
    _coverage_api.register_routes(app, lambda: _db, _audit_write_strict, _scoped_workspace)
    from context_compiler import pilot_report as _pilot_report  # pilot value report (GET /api/reports/pilot)
    _pilot_report.register_routes(app, lambda: _db, lambda: _workspace_runs_filter())  # resolved when called (defined below)
    from context_compiler import capability_coverage_api as _capability_api  # capability coverage matrix (same gate as enforcement coverage)
    _capability_api.register_routes(app, lambda: _db, _scoped_workspace)
    from context_compiler import reconcile_api as _reconcile_api  # invoice reconciliation: import a usage export, compare per day and model
    _reconcile_api.register_routes(app, lambda: _db, _audit_write_strict)
    from context_compiler import eval_trace_view as _trace_view  # evaluation trace viewer (E7): spans with their scores
    _trace_view.register_routes(app, lambda: _db, _scoped_workspace, _judging_inputs, _can_view_content, _is_uuid, _bad)

    @app.get("/api/settings/instance")
    def get_instance_settings():
        """The admin-editable instance settings: per item the effective value, where it came from (env var > ui >
        default), whether an environment variable locks it, and whether a change applies live or after a restart."""
        from context_compiler import instance_settings as _is
        try:
            d = _db.instance_settings_view(os.environ, _is.started()) if _db else _is.view(None, os.environ, _is.started())
        except Exception as e:
            logger.warning("instance settings view failed: %s", type(e).__name__)
            d = _is.view(None, os.environ, _is.started())
        return d

    @app.get("/api/settings/presets")
    def get_setting_presets():
        """The presets (solo, team, org, regulated) from the Rust table, each with what it would change here and why it cannot run
        here (a shared preset on a loopback-only install). Read only: applying one is the registry settings' own PUT."""
        from context_compiler import instance_settings as _is
        return _is.presets_view(get_instance_settings()["items"], os.environ)

    @app.get("/api/settings/story")
    def get_settings_story():
        """The settings story: chapters of plain titles, each registry setting joined to its live item."""
        from context_compiler import instance_settings as _is
        return _is.story(get_instance_settings()["items"])

    async def _instance_setting_change(request: Request, name: str, value, clear: bool):
        import json as _json
        from starlette.concurrency import run_in_threadpool
        from starlette.responses import JSONResponse as _JR
        from context_compiler import instance_settings as _is
        if not _db or getattr(_db, "read_only", False):
            return _bad(503, "no writable database: instance settings cannot be changed")
        if name not in _is.names():
            return _JR(status_code=422, content={"error": "not editable here", "reason": "not_editable"})
        if name in _is.MANAGED_ELSEWHERE:  # debug mode holds live requests: only the Debug setup switch (typed confirmation, auto-off, audit) changes it
            return _JR(status_code=409, content={"error": f"{name} is changed on its own page: {_is.MANAGED_ELSEWHERE[name]}", "reason": "managed_elsewhere"})
        if not clear:
            from context_compiler import _core
            if not isinstance(value, (str, int)) or isinstance(value, bool):
                return _JR(status_code=422, content={"error": "invalid value", "reason": "send the value as a string"})
            # The Rust registry decides what a set environment variable means for this setting: a lock (409), a default,
            # or an installation ceiling the UI may only narrow (422 with the reason).
            ok, res = _core.instance_setting_validate_env(name, value if isinstance(value, str) else str(value),
                                                          os.environ.get(name))
            if not ok and res == "locked":
                return _JR(status_code=409, content={"error": f"{name} is set by an environment variable; change it there",
                                                     "reason": "locked"})
            if not ok:
                return _JR(status_code=422, content={"error": "invalid value", "reason": res})
            try:  # a secret setting is stored encrypted: without the installation key it is refused, never stored in the clear
                _core.instance_setting_seal(name, res, (os.environ.get("CC_ENCRYPTION_KEY") or "").strip() or None)
            except ValueError:
                return _JR(status_code=409, content={"error": "set CC_ENCRYPTION_KEY (64 hex characters) before storing this secret setting",
                                                     "reason": "encryption_key_missing"})
            value = res
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")
        try:
            await _audit_write_strict(actor, "instance_setting_change", name, request,
                                      detail=_json.dumps({"name": name, "value": None if clear else _is.display_value(name, value)}, sort_keys=True))
        except Exception:
            return _bad(503, "the change could not be audit-logged, so it was not applied")
        try:
            if clear:
                await run_in_threadpool(lambda: _db.instance_setting_clear(name, actor))
            else:
                await run_in_threadpool(lambda: _db.instance_setting_save(name, value, actor))
        except Exception as e:
            logger.warning("instance setting change failed: %s", type(e).__name__)
            return _bad(503, "the setting could not be stored")
        return await run_in_threadpool(get_instance_settings)

    @app.put("/api/settings/instance/{name}")
    async def put_instance_setting(name: str, request: Request):
        """Store a UI value for an editable instance setting ({"value": "..."}). 422 for an unknown, secret or
        invalid value, 409 when an environment variable sets it. Audited first; not applied if the audit fails."""
        import json as _json
        try:
            body = await request.json()
        except Exception:
            return _bad(400, 'send {"value": "..."}')
        if not isinstance(body, dict) or "value" not in body or len(_json.dumps(body)) > 2_000:
            return _bad(400, 'send {"value": "..."} (at most 2 kB)')
        return await _instance_setting_change(request, name, body["value"], clear=False)

    @app.delete("/api/settings/instance/{name}")
    async def delete_instance_setting(name: str, request: Request):
        """Remove the stored UI value (back to default). Never stored is fine: 200, audited as a no-op."""
        return await _instance_setting_change(request, name, None, clear=True)

    from context_compiler.dashboard import setup_api as _setup_api  # admin Setup screen: mode, preset, adopters, export (same registry write path)
    _setup_api.register_routes(app, _instance_setting_change, get_instance_settings)

    def _feature_linked(shared: bool) -> dict:
        """The on/off state of the features whose switch another page owns, when it is cheap to read."""
        linked: dict = {}
        if shared and _db is not None and hasattr(_db, "_pool"):
            try:
                from context_compiler import capmesh_sync as _cm
                with _db._pool.connection() as c:
                    row = _cm.get(c)
                    c.rollback()
                linked["capmesh_registry"] = {"state": ("on" if row["enabled"] else "off") if row else "off",
                                              "detail": None if row else "No registry is configured."}
            except Exception as e:
                logger.warning("features: capmesh state failed: %s", type(e).__name__)
        try:
            rec = (_proxy_status() or {}).get("recording")
            if isinstance(rec, dict) and "store_content" in rec:
                linked["content_capture"] = {"state": "on" if rec.get("store_content") else "off", "detail": "As the proxy runs now."}
        except Exception as e:
            logger.warning("features: proxy state failed: %s", type(e).__name__)
        return linked

    @app.get("/api/switchboard")
    def get_switchboard():
        """Account > Features: every switchable capability with its state, last change, effect, cost and env lock. Edits go
        through PUT /api/settings/instance/{name}; a switch another page owns is linked, with its state when it is cheap to read."""
        from context_compiler import features as _features
        shared = app.state.install_mode == "shared"
        linked = _feature_linked(shared)
        try:
            items = get_instance_settings()["items"]
        except Exception:
            items = []
        return _features.view(items, os.environ, shared, linked)

    @app.get("/api/features/map")
    def get_feature_map():
        """The Feature Map table (Rust, cc-policy::features): id, pillar, edition, requires, default, kill switch, gate, owned
        pages and routes. Static; carries no per-install data."""
        from context_compiler import features as _features
        return _features.feature_map()

    def _feature_state_input(request: Request) -> dict:
        """The Feature Map input for this install and caller (settings, admin switches in force, linked states, permissions)."""
        from context_compiler import features as _features
        from context_compiler.dashboard.auth import Role as _Role
        shared = app.state.install_mode == "shared"
        u = getattr(request.state, "user", None) or {}
        perms = None
        if u:
            perms = [p for p in ("read", "content", "write", "delete", "config", "users", "audit", "restore")
                     if _Role.has_permission(str(u.get("role") or ""), p)]
        from context_compiler import feature_scope as _fscope
        from context_compiler.dashboard import scope as _scope_mod
        cur = _scope_mod.current_scope() or {}
        # admin switches in force for the caller: the install's, their org's and their workspace's (cached a few seconds)
        off = _fscope.narrowings(_db, str(cur.get("workspace") or ""), shared)
        return _features.state_input_with(shared, os.environ, off, _feature_linked(shared), perms)

    @app.get("/api/features/state")
    def get_feature_state(request: Request):
        """The Feature Map resolved for this install and caller: [{id, edition, available, enabled, allowed, reason}] (Rust
        feature_state). Editions are reported, not enforced: a Community install has every row available."""
        from context_compiler import features as _features
        inp = _feature_state_input(request)
        return {"edition": inp["edition"], "enforce_edition": inp["enforce_edition"], "shared": app.state.install_mode == "shared", "states": _features.states(inp)}

    from context_compiler import system_map_api as _system_map_api  # GET /api/system/map: how the pieces connect (Rust builds it)
    _system_map_api.register_routes(app, lambda: _db, _feature_state_input, lambda: _proxy_status(), lambda: _workspace_runs_filter(),
                                    _scoped_workspace, _judging_inputs)

    from context_compiler import admin_flow_api as _admin_flow_api  # GET /api/admin/flow: the Admin console's setup order and page links (Rust table)
    _admin_flow_api.register_routes(app)

    from context_compiler import onboarding_api as _onboarding_api  # GET/POST /api/onboarding: the Get started checklist (Rust rules, progress in the person's own prefs)
    def _onboarding_org_name():
        from context_compiler import catalog as _catalog
        if _db is None:
            return None
        with _db._pool.connection() as conn:
            row = conn.execute("SELECT name FROM cc_organizations WHERE org_id = %s", (_catalog.ORG_DEFAULT,)).fetchone()
            conn.rollback()
        return row[0] if row else None

    _onboarding_api.register_routes(app, lambda request: app.state.system_facts(request, app.state.install_mode == "shared"), _onboarding_org_name)

    def _active_admins() -> int:
        from context_compiler.dashboard import permissions as _permissions
        try:
            return sum(1 for u in users.list_users() if _permissions.org_admin(str(u.get("role") or "")) and u.get("active"))
        except Exception:
            return 0

    from context_compiler import feature_control_api as _feature_control_api  # admin switches: plan, switch, kill, approvals
    _feature_control_api.register_routes(app, lambda: _db, _audit_write_strict, _feature_linked, _active_admins)
    from context_compiler import ext_api as _ext_api  # extensions: install, review, enable per scope, kill (E10/E13)
    _ext_api.register_routes(app, lambda: _db, _audit_write_strict, _active_admins)
    from context_compiler import compliance_api as _compliance_api  # compliance frameworks: enable per scope, scan, attest, report
    _compliance_api.register_routes(app, lambda: _db, _audit_write_strict, lambda: _proxy_status())
    from context_compiler import community_api as _community_api  # the Community catalog (read; install reuses /api/extensions/install)
    _community_api.register_routes(app, lambda: _db)

    def _protection_view(request: Request, ws: str) -> dict:
        from context_compiler import protection_settings as _pset
        st = _proxy_status() or {}
        floor = _pset.install_floor(st.get("recording") if st.get("reachable") else None)
        org, row = _db.protection_rows(ws)
        can = _ws_settings_access(request)[2]  # the same decision the PUT makes
        try:  # what each client profile runs under here; a table that cannot be read leaves the list empty
            from context_compiler import client_profiles as _cp
            _cp.reload_if_changed()
            clients = _pset.client_results(floor, org, row, _cp.effective())
        except Exception:
            clients = {}
        return _pset.view_from(ws, floor, org, row, _pset.key_present(ws), can, clients)

    @app.get("/api/settings/protection")
    def get_protection_settings(request: Request):
        """Workspace Protection (privacy mode, content storage, debug logs): per field the effective value, the level it
        comes from, the lowest allowed value, and whether an encryption key is present (never the key)."""
        if not _db:
            return _bad(503, "no database: protection settings unavailable")
        ws, refused = _scoped_workspace(request)
        if refused is not None:
            return refused
        try:
            return _protection_view(request, ws)
        except Exception as e:
            return _bad(503, f"protection settings unavailable ({type(e).__name__})")

    @app.put("/api/settings/protection")
    async def put_protection_settings(request: Request):
        """Replace this workspace's protection overrides ({privacy_mode, content_storage, debug_logs}, null or absent =
        inherit; {} reverts all). Closed values; below the floor 422 install_forbids; Encrypted without a key 422
        encryption_key_missing. Audited first: nothing changes when the audit row cannot be written."""
        import json as _json
        from starlette.concurrency import run_in_threadpool
        from starlette.responses import JSONResponse as _JR
        from context_compiler import privacy_mode as _pm, protection_settings as _pset
        if not _db or getattr(_db, "read_only", False):
            return _bad(503, "no writable database: protection settings cannot be changed")
        ws, refused = _scoped_workspace(request, write=True)
        if refused is not None:
            return refused
        try:
            body = await request.json()
        except Exception:
            return _bad(400, "send a JSON object of settings")
        if not isinstance(body, dict) or len(_json.dumps(body)) > 2_000:
            return _bad(400, "send a JSON object of settings (at most 2 kB)")
        st = _proxy_status() or {}
        floor = _pset.install_floor(st.get("recording") if st.get("reachable") else None)
        try:
            org, _row = await run_in_threadpool(lambda: _db.protection_rows(ws))
            override = _pset.validate(body, floor, org, _pset.key_present(ws))
        except _pset.ProtectionError as e:
            return _JR(status_code=e.status, content={"error": e.code, "errors": e.errors})
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")
        try:
            await _audit_write_strict(actor, "protection_settings_change", ws, request,
                                      detail=_json.dumps(override, sort_keys=True))
        except Exception:
            return _bad(503, "the change could not be audit-logged, so it was not applied")
        await run_in_threadpool(lambda: _db.protection_save(ws, override, actor))
        _pm.get_resolver().invalidate()
        return _protection_view(request, ws)

    # ── Response ladder by agent criticality (response_ladder.py; Rust: cc_baseline::ladder). The Anomalies page shows
    # the effective ladder with the level each cell comes from; a workspace admin edits the workspace override (it can
    # only tighten the organization's), an org admin edits the organization's. A save quotes the row's version.

    def _ladder_org(conn, ws: str) -> str:
        from context_compiler import catalog as _cat, response_ladder as _rl
        return _rl.org_of_workspace(conn, ws, _cat.ORG_DEFAULT)

    def _ladder_can_org(request: Request) -> bool:
        """Org admin: the Manage ceiling (`users`, admin only) and the `config` permission; local mode = the local admin."""
        from context_compiler.dashboard import permissions as _perm
        from context_compiler.dashboard.auth import Role as _Role
        u = getattr(request.state, "user", None) or {}
        role = str(u.get("role") or "")
        return bool(u) and _Role.has_permission(role, "config") and _perm.org_admin(role)

    def _ladder_view(request: Request, ws: str) -> dict:
        from context_compiler import response_ladder as _rl
        _w, _r, can_ws, _x = _ws_settings_access(request)
        with _db._pool.connection() as conn:
            org_id = _ladder_org(conn, ws)
            v = _rl.view(conn, org_id, ws, can_ws, _ladder_can_org(request))
            conn.rollback()
        return v

    @app.get("/api/anomaly/ladder")
    def get_anomaly_ladder(request: Request):
        """The response ladder of the caller's workspace: the Rust schema (tiers, steps, modes, bounds, defaults), the
        effective table with the source of every cell (default, org or workspace), both stored overrides with their
        versions, and whether the caller may edit each level."""
        if not _db:
            return _bad(503, "no database: the response ladder is unavailable")
        ws, refused = _scoped_workspace(request)
        if refused is not None:
            return refused
        try:
            return _ladder_view(request, ws)
        except Exception as e:
            return _bad(503, f"the response ladder is unavailable ({type(e).__name__})")

    async def _ladder_refusal(request: Request, ws: str, e):
        """422 / 409 / 400 with the `{field, code}` list; a conflict also carries the current view to merge onto."""
        from starlette.concurrency import run_in_threadpool
        from starlette.responses import JSONResponse as _JR
        content = {"error": e.code, "errors": e.errors}
        if e.code == "version_conflict":
            try:
                content["current"] = await run_in_threadpool(lambda: _ladder_view(request, ws))
            except Exception:
                pass
        return _JR(status_code=e.status, content=content)

    async def _put_ladder(request: Request, level: str):
        import json as _json
        from starlette.concurrency import run_in_threadpool
        from starlette.responses import JSONResponse as _JR
        from context_compiler import response_ladder as _rl
        if not _db or getattr(_db, "read_only", False):
            return _bad(503, "no writable database: the response ladder cannot be changed")
        ws, refused = _scoped_workspace(request, write=True)  # workspace admin + `config` (403 ws_admin_required)
        if refused is not None:
            return refused
        if level == "org" and not _ladder_can_org(request):
            return _JR(status_code=403, content={"error": "org_admin_required",
                                                 "reason": "changing the organization ladder needs an organization admin"})
        try:
            body = await request.json()
        except Exception:
            return _bad(400, "send {expected_version, config}")
        if not isinstance(body, dict) or set(body) - {"expected_version", "config"} or len(_json.dumps(body)) > 20_000:
            return _bad(400, "send {expected_version, config} (at most 20 kB)")
        expected = body.get("expected_version")
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")
        scope = _rl.ORG_SCOPE if level == "org" else ws

        def plan():
            with _db._pool.connection() as conn:
                org_id = _ladder_org(conn, ws)
                org_cfg = _rl.load_row(conn, org_id, _rl.ORG_SCOPE)["config"]
                before = _rl.load_row(conn, org_id, scope)
                cfg = _rl.validate(level, body.get("config"), org_cfg)
                if type(expected) is not int or expected < 0:
                    raise _rl.LadderError("expected_version_required", [], 400)
                if before["version"] != expected:
                    raise _rl.LadderError("version_conflict", [], 409)
                if level == "org":
                    _rl.check_org_against_workspaces(conn, org_id, cfg)
                conn.rollback()
                return org_id, cfg, before["config"]
        try:
            org_id, cfg, before_cfg = await run_in_threadpool(plan)
        except _rl.LadderError as e:
            return await _ladder_refusal(request, ws, e)
        except Exception as e:
            return _bad(503, f"the response ladder could not be checked ({type(e).__name__})")
        try:
            await _audit_write_strict(actor, _rl.AUDIT_ACTION, f"{org_id}/{scope}", request,
                                      detail=_rl.audit_detail(level, scope, before_cfg, cfg, expected))
        except Exception:
            return _bad(503, "the change could not be audit-logged, so it was not applied")

        def write():
            with _db._pool.connection() as conn:
                _rl.save(conn, org_id, scope, cfg, expected, actor)
                conn.commit()
        try:
            await run_in_threadpool(write)
        except _rl.LadderError as e:
            return await _ladder_refusal(request, ws, e)
        except Exception as e:
            return _bad(503, f"the response ladder could not be saved ({type(e).__name__})")
        return await run_in_threadpool(lambda: _ladder_view(request, ws))

    @app.put("/api/anomaly/ladder")
    async def put_anomaly_ladder(request: Request):
        """Replace this workspace's override ({expected_version, config}; {} config resets to inherit). Workspace admin."""
        return await _put_ladder(request, "workspace")

    @app.put("/api/anomaly/ladder/org")
    async def put_anomaly_ladder_org(request: Request):
        """Replace the organization's override. Organization admin; refused when a workspace override would end up
        looser than the new floor."""
        return await _put_ladder(request, "org")

    # ── Telemetry schema (docs/superpowers/specs/2026-11-14-telemetry-schema-rules-design.md): which fields leave, and
    # how (pseudonymize, mask, redact, ...), per workspace. Every rule is Rust (telemetry_rules); these routes read and
    # write the stored profile and ask Rust for the option lists and previews. Workspace admin + `config` throughout.

    def _telemetry_schema_view(ws: str) -> dict:
        from context_compiler import telemetry_rules as _tr
        with _db._pool.connection() as conn:
            p = _tr.load(conn, ws)
            conn.rollback()
        return {"workspace": ws, "profile": p, "digest": _tr.digest(p),
                "presets": [x["id"] for x in _tr.options().get("presets", [])]}

    @app.get("/api/telemetry/schema")
    def get_telemetry_schema(request: Request):
        """The caller's workspace telemetry schema profile (null when none), its digest and the preset names."""
        if not _db:
            return _bad(503, "no database: the telemetry schema is unavailable")
        ws, refused = _scoped_workspace(request, write=True)
        if refused is not None:
            return refused
        try:
            return _telemetry_schema_view(ws)
        except Exception as e:
            return _bad(503, f"telemetry schema unavailable ({type(e).__name__})")

    @app.put("/api/telemetry/schema")
    async def put_telemetry_schema(request: Request):
        """Replace the workspace's profile. Validated by Rust: invalid = 400 with the `{field, code}` list and nothing
        written. Audited (cc_privacy_audit in the same transaction; the dashboard audit log after the save landed). Returns the new digest
        and `pseudonyms_change` (whether pseudonyms already exported will no longer match)."""
        import json as _json
        from starlette.concurrency import run_in_threadpool
        from starlette.responses import JSONResponse as _JR
        from context_compiler import telemetry_rules as _tr
        if not _db or getattr(_db, "read_only", False):
            return _bad(503, "no writable database: the telemetry schema cannot be changed")
        ws, refused = _scoped_workspace(request, write=True)
        if refused is not None:
            return refused
        try:
            body = await request.json()
        except Exception:
            return _bad(400, "send the profile as a JSON object")
        if not isinstance(body, dict) or len(_json.dumps(body)) > 200_000:
            return _bad(400, "send the profile as a JSON object (at most 200 kB)")
        errs = _tr.validate(body)
        if errs:
            return _JR(status_code=400, content={"error": "invalid telemetry schema", "errors": errs})
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")

        def save():
            with _db._pool.connection() as conn:
                before = _tr.load(conn, ws)
                bad = _tr.save(conn, ws, body, actor)
                if bad:
                    conn.rollback()
                    return bad, None
                conn.commit()
                return None, before
        try:
            bad, before = await run_in_threadpool(save)
        except Exception:
            return _bad(503, "the telemetry schema could not be saved")  # no message: it may quote a stored value
        if bad:
            return _JR(status_code=400, content={"error": "invalid telemetry schema", "errors": bad})
        try:  # after the save landed: no audit row for a change that did not (cc_privacy_audit holds the chain itself)
            await _audit_write_strict(actor, "telemetry_schema_change", ws, request, detail=_tr.digest(body))
        except Exception:
            logger.warning("telemetry schema change saved but not written to the dashboard audit log")
        return {"workspace": ws, "digest": _tr.digest(body), "pseudonyms_change": _tr.pseudonyms_change(before, body)}

    @app.get("/api/telemetry/schema/options")
    def get_telemetry_schema_options(request: Request):
        """The option lists of the editor (fields and their allowed actions, presets, epochs, modes), from Rust."""
        ws, refused = _scoped_workspace(request, write=True)
        if refused is not None:
            return refused
        from context_compiler import telemetry_rules as _tr
        from context_compiler.dashboard import scope as _scope_mod
        return {**_tr.options(), "aggregate_blocked_pages": _scope_mod.aggregate_only_page_names()}

    def _self_attribution(request: Request, ws: str, me: str):
        """None when the proxy can attribute requests to the signed-in person, else a 409 `not_attributable`."""
        from starlette.responses import JSONResponse as _JR
        from context_compiler import telemetry_rules as _tr
        from context_compiler import workspace_store as _wst
        shared = app.state.install_mode == "shared"
        facts = None
        if shared and _db is not None and me not in _tr.SYNTHETIC_SUBS:
            try:
                with _db._pool.connection() as conn:
                    facts = _wst.principal_facts(conn, me)
                    conn.rollback()
            except Exception:
                facts = None
        reason = _tr.attribution_refusal(me, shared, facts)
        if reason is None:
            return None
        return _JR(status_code=409, content={"error": "not_attributable", "code": "not_attributable", "reason": reason})

    @app.get("/api/telemetry/schema/me")
    def get_telemetry_schema_me(request: Request):
        """The caller's own overrides (`users[<principal>]` of the workspace profile), the workspace rule each field is
        measured against with the actions the caller may choose (stricter or equal, from the Rust list), and what would
        leave for the caller (the Rust preview of a made-up record per signal). The principal is the signed-in one."""
        from context_compiler import telemetry_rules as _tr
        if not _db:
            return _bad(503, "no database: the telemetry schema is unavailable")
        ws, _readable, _writable, refused = _ws_settings_access(request)
        if refused is not None:
            return refused
        me = str((getattr(request.state, "user", None) or {}).get("sub") or "")
        if not me:
            return _bad(401, "sign in to see your telemetry settings")
        not_attr = _self_attribution(request, ws, me)
        if not_attr is not None:
            return not_attr
        try:
            with _db._pool.connection() as conn:
                stored = _tr.load(conn, ws)
                conn.rollback()
            profile = stored if stored is not None else _tr.preset("standard")
            opts = _tr.options()
            preview = {}
            for sig in dict.fromkeys(f["signal"] for f in opts.get("fields", [])):
                sample = {**_tr.synthetic_sample(opts, sig), "workspace": ws, "user": me}
                sample.update({k: v for k, v in _tr.installation_floor(str(sample.get("level") or "info")).items() if k != "level"})
                preview[sig] = _tr.preview(profile, sample)
            return {"workspace": ws, "principal": me, "digest": _tr.digest(stored),
                    "attributable": True, "overrides": (profile.get("users") or {}).get(me) or {},
                    "fields": _tr.self_view(opts, profile), "preview": preview,
                    # what the parameter selects need (a viewer cannot read .../options): lists from Rust, key NAMES only
                    "params": {k: opts.get(k) for k in ("epochs", "time_buckets", "max_mask_keep")},
                    "recipients": [{"key_id": r.get("key_id")} for r in (profile.get("recipients") or []) if isinstance(r, dict)]}
        except Exception as e:
            return _bad(503, "telemetry settings are unavailable")

    @app.put("/api/telemetry/schema/me")
    async def put_telemetry_schema_me(request: Request):
        """Replace the caller's own override rules: body `{rules: {"<signal>:<name>": {action, params}}}`. The person is
        always the signed-in principal (a body that names anyone else is refused). Only `users[<principal>]` of the
        workspace profile changes; the full profile is validated by Rust (no loosening, no content or floor-forbidden
        field) and a refusal writes nothing. Audited with the person as actor."""
        import json as _json
        from starlette.concurrency import run_in_threadpool
        from starlette.responses import JSONResponse as _JR
        from context_compiler import telemetry_rules as _tr
        if not _db or getattr(_db, "read_only", False):
            return _bad(503, "no writable database: telemetry settings cannot be changed")
        ws, _readable, _writable, refused = _ws_settings_access(request)
        if refused is not None:
            return refused
        me = str((getattr(request.state, "user", None) or {}).get("sub") or "")
        if not me:
            return _bad(401, "sign in to change your telemetry settings")
        not_attr = _self_attribution(request, ws, me)
        if not_attr is not None:
            return not_attr
        limit = 64 * 1024
        try:
            if int(request.headers.get("content-length") or 0) > limit:
                return _bad(413, "send at most 64 kB")
            raw = await request.body()
            if len(raw) > limit:
                return _bad(413, "send at most 64 kB")
            body = _json.loads(raw)
        except Exception:
            return _bad(400, "send {rules: {...}} as a JSON object")
        if not isinstance(body, dict) or set(body) != {"rules"}:
            return _bad(400, "send only {rules: {...}}: your settings are always your own")
        rules = body["rules"]

        def save():
            with _db._pool.connection() as conn:
                errs, before, after = _tr.update_user_rules(conn, ws, me, rules, me)
                if errs:
                    conn.rollback()
                    return errs, None, None
                conn.commit()
                return None, before, after
        try:
            errs, before, after = await run_in_threadpool(save)
        except Exception:
            return _bad(503, "your telemetry settings could not be saved")  # no message: it may quote a stored value
        if errs:
            return _JR(status_code=400, content={"error": "invalid telemetry settings", "errors": errs})
        try:
            await _audit_write_strict(me, "telemetry_schema_change", ws, request, detail=_tr.digest(after))
        except Exception:
            logger.warning("telemetry settings change saved but not written to the dashboard audit log")
        return {"workspace": ws, "principal": me, "digest": _tr.digest(after),
                "pseudonyms_change": _tr.pseudonyms_change(before, after)}

    @app.get("/api/telemetry/schema/preset/{name}")
    def get_telemetry_schema_preset(name: str, request: Request):
        """A built-in preset (standard, pseudonymised, strict) as profile JSON, expanded by Rust; the editor loads it."""
        ws, refused = _scoped_workspace(request, write=True)
        if refused is not None:
            return refused
        from context_compiler import telemetry_rules as _tr
        p = _tr.preset(name)
        if p is None:
            return _bad(404, "unknown preset")
        return p

    @app.post("/api/telemetry/schema/preview")
    async def post_telemetry_schema_preview(request: Request):
        """What a synthetic record would export under `profile`: body {profile, sample, client?, user?}, answered by
        the Rust guard (a fixed preview key, never the installation's). The installation floor applies."""
        from starlette.concurrency import run_in_threadpool
        from context_compiler import telemetry_rules as _tr
        ws, refused = _scoped_workspace(request, write=True)
        if refused is not None:
            return refused
        try:
            body = await request.json()
        except Exception:
            return _bad(400, "send {profile, sample}")
        profile, sample = (body.get("profile"), body.get("sample")) if isinstance(body, dict) else (None, None)
        if not isinstance(profile, dict) or not isinstance(sample, dict):
            return _bad(400, "send {profile, sample} as JSON objects")
        sample = {**sample, "workspace": ws}
        for k in ("client", "user"):
            if isinstance(body.get(k), str):
                sample[k] = body[k]
        sample.update({k: v for k, v in _tr.installation_floor(str(sample.get("level") or "info")).items()
                       if k != "level"})  # this installation's works-council / disabled floor, whatever the body says
        try:
            return await run_in_threadpool(lambda: _tr.preview(profile, sample))
        except ValueError:
            return _bad(400, "invalid preview sample")

    @app.get("/api/quality-alerts")
    def get_quality_alerts(limit: int = Query(default=50, le=200),
                           range: Optional[str] = Query(default=None, pattern="^(24h|7d|30d)$")):
        """Recent automated quality-drift alerts (see check_quality_drift). `range`: only alerts raised in that window."""
        if not _db:
            return []
        since = None
        if range:
            from datetime import datetime, timedelta, timezone
            since = datetime.now(timezone.utc) - timedelta(hours=FA_RANGES[range][0])
        return _db.query_quality_alerts(limit, since=since)

    @app.post("/api/push")
    async def push_event(request: Request):
        """Receive telemetry events and broadcast them to all SSE clients.

        Body is either one event object (legacy, broadcast unchanged) or a
        JSON list of events (DashboardPusher batches), which is broadcast
        as ONE SSE message `{"type": "batch", "events": [...]}` so a burst
        of hundreds of packets costs the browser one message, not hundreds.
        """
        data = await request.json()
        if isinstance(data, list):
            events = [e for e in data if isinstance(e, dict)]
            if not events:
                return {"ok": True, "clients": sse_manager.count, "events": 0}
            await _broadcast_scoped({"type": "batch", "events": events})
            return {"ok": True, "clients": sse_manager.count, "events": len(events)}
        if not isinstance(data, dict):
            return _JSONResponse(status_code=400, content={"error": "expected an object or a list of objects"})
        await _broadcast_scoped(data)
        return {"ok": True, "clients": sse_manager.count}

    @app.get("/api/sse-clients")
    async def get_sse_clients():
        """Number of connected SSE clients."""
        return {"count": sse_manager.count}

    @app.get("/api/spans")
    def get_spans(limit: int = Query(default=50, le=200), run: str = Query(default="", max_length=40),
                  runs: str = Query(default="", max_length=800), session: str = Query(default="", max_length=64),
                  with_calls: bool = False, roots: bool = False):
        """Recent spans with their child call counts. With ?run= ?runs= ?session=: only the spans recorded for those runs.
        With ?with_calls=1: only spans that can hold model calls (not tool or conversation spans), for the Quality picker.
        With ?roots=1: only top-level spans (no parent), the first level of the span tree.
        Each span also carries parent_id, depth, path and child_count (docs/api/spans.md)."""
        if not _db:
            return []
        bad, sc = _scope_request(run, runs, session)
        if bad:
            return bad
        if sc is None:
            return _db.query_spans(limit=limit, with_calls=with_calls, roots=roots)
        return _series_endpoint(f"spans:{limit}:{with_calls}:{roots}", lambda f: _db.query_spans(limit=limit, run_ids=f["run_ids"], with_calls=with_calls, roots=roots), sc)

    @app.get("/api/spans/{span_id}/tree")
    async def get_span_tree(span_id: str, limit: int = Query(default=50, ge=1, le=500), max_depth: int = Query(default=1, ge=1, le=6)):
        """A span's subtree for lazy expansion: its children (oldest first, at most `limit` per parent) down `max_depth`
        levels, each node with `child_count`, `children_loaded` and `has_more`, plus the span's `ancestors` (root first)."""
        if not _db:
            return _JSONResponse(status_code=404, content={"error": "no database"})
        try:
            sid = str(_uuid.UUID(span_id))
        except ValueError:
            return _JSONResponse(status_code=400, content={"error": "malformed span id"})
        from starlette.concurrency import run_in_threadpool
        out = await run_in_threadpool(_db.query_span_tree, sid, limit, max_depth)
        if out is None:
            return _JSONResponse(status_code=404, content={"error": "span not found"})
        return out

    @app.delete("/api/spans/{span_id}")
    async def delete_span(span_id: str, request: Request):
        """Delete a span and all its telemetry data."""
        if not _db:
            return {"error": "No database"}
        try:
            with _db._pool.connection() as conn:
                conn.execute("DELETE FROM cc_content WHERE packet_id IN (SELECT packet_id FROM cc_telemetry WHERE span_id = %(sid)s::uuid)", {"sid": span_id})
                conn.execute("DELETE FROM cc_telemetry WHERE span_id = %(sid)s::uuid", {"sid": span_id})
                conn.execute("DELETE FROM cc_spans WHERE span_id = %(sid)s::uuid", {"sid": span_id})
                conn.commit()
            return {"ok": True, "deleted": span_id}
        except Exception as e:  # F-04: the driver's message names tables and columns; log it, do not return it
            logger.warning("span delete failed: %s", type(e).__name__)
            return {"error": "delete failed"}

    def _span_cursor(before: str):
        """The `before` cursor ('<iso timestamp>|<packet id>', as X-Next-Before returns it) as a (datetime, uuid str)
        pair, or None when empty. ValueError when malformed."""
        if not before:
            return None
        ts, _, pid = before.partition("|")
        return _dt.fromisoformat(ts.replace(" ", "+")), str(_uuid.UUID(pid))  # an unescaped '+' reaches us as a space

    def _span_page(calls: list, more: bool):
        """The page's headers: whether older rows remain and the cursor that fetches them (the page's oldest row)."""
        h = {"X-Has-More": "1" if more else "0"}
        if more and calls:
            h["X-Next-Before"] = f"{calls[0]['timestamp']}|{calls[0]['packet_id']}"
        return h

    @app.get("/api/spans/{span_id}/calls")
    def get_span_calls(span_id: str, limit: int = Query(default=0, ge=0, le=5000), before: str = Query(default="", max_length=80)):
        """Telemetry packets of a span. Without `limit`: all of them (the original contract, a plain list). With
        `?limit=N`: the newest N, oldest first, still a plain list; the headers X-Has-More (0/1) and X-Next-Before say
        whether older rows remain and pass `?before=<X-Next-Before>` to read the next older page."""
        if not _db:
            return []
        if not limit:
            return _db.query_span_calls(span_id=span_id)
        try:
            cur = _span_cursor(before)
        except ValueError:
            return _JSONResponse(status_code=400, content={"error": "malformed before cursor"})
        calls, more = _db.query_span_calls_window(span_id, limit, cur)
        return _JSONResponse(content=calls, headers=_span_page(calls, more))

    @app.get("/api/spans/{span_id}/messages")
    async def get_span_messages(span_id: str, limit: int = Query(default=500, le=2000), before: str = Query(default="", max_length=80)):
        """Message exchange for a span — ordered by sequence, most recent
        `limit` calls (a long-running span can have tens of thousands of
        telemetry rows; this is for human review, not aggregation, so
        capping it is correct, not just a workaround). Paged like /calls: X-Has-More, X-Next-Before, ?before=."""
        if not _db:
            return []
        from starlette.concurrency import run_in_threadpool
        try:
            cur = _span_cursor(before)
        except ValueError:
            return _JSONResponse(status_code=400, content={"error": "malformed before cursor"})
        calls, more = await run_in_threadpool(_db.query_span_calls_window, span_id, limit, cur)
        packet_ids = [c.get("packet_id", "") for c in calls if c.get("packet_id")]
        # One batched lookup instead of one query per call — the latter was
        # the actual hang: a span with tens of thousands of calls meant tens
        # of thousands of sequential round-trips (each opening its own pool
        # connection) inside a single HTTP request.
        content_by_packet = await run_in_threadpool(_db.query_content_batch, packet_ids)  # legacy rows run the gate
        enriched = []
        for call in calls:
            entry = dict(call)
            content = content_by_packet.get(call.get("packet_id", ""))
            if content:
                entry["original_preview"] = (content.get("original", "") or "")[:500]
                entry["compressed_preview"] = (content.get("compressed", "") or "")[:500]
            enriched.append(entry)
        return _JSONResponse(content=enriched, headers=_span_page(calls, more))

    @app.get("/api/ab-tests")
    async def get_ab_tests(request: Request, limit: int = Query(default=20, le=100)):
        """Recent A/B test results."""
        await _audit_log("list_ab_tests", "", request)
        if not _db:
            return []
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(_db.query_ab_tests, limit=limit)

    @app.get("/api/budget")
    def get_budget():
        """Global context budget breakdown."""
        if not _db:
            return {"error": "No database configured"}
        return _db.query_budget()

    @app.get("/api/budget/{span_id}")
    def get_span_budget(span_id: str):
        """Per-span budget timeline — shows context filling up step by step."""
        if not _db:
            return {"error": "No database configured"}
        return _db.query_span_budget(span_id)

    @app.get("/api/content/{packet_id}")
    async def get_content(packet_id: str, request: Request):
        """Original vs compressed content for a single interception."""
        await _audit_log("view_content", packet_id, request)
        if not _db:
            return {"error": "No database configured"}
        from starlette.concurrency import run_in_threadpool
        result = await run_in_threadpool(_db.query_content, packet_id)  # legacy rows run the Rust gate
        if result is None:
            return {"packet_id": packet_id, "stored": False, "error": CONTENT_NOT_STORED}

        # PII highlighting (on protected text: the matches are placeholders or vault tokens, never raw values)
        try:
            from context_compiler.pii_detector import detect_pii
            original_pii = detect_pii(result.get("original", ""))
            compressed_pii = detect_pii(result.get("compressed", ""))
            result["pii_details"] = {
                "original": [{"type": d.pii_type, "matched": d.matched, "start": d.start, "end": d.end} for d in original_pii],
                "compressed": [{"type": d.pii_type, "matched": d.matched, "start": d.start, "end": d.end} for d in compressed_pii],
            }
        except Exception:
            result["pii_details"] = None

        return {"packet_id": packet_id, "stored": True, **result}

    @app.post("/api/content/{packet_id}/restore")
    async def restore_content(packet_id: str, request: Request):
        """The original of a vault-tokenized row (admin; a reason is required and audited). Refused, never partly
        done, without a restorable tokenized row or the decryption key."""
        from starlette.concurrency import run_in_threadpool
        from context_compiler.content_protect import CONTENT_VAULT_SCOPE, RestoreError, restore_text
        from context_compiler.vault import PostgresVaultStore
        body, err = await _json_body(request, 4096)
        if err is not None:
            return err
        reason = str(body.get("reason") or "").strip() if isinstance(body, dict) else ""
        if not reason:
            return _bad(400, "a reason is required (it is written to the audit log)")
        if len(reason) > 400:
            return _bad(400, "reason too long (max 400)")
        if not _db:
            return _bad(503, "No database configured")
        if getattr(_db, "read_only", False):  # nothing can be audited, so nothing is released
            return _bad(409, "dashboard is read-only: restore is refused")
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")

        async def refuse(why: str):
            await _audit_write(actor, "restore_refused", packet_id, request, f"reason={reason[:400]}; refused={why}"[:1000])
            return _JSONResponse(status_code=409, content={"restored": False, "reason": why})

        row = await run_in_threadpool(_db.query_content_for_restore, packet_id)
        if row is None:
            return _bad(404, CONTENT_NOT_STORED)
        original, protection, restorable = row
        # The signal is the restorable column: a secret+PII row is "tokenized" yet cannot come back.
        if protection == "sealed":
            return await refuse("stored sealed: nothing was kept, restore is impossible")
        if protection == "encrypted":
            return await refuse("stored encrypted: the dashboard does not hold the key to read or restore it")
        if protection != "tokenized":
            return await refuse("stored redacted: the original is not kept")
        if not restorable:
            return await refuse("a secret was redacted: not losslessly restorable")
        if not _vault_key_present():
            return await refuse("CC_ENCRYPTION_KEY is not set on the dashboard: restore is refused")
        try:
            # C3 R3 SO24: the row's own workspace scope, then pre-prefix rows; never another workspace's tokens
            ws = await run_in_threadpool(_content_workspace, packet_id)
            text, unresolved = await run_in_threadpool(
                restore_text, original, PostgresVaultStore.restoring(_db, CONTENT_VAULT_SCOPE, ws))
        except RestoreError as e:
            return await refuse(e.reason)
        try:  # the record comes first: no plaintext leaves without an audit row
            await _audit_write_strict(actor, "restore_content", packet_id, request,
                                      f"reason={reason}; complete={str(not unresolved).lower()}; unresolved={len(unresolved)}")
        except Exception:
            return _bad(503, "audit unavailable; nothing restored")
        return {"packet_id": packet_id, "restored": True, "complete": not unresolved,
                "unresolved": len(unresolved), "original": text}

    @app.get("/api/content-storage")
    def content_storage():
        """What the proxy writes to disk and what is stored, for the content views' banners."""
        st = _proxy_status() or {}
        rec = st.get("recording") if st.get("reachable") else None
        counts = _db.content_counts() if _db else {"rows": 0, "legacy_rows": 0, "by_protection": {},
                                                       "counts_state": "unavailable", "counts_at": None}
        if not isinstance(rec, dict):
            rec, msg = None, "The proxy did not report whether it stores content (not running, or an older version)."
        elif not rec.get("store_content"):
            msg = ("Content storage is off. The proxy keeps metrics only; set CC_PROXY_STORE_CONTENT=1 on the proxy "
                   "to keep redacted text.")
        else:
            msg = f"Content storage is on: text is stored {rec.get('content_protection') or 'redacted'}, never raw."
        return {"recording": rec, **counts, "vault_key": _vault_key_present(), "message": msg}

    async def _put_command_capture(request: Request, scope: str, field: str, value: Any, actor: str, tcc=None):
        """A capture change (tool_command_capture.py, or plan_text_capture.py as `tcc`) through PUT /api/privacy-mode.
        Every change is audit-logged BEFORE it applies (strict: no row, no change); a refusal is logged as
        `<tool_command_capture|plan_text_capture>_refused`."""
        from starlette.concurrency import run_in_threadpool
        from context_compiler import privacy_mode as pm
        if tcc is None:
            from context_compiler import tool_command_capture as tcc

        def judge():
            with _db._pool.connection() as conn:
                return tcc.preview_change(conn, scope=scope, field=field, value=value)

        def write():
            with _db._pool.connection() as conn:
                r = tcc.apply_change(conn, scope=scope, field=field, value=value, actor=actor)
                conn.commit()
                return r
        try:
            pre = await run_in_threadpool(judge)
        except tcc.CaptureChangeError as e:
            await _audit_write(actor, f"{tcc.ACTION_PREFIX}_refused", scope[:64] or "-", request,
                               f"field={field}; code={e.code}")
            return _JSONResponse(status_code=e.status, content={"error": e.code, "reason": e.reason})
        if field == tcc.ALLOW_FIELD:
            action = f"{tcc.ACTION_PREFIX}_floor_allow" if value else f"{tcc.ACTION_PREFIX}_floor_forbid"
        else:
            action = f"{tcc.ACTION_PREFIX}_enable" if value else f"{tcc.ACTION_PREFIX}_disable"
        detail = f"field={field}; from={str(pre['from']).lower()}; to={str(pre['to']).lower()}"
        loosen = bool(value) and not bool(pre["from"])  # enable / floor-allow: more capture (as a privacy weakening)
        if loosen:  # the record comes first: no loosening without an audit row
            try:
                await _audit_write_strict(actor, action, pre["scope"], request, detail)
            except Exception:
                return _bad(503, "audit unavailable; the command capture setting was not changed")
        try:
            res = await run_in_threadpool(write)
        except tcc.CaptureChangeError as e:
            return _JSONResponse(status_code=e.status, content={"error": e.code, "reason": e.reason})
        if not loosen:  # disable / floor-forbid / no change: applies even when the audit log is down (best effort)
            try:
                await _audit_write_strict(actor, action, res["scope"], request, detail)
            except Exception:
                logger.warning("audit_write_failed (%s)", action)
        tcc.set_settings_source(None)  # drop this process's cache
        return {"scope": res["scope"], field: res["to"], "from": res["from"], "to": res["to"]}

    @app.get("/api/privacy-mode")
    def get_privacy_mode():
        """Content privacy modes (decision D9): the org floor, each workspace's override and the mode it runs under, and
        whether the key is set (never its value)."""
        from context_compiler import privacy_mode as pm
        from context_compiler import tool_command_capture as tcc
        from context_compiler import plan_text_capture as ptc
        off = {"floor_allows": True, "workspaces": {}}
        fallback = {"floor": pm.effective(pm.env_floor(), {}, None), "workspaces": {
            pm.WS_DEFAULT: {"mode": None, "effective": pm.effective(pm.env_floor(), {}, pm.WS_DEFAULT)}},
            "key_set": pm.encryption_key() is not None, "modes": list(pm.MODES), "tool_command_capture": off,
            "plan_text_capture": off}
        if not _db:
            return fallback
        with _db._pool.connection() as conn:
            try:
                v = pm.view(conn)
            except Exception:  # the table is not there yet (a read-only dashboard does not migrate)
                conn.rollback()
                return fallback
            try:
                v["tool_command_capture"] = tcc.view(conn)
            except Exception:  # the columns are not there yet: capture is off
                conn.rollback()
                v["tool_command_capture"] = off
            try:
                v["plan_text_capture"] = ptc.view(conn)
            except Exception:  # the columns are not there yet: plan text capture is off
                conn.rollback()
                v["plan_text_capture"] = off
            return v

    @app.put("/api/privacy-mode")
    async def put_privacy_mode(request: Request):
        """Set the org floor (scope "org") or a workspace override (scope = workspace id; "ws_default" in local mode).
        A workspace can never go below the floor (refused, 403 `below_floor`). A weakening is audit-logged first and
        not applied if the record cannot be written. A stricter mode applies to new content only."""
        from starlette.concurrency import run_in_threadpool
        from context_compiler import privacy_mode as pm
        if not _db or getattr(_db, "read_only", False):
            return _bad(503, "no writable database: the privacy mode cannot be changed")
        try:
            body = await request.json()
        except Exception:
            return _bad(400, "send JSON {scope, mode}")
        if not isinstance(body, dict):
            return _bad(400, "send JSON {scope, mode}")
        scope, mode = str(body.get("scope") or "").strip(), str(body.get("mode") or "")
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")
        from context_compiler import plan_text_capture as ptc
        flags = [f for f in ("capture_tool_commands", "allow_tool_command_capture", "capture_plan_text",
                             "allow_plan_text_capture") if f in body]
        if flags:  # opt-in capture settings: same store, same privilege; the audit row always comes first
            if len(flags) > 1 or "mode" in body:
                return _bad(400, "send one change: {scope, mode} or {scope, capture_tool_commands} or "
                                 "{scope: org, allow_tool_command_capture} or {scope, capture_plan_text} or "
                                 "{scope: org, allow_plan_text_capture}")
            mod = ptc if flags[0] in (ptc.CAPTURE_FIELD, ptc.ALLOW_FIELD) else None
            return await _put_command_capture(request, scope, flags[0], body[flags[0]], actor, mod)

        def judge():
            with _db._pool.connection() as conn:
                return pm.preview_change(conn, scope=scope, requested=mode)

        def write():
            with _db._pool.connection() as conn:
                r = pm.apply_change(conn, scope=scope, requested=mode, actor=actor)
                conn.commit()
                return r
        try:
            pre = await run_in_threadpool(judge)
        except pm.PrivacyChangeError as e:
            await _audit_write(actor, "privacy_mode_refused", scope[:64] or "-", request, f"to={mode[:12]}; code={e.code}")
            return _JSONResponse(status_code=e.status, content={"error": e.code, "reason": e.reason})
        detail = f"from={pre['from']}; to={pre['to']}"
        if pre["change"] == "weaken":  # the record comes first: no weakening without an audit row
            try:
                await _audit_write_strict(actor, "privacy_mode_weaken", pre["scope"], request, detail)
            except Exception:
                return _bad(503, "audit unavailable; the mode was not weakened")
        try:
            res = await run_in_threadpool(write)
        except pm.PrivacyChangeError as e:
            return _JSONResponse(status_code=e.status, content={"error": e.code, "reason": e.reason})
        if res["change"] == "tighten":
            await _audit_write(actor, "privacy_mode_tighten", res["scope"], request, detail)
        pm.get_resolver().invalidate()
        return {**res, "applies_to": "new content only"}

    _audit_verify: dict = {"lock": threading.Lock(), "result": None}

    @app.get("/api/audit/verify")
    def verify_audit_chain(request: Request):
        """Walk the audit log's hash chains (audit_chain.verify): the first broken link by chain, row id, sequence number
        and reason code (never row contents) and the head export to keep outside the database. Install-wide, so a
        delegated auditor (one organization's view) is refused; the same check is `db audit-verify`."""
        if not _db:
            return _JSONResponse(status_code=503, content={"error": "audit_unavailable"})
        if getattr(request.state, "cc_delegated", None) is not None:
            return _JSONResponse(status_code=403, content={"error": "audit_verify_install_wide"})
        from context_compiler import audit_chain as _ac
        # one walk at a time; a result younger than AUDIT_VERIFY_TTL_S answers every caller (the walk holds a snapshot
        # and a pool connection for as long as the log is long)
        with _audit_verify["lock"]:
            cached = _audit_verify["result"]
            if cached is not None and time.monotonic() - cached[0] < AUDIT_VERIFY_TTL_S:
                return cached[1]
            try:
                with _db._system_connection() as conn:
                    res = _ac.verify(conn)
                    conn.rollback()
            except Exception as e:
                _ac.note_failure("audit_verify", e)
                return _JSONResponse(status_code=503, content={"error": "audit_unavailable"})
            _audit_verify["result"] = (time.monotonic(), res)
            return res

    @app.get("/api/audit")
    def get_audit_log(request: Request, limit: int = Query(default=50, le=500), workspace: str = "", department: str = "",
                      scopes: bool = False):
        """Recent audit log entries. A delegated auditor (D-E1b, scope.ScopeGuard) reads its own organization's rows,
        a department auditor only the rows of its departments, their workspaces and applications. `workspace=a,b` and
        `department=c` (or `scopes=1`) give each row the workspaces and departments it is about (its `resource_id` is the
        workspace, one of its applications, or the department) and keep the matching rows (Rust: view_scopes.row_scopes)."""
        if not _db:
            return _JSONResponse(status_code=503, content={"error": "audit_unavailable"})
        from context_compiler import rls as _rls
        from context_compiler import scoped_rows as _sr
        from context_compiler.dashboard.scope import current_scope
        delegated = getattr(request.state, "cc_delegated", None)
        flt = _sr.filter_of(workspace, department)
        attribute = flt is not None or scopes
        fetch = 500 if flt is not None else limit  # a filter narrows after the read, so read the most there is
        try:
            if delegated is not None:
                from context_compiler import catalog as _cat, delegated_access as _da
                resources = None
                if not delegated.get("org_wide"):
                    with _db._pool.connection() as conn:
                        resources = _da.audit_resources(conn, delegated.get("departments") or [])
                        conn.rollback()
                rows = _db.query_audit(limit=fetch, orgs=[_cat.ORG_DEFAULT], resources=resources)
            else:
                from context_compiler import view_level as _vl
                level = _vl.current_set()
                if level is not None and level.get("level") != "org":  # a department's or workspace's rows (X-CC-Level)
                    from context_compiler import catalog as _cat, delegated_access as _da
                    with _db._pool.connection() as conn:
                        resources = _da.audit_resources_of_workspaces(conn, level.get("workspaces") or [],
                                                                      [d for d in str(level.get("department") or "").split(",") if d])
                        conn.rollback()
                    rows = _db.query_audit(limit=fetch, orgs=[_cat.ORG_DEFAULT], resources=resources)
                else:
                    rows = _db.query_audit(limit=fetch, orgs=_rls.audit_org_filter(current_scope()))
            if not attribute:
                return rows
            viewer = _sr.viewer_scope(request, lambda: _db, "org-audit")
            with _db._pool.connection() as conn:
                out = _sr.audit_rows(conn, rows, viewer, flt, limit)
                conn.rollback()
            return out
        except Exception:
            return _JSONResponse(status_code=503, content={"error": "audit_unavailable"})

    # ── Re-identification of a pseudonymised person (privacy_custody.py; telemetry stage 2, decisions 8 and 9) ──

    _CUSTODY_STATUS = {"reason": 400, "unknown_pseudonym": 400, "actor": 400, "not_found": 404, "self_approval": 403,
                       "already_approved": 409, "not_pending": 409, "not_approved": 409, "already_released": 409,
                       "expired": 409}

    def _custody_call(request: Request, step: str, request_id: str = "", body: Optional[dict] = None):
        """Run one custody step for the signed-in caller in the caller's own workspace (X-CC-Workspace through the scope
        guard, never a URL part). The actor is the signed-in account (`sub`), the custodian flag is the Rust decision
        (scope.is_custodian), neither ever comes from the body, query or headers. Only a stable code is answered or
        logged: the reason may hold personal data."""
        from context_compiler import privacy_custody as _pc
        from context_compiler.dashboard import scope as _scope_mod
        if not _db or getattr(_db, "read_only", False):
            return _bad(503, "no writable database: re-identification is unavailable")
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "")
        if not actor:
            return _bad(401, "sign in")
        ws, _r, _w, refused = _ws_settings_access(request)
        if refused is not None:
            if step in ("approve", "release"):  # as an unknown id: a non-member cannot tell
                return _JSONResponse(status_code=404, content={"error": "not_found"})
            return refused
        try:
            custodian = step in ("approve", "release") and _scope_mod.is_custodian(request, ws)
            with _db._pool.connection() as conn:
                if step == "create":
                    out = {"id": _pc.request(conn, ws, actor, (body or {}).get("pseudonym"), (body or {}).get("reason")),
                           "status": "requested"}
                elif step == "approve":
                    out = {"id": request_id, "status": _pc.approve(conn, ws, request_id, actor, custodian)}
                elif step == "release":
                    out = {"id": request_id, "tokens": _pc.release(conn, ws, request_id, actor, custodian)}
                else:
                    out = {"workspace": ws, "requests": _pc.list_requests(conn, ws)}
                conn.commit()
            return out
        except _pc.CustodyError as e:
            return _JSONResponse(status_code=_CUSTODY_STATUS.get(e.code, 400), content={"error": e.code})
        except Exception as e:  # noqa: BLE001 - no message: it could quote a stored value
            logger.warning("re-identification step %s failed: %s", step, type(e).__name__)
            return _bad(503, "re-identification is unavailable")

    @app.post("/api/privacy/reident")
    async def post_reident(request: Request):
        """Ask to re-identify a stored pseudonym: body `{pseudonym, reason}` (reason 10..500 characters). The requester
        is the signed-in account. Returns `{id, status}`."""
        from starlette.concurrency import run_in_threadpool
        try:
            body = await request.json()
        except Exception:
            return _bad(400, "send JSON {pseudonym, reason}")
        if not isinstance(body, dict):
            return _bad(400, "send JSON {pseudonym, reason}")
        return await run_in_threadpool(_custody_call, request, "create", "", body)

    @app.get("/api/privacy/reident")
    def get_reident(request: Request):
        """The workspace's requests with their approvers (no sealed token, no raw principal)."""
        return _custody_call(request, "list")

    @app.post("/api/privacy/reident/{request_id}/approve")
    def approve_reident(request_id: str, request: Request):
        """A custodian (not the requester, not an earlier approver) approves; two distinct approvals make it releasable."""
        return _custody_call(request, "approve", request_id)

    @app.post("/api/privacy/reident/{request_id}/release")
    def release_reident(request_id: str, request: Request):
        """A custodian (not the requester) takes the sealed copies of an approved request, once: `{id, tokens}`."""
        return _custody_call(request, "release", request_id)

    @app.post("/api/admin/purge")
    def purge_data(retention_days: int = Query(default=30)):
        """Delete data older than retention_days (>= 1). A plain def: FastAPI runs it in its
        threadpool, so a long purge does not block the event loop."""
        if not _db:
            return {"error": "No database configured"}
        if retention_days < 1:
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=400, content={"error": "retention_days must be at least 1"})
        def _custody_purge():
            """Custody retention: expired re-identification requests and old sealed principal copies, per workspace.
            Never raises: a failure is reported in the response and never touches the main purge."""
            try:
                from context_compiler import privacy_custody as _pc
                total = {"requests": 0, "approvals": 0, "sealed_cleared": 0}
                with _db._pool.connection() as conn:
                    wss = [r[0] for r in conn.execute(
                        "SELECT workspace_id FROM cc_reident_requests UNION "
                        "SELECT workspace_id FROM cc_run_workspaces WHERE principal_sealed IS NOT NULL").fetchall()]
                    for w in wss:
                        for k, v in _pc.purge(conn, w).items():
                            total[k] += v
                    conn.commit()
                return total
            except Exception as e:  # noqa: BLE001
                logger.warning("custody purge failed: %s", type(e).__name__)
                return {"error": "unavailable"}

        # both retention jobs are always attempted, each independent of the other
        try:
            results = _db.purge_old_data(retention_days)
        except ValueError:
            _custody_purge()
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=400, content={"error": "retention_days must be at least 1"})
        except Exception:
            _custody_purge()
            raise
        return {"purged": results, "retention_days": retention_days, "privacy_custody": _custody_purge()}

    # ── Cost tracking ─────────────────────────────────────────────

    @app.get("/api/llm-usage")
    def get_llm_usage(request: Request, hours: int = Query(default=24, ge=1, le=24 * 30), span_id: str = Query(default=""),
                      run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800),
                      session: str = Query(default="", max_length=64), clients: str = Query(default="", max_length=600),
                      spend_scope: str = Query(default="", alias="scope")):
        """Real LLM spend from provider usage numbers: cache split, cost, savings.

        With span_id, covers that span and every span under it (all time). With ?run= ?runs= ?session=: those runs'
        whole life (the window is ignored). With ?clients=a,b: only those clients' calls (intersected with the rest).
        """
        if not _db:
            return {"error": "No database"}
        bad, cl = parse_client_param(clients)
        if bad:
            return bad
        bad, sc = _scope_request(run, runs, session)
        if bad:
            return bad
        kw = {} if cl is None else {"clients": cl}  # absent: the call (and the old signature) exactly as before
        bad, rf, org = _spend_filter(spend_scope)
        if bad:
            return bad
        if rf is not None:
            kw["runs_filter"] = rf
        gf = _group_floor(request, org)  # aggregate_only: models floored, no series
        if sc is None:
            if rf is None and not org and not gf:  # local mode: exactly as before (every row, uncached)
                return _db.query_llm_usage(hours, span_id or None, **kw)
            ck = _filter_key({"clients": cl}) if cl is not None else ""
            key = (f"llm-usage-org:{hours}:{span_id}{ck}:g{gf or 0}" if org else
                   f"llm-usage-ws:{hours}:{span_id}{_filter_key({**(rf or {}), **({} if cl is None else {'clients': cl})})}:g{gf or 0}")

            def _read():
                d = _db.query_llm_usage(hours, span_id or None, **kw)
                return _db.floor_llm_usage(d, hours, rf, gf) if gf else d
            d, err = _run_call(_db, lambda: _cached(key, 15, _read))
            return err or d
        if span_id:
            return _bad(400, "give a span or a run scope, not both")
        return _series_endpoint(f"llm-usage:{hours}", lambda f: _db.query_llm_usage(hours, None, run_ids=f["run_ids"], **kw),
                                sc, clients=cl)

    def _spend_filter(spend_scope: str):
        """(error | None, runs_filter, org) of the spend reads (Decision 24). Default (or `scope=workspace`): the
        caller's workspace run set (None in local mode). `scope=org`: the org-wide view (runs_filter None, today's SQL),
        honoured only for the org-wide permission holder (the guard's ORG decision, `org_wide`), else 403
        org_wide_view; in local mode it is the same as the default. Any other value: 400."""
        v = (spend_scope or "").strip().lower()[:17]  # a long value is a bad value: 400, never 422
        if v not in ("", "workspace", "org"):
            return _bad(400, "scope must be 'workspace' or 'org'"), None, False
        rf = _workspace_runs_filter()
        if v != "org" or rf is None:
            return None, rf, False
        if rf.get("org_wide") is not True:
            return (_JSONResponse(status_code=403, content={
                "error": "org_wide_view", "detail": "this view covers the whole organization; ask an admin"}),
                None, False)
        return None, None, True

    @app.get("/api/time-use/daily")
    def get_time_use_daily(days: int = Query(default=7, ge=1, le=30), run: str = Query(default="", max_length=40),
                           runs: str = Query(default="", max_length=800), session: str = Query(default="", max_length=64),
                           clients: str = Query(default="", max_length=600)):
        """Where each day's wall-clock went (model / tools / idle), summed over the day's runs (UTC days, newest
        TIME_USE_RUN_CAP runs). With ?run= ?runs= ?session=: those runs' whole life (the window is ignored). With
        ?clients=a,b: only those clients' runs."""
        if not _db:
            return {"error": "No database"}
        bad, cl = parse_client_param(clients)
        if bad:
            return bad
        bad, sc = _scope_request(run, runs, session)
        if bad:
            return bad
        return _series_endpoint(f"time-use-daily:{days}", lambda f: _db.query_time_use_daily(days, f), sc, clients=cl)

    @app.get("/api/clients")
    def get_clients(request: Request, hours: Optional[int] = Query(default=None, ge=1, le=720),
                    days: Optional[int] = Query(default=None, ge=1, le=30),
                    spend_scope: str = Query(default="", alias="scope")):
        """The clients seen in the window, from the data (no names in code): [{client, label, runs, calls}], calls
        with no run counted under (unknown). hours wins over days; default 24 hours. In shared mode only the
        caller's runs are counted."""
        if not _db:
            return {"error": "No database"}
        if _core_fn("client_rows") is None:
            return _bad(503, CLIENT_FILTER_UNAVAILABLE)
        h = hours if hours is not None else (days * 24 if days is not None else 24)
        bad, _rf, org = _spend_filter(spend_scope)  # scope=org: the org view's counts, for an org-wide reader only
        if bad:
            return bad
        gf = _group_floor(request, org)  # aggregate_only: groups under the minimum group size fold into "(hidden)"
        if org:
            of = {"group_floor": gf} if gf else None
            d, err = _run_call(_db, lambda: _cached(f"clients-org:{h}:{gf or 0}", 15, lambda: _db.query_clients(h, of)))
            return err or d
        return _series_endpoint(f"clients:{h}", lambda f: _db.query_clients(h, f), floor=gf)

    @app.get("/api/llm-usage/calls")
    def get_llm_calls(span_id: str = Query(...), limit: int = Query(default=500, ge=1, le=5000),
                      clients: str = Query(default="", max_length=600), spend_scope: str = Query(default="", alias="scope")):
        """Per-call prompt-cache split and cost for the tree a span belongs to (?clients=a,b: those clients' calls)."""
        if not _db:
            return {"error": "No database"}
        bad, cl = parse_client_param(clients)
        if bad:
            return bad
        bad, rf, _org = _spend_filter(spend_scope)  # shared mode: only the caller's run set unless scope=org
        if bad:
            return bad
        return _db.query_llm_calls(span_id, limit, **({} if cl is None else {"clients": cl}),
                                   **({} if rf is None else {"runs_filter": rf}))

    @app.get("/api/llm-usage/cache-health")
    def get_cache_health(hours: int = Query(default=24, ge=1, le=24 * 30), spend_scope: str = Query(default="", alias="scope"),
                         limit: int = Query(default=200, ge=1, le=100000)):
        """Per-conversation prompt-cache health: misses, likely causes, wasted cost. The `limit` worst conversations are listed
        (warnings first, then by wasted cost); `misses` and `miss_cost` always cover every conversation."""
        if not _db:
            return {"error": "No database"}
        bad, rf, _org = _spend_filter(spend_scope)  # shared mode: the caller's run set unless scope=org
        if bad:
            return bad

        def compute():
            return _db.query_cache_health(hours) if rf is None else _db.query_cache_health(hours, runs_filter=rf)
        # 15 s like the other heavy reads (single flight: the panels of one page share one computation); a key that cannot be
        # built for this principal bypasses the cache (read_cache.parts_for)
        d, err = _run_call(_db, lambda: _rc("/api/llm-usage/cache-health", {"hours": hours, "scope": spend_scope}, 15, compute, f=rf))
        if err:
            return err
        return {**d, "conversations": d["conversations"][:limit]}

    @app.get("/api/prompt-scores")
    def get_prompt_scores(span_id: str = Query(...)):
        """System / domain / user prompt scores for the run a span belongs to."""
        if not _db:
            return {"error": "No database"}
        return _db.query_prompt_scores(span_id)

    @app.get("/api/ask-first")
    def get_ask_first(hours: int = Query(default=24, ge=1, le=24 * 30), spend_scope: str = Query(default="", alias="scope")):
        """Ask-first verdicts with what each run then cost."""
        if not _db:
            return {"error": "No database"}
        bad, rf, _org = _spend_filter(spend_scope)  # shared mode: the caller's run set unless scope=org
        if bad:
            return bad
        return _db.query_ask_first(hours) if rf is None else _db.query_ask_first(hours, runs_filter=rf)

    @app.get("/api/readiness/summary")
    def get_readiness_summary(hours: int = Query(default=24, ge=1, le=24 * 30),
                              spend_scope: str = Query(default="", alias="scope")):
        """Task readiness over the window: chip counts and the evaluator's own spend (calls, tokens, cost), kept apart
        from agent spend. The caller's workspace run set in shared mode, like /api/ask-first."""
        if not _db:
            return {"error": "No database"}
        bad, rf, _org = _spend_filter(spend_scope)
        if bad:
            return bad
        d, err = _run_call(_db, lambda: _db.query_readiness_summary(hours, rf))
        return err or d

    @app.get("/api/compression-savings")
    @app.get("/api/cost", deprecated=True)  # the old name, kept for one release: it is not LLM spend
    def get_cost():
        """AQ compression savings estimate (last 24h): not LLM spend (that is /api/llm-usage and /api/overview)."""
        if not _db:
            return {"error": "No database"}
        return _db.query_cost()

    # ── Human annotations ─────────────────────────────────────────

    @app.post("/api/annotations")
    async def create_annotation(request: Request):
        """Record a thumbs-up/down annotation for a span."""
        data = await request.json()
        if not _db:
            return {"error": "No database"}
        _db.create_annotation(data)
        return {"ok": True}

    @app.get("/api/annotations/{span_id}")
    def get_annotations(span_id: str):
        """Get all annotations for a span."""
        if not _db:
            return []
        return _db.query_annotations(span_id)

    # ── Session / user grouping ───────────────────────────────────

    @app.get("/api/sessions")
    def get_sessions(limit: int = Query(default=50, le=200)):
        """Spans grouped by session_id."""
        if not _db:
            return []
        return _db.query_sessions(limit=limit)

    @app.get("/api/users")
    def get_users(limit: int = Query(default=50, le=200)):
        """Spans grouped by user_id."""
        if not _db:
            return []
        return _db.query_users(limit=limit)

    # ── Playground endpoints ──────────────────────────────────────
    _playground_templates: list[dict] = []

    @app.post("/api/playground/compress")
    async def playground_compress(request: Request):
        """Compress text and return detailed results."""
        data = await request.json()
        text = data.get("text", "")
        level = data.get("level", "O2")
        scan_pii = data.get("scan_pii", True)

        if not text:
            return {"error": "No text provided"}
        if len(text) > 500_000:
            return {"error": "Text too large (max 500KB)"}

        import time as _time
        from context_compiler import ContextCompiler
        start = _time.perf_counter()
        compiler = ContextCompiler(level=level, safety=scan_pii, redact_pii=False)
        result = compiler.compile(text)
        result_text = result.output

        # Optional dictionary compression
        if data.get("use_dict", False):
            try:
                from context_compiler._core import dict_compress
                result_text = dict_compress(result_text)
            except ImportError:
                pass

        elapsed_ms = (_time.perf_counter() - start) * 1000

        pii_found = []
        if scan_pii and hasattr(result, "safety") and result.safety.pii_count > 0:
            try:
                from context_compiler.pii_detector import detect_pii
                pii_found = [
                    {"type": d.pii_type, "value": d.matched, "start": d.start, "end": d.end}
                    for d in detect_pii(text)
                ]
            except Exception:
                pass

        # Recalculate output tokens if dictionary was applied
        output_tokens = result.stats.output_tokens
        if data.get("use_dict", False) and result_text != result.output:
            output_tokens = max(1, len(result_text.split()))

        return {
            "original": text[:50_000],
            "compressed": result_text[:50_000],
            "input_tokens": result.stats.input_tokens,
            "output_tokens": output_tokens,
            "compression_ratio": round(output_tokens / max(result.stats.input_tokens, 1), 4),
            "quality_score": round(result.stats.quality_score, 4),
            "pii_found": pii_found,
            "latency_ms": round(elapsed_ms, 2),
            "manifest_summary": {
                "level": level,
            },
        }

    @app.get("/api/playground/templates")
    async def list_templates():
        return _playground_templates

    @app.post("/api/playground/templates")
    async def save_template(request: Request):
        data = await request.json()
        import uuid as _uuid
        template = {
            "id": str(_uuid.uuid4()),
            "name": data.get("name", "Untitled"),
            "text": data.get("text", ""),
            "level": data.get("level", "O2"),
        }
        _playground_templates.append(template)
        return template

    @app.delete("/api/playground/templates/{template_id}")
    async def delete_template(template_id: str):
        nonlocal _playground_templates
        _playground_templates = [t for t in _playground_templates if t["id"] != template_id]
        return {"ok": True}

    # ── OTEL config endpoint ──────────────────────────────────────

    @app.get("/api/config/otel")
    def get_otel_config():
        from context_compiler.otel_config import api_payload
        st = _proxy_status()
        return api_payload(_rules_config().get("otel"),
                           proxy={"reachable": bool(st.get("reachable")), "otel": st.get("otel")})

    @app.get("/api/config/overview")
    def get_config_overview():
        """Where each existing setting is set (env var / cc.config.json / UI), its level and a non-secret value."""
        from context_compiler.config_overview import overview
        path = Path(os.environ.get("CC_CONFIG_PATH", "").strip() or _CONFIG_FILE)
        cfg = None
        try:
            cfg = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
        st = _proxy_status() or {}
        return overview(os.environ, cfg, path.exists(), install_mode, proxy=st if st.get("reachable") else None)

    @app.get("/api/config/telemetry-catalog")
    def get_telemetry_catalogue():
        """The governed telemetry field catalogue (public / pseudonymized / local-only) and what never leaves."""
        from context_compiler.config_overview import telemetry_catalogue
        from context_compiler.telemetry_catalog import catalog
        return telemetry_catalogue(catalog())

    # ── Dataset endpoints ─────────────────────────────────────────

    @app.get("/api/datasets")
    def list_datasets():
        if not _db: return []
        return _db.query_datasets()

    @app.post("/api/datasets")
    async def create_dataset(request: Request):
        if not _db: return {"error": "No database"}
        data = await request.json()
        return _db.create_dataset(data.get("name", "Untitled"), data.get("description", ""))

    @app.delete("/api/datasets/{dataset_id}")
    async def delete_dataset(dataset_id: str):
        if not _db: return {"error": "No database"}
        if not _is_uuid(dataset_id):
            return _bad(404, "dataset not found")  # a malformed id is not a 500 from the database
        _db.delete_dataset(dataset_id)
        return {"ok": True}

    @app.post("/api/datasets/{dataset_id}/rows")
    async def upload_rows(dataset_id: str, request: Request):
        if not _db: return {"error": "No database"}
        if not _is_uuid(dataset_id):
            return _bad(404, "dataset not found")
        data = await request.json()
        rows = data.get("rows", [])
        if not rows:
            return {"error": "No rows provided"}
        return _db.insert_rows(dataset_id, rows)

    @app.get("/api/datasets/{dataset_id}/rows")
    def get_rows(dataset_id: str, limit: int = Query(default=100, le=1000), offset: int = Query(default=0)):
        if not _db: return []
        if not _is_uuid(dataset_id):
            return _bad(404, "dataset not found")
        return _db.query_rows(dataset_id, limit, offset)

    @app.post("/api/datasets/{dataset_id}/run")
    async def run_dataset(dataset_id: str, request: Request):
        if not _db: return {"error": "No database"}
        if not _is_uuid(dataset_id):
            return _bad(404, "dataset not found")
        data = await request.json()
        level = data.get("level", "O2")
        run_id = _db.create_run(dataset_id, level)
        # Run in background thread (could be async later)
        import threading
        threading.Thread(target=_db.execute_run, args=(run_id, level), daemon=True).start()
        return {"run_id": run_id}

    @app.get("/api/datasets/{dataset_id}/runs/{run_id}")
    def get_run(dataset_id: str, run_id: str):
        if not _db: return {"error": "No database"}
        if not (_is_uuid(dataset_id) and _is_uuid(run_id)):
            return _bad(404, "dataset run not found")
        return _db.query_dataset_run(run_id)

    @app.get("/api/datasets/{dataset_id}/compare")
    def compare_runs(dataset_id: str):
        if not _db: return {"error": "No database"}
        if not _is_uuid(dataset_id):
            return _bad(404, "dataset not found")
        return _db.compare_runs(dataset_id)

    # ── Breakpoint endpoints ──────────────────────────────────────
    _breakpoint_manager = None

    @app.post("/api/breakpoints/configure")
    async def configure_breakpoints(request: Request):
        """Set breakpoint conditions."""
        nonlocal _breakpoint_manager
        data = await request.json()
        if _breakpoint_manager is None:
            from context_compiler.breakpoints import BreakpointManager
            _breakpoint_manager = BreakpointManager()
        from context_compiler import breakpoint_store as _bps
        conditions, err = _bps.parse_conditions(data.get("conditions", []) if isinstance(data, dict) else None)
        if err:
            return _bad(400, err)
        if _db is not None and getattr(_db, "_pool", None) is not None:  # the proxy reads this store; a failed write is an error, not a silent "saved"
            try:
                _bps.save_conditions(_db._pool.connection, conditions)
            except Exception:
                return _bad(503, "breakpoints could not be stored")
        _breakpoint_manager.set_conditions(conditions)
        return {"ok": True, "count": len(conditions)}

    @app.get("/api/breakpoints/events")
    def get_breakpoint_events():
        """List recent breakpoint events: this process's own, then the rows the proxy's interceptor wrote to
        cc_breakpoint_events (content-free: condition name, mode, action, resolution), newest first."""
        own = _breakpoint_manager.events[-100:][::-1] if _breakpoint_manager is not None else []  # newest first
        rows = []
        if _db is not None:
            try:
                with _db._pool.connection() as conn:
                    got = conn.execute(BREAKPOINT_EVENTS_SQL).fetchall()
                    conn.rollback()
                rows = [{"breakpoint_id": str(r[0]), "condition": (r[1] or {}).get("condition", ""), "trigger": r[2],
                         "mode": r[3], "status": r[4] if not r[5] else f"{r[4]}:{r[5]}", "timestamp": r[6].timestamp(),
                         "agent_id": r[7] or "", "span_id": str(r[8]) if r[8] else ""} for r in got]
            except Exception:
                rows = []
        return sorted(own + rows, key=lambda e: e.get("timestamp") or 0, reverse=True)[:100]

    _bp_ws_manager = ConnectionManager()

    @app.websocket("/api/breakpoints/ws")
    async def ws_breakpoints(ws: WebSocket):
        await _bp_ws_manager.connect(ws)
        try:
            while True:
                msg = await ws.receive_json()
                if msg.get("type") == "resume" and _breakpoint_manager:
                    from context_compiler.breakpoints import BreakpointResolution
                    bp_id = msg.get("breakpoint_id", "")
                    resolution_str = msg.get("resolution", "resume")
                    resolution = BreakpointResolution(resolution_str)
                    edited = msg.get("edited_text", "")
                    _breakpoint_manager.resume(bp_id, resolution, edited)
                    # Held text can be edited here: record who resumed what (never the edited text itself).
                    who = (ws.scope.get("state") or {}).get("user") or {}
                    await _audit_write(str(who.get("sub") or "unknown"), "breakpoint_resume", str(bp_id)[:200], ws,
                                       f"resolution={resolution_str}; edited={'yes' if edited else 'no'}")
                    await _bp_ws_manager.broadcast({
                        "type": "breakpoint_resumed",
                        "breakpoint_id": bp_id,
                        "resolution": resolution_str,
                    })
        except WebSocketDisconnect:
            _bp_ws_manager.disconnect(ws)

    app.state.breakpoint_manager = lambda: _breakpoint_manager
    app.state.bp_ws_manager = _bp_ws_manager

    # ── Config endpoints ─────────────────────────────────────────

    @app.get("/api/guardrails/config")
    async def get_guardrails_config():
        """Return current guardrail configuration."""
        try:
            from context_compiler.guardrails import GuardrailEngine
            engine = GuardrailEngine()
            return {
                "rules": [{"name": r.get("name", ""), "pattern": r.get("pattern", ""), "action": r.get("action", "")} for r in getattr(engine, "_rules", [])],
                "checks": len(getattr(engine, "_checks", [])),
                "on_pii": getattr(engine, "on_pii", "pass"),
                "on_secrets": getattr(engine, "on_secrets", "pass"),
            }
        except Exception:
            return {"rules": [], "checks": 0, "on_pii": "pass", "on_secrets": "pass"}

    @app.get("/api/health")
    async def get_health():
        """Liveness and the database isolation state (SO23): in shared mode whether the tenant role is in use, and
        the CC_RLS_REQUIRED=0 warning when it is not."""
        rls_state = app.state.rls_status
        return {"ok": True, "install_mode": install_mode, "database": _db is not None,
                "rls": None if rls_state is None else {"tenant_role": bool(rls_state.get("tenant_role")),
                                                       "required": bool(rls_state.get("required")),
                                                       "warning": rls_state.get("warning") or ""}}

    @app.get("/api/live")
    async def get_live():
        """Liveness for an orchestrator or balancer: the process is up and answering. No sign-in, no database."""
        return {"live": True}

    @app.get("/api/ready")
    async def get_ready():
        """Readiness for a balancer (no sign-in; codes and counts only, never a DSN or an error text): 200 when the
        database answers within 2 s, the schema is applied (cc_runs, cc_workspaces and cc_schema_migrations exist) and the native core
        binding is loaded and compatible (`schema.migrations` is the count of rows in cc_schema_migrations, informational:
        a fresh install has 0 until the one-time R2 step ran); else 503 with the failing check codes (`database_unreachable`,
        `schema_missing`, `core_unavailable`). Without a database configured (local mode) the database and schema
        checks are skipped and reported `not_configured`. Treat 503 as "take out of rotation", not "restart"."""
        from fastapi.responses import JSONResponse
        checks: list = []
        db_state, migrations = "not_configured", None
        if _db is not None:
            try:
                def _probe():
                    with _db._pool.connection(timeout=2.0) as c:
                        have = c.execute("SELECT to_regclass('cc_runs') IS NOT NULL, "
                                         "to_regclass('cc_workspaces') IS NOT NULL, "
                                         "to_regclass('cc_schema_migrations') IS NOT NULL").fetchone()
                        n = c.execute("SELECT count(*) FROM cc_schema_migrations").fetchone()[0] if have[2] else None
                        c.rollback()
                        return all(have), n
                tables_ok, migrations = await asyncio.get_running_loop().run_in_executor(None, _probe)
                db_state = "ok"
                if not tables_ok:
                    checks.append("schema_missing")
            except Exception as e:  # noqa: BLE001 - a probe that cannot say fails; only the type name is logged
                logger.warning("readiness probe failed: %s", type(e).__name__)
                db_state = "unreachable"
                checks.append("database_unreachable")
        try:
            from context_compiler import _build
            core = str(_build.status().get("status", "unknown"))
        except Exception:  # noqa: BLE001
            core = "error"
        if core in ("incompatible", "error"):
            checks.append("core_unavailable")
        body = {"ready": not checks, "checks": checks, "database": db_state,
                "schema": {"migrations": migrations}, "core": core}
        return JSONResponse(body, status_code=503 if checks else 200)

    @app.get("/api/config")
    async def get_config():
        """Return current monitor configuration."""
        try:
            from context_compiler._core import MonitorConfig
            m = MonitorConfig()
            return {
                "sources": ["tool", "mcp", "rag", "llm_call", "memory"],
                "default_compress": True,
                "default_scan_pii": True,
                "default_guardrails": True,
            }
        except Exception:
            return {"sources": [], "error": "MonitorConfig not available"}

    # ── A/B Compare endpoints ────────────────────────────────────

    @app.get("/api/ab/summary")
    def get_ab_summary():
        """Return A/B comparison summary."""
        if not _db:
            return {"tests": 0, "a_total_tokens": 0, "b_total_tokens": 0, "savings_pct": None, "per_source": []}
        return _db.query_ab_summary()

    @app.post("/api/ab/reset")
    async def reset_ab():
        return {"ok": True}

    # ── Dictionary endpoint ────────────────────────────────────────

    @app.get("/api/dictionary")
    async def get_dictionary(search: str = Query(default="")):
        """Return compression dictionary entries."""
        try:
            from context_compiler._core import dict_compress, dict_entry_count
            from context_compiler.compression_dict import ENGLISH_DICTIONARY
            entries = []
            for verbose, compact in sorted(ENGLISH_DICTIONARY.items(), key=lambda x: len(x[0]) - len(x[1]), reverse=True):
                if search and search.lower() not in verbose.lower() and search.lower() not in compact.lower():
                    continue
                entries.append({
                    "verbose": verbose,
                    "compact": compact,
                    "chars_saved": len(verbose) - len(compact),
                })
            return {"count": dict_entry_count(), "python_entries": len(entries), "entries": entries}
        except Exception as e:  # F-04: no internals in the response
            logger.warning("dictionary listing failed: %s", type(e).__name__)
            return {"count": 0, "entries": [], "error": "dictionary unavailable"}

    # ── Lineage endpoint ─────────────────────────────────────────

    @app.get("/api/lineage")
    def get_lineage():
        """Return lineage summary if available."""
        if not _db:
            return {"nodes": [], "summary": {"total_nodes": 0}}
        return _rc("/api/lineage", {}, 15, _compute_lineage, org_only=True)

    #: Newest packets listed on the Lineage page; the summary is NOT cut by it (it covers the whole window).
    LINEAGE_NODE_LIMIT = 200
    LINEAGE_SUMMARY_SQL = """SELECT COUNT(*), COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0)
        FROM cc_telemetry WHERE timestamp >= NOW() - INTERVAL '24 hours'"""

    def _compute_lineage():
        with _db._pool.connection() as conn:
            n_all, total_in, total_out = conn.execute(LINEAGE_SUMMARY_SQL).fetchone()
            rows = conn.execute("""
                SELECT source_type, source_name, input_tokens, output_tokens,
                       pii_count, blocked, timestamp
                FROM cc_telemetry
                WHERE timestamp >= NOW() - INTERVAL '24 hours'
                ORDER BY timestamp DESC LIMIT %s
            """, (LINEAGE_NODE_LIMIT,)).fetchall()
        n_all, total_in, total_out = int(n_all), int(total_in), int(total_out)

        nodes = []
        for r in rows:
            inp = int(r[2])
            out = int(r[3])
            transformations = []
            if out < inp:
                transformations.append("compressed")
            if int(r[4] or 0) > 0:
                transformations.append("pii_detected")
            if r[5]:
                transformations.append("blocked")
            nodes.append({
                "source": f"{r[0]}/{r[1]}",
                "input_tokens": inp,
                "output_tokens": out,
                "transformations": transformations,
                "timestamp": r[6].isoformat() if r[6] else "",
            })

        return {
            "nodes": nodes,
            "truncated": n_all > len(nodes),
            "total": n_all,
            "summary": {
                "total_nodes": n_all,
                "total_original_tokens": total_in,
                "total_current_tokens": total_out,
                "savings_pct": round((1 - total_out / max(total_in, 1)) * 100, 2),
            },
        }

    # ── Compliance endpoints ───────────────────────────────────────

    @app.get("/api/compliance")
    def get_compliance():
        """Per stored row: how it is protected and whether the original can come back (and why not)."""
        if not _db:
            return {"proofs": [], "verified": 0, "total": 0, "vault_key": _vault_key_present()}
        return _rc("/api/compliance", {}, 15, _compute_compliance, org_only=True)

    def _compute_compliance():
        key = _vault_key_present()
        rows = _db.query_compliance_rows(100)
        return {
            "total": len(rows),
            "vault_key": key,
            "proofs": [_proof_of(r, key) for r in rows],
        }

    @app.post("/api/compliance/verify")
    def verify_compliance():
        """Decrypt every vault token of the newest 500 restorable rows (nothing is returned or kept). Refused without
        the key."""
        from context_compiler.content_protect import CONTENT_VAULT_SCOPE, RestoreError, restore_text
        from context_compiler.vault import PostgresVaultStore
        if not _db:
            return {"verified": 0, "failed": 0, "incomplete": 0, "total": 0}
        rows = _db.query_restorable_content(500)
        if not _vault_key_present():
            return {"verified": 0, "failed": 0, "incomplete": 0, "total": len(rows), "unverifiable": len(rows),
                    "reason": "CC_ENCRYPTION_KEY is not set on the dashboard: restore is refused"}
        verified = failed = incomplete = 0
        for _pid, original, compressed in rows:
            store = PostgresVaultStore.restoring(_db, CONTENT_VAULT_SCOPE, _content_workspace(_pid))  # SO24
            try:
                missing = restore_text(original, store)[1] + restore_text(compressed, store)[1]
            except RestoreError:
                failed += 1
                continue
            if missing:
                incomplete += 1
            else:
                verified += 1
        return {"verified": verified, "failed": failed, "incomplete": incomplete, "total": len(rows)}

    # ── Feature flags endpoint ─────────────────────────────────────

    @app.get("/api/features")
    async def get_features():
        """Return available feature flags and their descriptions."""
        return {
            "flags": [
                {"name": "cache_alignment", "description": "Stabilize message prefixes for provider caching"},
                {"name": "dedup", "description": "Skip duplicate content across turns"},
                {"name": "progressive", "description": "Multi-resolution content summaries"},
                {"name": "rag_scoring", "description": "Re-rank RAG chunks by compressibility"},
                {"name": "time_travel", "description": "Rewind/replay any compression step"},
                {"name": "budget_allocation", "description": "Per-category token budget enforcement"},
                {"name": "context_sharing", "description": "Export/import compressed context between agents"},
                {"name": "anomaly_detection", "description": "Alert on unusual compression patterns"},
                {"name": "compliance_mode", "description": "Cryptographic lossless restore proofs"},
                {"name": "lineage", "description": "Track content origin and transformations"},
                {"name": "compression_dict", "description": "Lossless phrase replacement (2046 entries)"},
                {"name": "ab_mode", "description": "Compare compressed vs passthrough side-by-side"},
            ]
        }

    # ── Playground decompress endpoint ─────────────────────────────

    @app.post("/api/playground/decompress")
    async def playground_decompress(request: Request):
        """Decompress dictionary-compressed text back to readable form."""
        data = await request.json()
        text = data.get("text", "")
        try:
            from context_compiler._core import dict_decompress
            return {"decompressed": dict_decompress(text)}
        except Exception:
            return {"decompressed": text, "error": "Dictionary not available"}

    # ── Content moderation endpoint ─────────────────────────────────

    @app.get("/api/moderation")
    async def get_moderation(run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800),
                             session: str = Query(default="", max_length=64)):
        """Content moderation summary (the last 24 hours overall; ?run= ?runs= ?session= the lifetime of those runs)."""
        bad, sc = _scope_request(run, runs, session)
        if bad:
            return bad
        if sc is not None:
            from starlette.concurrency import run_in_threadpool
            return await run_in_threadpool(lambda: _series_endpoint("moderation", lambda f: _db.query_moderation(run_ids=f["run_ids"]), sc))
        if not _db:
            return {"total_flags": 0, "by_category": {}, "avg_safety_score": 1.0}
        return _db.query_moderation()

    # ── Context Analytics endpoint ─────────────────────────────────

    @app.get("/api/context-analytics")
    def get_context_analytics(request: Request, span_id: str = Query(default="")):
        """The classic span view: a span's distinct pieces (each counted once, AQ content) and the real context
        fill of its latest LLM call (LLM tokens). The run page's Context tab is /api/runs/{id}/context."""
        if not _db:
            return _bad(503, "No database configured")
        if span_id and not _is_uuid(span_id):
            return _bad(400, "invalid span id")
        if not span_id:
            spans = _db.query_spans(limit=1)
            if not spans:
                return {"scope": "span", "span_id": None, "distinct": None, "llm_context": None, "pieces": [],
                        "truncated": False, "can_view_content": _can_view_content(request)}
            span_id = str(spans[0]["span_id"])
        d, err = _run_call(_db, lambda: _db.query_span_context(span_id.lower()))
        if err:
            return err
        return {**d, "span_id": span_id, "can_view_content": _can_view_content(request)}

    # ── Context Analytics actionable endpoints ──────────────────────

    @app.post("/api/context-analytics/simulate")
    async def simulate_compression(request: Request):
        """Simulate compression on pasted text."""
        data = await request.json()
        text = data.get("text", "")
        strategy = data.get("strategy", "smart")

        if not text:
            return {"error": "No text provided"}

        try:
            if strategy == "smart":
                from context_compiler.smart_compress import smart_compress_with_info
                info = smart_compress_with_info(text)
                return info
            elif strategy == "dictionary":
                from context_compiler._core import dict_compress
                compressed = dict_compress(text)
                return {"original": text, "compressed": compressed, "format": "text",
                        "original_chars": len(text), "compressed_chars": len(compressed),
                        "savings_pct": round((1 - len(compressed) / max(len(text), 1)) * 100, 1),
                        "strategy": "Rust dictionary (2046 entries)"}
            elif strategy == "shorthand":
                from context_compiler._core import shorthand_compress
                compressed = shorthand_compress(text)
                return {"original": text, "compressed": compressed, "format": "text",
                        "original_chars": len(text), "compressed_chars": len(compressed),
                        "savings_pct": round((1 - len(compressed) / max(len(text), 1)) * 100, 1),
                        "strategy": "Rust shorthand (139 abbreviations)"}
            elif strategy == "notation":
                from context_compiler.cc_notation import to_notation
                compressed = to_notation(text)
                return {"original": text, "compressed": compressed, "format": "text",
                        "original_chars": len(text), "compressed_chars": len(compressed),
                        "savings_pct": round((1 - len(compressed) / max(len(text), 1)) * 100, 1),
                        "strategy": "AQ Notation (dot/arrow/@ syntax)"}
            else:
                return {"error": f"Unknown strategy: {strategy}"}
        except Exception as e:
            return {"error": str(e)}

    @app.post("/api/context-analytics/compress-piece")
    async def compress_piece(request: Request):
        """What-if re-compression of one stored piece: runs smart compression on its stored text and returns the
        hypothetical before/after. Nothing is sent or changed. 404 when the text is not stored (content storage is
        off by default), 409 when the row has no original text."""
        body, err = await _json_body(request, 4096)
        if err is not None:
            return err
        packet_id = str(body.get("packet_id") or "") if isinstance(body, dict) else ""
        if not _is_uuid(packet_id):
            return _bad(400, "invalid packet id")
        if not _db:
            return _bad(503, "No database configured")
        from starlette.concurrency import run_in_threadpool
        await _audit_log("view_content", packet_id, request)
        content = await run_in_threadpool(_db.query_content, packet_id)
        if not content:
            return _JSONResponse(status_code=404, content={"packet_id": packet_id, "stored": False,
                                                           "error": CONTENT_NOT_STORED})
        original = content.get("original", "") or ""
        if not original:
            return _JSONResponse(status_code=409, content={"packet_id": packet_id, "stored": True,
                                                           "error": "The stored row has no original text to re-compress."})
        try:
            from context_compiler.smart_compress import smart_compress_with_info
            info = smart_compress_with_info(original)
        except Exception as e:  # a compression failure is reported, not a 500 (F-04: type only, not the message)
            logger.warning("re-compression failed: %s", type(e).__name__)
            return _JSONResponse(status_code=500, content={"packet_id": packet_id,
                                                           "error": f"re-compression failed ({type(e).__name__})"})
        compressed = info.get("compressed", original)
        return {"packet_id": packet_id, "hypothetical": True, "stored": True,
                "original_chars": len(original), "compressed_chars": len(compressed),
                "compressed": compressed, "savings_pct": info.get("savings_pct", 0),
                "strategy": info.get("strategy", "smart")}

    # ── Enriched calls with context analysis ────────────────────────

    @app.get("/api/spans/{span_id}/aggregates")
    def get_span_aggregates(span_id: str):
        """Tool usage and latency, latency by span type, and call-to-call lineage."""
        if not _db:
            return {"tools": [], "by_type": [], "a2a": [], "lineage": {"nodes": [], "edges": []}}
        return _db.query_span_aggregates(span_id)

    @app.get("/api/spans/{span_id}/enriched-calls")
    def get_enriched_calls(span_id: str, response: Response,
                           limit: int = Query(default=0, ge=0),
                           offset: int = Query(default=0, ge=0)):
        """Return span calls enriched with accumulated context analysis.

        Optional `limit`/`offset` return one page. Cumulative totals are always
        computed over the whole span, so each page's running totals stay correct.
        The total number of calls is returned in the X-Total-Count header.

        The cumulative sum is computed in SQL (a window function), not by
        fetching every row for the span and looping in Python — a
        long-running span can have tens of thousands of telemetry rows, and
        doing the full O(N) accumulation on every page request (including
        every "load more" scroll) is what hung the Agent Run page. Only the
        requested page's rows are ever fetched into Python now; each
        already carries its correct running total from the database.
        """
        if not _db:
            response.headers["X-Total-Count"] = "0"
            return []
        calls, total_count = _db.query_span_calls_page(span_id=span_id, limit=limit, offset=offset)
        response.headers["X-Total-Count"] = str(total_count)

        enriched = []
        for i, call in enumerate(calls):
            inp = call.get("input_tokens", 0)
            out = call.get("output_tokens", 0)
            cumulative = call.get("cumulative_tokens", out)
            savings = round((1 - out / max(inp, 1)) * 100, 1) if inp > 0 else 0

            # AQ content accumulated so far (AQ's size estimate of tool content), not LLM tokens: there is no
            # window to measure it against. The real context fill is /api/context-analytics llm_context.
            call["accumulated_context"] = {
                "cumulative_tokens": cumulative,
                "step_contribution": out,
            }
            call["savings"] = savings
            call["cumTokens"] = cumulative
            call["index"] = offset + i
            enriched.append(call)

        return enriched

    # ── Analytics (Rust core: cc-analytics via context_compiler._core) ──

    def _core_analytics():
        from context_compiler import _core
        return _core

    def _tool_calls(hours: int, tool: str = "") -> list:
        """Tool calls from cc_telemetry as JSON-ready dicts for the Rust core."""
        if not _db:
            return []
        # Proxy tool calls: tool spans carry the real name and measured duration.
        # SDK tool calls: telemetry with a measured latency.
        with _db._pool.connection() as conn:
            span_rows = conn.execute(
                """SELECT name, (EXTRACT(EPOCH FROM (end_time - start_time)) * 1000),
                          (EXTRACT(EPOCH FROM start_time) * 1000)::bigint
                   FROM cc_spans
                   WHERE kind = 'tool' AND end_time IS NOT NULL
                     AND start_time >= NOW() - (%(hours)s * INTERVAL '1 hour')
                     AND (%(tool)s = '' OR name = %(tool)s)""",
                {"hours": hours, "tool": tool},
            ).fetchall()
            telemetry_rows = conn.execute(
                """SELECT source_name, latency_ms,
                          (EXTRACT(EPOCH FROM timestamp) * 1000)::bigint, NOT blocked
                   FROM cc_telemetry
                   WHERE source_type = 'tool' AND latency_ms > 0
                     AND timestamp >= NOW() - (%(hours)s * INTERVAL '1 hour')
                     AND (%(tool)s = '' OR source_name = %(tool)s)""",
                {"hours": hours, "tool": tool},
            ).fetchall()
        calls = [
            {"tool": r[0] or "unknown", "latency_ms": float(r[1] or 0), "timestamp_ms": int(r[2]), "ok": True}
            for r in span_rows
        ]
        calls += [
            {"tool": r[0] or "unknown", "latency_ms": float(r[1]), "timestamp_ms": int(r[2]), "ok": bool(r[3])}
            for r in telemetry_rows
        ]
        return calls

    @app.get("/api/analytics/tools")
    async def get_tool_analytics(
        hours: int = Query(default=24, ge=1, le=24 * 30),
        bucket_minutes: int = Query(default=60, ge=1, le=24 * 60),
        tool: str = Query(default=""),
    ):
        """Per-tool call counts and latency, plus a p95 time series for the latency graph."""
        import json as _json
        calls = _tool_calls(hours, tool)
        core = _core_analytics()
        calls_json = _json.dumps(calls)
        return {
            "stats": _json.loads(core.analytics_tool_stats(calls_json)),
            "series": _json.loads(core.analytics_latency_series(calls_json, bucket_minutes * 60_000)),
            "total_calls": len(calls),
        }

    @app.get("/api/analytics/lineage")
    def get_lineage(hours: int = Query(default=24, ge=1, le=24 * 30)):
        """Session → conversation → run → tool tree built by the Rust core."""
        import json as _json
        if not _db:
            return []
        with _db._pool.connection() as conn:
            rows = conn.execute(
                """SELECT span_id::text, parent_span_id::text, COALESCE(kind, 'run'),
                          COALESCE(NULLIF(name, ''), agent_id),
                          (EXTRACT(EPOCH FROM start_time) * 1000)::bigint,
                          CASE WHEN end_time IS NULL THEN NULL
                               ELSE (EXTRACT(EPOCH FROM end_time) * 1000)::bigint END
                   FROM cc_spans
                   WHERE start_time >= NOW() - (%(hours)s * INTERVAL '1 hour')""",
                {"hours": hours},
            ).fetchall()
        # The Rust lineage builder (cc-analytics::SpanKind) only recognizes
        # "chat_session" / "conversation" / "run" / "tool" — any other value
        # written into cc_spans.kind (e.g. "agent", from older/other telemetry
        # call sites that predate this 4-level taxonomy) must be normalized
        # here or analytics_lineage() raises a deserialization error for the
        # whole request. "run" ("a single agent run") is the correct mapping
        # for "agent" and the safest fallback for anything else unrecognized.
        _known_kinds = {"chat_session", "conversation", "run", "tool"}
        spans = [
            {
                "span_id": r[0], "parent_id": r[1],
                "kind": r[2] if r[2] in _known_kinds else "run",
                "name": r[3],
                "start_ms": int(r[4]), "end_ms": int(r[5]) if r[5] is not None else None,
            }
            for r in rows
        ]
        return _json.loads(_core_analytics().analytics_lineage(_json.dumps(spans)))

    @app.post("/api/analytics/chart")
    async def evaluate_widget(request: Request):
        """Evaluate one widget spec ({title, group_by, metric}) over tool calls."""
        import json as _json
        from starlette.responses import JSONResponse
        body = await request.json()
        hours = int(body.get("hours", 24))
        spec = {k: body[k] for k in ("title", "group_by", "metric") if k in body}
        calls = _tool_calls(hours)
        try:
            points = _core_analytics().analytics_chart(_json.dumps(spec), _json.dumps(calls))
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return {"title": spec.get("title", ""), "points": _json.loads(points)}

    # ── Agent Analytics endpoint ─────────────────────────────────

    @app.get("/api/agent-analytics")
    def get_agent_analytics(
        agent_id: str = Query(default=""),
        hours: int = Query(default=24),
        status: str = Query(default=""),  # "completed", "active", or ""
    ):
        """Consolidated analytics across all agent runs."""
        if not _db:
            return {"totals": {}, "runs": [], "timeline": []}

        # 'claude-code-session' is proxy/cc_proxy.py's own process-lifetime
        # bookkeeping span (one per proxy start/stop, wrapping main()'s
        # entire runtime) — infrastructure, not a run a user asked for, and
        # it always has call_count=0/no tokens/no conversation since no
        # actual message ever gets attributed to it directly. It would
        # otherwise show up as a noisy, ungrouped, all-zero row every time
        # the proxy restarts.
        conditions = ["1=1", "COALESCE(s.kind, 'run') = 'run'", "s.name != 'claude-code-session'"]
        params = {"hours": hours}

        if agent_id:
            conditions.append("s.agent_id = %(agent_id)s")
            params["agent_id"] = agent_id

        where = " AND ".join(conditions)

        with _db._pool.connection() as conn:
            # All runs
            rows = conn.execute(f"""
                SELECT s.span_id, s.agent_id, s.start_time, s.end_time, s.call_count,
                       s.total_input_tokens, s.total_output_tokens, s.tokens_saved,
                       s.avg_quality, s.total_pii,
                       EXTRACT(EPOCH FROM (COALESCE(s.end_time, NOW()) - s.start_time)) * 1000 as duration_ms,
                       COALESCE(s.session_id, '') as session_id,
                       -- 3-state status instead of just LIVE/DONE: "active" means
                       -- something happened in the last 2 minutes, "idle" means
                       -- the span is still open (end_time IS NULL) but quiet —
                       -- a process that's alive but not currently doing anything
                       -- (e.g. a proxy sitting with no traffic) — "done" means
                       -- end_time was set and nothing happened since. Recent
                       -- activity wins over end_time: the Claude Code proxy
                       -- refreshes a run's end_time after every request
                       -- (cc_runs.end_request), so a run in progress has one.
                       CASE
                           WHEN (SELECT MAX(timestamp) FROM cc_telemetry t WHERE t.span_id = s.span_id)
                                > NOW() - INTERVAL '2 minutes' THEN 'active'
                           WHEN s.end_time IS NOT NULL THEN 'done'
                           WHEN s.start_time > NOW() - INTERVAL '2 minutes' THEN 'active'
                           ELSE 'idle'
                       END as status
                FROM cc_spans s
                WHERE s.start_time >= NOW() - make_interval(hours => %(hours)s) AND {where}
                ORDER BY s.start_time DESC
                LIMIT 200
            """, params).fetchall()

            # Totals
            totals_row = conn.execute(f"""
                SELECT COUNT(*) as total_runs,
                       COALESCE(SUM(s.call_count), 0) as total_calls,
                       COALESCE(SUM(s.total_input_tokens), 0) as total_input,
                       COALESCE(SUM(s.total_output_tokens), 0) as total_output,
                       COALESCE(SUM(s.tokens_saved), 0) as total_saved,
                       COALESCE(SUM(s.total_pii), 0) as total_pii,
                       COALESCE(AVG(s.avg_quality), 1.0) as avg_quality,
                       COUNT(DISTINCT s.agent_id) as unique_agents
                FROM cc_spans s
                WHERE s.start_time >= NOW() - make_interval(hours => %(hours)s) AND {where}
            """, params).fetchone()

            # Timeline (runs per hour)
            timeline_rows = conn.execute(f"""
                SELECT date_trunc('hour', s.start_time) as bucket,
                       COUNT(*) as runs,
                       COALESCE(SUM(s.total_input_tokens), 0) as tokens,
                       COALESCE(SUM(s.tokens_saved), 0) as saved
                FROM cc_spans s
                WHERE s.start_time >= NOW() - make_interval(hours => %(hours)s) AND {where}
                GROUP BY 1 ORDER BY 1
            """, params).fetchall()

            # Real LLM usage per run (recorded on run spans by the proxy)
            run_ids = [r[0] for r in rows]
            from context_compiler import spend as sp
            # Spend and misses per listed run span (context_compiler.spend: the rule sees each conversation's
            # earlier rows too), and the window total over EVERY usage row in the window (no span cap).
            span_pre = ("(u.span_id = ANY(%(ids)s::uuid[]) OR u.run_id IN (SELECT w.run_id FROM cc_llm_usage w "
                        "WHERE w.span_id = ANY(%(ids)s::uuid[]) AND w.run_id IS NOT NULL))")
            span_spend = sp.spend(conn, span_pre, "m.span_id::text", {"ids": run_ids},
                                  post="m.span_id = ANY(%(ids)s::uuid[])") if run_ids else {}
            from datetime import datetime, timedelta, timezone
            wp = {"since": datetime.now(timezone.utc) - timedelta(hours=hours), "agent_id": agent_id or ""}
            win_post = sp.WINDOW_POST + ("" if not agent_id else
                                         " AND m.span_id IN (SELECT span_id FROM cc_spans WHERE agent_id = %(agent_id)s)")
            window_spend = sp.spend(conn, sp.WINDOW_PRE, "'all'", wp, post=win_post).get("all")
            # Individual calls per run, in order, with the rule's miss flag (cache_health finds the causes)
            call_rows = conn.execute(sp.flagged_cte(span_pre) + """
                SELECT m.span_id, m.created_at, m.model, m.inp, m.cr, m.cw, m.out, m.cw1h, m.miss FROM m
                WHERE m.span_id = ANY(%(ids)s::uuid[]) ORDER BY m.created_at, m.id""",
                {"ids": run_ids}).fetchall() if run_ids else []
            restarts = _db._proxy_restarts(conn, [r[1:] for r in call_rows])
            prompt_fields = _db._run_prompt_fields(conn, [str(i) for i in run_ids])
            # AQ compression $ per run: the per-request compression_usd_saved the proxy priced at each request's
            # blended input price (trace.compression_of; the cc_runs.compression_usd_saved source).
            comp_rows = conn.execute(SPAN_COMPRESSION_SQL, {"ids": run_ids, "hours": hours}).fetchall() \
                if run_ids else []

            # Unique agents for filter dropdown
            agents = conn.execute("""
                SELECT DISTINCT agent_id FROM cc_spans
                WHERE start_time >= NOW() - INTERVAL '7 days'
                ORDER BY agent_id
            """).fetchall()

        spend = {sid: _spend_as_run_spend(t) for sid, t in span_spend.items()}
        compression = {str(sid): (int(n or 0), float(usd or 0.0), int(saved or 0)) for sid, n, usd, saved in comp_rows}

        from context_compiler.llm_usage import cache_health
        calls_by_run = {}
        for sid, ts, model, inp_t, cr, cw, out_t, cw1h, miss in call_rows:
            calls_by_run.setdefault(str(sid), []).append(
                {"time": ts, "model": model, "input_tokens": inp_t, "cache_read_tokens": cr,
                 "cache_write_tokens": cw, "cache_write_1h_tokens": cw1h, "output_tokens": out_t, "miss": bool(miss)})
        health_by_run = {sid: cache_health(c, restarts) for sid, c in calls_by_run.items()}

        runs = []
        for r in rows:
            inp = int(r[5] or 0)
            out = int(r[6] or 0)
            saved = int(r[7] or 0)
            savings_pct = round(saved / max(inp, 1) * 100, 1)
            duration = round(float(r[10] or 0), 1)
            is_active = r[12] != "done"

            runs.append({
                "span_id": str(r[0]),
                "agent_id": r[1],
                "start_time": r[2].isoformat() if r[2] else None,
                "end_time": r[3].isoformat() if r[3] else None,
                "is_active": is_active,
                # Finer-grained than is_active: "active" (doing work right
                # now), "idle" (alive, nothing happening), "done" (finished).
                "status": r[12],
                "call_count": r[4] or 0,
                # AQ content sizes (cc_spans: content before / after AQ compression), not LLM tokens. The old
                # input_tokens / output_tokens names stay for API compatibility.
                "content_before_cc_tokens": inp,
                "content_after_cc_tokens": out,
                "input_tokens": inp,
                "output_tokens": out,
                "tokens_saved": saved,
                **_span_compression(compression.get(str(r[0]))),
                "savings_pct": savings_pct,
                "avg_quality": round(float(r[8] or 1), 3),
                "total_pii": int(r[9] or 0),
                "duration_ms": duration,
                "session_id": r[11] or "",
                **_run_spend(spend.get(str(r[0]))),
                **_run_cache_misses(health_by_run.get(str(r[0]))),
                **prompt_fields.get(str(r[0]), {**NO_PROMPT_FIELDS, "ask_first_action": None, "readiness": None}),
            })

        if status == "completed":
            runs = [r for r in runs if not r["is_active"]]
        elif status == "active":
            runs = [r for r in runs if r["is_active"]]

        total_in = int(totals_row[2])
        total_out = int(totals_row[3])
        total_saved = int(totals_row[4])
        # LLM totals: every usage row in the window (not only the listed runs' spans) = the Overview's Spend.
        all_spend = _spend_as_run_spend(window_spend) if window_spend else {}
        comp_all = [sum(c[i] for c in compression.values()) for i in range(3)] if compression else None

        return {
            "totals": {
                "runs": int(totals_row[0]),
                "calls": int(totals_row[1]),
                "content_before_cc_tokens": total_in,
                "content_after_cc_tokens": total_out,
                "input_tokens": total_in,
                "output_tokens": total_out,
                "tokens_saved": total_saved,
                "savings_pct": round(total_saved / max(total_in, 1) * 100, 1),
                "total_pii": int(totals_row[5]),
                "avg_quality": round(float(totals_row[6]), 3),
                "unique_agents": int(totals_row[7]),
                **_span_compression(comp_all),
                # Kept for API compatibility: the AQ compression $ estimate (was tokens_saved at a flat $3/M).
                "cost_saved": round(sum(c[1] for c in compression.values()), 4),
                **_run_spend(all_spend if all_spend.get("llm_calls") else None),
                "llm_cost_scope": "window", "llm_cost_approximate": bool((window_spend or {}).get("approximate")),
                "llm_cache_misses": int((window_spend or {}).get("cache_misses") or 0),
            },
            "runs": runs,
            "timeline": [
                {"time": r[0].isoformat() if r[0] else "", "runs": r[1], "tokens": int(r[2]), "saved": int(r[3])}
                for r in timeline_rows
            ],
            "agents": [r[0] for r in agents],
        }

    # ── Prompt Optimizer ─────────────────────────────────────────
    @app.get("/api/prompt-optimizer/{span_id}")
    async def get_prompt_optimization(span_id: str):
        """Analyze prompts in a span and return optimization recommendations."""
        if not _db:
            return {"recommendations": []}
        calls = _db.query_span_calls(span_id=span_id)
        # Find system prompts
        system_prompts = [c for c in calls if c.get("source_type") == "system"]
        recs = []
        try:
            from context_compiler._core import optimize_prompt
            for sp in system_prompts:
                content = ""
                # Try to get content
                from starlette.concurrency import run_in_threadpool
                c = await run_in_threadpool(_db.query_content, sp.get("packet_id", ""))
                if c:
                    content = c.get("original", "")
                if content:
                    r = optimize_prompt(content)
                    recs.extend(r.get("recommendations", []))
        except Exception:
            pass
        return {"recommendations": recs, "system_prompts_analyzed": len(system_prompts)}

    # ── Attention Map ─────────────────────────────────────────────
    @app.get("/api/attention-map/{span_id}")
    def get_attention_map(span_id: str):
        """Get attention heatmap for a span's context window."""
        if not _db:
            return {"map": [], "zones": []}
        calls = _db.query_span_calls(span_id=span_id)
        total_tokens = sum(c.get("output_tokens", 0) for c in calls)
        window_size = 128000

        # Build attention map
        import math
        points = []
        cumulative = 0
        for c in calls:
            tokens = c.get("output_tokens", 0)
            pos = cumulative / max(window_size, 1)
            # U-shaped attention curve
            cos_val = math.cos(math.pi * pos)
            weight = round(0.6 + 0.4 * abs(cos_val), 3)
            if pos < 0.05: weight = min(1.0, weight + 0.15)
            if pos > 0.95: weight = min(1.0, weight + 0.15)

            zone = "primacy" if pos < 0.15 else "early" if pos < 0.3 else "mid" if pos < 0.45 else "cold_zone" if pos < 0.65 else "late" if pos < 0.8 else "recency"

            points.append({
                "source_type": c.get("source_type", ""),
                "source_name": c.get("source_name", ""),
                "tokens": tokens,
                "position_pct": round(pos * 100, 1),
                "attention_weight": weight,
                "zone": zone,
                "cumulative": cumulative,
            })
            cumulative += tokens

        zones = [
            {"name": "primacy", "range": "0-15%", "attention": 0.95, "description": "High attention — system prompt"},
            {"name": "early", "range": "15-30%", "attention": 0.75, "description": "Good attention"},
            {"name": "mid", "range": "30-45%", "attention": 0.45, "description": "Declining"},
            {"name": "cold_zone", "range": "45-65%", "attention": 0.25, "description": "Lost in the middle"},
            {"name": "late", "range": "65-80%", "attention": 0.55, "description": "Recovering"},
            {"name": "recency", "range": "80-100%", "attention": 0.90, "description": "High attention — recent"},
        ]

        return {"map": points, "zones": zones, "total_tokens": total_tokens, "window_size": window_size}

    # ── Anomaly Feed ──────────────────────────────────────────────
    @app.get("/api/anomalies")
    def get_anomalies(limit: int = 50):
        """Get recent anomaly alerts."""
        # Anomalies are logged in-memory — return from telemetry patterns
        if not _db:
            return {"anomalies": []}
        try:
            with _db._pool.connection() as conn:
                rows = conn.execute(
                    """SELECT packet_id, source_type, source_name, input_tokens, output_tokens,
                              compression_ratio, quality_score, pii_count, timestamp
                       FROM cc_telemetry
                       WHERE quality_score < 0.9 OR pii_count > 0 OR compression_ratio > 0.95
                       ORDER BY timestamp DESC LIMIT %(limit)s""",
                    {"limit": limit}
                ).fetchall()
            anomalies = []
            for r in rows:
                reasons = []
                if r[6] and r[6] < 0.9: reasons.append(f"Low quality: {r[6]:.3f}")
                if r[7] and r[7] > 0: reasons.append(f"PII detected: {r[7]}")
                if r[5] and r[5] > 0.95: reasons.append(f"Low compression: {r[5]:.3f}")
                if reasons:
                    anomalies.append({
                        "packet_id": str(r[0]),
                        "source": f"{r[1]}/{r[2]}",
                        "reasons": reasons,
                        "input_tokens": r[3],
                        "output_tokens": r[4],
                        "timestamp": r[8].isoformat() if r[8] else "",
                    })
            return {"anomalies": anomalies, "total": len(anomalies)}
        except Exception:
            return {"anomalies": [], "total": 0}

    # ── Lineage (per-span) ────────────────────────────────────────
    @app.get("/api/lineage/{span_id}")
    def get_span_lineage(span_id: str):
        """Get content lineage/transformation chain for a span."""
        if not _db:
            return {"nodes": []}
        calls = _db.query_span_calls(span_id=span_id)
        nodes = []
        for c in calls:
            transformations = []
            if c.get("input_tokens", 0) > c.get("output_tokens", 0):
                transformations.append({"type": "compressed", "savings_pct": c.get("savings", 0)})
            if c.get("pii_count", 0) > 0:
                transformations.append({"type": "pii_detected", "count": c["pii_count"]})
            if c.get("blocked"):
                transformations.append({"type": "blocked"})
            nodes.append({
                "packet_id": c.get("packet_id", ""),
                "source": f"{c.get('source_type','')}/{c.get('source_name','')}",
                "tokens_in": c.get("input_tokens", 0),
                "tokens_out": c.get("output_tokens", 0),
                "transformations": transformations,
                "timestamp": c.get("timestamp", ""),
            })
        return {"nodes": nodes, "total": len(nodes)}

    # ── Auth Routes ──────────────────────────────────────────────
    from starlette.concurrency import run_in_threadpool as _auth_threadpool
    from context_compiler.dashboard.security import InsecureStartup as _StoreUnavailable

    from context_compiler.dashboard.access import RefusalAggregator, clear_session_cookie, set_session_cookie
    from context_compiler.dashboard.auth import AuditLog, Role, create_token

    _audit_log_store = AuditLog()

    async def _auth_body(request: Request):
        try:
            data = await request.json()
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    _login_failures = RefusalAggregator()
    from context_compiler.catalog import FailureLimiter as _FailureLimiter
    app.state.signin_limiter = _FailureLimiter(per_minute=10, block_s=60)  # F-03; one per dashboard process

    async def _audit_login_failed(request: Request, username: str, action: str = "login_failed",
                                  actor: str = "anonymous") -> None:
        """First 5 failures per (peer, minute) are individual rows; the rest are counted. The attempted name is
        sanitised (non-printable characters become '?', max 64); the password is never recorded. A password refused
        because SSO is on takes the same path (`password_login_refused_sso`), so it costs the same."""
        safe = "".join(c if c.isprintable() else "?" for c in username)[:64]
        peer = client_ip(request)
        for act, res, req, det in _login_failures.offer(peer, action, "/api/auth/login", request,
                                                         f"username={safe}", budget=5):
            await _audit_write(actor, act, res, req, det)

    @app.post("/api/auth/login")
    async def login(request: Request):
        """Sign in: a bearer token in the body, and the live-stream cookie."""
        data = await _auth_body(request)
        if data is None:
            return _JSONResponse(status_code=400, content={"error": "expected {\"username\", \"password\"}"})
        username = str(data.get("username") or "")[:255]
        # F-03: failed sign-ins are counted per peer address and per account name (cc-core FailureLimiter, 10 a
        # minute, then refused for a minute) before any scrypt work is done; the refusal says nothing about the name.
        import time as _time
        _now, _peer = int(_time.time()), client_ip(request)
        _keys = (f"ip:{_peer}", f"user:{username.lower()}")
        if any(app.state.signin_limiter.blocked(k, _now) for k in _keys):
            await _audit_login_failed(request, username, "login_rate_limited")
            return _JSONResponse(status_code=429, content={"error": "Too many sign-in attempts; try again in a minute"},
                                 headers={"Retry-After": "60"})
        sso, break_glass = False, False
        if install_mode == "shared":  # SSO on: only break-glass accounts may use a password (spec I3)
            from context_compiler import oidc_api
            try:
                sso, break_glass = await _auth_threadpool(oidc_api.password_policy, _db, username)
            except Exception as e:  # fail closed, before the password is checked (no oracle)
                logger.warning("sign-in policy unavailable: %s", type(e).__name__)
                return _JSONResponse(status_code=503, content={"error": "sign-in is unavailable; retry"})
        user = await _auth_threadpool(users.authenticate, username, str(data.get("password") or ""))
        if not user:
            for _k in _keys:
                app.state.signin_limiter.fail(_k, _now)
            await _audit_login_failed(request, username)
            return _JSONResponse(status_code=401, content={"error": "Invalid credentials"})
        if sso and not break_glass:  # exactly the wrong-password answer
            for _k in _keys:
                app.state.signin_limiter.fail(_k, _now)
            await _audit_login_failed(request, username, "password_login_refused_sso", user.username)
            return _JSONResponse(status_code=401, content={"error": "Invalid credentials"})
        # F-12: MFA. Enrolled accounts need a valid TOTP (or recovery) code in `otp`; where the installation requires
        # MFA, an account without it enrols first. A wrong code counts like a wrong password; a missing one does not
        # (it is the first step).
        from context_compiler import mfa as _mfa
        gate = await _auth_threadpool(_mfa.login_gate, users, user, data.get("otp"))
        if gate == "enrol":
            return _JSONResponse(status_code=403, content={"error": "mfa_enrolment_required", "mfa": True})
        if gate == "need":
            return _JSONResponse(status_code=401, content={"error": "mfa_required", "mfa": True})
        if gate == "bad":
            for _k in _keys:
                app.state.signin_limiter.fail(_k, _now)
            await _audit_login_failed(request, username, "mfa_failed", user.username)
            return _JSONResponse(status_code=401, content={"error": "invalid_otp", "mfa": True})
        token = create_token(user.username, user.role, version=user.token_version)
        _audit_log_store.log(user.username, "login", "/api/auth/login",
                             ip=client_ip(request))
        await _audit_write(user.username, "login", "/api/auth/login", request)
        if sso:
            await _audit_write(user.username, "break_glass_login", "/api/auth/login", request)
        resp = _JSONResponse(content={"token": token, "username": user.username, "role": user.role})
        set_session_cookie(resp, token, request)
        return resp

    @app.post("/api/auth/logout")
    async def logout(request: Request):
        """Sign out: revoke the sign-in token on the server and clear the session cookies. The token is the request's
        bearer, else the HttpOnly cookie scoped to this path (the page drops its own copy before it calls this). The
        revocation record lives in the users file until the token would have expired, so every dashboard process
        sharing that file refuses the token. A request without a valid token only clears the cookies; the static API
        key is not a session and is never revoked here."""
        from context_compiler.dashboard.access import COOKIE_NAME as _cookie_name
        from context_compiler.dashboard.auth import verify_token as _verify_token
        header = request.headers.get("authorization", "")
        token = header[7:].strip() if header[:7].lower() == "bearer " else request.cookies.get(_cookie_name, "")
        payload = _verify_token(token) if token else None
        if payload is not None:
            try:
                revoked = await _auth_threadpool(users.revoke_session, token)
            except Exception as e:  # the users file could not be written: the sign-out did not happen, say so
                logger.error("sign-out could not revoke the session: %s", type(e).__name__)
                return _JSONResponse(status_code=503, content={"error": "sign-out could not be recorded; retry",
                                                               "code": "logout_unavailable"})
            if revoked:
                await _audit_write(str(payload.get("sub") or "unknown"), "logout", "/api/auth/logout", request)
        resp = _JSONResponse(content={"ok": True})
        clear_session_cookie(resp)
        return resp

    @app.get("/api/auth/me")
    async def auth_me(request: Request):
        """The signed-in principal (the middleware already authenticated it). Re-arms the live-stream cookie."""
        p = getattr(request.state, "user", None) or {}
        resp = _JSONResponse(content={"authenticated": True, "username": p.get("sub"), "role": p.get("role")})
        header = request.headers.get("authorization", "")
        if p.get("via") == "token" and header[:7].lower() == "bearer ":
            set_session_cookie(resp, header[7:].strip(), request)
        return resp

    @app.get("/api/auth/permissions")
    async def auth_permissions(request: Request):
        """The registered action ids the signed-in role holds, as the Rust core decides them (effective_permissions on
        the dashboard surface). The UI shows a control only for an action listed here, so a button and its API cannot
        disagree."""
        p = getattr(request.state, "user", None) or {}
        from context_compiler.dashboard import permissions
        return {"role": p.get("role"),
                "permissions": permissions.effective_permissions({"sub": p.get("sub") or "", "role": p.get("role") or ""})}

    @app.get("/api/auth/users")
    async def list_auth_users():
        """List all users (admin only). `org_role_managed`: the role comes from IdP group mappings (read-only here);
        the same decision as the access view."""
        rows = users.list_users()
        managed: dict = {}
        if _db is not None and getattr(_db, "_pool", None) is not None and hasattr(_db, "mirror_users"):
            from context_compiler import access_view

            def _managed_sync() -> dict:
                with _db._pool.connection() as conn:
                    try:
                        return access_view.org_roles(conn, [r["username"] for r in rows],
                                                     {r["username"]: r for r in rows})
                    finally:
                        conn.rollback()
            try:
                managed = await _auth_threadpool(_managed_sync)
            except Exception as e:  # noqa: BLE001 - the list still answers; a role is not marked managed
                logger.warning("could not read role mappings: %s", type(e).__name__)
        return [{**r, "org_role_managed": bool(managed.get(r["username"], {}).get("managed"))} for r in rows]

    @app.post("/api/auth/users")
    async def create_user_route(request: Request):
        """Create a user (admin only). Role must be admin, operator or viewer; no default or short passwords."""
        data = await _auth_body(request)
        if data is None:
            return _JSONResponse(status_code=400,
                                 content={"error": "expected {\"username\", \"password\", \"role\"}"})
        from context_compiler.workspace_store import reserved_name
        username = str(data.get("username") or "")
        if reserved_name(username):  # spec 4.2: the prefixes of non-user principal ids and credentials
            return _JSONResponse(status_code=400, content={
                "error": "username: may not start with grp_, sp_, asset_, ws_, ccwt_, ccsp_ or scim_"})
        from context_compiler.dashboard import scope as _scope_mod
        if _scope_mod.is_reserved_account_name(username):  # the shared API key, push token and loopback principals
            return _JSONResponse(status_code=400, content={"error": "username: api-key, push-token and local are reserved"})
        refused = await _auth_threadpool(_scope_mod.install_target_refusal, app, getattr(request.state, "user", None), username)
        if refused is not None:  # an install administrator's name: only an install administrator may take it
            return refused
        try:  # a principal the identity provider made keeps its name: a local namesake would be confused with it
            if await _auth_threadpool(_idp_namesake_sync, username):
                return _JSONResponse(status_code=409, content={"error": "username_taken"})
        except Exception as e:  # noqa: BLE001 - fail closed
            logger.warning("could not check a username: %s", type(e).__name__)
            return _JSONResponse(status_code=503, content={"error": "the username could not be checked; retry"})
        generate = data.get("generate_password") is True
        if generate and data.get("password"):
            return _JSONResponse(status_code=400, content={"error": "give a password or ask for a generated one, not both"})
        password = str(data.get("password") or "")
        if generate:  # the one-time password is made here; the audit row is written first, without it (503: no record, no account)
            from context_compiler.dashboard.auth import one_time_password
            if users.get_user(username) is not None:
                return _JSONResponse(status_code=400, content={"error": "user already exists"})
            try:
                await _audit_write_strict(_actor(request), "user_create", username, request,
                                          f"role={data.get('role') or Role.VIEWER}")
            except Exception as e:  # noqa: BLE001 - no record, no account
                logger.warning("user create refused, audit failed: %s", type(e).__name__)
                return _JSONResponse(status_code=503, content={"error": "the audit record could not be written; nothing was changed"})
            password = one_time_password()
        try:
            user = await _auth_threadpool(users.create_user, username, password, str(data.get("role") or Role.VIEWER))
        except ValueError as e:
            return _JSONResponse(status_code=400, content={"error": str(e)})
        _, err = await _mirror_user(user.username, user.role, True, add_to_default=True)
        if generate:
            return err or _JSONResponse(content={"username": user.username, "role": user.role, "password": password},
                                        headers={"Cache-Control": "no-store"})
        await _audit_write(_actor(request), "user_create", user.username, request, f"role={user.role}")
        return err or {"username": user.username, "role": user.role}

    def _idp_namesake_sync(username: str) -> bool:
        """Whether `username` is already a principal that is not a local account (an IdP user or group, a service
        principal). False without a database with the catalog tables."""
        if not _db or not hasattr(_db, "mirror_users"):
            return False
        with _db._pool.connection() as conn:
            try:
                return conn.execute("SELECT 1 FROM cc_principals WHERE principal_id = %s AND source <> 'local'",
                                    (username,)).fetchone() is not None
            finally:
                conn.rollback()

    def _actor(request: Request) -> str:
        u = getattr(request.state, "user", None)
        return str(u.get("sub") or "unknown") if isinstance(u, dict) else "unknown"

    def _mirror_user_sync(username: str, role: str, active: bool, *, enable_sso_by: Optional[str] = None,
                          unmark: bool = False, restore: Optional[tuple] = None, add_to_default: bool = False):
        """Mirror one changed user into cc_principals (spec 4.2); when that withdrew access, wait for the proxy
        replicas to acknowledge it: the replicas answer, else None. Raises when the row cannot be written (nothing
        is then written). In the same transaction:
        - `enable_sso_by`: an admin enabled the account explicitly; when sign-in made it (cc_sso_accounts), its IdP
          principal is enabled too (mirror_users never enables a non-local principal);
        - `unmark`: the account is being deleted; it stops counting as SSO-made;
        - `restore`: `(previous principal status, previous SSO principal)` to put back after a refused change;
        - `add_to_default`: a new account (local install with the hierarchy on): it becomes a member of ws_default."""
        from context_compiler import identity, idp_store, workspace_store
        if not _db or getattr(_db, "read_only", False) or not hasattr(_db, "mirror_users"):
            return None  # no database (or one without the catalog tables): nothing to mirror
        with _db._pool.connection() as conn:
            before = workspace_store.current_epoch(conn)
            workspace_store.mirror_users(conn, [(username, role, active)], complete=False)
            if add_to_default and active and install_mode == "local" and app.state.workspace_ui:
                workspace_store.add_local_member(conn, username, role, "dashboard")  # a new local account joins ws_default
            if enable_sso_by is not None:
                pid = idp_store.sso_principal(conn, username)
                if pid is not None:
                    idp_store.set_principal_active(conn, pid, True, enable_sso_by)
            if unmark:
                conn.execute("DELETE FROM cc_sso_accounts WHERE username = %s", (username,))
            if restore is not None:
                status, sso_pid = restore
                if sso_pid is not None:
                    idp_store.mark_sso_account(conn, username, sso_pid)
                if status == "active":
                    idp_store.set_principal_active(conn, username, True, "dashboard")
            after = workspace_store.current_epoch(conn)
            conn.commit()
        return identity.wait_for_ack(_db._pool.connection, after) if after != before else None

    def _principal_before_sync(username: str) -> tuple:
        """`(principal status or None, SSO principal or None)`: what a refused change must put back."""
        from context_compiler import idp_store
        if not _db or getattr(_db, "read_only", False) or not hasattr(_db, "mirror_users"):
            return None, None
        with _db._pool.connection() as conn:
            try:
                row = conn.execute("SELECT status FROM cc_principals WHERE principal_id = %s",
                                   (username,)).fetchone()
                return (row[0] if row else None), idp_store.sso_principal(conn, username)
            finally:
                conn.rollback()

    async def _principal_before(username: str):
        """(state, None) or (None, 503 response)."""
        try:
            return await _auth_threadpool(_principal_before_sync, username), None
        except Exception as e:
            logger.warning("could not read a principal: %s", type(e).__name__)
            return None, _JSONResponse(status_code=503, content={
                "error": "workspace access could not be withdrawn; nothing was changed, retry"})

    async def _mirror_user(username: str, role: str, active: bool, *, changed: bool = True, **kw):
        """(replicas or None, None) or (None, 503 response). `changed`: the user store already changed (a create
        or an enable) and only the principal is behind; otherwise nothing was changed."""
        try:
            return await _auth_threadpool(lambda: _mirror_user_sync(username, role, active, **kw)), None
        except Exception as e:
            logger.warning("could not mirror a dashboard user: %s", type(e).__name__)
            return None, _JSONResponse(status_code=503, content={
                "error": "the user was changed but workspace access could not be updated; retry" if changed
                else "workspace access could not be withdrawn; nothing was changed, retry"})

    async def _restore_mirror(username: str, before: Optional[tuple] = None) -> None:
        """After a withdraw-first mirror whose user-store change was refused: mirror the store's state back and put
        the principal's previous status (and SSO mark) back explicitly, since an IdP principal is not enabled by
        the mirror. Best effort; when it fails the principal stays disabled, which fails closed."""
        current = users.get_user(username)
        if current is not None and current.active:
            await _mirror_user(current.username, current.role, True, restore=before)

    def _last_active_admin(username: str) -> bool:
        admins = [u["username"] for u in users.list_users() if u["role"] == Role.ADMIN and u["active"]]
        return admins == [username]

    def _active_admins_after(username: str, role: Optional[str] = None, active: Optional[bool] = None,
                             deleted: bool = False) -> list:
        """The active dashboard admins once `username` is changed (role/active) or deleted."""
        out = []
        for u in users.list_users():
            r, a = u["role"], u["active"]
            if u["username"] == username:
                if deleted:
                    continue
                r, a = (role if role is not None else r), (active if active is not None else a)
            if r == Role.ADMIN and a:
                out.append(u["username"])
        return out

    def _bg_acquire_sync(username: str, admins_after: list):
        """In shared mode: an open transaction holding the settings lock after checking that the change leaves SSO a
        break-glass way in (idp_store.guard_break_glass raises LastBreakGlass). None: nothing to guard."""
        from context_compiler import idp_store
        if install_mode != "shared" or not _db or getattr(_db, "read_only", False) or not hasattr(_db, "mirror_users"):
            return None
        conn = _db._pool.getconn()
        try:
            idp_store.guard_break_glass(conn, username, admins_after)
        except BaseException:
            conn.rollback()
            _db._pool.putconn(conn)
            raise
        return conn

    def _bg_release_sync(conn, commit: bool, remove: Optional[str] = None) -> None:
        from context_compiler import idp_store
        try:
            if commit:
                if remove:
                    idp_store.set_break_glass(conn, remove, False, "dashboard")
                conn.commit()
            else:
                conn.rollback()
        finally:
            _db._pool.putconn(conn)

    async def _bg_guard(username: str, **change):
        """(connection holding the lock or None, None) or (None, error response): 409 `last_break_glass`, 503 when
        the check could not run (fail closed)."""
        from context_compiler import idp_store
        try:
            admins = await _auth_threadpool(lambda: _active_admins_after(username, **change))
            return await _auth_threadpool(_bg_acquire_sync, username, admins), None
        except idp_store.LastBreakGlass as e:
            return None, _JSONResponse(status_code=409, content={"error": str(e)})
        except Exception as e:  # noqa: BLE001
            logger.warning("break-glass check failed: %s", type(e).__name__)
            return None, _JSONResponse(status_code=503, content={
                "error": "the break-glass check could not run; nothing was changed, retry"})

    async def _bg_done(conn, commit: bool, remove: Optional[str] = None) -> None:
        if conn is not None:
            try:
                await _auth_threadpool(_bg_release_sync, conn, commit, remove)
            except Exception as e:  # noqa: BLE001
                logger.warning("break-glass release failed: %s", type(e).__name__)

    @app.patch("/api/auth/users/{username}")
    async def update_user_route(username: str, request: Request):
        """Change a user's role and/or disable or enable it (admin only); mirrored into cc_principals. The last
        active admin cannot be demoted or disabled. A disable withdraws the principal's access first (fail
        closed): if that cannot be written, nothing changes."""
        data = await _auth_body(request)
        if data is None or not data or set(data) - {"role", "active"} \
                or ("active" in data and not isinstance(data["active"], bool)):
            return _JSONResponse(status_code=400, content={"error": "expected {\"role\"} and/or {\"active\"}"})
        user = users.get_user(username)
        if user is None:
            return _JSONResponse(status_code=404, content={"error": "no such user"})
        if "role" in data and data["role"] not in Role.ALL:
            return _JSONResponse(status_code=400, content={"error": f"role must be one of {', '.join(Role.ALL)}"})
        disabling = data.get("active") is False
        from context_compiler.dashboard import scope as _scope_mod
        removing = disabling or ("role" in data and not _scope_mod.permissions.org_admin(str(data["role"])))
        refused = await _auth_threadpool(_scope_mod.install_target_refusal, app, getattr(request.state, "user", None),
                                         username, removing=removing)
        if refused is not None:
            return refused
        guard, err = await _bg_guard(username, role=data.get("role"), active=data.get("active"))
        if err is not None:
            return err
        ok = False
        try:
            try:
                out = await _update_user(username, user, data, request)
            except _StoreUnavailable:  # the users file (with the session version) cannot be written: nothing changed
                return _JSONResponse(status_code=503, content={"error": "the user store is unavailable; retry"})
            ok = getattr(out, "status_code", 200) < 400
            return out
        finally:
            await _bg_done(guard, ok)

    async def _update_user(username: str, user, data: dict, request: Request):
        disabling = data.get("active") is False
        if disabling and _last_active_admin(username):
            return _JSONResponse(status_code=400, content={"error": "the last active admin cannot be disabled"})
        replicas = before = None
        if disabling:  # withdraw first: a failure here leaves both stores as they were
            before, err = await _principal_before(username)
            if err is not None:
                return err
            replicas, err = await _mirror_user(username, user.role, False, changed=False)
            if err is not None:
                return err
        enabling, was_active = data.get("active") is True, user.active
        if "role" in data and not await _auth_threadpool(users.update_role, username, data["role"]):
            if disabling:
                await _restore_mirror(username, before)
            return _JSONResponse(status_code=400, content={"error": "the last admin keeps the admin role"})
        if "active" in data and not await _auth_threadpool(users.set_active, username, data["active"]):
            if disabling:
                await _restore_mirror(username, before)
            return _JSONResponse(status_code=400, content={"error": "the last active admin cannot be disabled"})
        user = users.get_user(username)
        err = None
        if not disabling:  # an enable or a role change: the principal follows the store (a failure keeps it as was)
            # Only a real enable (the account was not active) re-enables the IdP principal: a no-op enable of an
            # active account must not undo a provider's disable.
            replicas, err = await _mirror_user(user.username, user.role, user.active,
                                               enable_sso_by=_actor(request) if enabling and not was_active else None)
            if err is not None and enabling:  # never report (or leave) active while the principal is disabled
                if not was_active:
                    await _auth_threadpool(users.set_active, username, False)
                return _JSONResponse(status_code=503, content={
                    "error": "workspace access could not be restored; the user was not enabled, retry"})
        detail = " ".join(f"{k}={data[k]}" for k in sorted(data))
        if replicas is not None:
            detail += f" acked={replicas['acked']} pending={replicas['pending']}"
        await _audit_write(_actor(request), "user_update", username, request, detail)
        return err or {"username": user.username, "role": user.role, "active": user.active,
                       **({"replicas": replicas} if replicas is not None else {})}

    def _sso_made_sync(username: str) -> bool:
        """Whether sign-in through the identity provider made the dashboard account `username`."""
        from context_compiler import idp_store
        if not _db or not hasattr(_db, "mirror_users"):
            return False
        with _db._pool.connection() as conn:
            try:
                return idp_store.sso_principal(conn, username) is not None
            finally:
                conn.rollback()

    @app.post("/api/auth/users/{username}/password-reset")
    async def reset_user_password_route(username: str, request: Request):
        """Give a local account a new one-time password (admin only). The audit row is written first, without the
        password; when it cannot be written nothing changes (503). Only the hash is stored; the password is in this
        one response (never cached). SSO-made accounts have no local password: 422."""
        from context_compiler.dashboard.auth import one_time_password
        nostore = {"Cache-Control": "no-store"}
        if users.get_user(username) is None:
            return _JSONResponse(status_code=404, content={"error": "no such user"})
        from context_compiler.dashboard import scope as _scope_mod
        refused = await _auth_threadpool(_scope_mod.install_target_refusal, app, getattr(request.state, "user", None), username)
        if refused is not None:
            return refused
        try:
            sso = await _auth_threadpool(_sso_made_sync, username)
        except Exception as e:  # noqa: BLE001 - fail closed
            logger.warning("could not check an account: %s", type(e).__name__)
            return _JSONResponse(status_code=503, content={"error": "the account could not be checked; retry"})
        if sso:
            return _JSONResponse(status_code=422, content={
                "error": "this account signs in through the identity provider and has no local password"})
        try:
            await _audit_write_strict(_actor(request), "user_password_reset", username, request)
        except Exception as e:  # noqa: BLE001 - no record, no reset
            logger.warning("password reset refused, audit failed: %s", type(e).__name__)
            return _JSONResponse(status_code=503, content={"error": "the audit record could not be written; nothing was changed"})
        password = one_time_password()
        try:
            await _auth_threadpool(users.set_password, username, password)
        except ValueError:
            return _JSONResponse(status_code=404, content={"error": "no such user"})
        except _StoreUnavailable:  # fail closed: the password and the session version are one write
            return _JSONResponse(status_code=503, content={"error": "the user store is unavailable; nothing was changed"})
        return _JSONResponse(content={"password": password}, headers=nostore)

    @app.delete("/api/auth/users/{username}")
    async def delete_user_route(username: str, request: Request):
        """Delete a user (admin only): its principal is disabled first (access withdrawn; if that cannot be
        written, nothing changes), then it is removed from the user store, so a restart's mirror keeps the
        principal disabled. The last active admin cannot be deleted."""
        user = users.get_user(username)
        if user is None:
            return _JSONResponse(status_code=404, content={"error": "no such user"})
        if _last_active_admin(username):
            return _JSONResponse(status_code=400, content={"error": "the last active admin cannot be deleted"})
        from context_compiler.dashboard import scope as _scope_mod
        refused = await _auth_threadpool(_scope_mod.install_target_refusal, app, getattr(request.state, "user", None),
                                         username, removing=True)
        if refused is not None:
            return refused
        guard, err = await _bg_guard(username, deleted=True)
        if err is not None:
            return err
        ok = False
        try:
            out = await _delete_user(username, user, request)
            ok = getattr(out, "status_code", 200) < 400
            return out
        finally:
            await _bg_done(guard, ok, remove=username if ok else None)

    async def _delete_user(username: str, user, request: Request):
        before, err = await _principal_before(username)
        if err is not None:
            return err
        replicas, err = await _mirror_user(username, user.role, False, changed=False, unmark=True)
        if err is not None:
            return err
        if not await _auth_threadpool(users.delete_user, username):
            await _restore_mirror(username, before)
            return _JSONResponse(status_code=400, content={"error": "the last active admin cannot be deleted"})
        detail = f"acked={replicas['acked']} pending={replicas['pending']}" if replicas is not None else ""
        await _audit_write(_actor(request), "user_delete", username, request, detail)
        return {"ok": True, **({"replicas": replicas} if replicas is not None else {})}

    @app.get("/api/auth/audit")
    async def get_auth_audit_log(limit: int = Query(default=100, ge=1, le=1000)):
        """Sign-in events (admin only): the durable cc_audit_log rows (org-filtered as /api/audit), or this process's
        in-memory buffer when there is no database or it cannot be read."""
        if _db is not None and getattr(_db, "_pool", None) is not None and hasattr(_db, "query_signins"):
            from context_compiler import rls as _rls
            from context_compiler.dashboard.scope import current_scope
            from starlette.concurrency import run_in_threadpool
            try:
                orgs = _rls.audit_org_filter(current_scope())
                return await run_in_threadpool(lambda: _db.query_signins(limit, orgs))
            except Exception:
                logger.warning("sign-in audit not read from the database, using the in-memory buffer")
        return _audit_log_store.query(limit=limit)

    # ── Claude Code session handoff reports (local files, no DB) ──
    @app.get("/api/handoffs/sessions")
    def handoff_sessions(limit: int = Query(50, ge=1, le=500)):
        found = []
        try:
            root = _claude_projects_root().resolve()
            for proj in root.iterdir():
                try:
                    # Skip project dirs (symlinks/junctions) that lead outside the root:
                    # the report endpoint would refuse them anyway.
                    if not proj.is_dir() or not _safe_segment(proj.name):
                        continue
                    proj.resolve().relative_to(root)
                    files = list(proj.glob("*.jsonl"))
                except (ValueError, OSError):
                    continue
                for f in files:
                    try:
                        st = f.stat()
                    except OSError:
                        continue
                    found.append((st.st_mtime, st.st_size, f))
        except OSError:
            pass
        found.sort(key=lambda t: t[0], reverse=True)
        sessions = []
        for mtime, size, f in found[:limit]:
            sub = f.parent / f.stem / "subagents"
            try:
                n_sub = len(list(sub.glob("agent-*.jsonl"))) if sub.is_dir() else 0
            except OSError:
                n_sub = 0
            sessions.append({
                "id": f.stem, "project": f.parent.name,
                "modified": mtime, "size_mb": round(size / 1048576, 3),
                "subagents": n_sub, "title": _session_title(f),
            })
        return {"sessions": sessions}

    @app.get("/api/handoffs/session/{project}/{session_id}")
    def handoff_session(project: str, session_id: str):
        from fastapi.responses import JSONResponse
        not_found = JSONResponse(status_code=404, content={"error": "session not found"})
        if not (_safe_segment(project) and _safe_segment(session_id)):
            return not_found
        root = _claude_projects_root().resolve()
        path = (root / project / f"{session_id}.jsonl").resolve()
        try:
            path.relative_to(root)
            st = path.stat()
        except (ValueError, OSError):
            return not_found
        if path.suffix != ".jsonl" or not path.is_file():
            return not_found
        return _handoff_report_for(path, st)

    # ── Execution trace (cost & safety control plane, phase 1) ──
    @app.get("/api/trace/request/{request_id}")
    def trace_request(request_id: str, packet_id: str = Query(default="")):
        from fastapi.responses import JSONResponse
        if not _is_uuid(request_id) or (packet_id and not _is_uuid(packet_id)):
            return JSONResponse(status_code=400, content={"error": "invalid id"})
        if not _db:
            return JSONResponse(status_code=503, content={"error": "No database"})
        try:
            d = _db.query_trace_request(request_id, packet_id)
        except Exception as e:
            logger.warning("trace query failed: %s", type(e).__name__)
            return JSONResponse(status_code=503, content={"error": "trace query failed"})
        if d is None:
            return JSONResponse(status_code=404, content={"error": "no trace for this request"})
        p = d.get("packet")
        if p:
            d["steps"] = steps_for_packet(d["steps"], p["packet_id"], p["source_type"], p["source_name"])
        d["components"] = [{"id": c[0], "label": c[1], "group": c[2], "phase": c[3]} for c in _TRACE_COMPONENTS]
        return d

    @app.get("/api/context-diff")
    def context_diff(a: str = Query(default=""), b: str = Query(default="")):
        """Workbench M2a: the context diff of two recorded requests (A = baseline, B = the turn under suspicion).
        Metadata only (keyed fingerprints, token estimates, actions); never a cause, at most "suspected context
        problem"; "no data" when a request was not recorded."""
        from fastapi.responses import JSONResponse
        from context_compiler import context_units
        if not _is_uuid(a) or not _is_uuid(b):
            return JSONResponse(status_code=400, content={"error": "invalid id"})
        if not _db:
            return JSONResponse(status_code=503, content={"error": "No database"})
        from context_compiler.dashboard import scope as _scope_mod
        wf = _scope_mod.workspace_filter()  # None: local mode or an org-wide reader
        try:
            with _db._pool.connection() as conn:
                return context_units.diff(conn, a, b, None if wf is None else [wf["workspace"]])
        except Exception as e:
            logger.warning("context diff failed: %s", type(e).__name__)
            return JSONResponse(status_code=503, content={"error": "context diff failed"})

    @app.get("/api/context-diff/previous")
    def previous_context_diff(request_id: str = Query(default="")):
        from fastapi.responses import JSONResponse
        from context_compiler import context_units
        from context_compiler.dashboard import scope as scope_mod
        if not _is_uuid(request_id):
            return JSONResponse(status_code=400, content={"error": "invalid id"})
        if not _db:
            return JSONResponse(status_code=503, content={"error": "No database"})
        workspace = scope_mod.workspace_filter()
        try:
            with _db._pool.connection() as conn:
                return context_units.previous_diff(conn, request_id, None if workspace is None else [workspace["workspace"]])
        except Exception as error:
            logger.warning("previous context diff unavailable: %s", type(error).__name__)
            return JSONResponse(status_code=503, content={"error": "context diff unavailable"})

    @app.get("/api/trace/graph")
    def trace_graph(since: str = Query(default="")):
        from fastapi.responses import JSONResponse
        try:
            start = _parse_since(since)
        except ValueError:
            return JSONResponse(status_code=400, content={"error": "since must be an ISO-8601 timestamp"})
        if not _db:
            return build_graph([], [], 0, start.isoformat(), [])
        def compute():
            g = _db.query_trace_graph(start)
            out = build_graph(g["components"], g["actions"], g["requests"], start.isoformat(), g["recent"],
                              g.get("decisions"), g.get("substages"))
            out["timing"] = g.get("timing")  # None: the database recorded no request timing in the window
            return out
        # Cached like the Overview (same key rules): the window's length in 5-minute buckets, plus the scope suffix.
        # The read takes no run filter (an org-wide route; the scope guard lets only org-wide callers reach it), so the
        # suffix is empty today and names the workspace should that change. An error is never cached (it propagates).
        from datetime import datetime, timezone
        window = max(0, round((datetime.now(timezone.utc) - start).total_seconds() / 300))
        try:
            return _rc("/api/trace/graph", {"window": window}, 15, compute, f=_workspace_runs_filter())
        except Exception as e:
            logger.warning("trace graph query failed: %s", type(e).__name__)
            return JSONResponse(status_code=500, content={"error": "trace graph query failed"})

    # ── Runs (run-centric dashboard) ──────────────────────────────
    def _workspace_runs_filter() -> Optional[dict]:
        """The run set of a workspace-scoped read (scope.workspace_filter): None in local mode (no filter, the SQL
        unchanged); in shared mode a resolved `{"workspace", "namespaces", "org_wide"}`, or, when the guard resolved
        nothing, `{"namespaces": []}` (nothing, never everything)."""
        from context_compiler.dashboard.scope import current_scope, workspace_filter
        f = workspace_filter()
        if f is None and app.state.install_mode == "shared" and not (current_scope() or {}).get("all"):
            return {"namespaces": [], "org_wide": False}
        return f

    def _group_floor(request: Request, org: bool = False) -> Optional[int]:
        """The minimum group size for this read (`aggregate_only` workspace), else None: the route is unchanged. A
        mode that cannot be read is the last good value, else Standard (privacy_stage.of)."""
        from context_compiler import group_floor_wire as gfw
        from context_compiler.dashboard.scope import request_workspace
        try:
            with _db._pool.connection() as conn:
                n = gfw.aggregate_floor(conn, request_workspace(request.headers), org)
                conn.rollback()
            return n
        except Exception:  # noqa: BLE001 - what privacy_stage last knew
            from context_compiler import privacy_stage
            p = privacy_stage.of(None, request_workspace(request.headers))
            if org:  # an org-wide read whose mode lookup failed: no group may be shown (fail closed)
                return 1_000_000
            return int(p.min_group_size) if p.mode == "aggregate_only" else None

    def _filter_key(f: Optional[dict]) -> str:
        """A cache-key suffix naming a run set (workspace, namespaces, org-wide parts); "" for no filter."""
        if f is None:
            return ""
        import hashlib
        ns = hashlib.sha256(",".join(sorted(f.get("namespaces") or ())).encode()).hexdigest()[:16]
        ids = f.get("run_ids")
        sc = ":" + hashlib.sha256(",".join(sorted(ids)).encode()).hexdigest()[:16] if ids else ""
        cl = f.get("clients")
        cf = ":c" + hashlib.sha256("\x1f".join(sorted(cl)).encode()).hexdigest()[:16] if cl is not None else ""
        gf = f":g{int(f['group_floor'])}" if f.get("group_floor") else ""  # the minimum group size changes the answer
        ws = ":w" + hashlib.sha256(",".join(sorted(f["workspaces"])).encode()).hexdigest()[:16] if f.get("workspaces") is not None else ""
        ws += ":o" + hashlib.sha256(str(f["owner"]).encode()).hexdigest()[:16] if f.get("owner") else ""  # my runs: never another person's cache
        return f":{f.get('workspace', '')}:{ns}:{int(bool(f.get('org_wide')))}{sc}{cf}{gf}{ws}"

    @app.get("/api/runs")
    def list_runs(since: str = Query(default=""), limit: int = Query(default=100, ge=1, le=1000),
                  sort: str = Query(default="recent"), client: str = Query(default="", max_length=32),
                  origin: str = Query(default="", max_length=24), path: str = Query(default="", max_length=12),
                  outcome: str = Query(default="", max_length=8),
                  q: str = Query(default="", max_length=64), namespace: str = Query(default="", max_length=64),
                  paginate: bool = Query(default=False), offset: int = Query(default=0, ge=0, le=1000000)):
        """Root runs in the window. `namespace` (a schema id, `ns_...`) narrows to the root runs the schema's count
        shows (the namespace_summary join: a run with no assignment is `ns_unassigned`); it only narrows the caller's
        scope. A schema the caller may not read, or an unknown one, answers an empty list (limit capped at 100)."""
        from datetime import datetime, timedelta, timezone
        if namespace:
            from context_compiler.catalog_api import NODE_ID
            if not namespace.startswith("ns_") or not NODE_ID.match(namespace):
                return _bad(400, "invalid namespace id")
            limit = min(limit, 100)
        if sort not in RUN_SORTS:
            return _bad(400, "sort must be one of: " + ", ".join(RUN_SORTS))
        if origin and origin not in RUN_ORIGINS:
            return _bad(400, "origin must be one of: " + ", ".join(RUN_ORIGINS))
        if path and path not in RUN_PATHS:
            return _bad(400, "path must be one of: " + ", ".join(RUN_PATHS))
        if outcome and outcome not in ("failed", "blocked"):
            return _bad(400, "outcome must be one of: failed, blocked")
        try:
            start = _parse_since(since) if since else datetime.now(timezone.utc) - timedelta(days=7)
        except ValueError:
            return _bad(400, "since must be an ISO-8601 timestamp")
        extra = _workspace_runs_filter()  # None in local mode: the call (and its SQL) is exactly as before
        extra = {} if extra is None else {"namespaces": extra["namespaces"],
                                          **({"workspace": extra["workspace"]} if "workspace" in extra else {}),
                                          **({"workspaces": extra["workspaces"]} if "workspaces" in extra else {}),
                                          **({"owner": extra["owner"]} if extra.get("owner") else {})}
        if q.strip():  # text search (id, title, agent, model); passed only when given, so other callers are unchanged
            extra["q"] = q.strip()
        no_rows = False
        if namespace:
            if "namespaces" in extra:  # shared mode: the scope's schemas are Rust's answer; only narrow them
                extra["namespaces"] = [namespace] if namespace in extra["namespaces"] else []
                no_rows = not extra["namespaces"]
            else:  # local mode: Rust's read decision on the schema (catalog_api), then the one-schema run filter
                can_read = getattr(app.state, "namespace_readable", None)
                no_rows = not (can_read and can_read(namespace))
                extra["only_namespace"] = namespace
        if path:
            extra["path"] = path
        if outcome:  # failed: the roll-up's failed runs (errors > 0); blocked: runs with blocked (denied) calls
            extra["outcome"] = outcome
        if paginate:
            extra['offset'] = offset
        requested_limit = limit + 1 if paginate else limit
        if no_rows:
            runs, err = [], None
        else:
            runs, err = _run_call(_db, lambda: _db.query_runs(start, requested_limit, sort, client, origin, **extra))
        if err:
            return err
        has_more = paginate and len(runs) > limit
        if paginate:
            runs = runs[:limit]
        wset = (_workspace_runs_filter() or {}).get("workspaces")
        if wset is not None and runs:  # a department or org list: each row says which workspace it belongs to
            _db.attach_workspaces(runs, wset)
        try:
            counts = _db.guard_counts([r["run_id"] for r in runs])
        except Exception as e:  # the Runs list never fails because of guard counts
            logger.warning("guard counts not read: %s", type(e).__name__)
            counts = {}
        try:
            observed = _db.observed_runs([r["run_id"] for r in runs])
        except Exception as e:  # like the guard counts: the Runs list never fails because of a label
            logger.warning("observe-only runs not read: %s", type(e).__name__)
            observed = set()
        for r in runs:
            r["guard_warnings"], r["guard_blocks"] = counts.get(r["run_id"], (0, 0))
            r["observe_only"] = str(r["run_id"]) in observed
        from context_compiler.run_active import attach_active
        try:  # the proxy's warm sessions; an unreachable proxy shows one notice, never an error per row
            proxy_status = attach_active(runs, _proxy_status())
        except Exception:
            proxy_status = attach_active(runs, None)
        result = {"since": start.isoformat(), "runs": runs, "proxy_status": proxy_status}
        own = (_workspace_runs_filter() or {}).get("owner")
        if own:  # the User level ("my runs"): say whether the runs here are attributed to people at all (S8)
            from context_compiler import view_level as _vl
            stats, serr = _run_call(_db, lambda: _db.own_run_stats((_workspace_runs_filter() or {}).get("workspaces") or [], own))
            result.update({**_vl.label(_workspace_runs_filter()), "attribution": serr or stats})
        if getattr(app.state, "execution_mode", None) == "embedded":
            result["proxy_status"] = "not_applicable"
        if paginate:
            result['pagination'] = {'offset': offset, 'page_size': limit, 'has_more': has_more,
                                    'next_offset': offset + limit if has_more else None,
                                    'note': 'Live history: newly active runs can move between pages. Search is applied before pagination. Cost order uses the stored estimate, which can differ from the recomputed costs shown, so a cost-sorted page is not strictly ordered by the shown figure.'}
        return result

    @app.get("/api/debug/setup")
    def debug_setup():
        """The Debug setup page's state read (any signed-in user; documentation plus state, no controls): is debug mode on in
        the proxy, its settings, the held count, whether this dashboard forwards /v1/debug (decided by the proxy's state; `decided_by` is `env` only
        when the proxy did not answer and the dashboard's own CC_PROXY_DEBUG setting stands in).
        `reachable` false: the proxy did not answer, so the state is unknown."""
        st = _debug_state()
        raw = st["raw"]
        dbg = raw.get("debug") if raw.get("reachable") else None
        return {"reachable": bool(raw.get("reachable")), "debug": dbg, "dashboard_forwards": st["enabled"],
                "decided_by": st["source"], "install_mode": app.state.install_mode, "switch": _debug_switch_view()}

    def _debug_switch_view() -> dict:
        """The console switch's state for the setup page (Rust resolves it): on / off / expired, who and when, the settings,
        the limits the form needs, and whether it can be changed here at all (`available`: a writable database)."""
        from context_compiler import debug_switch as _ds
        if not _ds.available():
            return {"available": False, "reason": "This build has no debug switch. Rebuild the core.", "state": "off", "locked": False}
        stored = None
        if _db is not None and hasattr(_db, "debug_switch_read"):
            try:
                stored = _db.debug_switch_read()
            except Exception as e:  # no table yet, or the database is down: the switch reads as off
                logger.warning("debug switch not read: %s", type(e).__name__)
        writable = bool(_db) and not getattr(_db, "read_only", False) and hasattr(_db, "debug_switch_save")
        out = _ds.view(stored, os.environ.get("CC_PROXY_DEBUG"))
        out["available"] = writable
        out["reason"] = "" if writable else "The switch is stored in the database, and this dashboard has no writable database."
        return out

    @app.put("/api/debug/setup/switch")
    async def put_debug_switch(request: Request):
        """Switch debug mode on or off from the console (organization admin: `config` permission, org-wide session).
        Body `{enabled, confirm?, minutes?, timeout_s?, on_timeout?, max_paused?}`. On needs the typed word (DEBUG) and turns
        itself off after `minutes` (15, 60 or 240; default 60). Rust decides every rule; 409 `locked` when CC_PROXY_DEBUG is set in
        the environment. Audited first: not applied when the audit row cannot be written. The proxy applies it within seconds,
        without a restart."""
        import json as _json
        from starlette.concurrency import run_in_threadpool
        from starlette.responses import JSONResponse as _JR
        from context_compiler import debug_switch as _ds
        if not _ds.available():
            return _bad(503, "this build has no debug switch: rebuild the core")
        if not _db or getattr(_db, "read_only", False) or not hasattr(_db, "debug_switch_save"):
            return _bad(503, "no writable database: debug mode cannot be switched from here")
        try:
            body = await request.json()
        except Exception:
            return _bad(400, 'send {"enabled": true|false, ...}')
        if not isinstance(body, dict) or len(_json.dumps(body)) > 2_000:
            return _bad(400, 'send {"enabled": true|false, ...} (at most 2 kB)')
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")
        try:
            current = await run_in_threadpool(_db.debug_switch_read)
        except Exception:
            current = None
        plan = _ds.plan(body, os.environ.get("CC_PROXY_DEBUG"), current, actor)
        if plan.get("ok") is not True:
            code = str(plan.get("error") or "invalid_request")
            return _JR(status_code=409 if code == "locked" else 422, content={"error": plan.get("message") or code, "reason": code})
        rec = plan["record"]
        detail = {"enabled": rec["enabled"], "until": rec["until"] if rec["enabled"] else None, "timeout_s": rec["timeout_s"],
                  "on_timeout": rec["on_timeout"], "max_paused": rec["max_paused"]}
        try:
            await _audit_write_strict(actor, "debug_switch", "CC_PROXY_DEBUG", request, detail=_json.dumps(detail, sort_keys=True))
        except Exception:
            return _bad(503, "the change could not be audit-logged, so it was not applied")
        try:
            await run_in_threadpool(lambda: _db.debug_switch_save(rec, actor))
        except Exception as e:
            logger.warning("debug switch not stored: %s", type(e).__name__)
            return _bad(503, "the switch could not be stored")
        return {"switch": _debug_switch_view()}

    @app.get("/api/runs/heatmap")
    def runs_heatmap(since: str = Query(default=""), limit: int = Query(default=500, ge=1, le=1000),
                     kind: str = Query(default="agents"), client: str = Query(default="", max_length=32)):
        """The rows behind the Runs heatmap. kind=agents: the root runs, exactly the /api/runs payload. kind=subagents:
        the sub-agent runs of those root runs (same window, same workspace scope), each with its parent agent."""
        if kind not in ("agents", "subagents"):
            return _bad(400, "kind must be agents or subagents")
        # explicit values for every parameter: a Query(...) default left out would arrive as a Query object
        res = list_runs(since=since, limit=limit, sort="recent", client=client, origin="", path="", outcome="", q="",
                        namespace="", paginate=False, offset=0)
        if kind == "agents" or not isinstance(res, dict):
            return res
        subs, err = _run_call(_db, lambda: _db.query_subagent_runs(res["runs"]))
        if err:
            return err
        return {"since": res["since"], "kind": "subagents", "runs": subs, "roots": len(res["runs"]),
                "proxy_status": res["proxy_status"]}

    @app.get("/api/runs/by-span/{span_id}")
    def run_by_span(span_id: str):
        if not _is_uuid(span_id):
            return _bad(400, "invalid span id")
        found, err = _run_call(_db, lambda: _db.run_for_span(span_id.lower()))
        if err:
            return err
        return found if found else _bad(404, "no run for this span")

    def _run_cached(route: str, rid: str, extra: dict, compute):
        """A big run's timeline and signals take seconds to read and change slowly: a one-minute read cache per run (local
        single-user install only; a shared install reads per caller, so the visibility of each person is never mixed)."""
        if install_mode == "shared":
            return compute()
        return _rc(route, {"id": rid, **extra}, 60.0, compute)

    def _one_run(run_id: str, fn):
        if not _is_uuid(run_id):
            return _bad(400, "invalid run id")
        d, err = _run_call(_db, lambda: fn(run_id.lower()))
        if err:
            return err
        return _bad(404, "run not found") if d is None else d

    @app.get("/api/runs/stale")
    def get_stale_runs(minutes: int = Query(default=5, ge=1, le=STALE_MAX_MINUTES), clients: str = Query(default="", max_length=600)):
        """Runs that are still open but quiet for `minutes` minutes (default 5): client, last event, tool in flight. Cached
        15 s per scope, workspace, clients and minutes (the key carries the caller's run set)."""
        bad, cl = parse_client_param(clients)
        if bad:
            return bad
        return _series_endpoint(f"stale-runs:{minutes}", lambda f: _db.query_stale_runs(minutes, f), clients=cl)

    @app.get("/api/runs/running")
    def get_running_runs(clients: str = Query(default="", max_length=600)):
        """Runs active right now: root runs whose family has an open span or a usage row within the last RUNNING_MINUTES
        minutes (a constant, not a parameter), at most RUNNING_LIST_LIMIT with the true count. The inverse of
        /api/runs/stale. Cached 15 s per scope, workspace and clients. Declared before /api/runs/{run_id}."""
        bad, cl = parse_client_param(clients)
        if bad:
            return bad
        return _series_endpoint("running-runs", lambda f: _db.query_running_runs(f), clients=cl)

    @app.get("/api/runs/ops")
    def get_runs_ops(view: str = Query(default="all", pattern="^(needs-me|waiting|stalled|all)$"),
                     clients: str = Query(default="", max_length=600)):
        """Runs operations queue (runs_ops.py, states from cc-runstate): the root runs with open activity in the caller's
        run set, each with its state, basis, confidence, threshold and time in state; the rows of `view` and the count
        of every view. Thresholds are the workspace's stuck-alert settings. Cached 15 s per scope, workspace, clients
        and view. Declared before /api/runs/{run_id}."""
        bad, cl = parse_client_param(clients)
        if bad:
            return bad
        return _series_endpoint(f"runs-ops:{view}", lambda f: _db.query_runs_ops(view, f), clients=cl)

    @app.get("/api/runs/compare")
    def compare_runs(request: Request, a: str = Query(default="", max_length=64), b: str = Query(default="", max_length=64)):
        """Two runs side by side (run_compare.py; Rust decides every delta, alignment and the text diff). Both ids go
        through the scope guard (RUN_PAIR) and the run-set check again here; a missing, foreign or hidden run on either
        side is one 404 "run not found" that does not say which. Text only when the viewer may see stored text.
        Declared before /api/runs/{run_id}."""
        if not _is_uuid(a) or not _is_uuid(b):
            return _bad(400, "a and b must be run ids")
        if not _db or not hasattr(_db, "_pool"):
            return _bad(503, "comparing runs needs the database")
        from context_compiler.dashboard.scope import request_workspace
        ws = request_workspace(request.headers)  # the run scope guard already decided both ids in this workspace
        from context_compiler import run_compare as rc
        rf = _workspace_runs_filter()

        def read():
            mode, store, _ceiling = _judging_inputs(ws)
            viewer = {"privacy_mode": mode or "standard", "store_content": store, "can_read_text": bool(_can_view_content(request))}
            fa = rc.run_facts(_db, a.lower(), ws, viewer, rf)
            fb = rc.run_facts(_db, b.lower(), ws, viewer, rf) if fa is not None else None
            if fa is None or fb is None:
                return None
            return rc.compare(fa, fb)
        d, err = _run_call(_db, read)
        if err:
            return err
        return _bad(404, "run not found") if d is None else d

    def _with_execution_summary(d, run_id: str):
        """Adds `execution_summary` (nodes, failed, recovered_failures, approvals_pending, coverage_ratio) to a run
        answer; the run was already scope-checked by the call that produced `d`. Nothing else in `d` changes."""
        if isinstance(d, dict) and _db:
            from context_compiler import catalog_store as store
            from context_compiler import exec_tree
            try:
                with _db._pool.connection() as conn:
                    d["execution_summary"] = exec_tree.summary(conn, store.workspace_of_run(conn, run_id.lower()), run_id)
            except Exception as e:
                logger.warning("execution summary failed: %s", type(e).__name__)
                d["execution_summary"] = {"available": False}
        return d

    def _with_run_source(d, run_id: str):
        """Adds `run_source` (path, which stored facts this run carries, and what it does not carry and why). Reads
        existence flags only; a failed read says nothing was determined rather than inventing a list."""
        if isinstance(d, dict) and isinstance(d.get("run"), dict) and _db:
            from context_compiler import catalog_store as store
            from context_compiler import exec_tree, run_source
            try:
                ids = [str(d["run"]["run_id"])] + [str(c["run_id"]) for c in d.get("children") or []]
                with _db._pool.connection() as conn:
                    ws = store.workspace_of_run(conn, run_id.lower())
                    carries = run_source.read_carries(conn, ids, ws, exec_tree.run_key(ws, run_id.lower()))
                    conn.rollback()
                d["run_source"] = run_source.build(d["run"].get("path"), carries)
            except Exception as e:
                logger.warning("run source failed: %s", type(e).__name__)
                d["run_source"] = {"path": d["run"].get("path"), "carries": {}, "not_carried": [], "unavailable": True}
        return d

    def _with_observed(d):
        """`run.observe_only`: whether the run is an observe-only import (the source step), not a guess from its client label."""
        if isinstance(d, dict) and isinstance(d.get("run"), dict) and _db:
            try:
                d["run"]["observe_only"] = str(d["run"].get("run_id")) in _db.observed_runs([d["run"].get("run_id")])
            except Exception as e:  # a label, never a reason to fail the page
                logger.warning("observe-only run not read: %s", type(e).__name__)
                d["run"]["observe_only"] = False
        return d

    @app.get("/api/runs/{run_id}")
    def get_run_detail(run_id: str):
        return _with_observed(_with_run_source(_with_execution_summary(_with_live_status(_one_run(run_id, lambda rid: _db.query_run(rid))), run_id), run_id))

    @app.get("/api/runs/{run_id}/execution")
    def get_run_execution(run_id: str, status: str = Query(default="", max_length=32), type: str = Query(default="", max_length=32),
                          tool: str = Query(default="", max_length=128), retries: str = Query(default="", max_length=16),
                          approval: str = Query(default="", max_length=32), limit: int = Query(default=200, ge=1, le=1000),
                          cursor: str = Query(default="", max_length=16)):
        """The run's execution tree (cc/exec-tree/v1): workflow, teams, agents, model calls, tools and approvals with
        attempts, coverage and the cost rollup. Same scope check as the run detail (a run outside the caller's
        workspace is `run not found`); events are stored per workspace, so nothing of another workspace is counted."""
        from context_compiler import catalog_store as store
        from context_compiler import exec_tree
        if retries not in ("", "yes", "recovered"):
            return _bad(400, "invalid retries filter")
        rf = _workspace_runs_filter()

        def read(rid):
            with _db._pool.connection() as conn:
                _db._timebox(conn)
                if not _db._in_callers_workspace(conn, rid, rf) or not conn.execute(
                        "SELECT 1 FROM cc_runs WHERE run_id = %s::uuid", (rid,)).fetchone():
                    return None
                return exec_tree.tree(conn, store.workspace_of_run(conn, rid), rid, status=status or None,
                                      type=type or None, tool=tool or None, approval=approval or None,
                                      retries=retries or None, limit=limit, cursor=cursor or None,
                                      family=lambda: [str(r[0]) for r in _db._descendants(conn, [rid], 501)[0]])
        return _one_run(run_id, read)

    @app.get("/api/runs/{run_id}/requests")
    def get_run_requests(run_id: str, request: Request, turn: Optional[int] = Query(default=None, ge=0, le=1_000_000),
                         agent: str = Query(default="")):
        if agent and not _is_uuid(agent):
            return _bad(400, "invalid agent run id")
        return _one_run(run_id, lambda rid: _db.query_run_requests(rid, turn, agent.lower(), _can_view_content(request)))

    @app.get("/api/runs/{run_id}/context")
    def get_run_context(run_id: str, request: Request, request_id: str = Query(default="")):
        if request_id and not _is_uuid(request_id):
            return _bad(400, "invalid request id")
        d = _one_run(run_id, lambda rid: _db.query_run_context(rid, request_id.lower() or None))
        if isinstance(d, dict):
            d["can_view_content"] = _can_view_content(request)
        return d

    @app.get("/api/runs/{run_id}/quality")
    def get_run_quality(run_id: str, request: Request):
        """Prompt scores, ask-first history and readiness assessments of the run. Readiness questions are text only for
        a principal with the `content` permission (Sealed: a marker state; Encrypted: withheld)."""
        can = _can_view_content(request)
        d = _one_run(run_id, lambda rid: _db.query_run_quality(rid, can_view_content=can))
        if isinstance(d, dict):
            d["can_view_content"] = can
        return d

    @app.get("/api/runs/{run_id}/timeline")
    def get_run_timeline(run_id: str, order: str = Query(default="desc", max_length=8)):
        if order not in ("asc", "desc"):
            return _bad(400, "order must be asc or desc")
        return _one_run(run_id, lambda rid: _run_cached("run-timeline", rid, {"order": order}, lambda: _db.query_run_timeline(rid, order)))

    @app.get("/api/runs/{run_id}/flight-recorder")
    def get_run_flight_recorder(run_id: str):
        def read(rid):
            from context_compiler import flight_store
            with _db._pool.connection() as conn:
                ids = _db._run_ids(conn, rid)
                from context_compiler.dashboard.scope import workspace_filter
                selected = workspace_filter()
                return flight_store.read(conn, ids, workspace=selected["workspace"] if selected else None) if ids else None
        return _one_run(run_id, read)

    @app.get("/api/runs/{run_id}/tool-calls/{span_id}")
    def get_run_tool_call(run_id: str, span_id: str, request: Request):
        """One tool call of the run family: its name and allow-listed command head for every reader; the captured
        command (opt-in, tool_command_capture.py) only for a principal with the `content` permission. Sealed: the
        length-and-hash marker only. Encrypted: withheld (the dashboard does not decrypt)."""
        if not _is_uuid(span_id):
            return _bad(400, "invalid tool call id")
        can = _can_view_content(request)
        d = _one_run(run_id, lambda rid: _db.query_run_tool_call(rid, span_id.lower(), can))
        if isinstance(d, dict):
            d["can_view_content"] = can
        return d

    @app.get("/api/runs/{run_id}/warnings")
    def get_run_warnings(run_id: str, subagents: bool = True):
        """Warnings of the run and, with subagents=1 (the default), its subagents; subagents=0 counts the run's own agent only."""
        return _one_run(run_id, lambda rid: _db.query_run_warnings(rid, subagents))

    @app.get("/api/runs/{run_id}/warnings/{component}")
    def get_run_warning_items(run_id: str, component: str, offset: int = Query(default=0, ge=0, le=1_000_000),
                              limit: int = Query(default=50, ge=1, le=200), subagents: bool = True):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", component):
            return _bad(400, "invalid component")
        return _one_run(run_id, lambda rid: _db.query_run_warning_items(rid, component, offset, limit, subagents))

    @app.get("/api/runs/{run_id}/signals")
    def get_run_signals(run_id: str):
        """Six signals (quality, incident, safety, cost, enforcement, coverage) on the run, each turn and each run of the
        family, rolled up and classified in Rust; same scope check as the run detail."""
        return _one_run(run_id, lambda rid: _run_cached("run-signals", rid, {}, lambda: _db.query_run_signals(rid)))

    @app.get("/api/runs/{run_id}/incidents")
    def get_run_incidents(run_id: str):
        """The incidents linked to the run or its subagents (the Incidents tab of the run page); same scope check as the run detail."""
        return _one_run(run_id, lambda rid: _db.query_run_incidents(rid))

    @app.get("/api/runs/{run_id}/injection")
    def get_run_injection(run_id: str):
        """Injection events of the run and its subagents: counts by rule, source type, source name, action and source
        class (external / local read / user) and the newest events with turn and time. Counted in Rust
        (cc_safety::injection_report); never the matched text (the table does not hold it)."""
        return _one_run(run_id, lambda rid: _db.query_run_injection(rid))

    @app.get("/api/runs/{run_id}/health")
    def get_run_health(run_id: str):
        return _one_run(run_id, lambda rid: _db.query_run_health(rid))

    @app.get("/api/runs/{run_id}/time-use")
    def get_run_time_use(run_id: str):
        return _one_run(run_id, lambda rid: _db.query_run_time_use(rid))

    @app.get("/api/runs/{run_id}/tool-graph")
    def get_run_tool_graph(run_id: str):
        return _one_run(run_id, lambda rid: _db.query_run_tool_graph(rid))

    @app.get("/api/runs/{run_id}/lineage")
    def get_run_lineage(run_id: str):
        return _one_run(run_id, lambda rid: _db.query_run_lineage(rid))

    @app.get("/api/runs/{run_id}/agents")
    def get_run_agents(run_id: str):
        return _one_run(run_id, lambda rid: _db.query_run_agents(rid))

    @app.get("/api/runs/{run_id}/delegation")
    def get_run_delegation(run_id: str):
        """The run's delegation tree (structure and own costs; context_compiler.delegation)."""
        return _with_execution_summary(
            _one_run(run_id, lambda rid: _db.query_run_delegation(rid, _workspace_runs_filter())), run_id)

    @app.get("/api/runs/{run_id}/plan")
    def get_run_plan(run_id: str, request: Request):
        """The plan snapshots (counts only), metrics and findings of the run and each sub-agent; the captured item
        titles (opt-in, plan_text_capture.py) only for a principal with the `content` permission."""
        can = _can_view_content(request)
        d = _one_run(run_id, lambda rid: _db.query_run_plan(rid, _workspace_runs_filter(), can))
        if isinstance(d, dict):
            d["can_view_content"] = can
        return d

    @app.get("/api/delegation/summary")
    def get_delegation_summary(days: int = Query(default=7, ge=1, le=30),
                               clients: str = Query(default="", max_length=600)):
        """Per client: delegation shape and plan figures of the root runs started in the last `days` days (the
        caller's run set), and the per sub-agent type statistics. ?clients=a,b: only those clients' runs."""
        if not _db:
            return {"error": "No database"}
        bad, cl = parse_client_param(clients)
        if bad:
            return bad
        return _series_endpoint(f"delegation-summary:{days}", lambda f: _db.query_delegation_summary(days, f),
                                clients=cl)

    @app.get("/api/models/summary")
    def get_models_summary(request: Request, range: str = Query(default="24h", max_length=8),
                           clients: str = Query(default="", max_length=600)):
        """Cost > By model: one row per model of the window (calls, spend with its estimated / unpriced flags, tokens, cache,
        latency, time to first token, speed, thinking and tool share, failure rate, clients, runs, context window) and the
        per-model spend / calls / p95 latency over time. The caller's run set only (shared mode); ?clients=a,b narrows by
        client. Counts, costs and times only. Cached 15 s per scope, workspace, clients and range."""
        from context_compiler.dashboard import series as ser
        if range not in ser.RANGES:
            return _bad(400, "range must be one of " + ", ".join(ser.RANGES))
        bad, cl = parse_client_param(clients)
        if bad:
            return bad
        return _series_endpoint(f"models-summary:{range}", lambda f: _db.query_models_summary(range, f), clients=cl,
                                floor=_group_floor(request))

    @app.get("/api/models/{model:path}/series")
    def get_model_series(model: str, range: str = Query(default="24h", max_length=8),
                         clients: str = Query(default="", max_length=600)):
        """Cost > By model, one model: spend, calls, cache hit and latency over time, the latency histogram, by client and
        by agent type, context use against the model's window and the tools it asked for. The model id is validated
        (422); the same scope, clients and cache rules as /api/models/summary."""
        from context_compiler.dashboard import model_analytics as ma
        from context_compiler.dashboard import series as ser
        if not ma.MODEL_PATTERN.fullmatch(model):
            return _bad(422, "model must match " + ma.MODEL_RE)
        if range not in ser.RANGES:
            return _bad(400, "range must be one of " + ", ".join(ser.RANGES))
        bad, cl = parse_client_param(clients)
        if bad:
            return bad
        return _series_endpoint(f"model-series:{range}:{model}", lambda f: _db.query_model_series(model, range, f), clients=cl)

    @app.get("/api/prompt-effectiveness")
    def get_prompt_effectiveness(days: int = Query(default=7, ge=1, le=30), limit: int = Query(default=50, ge=1, le=200),
                                 clients: str = Query(default="", max_length=600)):
        """Per client: the outcome of each human prompt (cost, calls, tool errors, repeats, retries, rework signal),
        the waste index and its relation to the prompt's clarity score; the worst `limit` prompts (ids only, no
        text). ?clients=a,b: only those clients' runs."""
        if not _db:
            return {"error": "No database"}
        bad, cl = parse_client_param(clients)
        if bad:
            return bad
        return _series_endpoint(f"prompt-effect:{days}:{limit}", lambda f: _db.query_prompt_effectiveness(days, limit, f),
                                clients=cl)

    # ── Run ETA (run_eta.py; the arithmetic is Rust, cc-analytics eta) ──
    def _eta_model(f):
        """(model, built_at) for the caller's run set, rebuilt once an hour (and at once while it has no history)."""
        from context_compiler import run_eta
        key = f"eta-model{_filter_key(f)}"

        def build():
            with _db._pool.connection() as conn:
                rows = run_eta.history_rows(conn, f)
            return run_eta.build_model(rows), _monotonic_wall()

        m = _cached(key, 3600, build)
        if m[0].runs == 0:
            with _ttl_lock:
                _ttl_cache.pop(key, None)
        return m

    def _monotonic_wall() -> float:
        import time
        return time.time()

    def _eta_unavailable(reason: str, run_id: str = ""):
        from context_compiler import run_eta
        return run_eta.unavailable(reason, run_id)

    def _eta_gate():
        """A reason the ETA is off (None when it can run)."""
        from context_compiler import run_eta
        if not _db:
            return "no_database"
        if not run_eta.settings()["enabled"]:
            return "disabled"
        if not run_eta.supported():
            return "unsupported_core"
        return None

    @app.get("/api/runs/{run_id}/eta")
    def get_run_eta(run_id: str):
        if not _is_uuid(run_id):
            return _bad(400, "invalid run id")
        rid = run_id.lower()
        why = _eta_gate()
        if why:
            return {"eta": _eta_unavailable(why, rid)}
        from context_compiler import run_eta
        f = _workspace_runs_filter()

        def compute():
            model, built = _eta_model(f)
            with _db._pool.connection() as conn:
                rows = run_eta.one_rows(conn, rid, f)
            now = _monotonic_wall()
            mine = [r for r in rows if r["run_id"] == rid]
            if not mine:
                return {"eta": _eta_unavailable("no_requests", rid)}
            est = run_eta.estimate(model, mine + [r for r in rows if r["run_id"] != rid], now)
            return {"eta": est[0], "as_of": now, "model": {"runs": model.runs, "built_at": built}}

        try:
            return _cached(f"eta-run:{rid}{_filter_key(f)}", 10, compute)
        except Exception as e:  # report-only: the page keeps working with the elapsed time
            logger.warning("run eta not computed: %s", type(e).__name__)
            return {"eta": _eta_unavailable("error", rid)}

    def _add_live_extras(est: list, f) -> None:
        """Adds `tool_in_flight` (str or None), `model`, `root_run_id` and, for a sub-agent, `parent_visible` to each live row (one
        extra read inside the cached compute). Local mode (no run-set filter): every parent is visible, so the ids stay and
        `parent_visible` is true. Shared mode: a parent (or root) outside the caller's run set is REDACTED: `parent_run_id` and
        `root_run_id` are replaced by an opaque per-response token `hidden_root`, `parent_visible` is false; the same when the
        extras read fails or times out (visibility unknown is treated as not visible, never left in). The other fields are left
        out on a failed read, which the page shows as unknown (the dash), never as "none"."""
        x = None
        try:
            x = _db.query_eta_live_extras([e["run_id"] for e in est], f)
            if not isinstance(x, dict) or x.get("available") is False:
                x = None
        except Exception as e:  # report-only: the rows still carry the estimate
            logger.warning("live eta extras not read: %s", type(e).__name__)
        visible = set((x or {}).get("visible") or ())
        roots = (x or {}).get("roots") or {}
        tokens: dict = {}
        for e in est:
            if x is not None:
                e["tool_in_flight"] = x["tools"].get(e["run_id"])
                e["model"] = x["models"].get(e["run_id"])
                root = roots.get(e["run_id"])
                if root and root != e["run_id"] and (f is None or root in visible):
                    e["root_run_id"] = root
            if not e.get("parent_run_id"):
                continue
            if f is None:
                e["parent_visible"] = True
                continue
            root = roots.get(e["run_id"])
            if x is not None and root in visible:
                e["parent_visible"] = True
                continue
            e["parent_visible"] = False
            e.pop("root_run_id", None)
            key = e["parent_run_id"] if root is None else root
            e["hidden_root"] = tokens.setdefault(key, f"h{len(tokens) + 1}")
            e["parent_run_id"] = ""

    @app.get("/api/eta/live")
    def get_eta_live():
        why = _eta_gate()
        if why:
            return {"runs": [], "counts": {}, "unavailable": why}
        from context_compiler import run_eta
        f = _workspace_runs_filter()

        def compute():
            model, built = _eta_model(f)
            with _db._pool.connection() as conn:
                rows = run_eta.live_rows(conn, f)
            now = _monotonic_wall()
            est = [e for e in run_eta.estimate(model, rows, now) if e["activity"] != "inactive"]
            est.sort(key=lambda e: -e["last_activity"])
            _add_live_extras(est, f)
            s = run_eta.settings()
            return {"runs": est, "counts": run_eta.counts(est), "as_of": now,
                    "window": {"live_s": s["live_window_s"], "waiting_s": s["waiting_window_s"]},
                    "model": {"runs": model.runs, "built_at": built}}

        try:
            return _cached(f"eta-live{_filter_key(f)}", 10, compute)
        except Exception as e:
            logger.warning("live eta not computed: %s", type(e).__name__)
            return {"runs": [], "counts": {}, "unavailable": "error"}

    @app.get("/api/runs/{run_id}/advisor")
    def get_run_advisor(run_id: str):
        if not _is_uuid(run_id):
            return _bad(400, "invalid run id")
        d, err = _run_call(_db, lambda: _db.query_run_advisor(run_id.lower()))
        if err:
            return err
        if d is None:
            return _bad(404, "run not found")
        out, err = _run_call(_db, lambda: _advisor_payload(d, _db))
        return err or out

    @app.get("/api/advisor/top")
    def get_advisor_top():
        from datetime import datetime, timezone
        from context_compiler.advisor import aggregate
        got, err = _run_call(_db, lambda: _cached_single("advisor_scan", ADVISOR_SCAN_TTL_S, _db.advisor_scan, swr=True))
        if err:
            return err
        scan, stale = got
        actions = _soft_actions(_db)  # fresh: a just-marked fix shows at once
        d, err = _run_call(_db, lambda: aggregate(scan["runs"], actions, datetime.now(timezone.utc)))
        from context_compiler import tool_decisions_api
        try:  # cached beside the scan, same TTL (it reads up to DECISION_ROWS rows); it never raises itself
            tool, _ = _cached_single("tool_fixes", ADVISOR_SCAN_TTL_S,
                                     lambda: tool_decisions_api.weekly_tool_report(_db))
        except Exception:
            tool = {}
        return err or {**d, "partial": scan["partial"], "runs_scanned": len(scan["runs"]), "since": scan["since"],
                       "stale": stale, "tool_fixes": tool.get("fixes") or [],
                       "tool_decisions": {k: tool.get(k) for k in ("decisions", "partial", "limit")}}

    @app.get("/api/advisor/actions")
    def get_advisor_actions():
        d, err = _run_call(_db, lambda: _db.advisor_actions())
        return err or {"actions": d}

    @app.post("/api/advisor/actions")
    async def post_advisor_action(request: Request):
        from starlette.concurrency import run_in_threadpool
        from context_compiler.advisor import parse_advisor_action
        ctype = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":  # also keeps simple cross-site form posts out
            return _bad(415, "Content-Type must be application/json")
        raw = bytearray()
        try:
            async for chunk in request.stream():
                raw += chunk
                if len(raw) > ADVISOR_ACTION_MAX_BODY:
                    return _bad(413, "request body too large")
            body = json.loads(bytes(raw))
        except Exception:
            return _bad(400, "invalid JSON body")
        parsed = parse_advisor_action(body)
        if isinstance(parsed, str):
            return _bad(400, parsed)
        if getattr(_db, "read_only", False):
            return _bad(403, "dashboard is read-only")
        _, err = await run_in_threadpool(_run_call, _db, lambda: _db.set_advisor_action(**parsed))
        return err or {"ok": True, "finding_key": parsed["finding_key"], "applied": parsed["applied"]}

    from context_compiler.tool_decisions_api import register_routes as _register_tool_decision_routes
    _register_tool_decision_routes(app, lambda: _db)

    from context_compiler.client_tool_events import register_routes as _register_client_tool_event_routes
    _register_client_tool_event_routes(app, lambda: _db)

    from context_compiler.catalog_api import register_routes as _register_catalog_routes
    _register_catalog_routes(app, lambda: _db, _audit_write)

    from context_compiler.workspace_api import register_routes as _register_workspace_routes
    _register_workspace_routes(app, lambda: _db, _audit_write, strict_audit=_audit_write_strict)

    from context_compiler.scim_api import register_routes as _register_scim_routes
    _register_scim_routes(app, lambda: _db, _audit_write)  # answers 404 outside shared mode

    from context_compiler.oidc_api import register_routes as _register_oidc_routes
    _register_oidc_routes(app, lambda: _db, _audit_write)  # answers 404 outside shared mode

    from context_compiler.signin_link import register_routes as _register_signin_link_routes
    _register_signin_link_routes(app, users, _audit_write)  # `aq quickstart`: one-time loopback sign-in link

    from context_compiler.mfa_api import register_routes as _register_mfa_routes
    _register_mfa_routes(app, _audit_write)  # local accounts: enrolment, policy, admin reset (F-12)

    from context_compiler.profile_api import register_routes as _register_profile_routes
    _register_profile_routes(app, _audit_write, _audit_write_strict, _sso_made_sync)  # the Profile page: own identity, password, preferences

    from context_compiler.saml_api import register_routes as _register_saml_routes
    _register_saml_routes(app, lambda: _db, _audit_write)  # SAML 2.0 SP-initiated SSO; 404 outside shared mode

    from context_compiler.workload_api import register_routes as _register_workload_routes
    _register_workload_routes(app, lambda: _db, _audit_write)  # AWS IAM / OIDC workload identity; 404 outside shared mode

    from context_compiler.oauth_api import register_routes as _register_oauth_routes
    _register_oauth_routes(app, lambda: _db, _audit_write)  # answers 404 outside shared mode

    from context_compiler.identity_admin_api import register_routes as _register_identity_admin_routes
    _register_identity_admin_routes(app, lambda: _db, _audit_write)  # answers 404 outside shared mode

    from context_compiler.identity_sync_api import register_routes as _register_identity_sync_routes
    _register_identity_sync_routes(app, lambda: _db, _audit_write)  # automatic identity (directory sync); 404 outside shared mode

    @app.on_event("startup")
    async def _identity_sync_scheduler() -> None:
        """The directory sync schedule: off unless CC_IDENTITY_SYNC=on AND the org turned the schedule on in the page."""
        from context_compiler import identity_sync_runner as _isr
        if not _isr.enabled() or _db is None or not hasattr(_db, "_pool"):
            return
        runner = _isr.SyncRunner(lambda: _db, lambda: getattr(app.state, "users", None))
        app.state.identity_sync_runner = runner
        runner.start()

    @app.on_event("shutdown")
    async def _identity_sync_scheduler_stop() -> None:
        r = getattr(app.state, "identity_sync_runner", None)
        if r is not None:
            await r.stop()

    @app.on_event("startup")
    async def _compliance_rescan_scheduler() -> None:
        """The scheduled compliance rescan: off unless CC_COMPLIANCE_RESCAN=on. Never blocks start-up (a background task)."""
        from context_compiler import compliance_rescan as _cr
        if not _cr.enabled() or _db is None or not hasattr(_db, "_pool"):
            return
        runner = _cr.RescanRunner(lambda: _db, shared=lambda: getattr(app.state, "install_mode", "local") == "shared",
                                  proxy_status=lambda: _proxy_status())
        app.state.compliance_rescan_runner = runner
        runner.start()

    @app.on_event("shutdown")
    async def _compliance_rescan_scheduler_stop() -> None:
        r = getattr(app.state, "compliance_rescan_runner", None)
        if r is not None:
            await r.stop()

    from context_compiler.access_view import register_routes as _register_access_view_routes
    _register_access_view_routes(app, lambda: _db)  # effective access of one person + the role matrix; 404 outside shared mode

    from context_compiler.custom_roles_api import register_routes as _register_custom_roles_routes
    from context_compiler.idp_preview import register_routes as _register_idp_preview_routes
    _register_idp_preview_routes(app, lambda: _db)  # IdP mapping preview + drift (read-only); 404 outside shared mode
    _register_custom_roles_routes(app, lambda: _db, _audit_write, strict_audit=_audit_write_strict)  # custom roles + assignments; 404 outside shared mode
    from context_compiler.role_view_api import register_routes as _register_role_view_routes
    _register_role_view_routes(app, lambda: _db)  # GET /api/me/view (role-based views); 404 outside shared mode
    from context_compiler.view_scopes_api import register_routes as _register_view_scopes_routes
    _register_view_scopes_routes(app, lambda: _db)  # GET /api/me/view-scopes (view levels)
    from context_compiler.org_tree_api import register_routes as _register_org_tree_routes
    _register_org_tree_routes(app, lambda: _db, _audit_write_strict)  # GET /api/account/org-tree (the organization tree; Rust decides visibility)
    from context_compiler.scope_prefs_api import register_routes as _register_scope_prefs_routes
    _register_scope_prefs_routes(app, lambda: _db)  # GET/PUT /api/account/scope-prefs (the person's own sidebar preferences; Rust rules)
    from context_compiler.view_as_api import register_routes as _register_view_as_routes
    _register_view_as_routes(app, lambda: _db)  # /api/me/view-as (view as: a read-only role preview for org admins)

    from context_compiler.admin_users import register_routes as _register_admin_users_routes
    _register_admin_users_routes(app, lambda: _db)  # the consolidated Users view: list + summary, local access, local history

    from context_compiler.access_report import register_routes as _register_access_report_routes
    _register_access_report_routes(app, lambda: _db, _audit_write)  # effective-access export + role-change history; 404 outside shared mode
    from context_compiler.access_reviews_api import register_routes as _register_access_reviews_routes
    _register_access_reviews_routes(app, lambda: _db, _audit_write, strict_audit=_audit_write_strict)  # review campaigns; 404 outside shared mode

    # Connectors (C3 R3): the Account console routes and, in shared mode with a writable database, the background
    # sync runner (one asyncio task; each sync runs in a worker thread). Local mode: routes 404, no runner.
    from context_compiler.connector_api import ConnectorRunner as _ConnectorRunner
    from context_compiler.connector_api import register_routes as _register_connector_routes
    app.state.connector_runner = None
    if install_mode == "shared" and _db is not None and not getattr(_db, "read_only", False)             and hasattr(_db, "_pool"):
        _runner = app.state.connector_runner = _ConnectorRunner(lambda: _db)

        @app.on_event("startup")
        async def _start_connector_runner() -> None:
            _runner.start()

        @app.on_event("shutdown")
        async def _stop_connector_runner() -> None:
            await _runner.stop()
    _register_connector_routes(app, lambda: _db, _audit_write)

    # CapMesh registry consumption (capmesh_api.py / capmesh_sync.py): Account routes (404 outside shared mode) and, in
    # shared mode with a writable database, one daemon thread following the registry's change feed.
    from context_compiler.capmesh_api import register_routes as _register_capmesh_routes
    from context_compiler.capmesh_sync import CapmeshWorker as _CapmeshWorker
    app.state.capmesh_worker = None
    if install_mode == "shared" and _db is not None and not getattr(_db, "read_only", False)             and hasattr(_db, "_pool") and os.environ.get("CC_CAPMESH_WORKER", "1") != "0":
        _cm_worker = app.state.capmesh_worker = _CapmeshWorker(lambda: _db)

        @app.on_event("startup")
        async def _start_capmesh_worker() -> None:
            _cm_worker.start()

        @app.on_event("shutdown")
        async def _stop_capmesh_worker() -> None:
            _cm_worker.stop()
    _register_capmesh_routes(app, lambda: _db)

    # Gateway reconciliation (C3 R3 G18): shared mode with a writable database only; one runner per install (each
    # tick holds an advisory lock, so a second replica's tick skips). Report-only, never on the proxy's path.
    app.state.gateway_reconciler = None
    if install_mode == "shared" and _db is not None and not getattr(_db, "read_only", False)             and hasattr(_db, "_pool"):
        from context_compiler.gateway_reconcile import Reconciler as _Reconciler
        _reconciler = app.state.gateway_reconciler = _Reconciler(_db._pool)

        @app.on_event("startup")
        async def _start_gateway_reconciler() -> None:
            _reconciler.start()

        @app.on_event("shutdown")
        async def _stop_gateway_reconciler() -> None:
            await _reconciler.stop()

    from context_compiler.project_api import register_routes as _register_project_routes
    _register_project_routes(app, lambda: _db, _audit_write)
    from context_compiler.application_api import register_routes as _register_application_routes
    _register_application_routes(app, lambda: _db, _audit_write)
    from context_compiler.local_attribution_api import register_routes as _register_attribution_routes
    _register_attribution_routes(app, lambda: _db, _audit_write)
    from context_compiler.department_api import register_routes as _register_department_routes
    _register_department_routes(app, lambda: _db, _audit_write)
    from context_compiler.sample_org_api import register_routes as _register_sample_org_routes
    _register_sample_org_routes(app, lambda: _db, _audit_write)  # the sample organization (admin only)
    from context_compiler.workspace_split_api import register_routes as _register_split_routes
    _register_split_routes(app, lambda: _db, _audit_write)  # split a workspace by client (admin only)
    from context_compiler.delegation_api import register_routes as _register_delegation_routes
    _register_delegation_routes(app, lambda: _db, _audit_write)  # delegated administration (D-E1)
    from context_compiler.monitoring_api import register_routes as _register_monitoring_routes
    _register_monitoring_routes(app, lambda: _db, _cached_single)  # D-E2 roll-ups: plain def, scope-keyed single flight
    from context_compiler.auditor_api import register_routes as _register_auditor_routes
    _register_auditor_routes(app, lambda: _db, _cached_single)  # E1b auditor views: config history, would-deny, evidence
    from context_compiler import alert_jobs as _alert_jobs
    if _db is not None and not getattr(_db, "read_only", False) and hasattr(_db, "alert_job_connection"):  # scheduled alert evaluation + delivery (shared mode)
        _alert_jobs.register(app, _db.alert_job_connection, lambda: getattr(app.state, "install_mode", "local"))

    from context_compiler.tool_access_api import register_routes as _register_tool_access_routes
    _register_tool_access_routes(app, lambda: _db, _audit_write)

    # MCP gateway control plane (C3 R3): every route answers 404 outside shared mode
    from context_compiler.mcp_gateway_api import register_routes as _register_mcp_gateway_routes
    _register_mcp_gateway_routes(app, lambda: _db, _audit_write)

    # Prompt registry (Confident AI parity Task 8): versions, labels, rollback; atomic compare-and-set writes
    from context_compiler.prompt_api import register_routes as _register_prompt_routes
    _register_prompt_routes(app, lambda: _db, _audit_write)

    # A2A gateway control plane (C3 R4): every route answers 404 outside shared mode
    from context_compiler.a2a_gateway_api import register_routes as _register_a2a_gateway_routes
    _register_a2a_gateway_routes(app, lambda: _db, _audit_write)

    # Gateway control plane (C3 R3 gateways): every route answers 404 outside shared mode. Registered before cost_api,
    # so /api/account/cost/reconciliation is this module's, not a workspace id of /api/account/cost/{workspace_id}.
    from context_compiler.gateway_api import register_routes as _register_gateway_routes
    _register_gateway_routes(app, lambda: _db, _audit_write)

    # Key management (BYOK, plan 2026-11-04-kms-byok): the org's key service key, rotation and the off switch
    from context_compiler.key_api import register_routes as _register_key_routes
    _register_key_routes(app, lambda: _db, _audit_write)

    # Embedded SDK control plane (C3 R3 EM8-EM18, EM29): /api/runtime/*, CC-token authenticated by the handlers; every
    # route answers 404 outside shared mode and 503 runtime_not_configured without CC_RUNTIME_SIGNING_KEY. In shared
    # mode with a writable database it also starts the lease expiry sweep.
    from context_compiler.runtime_api import register_routes as _register_runtime_routes
    _register_runtime_routes(app, lambda: _db, lambda: _rules_config().get("rules"))

    from context_compiler.cost_api import register_routes as _register_cost_routes
    _register_cost_routes(app, lambda: _db)  # budget and cost-setting writes are audited by cost_store

    from context_compiler.quality_ab_api import register_routes as _register_quality_ab_routes
    _register_quality_ab_routes(app, lambda: _db)

    from context_compiler.eval_api import register_routes as _register_eval_routes
    _register_eval_routes(app, lambda: _db)  # outcome evaluation (plan 2026-11-07): workspace scoped
    from context_compiler.eval_online_api import register_routes as _register_eval_online_routes
    _register_eval_online_routes(app, lambda: _db, _audit_write_strict, _scoped_workspace, cache=_rc)  # online quality (eval v2 E5)
    from context_compiler.eval_gate_api import register_routes as _register_eval_gate_routes
    _register_eval_gate_routes(app, lambda: _db, _scoped_workspace, _audit_write_strict)  # E6: pinned baseline + regression gate
    from context_compiler.eval_review_api import register_routes as _register_eval_review_routes
    _register_eval_review_routes(  # datasets from traces, synthetic goldens, review queue, calibration view (evaluation v2, E3)
        app, lambda: _db, _audit_write_strict, _judging_inputs,
        lambda: [u for u in users.list_users() if u.get("active") and u.get("role") in ("admin", "operator")])
    from context_compiler.workflow_api import register_routes as _register_workflow_routes
    _register_workflow_routes(app, lambda: _db, _audit_write_strict)
    from context_compiler.widgets_api import register_routes as _register_widget_routes
    _register_widget_routes(app, lambda: _db, _scoped_workspace, _workspace_runs_filter, cache=_rc)  # widget dashboards and widget query
    from context_compiler.assurance_api import register_routes as _register_assurance_routes
    _register_assurance_routes(app, lambda: _db, _audit_write_strict)

    from context_compiler.connect_api import register_routes as _register_connect_routes
    _register_connect_routes(app, lambda: _db, _audit_write)  # Connect page: catalogue, passive check, optional test

    from context_compiler.sources_api import register_routes as _register_sources_routes
    _register_sources_routes(app, lambda: _db)  # data sources panel and header chip: facts to the Rust verdict

    from context_compiler.dashboard.routing_api import register_routes as _register_routing_routes
    _register_routing_routes(app, get_db=lambda: _db)  # Connect > Routing: effective client profiles and upstream routing, read-only
    from context_compiler.dashboard import clients_api as _clients_api
    _clients_api.register_routes(app, _audit_write_strict)  # Clients & routing editor: the managed clients file (Phase A)
    from context_compiler.dashboard import upstreams_api as _upstreams_api
    _upstreams_api.register_routes(app, _audit_write_strict)  # Clients & routing editor: the managed upstreams file (Phase B)

    # Anomaly detector (I-4): the routes always; the tick thread always (idle while the admin setting is off) when the database is writable.
    from context_compiler import incidents_api as _incidents_api
    _incidents_api.register_routes(app, lambda: _db, _audit_write_strict)  # settings read live (instance_settings.effective)
    _anomaly_ticker = _incidents_api.start_ticker(app, lambda: _db)
    from context_compiler import provider_keys_api as _provider_keys_api
    _provider_keys_api.register_routes(app, lambda: _db, _audit_write_strict,
                                       shared=lambda: app.state.install_mode == "shared")  # connect flow: sealed provider keys, hint only
    from context_compiler import approvals_api as _approvals_api
    _approvals_api.register_routes(app, lambda: _db, _audit_write_strict, mode=lambda: install_mode)
    # Findings workflow state (docs/findings-state.md): ack / snooze / fix / dismiss per workspace, audit-first
    from context_compiler.dashboard import findings_api as _findings_api
    _findings_api.register_routes(app, lambda: _db, _audit_write_strict)
    # Action Center (docs/superpowers/specs/2026-11-29-action-center.md): ranked actions by level, a run's actions, their state
    from context_compiler.dashboard import actions_api as _actions_api
    _actions_api.register_routes(app, lambda: _db, _audit_write_strict,
                                 advisor_scan=lambda: _cached_single("advisor_scan", ADVISOR_SCAN_TTL_S, _db.advisor_scan, swr=True)[0],
                                 content_capture=_content_capture_on)
    from context_compiler.dashboard import interventions_api as _interventions_api
    _interventions_api.register_routes(app, lambda: _db, _audit_write_strict, runs_filter=lambda: _workspace_runs_filter())
    if _anomaly_ticker is not None:
        @app.on_event("startup")
        async def _start_anomaly_ticker() -> None:
            _anomaly_ticker.start()

        @app.on_event("shutdown")
        async def _stop_anomaly_ticker() -> None:
            _anomaly_ticker.stop()

    # Evaluation judging (Settings > Evaluation): one background task in this process, never the proxy's request path.
    # Each pass judges a sample of stored sessions for the workspaces whose switch is `content` and whose every gate holds;
    # otherwise it records why it did nothing. Off with CC_EVAL_JUDGE_SCHEDULER=0; needs a writable database.
    app.state.judge_scheduler = None
    app.state.eval_pipeline = None
    if _db is not None and not getattr(_db, "read_only", False) and hasattr(_db, "_pool") \
            and os.environ.get("CC_EVAL_PIPELINE", "1").strip() != "0":
        # The async pipeline (phase E8) replaces the 15-minute batch: finished runs are queued and judged within a minute.
        from context_compiler.eval_pipeline_workers import PipelineWorkers as _PipelineWorkers

        def _pipeline_context(ws: str):
            mode, store, _ceiling = _judging_inputs(ws)
            return mode, store

        def _pipeline_ceiling() -> str:
            from context_compiler import instance_settings as _is
            return _is.effective("CC_EVAL_JUDGING_CEILING")

        _pipeline = app.state.eval_pipeline = _PipelineWorkers(lambda: _db, _pipeline_context, _pipeline_ceiling,
                                                               shared=install_mode == "shared")

        @app.on_event("startup")
        async def _start_eval_pipeline() -> None:
            _pipeline.start()

        @app.on_event("shutdown")
        async def _stop_eval_pipeline() -> None:
            _pipeline.stop()
    # Judges and rules (design 2026-11-21): the engine loop exists always but every pass returns before it touches the
    # database unless the `judges_rules` flag is on; a model call is only ever made through judge_engine's spend gate.
    app.state.judge_engine = None
    if _db is not None and not getattr(_db, "read_only", False) and hasattr(_db, "_pool"):
        from context_compiler.judge_engine import JudgeEngine as _JudgeEngine

        def _judge_context(ws: str):
            mode, store, _ceiling = _judging_inputs(ws)
            return mode, store

        def _judge_ceiling() -> str:
            from context_compiler import instance_settings as _is
            return _is.effective("CC_EVAL_JUDGING_CEILING")

        _jengine = app.state.judge_engine = _JudgeEngine(lambda: _db, _judge_context, _judge_ceiling)

        @app.on_event("startup")
        async def _start_judge_engine() -> None:
            _jengine.start()

        @app.on_event("shutdown")
        async def _stop_judge_engine() -> None:
            _jengine.stop()
    # The retired 15-minute batch stays behind CC_EVAL_LEGACY_BATCH=1 (it does not run beside the pipeline).
    if _db is not None and not getattr(_db, "read_only", False) and hasattr(_db, "_pool") \
            and os.environ.get("CC_EVAL_LEGACY_BATCH", "0").strip() == "1" \
            and os.environ.get("CC_EVAL_JUDGE_SCHEDULER", "1").strip() != "0":
        from context_compiler.eval_judge_scheduler import JudgeScheduler as _JudgeScheduler

        def _judging_context(ws: str):
            mode, store, _ceiling = _judging_inputs(ws)
            return mode, store

        def _judging_ceiling() -> str:
            from context_compiler import instance_settings as _is
            return _is.effective("CC_EVAL_JUDGING_CEILING")

        _judge_sched = app.state.judge_scheduler = _JudgeScheduler(lambda: _db, _judging_context, _judging_ceiling,
                                                                   shared=install_mode == "shared")

        @app.on_event("startup")
        async def _start_judge_scheduler() -> None:
            _judge_sched.start()

        @app.on_event("shutdown")
        async def _stop_judge_scheduler() -> None:
            _judge_sched.stop()

    from context_compiler.version_api import register_routes as _register_version_routes
    _register_version_routes(app, lambda: _proxy_status())
    from context_compiler.attachments_api import register_routes as _register_attachment_routes
    _register_attachment_routes(app, lambda: _db)

    # ── Runaway guard (docs/superpowers/specs/2026-10-12-runaway-guard-design.md) ──
    def _ro():
        """Read-only database: it refuses every write, whoever asks."""
        return bool(getattr(_db, "read_only", False))

    def _ro_config():
        """Read-only settings, rules and channels for this request: the database refuses writes, or the signed-in
        role cannot change configuration. Run stops are gated by _ro() alone (operators keep them)."""
        from context_compiler.dashboard.access import can
        return _ro() or not can("config")

    def _ro_write():
        """Read-only run controls (the Stop button) for this request: the database refuses writes, or the role
        cannot write."""
        from context_compiler.dashboard.access import can
        return _ro() or not can("write")

    @app.get("/api/guard/settings")
    def get_guard_settings():
        d, err = _run_call(_db, lambda: _db.guard_settings())
        return err or {"settings": d, "read_only": _ro_config()}

    @app.put("/api/guard/settings/{scope}")
    async def put_guard_setting(scope: str, request: Request):
        from starlette.concurrency import run_in_threadpool
        from context_compiler.guard import LIMITS
        from context_compiler.guard_store import validate_setting
        if scope not in LIMITS:
            return _bad(404, "unknown guard setting")
        if _ro_config():  # before the body: a read-only dashboard refuses every write the same way
            return _bad(403, "dashboard is read-only")
        body, err = await _json_body(request)
        if err:
            return err
        parsed = validate_setting(scope, body)
        if isinstance(parsed, str):
            return _bad(400, parsed)
        by = _user(request)
        _, err = await run_in_threadpool(_rules_call, lambda: _db.set_guard_setting(scope, parsed, by=by))
        return err or {"ok": True, "scope": scope}

    @app.delete("/api/guard/settings/{scope}")
    def delete_guard_setting(scope: str):
        from context_compiler.guard import LIMITS
        if scope not in LIMITS:
            return _bad(404, "unknown guard setting")
        if _ro_config():
            return _bad(403, "dashboard is read-only")
        _, err = _rules_call(lambda: _db.reset_guard_setting(scope))
        return err or {"ok": True, "scope": scope}

    @app.get("/api/guard/stops")
    def get_guard_stops(run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800),
                        session: str = Query(default="", max_length=64)):
        bad, sc = _scope_request(run, runs, session)
        if bad:
            return bad
        d, err = _run_call(_db, lambda: _db.guard_stops())
        if err or sc is None:
            return err or {"stops": d}
        bad, ids = _scoped_ids(sc)  # a stopped run is listed only when it is one of the scope's runs
        if bad:
            return bad
        keep = set(ids)
        return {"stops": [x for x in d if x["run_id"] in keep]}

    @app.post("/api/guard/stops")
    async def post_guard_stop(request: Request):
        from starlette.concurrency import run_in_threadpool
        if _ro():  # before the body: a read-only dashboard refuses every write the same way
            return _bad(403, "dashboard is read-only")
        body, err = await _json_body(request)
        if err:
            return err
        if not isinstance(body, dict) or set(body) - {"run_id", "note"}:
            return _bad(400, "body must be {run_id, note}")
        rid, note = body.get("run_id"), body.get("note", "")
        if not _is_uuid(rid):
            return _bad(400, "invalid run id")
        if not isinstance(note, str) or len(note) > 200:
            return _bad(400, "note must be text of at most 200 characters")
        _, err = await run_in_threadpool(_run_call, _db, lambda: _db.set_guard_stop(rid.lower(), True, note))
        return err or {"ok": True, "run_id": rid.lower()}

    @app.delete("/api/guard/stops/{run_id}")
    def delete_guard_stop(run_id: str):
        if _ro():
            return _bad(403, "dashboard is read-only")
        if not _is_uuid(run_id):
            return _bad(400, "invalid run id")
        _, err = _run_call(_db, lambda: _db.set_guard_stop(run_id.lower(), False))
        return err or {"ok": True, "run_id": run_id.lower()}

    @app.get("/api/guard/events")
    def get_guard_events(run: str = Query(default="", max_length=64), limit: int = Query(default=100, ge=1, le=500)):
        if run and not _is_uuid(run):
            return _bad(400, "invalid run id")
        f = _workspace_runs_filter()
        extra = {} if f is None else {"runs_filter": f}
        d, err = _run_call(_db, lambda: _db.guard_events(run.lower() or None, limit, **extra))
        return err or {"events": d}

    @app.get("/api/guard/summary")
    def get_guard_summary(days: int = Query(default=7, ge=1, le=30)):
        from datetime import datetime, timedelta, timezone
        since = datetime.now(timezone.utc) - timedelta(days=days)
        f = _workspace_runs_filter()
        extra = {} if f is None else {"runs_filter": f}
        d, err = _run_call(_db, lambda: _cached(f"guard_summary:{days}{_filter_key(f)}", 15,
                                                lambda: _db.guard_summary(since, **extra)))
        return err or {"since": since.isoformat(), **d}

    @app.get("/api/guard/restart")
    async def get_guard_restart():
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(lambda: _proxy_status())

    @app.get("/api/platform/status")
    async def get_platform_status():
        """The platform's own state, three separate answers (proxy reachable, policy loaded, recording backlog), reduced
        from the proxy's /__cc_status to booleans, ages and codes (dashboard/platform_status.py). Reused 15 s; the proxy
        read is timeboxed (1 s) and a proxy that does not answer is `unavailable`, never guessed healthy."""
        from starlette.concurrency import run_in_threadpool
        from context_compiler.dashboard import platform_status as ps
        import time as _time

        def compute():
            return ps.reduce(_proxy_platform_raw(), _time.time())
        if getattr(app.state, "execution_mode", None) == "embedded":
            return {**ps.unavailable(_time.time()), "execution_mode": "embedded"}
        return await run_in_threadpool(lambda: _cached("platform-status", ps.CACHE_TTL_S, compute))

    @app.get("/api/runs/{run_id}/guard")
    def get_run_guard(run_id: str):
        out = _one_run(run_id, lambda rid: _db.run_guard(rid))
        return {**out, "read_only": _ro_write()} if isinstance(out, dict) else out

    # ── Guard rules (docs/superpowers/specs/2026-10-13-guard-rule-engine-design.md, section 5) ──
    from context_compiler import rule_replay as _rule_replay
    _previews = _rule_replay.PreviewService(lambda since, n, deadline: _db.replay_data(since, n, deadline))
    app.state.rule_previews = _previews

    def _rules_call(fn):
        """(result, None) or (None, error response): a refused write is its status with {error, errors}; a write on a
        read-only dashboard 403; anything else as _run_call (503, fixed message)."""
        from context_compiler.guard_store import RuleWriteError
        if not _db:
            return None, _bad(503, "No database")
        try:
            return fn(), None
        except RuleWriteError as e:
            from fastapi.responses import JSONResponse
            body = {"error": e.message, **({"errors": e.errors} if e.errors else {})}
            return None, JSONResponse(status_code=e.status, content=body)
        except PermissionError:
            return None, _bad(403, "dashboard is read-only")
        except Exception as e:
            logger.warning("rules query failed: %s", type(e).__name__)
            return None, _bad(503, "run query failed")

    def _user(request: Request) -> str:
        u = getattr(request.state, "user", None)
        return str((u or {}).get("sub") or "dashboard")[:200] if isinstance(u, dict) else "dashboard"

    def _invalid(errors: list):
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=400, content={"error": "invalid rule", "errors": errors})

    def _draft(body):
        """(rule, None) or (None, 400): a JSON object without the dashboard's own fields, valid for the engine."""
        from context_compiler.guard_store import rule_errors, strip_rule
        rule = strip_rule(body)
        if not isinstance(rule, dict):
            return None, _bad(400, "a rule must be a JSON object")
        errs = rule_errors(rule)
        return (None, _invalid(errs)) if errs else (rule, None)

    @app.get("/api/rules")
    def get_rules():
        d, err = _rules_call(lambda: _db.rules_list())
        return err or {"rules": d, "read_only": _ro_config()}

    @app.post("/api/rules")
    async def post_rule(request: Request):
        from starlette.concurrency import run_in_threadpool
        if _ro_config():
            return _bad(403, "dashboard is read-only")
        body, err = await _json_body(request, RULES_MAX_BODY)
        if err:
            return err
        by = _user(request)
        d, err = await run_in_threadpool(_rules_call, lambda: _db.save_rule(body, by))
        return err or {"ok": True, **d}

    @app.post("/api/rules/validate")
    async def post_rules_validate(request: Request):
        """A rule or a list of rules: the engine's verdict ({ok, errors, count}); always 200 for a JSON body."""
        from context_compiler import _core
        from context_compiler.guard_store import strip_rule
        body, err = await _json_body(request, RULES_MAX_BODY)
        if err:
            return err
        rules = [strip_rule(r) for r in body] if isinstance(body, list) else [strip_rule(body)]
        res = _core.rules_validate(json.dumps(rules))
        return {"ok": bool(res["ok"]), "errors": list(res["errors"]), "count": int(res["count"])}

    @app.post("/api/rules/describe")
    async def post_rules_describe(request: Request):
        from context_compiler import _core
        body, err = await _json_body(request, RULES_MAX_BODY)
        if err:
            return err
        rule, err = _draft(body)
        return err or {"description": _core.rules_describe(json.dumps(rule))}

    @app.post("/api/rules/repeat-view")
    async def post_rules_repeat_view(request: Request):
        """{"rule": {...}, "value": n} -> the engine's repeat view (repeat, applies, metric, limit, level, next_at)."""
        from context_compiler import _core
        body, err = await _json_body(request, RULES_MAX_BODY)
        if err:
            return err
        if not isinstance(body, dict):
            return _bad(400, "expected {\"rule\": {...}, \"value\": number}")
        try:
            value = float(body.get("value") or 0.0)
        except (TypeError, ValueError):
            return _bad(400, "value must be a number")
        rule, err = _draft(body.get("rule"))
        return err or json.loads(_core.rules_repeat_view(json.dumps(rule), value))

    @app.get("/api/rules/catalogue")
    def get_rules_catalogue():
        from context_compiler import _core
        return json.loads(_core.rules_catalogue())

    @app.get("/api/rules/templates")
    def get_rules_templates():
        from context_compiler import _core
        return json.loads(_core.rules_templates())

    @app.post("/api/rules/preview")
    async def post_rules_preview(request: Request):
        """What a draft rule would have done over the last 7 days of recorded traffic (rule_replay)."""
        from starlette.concurrency import run_in_threadpool
        body, err = await _json_body(request, RULES_MAX_BODY)
        if err:
            return err
        rule, err = _draft(body)
        if err:
            return err
        if not _db:
            return _bad(503, "No database")
        try:
            return await run_in_threadpool(_previews.run, rule)
        except _rule_replay.PreviewBusy:
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=503, headers={"Retry-After": str(_rule_replay.RETRY_AFTER_S)},
                                content={"error": "previews are busy; try again shortly",
                                         "retry_after_s": _rule_replay.RETRY_AFTER_S})
        except _rule_replay.PreviewTimeout:
            return _bad(503, "recorded data did not load within the preview's time budget; try again")
        except Exception as e:
            logger.warning("rule preview failed: %s", type(e).__name__)
            return _bad(503, "rule preview failed")

    def _channel_scope_options(request: Request):
        """What the viewer may scope a channel to (Rust: scope_options), or None when it cannot be read."""
        from context_compiler import scope_ladders
        try:
            return scope_ladders.options_for(getattr(request.state, "cc_scope_guard", None), getattr(request.state, "user", None), lambda: _db)
        except Exception as e:
            logger.warning("channel scope options failed: %s", type(e).__name__)
            return None

    @app.get("/api/rules/channels")
    def get_rule_channels(request: Request):
        d, err = _rules_call(lambda: _db.channels_list())
        if err:
            return err
        options = _channel_scope_options(request)
        delegated = getattr(request.state, "cc_delegated", None)
        if delegated is not None:  # a department or workspace admin: only the channels of their own scopes
            mine = {("department", x["id"]) for x in (options or {}).get("departments") or []} | {
                ("workspace", x["id"]) for x in (options or {}).get("workspaces") or []}
            d = [c for c in d if (c.get("scope_kind"), c.get("scope_id")) in mine]
        # per channel: may this viewer change it (Rust scope_allowed; a channel from cc.config.json only by editing the file)
        try:
            from context_compiler import scope_ladders
            can = scope_ladders.allowed_many(getattr(request.state, "cc_scope_guard", None), getattr(request.state, "user", None),
                                             lambda: _db, [(c.get("scope_kind"), c.get("scope_id")) for c in d])
        except Exception as e:
            logger.warning("channel edit rights failed: %s", type(e).__name__)
            can = [False] * len(d)
        d = [{**c, "can_edit": bool(ok) and not _ro_config(),
              "can_test": bool(ok) and not _ro_config()} for c, ok in zip(d, can)]
        return {"channels": d, "read_only": _ro_config(), "scope_options": options,
                "can_create": bool((options or {}).get("kinds")) and not _ro_config()}

    @app.get("/api/account/scope-options")
    def get_scope_options(request: Request):
        """The organization, departments and workspaces the viewer may administer (Rust: scope_ladders.scope_options): the
        options of every scope dropdown (alert channels, extensions, connectors)."""
        out = _channel_scope_options(request)
        return out if out is not None else _bad(503, "scope options unavailable")

    @app.post("/api/rules/channels")
    async def post_rule_channel(request: Request):
        """{id, kind, config}: create or update. A webhook update without a URL (or with the masked one) keeps the
        stored URL; headers sent with null values keep theirs. The response is masked."""
        from starlette.concurrency import run_in_threadpool
        if _ro_config():
            return _bad(403, "dashboard is read-only")
        body, err = await _json_body(request, RULES_MAX_BODY)
        if err:
            return err
        if not isinstance(body, dict) or set(body) - {"id", "kind", "config", "scope_kind", "scope_id", "fallback_only", "route"}:
            return _bad(400, "body must be {id, kind, config, scope_kind, scope_id, fallback_only, route}")
        scope = None
        if any(k in body for k in ("scope_kind", "scope_id", "fallback_only", "route")):
            scope = {k: body[k] for k in ("scope_kind", "scope_id", "fallback_only", "route") if k in body}
            from context_compiler import scope_ladders
            kind = scope.get("scope_kind") or "org"
            sid = "" if kind == "org" else str(scope.get("scope_id") or "")

            def may():
                return scope_ladders.allowed(getattr(request.state, "cc_scope_guard", None), getattr(request.state, "user", None),
                                             lambda: _db, kind, sid)
            if not await run_in_threadpool(may):
                return _bad(403, "you cannot administer that scope")
        if getattr(request.state, "cc_delegated", None) is not None and str(body.get("id") or "").strip() in _rules_config()["channels"]:
            return _bad(403, "that id belongs to a channel defined in cc.config.json")  # a scoped copy would shadow it
        d, err = await run_in_threadpool(
            _rules_call, lambda: _db.save_channel(body.get("id"), body.get("kind"), body.get("config"), scope))
        return err or {"ok": True, "channel": d}

    @app.delete("/api/rules/channels/{cid}")
    def delete_rule_channel(cid: str):
        if _ro_config():
            return _bad(403, "dashboard is read-only")
        _, err = _rules_call(lambda: _db.delete_channel(cid))
        return err or {"ok": True, "id": cid}

    @app.post("/api/rules/channels/{cid}/test")
    async def post_rule_channel_test(cid: str):
        """Send the fixed test message on a channel (no retries). Never shows the URL; a failure is its type or
        HTTP status."""
        from starlette.concurrency import run_in_threadpool
        from context_compiler import rule_actions
        if _ro_config():
            return _bad(403, "dashboard is read-only")
        ch, err = await run_in_threadpool(_rules_call, lambda: _db.channel(cid))  # DB and config reads block
        if err:
            return err
        if ch is None:
            return _bad(404, "channel not found")
        try:
            outcome = await run_in_threadpool(rule_actions.send_test, ch)
        except ValueError as e:
            return _bad(400, str(e))
        return {"ok": outcome == "done", "id": cid, "outcome": outcome}

    @app.get("/api/rules/firings")
    def get_rule_firings(rule: str = Query(default="", max_length=128), run: str = Query(default="", max_length=64),
                         limit: int = Query(default=100, ge=1, le=500),
                         runs: str = Query(default="", max_length=800), session: str = Query(default="", max_length=64)):
        """Rule firings, newest first. ?run= alone is the plain run filter (as before); ?runs= / ?session= (and ?run= in
        shared mode) is the shared scope: the firings of the resolved runs and their subagent runs, 404 when none is visible."""
        if run and not _is_uuid(run):
            return _bad(400, "invalid run id")
        if runs or session or (run and _workspace_runs_filter() is not None):
            bad, sc = _scope_request(run, runs, session)
            if bad:
                return bad
            bad, ids = _scoped_ids(sc)
            if bad:
                return bad
            d, err = _rules_call(lambda: _db.rule_firings(rule or None, None, limit, run_ids=ids))
            return err or {"firings": d}
        d, err = _rules_call(lambda: _db.rule_firings(rule or None, run.lower() or None, limit))
        return err or {"firings": d}

    @app.get("/api/rules/activity")
    def get_rule_activity(range: str = Query(default="7d", pattern="^(24h|7d|30d)$"),
                          ids: str = Query(default="", max_length=3200)):
        """Per-rule firing counts over time for the Guard rules table (a sparkline per rule and the expanded chart): fired,
        would fire (shadow) and blocked, per hour for 24h and per UTC day for 7d / 30d. At most 24 rules (comma-separated
        `ids`) and 30 buckets per call; the bucketing is done in the Rust core. Counts only, workspace-scoped like the rule
        analytics, cached 15 s."""
        want = [i for i in (x.strip() for x in ids.split(",")) if i][:24]
        f = _workspace_runs_filter()
        extra = {} if f is None else {"runs_filter": f}
        d, err = _rules_call(lambda: _cached(f"rule_activity:{range}:{','.join(want)}{_filter_key(f)}", 15,
                                             lambda: _db.rule_activity(want, range, **extra)))
        return err or d

    @app.get("/api/rules/analytics")
    def get_rule_analytics(range: str = Query(default="7d", pattern="^(24h|7d|30d)$"),
                           rule: str = Query(default="", max_length=128),
                           run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800),
                           session: str = Query(default="", max_length=64)):
        """Analytics of rule firings over a window against the one before it (workspace-scoped like the Guard
        events); content-free, every row names the runs behind it. ?run= ?runs= ?session= narrow it to those runs
        (and their subagent runs); the window still applies."""
        bad, sc = _scope_request(run, runs, session)
        if bad:
            return bad
        if sc is not None:
            bad, ids = _scoped_ids(sc)
            if bad:
                return bad
            f = {"run_ids": ids}
            d, err = _rules_call(lambda: _cached(f"rule_analytics:{range}:{rule}{_filter_key(f)}", 15,
                                                 lambda: _db.rule_firing_analytics(range, rule or None, runs_filter=f)))
            return err or d
        f = _workspace_runs_filter()
        extra = {} if f is None else {"runs_filter": f}
        d, err = _rules_call(lambda: _cached(f"rule_analytics:{range}:{rule}{_filter_key(f)}", 15,
                                             lambda: _db.rule_firing_analytics(range, rule or None, **extra)))
        return err or d

    @app.get("/api/guard/series")
    def get_guard_series(range: str = Query(default="7d", pattern="^(24h|7d|30d)$"),
                         kind: str = Query(default="firings", pattern="^(firings|tools|secrets|loops)$"),
                         clients: str = Query(default="", max_length=600)):
        """The time series behind the Safety graphs: `kind` firings (guard actions warn / block / stop, top rules, by client),
        tools (tool decisions by outcome and by tool), secrets (secret and personal-data findings by kind) or loops (loop and
        runaway stops by category), over 24h (hourly) / 7d (6-hourly) / 30d (daily) against the window before, counts only.
        Workspace-scoped like the Guard events (shared mode keeps the run set's rows); `clients` narrows by client. Cached 15 s
        per scope, workspace, clients, kind and range; a read that takes longer than the dashboard allows answers
        `available: false` with its reason."""
        bad, cl = parse_client_param(clients)
        if bad:
            return bad
        return _series_endpoint(f"guard-series:{kind}:{range}", lambda f: _db.query_guard_series(kind, range, f), clients=cl)

    @app.get("/api/cache-misses")
    def get_cache_misses(range: str = Query(default="7d", pattern="^(24h|7d|30d)$"),
                         block_at: float = Query(default=1.0, ge=0, le=100000)):
        """Prompt-cache misses of a window (cc_cache_misses, content-free): by cause, extra cost, how many would have
        been blocked at `block_at` USD, and the top conversations. Workspace-scoped like the Guard events."""
        f = _workspace_runs_filter()
        extra = {} if f is None else {"runs_filter": f}
        d, err = _rules_call(lambda: _cached(f"cache_misses:{range}:{block_at}{_filter_key(f)}", 15,
                                             lambda: _db.cache_miss_summary(range, block_at, **extra)))
        return err or d

    @app.get("/api/quality-monitor")
    def get_quality_monitor(hours: int = Query(default=168, ge=1, le=720)):
        """The quality monitor of the lossy features (plan 2026-11-05-quality-monitoring): state (off / shadow / on /
        tripped), canary percent, MAIN vs CANARY rates with intervals and sample sizes (Rust statistics), the last
        evaluation, the trip reason and the last nightly harness results. Counts and rates only, never content."""
        from context_compiler import quality_monitor as qm
        f = _workspace_runs_filter()
        ws = None if f is None else f.get("workspace")
        if f is not None and not ws and f.get("workspaces") is None:  # a scoped session with no resolved workspace sees nothing, never everything
            # (a view level's set, f["workspaces"], reads the signals of the runs inside it through the hierarchy predicate)
            return {"features": [], "scoped_empty": True}
        mode = str(os.environ.get("CC_STALE_TRUNCATE", "off")).strip().lower()
        mode = mode if mode in ("shadow", "on") else "off"

        def read():
            with _db._pool.connection() as conn, _db.quality_switch_connection() as sconn:
                v = qm.view(conn, qm.FEATURE, mode, ws, float(hours), switch_conn=sconn, hierarchy=f)
            if v["state"] != "tripped" and v["last_evaluation"] and v["configured_mode"] == "off":
                v["state"] = "off"
            return v
        d, err = _run_call(_db, read)
        return err or {"features": [d], "scoped_empty": False}

    @app.post("/api/quality-monitor/{feature}/reenable")
    async def post_quality_reenable(feature: str, request: Request):
        """Admin action: clear a tripped lossy feature after reviewing the numbers. Audit-logged before the change."""
        from context_compiler import quality_monitor as qm
        if _ro_config():
            return _bad(403, "dashboard is read-only")
        if feature != qm.FEATURE:
            return _bad(404, "unknown feature")
        if not _db:
            return _bad(503, "No database")
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")
        try:
            await _audit_write_strict(actor, "quality_reenable", feature, request, "admin re-enable of a tripped feature")
        except Exception:
            return _bad(503, "audit unavailable; the feature was not re-enabled")

        def write():
            with _db.quality_switch_connection() as conn:
                r = qm.reenable(conn, feature, actor)
                conn.commit()
                return r
        done, err = _run_call(_db, write)
        if err:
            return err
        return {"ok": True, "feature": feature, "reenabled": bool(done)}

    @app.delete("/api/rules/{rule_id}")
    def delete_rule(rule_id: str):
        if _ro_config():
            return _bad(403, "dashboard is read-only")
        _, err = _rules_call(lambda: _db.delete_rule(rule_id))
        return err or {"ok": True, "id": rule_id}

    @app.post("/api/rules/{rule_id}/reset")
    def post_rule_reset(rule_id: str):
        if _ro_config():
            return _bad(403, "dashboard is read-only")
        _, err = _rules_call(lambda: _db.reset_rule(rule_id))
        return err or {"ok": True, "id": rule_id}

    @app.get("/api/runs/{run_id}/handoffs")
    def get_run_handoffs(run_id: str):
        if not _is_uuid(run_id):
            return _bad(400, "invalid run id")
        info, err = _run_call(_db, lambda: _db.query_run_handoff_info(run_id.lower()))
        if err:
            return err
        if info is None:
            return _bad(404, "run not found")
        d, err = _run_call(_db, lambda: _run_handoffs_payload(info, _db))
        parent = info["run"].get("parent_run_id")
        if err or not parent or not _is_uuid(str(parent)):
            return err or d
        # A subagent (or in-session) run: show its session's report, from the parent run, when there is one.
        pinfo, perr = _run_call(_db, lambda: _db.query_run_handoff_info(str(parent).lower()))
        if perr or pinfo is None:
            return d
        pd, perr = _run_call(_db, lambda: _run_handoffs_payload(pinfo, _db))
        if perr or not pd.get("transcript"):
            return d
        return {**pd, "run_id": info["run"]["run_id"], "session_run_id": pd["run_id"]}

    @app.get("/api/overview")
    def get_overview(since: str = Query(default="", max_length=64)):
        from datetime import datetime, timezone
        try:
            start = _clamp_since(_parse_since(since))
        except ValueError:
            return _bad(400, "since must be an ISO-8601 timestamp")
        # Keyed by the window's length (5-minute buckets), not by its start: the UI re-sends a
        # fresh `since` on every refresh, and the cache drops expired entries on each store.
        window = max(0, round((datetime.now(timezone.utc) - start).total_seconds() / 300))
        f = _workspace_runs_filter()  # shared mode: the workspace's run set; None in local mode (unchanged)
        extra = {} if f is None else {"runs_filter": f}
        d, err = _run_call(_db, lambda: _rc("/api/overview", {"window": window}, 15,
                                            lambda: _db.query_overview(start, **extra), f=f))
        if err or not isinstance(d, dict):
            return err or d
        cov, cerr = _run_call(_db, lambda: _rc("/api/overview", {"window": window, "part": "origin-coverage"}, 15,
                                               lambda: _db.query_origin_coverage(start, f), f=f))
        trust = None
        try:  # additive: how far the page's cost, token and savings figures can be trusted (the paths in the window decide)
            split = _db.query_path_split(start, f)
            paths = [r["path"] for r in (split.get("paths") or []) if r.get("requests") or r.get("runs")]
            trust = _trust_labels().for_paths(paths, bool((d.get("spend") or {}).get("approximate")))
        except Exception as e:  # noqa: BLE001 - the page works without it
            logger.warning("overview trust failed: %s", type(e).__name__)
        return {**d, "origin_coverage": None if cerr else cov, "trust": trust}  # a failed coverage read leaves the rest of the page

    @app.get("/api/path-split")
    def get_path_split(since: str = Query(default="", max_length=64)):
        """The Overview's split of requests, cost and savings by the path a run came in by (proxy, embedded, gateway,
        hybrid) with the runs written before the label existed as `unrecorded`. Figures only."""
        try:
            start = _clamp_since(_parse_since(since))
        except ValueError:
            return _bad(400, "since must be an ISO-8601 timestamp")
        f = _workspace_runs_filter()
        d, err = _run_call(_db, lambda: _cached(f"path-split:{start.isoformat()[:16]}{_filter_key(f)}", 15,
                                                lambda: _db.query_path_split(start, f)))
        if err or not isinstance(d, dict):
            return err or d
        tl = _trust_labels()
        return {**d, "paths": [{**r, "trust": tl.for_run({"path": r.get("path"), "cost_approximate": r.get("approximate")})}
                               for r in d.get("paths") or []]}

    # ── Trend series and page summaries (Evaluation, Compression, Reliability, Overview trends) ──
    def _scope_request(run: str, runs: str, session: str):
        """(error response | None, request | None) from the ?run= ?runs= ?session= params of a scoped read. A request is
        {"runs": [ids], "session": id}; None = no scope (the unscoped read, unchanged)."""
        ids = [x.strip().lower() for x in (run + "," + runs).split(",") if x.strip()]
        if any(not _is_uuid(x) for x in ids):
            return _bad(400, "run and runs must be run ids"), None
        if session and not _SESSION_RE.fullmatch(session):
            return _bad(400, "session must be a session id"), None
        if session and ids:
            return _bad(400, "give run or session, not both"), None
        if not ids and not session:
            return None, None
        return None, {"runs": list(dict.fromkeys(ids))[:SCOPE_RUN_CAP], "session": session}

    def _series_endpoint(name: str, call, scope: Optional[dict] = None, route: str = "", query: Optional[dict] = None,
                         clients: Optional[list] = None, floor: Optional[int] = None):
        """Shared shape of the series reads: range check (400), the caller's run set (shared mode), a 15 s cache.
        `scope` (from _scope_request) narrows the read to those runs' lifetime: the ids are resolved once, inside the
        caller's run set, and travel as f["run_ids"] (404 when none is visible: the same answer as an unknown run)."""
        f = _workspace_runs_filter()
        if scope is not None:
            rows, err = _run_call(_db, lambda: _db.resolve_scope(scope, f))
            if err:
                return err
            if not rows:
                return _bad(404, "run or session not found")
            f = {**(f or {}), "run_ids": [str(r[0]) for r in rows]}
        if clients is not None:  # the client filter travels in f, so it is part of the cache key
            f = {**(f or {}), "clients": clients}
        if floor:  # aggregate_only: the minimum group size travels in f too (cache key, Database method)
            f = {**(f or {}), "group_floor": int(floor)}
        if route:  # the heavy reads: ReadCache (key built by the core; scoped reads carry their run ids in `f`)
            d, err = _run_call(_db, lambda: _rc(route, query or {}, 15, lambda: call(f), f=f))
        else:
            d, err = _run_call(_db, lambda: _cached(f"{name}{_filter_key(f)}", 15, lambda: call(f)))
        return err or d

    def _scoped_ids(sc: dict):
        """(error response | None, [run ids]) of a scope request (from _scope_request), resolved once through
        resolve_scope inside the caller's run set; 404 when nothing is visible (the same answer as an unknown run)."""
        rows, err = _run_call(_db, lambda: _db.resolve_scope(sc, _workspace_runs_filter()))
        if err:
            return err, None
        if not rows:
            return _bad(404, "run or session not found"), None
        return None, [str(r[0]) for r in rows]

    @app.get("/api/series")
    def get_series(metric: str = Query(..., max_length=32), range: str = Query(default="24h", max_length=8),
                   run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800), session: str = Query(default="", max_length=64)):
        from context_compiler.dashboard import series as ser
        if metric not in ser.METRICS:
            return _bad(400, "metric must be one of " + ", ".join(ser.METRICS))
        if range not in ser.RANGES:
            return _bad(400, "range must be one of " + ", ".join(ser.RANGES))
        bad, sc = _scope_request(run, runs, session)
        if bad:
            return bad
        return _series_endpoint(f"series:{metric}:{range}", lambda f: _db.query_series(metric, range, f), sc,
                                route="/api/series", query={"metric": metric, "range": range})

    @app.get("/api/evaluation")
    def get_evaluation(range: str = Query(default="24h", max_length=8),
        run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800), session: str = Query(default="", max_length=64)):
        from context_compiler.dashboard import series as ser
        if range not in ser.RANGES:
            return _bad(400, "range must be one of " + ", ".join(ser.RANGES))
        bad, sc = _scope_request(run, runs, session)
        if bad:
            return bad
        return _series_endpoint(f"evaluation:{range}", lambda f: _db.query_evaluation(range, f), sc)

    @app.get("/api/reliability")
    def get_reliability(range: str = Query(default="24h", max_length=8),
        run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800), session: str = Query(default="", max_length=64)):
        from context_compiler.dashboard import series as ser
        if range not in ser.RANGES:
            return _bad(400, "range must be one of " + ", ".join(ser.RANGES))
        bad, sc = _scope_request(run, runs, session)
        if bad:
            return bad
        return _series_endpoint(f"reliability:{range}", lambda f: _db.query_reliability(range, f), sc,
                                route="/api/reliability", query={"range": range})

    @app.get("/api/proxy-ops")
    def get_proxy_ops(range: str = Query(default="24h", max_length=8), clients: str = Query(default="", max_length=600)):
        """The proxy's outcomes, one per question (provider, stream, policy, delivery, usage confidence, recording,
        replicas); see dashboard/proxy_ops.py. ?clients=a,b narrows the per-call sections to those clients. In shared
        mode the per-call sections are the caller's workspace run set; the recording and replica sections are process
        facts and are null outside the org-wide view."""
        from context_compiler.dashboard import proxy_ops as proxy_ops_mod
        from context_compiler.dashboard import series as ser
        if range not in ser.RANGES:
            return _bad(400, "range must be one of " + ", ".join(ser.RANGES))
        bad, cl = parse_client_param(clients)
        if bad:
            return bad
        f = _workspace_runs_filter()
        process_ok = f is None or f.get("org_wide") is True
        d, err = _run_call(_db, lambda: _cached(f"proxy-ops:{range}{_filter_key({**(f or {}), **({} if cl is None else {'clients': cl})})}",
                                                15, lambda: _db.query_proxy_ops(range, f, cl)))
        if err:
            return err
        d = dict(d)
        if process_ok:  # not cached with the rest: they are live process facts
            rec = _proxy_recording_raw()
            d["recording"] = proxy_ops_mod.recording_summary(rec)
            d["replicas"] = _run_call(_db, lambda: _db.query_proxy_replicas())[0]
        return d

    @app.get("/api/compression-breakdown")
    def get_compression_breakdown(range: str = Query(default="24h", max_length=8),
        run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800), session: str = Query(default="", max_length=64)):
        from context_compiler.dashboard import series as ser
        if range not in ser.RANGES:
            return _bad(400, "range must be one of " + ", ".join(ser.RANGES))
        bad, sc = _scope_request(run, runs, session)
        if bad:
            return bad
        return _series_endpoint(f"compression-breakdown:{range}", lambda f: _db.query_compression_breakdown(range, f), sc,
                                route="/api/compression-breakdown", query={"range": range})

    @app.get("/api/compression/scope")
    def get_compression_reach(range: str = Query(default="24h", max_length=8)):
        """What compression could touch: a window's request bytes and estimated tokens by part, before and after the
        compiler, compiler scope vs the parts it never sees (tool schemas, images, tool calls, structure), and each
        step's applied / skipped / saved. Numbers only. The caller's run set in shared mode (as the sibling reads)."""
        from context_compiler.dashboard import series as ser
        if range not in ser.RANGES:
            return _bad(400, "range must be one of " + ", ".join(ser.RANGES))
        return _series_endpoint(f"compression-reach:{range}", lambda f: _db.query_compression_reach(range, f),
                                route="/api/compression/scope", query={"range": range})

    @app.get("/api/compression/shadow")
    def get_compression_shadow(range: str = Query(default="24h", max_length=8)):
        """What compression would save: the shadow recorder's content-free counts per content sub-kind and technique
        (what each WOULD have saved on live traffic, cache warm/cold, the query-term recall proxy) with the matrix
        evidence of each cell. Numbers only. The caller's workspace in shared mode."""
        from context_compiler.dashboard import series as ser
        if range not in ser.RANGES:
            return _bad(400, "range must be one of " + ", ".join(ser.RANGES))
        return _series_endpoint(f"compression-shadow:{range}", lambda f: _db.query_compression_shadow(range, f))

    @app.get("/api/compression-scope")
    def get_compression_scope(run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800),
                              session: str = Query(default="", max_length=64)):
        """Compression of one run, a few runs or one session (lifetime), summed from the per-run rows. 404 when no such
        run/session is visible to the caller (the same answer as an unknown one)."""
        bad, sc = _scope_request(run, runs, session)
        if bad:
            return bad
        if sc is None:
            return _bad(400, "give run, runs or session")
        f = _workspace_runs_filter()
        d, err = _run_call(_db, lambda: _cached(f"compression-scope:{sc['session']}:{','.join(sc['runs'])}{_filter_key(f)}", 15,
                                                lambda: _db.query_compression_scope(sc, f)))
        if err:
            return err
        return d if d is not None else _bad(404, "run or session not found")

    def _scope_read(name: str, method: str, run: str, runs: str, session: str):
        """Shared shape of the page-scope reads: validate (400), the caller's run set, a 15 s cache, 404 when nothing of
        the scope is visible (the same answer as an unknown run)."""
        bad, sc = _scope_request(run, runs, session)
        if bad:
            return bad
        if sc is None:
            return _bad(400, "give run, runs or session")
        f = _workspace_runs_filter()
        d, err = _run_call(_db, lambda: _cached(f"{name}:{sc['session']}:{','.join(sc['runs'])}{_filter_key(f)}", 15,
                                                lambda: getattr(_db, method)(sc, f)))
        if err:
            return err
        if d is not None and isinstance(d, dict) and f is not None and f.get("workspaces") is not None:
            from context_compiler import view_level as _vl
            return {**d, **_vl.label(f)}  # a department's or the org's set says so (the one-workspace answer is unchanged)
        return d if d is not None else _bad(404, "run or session not found")

    @app.get("/api/scope/summary")
    def get_scope_summary(run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800),
                          session: str = Query(default="", max_length=64)):
        """Overview / FinSecOps figures of one run, a few runs or one session (lifetime), each summed from rows with a
        run id; the runs behind them are listed (50 at most, with the total). 404 as /api/compression-scope."""
        return _scope_read("scope-summary", "query_scope_summary", run, runs, session)

    @app.get("/api/budget-scope")
    def get_budget_scope(run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800),
                         session: str = Query(default="", max_length=64)):
        """Budget page token slots of a scope's packets (lifetime), per run. 404 as /api/compression-scope."""
        return _scope_read("budget-scope", "query_budget_scope", run, runs, session)

    @app.get("/api/compliance-scope")
    def get_compliance_scope(run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800),
                             session: str = Query(default="", max_length=64)):
        """Stored-content protection and restore counts of a scope, per run. 404 as /api/compression-scope."""
        return _scope_read("compliance-scope", "query_compliance_scope", run, runs, session)

    @app.get("/api/scope/sessions")
    def get_scope_sessions(q: str = Query(default="", max_length=64), limit: int = Query(default=50, ge=1, le=50)):
        """The session picker: recent sessions (newest first) with run count, start, client and tokens saved."""
        f = _workspace_runs_filter()
        d, err = _run_call(_db, lambda: _db.query_scope_sessions(q, limit, f))
        return err or d

    @app.get("/api/scope/runs-behind")
    def get_scope_runs_behind(metric: str = Query(..., max_length=24), run: str = Query(default="", max_length=40),
                              runs: str = Query(default="", max_length=800), session: str = Query(default="", max_length=64)):
        """The runs behind a scoped figure: for one run, a few runs or a session, each root run (with its subagent runs)
        and the facts of `metric` recorded for it (counts and averages only, no content). 404 when nothing is visible."""
        if metric not in RUNS_BEHIND:
            return _bad(400, "metric must be one of " + ", ".join(RUNS_BEHIND))
        bad, sc = _scope_request(run, runs, session)
        if bad:
            return bad
        if sc is None:
            return _bad(400, "give run, runs or session")
        f = _workspace_runs_filter()
        d, err = _run_call(_db, lambda: _cached(f"runs-behind:{metric}:{sc['session']}:{','.join(sc['runs'])}{_filter_key(f)}", 15,
                                                lambda: _db.query_scope_runs_behind(sc, metric, f)))
        if err:
            return err
        return d if d is not None else _bad(404, "run or session not found")

    @app.get("/api/scope/lineage")
    def get_scope_lineage(run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800),
                          session: str = Query(default="", max_length=64)):
        """Where the context came from, for one run, a few runs or a session (every run of it, subagents included):
        per source tokens in and out, PII and secret counts, blocked and redacted flags. 404 when nothing is visible."""
        bad, sc = _scope_request(run, runs, session)
        if bad:
            return bad
        if sc is None:
            return _bad(400, "give run, runs or session")
        f = _workspace_runs_filter()
        d, err = _run_call(_db, lambda: _cached(f"lineage-scope:{sc['session']}:{','.join(sc['runs'])}{_filter_key(f)}", 15,
                                                lambda: _db.query_scope_lineage(sc, f)))
        if err:
            return err
        return d if d is not None else _bad(404, "run or session not found")

    def _pipeline_scope_args(rng: str, run: str, runs: str, session: str):
        """(error response | None, scope request, kind, run ids) of a scoped pipeline read: the range is checked, the
        scope resolved once inside the caller's run set (404 when nothing is visible, like an unknown run)."""
        from context_compiler.dashboard import pipeline_scope as ps
        if rng not in ps.RANGES:
            return _bad(400, "range must be one of " + ", ".join(ps.RANGES)), None, "", []
        bad, sc = _scope_request(run, runs, session)
        if bad:
            return bad, None, "", []
        if sc is None:
            return _bad(400, "give run, runs or session"), None, "", []
        bad, ids = _scoped_ids(sc)
        if bad:
            return bad, None, "", []
        return None, sc, "session" if sc["session"] else "run", ids

    @app.get("/api/scope/pipeline-graph")
    def get_scope_pipeline_graph(run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800),
                                 session: str = Query(default="", max_length=64), range: str = Query(default="all", max_length=8)):
        """The Overview's "Pipeline across runs" graph for one run, a few runs or one session (subagent runs included),
        in `range` (24h, 7d, 30d or all = the scope's whole life). 404 when no run is visible to the caller."""
        from context_compiler.dashboard import pipeline_scope as ps
        bad, sc, kind, ids = _pipeline_scope_args(range, run, runs, session)
        if bad:
            return bad
        f = _workspace_runs_filter()
        d, err = _run_call(_db, lambda: _cached(f"pipeline-scope:{range}:{sc['session']}:{','.join(sc['runs'])}{_filter_key(f)}", 15,
                                                lambda: ps.graph_doc(_db, kind, ids, range)))
        return err or d

    @app.get("/api/scope/pipeline-fired")
    def get_scope_pipeline_fired(component: str = Query(..., max_length=64), action: str = Query(default="", max_length=32),
                                 run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800),
                                 session: str = Query(default="", max_length=64), range: str = Query(default="all", max_length=8)):
        """Where one pipeline stage acted inside a scoped graph (the shape of /api/trace/fired, limited to the scope's runs)."""
        from context_compiler.dashboard import pipeline_scope as ps
        if component not in _TRACE_IDS:
            return _bad(400, "unknown component")
        if action and action not in _TRACE_ACTIONS:
            return _bad(400, "unknown action")
        bad, sc, kind, ids = _pipeline_scope_args(range, run, runs, session)
        if bad:
            return bad
        actions = [action] if action else list(_FIRED_ACTIONS)
        d, err = _run_call(_db, lambda: ps.fired_doc(_db, ids, component, actions, range))
        return err or d

    def _scoped_store_read(sc_args, call):
        """Shared shape of the scoped tool-decision / attachment reads: the scope's runs (subagents included) inside the
        caller's run set, summed over their whole life; 400 without a scope, 404 when none is visible."""
        bad, sc = _scope_request(*sc_args)
        if bad:
            return bad
        if sc is None:
            return _bad(400, "give run, runs or session")
        bad, ids = _scoped_ids(sc)
        if bad:
            return bad
        from datetime import datetime, timezone

        def read():
            with _db._pool.connection() as conn:
                return call(conn, datetime(1970, 1, 1, tzinfo=timezone.utc), ids)
        d, err = _run_call(_db, read)
        return err or d

    @app.get("/api/scope/tool-decisions")
    def get_scope_tool_decisions(run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800),
                                 session: str = Query(default="", max_length=64)):
        """Tool decisions of one run, a few runs or one session (lifetime, subagent runs included)."""
        from context_compiler import tool_decisions_store as _tds
        from context_compiler.tool_decisions_api import EMPTY_NOTE
        d = _scoped_store_read((run, runs, session), lambda c, since, ids: _tds.summary(c, since, run_ids=ids))
        return {**d, "note": EMPTY_NOTE} if isinstance(d, dict) and "total" in d and not d.get("total") else d

    @app.get("/api/scope/attachments")
    def get_scope_attachments(run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800),
                              session: str = Query(default="", max_length=64)):
        """Attachment counts of one run, a few runs or one session (lifetime, subagent runs included)."""
        from context_compiler import attachments_store as _ats
        return _scoped_store_read((run, runs, session), lambda c, since, ids: _ats.summary(c, since, run_ids=ids))

    @app.get("/api/scope/runs")
    def get_scope_runs(run: str = Query(default="", max_length=40), runs: str = Query(default="", max_length=800),
                       session: str = Query(default="", max_length=64)):
        """The root runs behind a run / runs / session scope, with turns and lifetime cost (for pages that list them).
        404 when none is visible to the caller."""
        bad, sc = _scope_request(run, runs, session)
        if bad:
            return bad
        if sc is None:
            return _bad(400, "give run, runs or session")
        f = _workspace_runs_filter()
        d, err = _run_call(_db, lambda: _cached(f"scope-runs:{sc['session']}:{','.join(sc['runs'])}{_filter_key(f)}", 15,
                                                lambda: _db.query_scope_runs(sc, f)))
        if err:
            return err
        return d if d is not None else _bad(404, "run or session not found")

    @app.get("/api/trace/fired")
    def trace_fired(component: str = Query(..., max_length=64), action: str = Query(default="", max_length=32),
                    since: str = Query(default="", max_length=64), limit: int = Query(default=200, ge=1, le=1000)):
        if component not in _TRACE_IDS:
            return _bad(400, "unknown component")
        if action and action not in _TRACE_ACTIONS:
            return _bad(400, "unknown action")
        try:
            start = _clamp_since(_parse_since(since))
        except ValueError:
            return _bad(400, "since must be an ISO-8601 timestamp")
        actions = [action] if action else list(_FIRED_ACTIONS)
        d, err = _run_call(_db, lambda: _db.query_fired(component, actions, start, limit))
        return err or {"component": component, "actions": actions, "since": start.isoformat(), **d}

    # ── Debug mode (proxy /v1/debug/*), reachable from the dashboard's own origin ─────────────
    # The Run page Debug card calls /v1/debug/* on the origin that serves it. The proxy owns the decision (it holds the
    # requests and checks the caller's debug privileges), so this only forwards: the caller's credential headers go
    # through unchanged, the proxy's status and body come back unchanged, and nothing is decided or cached here.
    # OFF unless CC_PROXY_DEBUG is on in this process too (404 debug_mode_off), like the proxy.
    @app.api_route("/v1/debug/breakpoints", methods=["GET", "POST"])
    async def debug_breakpoints(request: Request):
        return await _debug_forward(request)

    @app.get("/v1/debug/paused")
    async def debug_paused(request: Request):
        return await _debug_forward(request)

    @app.post("/v1/debug/paused/{held_id}/{action}")
    async def debug_resolve(held_id: str, action: str, request: Request):
        return await _debug_forward(request)

    @app.get("/api/capabilities")
    async def capabilities_list():
        """Every capability id with its state and deciding level (docs/capabilities.md); read-only."""
        from context_compiler import capabilities
        return {"capabilities": capabilities.list_all(), "audit": capabilities.audit()}

    @app.get("/api/capabilities/effective")
    async def capabilities_effective(request: Request):
        """What is switched off for this install, org and workspace: `{"excluded": [{"id", "kind", "level", "rule"}]}`.
        Read by every signed-in role so the UI can hide a nav entry or say "excluded by policy"; ids and level names only."""
        from context_compiler import capabilities
        out = capabilities.effective()
        try:  # the pages an admin switched off for this caller's scope (Rust scope_hidden); a failed read hides nothing
            from starlette.concurrency import run_in_threadpool
            from context_compiler import feature_scope as _fscope
            from context_compiler.dashboard import scope as _scope_mod
            ws = str((_scope_mod.current_scope() or {}).get("workspace") or "")
            off = await run_in_threadpool(_fscope.narrowings, _db, ws, app.state.install_mode == "shared")
            h = _fscope.hidden(off)
            out["features_off"], out["nav_hidden"] = h["features"], h["nav_hidden"]
        except Exception:
            out["features_off"], out["nav_hidden"] = [], []
        return out

    # ── page-view counter (page-consolidation plan, section 9): counts of route patterns per day, nothing else ─────
    _page_view_limit = None

    @app.post("/api/usage/page")
    async def usage_page(request: Request):
        """Count one open of a dashboard page: body `{"page": "/runs/:runId"}` (a route pattern, never an id, query or hash).
        Writes nothing while the org setting `usage.page_views` is off (the default): `{"counted": false, "reason": "off"}`.
        Content-free: no user, session, address or run id is read or stored. Rate limited per process."""
        nonlocal _page_view_limit
        from starlette.concurrency import run_in_threadpool
        from context_compiler import page_views as pv
        if not _db or getattr(_db, "read_only", False):
            return {"counted": False, "reason": "off"}
        if _page_view_limit is None:
            _page_view_limit = pv.RateLimit()
        if not _page_view_limit.allow():
            return _bad(429, "too many page-view reports")
        try:
            body = await request.json()
        except Exception:
            return _bad(400, 'send JSON {"page": "/route"}')
        page = body.get("page") if isinstance(body, dict) else None

        def write():
            with _db._pool.connection() as conn:
                res = pv.record(conn, page)
                conn.commit()
                return res
        try:
            return await run_in_threadpool(write)
        except pv.PageViewsUnavailable:
            return _bad(503, "page views unavailable: the native core needs a rebuild")
        except Exception as e:
            logger.warning("page view not recorded: %s", type(e).__name__)
            return {"counted": False, "reason": "unavailable"}

    @app.get("/api/usage/settings")
    def usage_settings_get():
        """Is the page-view counter on for this org (default off)."""
        from context_compiler import page_views as pv
        if not _db:
            return {"page_views": False}
        with _db._pool.connection() as conn:
            try:
                return {"page_views": pv.is_enabled(conn)}
            except Exception:
                conn.rollback()
                return {"page_views": False}

    @app.put("/api/usage/settings")
    async def usage_settings_put(request: Request):
        """Switch the page-view counter on or off (admin): body `{"page_views": true|false}`. Audited."""
        from starlette.concurrency import run_in_threadpool
        from context_compiler import page_views as pv
        if not _db or getattr(_db, "read_only", False):
            return _bad(503, "no writable database: the setting cannot be changed")
        try:
            body = await request.json()
        except Exception:
            return _bad(400, 'send JSON {"page_views": true|false}')
        if not isinstance(body, dict) or not isinstance(body.get("page_views"), bool):
            return _bad(400, 'send JSON {"page_views": true|false}')
        on = body["page_views"]
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")

        def write():
            with _db._pool.connection() as conn:
                changed = pv.set_enabled(conn, on, actor)
                conn.commit()
                return changed
        changed = await run_in_threadpool(write)
        if changed:
            await _audit_write(actor, "usage_page_views_on" if on else "usage_page_views_off", "usage.page_views", request)
        return {"page_views": on, "changed": changed}

    @app.get("/api/usage/pages")
    async def usage_pages(request: Request, days: int = Query(default=30, ge=1, le=90), format: str = Query(default="json", max_length=8)):
        """Page opens per page and per day over the last `days` (admin only; counts only). `format=csv` returns the pages table."""
        from starlette.concurrency import run_in_threadpool
        from fastapi.responses import PlainTextResponse
        from context_compiler import page_views as pv
        if not _db:
            return _bad(503, "no database")

        def read():
            with _db._pool.connection() as conn:
                pv.purge_old(conn)  # retention rides the admin read too (and the retention job: RETENTION_TABLES)
                conn.commit()
                return pv.report_csv(conn, days) if format == "csv" else pv.report(conn, days)
        try:
            out = await run_in_threadpool(read)
        except pv.PageViewsUnavailable:
            return _bad(503, "page views unavailable: the native core needs a rebuild")
        if format == "csv":
            return PlainTextResponse(out, media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="page-views.csv"'})
        return out

    # ── SPA catch-all for client-side routing ─────────────────────
    @app.get("/{path:path}")
    async def spa_fallback(path: str):
        """Serve index.html for any non-API, non-static path (React Router support)."""
        if path.startswith("api/"):
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=404, content={"error": f"Unknown API endpoint: /{path}"})
        # capabilities: a dashboard page that is switched off (`ui:<page>`) answers 404, in the app and in a workspace
        from context_compiler import capabilities
        parts = [s for s in path.split("/") if s]
        if len(parts) >= 2 and parts[0] == "w":
            parts = parts[2:]
        if parts and capabilities.ui_path_refusal(parts) is not None:  # merged pages: per tab (capabilities.HUB_TABS)
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=404, content={"error": "not_found"})
        index_path = STATIC_DIR / "index.html"
        if index_path.exists():
            return HTMLResponse(index_path.read_text(encoding="utf-8"), headers={"Cache-Control": "no-cache"})
        return HTMLResponse("<h1>Dashboard not built</h1>")

    # Store sse_manager on app for external access
    app.state.sse_manager = sse_manager

    return app


_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _is_uuid(value: str) -> bool:
    """Canonical 8-4-4-4-12 form only: uuid.UUID() accepts spellings Postgres rejects."""
    return isinstance(value, str) and _UUID_RE.fullmatch(value) is not None


#: Longest window /api/overview and /api/trace/fired scan (matches the overview hours clamp).
MAX_WINDOW_DAYS = 30


def _clamp_since(start):
    """Never earlier than MAX_WINDOW_DAYS ago, so a stray since=1970 cannot scan all history."""
    from datetime import datetime, timedelta, timezone
    return max(start, datetime.now(timezone.utc) - timedelta(days=MAX_WINDOW_DAYS))


def _parse_since(value: str):
    """ISO-8601 timestamp (naive = UTC); empty = 24 hours ago. Raises ValueError."""
    from datetime import datetime, timedelta, timezone
    if not value:
        return datetime.now(timezone.utc) - timedelta(hours=24)
    dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)



_RUN_KEYS = ("run_id", "parent_run_id", "tool_use_id", "session_id", "client", "provider", "title", "cwd", "model",
             "started_at", "ended_at", "requests", "turns", "input_tokens", "cache_read_tokens", "cache_write_tokens",
             "cache_write_1h_tokens", "output_tokens", "cost_usd", "cache_misses", "miss_cost_usd", "warned",
             "blocked", "errors", "compression_tokens_saved", "compression_tokens_added", "compression_usd_saved",
             "compression_approx_requests", "retries", "agent_name", "agent_type", "origin", "origin_sender",
             "privacy_mode", "path", "origin_reason", "ingest_trust")
_RUN_COLS = ", ".join(_RUN_KEYS)
#: cc_runs columns added by guarded ALTERs (runs.RUN_TABLES_SQL) and the stand-in each reads as on a database
#: where that ALTER has not run (it could not take the lock, or the dashboard is read-only).
RUN_OPTIONAL_COLS = {"compression_tokens_saved": "0::bigint", "compression_tokens_added": "0::bigint",
                     "compression_usd_saved": "0::float8", "compression_approx_requests": "0::int",
                     "retries": "0::int", "agent_name": "''::text", "agent_type": "''::text",
                     "origin": "'unknown'::text", "origin_sender": "''::text",
                     "privacy_mode": "'standard'::text", "path": "NULL::text", "origin_reason": "NULL::text",
                     "ingest_trust": "NULL::text", "agent_header": "NULL::text"}


def runs_source_sql(sql: str, missing) -> str:
    """`sql` reading cc_runs through a subquery that adds stand-ins for the `missing` optional columns
    (Postgres pulls the subquery up, so the indexes still apply). Unchanged when nothing is missing."""
    if not missing:
        return sql
    extra = ", ".join(f"{RUN_OPTIONAL_COLS[c]} AS {c}" for c in sorted(missing))

    def sub(m):
        alias = m.group(1)
        return f"FROM (SELECT *, {extra} FROM cc_runs) AS {alias or 'cc_runs'}"
    return _FROM_RUNS.sub(sub, sql)


def _repeat_fields(rule, used) -> dict:
    """A built-in warn rule's repeat and, for `crossing`, where its next warning comes at `used` (the engine computes
    it: _core.rules_repeat_view); {} when unknown. Assumes every level reached so far was warned about."""
    if not isinstance(rule, dict) or rule.get("enabled") is False:
        return {}
    try:
        from context_compiler import _core
        v = json.loads(_core.rules_repeat_view(json.dumps(rule), float(used or 0.0)))
    except Exception:
        return {}
    return {"repeat": v.get("repeat"), "next_warn_at": v.get("next_at")}


_FROM_RUNS = re.compile(r"\bFROM cc_runs\b(?:\s+(?:AS\s+)?(?!(?:WHERE|ORDER|GROUP|LIMIT|JOIN|LEFT|INNER|ON)\b)(\w+))?",
                        re.IGNORECASE)
_RUN_INTS = ("requests", "turns", "input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens",
             "output_tokens", "cache_misses", "warned", "blocked", "errors", "compression_tokens_saved",
             "compression_tokens_added", "compression_approx_requests", "retries")
#: A run and its subagent runs (the run itself first), in one query.
_RUN_FAMILY_SQL = (f"SELECT {_RUN_COLS} FROM cc_runs WHERE run_id = %(id)s::uuid OR parent_run_id = %(id)s::uuid "
                   "ORDER BY run_id <> %(id)s::uuid, started_at")
#: Run origins the Runs list can filter by (runs.run_origin).
#: Most sub-agent runs the Runs heatmap reads in one call.
SUBAGENT_ROWS = 5000
RUN_ORIGINS = ("human", "agent_message", "subagent", "script", "unknown", "legacy")
#: Run paths the Runs list can filter by (runs.merge_path); `unrecorded` is a run written before the label existed.
RUN_PATHS = ("proxy", "embedded", "gateway", "hybrid", "unrecorded")
#: "recent" = most recently active session first (the family's last request); "started" = by start time.
RUN_SORTS = {"recent": "GREATEST(r.ended_at, c.last_end) DESC NULLS LAST, r.started_at DESC",
             "started": "r.started_at DESC",
             "cost": "r.cost_usd + COALESCE(c.cost, 0) DESC, r.started_at DESC",
             "misses": "r.cache_misses + COALESCE(c.misses, 0) DESC, r.started_at DESC",
             "duration": "GREATEST(r.ended_at, c.last_end) - r.started_at DESC, r.started_at DESC",
             "compression": "r.compression_tokens_saved + COALESCE(c.comp, 0) DESC, r.started_at DESC"}
#: One run's guard numbers: its own cost, its session's turns (the root's) and the session's family cost.
RUN_GUARD_SQL = """SELECT r.run_id, r.parent_run_id, r.cost_usd, COALESCE(p.turns, r.turns),
       (SELECT COALESCE(SUM(k.cost_usd), 0) FROM cc_runs k
        WHERE k.run_id = COALESCE(r.parent_run_id, r.run_id) OR k.parent_run_id = COALESCE(r.parent_run_id, r.run_id))
FROM cc_runs r LEFT JOIN cc_runs p ON p.run_id = r.parent_run_id WHERE r.run_id = %(id)s::uuid"""

#: The Overview's run aggregates over the run FAMILIES whose root started in the window (shared definition, Rust
#: cc_observe::metric_defs: roots are the runs, sub-agent runs roll their counters into the family; a workspace Overview
#: appends "AND run_id IN ..."). Column 14 = top-level runs whose family recorded an error (failed runs).
OVERVIEW_RUNS_SQL = """SELECT COUNT(*) FILTER (WHERE parent_run_id IS NULL),
                          COUNT(*) FILTER (WHERE parent_run_id IS NOT NULL AND tool_use_id <> ''),
                          COALESCE(SUM(requests), 0), COALESCE(SUM(cache_misses), 0), COALESCE(SUM(miss_cost_usd), 0),
                          COALESCE(SUM(warned), 0), COALESCE(SUM(blocked), 0), COALESCE(SUM(errors), 0),
                          COALESCE(SUM(compression_tokens_saved), 0), COALESCE(SUM(compression_tokens_added), 0),
                          COALESCE(SUM(compression_usd_saved), 0),
                          COALESCE(SUM(input_tokens + cache_read_tokens + cache_write_tokens), 0),
                          COALESCE(SUM(compression_approx_requests), 0),
                          COUNT(*) FILTER (WHERE parent_run_id IS NOT NULL AND tool_use_id = ''),
                          COUNT(DISTINCT COALESCE(parent_run_id, run_id)) FILTER (WHERE errors > 0)
                   FROM cc_runs WHERE """ + _metric_defs.family_in_window_sql("runs")
#: Traced requests with no run (part of the unattributed tile).
OVERVIEW_TRACED_SQL = """SELECT COUNT(DISTINCT request_id) FROM cc_trace_steps
                                     WHERE created_at >= %(since)s AND run_id IS NULL"""
#: The three distinct-request counts of the org-wide Overview in one pass: all, with a pipeline-step error (the
#: Observability tile), and not tied to a run (the unattributed tile).
OVERVIEW_REQUEST_COUNTS_SQL = """SELECT COUNT(DISTINCT request_id),
                                        """ + _metric_sql.pipeline_errors_expr() + """,
                                        COUNT(DISTINCT request_id) FILTER (WHERE run_id IS NULL)
                                 FROM cc_trace_steps WHERE created_at >= %(since)s"""
#: Overview parts with no run key: org-wide data, never shown filtered (spec 7.3 `workspace`).
OVERVIEW_ORG_ONLY = ("graph", "unattributed")


#: Overview "Evaluation" tile: quality scores recorded in the window (cc_cbe_evaluations). `{run}` narrows to a run set.
OVERVIEW_EVAL_SQL = """SELECT COUNT(overall_score), AVG(overall_score) FROM cc_cbe_evaluations
                       WHERE timestamp >= %(since)s AND """ + REAL_EVAL_SQL + """{run}"""
#: Overview "Observability" tile, requests: distinct traced requests and those with a pipeline-step error.
OVERVIEW_OBS_REQUESTS_SQL = """SELECT COUNT(DISTINCT request_id),
                                      """ + _metric_sql.pipeline_errors_expr() + """
                               FROM cc_trace_steps WHERE created_at >= %(since)s{run}"""
#: Overview "Observability" tile, latency: percentiles over calls that recorded latency_ms (NULL rows excluded).
OVERVIEW_OBS_LATENCY_SQL = """SELECT COUNT(latency_ms),
       percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms),
       """ + _metric_sql.latency_p95_expr("latency_ms") + """,
       percentile_cont(0.99) WITHIN GROUP (ORDER BY latency_ms)
FROM cc_llm_usage WHERE created_at >= %(since)s AND latency_ms IS NOT NULL{run}"""


def overview_evaluation(scored, avg, calls, drift_agents) -> dict:
    """Evaluation tile data. `avg` is the mean overall score (0..1) or None; `calls` all LLM calls in the window;
    `drift_agents`: agents with a quality-drift alert now, None when drift is not computed for this view."""
    scored, calls = int(scored or 0), int(calls or 0)
    return {"avg_score": round(float(avg), 4) if avg is not None and scored else None,
            "scored": scored, "calls": calls,
            "coverage_pct": round(min(scored, calls) / calls * 100, 1) if calls else 0.0,
            "drift_agents": None if drift_agents is None else int(drift_agents),
            "estimate": True}  # CBE scores are estimates, labelled so in the UI


def overview_observability(requests, errors, latency_n, p50, p95, p99) -> dict:
    """Observability tile data. ok_pct counts traced requests with no pipeline-step error (an AgentQila
    stage that failed; the request itself continued unchanged), not provider HTTP failures."""
    requests, errors = int(requests or 0), int(errors or 0)
    def ms(x):
        return round(float(x)) if x is not None and latency_n else None
    return {"requests": requests, "errors": errors,
            "ok_pct": round((requests - errors) / requests * 100, 1) if requests else None,
            "latency_calls": int(latency_n or 0), "p50_ms": ms(p50), "p95_ms": ms(p95), "p99_ms": ms(p99),
            # No stored fact says a run is open or stalled (a run ends when requests stop), so none is invented.
            "stalled": None}


def overview_tile_states(evaluation: dict, observability: dict) -> None:
    """Add the Rust-decided `state` and `watch` line to both tiles (cc-observe overview_tiles). If the compiled
    core predates the function the tiles carry no state and the UI shows the figures alone."""
    from context_compiler import _core
    fn = getattr(_core, "overview_tile_states", None)
    if fn is None:
        return
    out = json.loads(fn(json.dumps({
        "evaluation": {"scored": evaluation["scored"], "calls": evaluation["calls"], "avg": evaluation["avg_score"],
                       "drift_agents": evaluation["drift_agents"]},
        "observability": {"requests": observability["requests"], "errors": observability["errors"],
                          "p95_ms": observability["p95_ms"]}})))
    evaluation.update(out["evaluation"])
    observability.update(out["observability"])


LIFETIME_NOTE = "lifetime of runs active in this window"


def _overview_output_split(conn, since):
    """Output spend split into thinking / acting / answering (tokens and dollars) for the window, the same figures as the
    account cost API's output_split; None when the read fails, so the tile shows no split rather than a wrong one."""
    try:
        from context_compiler import cost_api, cost_store
        return cost_api._split_fields(cost_store.output_split_rows(conn, since))
    except Exception:  # an older schema without the split columns: no split on the tile
        return None


def _overview_run_tiles(agg, in_runs, facts=None) -> dict:
    """The runs, safety and compression tiles from OVERVIEW_RUNS_SQL's row and the in-run usage Spend. `facts` =
    (sent, warned, blocked, errors, comp_tokens, comp_usd) counted per request IN the window (rollup.facts_sql): the
    sent requests, the Safety tile and the compression tile then share the window of the spend. Without facts (the
    trace steps could not be read) the cc_runs counters are used and the tiles say `scope: lifetime of runs active in
    this window` (a run's counters cover its whole life, not just the window)."""
    window = facts is not None
    scope = "window" if window else LIFETIME_NOTE
    if window:
        sent, warned, blocked, errors, tok, usd = facts
        whole_input = in_runs["input_tokens"] + in_runs["cache_read_tokens"] + in_runs["cache_write_tokens"]
        comp = overview_compression(tok, 0, usd, whole_input, 0)
    else:
        sent, warned, blocked, errors = agg[2], agg[5], agg[6], agg[7]
        comp = overview_compression(agg[8], agg[9], agg[10], agg[11], agg[12])
    comp["scope"] = scope
    # Shared definitions (cc_observe::metric_defs): `blocked` is the family sum of the runs that STARTED in the window,
    # the figure the Control Tower shows; the per-request count of the window stays as `blocked_requests_in_window`.
    # `failed_runs`: top-level runs whose family recorded an error. `errors` stays the pipeline-error event count.
    safety = {"warned": int(warned), "blocked": int(agg[6]), "errors": int(errors), "failed_runs": int(agg[14]),
              "scope": scope}
    if window:
        safety["blocked_requests_in_window"] = int(blocked)
    return {
        # count / subagents: top-level runs started in the window and their sub-agent runs; requests: usage rows in the window.
        "runs": {"count": int(agg[0]), "subagents": int(agg[1]), "side_calls": int(agg[13]),
                 "requests": int(in_runs["requests"]), "sent_requests": int(sent), "sent_scope": scope},
        "safety": safety,
        "compression": comp,
        "definitions": _metric_defs.definitions("runs", "failed_runs", "blocked", "requests", "tokens_saved", "spend"),
    }


def overview_facts_direct(conn, since, run_family_sql: Optional[str] = None, params: Optional[dict] = None):
    """The per-request facts of the window read from the raw trace steps (the rollup's live twin), or None when the
    read fails (timeout): the caller then labels the lifetime counters. `run_family_sql` narrows to a run set."""
    from context_compiler.dashboard import rollup as _rollup
    where = "t.created_at >= %(since)s" + (f" AND t.run_id IN {run_family_sql}" if run_family_sql else "")
    try:
        conn.execute("SET LOCAL statement_timeout = 15000")
        row = conn.execute(_rollup.facts_sql(where=where), {"since": since, **(params or {})}).fetchone()
        return (int(row[0]), int(row[1]), int(row[2]), int(row[3]), int(row[4]), float(row[5]))
    except Exception:
        logger.warning("overview facts read failed; showing lifetime counters")
        conn.rollback()
        return None


def _run_family_sql(run_set_sql: str) -> str:
    """Run ids of the families (a run and its subagents) rooted in a workspace's run set."""
    return f"(SELECT k.run_id FROM cc_runs k WHERE COALESCE(k.parent_run_id, k.run_id) IN ({run_set_sql}))"


def origin_coverage(rows) -> dict:
    """The classification coverage from (origin, origin_reason, count) rows. `legacy` runs were recorded before
    classification existed: they are counted but left out of the rate. rate = unknown / (all - legacy), None when no
    run is left to judge."""
    by: dict = {}
    reasons: dict = {}
    for origin, reason, n in rows:
        o = origin if isinstance(origin, str) and origin else "unknown"
        by[o] = by.get(o, 0) + int(n or 0)
        if o == "unknown":
            reasons[reason or "not_recorded"] = reasons.get(reason or "not_recorded", 0) + int(n or 0)
    total, legacy = sum(by.values()), by.get("legacy", 0)
    judged = total - legacy
    unknown = by.get("unknown", 0)
    return {"total": total, "legacy": legacy, "judged": judged, "unknown": unknown,
            "unknown_rate": round(unknown / judged, 4) if judged else None, "by_origin": by, "unknown_reasons": reasons}


def _run_set(runs_filter: dict) -> dict:
    """The SQL parameters of a workspace run set (catalog_store.run_set_params)."""
    from context_compiler.catalog_store import run_set_params
    return run_set_params(runs_filter)


# -- The shared analytic SCOPE (run / runs / session) ----------------------------------------------------------------
# One place turns a scope request into run ids: _DashboardDB.resolve_scope. A page that adopts the scope passes the
# ids to its reads as runs_filter["run_ids"] (see _series_scope), so every series/breakdown read narrows with no SQL of
# its own. docs/handoff/c3-ui-compression-scope/shared-scope.md.
SCOPE_RUN_CAP = 20
_SESSION_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
#: A session is the session_id recorded on a run (cc_runs.session_id, from the agent's own session header); a subagent
#: run follows its parent's session when the parent has one.
SESSION_OF = "COALESCE(NULLIF(p.session_id, ''), r.session_id)"
#: The rows of a scope: the picked runs and their subagent runs, or every run of one session. {vis} is the shared-mode
#: run-set filter (" AND COALESCE(r.parent_run_id, r.run_id) IN (...)"), "" in local mode.
SCOPE_ROWS_SQL = ("SELECT r.run_id, r.parent_run_id, r.tool_use_id, " + SESSION_OF + """, r.client, r.title, r.started_at,
       r.ended_at, r.compression_tokens_saved, r.compression_tokens_added, r.compression_usd_saved,
       r.compression_approx_requests, r.input_tokens + r.cache_read_tokens + r.cache_write_tokens
FROM cc_runs r LEFT JOIN cc_runs p ON p.run_id = r.parent_run_id
WHERE {pick}{vis} ORDER BY r.started_at""")
SCOPE_PICK_RUNS = "(r.run_id = ANY(%(scope_runs)s::uuid[]) OR r.parent_run_id = ANY(%(scope_runs)s::uuid[]))"
SCOPE_PICK_SESSION = SESSION_OF + " = %(scope_session)s"
#: Recent sessions for the picker, newest activity first. {q} narrows by session id / run title / client, {vis} as above.
SESSIONS_SQL = ("SELECT " + SESSION_OF + """ AS sid, COUNT(*) FILTER (WHERE r.parent_run_id IS NULL), COUNT(*),
       MIN(r.started_at), MAX(r.ended_at), MAX(r.client),
       (array_agg(r.title ORDER BY r.started_at) FILTER (WHERE r.title <> ''))[1],
       COALESCE(SUM(r.compression_tokens_saved), 0)
FROM cc_runs r LEFT JOIN cc_runs p ON p.run_id = r.parent_run_id
WHERE """ + SESSION_OF + """ <> ''{q}{vis} GROUP BY sid ORDER BY MAX(r.ended_at) DESC LIMIT %(limit)s""")
#: Root runs with no session recorded, and all root runs (the picker says how many runs it cannot place).
SESSIONS_UNRECORDED_SQL = ("SELECT COUNT(*) FILTER (WHERE " + SESSION_OF + """ = ''), COUNT(*)
FROM cc_runs r LEFT JOIN cc_runs p ON p.run_id = r.parent_run_id WHERE r.parent_run_id IS NULL{vis}""")
_EPOCH_SINCE = _dt(2000, 1, 1, tzinfo=_tz.utc)
from context_compiler.dashboard.series import RUNS_BEHIND  # noqa: E402  (metric -> per-run facts SQL)
from context_compiler.dashboard import guard_series as _guard_series  # noqa: E402  (GET /api/guard/series: SQL and shaping)


RUN_LIST_SQL = "SELECT " + ", ".join("r." + k for k in _RUN_KEYS) + """,
       COALESCE(c.n, 0), COALESCE(c.cost, 0), COALESCE(c.misses, 0), COALESCE(c.warned, 0),
       COALESCE(c.comp, 0), COALESCE(c.comp_added, 0), COALESCE(c.comp_usd, 0), COALESCE(c.comp_approx, 0),
       COALESCE(c.side, 0), GREATEST(r.ended_at, c.last_end)
FROM cc_runs r
LEFT JOIN LATERAL (SELECT COUNT(*) FILTER (WHERE k.tool_use_id <> '') AS n,
                          COUNT(*) FILTER (WHERE k.tool_use_id = '') AS side, MAX(k.ended_at) AS last_end,
                          SUM(k.cost_usd) AS cost, SUM(k.cache_misses) AS misses,
                          SUM(k.warned + k.blocked) AS warned, SUM(k.compression_tokens_saved) AS comp,
                          SUM(k.compression_tokens_added) AS comp_added, SUM(k.compression_usd_saved) AS comp_usd,
                          SUM(k.compression_approx_requests) AS comp_approx
                   FROM cc_runs k WHERE k.parent_run_id = r.run_id) c ON TRUE
WHERE r.parent_run_id IS NULL
  AND r.run_id IN (SELECT w.run_id FROM cc_runs w WHERE w.parent_run_id IS NULL AND w.ended_at >= %(since)s
                   UNION SELECT w.parent_run_id FROM cc_runs w WHERE w.parent_run_id IS NOT NULL
                                                              AND w.ended_at >= %(since)s)
  AND GREATEST(r.ended_at, c.last_end) >= %(since)s
  AND (%(client)s::text = '' OR r.client = %(client)s::text)
  AND (%(origin)s::text = '' OR r.origin = %(origin)s::text)
  AND (%(path)s::text = '' OR (%(path)s::text = 'unrecorded' AND r.path IS NULL) OR r.path = %(path)s::text)
  AND (%(outcome)s::text = '' OR (%(outcome)s::text = 'failed' AND r.errors > 0)
       OR (%(outcome)s::text = 'blocked' AND r.blocked > 0))
ORDER BY {order} LIMIT %(limit)s"""
#: The Runs list's text search (query_runs `q`): one parameter, matched case-insensitively on these columns.
BS = chr(92)
RUN_TEXT_FILTER = ("\n  AND (" + " OR ".join(f"{c} ILIKE %(q_like)s ESCAPE '{BS}'" for c in (
    "r.run_id::text", "r.title", "r.client", "r.agent_name", "r.model")) + ")")
#: The NEWEST `limit` rows (callers restore time order): a capped read of a long run keeps its latest turns.
RUN_USAGE_SQL = """SELECT request_id, run_id, turn_seq, created_at, model, input_tokens, cache_read_tokens,
       cache_write_tokens, cache_write_1h_tokens, output_tokens, latency_ms
FROM cc_llm_usage WHERE run_id = ANY(%(ids)s::uuid[]) AND (%(turn)s::int IS NULL OR turn_seq = %(turn)s::int)
ORDER BY created_at DESC LIMIT %(limit)s"""
#: After spend.flagged_cte: the newest `limit` usage rows of the family (optionally one turn), with the miss flag.
RUN_USAGE_FLAGGED_SQL = """SELECT m.request_id, m.run_id, m.turn_seq, m.created_at, m.model, m.inp, m.cr, m.cw, m.cw1h,
       m.out, m.latency_ms, m.miss
FROM m WHERE (%(turn)s::int IS NULL OR m.turn_seq = %(turn)s::int)
ORDER BY m.created_at DESC, m.id DESC LIMIT %(limit)s"""
#: How many usage rows RUN_USAGE_FLAGGED_SQL selects before its limit.
RUN_USAGE_COUNT_SQL = """SELECT COUNT(*) FROM cc_llm_usage
WHERE run_id = ANY(%(ids)s::uuid[]) AND (%(turn)s::int IS NULL OR turn_seq = %(turn)s::int)"""
#: The first usage row per (run, model): a cold start on that model, never a cache miss (same rule as
#: runs.run_delta and the backfill). Not limited by the turn filter, so a filtered list keeps the rule.
RUN_FIRST_PER_MODEL_SQL = """SELECT DISTINCT ON (run_id, model) request_id
FROM cc_llm_usage WHERE run_id = ANY(%(ids)s::uuid[]) ORDER BY run_id, model, created_at"""
#: Trace rows per request of the runs `ids`: per run id an index range scan on idx_trace_steps_run
#: (run_id, created_at) bounded by the limit, then merged (like RUN_TELEMETRY_SQL).
#: Per-request flags; the warned flag ignores observe-only steps (runs.OBSERVE_COMPONENTS: a user refusing a tool).
RUN_STEPS_SQL = ("""SELECT s.* FROM unnest(%(ids)s::uuid[]) AS r(id) CROSS JOIN LATERAL (
    SELECT request_id, run_id, turn_seq, MIN(created_at) AS first_at,
           BOOL_OR(action = 'warned' AND component NOT IN (@OBSERVE@)), BOOL_OR(action = 'blocked'), BOOL_OR(action = 'error'),
           MAX(detail->>'model') FILTER (WHERE component = 'provider_policy'),
           MAX((detail->>'compression_tokens_saved')::bigint) FILTER (WHERE detail ? 'compression_tokens_saved'),
           MAX((detail->>'compression_tokens_added')::bigint) FILTER (WHERE detail ? 'compression_tokens_added'),
           MAX((detail->>'compression_usd_saved')::float8) FILTER (WHERE detail ? 'compression_usd_saved'),
           BOOL_OR(component = 'usage_record' AND detail->>'retry' = 'true'),
           MAX((detail->'timing'->>'total_ms')::float8) FILTER (WHERE detail ? 'timing')
    FROM cc_trace_steps WHERE run_id = r.id AND (%(turn)s::int IS NULL OR turn_seq = %(turn)s::int)
    GROUP BY request_id, run_id, turn_seq ORDER BY MIN(created_at) DESC LIMIT %(limit)s) s
ORDER BY s.first_at DESC LIMIT %(limit)s""").replace("@OBSERVE@", ", ".join(f"'{c}'" for c in _OBSERVE_COMPONENTS))
#: Request timing in a window (trace.TraceRecorder.timing, on one row per request): how many requests carry
#: it, the first one, and p50/p95 of AQ pre-processing, upstream time to first byte and the total. The total
#: percentiles cover only requests sent upstream (answered in the proxy or upstream unreachable: excluded).
TIMING_WINDOW_SQL = """SELECT COUNT(*), MIN(created_at),
       percentile_cont(0.5) WITHIN GROUP (ORDER BY (detail->'timing'->>'cc_pre_ms')::float8),
       percentile_cont(0.95) WITHIN GROUP (ORDER BY (detail->'timing'->>'cc_pre_ms')::float8),
       percentile_cont(0.5) WITHIN GROUP (ORDER BY (detail->'timing'->>'upstream_ttfb_ms')::float8),
       percentile_cont(0.95) WITHIN GROUP (ORDER BY (detail->'timing'->>'upstream_ttfb_ms')::float8),
       percentile_cont(0.5) WITHIN GROUP (ORDER BY (detail->'timing'->>'total_ms')::float8)
           FILTER (WHERE detail->'timing' ? 'upstream_ttfb_ms'),
       percentile_cont(0.95) WITHIN GROUP (ORDER BY (detail->'timing'->>'total_ms')::float8)
           FILTER (WHERE detail->'timing' ? 'upstream_ttfb_ms')
FROM cc_trace_steps WHERE created_at >= %(since)s AND detail->'timing' ? 'total_ms'"""
#: The first request with timing recorded after `after` (when timing started, for older requests).
TIMING_SINCE_SQL = """SELECT created_at FROM cc_trace_steps WHERE created_at > %(after)s AND detail->'timing' ? 'total_ms'
ORDER BY created_at LIMIT 1"""
#: ── Run Context tab (cc_analytics::context does the arithmetic; these only group rows in the database) ──
#: The proxy writes one cc_telemetry row per piece per request, so history is written again on every request.
#: Telemetry stores no content hash: a piece is (source type, source name, AQ content before, after).
_PIECE_COLS = ("COALESCE(NULLIF(source_type, ''), 'llm_call') AS source_type, COALESCE(source_name, '') AS source_name, "
               "input_tokens, output_tokens")
_MS = "(EXTRACT(EPOCH FROM {}) * 1000)::bigint"
#: The root run's distinct pieces (idx_telemetry_run): rows written, requests that carried it, the most copies in
#: one request, first and last seen. Most re-sent first; `limit` bounds a pathological run (`truncated`).
RUN_CONTEXT_PIECES_SQL = f"""SELECT source_type, source_name, input_tokens, output_tokens, SUM(n), COUNT(*), MAX(n),
       {_MS.format('MIN(f)')}, {_MS.format('MAX(l)')}
FROM (SELECT {_PIECE_COLS}, COUNT(*) AS n, MIN(timestamp) AS f, MAX(timestamp) AS l
      FROM cc_telemetry WHERE run_id = %(r)s::uuid GROUP BY request_id, 1, 2, 3, 4) q
GROUP BY 1, 2, 3, 4 ORDER BY SUM(n) DESC, 3 DESC LIMIT %(limit)s"""
#: Distinct pieces over the run family, each run's own (a subagent's context is its own): runs, pieces, content.
RUN_CONTEXT_FAMILY_SQL = f"""SELECT COUNT(DISTINCT d.run_id), COUNT(*), COALESCE(SUM(d.input_tokens), 0)
FROM unnest(%(ids)s::uuid[]) AS r(id) CROSS JOIN LATERAL (
    SELECT DISTINCT run_id, {_PIECE_COLS} FROM cc_telemetry WHERE run_id = r.id) d"""
#: The request whose prompt is shown by default: among the root run's newest `RUN_CONTEXT_RECENT_ROWS` telemetry
#: rows (idx_telemetry_run, backwards), the request with the most prompt pieces, newest first on a tie. Some
#: requests record only the pieces AQ had not seen, and the response scan writes rows too, so "the newest
#: request" alone is often a near-empty one.
RUN_CONTEXT_LATEST_REQUEST_SQL = """SELECT request_id FROM (
    SELECT request_id, source_name, timestamp FROM cc_telemetry
    WHERE run_id = %(r)s::uuid AND request_id IS NOT NULL ORDER BY timestamp DESC LIMIT %(recent)s) t
WHERE source_name IS DISTINCT FROM 'assistant_response'
GROUP BY request_id ORDER BY COUNT(*) DESC, MAX(timestamp) DESC LIMIT 1"""
RUN_CONTEXT_RECENT_ROWS = 5000
#: One request's distinct pieces (idx_telemetry_request): copies, a packet of it (one with stored text first),
#: when it was written, and whether its text is stored.
RUN_CONTEXT_REQUEST_SQL = f"""SELECT COALESCE(NULLIF(t.source_type, ''), 'llm_call'), COALESCE(t.source_name, ''),
       t.input_tokens, t.output_tokens, COUNT(*),
       (array_agg(t.packet_id ORDER BY (c.packet_id IS NOT NULL) DESC, t.timestamp DESC))[1],
       {_MS.format('MAX(t.timestamp)')}, BOOL_OR(c.packet_id IS NOT NULL)
FROM cc_telemetry t LEFT JOIN cc_content c ON c.packet_id = t.packet_id
WHERE t.request_id = %(q)s::uuid AND t.run_id = %(r)s::uuid GROUP BY 1, 2, 3, 4"""
#: The root run's own LLM requests (idx_llm_usage_run), newest `limit`, in LLM tokens.
RUN_CONTEXT_USAGE_SQL = f"""SELECT request_id, {_MS.format('created_at')}, model, input_tokens, cache_read_tokens,
       cache_write_tokens, COALESCE(cache_write_1h_tokens, 0), output_tokens
FROM cc_llm_usage WHERE run_id = %(r)s::uuid ORDER BY created_at DESC LIMIT %(limit)s"""


def _jnum(expr: str) -> str:
    """A JSON number field as bigint, NULL when it is missing or not a number (never a cast error)."""
    return f"CASE WHEN jsonb_typeof({expr}) = 'number' THEN ({expr})::text::numeric::bigint END"


#: GET /api/runs/{id}/lineage: the run family's telemetry rows grouped by source (source_type/source_name): tokens in and out,
#: rows, PII and secret counts, blocked and redacted flags, PII types, first and last time. idx_telemetry_run. The PII
#: types of a group come from the same pass (jsonb_agg of its rows' arrays), not a re-scan of the run per group.
RUN_LINEAGE_SQL = """SELECT source_type, source_name, SUM(input_tokens), SUM(output_tokens), COUNT(*),
       COALESCE(SUM(pii_count), 0), COALESCE(SUM(secrets_count), 0), COUNT(*) FILTER (WHERE blocked),
       BOOL_OR(pii_redacted AND pii_count > 0), MAX(timestamp),
       (SELECT COALESCE(ARRAY_AGG(DISTINCT v), ARRAY[]::text[]) FROM jsonb_array_elements(
            COALESCE(jsonb_agg(to_jsonb(t.pii_types)) FILTER (WHERE cardinality(t.pii_types) > 0), '[]'::jsonb)) a,
            jsonb_array_elements_text(a) v)
FROM cc_telemetry t WHERE run_id = ANY(%(ids)s::uuid[])
GROUP BY source_type, source_name ORDER BY MAX(timestamp) DESC, source_type, source_name LIMIT 200"""

#: Per compression strategy over the run family's trace steps (idx_trace_steps_run per run id): pieces changed and
#: AQ content removed (applied packets), piece checks passed / skipped / protected (summed per request), and
#: requests whose packet list was cut (`truncated`: the saved figure is then a lower bound).
RUN_CONTEXT_STRATEGIES_SQL = f"""WITH s AS (
    SELECT st.component, st.detail FROM unnest(%(ids)s::uuid[]) AS r(id) CROSS JOIN LATERAL (
        SELECT component, detail FROM cc_trace_steps WHERE run_id = r.id AND component = ANY(%(comps)s::text[])) st),
changed AS (
    SELECT s.component, COUNT(*) AS n,
           COALESCE(SUM(GREATEST(COALESCE({_jnum("p->'tokens_before'")}, 0) - COALESCE({_jnum("p->'tokens_after'")}, 0), 0)), 0) AS saved
    FROM s CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(s.detail->'packets') = 'array' THEN s.detail->'packets' ELSE '[]'::jsonb END) p
    WHERE p->>'action' = 'applied' GROUP BY 1),
checks AS (
    SELECT s.component, COALESCE(SUM({_jnum("s.detail->'actions'->'passed'")}), 0) AS passed,
           COALESCE(SUM({_jnum("s.detail->'actions'->'skipped'")}), 0) AS skipped,
           COALESCE(SUM((SELECT SUM({_jnum("g.value->'items'")}) FROM jsonb_each(
               CASE WHEN jsonb_typeof(s.detail->'groups') = 'object' THEN s.detail->'groups' ELSE '{{}}'::jsonb END) g
               WHERE g.value->>'decision' LIKE 'protected%%')), 0) AS protected,
           COUNT(*) FILTER (WHERE COALESCE({_jnum("s.detail->'truncated'")}, 0) > 0) AS truncated
    FROM s GROUP BY 1)
SELECT k.component, COALESCE(c.n, 0), COALESCE(c.saved, 0), k.passed, k.skipped, k.protected, k.truncated
FROM checks k LEFT JOIN changed c ON c.component = k.component"""
#: Distinct pieces read for the run Context tab (most re-sent first); `truncated` when a run has more.
RUN_CONTEXT_PIECES = 20000
#: The classic span view: a span's distinct pieces (idx_telemetry_span_time), largest first, with a packet of each.
SPAN_CONTEXT_PIECES_SQL = """SELECT COALESCE(NULLIF(t.source_type, ''), 'llm_call'), COALESCE(t.source_name, ''),
       t.input_tokens, t.output_tokens, COUNT(*), COUNT(DISTINCT t.request_id),
       (array_agg(t.packet_id ORDER BY (c.packet_id IS NOT NULL) DESC, t.timestamp DESC))[1],
       BOOL_OR(c.packet_id IS NOT NULL)
FROM cc_telemetry t LEFT JOIN cc_content c ON c.packet_id = t.packet_id
WHERE t.span_id = %(s)s::uuid GROUP BY 1, 2, 3, 4 ORDER BY 3 DESC LIMIT %(limit)s"""
#: Traced requests read for handoff notes; at the cap the notes may be incomplete (`truncated`).
HANDOFF_STEPS_LIMIT = 5000
#: Tool, agent and legacy run spans of a run family, in time order: per run id an index range scan on
#: idx_spans_run (run_id, start_time) bounded by the limit, then merged.
TIMELINE_SPANS_SQL = """SELECT s.span_id, s.run_id, s.turn_seq, s.kind, s.name, s.start_time, s.end_time, s.call_count,
       s.total_input_tokens, s.total_output_tokens, s.task_completed, s.error_patterns, s.metadata->>'tool_use_id',
       s.metadata->>'prompt', s.metadata->>'error_tracked', s.metadata->>'prompt_kind'
FROM unnest(%(ids)s::uuid[]) AS r(id) CROSS JOIN LATERAL (
    SELECT * FROM cc_spans WHERE run_id = r.id AND kind IN ('tool', 'agent', 'run')
    ORDER BY start_time DESC LIMIT %(limit)s) s
ORDER BY s.start_time DESC LIMIT %(limit)s"""
#: Per tool name over all of a run family's tool spans (idx_spans_run per run id): calls, still open, p50 / p95 /
#: max duration (ms, ended spans), errored calls and calls whose error status was recorded (task_completed set or
#: the error_tracked marker; errors only count among those, so the rate never exceeds 100%).
HEALTH_TOOL_STATS_SQL = """SELECT s.name, COUNT(*), COUNT(*) FILTER (WHERE s.ms IS NULL),
       percentile_cont(0.5) WITHIN GROUP (ORDER BY s.ms), percentile_cont(0.95) WITHIN GROUP (ORDER BY s.ms),
       MAX(s.ms), COUNT(*) FILTER (WHERE s.failed AND s.tracked), COUNT(*) FILTER (WHERE s.tracked)
FROM unnest(%(ids)s::uuid[]) AS r(id) CROSS JOIN LATERAL (
    SELECT COALESCE(NULLIF(name, ''), 'tool') AS name, EXTRACT(EPOCH FROM (end_time - start_time)) * 1000 AS ms,
           (task_completed IS FALSE OR COALESCE(cardinality(error_patterns), 0) > 0) AS failed,
           end_time IS NOT NULL AND (task_completed IS NOT NULL OR (metadata->>'error_tracked' = 'true') IS TRUE)
               AS tracked
    FROM cc_spans WHERE run_id = r.id AND kind = 'tool') s
GROUP BY s.name ORDER BY s.name LIMIT 500"""
#: Per (run, tool name) over a run family's tool spans, plus one row per (run, MCP server) over the `mcp__<server>__<tool>`
#: names (grp 'server', name ''): calls, still open, p50 / p95 / p99 / max duration (ms, ended spans), errored calls and
#: calls whose error status was recorded (as HEALTH_TOOL_STATS_SQL). idx_spans_run per run id.
TOOL_GRAPH_SQL = """WITH t AS (
    SELECT s.run_id, s.name, CASE WHEN left(s.name, 5) = 'mcp__' THEN split_part(s.name, '__', 2) END AS server,
           s.ms, s.failed, s.tracked
    FROM unnest(%(ids)s::uuid[]) AS r(id) CROSS JOIN LATERAL (
        SELECT run_id, COALESCE(NULLIF(name, ''), 'tool') AS name,
               EXTRACT(EPOCH FROM (end_time - start_time)) * 1000 AS ms,
               (task_completed IS FALSE OR COALESCE(cardinality(error_patterns), 0) > 0) AS failed,
               end_time IS NOT NULL AND (task_completed IS NOT NULL OR (metadata->>'error_tracked' = 'true') IS TRUE)
                   AS tracked
        FROM cc_spans WHERE run_id = r.id AND kind = 'tool') s)
SELECT run_id, name, COALESCE(server, ''), 'tool', COUNT(*), COUNT(*) FILTER (WHERE ms IS NULL),
       percentile_cont(0.5) WITHIN GROUP (ORDER BY ms), percentile_cont(0.95) WITHIN GROUP (ORDER BY ms),
       percentile_cont(0.99) WITHIN GROUP (ORDER BY ms), MAX(ms),
       COUNT(*) FILTER (WHERE failed AND tracked), COUNT(*) FILTER (WHERE tracked)
FROM t GROUP BY run_id, name, server
UNION ALL
SELECT run_id, '', server, 'server', COUNT(*), COUNT(*) FILTER (WHERE ms IS NULL),
       percentile_cont(0.5) WITHIN GROUP (ORDER BY ms), percentile_cont(0.95) WITHIN GROUP (ORDER BY ms),
       percentile_cont(0.99) WITHIN GROUP (ORDER BY ms), MAX(ms),
       COUNT(*) FILTER (WHERE failed AND tracked), COUNT(*) FILTER (WHERE tracked)
FROM t WHERE server IS NOT NULL GROUP BY run_id, server
LIMIT 4000"""
#: The 10 slowest ended calls per tool name of a run family (idx_spans_run per run id).
HEALTH_SLOWEST_SQL = """SELECT name, span_id, turn_seq, ms, start_time, run_id FROM (
    SELECT s.*, row_number() OVER (PARTITION BY s.name ORDER BY s.ms DESC, s.start_time) AS rn
    FROM unnest(%(ids)s::uuid[]) AS r(id) CROSS JOIN LATERAL (
        SELECT COALESCE(NULLIF(name, ''), 'tool') AS name, span_id, turn_seq, start_time, run_id,
               EXTRACT(EPOCH FROM (end_time - start_time)) * 1000 AS ms
        FROM cc_spans WHERE run_id = r.id AND kind = 'tool' AND end_time IS NOT NULL) s) x
WHERE rn <= 10 ORDER BY name, rn LIMIT 5000"""
#: Most root runs one time-use-per-day read covers (the newest), and most tool spans read for them.
TIME_USE_RUN_CAP = 2000
TIME_USE_SPAN_CAP = 200000
#: Most usage rows one time-use read covers (oldest first; past it the response says `truncated`).
TIME_USE_CALL_CAP = 500000
#: Agent (Task) spans of a run family, for the agent map's tree and Task outcomes (idx_spans_run per run id).
#: Same columns as TIMELINE_SPANS_SQL; one per spawned subagent, so the cap is far above any real session.
AGENT_SPANS_SQL = """SELECT s.span_id, s.run_id, s.turn_seq, s.kind, s.name, s.start_time, s.end_time, s.call_count,
       s.total_input_tokens, s.total_output_tokens, s.task_completed, s.error_patterns, s.metadata->>'tool_use_id',
       s.metadata->>'prompt', s.metadata->>'error_tracked'
FROM unnest(%(ids)s::uuid[]) AS r(id) CROSS JOIN LATERAL (
    SELECT * FROM cc_spans WHERE run_id = r.id AND kind = 'agent' ORDER BY start_time LIMIT %(limit)s) s
ORDER BY s.start_time LIMIT %(limit)s"""
AGENT_SPANS_LIMIT = 20000
#: Delegation tree (/api/runs/{id}/delegation, /plan): at most this many runs of a family, this many levels.
DELEGATION_NODE_CAP = 500
REDACTED_NOTE = ("sub-agents attributed to another workspace, left out together with their subtrees "
                 "(each cut counted once; runs below a cut are not counted)")
#: Quiet runs (/api/runs/stale): root runs with an open span (a run, agent or tool span with no end) whose family has had no
#: usage row and no span activity for N minutes. The reaper closes a span idle for 30 minutes, so the list empties itself.
#: Statement timeout of the heavy planning and prompt-effectiveness reads (SET LOCAL, per read): a dashboard poll never holds the
#: database longer; a read that hits it answers "unavailable" with its reason, never a 500.
READ_TIMEOUT_MS = 10_000
READ_TIMEOUT_REASON = ("this read took longer than the dashboard allows (10 s) and was stopped; narrow the window or "
                       "client filter and try again")


def _timeboxed(empty):
    """Decorator: the method's database work runs under READ_TIMEOUT_MS (the method calls `self._timebox(conn)` first); a
    cancelled statement returns `empty(*args, **kwargs)` merged with `available: False`, `timed_out: True` and the reason."""
    def wrap(fn):
        import functools

        @functools.wraps(fn)
        def inner(self, *a, **k):
            import psycopg
            try:
                return fn(self, *a, **k)
            except psycopg.errors.QueryCanceled:
                return {**empty(*a, **k), "available": False, "timed_out": True, "reason": READ_TIMEOUT_REASON}
        return inner
    return wrap


STALE_RUNS_LIMIT = 50
STALE_OPEN_WINDOW_H = 24
#: The longest threshold: the dashboard's reaper closes a span idle for 30 minutes (it runs inside the dashboard process only,
#: so with the dashboard stopped nothing is reaped), and a closed span drops the run off this list.
STALE_MAX_MINUTES = 25
STALE_NOTE = ("no activity for {n} min. The proxy sees requests, not process exits, so it cannot tell a finished run from "
              "one that stopped; an embedded run reports its own end. This is a quiet-run signal, not a verdict. A span "
              "idle for 30 minutes is closed by the dashboard's reaper (only while the dashboard runs), so a run leaves "
              "this list by then; the longest threshold is 25 minutes.")
_TOOL_NAME_OK = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_MODEL_NAME_OK = re.compile(r"[A-Za-z0-9_.:/@\[\]-]{1,80}")


def _activity_parts(foreign_guard: bool) -> tuple:
    """(ok_f, lateral): the shared pieces of the quiet-run and running-now reads. `ok_f` keeps a span or usage row of a
    run attributed to another workspace than the caller's (%(stale_ws)s) out of a family (shared mode; "" otherwise);
    `lateral` computes a.last_at (latest usage row or span start/end of the family, else the run's start) and a.tool
    (the name of the newest open tool span) for the root r."""
    ok = (" AND NOT EXISTS (SELECT 1 FROM cc_run_workspaces w WHERE w.run_id = x.run_id AND w.workspace_id <> %(stale_ws)s)"
          if foreign_guard else "")
    fam = f"(SELECT x.run_id FROM cc_runs x WHERE (x.run_id = r.run_id OR x.parent_run_id = r.run_id){ok})"
    lateral = f"""CROSS JOIN LATERAL (SELECT
    COALESCE(GREATEST((SELECT MAX(u.created_at) FROM cc_llm_usage u WHERE u.run_id IN {fam}),
                      (SELECT MAX(GREATEST(sp.start_time, COALESCE(sp.end_time, sp.start_time))) FROM cc_spans sp
                       WHERE sp.run_id IN {fam})), r.started_at) AS last_at,
    (SELECT sp.name FROM cc_spans sp WHERE sp.run_id IN {fam} AND sp.kind = 'tool' AND sp.end_time IS NULL
     ORDER BY sp.start_time DESC LIMIT 1) AS tool) a"""
    return ok.replace("x.run_id", "f.run_id"), lateral


def _stale_sql(foreign_guard: bool) -> str:
    """STALE_RUNS_SQL. `foreign_guard` (shared mode): the family subqueries leave out a run attributed to another
    workspace than the caller's (%(stale_ws)s), so no foreign child's span, usage or tool name reaches the answer."""
    ok_f, lateral = _activity_parts(foreign_guard)
    return f"""WITH open AS (
    SELECT DISTINCT COALESCE(f.parent_run_id, f.run_id) AS root
    FROM cc_spans s JOIN cc_runs f ON f.run_id = s.run_id
    WHERE s.end_time IS NULL AND s.run_id IS NOT NULL AND s.start_time >= %(open_since)s{ok_f})
SELECT r.run_id, r.client, a.last_at, a.tool
FROM cc_runs r JOIN open o ON o.root = r.run_id
{lateral}
WHERE r.parent_run_id IS NULL AND a.last_at < %(cutoff)s"""


#: Running now (/api/runs/running): the inverse of the quiet-run list. A root run is running when its family has a usage
#: row within the last RUNNING_MINUTES minutes, or an open span (started inside the reaper's 30-minute idle horizon) and
#: any activity within them. The proxy cannot see a run's true state, so this is a recent-activity signal, not a verdict.
RUNNING_MINUTES = 2
RUNNING_LIST_LIMIT = 20
RUNNING_OPEN_SPAN_MAX_MIN = 30
RUNNING_NOTE = ("running = activity (a model call, a started or finished span, an open tool call) in the last {n} min. "
                "The proxy sees requests, not process exits, so it cannot see a run's true state. Cost is an estimate "
                "from the price table; '-' = not recorded.")


def _running_sql(foreign_guard: bool) -> str:
    """RUNNING_RUNS_SQL: candidate roots (an open span, or a usage row in the window) whose latest activity is inside
    the window; COUNT(*) OVER () is the true number before the LIMIT. Same foreign-workspace guard as _stale_sql."""
    ok_f, lateral = _activity_parts(foreign_guard)
    return f"""WITH open AS (
    SELECT DISTINCT COALESCE(f.parent_run_id, f.run_id) AS root
    FROM cc_spans s JOIN cc_runs f ON f.run_id = s.run_id
    WHERE s.end_time IS NULL AND s.run_id IS NOT NULL AND s.start_time >= %(open_since)s{ok_f}),
recent AS (
    SELECT DISTINCT COALESCE(f.parent_run_id, f.run_id) AS root
    FROM cc_llm_usage u JOIN cc_runs f ON f.run_id = u.run_id
    WHERE u.created_at >= %(cutoff)s{ok_f}),
cand AS (SELECT root FROM open UNION SELECT root FROM recent)
SELECT r.run_id, r.client, r.started_at, a.last_at, a.tool, COUNT(*) OVER ()
FROM cc_runs r JOIN cand o ON o.root = r.run_id
{lateral}
WHERE r.parent_run_id IS NULL AND a.last_at >= %(cutoff)s"""


def _runs_ops_empty(view: str) -> dict:
    """The timeboxed fallback of /api/runs/ops: nothing listed, counts zero (never a stand-in number)."""
    from context_compiler.dashboard import runs_ops
    return runs_ops.empty(view)


#: Per listed root and model: the family's calls and token sums, and the newest call (cost is priced in Python, so the
#: figure follows the price table). A foreign-workspace child is left out in shared mode.
RUNNING_USAGE_SQL = """SELECT COALESCE(x.parent_run_id, x.run_id) AS root, u.model, COUNT(*), COALESCE(SUM(u.input_tokens), 0),
       COALESCE(SUM(u.cache_read_tokens), 0), COALESCE(SUM(u.cache_write_tokens), 0),
       COALESCE(SUM(u.cache_write_1h_tokens), 0), COALESCE(SUM(u.output_tokens), 0), MAX(u.created_at)
FROM cc_llm_usage u JOIN cc_runs x ON x.run_id = u.run_id
WHERE (x.run_id = ANY(%(ids)s::uuid[]) OR x.parent_run_id = ANY(%(ids)s::uuid[])){guard}
GROUP BY 1, 2"""


DELEGATION_MAX_DEPTH = 64
#: /api/delegation/summary: the newest root runs of the window, and the runs of their families read in all.
DELEGATION_SUMMARY_ROOTS = 2000
DELEGATION_SUMMARY_NODES = 20000
#: The time-use fields shown per delegation node (core.time_use of the run's own calls and tools).
DELEGATION_TIME_KEYS = ("wall_ms", "model_ms", "tool_ms", "idle_ms", "running")
#: Plan reads: snapshot rows and usage rows (for calls / cost so far) of one family.
PLAN_SNAPSHOT_ROWS = 20000
PLAN_USAGE_ROWS = 50000
#: Prompt effectiveness (/api/prompt-effectiveness): the newest root runs of the window, and the family runs read.
PROMPT_EFFECT_ROOTS = 2000
PROMPT_EFFECT_NODES = 20000
#: The M6 sentence every prompt-effectiveness answer carries (the composite is never shown without its components).
PROMPT_HONESTY = "The proxy cannot see whether you were satisfied; these are cost and rework signals only."
PROMPT_COMPONENTS = ("cost_usd", "model_calls", "turns", "wall_ms", "idle_ms", "tool_errors", "repeated_tool_calls",
                     "retried_turns", "cache_miss_usd", "subagents", "redone_subagents", "next_human_gap_s",
                     "rework_suspected", "asked_first")
#: The root runs' turns: the run span of each turn (start, span id, the prompt_kind label; never the prompt text).
PROMPT_TURNS_SQL = """SELECT run_id, turn_seq, MIN(start_time), (array_agg(span_id ORDER BY start_time))[1],
       COALESCE(MAX(metadata->>'prompt_kind'), '')
FROM cc_spans WHERE run_id = ANY(%(ids)s::uuid[]) AND kind = 'run' AND turn_seq IS NOT NULL GROUP BY run_id, turn_seq"""
#: First and last model call of each (run, turn).
PROMPT_TURN_CALLS_SQL = """SELECT run_id, COALESCE(turn_seq, 0), MIN(created_at), MAX(created_at)
FROM cc_llm_usage WHERE run_id = ANY(%(ids)s::uuid[]) GROUP BY 1, 2"""
#: Per (run, turn) over the tool spans: failed calls with a recorded status, and repeats (calls beyond the first of
#: the same tool and command head; a call with no command head is never counted as a repeat). {head} is the
#: command_head expression, or '' on a database without the column.
PROMPT_TURN_TOOLS_SQL = """SELECT run_id, COALESCE(turn_seq, 0),
       COUNT(*) FILTER (WHERE failed AND tracked),
       GREATEST(COUNT(*) FILTER (WHERE head <> '') - COUNT(DISTINCT name || chr(31) || head) FILTER (WHERE head <> ''), 0)
FROM (SELECT run_id, turn_seq, COALESCE(NULLIF(name, ''), 'tool') AS name, {head} AS head,
             (task_completed IS FALSE OR COALESCE(cardinality(error_patterns), 0) > 0) AS failed,
             end_time IS NOT NULL AND (task_completed IS NOT NULL OR (metadata->>'error_tracked' = 'true') IS TRUE)
                 AS tracked
      FROM cc_spans WHERE run_id = ANY(%(ids)s::uuid[]) AND kind = 'tool') t GROUP BY 1, 2"""
#: Turns with a retried request (the proxy's usage_record trace flag).
PROMPT_TURN_RETRY_SQL = """SELECT run_id, COALESCE(turn_seq, 0) FROM cc_trace_steps
WHERE run_id = ANY(%(ids)s::uuid[]) AND component = 'usage_record' AND detail->>'retry' = 'true' GROUP BY 1, 2"""
#: Turn run spans where ask-first actually asked.
PROMPT_ASKED_SQL = """SELECT DISTINCT span_id FROM cc_ask_first_events
WHERE run_id = ANY(%(runs)s::uuid[]) AND span_id = ANY(%(ids)s::uuid[]) AND action = 'asked'"""
#: Clarity score of each turn's human prompt (cc_prompt_usage -> cc_prompt_scores); the text is never read.
PROMPT_SCORES_SQL = """SELECT u.run_id, u.turn_seq, MIN(s.score) FROM cc_prompt_usage u
JOIN cc_prompt_scores s ON s.hash = u.hash AND s.dimension = 'clarity' AND s.score IS NOT NULL
WHERE u.run_id = ANY(%(ids)s::uuid[]) AND u.kind = 'user' AND u.turn_seq > 0 GROUP BY 1, 2"""
#: Per-run truth of the plan recorder (the proxy writes cc_plan_snapshots, deploy-gated). A run counts as RECORDED when
#: it has snapshot rows, or when it started at or after the recorder's first row (`_plan_recorder_start`): such a run was
#: watched, so no rows then means it made no plan. A run that started before the first row predates capture: it keeps
#: "not recorded" and never gets the no_plan finding. Before any row exists no run is recorded.
#: Per run of a family, over ALL its tool spans (idx_spans_run per run id; no row cap): calls, calls with a known
#: error status, errored calls among those, latest activity, start of the latest open call, and the status of the
#: latest-started call (run_timeline._span_event's rule: open / error / ok / unknown).
AGENT_TOOL_STATS_SQL = """SELECT r.id, a.calls, a.tracked, a.errors, a.last_at, a.open_start,
       CASE WHEN l.span_id IS NULL THEN NULL WHEN l.end_time IS NULL THEN 'open'
            WHEN l.task_completed IS FALSE OR COALESCE(cardinality(l.error_patterns), 0) > 0 THEN 'error'
            WHEN l.task_completed IS NOT NULL OR (l.metadata->>'error_tracked' = 'true') IS TRUE THEN 'ok'
            ELSE 'unknown' END
FROM unnest(%(ids)s::uuid[]) AS r(id)
CROSS JOIN LATERAL (
    SELECT COUNT(*) AS calls,
           COUNT(*) FILTER (WHERE end_time IS NOT NULL AND (task_completed IS NOT NULL
               OR COALESCE(cardinality(error_patterns), 0) > 0 OR (metadata->>'error_tracked' = 'true') IS TRUE)) AS tracked,
           COUNT(*) FILTER (WHERE end_time IS NOT NULL AND (task_completed IS FALSE
               OR COALESCE(cardinality(error_patterns), 0) > 0)) AS errors,
           MAX(COALESCE(end_time, start_time)) AS last_at,
           MAX(start_time) FILTER (WHERE end_time IS NULL) AS open_start
    FROM cc_spans WHERE run_id = r.id AND kind = 'tool') a
LEFT JOIN LATERAL (
    SELECT span_id, end_time, task_completed, error_patterns, metadata FROM cc_spans
    WHERE run_id = r.id AND kind = 'tool' ORDER BY start_time DESC LIMIT 1) l ON TRUE"""
#: Rows the Advisor reads per source (usage / trace rows); at the cap the analysis is `partial`.
ADVISOR_ROWS = 20000
#: Per-run Advisor analyses kept in memory, each valid while its run family's cc_runs rows are unchanged.
ADVISOR_CACHE_MAX = 256
#: ...and for at most this long (prompt scores and tool spans can land after the cc_runs row stops changing).
ADVISOR_CACHE_TTL_S = 300.0
#: Proxy restarts the Advisor reads for a run's time window.
ADVISOR_RESTARTS_LIMIT = 1000
#: advisor_note actions that fired (enforced) in a run family: the note text is in the firing's actions.
ADVISOR_RULE_NOTES_SQL = """SELECT f.rule_id, COALESCE(NULLIF(r.rule->>'name', ''), f.rule_id), f.actions, f.created_at,
       f.request_id, f.run_id
FROM cc_rule_firings f LEFT JOIN cc_rules r ON r.id = f.rule_id
WHERE f.root_run_id = ANY(%(ids)s::uuid[]) AND f.mode = 'enforce'
  AND f.actions @> '[{"action": "advisor_note"}]'::jsonb
ORDER BY f.id DESC LIMIT 200"""
#: Tool names and call counts per run of a family (idx_spans_run per run id), at most 100 names per run.
ADVISOR_TOOL_NAMES_SQL = """SELECT r.id, s.name, s.n FROM unnest(%(ids)s::uuid[]) AS r(id) CROSS JOIN LATERAL (
    SELECT COALESCE(NULLIF(name, ''), 'tool') AS name, COUNT(*) AS n FROM cc_spans
    WHERE run_id = r.id AND kind = 'tool' GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 100) s"""
#: Usage rows of a run family with their proxy conversation (the usage row's span), per run id on idx_llm_usage_run;
#: the span is a primary-key lookup. Rows without a request id (older data) are included.
ADVISOR_USAGE_SQL = """SELECT u.request_id, u.run_id, u.turn_seq, u.created_at, u.model, u.input_tokens,
       u.cache_read_tokens, u.cache_write_tokens, u.cache_write_1h_tokens, u.output_tokens,
       (SELECT s.conversation_id FROM cc_spans s WHERE s.span_id = u.span_id)
FROM unnest(%(ids)s::uuid[]) AS r(id) CROSS JOIN LATERAL (
    SELECT * FROM cc_llm_usage WHERE run_id = r.id ORDER BY created_at LIMIT %(limit)s) u
LIMIT %(limit)s"""
#: Rule 5 times only tool spans with a turn: older spans (no turn) carry times that are not per call (many share
#: one start time and last hours). Same columns as HEALTH_TOOL_STATS_SQL / HEALTH_SLOWEST_SQL.
_TURNLESS = "FROM cc_spans WHERE run_id = r.id AND kind = 'tool'"
ADVISOR_TOOL_STATS_SQL = HEALTH_TOOL_STATS_SQL.replace(_TURNLESS + ")", _TURNLESS + " AND turn_seq IS NOT NULL)")
ADVISOR_SLOWEST_SQL = HEALTH_SLOWEST_SQL.replace(_TURNLESS + " AND end_time IS NOT NULL)",
                                                 _TURNLESS + " AND end_time IS NOT NULL AND turn_seq IS NOT NULL)")
assert ADVISOR_TOOL_STATS_SQL != HEALTH_TOOL_STATS_SQL and ADVISOR_SLOWEST_SQL != HEALTH_SLOWEST_SQL
#: Per tool name and command head (a shell tool's allow-listed head, "" when none) over a run family's timed tool spans:
#: (name, command_head, calls, p50 ms, p95 ms, errors). Same turn and error rules as ADVISOR_TOOL_STATS_SQL; only
#: spans with a recorded head are listed, so the generic per-tool row is unchanged.
ADVISOR_TOOL_HEAD_STATS_SQL = """SELECT s.name, s.head, COUNT(*),
       percentile_cont(0.5) WITHIN GROUP (ORDER BY s.ms), percentile_cont(0.95) WITHIN GROUP (ORDER BY s.ms),
       COUNT(*) FILTER (WHERE s.failed AND s.tracked)
FROM unnest(%(ids)s::uuid[]) AS r(id) CROSS JOIN LATERAL (
    SELECT COALESCE(NULLIF(name, ''), 'tool') AS name, command_head AS head,
           EXTRACT(EPOCH FROM (end_time - start_time)) * 1000 AS ms,
           (task_completed IS FALSE OR COALESCE(cardinality(error_patterns), 0) > 0) AS failed,
           end_time IS NOT NULL AND (task_completed IS NOT NULL OR (metadata->>'error_tracked' = 'true') IS TRUE)
               AS tracked
    FROM cc_spans WHERE run_id = r.id AND kind = 'tool' AND turn_seq IS NOT NULL AND command_head IS NOT NULL
      AND end_time IS NOT NULL) s
GROUP BY s.name, s.head ORDER BY s.name, s.head LIMIT 500"""
ADVISOR_UNTIMED_TOOLS_SQL = """SELECT COALESCE(SUM(n), 0) FROM unnest(%(ids)s::uuid[]) AS r(id) CROSS JOIN LATERAL (
    SELECT COUNT(*) AS n FROM cc_spans WHERE run_id = r.id AND kind = 'tool' AND turn_seq IS NULL) s"""
#: Each turn's human prompt of the run (prompt scoring's 'user' part): hash and text, first seen per turn
#: (idx_prompt_usage_run; the text is a primary-key lookup).
ADVISOR_PROMPTS_SQL = """SELECT DISTINCT ON (u.turn_seq) u.turn_seq, u.hash,
       (SELECT LEFT(v.text, 2000) FROM cc_prompt_versions v WHERE v.hash = u.hash)
FROM cc_prompt_usage u
WHERE u.run_id = %(id)s::uuid AND u.kind = 'user' AND u.turn_seq > 0
ORDER BY u.turn_seq, u.last_used LIMIT %(limit)s"""
#: Clarity scores and findings of those prompts (primary key hash, dimension).
ADVISOR_SCORES_SQL = """SELECT hash, score, findings FROM cc_prompt_scores
WHERE hash = ANY(%(hashes)s) AND dimension = 'clarity'"""
ADVISOR_ACTIONS_SQL = """SELECT finding_key, rule, discriminator, applied_at, run_id, note FROM cc_advisor_actions
ORDER BY applied_at DESC LIMIT 500"""
ADVISOR_ACTION_UPSERT_SQL = """INSERT INTO cc_advisor_actions (finding_key, rule, discriminator, run_id, note)
VALUES (%s, %s, %s, %s::uuid, %s)
ON CONFLICT (finding_key) DO UPDATE SET note = COALESCE(NULLIF(EXCLUDED.note, ''), cc_advisor_actions.note),
run_id = COALESCE(EXCLUDED.run_id, cc_advisor_actions.run_id)"""
#: Largest POST /api/advisor/actions body (a key of <= 200 chars and a note of <= 500 fit with room to spare).
ADVISOR_ACTION_MAX_BODY = 8192

#: Overview "Top fixes": top-level runs started in the last ADVISOR_SCAN_DAYS (idx_runs_started), newest first.
ADVISOR_SCAN_DAYS = 30
ADVISOR_SCAN_LIMIT = 50
ADVISOR_SCAN_BUDGET_S = 20.0
ADVISOR_SCAN_TTL_S = 300
#: A failed scan is cached this long; a request waits this long for a scan already in flight.
ADVISOR_SCAN_FAIL_TTL_S = 30
ADVISOR_SCAN_WAIT_S = 30.0
#: The last good scan is served (stale: true) while a refresh fails or is in flight, up to this age.
ADVISOR_SCAN_STALE_MAX_S = 1800
ADVISOR_SCAN_SQL = """SELECT run_id, title, started_at FROM cc_runs
WHERE parent_run_id IS NULL AND started_at >= %(since)s ORDER BY started_at DESC LIMIT %(limit)s"""


def _advisor_window(family, now=None):
    """(first start, last end) of a run family for proxy-restart lookup; an open run (no ended_at) reaches now.
    None when no row has a start time."""
    from datetime import datetime, timezone
    i_s, i_e = _RUN_KEYS.index("started_at"), _RUN_KEYS.index("ended_at")
    starts = [r[i_s] for r in family if r[i_s] is not None]
    if not starts:
        return None
    if any(r[i_e] is None for r in family if r[i_s] is not None):
        return min(starts), now or datetime.now(timezone.utc)
    return min(starts), max(r[i_e] for r in family if r[i_s] is not None)


def _advisor_requests(requests: list, usage_rows: list):
    """(requests with each one's proxy `conversation`, plus the usage rows that have no request id as requests
    of their own; how many of those; whether the usage read hit its cap), in time order."""
    from context_compiler.llm_usage import cost_of
    conv = {}
    extra = []
    for rid, run_id, turn, ts, model, inp, cr, cw, cw1h, out, conversation in usage_rows:
        if rid is not None:
            conv[str(rid)] = conversation or ""
            continue
        inp, cr, cw, cw1h, out = (int(x or 0) for x in (inp, cr, cw, cw1h, out))
        extra.append({"request_id": None, "run_id": str(run_id) if run_id else None, "turn_seq": turn,
                      "created_at": ts.isoformat(), "model": model or "", "traced": False, "has_usage": True,
                      "input_tokens": inp, "cache_read_tokens": cr, "cache_write_tokens": cw,
                      "cache_write_1h_tokens": cw1h, "output_tokens": out,
                      "cost_usd": _usd_or_none(model, inp, out, cr, cw, cw1h),
                      "retry": False, "conversation": conversation or ""})
    out_reqs = [{**r, "conversation": conv.get(r["request_id"], "")} for r in requests] + extra
    out_reqs.sort(key=lambda r: r["created_at"])
    return out_reqs, len(extra), len(usage_rows) >= ADVISOR_ROWS


def _family_sig(family) -> tuple:
    """What invalidates a cached Advisor analysis: any request or new child changes it."""
    i_end, i_req = _RUN_KEYS.index("ended_at"), _RUN_KEYS.index("requests")
    return (len(family), max((r[i_end] for r in family if r[i_end] is not None), default=None),
            sum(int(r[i_req] or 0) for r in family))


#: The run's first legacy run span (the classic Agent Run page's entry point), on idx_spans_run.
RUN_CLASSIC_SPAN_SQL = """SELECT span_id FROM cc_spans WHERE run_id = %(id)s::uuid AND kind = 'run'
ORDER BY start_time LIMIT 1"""
#: Each turn's human prompt (prompt scoring's 'user' part), first seen per turn, for turn titles.
#: Driven by cc_prompt_usage (idx_prompt_usage_run); the text is a per-row primary-key lookup.
TIMELINE_PROMPTS_SQL = """SELECT DISTINCT ON (u.turn_seq) u.turn_seq,
       (SELECT v.text FROM cc_prompt_versions v WHERE v.hash = u.hash)
FROM cc_prompt_usage u
WHERE u.run_id = %(id)s::uuid AND u.kind = 'user' AND u.turn_seq > 0
ORDER BY u.turn_seq DESC, u.last_used LIMIT %(limit)s"""
#: Rows each timeline source reads at most (the builder caps the merged events at TIMELINE_EVENTS).
TIMELINE_ROWS = 5000
#: Guard events listed in the drill-down (the counts are full, from SQL).
WARNINGS_ROWS = 1000
#: Per trace component over the family, every component that warned or blocked (guard components included): distinct
#: requests overall, and with a warned / blocked step. Full counts, not limited.
WARNING_GROUPS_SQL = """SELECT component, COUNT(DISTINCT request_id),
       COUNT(DISTINCT request_id) FILTER (WHERE action = 'warned'),
       COUNT(DISTINCT request_id) FILTER (WHERE action = 'blocked')
FROM cc_trace_steps WHERE run_id = ANY(%(ids)s::uuid[]) AND action IN ('warned', 'blocked')
GROUP BY component ORDER BY 2 DESC, component"""
#: What the cc_runs warned + blocked counters count, from the trace: distinct (request, action) over the components
#: runs.run_delta counts (guard and observe-only steps are not safety warnings there).
WARNING_MATCHED_SQL = """SELECT COUNT(*) FROM (SELECT DISTINCT request_id, action FROM cc_trace_steps
WHERE run_id = ANY(%(ids)s::uuid[]) AND action IN ('warned', 'blocked') AND NOT (component = ANY(%(skip)s::text[]))) x"""
#: One page of a component's requests, newest first: (request_id, turn_seq, run_id, first step time, actions).
WARNING_ITEMS_SQL = """SELECT request_id, MAX(turn_seq), run_id, MIN(created_at), ARRAY_AGG(DISTINCT action)
FROM cc_trace_steps WHERE run_id = ANY(%(ids)s::uuid[]) AND component = %(component)s AND action IN ('warned', 'blocked')
GROUP BY request_id, run_id ORDER BY MIN(created_at) DESC, request_id OFFSET %(offset)s LIMIT %(limit)s"""
#: Turn of each request (a firing carries only its request id).
REQUEST_TURNS_SQL = "SELECT request_id, MAX(turn_seq) FROM cc_trace_steps WHERE request_id = ANY(%(rids)s::uuid[]) GROUP BY request_id"
#: A database without cc_rule_firings: the drill-down reads the old events alone (no rule version).
ALIAS_RUN_ROOT_EVENTS_FALLBACK = """SELECT created_at, run_id, root_run_id, request_id::text, kind, action, message, usd, 0
FROM cc_guard_events WHERE root_run_id = %(root)s::uuid ORDER BY created_at DESC LIMIT %(limit)s"""
ALIAS_RUN_ROOT_GROUPS_FALLBACK = """SELECT kind, 0, action, COUNT(*),
       COALESCE(CASE WHEN kind IN ('session_usd', 'builtin.session_usd', 'day_usd', 'builtin.day_usd') THEN MAX(usd) ELSE SUM(usd) END, 0)
FROM cc_guard_events WHERE root_run_id = %(root)s::uuid GROUP BY kind, action"""
RUN_AGGREGATE_ROWS = 20000  # newest own usage rows query_run reads for cache-miss causes (totals are uncapped)
#: Per turn of the family: first / last usage row and how many runs called the LLM in it (uncapped).
RUN_TURN_META_SQL = """SELECT COALESCE(turn_seq, 0), MIN(created_at), MAX(created_at), COUNT(DISTINCT run_id)
FROM cc_llm_usage WHERE run_id = ANY(%(ids)s::uuid[]) GROUP BY 1"""
#: After spend.flagged_cte: the newest `limit` flagged rows (time, model, tokens, miss).
RUN_OWN_CALLS_SQL = """SELECT m.created_at, m.model, m.inp, m.cr, m.cw, m.cw1h, m.out, m.miss FROM m
ORDER BY m.created_at DESC, m.id DESC LIMIT %(limit)s"""
CHILD_FIRST_TURN_SQL = ("SELECT run_id, MIN(turn_seq) FROM cc_llm_usage WHERE run_id = ANY(%(ids)s) "
                        "GROUP BY run_id")
#: Rows the run's request list reads at most (the newest ones).
RUN_REQUEST_ROWS = 5000
#: The pipeline graph and the click-through panel count a stage from these three statements only. {where} is
#: "" for every stage or "AND component = %(component)s" for one. A request is counted once however many steps it
#: has. $ per component sums only usd_saved of APPLIED steps (the blended-price estimate; a shadow/skipped step saved nothing); steps recorded before it existed carry no
#: estimate and add $0 (their list-price usd_uncached is deliberately not used: one price).
STAGE_STATS_SQL = """SELECT component, COUNT(DISTINCT request_id),
       COUNT(DISTINCT request_id) FILTER (WHERE action <> 'skipped'),
       COALESCE(SUM(tokens_before) FILTER (WHERE action = 'applied'), 0),
       COALESCE(SUM(tokens_after) FILTER (WHERE action = 'applied'), 0),
       COALESCE(SUM((detail->>'usd_saved')::float8) FILTER (WHERE action = 'applied'), 0),
       COUNT(DISTINCT request_id) FILTER (WHERE action IN ('applied', 'warned', 'blocked')),
       COUNT(DISTINCT request_id) FILTER (WHERE action = 'error')
FROM cc_trace_steps WHERE created_at >= %(since)s {where} GROUP BY component"""
STAGE_ACTIONS_SQL = """SELECT component, action, COUNT(DISTINCT request_id) FROM cc_trace_steps
WHERE created_at >= %(since)s {where} GROUP BY component, action"""
#: Top 5 decision texts per stage and action. Numbers in a text vary request to request ("spend $393.66 ..."), so
#: texts are grouped with digits masked and shown as their latest wording.
STAGE_DECISIONS_SQL = """SELECT component, action, text, n FROM (
  SELECT component, action, MAX(decision) AS text, COUNT(DISTINCT request_id) AS n,
         ROW_NUMBER() OVER (PARTITION BY component, action ORDER BY COUNT(DISTINCT request_id) DESC, MAX(decision)) AS rn
  FROM cc_trace_steps WHERE created_at >= %(since)s AND decision <> '' {where}
  GROUP BY component, action, regexp_replace(decision, '[0-9][0-9.,:]*', '#', 'g')) t
WHERE rn <= 5"""
_STAGE_TEXT_MAX = 160
#: Stages carried in another row's detail["stages"] (trace.SUB_STAGE_HOSTS): per stage and state, the requests and
#: the latest note (digits masked when grouping, like STAGE_DECISIONS_SQL). {where} filters on the stage key.
SUBSTAGE_SQL = """SELECT s.key, s.value->>'state', COUNT(DISTINCT t.request_id), MAX(s.value->>'note')
FROM cc_trace_steps t
CROSS JOIN LATERAL jsonb_each(CASE WHEN jsonb_typeof(t.detail->'stages') = 'object'
                                   THEN t.detail->'stages' ELSE '{{}}'::jsonb END) s
WHERE t.created_at >= %(since)s AND t.component IN ('provider_policy', 'response_scan', 'recording') {where}
GROUP BY s.key, s.value->>'state', regexp_replace(COALESCE(s.value->>'note', ''), '[0-9][0-9.,:]*', '#', 'g')"""


def _stage_row(r) -> dict:
    return {"component": r[0], "requests": r[1], "fired": r[2], "ran": r[2], "tokens_before": int(r[3]),
            "tokens_after": int(r[4]), "usd": float(r[5]), "acted": r[6], "errors": r[7]}


def _decision_row(r) -> dict:
    return {"component": r[0], "action": r[1], "text": (r[2] or "")[:_STAGE_TEXT_MAX], "requests": int(r[3])}


FIRED_SQL = """SELECT request_id, run_id, turn_seq, created_at, action FROM cc_trace_steps
WHERE component = %(component)s AND created_at >= %(since)s AND action = ANY(%(actions)s::text[]) {where}
ORDER BY created_at DESC LIMIT %(limit)s"""
#: The per-run predicate of a scoped pipeline graph (a run, a session or one agent's runs): one indexed range scan per run
#: id (idx_trace_steps_run), no per-span ancestry subquery. `{a}` is the table alias of the SUBSTAGE statement.
SCOPE_RUNS_WHERE = "AND {a}run_id = ANY(%(scope_ids)s::uuid[])"


def _spend_mod():
    from context_compiler import spend
    return spend


def _trust_labels():
    from context_compiler import trust_labels
    return trust_labels


RUN_STALE_S = 2 * 3600  # a run with no end written and no liveness answer counts as running this long after its start
TOOL_CALL_CAP = 100_000  # the tool-call count reads at most this many index rows


def _run_status(run: dict, active: Optional[bool] = None, now: Optional[_dt] = None) -> str:
    """One word for a run's state from its own fields (GET /api/runs/{id} `status`, the run page headline).
    `active`: the proxy's warm-session answer (True / False), None when unknown. A run with no end written is running
    while the proxy says its session is warm; with the proxy unread, only within RUN_STALE_S of its start; otherwise
    "no end recorded" (never "running" forever). Then blocked, completed with errors, completed."""
    if active:
        return "running"
    if not run.get("ended_at"):
        if active is False:
            return "no end recorded"
        try:
            st = _dt.fromisoformat(str(run.get("started_at")))
            st = st if st.tzinfo else st.replace(tzinfo=_tz.utc)
            age = ((now or _dt.now(_tz.utc)) - st).total_seconds()
        except (TypeError, ValueError):
            return "no end recorded"
        return "running" if age <= RUN_STALE_S else "no end recorded"
    if int(run.get("blocked") or 0) > 0:
        return "blocked"
    if int(run.get("errors") or 0) > 0:
        return "completed with errors"
    return "completed"


def _with_live_status(d: Any) -> Any:
    """Run detail: re-derive `status` with the proxy's warm-session answer (the liveness the Runs list shows)."""
    if not isinstance(d, dict) or not isinstance(d.get("run"), dict):
        return d
    from context_compiler.run_active import attach_active
    run = d["run"]
    try:
        ok = attach_active([run], _proxy_status()) == "ok"
    except Exception:
        ok = False
    run["status"] = _run_status(run, active=bool(run.get("active")) if ok else None)
    return d


FAMILY_TOOL_CALLS_SQL = ("SELECT count(*) FROM (SELECT 1 FROM cc_spans WHERE run_id = ANY(%(ids)s::uuid[]) "
                         "AND kind = 'tool' LIMIT %(cap)s) t")


def _family_tool_calls(conn, ids: list) -> Optional[int]:
    """Tool calls of a run family (`total_tool_calls`): one capped read on idx_spans_run (at most TOOL_CALL_CAP rows).
    In its own savepoint, so a failure undoes only this read (reads before or after it are unaffected). None when
    unreadable (no cc_spans, no grant), so the page leaves the count out instead of showing 0."""
    try:
        conn.execute("SAVEPOINT cc_tool_calls")
    except Exception:
        return None
    try:
        row = conn.execute(FAMILY_TOOL_CALLS_SQL, {"ids": list(ids), "cap": TOOL_CALL_CAP}).fetchone()
    except Exception:
        logger.debug("tool call count unreadable", exc_info=True)
        try:
            conn.execute("ROLLBACK TO SAVEPOINT cc_tool_calls")
        except Exception:
            pass
        return None
    conn.execute("RELEASE SAVEPOINT cc_tool_calls")
    return int(row[0] or 0) if row else 0


FAMILY_TOOL_KINDS_SQL = """SELECT run_id::text, COALESCE(turn_seq, 0), COALESCE(NULLIF(name, ''), 'tool'), COUNT(*),
                                  COUNT(*) FILTER (WHERE task_completed IS FALSE)
                           FROM cc_spans WHERE run_id = ANY(%(ids)s::uuid[]) AND kind = 'tool'
                           GROUP BY 1, 2, 3 ORDER BY 1, 2, 4 DESC LIMIT %(cap)s"""


def _family_tool_kinds(conn, ids: list) -> list:
    """Tool calls of a run family counted per run, turn and tool name (Bash, Read, ...): [{run_id, turn, name, count, failed}] (failed: the tool returned an error).
    Own savepoint like _family_tool_calls; [] when unreadable."""
    try:
        conn.execute("SAVEPOINT cc_tool_kinds")
    except Exception:
        return []
    try:
        rows = conn.execute(FAMILY_TOOL_KINDS_SQL, {"ids": list(ids), "cap": 6000}).fetchall()
    except Exception:
        logger.debug("tool kinds unreadable", exc_info=True)
        try:
            conn.execute("ROLLBACK TO SAVEPOINT cc_tool_kinds")
        except Exception:
            pass
        return []
    conn.execute("RELEASE SAVEPOINT cc_tool_kinds")
    return [{"run_id": r[0], "turn": int(r[1] or 0), "name": r[2], "count": int(r[3] or 0), "failed": int(r[4] or 0)} for r in rows]


def _family_human_asks(conn, ids: list) -> list:
    """Where an agent asked a person (the question tool and plan approval) in a run family: [{run_id, turn, name, at,
    failed, wait_s}], oldest first, at most 500. `wait_s` is the time until the run's next model request (about how long the
    agent waited for the person; None when there was no later request). Own savepoint; [] when unreadable."""
    try:
        conn.execute("SAVEPOINT cc_human_asks")
    except Exception:
        return []
    try:
        rows = conn.execute("""SELECT s.run_id::text, COALESCE(s.turn_seq, 0), s.name, s.start_time, s.task_completed IS FALSE,
                                      EXTRACT(EPOCH FROM ((SELECT MIN(u.created_at) FROM cc_llm_usage u
                                                           WHERE u.run_id = s.run_id AND u.created_at > s.start_time) - s.start_time))
                               FROM cc_spans s WHERE s.run_id = ANY(%(ids)s::uuid[]) AND s.kind = 'tool'
                                 AND s.name IN ('AskUserQuestion', 'ExitPlanMode')
                               ORDER BY s.start_time LIMIT 500""", {"ids": list(ids)}).fetchall()
    except Exception:
        logger.debug("human asks unreadable", exc_info=True)
        try:
            conn.execute("ROLLBACK TO SAVEPOINT cc_human_asks")
        except Exception:
            pass
        return []
    conn.execute("RELEASE SAVEPOINT cc_human_asks")
    return [{"run_id": r[0], "turn": int(r[1] or 0), "name": r[2], "at": r[3].isoformat() if r[3] else None, "failed": bool(r[4]),
             "wait_s": round(float(r[5]), 1) if r[5] is not None else None}
            for r in rows]


def _run_dict(row) -> dict:
    """A cc_runs row as a dict. A dict after the cc_runs columns (_with_spend) overrides the stored, write-time
    cost / miss / token columns with the values computed from the run's usage rows (context_compiler.spend)."""
    d = dict(zip(_RUN_KEYS, row))
    extra = row[len(_RUN_KEYS)] if len(row) > len(_RUN_KEYS) and isinstance(row[len(_RUN_KEYS)], dict) else None
    if extra:
        d.update(extra)
    start, end = d["started_at"], d["ended_at"]
    d["duration_s"] = round((end - start).total_seconds(), 3) if start and end else 0.0
    for k in ("run_id", "parent_run_id"):
        d[k] = str(d[k]) if d[k] else None
    for k in ("started_at", "ended_at"):
        d[k] = d[k].isoformat() if d[k] else None
    for k in ("cost_usd", "miss_cost_usd", "compression_usd_saved"):
        d[k] = round(float(d[k] or 0.0), 6)
    for k in _RUN_INTS:
        d[k] = int(d[k] or 0)
    for k in ("agent_name", "agent_type", "origin_sender"):
        d[k] = d[k] if isinstance(d.get(k), str) else ""
    d["origin"] = d["origin"] if isinstance(d.get("origin"), str) and d["origin"] else "unknown"
    # path / origin_reason: None = not recorded (a run written before the labels existed); never filled in here
    d["path"] = d["path"] if d.get("path") in ("proxy", "embedded", "gateway", "hybrid") else None
    d["origin_reason"] = d["origin_reason"] if isinstance(d.get("origin_reason"), str) and d["origin_reason"] else None
    d["privacy_mode"] = d["privacy_mode"] if d.get("privacy_mode") in ("standard", "encrypted", "sealed") else "standard"
    d["ingest_trust"] = d.get("ingest_trust") if d.get("ingest_trust") in ("signed", "unsigned", "mixed") else None
    d["trust"] = _trust_labels().for_run(d)  # additive: how far each figure of this run can be trusted (Rust decides)
    return d


def request_compression(details) -> dict:
    """One request's compression totals from its trace rows' details: they ride on the usage_record row
    (else the compiler row) — see trace.TraceRecorder.rows. Zeros for requests traced before they existed."""
    for d in details or ():
        if isinstance(d, dict) and "compression_tokens_saved" in d:
            try:
                return {"tokens_saved": int(d.get("compression_tokens_saved") or 0),
                        "tokens_added": int(d.get("compression_tokens_added") or 0),
                        "usd_saved": round(float(d.get("compression_usd_saved") or 0.0), 6)}
            except (TypeError, ValueError):
                break
    return {"tokens_saved": 0, "tokens_added": 0, "usd_saved": 0.0}


def overview_compression(saved, added, usd, billed_input, approx_requests=0) -> dict:
    """Overview tile: tokens AQ's compression removed in the window, est. $ (blended input price), and
    pct_of_input = saved / (input actually sent incl. cache read/write + saved): the share of the
    uncompressed input that never reached the provider. approx_requests: requests whose savings the
    backfill estimated from older traces (the UI marks the figure as approximate when > 0)."""
    saved, added, billed = int(saved or 0), int(added or 0), int(billed_input or 0)
    whole = saved + billed
    return {"tokens_saved": saved, "tokens_added": added, "usd_saved": round(float(usd or 0.0), 6),
            "pct_of_input": round(saved / whole * 100, 1) if whole else 0.0,
            "approx_requests": int(approx_requests or 0)}


CONTENT_NOT_STORED = ("No stored text for this call. Content storage is off by default; set "
                      "CC_PROXY_STORE_CONTENT=1 on the proxy to keep redacted text.")
_CONTENT_TEXT_COLS = "packet_id, original_text, compressed_text, original_tokens, compressed_tokens, source_type, source_name"


class RedactionFailed(RuntimeError):
    """The Rust storage gate failed while rewriting stored rows; `done` rows were committed before it, the rest are
    unchanged."""

    def __init__(self, done: int = 0):
        super().__init__(f"redaction failed after {done} row(s) redacted; remaining rows unchanged")
        self.done = done


class RedactionDbError(RuntimeError):
    """A database error (lock timeout, missing column, ...) while rewriting stored rows; the rest are unchanged."""

    def __init__(self, cls: str, done: int = 0):
        super().__init__(f"database error: {cls}; remaining rows unchanged")
        self.cls, self.done = cls, done


def _content_view(r) -> dict:
    """A cc_content row (_CONTENT_TEXT_COLS + protection, restorable) for the dashboard. Rows written before content
    protection (protection NULL) may hold raw text: they are redacted here by the Rust storage gate, never returned
    raw."""
    original, compressed, protection, restorable = r[1] or "", r[2] or "", r[7], bool(r[8])
    if protection in ("encrypted", "sealed"):  # ciphertext / a hash view: the dashboard shows metadata only
        return {"original": "", "compressed": "", "original_tokens": r[3], "compressed_tokens": r[4],
                "source_type": r[5], "source_name": r[6], "protection": protection, "restorable": False,
                "withheld": True}
    if protection is None:
        from context_compiler.content_protect import protect_text
        original, compressed, protection, restorable = protect_text(original), protect_text(compressed), "legacy", False
    return {"original": original, "compressed": compressed, "original_tokens": r[3], "compressed_tokens": r[4],
            "source_type": r[5], "source_name": r[6], "protection": protection, "restorable": restorable}


def _vault_key_present() -> bool:
    return len(os.environ.get("CC_ENCRYPTION_KEY", "").strip()) == 64


def _proof_of(r, key: bool) -> dict:
    """One compliance row (packet_id, source_type, source_name, original, compressed, created_at, protection, restorable
    from cc_content, no text) as the Compliance page shows it."""
    return {
        "packet_id": str(r[0]),
        "source": f"{r[1]}/{r[2]}",
        "original_tokens": int(r[3]),
        "compressed_tokens": int(r[4]),
        "protection": r[6] or "legacy",
        "restorable": bool(r[7]) and r[6] == "tokenized" and key,
        "restore_note": _restore_note(r[6], bool(r[7]), key),
        "timestamp": r[5].isoformat() if r[5] else "",
    }


def _restore_note(protection, restorable: bool, key: bool) -> str:
    if protection == "tokenized" and restorable:
        return "restorable through the vault" if key else "set CC_ENCRYPTION_KEY on the dashboard to restore"
    if protection == "tokenized":
        return "a secret was redacted: not losslessly restorable"
    if protection == "redacted":
        return "stored redacted: the original is not kept"
    return "stored before redaction; shown redacted (cc-dashboard --redact-legacy-content rewrites it)"


def _bad(status: int, msg: str):
    """JSON error response with a fixed message."""
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=status, content={"error": msg})


#: How long a start-time eval / quality-alert DDL waits for a lock another session holds before it gives up (fail open).
EVAL_DDL_LOCK_TIMEOUT = "5s"

CLIENT_FILTER_UNAVAILABLE = "client filter unavailable: this dashboard's core is too old (rebuild context_compiler._core)"


def _core_fn(name: str, core=None):
    """A core function, or None when the core (an old build) lacks it."""
    if core is None:
        try:
            from context_compiler import _core as core
        except Exception:
            return None
    return getattr(core, name, None)


def parse_client_param(raw: str, core=None):
    """(error response | None, clients | None) of a `clients=` value, parsed and validated by the Rust core
    (`cc_rules::client_filter`). None = all clients (absent or blank; the default path never needs the core).
    An old core fails open for the default path and answers 503 only when a filter is given; a bad value is 422."""
    import json
    if not raw:
        return None, None
    fn = _core_fn("parse_clients", core)
    if fn is None:
        return _bad(503, CLIENT_FILTER_UNAVAILABLE), None
    d = json.loads(fn(raw))
    if "error" in d:
        return _bad(422, "clients: " + str(d["error"])), None
    return None, (None if d.get("all") else list(d["clients"]))


def client_sql(clients: list, col: str):
    """(SQL, params) keeping rows whose run (`col`, a run_id expression) belongs to one of `clients` (Decision 18:
    the join through run_id to cc_runs.client, idx_llm_usage_run; the names are bound as one text[], never formatted
    in). The empty client (the unknown one) also takes rows with no run and orphan rows (a run id with no cc_runs
    row), so the clients partition every row (S9). Names match exactly and case-sensitively."""
    no_run = f" OR NOT EXISTS (SELECT 1 FROM cc_runs cf2 WHERE cf2.run_id = {col})" if "" in clients else ""
    return (f"({col} IN (SELECT cf.run_id FROM cc_runs cf WHERE cf.client = ANY(%(cf_clients)s::text[])){no_run})",
            {"cf_clients": list(clients)})


def client_label(client: str, core=None):
    """The display label of a client (Rust `client_rows`), or None on an old core."""
    import json
    fn = _core_fn("client_rows", core)
    if fn is None:
        return None
    rows = json.loads(fn(json.dumps({"rows": [{"client": client, "runs": 1, "calls": 0}]})))
    return rows[0]["label"] if rows else None


def _can_view_content(request) -> bool:
    """Whether the signed-in principal may read stored text (the `content` permission): the what-if
    re-compression is shown only then."""
    from context_compiler.dashboard.auth import Role
    u = getattr(getattr(request, "state", None), "user", None) or {}
    return Role.has_permission(str(u.get("role") or ""), "content")


def _run_call(db, fn):
    """(result, None) or (None, error response): 503 with a fixed message when there is no DB or the query fails."""
    if not db:
        return None, _bad(503, "No database")
    try:
        return fn(), None
    except Exception as e:
        logger.warning("run query failed: %s", type(e).__name__)
        return None, _bad(503, "run query failed")


#: Largest body a guard write accepts (settings and stop requests are a few fields).
GUARD_MAX_BODY = 4096

#: Largest body a rules API write accepts (a rule with its conditions; a channel).
RULES_MAX_BODY = 65536
#: Window of the per-rule firing counts on GET /api/rules.
RULE_COUNT_DAYS = 7
def _acted(t: str = "") -> str:
    """An action of the firing took effect, as the engine's acted() (engine.rs) counts it for cooldowns: `done`, a
    throttle that waited (`wait <ms> ms`), queued for a slot (`queued`) or ran out of wait (`over: warn|block`);
    never `applied` (a replayed deferred block), `shadow`, `overridden`, `skipped: …` or `failed: …`."""
    return (f"EXISTS (SELECT 1 FROM jsonb_array_elements(CASE WHEN jsonb_typeof({t}actions) = 'array' "
            f"THEN {t}actions ELSE '[]'::jsonb END) a WHERE a->>'outcome' IN ('done', 'queued') "
            "OR a->>'outcome' LIKE 'wait %%' OR a->>'outcome' LIKE 'over: %%')")


#: Per rule over the window: fired (enforced, an action took effect: _acted) and would_fire (shadow firings).
RULE_COUNTS_SQL = f"""SELECT rule_id, COUNT(*) FILTER (WHERE mode = 'enforce' AND {_acted()}),
       COUNT(*) FILTER (WHERE mode = 'shadow')
FROM cc_rule_firings WHERE created_at >= %(since)s GROUP BY rule_id"""
#: Per rule: its latest fired firing ever (idx_rule_firings_rule, read backwards to the first match).
RULE_LAST_FIRED_SQL = f"""SELECT x.id, (SELECT f.created_at FROM cc_rule_firings f
        WHERE f.rule_id = x.id AND f.mode = 'enforce' AND {_acted("f.")} ORDER BY f.created_at DESC LIMIT 1)
FROM unnest(%(ids)s::text[]) AS x(id)"""
#: Per rule per UTC hour (GET /api/rules/activity): fired, would fire (shadow) and blocked counts. The Rust core buckets them.
RULE_ACTIVITY_SQL = f"""SELECT f.rule_id, floor(extract(epoch FROM f.created_at) / 3600)::bigint * 3600,
       COUNT(*) FILTER (WHERE f.mode = 'enforce' AND {_acted("f.")}),
       COUNT(*) FILTER (WHERE f.mode = 'shadow'),
       COUNT(*) FILTER (WHERE f.mode = 'enforce' AND EXISTS (SELECT 1 FROM jsonb_array_elements(CASE WHEN jsonb_typeof(f.actions) = 'array'
            THEN f.actions ELSE '[]'::jsonb END) b WHERE b->>'action' IN ('block', 'stop_session') AND b->>'outcome' IN ('done', 'over: block')))
FROM cc_rule_firings f WHERE f.created_at >= %(since)s AND f.rule_id = ANY(%(ids)s::text[]){{scope}}
GROUP BY 1, 2"""
#: Rule-firing analytics (GET /api/rules/analytics). `f` is the window and the one before it, `cur` the window;
#: `rr` is the root run (the run when it has none), NULL for a firing with no run. {scope} is the workspace run set
#: (shared mode) or nothing (local mode). Every count, share and change is computed here; rows name the runs behind them.
FA_BASE = """WITH f AS (
  SELECT f.id, f.created_at, f.rule_id, f.mode, f.trigger, f.actions, COALESCE(f.root_run_id, f.run_id) AS rr
  FROM cc_rule_firings f
  WHERE f.created_at >= %(prev_since)s AND (%(rule)s::text IS NULL OR f.rule_id = %(rule)s::text){scope}
), cur AS (SELECT * FROM f WHERE created_at >= %(since)s)
"""
FA_SCOPE = " AND COALESCE(f.root_run_id, f.run_id) IN ({run_set})"
#: A run / session scope (resolve_scope already kept only runs inside the caller's run set): the firings of those runs
#: and of the subagent runs under them. Firings with no run never match, so a scope has no unlinked firings.
FA_SCOPE_IDS = " AND (f.run_id = ANY(%(scope_ids)s::uuid[]) OR f.root_run_id = ANY(%(scope_ids)s::uuid[]))"
_FA_COLS = """COUNT(DISTINCT c.id), COUNT(DISTINCT c.id) FILTER (WHERE c.mode = 'enforce'),
       COUNT(DISTINCT c.id) FILTER (WHERE c.mode = 'shadow'),
       ROUND(100.0 * COUNT(DISTINCT c.id) / NULLIF((SELECT COUNT(*) FROM cur), 0), 1),
       COUNT(DISTINCT c.id) FILTER (WHERE c.rr IS NULL), COUNT(DISTINCT c.rr),
       (array_agg(DISTINCT c.rr) FILTER (WHERE c.rr IS NOT NULL))[1:50]"""
FA_TOTAL_SQL = """SELECT COUNT(*) FILTER (WHERE created_at >= %(since)s),
       COUNT(*) FILTER (WHERE created_at >= %(since)s AND mode = 'enforce'),
       COUNT(*) FILTER (WHERE created_at >= %(since)s AND mode = 'shadow'), COUNT(*) FILTER (WHERE created_at < %(since)s),
       COUNT(*) FILTER (WHERE created_at >= %(since)s AND rr IS NULL), COUNT(DISTINCT rr) FILTER (WHERE created_at >= %(since)s),
       (array_agg(DISTINCT rr) FILTER (WHERE created_at >= %(since)s AND rr IS NOT NULL))[1:50] FROM f"""
#: Per rule (window, count > 0), with the window before: previous, and the change in percent (NULL for no previous).
FA_RULES_SQL = """SELECT x.rule_id, COALESCE(NULLIF(r.rule->>'name', ''), x.rule_id), x.n, x.enf, x.sh, x.share, x.unlinked,
       x.runs, x.ids, x.prev, CASE WHEN x.prev > 0 THEN ROUND(100.0 * (x.n - x.prev) / x.prev, 1) END
FROM (SELECT c.rule_id, COUNT(*) FILTER (WHERE c.created_at >= %(since)s) AS n,
             COUNT(*) FILTER (WHERE c.created_at >= %(since)s AND c.mode = 'enforce') AS enf,
             COUNT(*) FILTER (WHERE c.created_at >= %(since)s AND c.mode = 'shadow') AS sh,
             ROUND(100.0 * COUNT(*) FILTER (WHERE c.created_at >= %(since)s) / NULLIF((SELECT COUNT(*) FROM cur), 0), 1) AS share,
             COUNT(*) FILTER (WHERE c.created_at >= %(since)s AND c.rr IS NULL) AS unlinked,
             COUNT(DISTINCT c.rr) FILTER (WHERE c.created_at >= %(since)s) AS runs,
             (array_agg(DISTINCT c.rr) FILTER (WHERE c.created_at >= %(since)s AND c.rr IS NOT NULL))[1:50] AS ids,
             COUNT(*) FILTER (WHERE c.created_at < %(since)s) AS prev
      FROM f c GROUP BY c.rule_id HAVING {having}) x
LEFT JOIN cc_rules r ON r.id = x.rule_id
ORDER BY x.n DESC, x.rule_id LIMIT %(limit)s"""
FA_RULES_TOP = "COUNT(*) FILTER (WHERE c.created_at >= %(since)s) > 0"
FA_RULES_SHADOW_ONLY = (FA_RULES_TOP + " AND COUNT(*) FILTER (WHERE c.created_at >= %(since)s AND c.mode = 'enforce') = 0")
FA_FIRED_RULES_SQL = "SELECT DISTINCT rule_id FROM cur"
_FA_GROUP = "SELECT {key}, " + _FA_COLS + " FROM cur c {joins} GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 25"
_FA_ACTIONS = ("LEFT JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(c.actions) = 'array' THEN c.actions "
               "ELSE '[]'::jsonb END) a ON TRUE")
FA_GROUPS = {
    "action": _FA_GROUP.format(key="COALESCE(NULLIF(a->>'action', ''), '(none recorded)')", joins=_FA_ACTIONS),
    "mode": _FA_GROUP.format(key="COALESCE(NULLIF(c.mode, ''), '(unrecorded)')", joins=""),
    "trigger": _FA_GROUP.format(key="COALESCE(NULLIF(c.trigger, ''), '(unrecorded)')", joins=""),
    "client": _FA_GROUP.format(key="CASE WHEN c.rr IS NULL THEN '(no run)' ELSE COALESCE(NULLIF(r.client, ''), '(unknown)') END",
                               joins="LEFT JOIN cc_runs r ON r.run_id = c.rr"),
    "model": _FA_GROUP.format(key="CASE WHEN c.rr IS NULL THEN '(no run)' ELSE COALESCE(NULLIF(r.model, ''), '(unknown)') END",
                              joins="LEFT JOIN cc_runs r ON r.run_id = c.rr"),
    "namespace": _FA_GROUP.format(key="CASE WHEN c.rr IS NULL THEN '(no run)' ELSE COALESCE(rn.namespace_id, 'ns_unassigned') END",
                                  joins="LEFT JOIN cc_run_namespaces rn ON rn.run_id = c.rr"),
}
FA_SERIES_SQL = """SELECT b.bucket, COALESCE(c.n, 0), COALESCE(c.enf, 0), COALESCE(c.sh, 0), COALESCE(c.unlinked, 0),
       COALESCE(c.runs, 0), c.ids
FROM generate_series(date_trunc(%(unit)s::text, %(since)s::timestamptz AT TIME ZONE 'UTC'),
                     date_trunc(%(unit)s::text, %(now)s::timestamptz AT TIME ZONE 'UTC'), %(step)s::interval) b(bucket)
LEFT JOIN (SELECT date_trunc(%(unit)s::text, created_at AT TIME ZONE 'UTC') AS bk, COUNT(*) AS n,
                  COUNT(*) FILTER (WHERE mode = 'enforce') AS enf, COUNT(*) FILTER (WHERE mode = 'shadow') AS sh,
                  COUNT(*) FILTER (WHERE rr IS NULL) AS unlinked, COUNT(DISTINCT rr) AS runs,
                  (array_agg(DISTINCT rr) FILTER (WHERE rr IS NOT NULL))[1:50] AS ids
           FROM cur GROUP BY 1) c ON c.bk = b.bucket
ORDER BY 1"""
FA_TOP_RUNS_SQL = """SELECT c.rr, COUNT(*), COUNT(*) FILTER (WHERE c.mode = 'enforce'), COUNT(*) FILTER (WHERE c.mode = 'shadow'),
       COALESCE(NULLIF(r.client, ''), '(unknown)')
FROM cur c LEFT JOIN cc_runs r ON r.run_id = c.rr WHERE c.rr IS NOT NULL
GROUP BY c.rr, r.client ORDER BY 2 DESC, 1 LIMIT 10"""
#: `read_tokens`: what the response actually read from the cache (cc_llm_usage of the same request; NULL = no usage row
#: yet). A row is a PREDICTION by the cache guard; it is an OBSERVED miss only when the response read 0 cached tokens.
CM_BASE = """WITH m AS (SELECT c.*, (SELECT MIN(u.cache_read_tokens) FROM cc_llm_usage u WHERE u.request_id = c.request_id)
                             AS read_tokens
              FROM cc_cache_misses c WHERE c.created_at >= %(since)s{scope})
"""
CM_SCOPE = " AND COALESCE(c.root_run_id, c.run_id) IN ({run_set})"
CM_BY_CAUSE_SQL = """SELECT cause, COUNT(*), COALESCE(SUM(est_usd), 0), COALESCE(SUM(prefix_tokens), 0),
       COUNT(*) FILTER (WHERE NOT priced),
       COUNT(*) FILTER (WHERE priced AND est_usd > %(block_at)s AND cause NOT IN ('first_request', 'ours')),
       COUNT(*) FILTER (WHERE read_tokens = 0), COALESCE(SUM(est_usd) FILTER (WHERE read_tokens = 0), 0),
       COUNT(*) FILTER (WHERE read_tokens > 0)
FROM m GROUP BY cause ORDER BY 3 DESC, 2 DESC"""
#: The first cache-miss row ever recorded: the page offers no range that starts before it.
CM_FIRST_SQL = "SELECT MIN(created_at) FROM cc_cache_misses"
CM_TOP_CONVS_SQL = """SELECT conversation_id, COUNT(*), COALESCE(SUM(est_usd), 0), COALESCE(SUM(prefix_tokens), 0),
       mode() WITHIN GROUP (ORDER BY cause), (array_agg(run_id) FILTER (WHERE run_id IS NOT NULL))[1]
FROM m WHERE cause <> 'first_request' AND conversation_id <> ''
GROUP BY conversation_id ORDER BY 3 DESC, 2 DESC LIMIT 10"""
CM_BY_ACTION_SQL = "SELECT action, COUNT(*) FROM m GROUP BY action"
FA_RANGES = {"24h": (24, "hour", "1 hour"), "7d": (24 * 7, "day", "1 day"), "30d": (24 * 30, "day", "1 day")}
FA_NO_ACK = ("Rule firings carry no acknowledged, dismissed or false-positive mark: nothing records whether a "
             "firing was right, so no false-positive rate is shown.")
FA_NO_TOOL = ("A firing records its trigger and the metrics it matched, not the tool that was called; "
              "the tool name is not stored on cc_rule_firings.")
RULE_FIRINGS_SQL = """SELECT f.id, f.created_at, f.rule_id, COALESCE(NULLIF(r.rule->>'name', ''), f.rule_id),
       f.rule_version, f.run_id, f.root_run_id, f.request_id, f.trigger, f.mode, f.matched, f.actions, f.outcome
FROM cc_rule_firings f LEFT JOIN cc_rules r ON r.id = f.rule_id
WHERE (%(rule)s::text IS NULL OR f.rule_id = %(rule)s::text)
  AND (%(run)s::uuid IS NULL OR f.run_id = %(run)s::uuid OR f.root_run_id = %(run)s::uuid)
ORDER BY f.created_at DESC, f.id DESC LIMIT %(limit)s"""
#: The same list narrowed to a scope (GET /api/rules/firings?run=&runs=&session=): the firings of the resolved runs.
RULE_FIRINGS_SCOPED_SQL = RULE_FIRINGS_SQL.replace(
    "  AND (%(run)s::uuid IS NULL OR f.run_id = %(run)s::uuid OR f.root_run_id = %(run)s::uuid)\n",
    "  AND (f.run_id = ANY(%(scope_ids)s::uuid[]) OR f.root_run_id = ANY(%(scope_ids)s::uuid[]))\n")
assert RULE_FIRINGS_SCOPED_SQL != RULE_FIRINGS_SQL
#: Security scope (GET /api/safety?run=&runs=&session=): the rows of cc_telemetry / cc_guardrail_events that carry one of
#: the resolved run ids, over the runs' whole life. Rows with no run id are not attributable and are not counted.
SAFETY_SCOPE_TOTAL_SQL = """SELECT COALESCE(SUM(pii_count), 0), COALESCE(SUM(secrets_count), 0),
       COUNT(*) FILTER (WHERE blocked = true), COUNT(*) FILTER (WHERE guardrail_triggered = true),
       COUNT(DISTINCT run_id)
FROM cc_telemetry WHERE run_id = ANY(%(ids)s::uuid[])"""
SAFETY_SCOPE_RUNS_SQL = """SELECT run_id, COALESCE(SUM(pii_count), 0), COALESCE(SUM(secrets_count), 0),
       COUNT(*) FILTER (WHERE blocked = true), COUNT(*) FILTER (WHERE guardrail_triggered = true)
FROM cc_telemetry WHERE run_id = ANY(%(ids)s::uuid[]) GROUP BY run_id
ORDER BY COALESCE(SUM(pii_count), 0) + COALESCE(SUM(secrets_count), 0) + COUNT(*) FILTER (WHERE blocked = true)
         + COUNT(*) FILTER (WHERE guardrail_triggered = true) DESC, run_id LIMIT 50"""
BREAKPOINT_EVENTS_SQL = """SELECT breakpoint_id, trigger_detail, trigger_type, mode, action_taken, resolution, created_at,
       agent_id, span_id FROM cc_breakpoint_events ORDER BY created_at DESC LIMIT 100"""
#: One run family's injection-rule events (GET /api/runs/{id}/injection), newest first; rows hold no matched text.
RUN_INJECTION_EVENTS_SQL = """SELECT rule_name, action_taken, source_type, source_name, turn_seq, EXTRACT(EPOCH FROM timestamp)
FROM cc_guardrail_events WHERE run_id = ANY(%(ids)s::uuid[])
  AND (rule_name LIKE 'prompt\\_injection/%%' OR rule_name LIKE 'indirect\\_injection/%%')
ORDER BY timestamp DESC LIMIT 2000"""
SAFETY_SCOPE_EVENTS_SQL = """SELECT rule_name, action_taken, source_type, source_name, timestamp, run_id
FROM cc_guardrail_events WHERE run_id = ANY(%(ids)s::uuid[]) ORDER BY timestamp DESC LIMIT 200"""
MODERATION_SCOPE_SQL = """SELECT COUNT(*), COUNT(*) FILTER (WHERE blocked = true), COALESCE(AVG(quality_score), 1.0),
       COUNT(DISTINCT run_id)
FROM cc_telemetry WHERE run_id = ANY(%(ids)s::uuid[])"""
MODERATION_CATEGORIES = ["profanity", "hate_speech", "harassment", "violence", "self_harm", "sexual_explicit"]
#: The root runs of a scope (GET /api/scope/runs), for pages that list "the runs behind" a figure.
SCOPE_ROOTS_SQL = "SELECT " + ", ".join("r." + k for k in _RUN_KEYS) + """
FROM cc_runs r WHERE r.run_id = ANY(%(roots)s::uuid[]) ORDER BY r.started_at DESC"""
#: cc.config.json next to the repository (as the proxy reads it); CC_CONFIG_PATH overrides.
_CONFIG_FILE = Path(__file__).resolve().parents[3] / "cc.config.json"
_config_cache: dict = {}


def _rules_config() -> dict:
    """{"rules": the cc.config.json "rules" list, "channels": its "rule_channels" (rule_actions.config_channels),
    "otel": its "otel" section or None}, re-read when the file changes; empty when there is no readable file."""
    from context_compiler.rule_actions import config_channels
    path = Path(os.environ.get("CC_CONFIG_PATH", "").strip() or _CONFIG_FILE)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {"rules": [], "channels": {}, "otel": None}
    hit = _config_cache.get(str(path))
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        cfg = {}
    cfg = cfg if isinstance(cfg, dict) else {}
    rules = cfg.get("rules")
    value = {"rules": rules if isinstance(rules, list) else [], "channels": config_channels(cfg.get("rule_channels")),
             "otel": cfg.get("otel") if isinstance(cfg.get("otel"), dict) else None}
    _config_cache[str(path)] = (mtime, value)
    return value


async def _json_body(request, max_bytes: int = GUARD_MAX_BODY):
    """(parsed JSON, None) or (None, error response): 415 unless application/json, 413 over max_bytes, 400 if not
    JSON."""
    ctype = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":  # also keeps simple cross-site form posts out
        return None, _bad(415, "Content-Type must be application/json")
    raw = bytearray()
    try:
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > max_bytes:
                return None, _bad(413, "request body too large")
        return json.loads(bytes(raw)), None
    except Exception:
        return None, _bad(400, "invalid JSON body")


_DEBUG_FORWARD_HEADERS = ("authorization", "x-cc-token", "x-api-key", "content-type")


def _env_debug_on() -> bool:
    from context_compiler import instance_settings
    return instance_settings.flag_on("CC_PROXY_DEBUG")  # environment variable > stored UI value > off; read per call


#: How long the proxy's reported debug state is reused (seconds); keeps the Sidebar, banner and forwards from each
#: opening a connection to the proxy.
DEBUG_STATE_TTL_S = 3.0
_debug_state_cache: dict = {"at": 0.0, "fn": None, "url": "", "raw": None}


def _debug_proxy_raw() -> dict:
    """The proxy's /__cc_status reduction, reused for DEBUG_STATE_TTL_S (read with _proxy_status_raw's short timeout)."""
    import time
    c = _debug_state_cache
    fn = _proxy_status_raw
    url = os.environ.get("CC_PROXY_URL", "")
    now = time.monotonic()
    if c["raw"] is not None and c["fn"] is fn and c["url"] == url and now - c["at"] < DEBUG_STATE_TTL_S:
        return c["raw"]
    try:
        raw = fn()
    except Exception:
        raw = {"reachable": False}
    c.update(at=now, fn=fn, url=url, raw=raw)
    return raw


def _debug_state() -> dict:
    """Is debug mode on, decided by the PROXY's reported state (/__cc_status debug.enabled). Only when the proxy does
    not answer (or is too old to report it) does the dashboard's own CC_PROXY_DEBUG setting decide.
    -> {enabled, source: 'proxy'|'env', reachable, raw}"""
    raw = _debug_proxy_raw()
    dbg = raw.get("debug") if raw.get("reachable") else None
    if isinstance(dbg, dict):
        return {"enabled": dbg.get("enabled") is True, "source": "proxy", "reachable": True, "raw": raw}
    return {"enabled": _env_debug_on(), "source": "env", "reachable": bool(raw.get("reachable")), "raw": raw}


def _debug_enabled() -> bool:
    return _debug_state()["enabled"]


def _debug_proxy_call(method: str, url: str, headers: dict, body: Optional[bytes]):
    """(status, body bytes) of one call to the proxy; a refusal comes back as its own status and body. Tests replace it."""
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10.0) as r:
            return r.status, r.read(2_000_000)
    except urllib.error.HTTPError as e:
        return e.code, e.read(2_000_000)


async def _debug_forward(request):
    """Forward one /v1/debug call to the proxy (CC_PROXY_URL) with the caller's credentials; the proxy answers."""
    from fastapi.responses import Response
    if not (await asyncio.to_thread(_debug_enabled)):
        return _bad(404, "debug_mode_off")
    base = os.environ.get("CC_PROXY_URL", "").strip() or "http://" + ".".join(["127", "0", "0", "1"]) + ":8760"
    url = base.rstrip("/") + request.url.path + (("?" + request.url.query) if request.url.query else "")
    headers = {k: v for k, v in request.headers.items() if k.lower() in _DEBUG_FORWARD_HEADERS}
    body = (await request.body()) if request.method == "POST" else None
    try:
        status, raw = await asyncio.to_thread(_debug_proxy_call, request.method, url, headers, body)
    except Exception as e:
        logger.warning("debug forward failed: %s", type(e).__name__)
        return _bad(502, "proxy_unreachable")
    return Response(content=raw, status_code=status, media_type="application/json")


def _proxy_recording_raw() -> Optional[dict]:
    """The proxy's /__cc_status.recording (outbox backlog and age, quarantined, optional drops), or None when the proxy
    cannot be reached or predates it. Never raises. Tests replace it."""
    import urllib.request
    base = os.environ.get("CC_PROXY_URL", "").strip() or "http://" + ".".join(["127", "0", "0", "1"]) + ":8760"
    try:
        with urllib.request.urlopen(base.rstrip("/") + "/__cc_status", timeout=1.0) as r:
            d = json.loads(r.read(1_000_000))
        rec = d.get("recording")
        return rec if isinstance(rec, dict) else None
    except Exception:
        return None


def _proxy_platform_raw() -> Optional[dict]:
    """The proxy's /__cc_status body, or None when it did not answer within 1 s (CC_PROXY_URL, default the IPv4 loopback on
    8760). Never raises; reduced to booleans and ages before it leaves the server. Tests replace it."""
    import urllib.request
    base = os.environ.get("CC_PROXY_URL", "").strip() or "http://" + ".".join(["127", "0", "0", "1"]) + ":8760"
    try:
        with urllib.request.urlopen(base.rstrip("/") + "/__cc_status", timeout=1.0) as r:
            d = json.loads(r.read(1_000_000))
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def _proxy_status_raw() -> dict:
    """The proxy's restart status from /__cc_status (CC_PROXY_URL, default the IPv4 loopback on 8760), reduced to
    counts; {"reachable": False} on any failure. Never raises."""
    import urllib.request
    from context_compiler.otel_config import proxy_otel_block
    from context_compiler.run_active import reduce_active
    from context_compiler.version_api import version_block
    base = os.environ.get("CC_PROXY_URL", "").strip() or "http://" + ".".join(["127", "0", "0", "1"]) + ":8760"
    try:
        with urllib.request.urlopen(base.rstrip("/") + "/__cc_status", timeout=1.0) as r:
            d = json.loads(r.read(1_000_000))
        return {"reachable": True, "safe_to_restart": bool(d.get("safe_to_restart")),
                "active_sessions": int(d.get("active_sessions") or 0),
                "recache_usd": round(float(d.get("recache_usd") or 0.0), 4), "otel": proxy_otel_block(d),
                "recording": d.get("content_recording") if isinstance(d.get("content_recording"), dict) else None,
                "active": reduce_active(d.get("active")), "version": version_block(d.get("version")),
                "checkpoint": _checkpoint_block(d.get("checkpoint")), "debug": _debug_block(d.get("debug"))}
    except Exception:
        return {"reachable": False}


def _content_capture_on() -> bool | None:
    """Whether the proxy stores content right now (its own report); None when it is not reachable or does not say."""
    st = _proxy_status() or {}
    rec = st.get("recording") if st.get("reachable") else None
    return bool(rec.get("store_content")) if isinstance(rec, dict) and "store_content" in rec else None


def _debug_block(b) -> dict | None:
    """/__cc_status.debug for the Debug setup page: booleans, numbers and codes only; None from a proxy that predates it."""
    if not isinstance(b, dict):
        return None
    def num(v):
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    on_t = b.get("on_timeout")
    return {"enabled": b.get("enabled") is True, "requested": b.get("requested") is True, "available": b.get("available") is not False,
            "held": num(b.get("held")), "timeout_s": num(b.get("timeout_s")), "max_paused": num(b.get("max_paused")),
            "on_timeout": on_t if on_t in ("reject", "release") else None,
            "source": b.get("source") if b.get("source") in ("env", "console", "none") else None,
            "switchable": b.get("switchable") is True, "until": num(b.get("until")),
            "checkpoint_dir_custom": b.get("checkpoint_dir_custom") is True,
            "checkpoint_dir_writable": b.get("checkpoint_dir_writable") if isinstance(b.get("checkpoint_dir_writable"), bool) else None}


def _checkpoint_block(ck) -> dict | None:
    """The compile checkpoint for the restart panel (C3 R3 CR17), codes and numbers only: {enabled, state,
    flushed_age_s, off_reason}. `state`: recoverable / stale / unhealthy (from the restart guard), or off."""
    if not isinstance(ck, dict):
        return None
    restart = ck.get("restart") if isinstance(ck.get("restart"), dict) else {}
    age = ck.get("last_flush_age_s")
    enabled = bool(ck.get("enabled"))
    state = str(restart.get("state") or ("off" if not enabled else ""))
    return {"enabled": enabled, "state": state if state in ("recoverable", "stale", "unhealthy", "off") else "",
            "flushed_age_s": round(float(age), 1) if isinstance(age, (int, float)) else None,
            "off_reason": str(ck.get("off_reason") or "")[:32]}


_proxy_status = _proxy_status_raw  # indirection: tests replace it so nothing ever calls a real proxy


def _advisor_transcript(root: str, session: dict):
    """(handoff report or None, transcript agent id -> run id, reason when None) for rule 6."""
    if session.get("is_subagent"):
        return None, {}, "Subagent run: transcript reads are analysed on its session's run."
    sid = session.get("session_id") or ""
    if not _is_uuid(sid):
        return None, {}, "No Claude Code session id for this run, so there is no transcript to read."
    path = _find_transcript(sid.lower())
    if path is None:
        return None, {}, "Transcript not found under the Claude projects folder."
    try:
        report = _handoff_report_for(path, path.stat())
    except OSError:
        report = {"error": "unreadable"}
    if not isinstance(report, dict) or "error" in report:
        return None, {}, "Transcript could not be analysed."
    tool_runs = session.get("tool_runs") or {}
    agent_runs = {"main": root}
    for agent_id, tid in _subagent_tool_ids(path).items():
        if tid in tool_runs:
            agent_runs[agent_id] = tool_runs[tid]
    return report, agent_runs, ""


def _soft_actions(db) -> dict:
    """Applied fixes, or {} when they can't be read: the Advisor never fails because of them."""
    if not db:
        return {}
    try:
        return db.advisor_actions()
    except Exception as e:
        logger.warning("advisor actions not read: %s", type(e).__name__)
        return {}


def _advisor_payload(d: dict, db) -> dict:
    """The Advisor tab's payload from a cached analysis: a copy (the cache is never changed; findings' evidence,
    snippet and gaps and the run's gaps and totals are deep copies, so callers may annotate them), without the internal
    `session` block."""
    import copy
    out = {k: v for k, v in d.items() if k != "session"}
    out["findings"] = []
    for f in d["findings"]:
        g = dict(f)
        for k in ("evidence", "snippet", "gaps"):
            if k in g:
                g[k] = copy.deepcopy(g[k])
        out["findings"].append(g)
    out["gaps"] = copy.deepcopy(d["gaps"])
    out["totals"] = copy.deepcopy(d.get("totals"))
    # Rule 6 per view from the session transcript (LRU-cached handoff report); add_repeated_reads returns a new dict.
    from context_compiler.advisor import add_repeated_reads
    report, agent_runs, reason = _advisor_transcript(d["run_id"], d.get("session") or {})
    out = add_repeated_reads(out, report, agent_runs, reason, (d.get("session") or {}).get("window"))
    # Each finding's `applied` action, read fresh per view (never cached).
    actions = _soft_actions(db)
    out["findings"] = [{**f, "applied": actions.get(f["key"])} for f in out["findings"]]
    return out


def context_report(payload: dict) -> dict:
    """cc_analytics::context::context_report over rows the database already grouped (the Rust core does the
    arithmetic; this only encodes and decodes)."""
    from context_compiler import _core
    return json.loads(_core.analytics_context_report(json.dumps(payload)))


def context_input(pieces, request_rows, request_id, usage, strategies) -> dict:
    """The cc_analytics ContextInput from the RUN_CONTEXT_* rows: renames columns and adds each model's window."""
    from context_compiler.cost_tracker import context_window
    windows: dict = {}
    for row in usage:
        windows.setdefault(row[2] or "", context_window(row[2] or ""))
    return {
        "pieces": [{"source_type": st, "source_name": sn, "content": int(i or 0), "after": int(o or 0), "sends": int(s),
                    "requests": int(n), "max_in_request": int(m), "first_ms": int(f), "last_ms": int(last)}
                   for st, sn, i, o, s, n, m, f, last in pieces],
        "request_pieces": [{"source_type": st, "source_name": sn, "content": int(i or 0), "after": int(o or 0),
                            "count": int(c), "packet_id": str(pid) if pid else None, "stored": bool(stored)}
                           for st, sn, i, o, c, pid, _ms, stored in request_rows],
        "request_id": request_id,
        "request_ms": max((int(r[6]) for r in request_rows), default=None),
        "requests": [{"request_id": str(q) if q else None, "t_ms": int(t), "model": m or "", "input": int(i or 0),
                      "cache_read": int(cr or 0), "cache_write": int(cw or 0), "cache_write_1h": int(cw1h or 0),
                      "output": int(o or 0), "window": windows.get(m or "")}
                     for q, t, m, i, cr, cw, cw1h, o in usage],
        "strategies": [{"component": c, "changed": int(n), "saved": int(sv), "passed": int(p), "skipped": int(k),
                        "protected": int(pr), "truncated": int(tr)} for c, n, sv, p, k, pr, tr in strategies],
    }


def span_context(rows, llm_context: dict | None) -> dict:
    """The classic span view: the span's distinct pieces (SPAN_CONTEXT_PIECES_SQL, largest first) counted once,
    plus the real context fill of the span's latest LLM call. AQ content and LLM tokens stay apart."""
    pieces = [{"source_type": st, "source_name": sn, "content": int(i or 0), "after": int(o or 0), "sends": int(n),
               "requests": int(nr), "max_in_request": 1, "first_ms": 0, "last_ms": 0}
              for st, sn, i, o, n, nr, _pid, _stored in rows]
    d = context_report({"pieces": pieces})["distinct"]
    return {"scope": "span", "distinct": d, "llm_context": llm_context, "truncated": len(rows) >= SPAN_CONTEXT_LIMIT,
            "pieces": [{"id": str(pid), "source_type": st, "source_name": sn, "content": int(i or 0),
                        "after": int(o or 0), "sends": int(n), "stored": bool(stored)}
                       for st, sn, i, o, n, _nr, pid, stored in rows[:SPAN_CONTEXT_LIST]]}


#: Distinct pieces the classic span view reads (largest first) and lists.
SPAN_CONTEXT_LIMIT = 20000
SPAN_CONTEXT_LIST = 200


def _prompt_payload(rows, scores, asks) -> dict:
    """Prompt kinds with their scores, plus ask-first events (rows may carry a 7th column: turn_seq)."""
    dims: dict = {}
    for h, dim, score, findings in scores:
        dims.setdefault(h, {})[dim] = {"score": score, "findings": findings or []}
    prompts = {}
    for kind, h, tokens, preview, n in rows:
        d = dims.get(h, {})
        prompts[kind] = {"hash": h, "tokens": tokens, "text_preview": preview, "versions_in_run": n,
                         "overall": overall_score(d), "dimensions": d}
    events = []
    for a in asks:
        t, m, act, p, c, q = a[:6]
        e = {"time": t.isoformat(), "mode": m, "action": act, "p_ambiguous": p, "clarity": c, "questions": q}
        if len(a) > 6:
            e["turn_seq"] = a[6]
        events.append(e)
    return {"prompts": prompts, "ask_first": events}


def _missing_column(conn, table: str, column: str) -> bool:
    """True when `table` exists in the current schema and lacks `column`. Checked first because ALTER TABLE takes an
    exclusive lock even when the column already exists."""
    return conn.execute(
        """SELECT 1 FROM information_schema.tables t WHERE t.table_name = %s AND t.table_schema = current_schema()
           AND NOT EXISTS (SELECT 1 FROM information_schema.columns c WHERE c.table_name = %s
                           AND c.table_schema = current_schema() AND c.column_name = %s)""",
        (table, table, column)).fetchone() is not None


class RlsRoleRequired(RuntimeError):
    """A shared-mode dashboard cannot set up the database tenant role (rls.ensure_roles): the start is refused."""



def ab_savings_pct(a_tokens: int, b_tokens: int):
    """Percent of the passthrough (B) tokens the compressed (A) variant saved; None when there is no B to compare with
    (dividing by a floor of 1 turned 12M A tokens against no B calls into -1.2 billion percent)."""
    if b_tokens <= 0:
        return None
    return round((1 - a_tokens / b_tokens) * 100, 1)


def _pool_session_options(dsn: str, read_only: bool) -> str:
    """The libpq `options` for every dashboard connection: `-c jit=off` (the dashboard's queries are short reads whose
    inflated cost estimates trigger 0.5-1 s of JIT compilation each) and, when read_only, `-c default_transaction_read_only=on`.
    Options already present in the DSN are kept (kwargs would otherwise replace them)."""
    existing = ""
    try:
        from psycopg.conninfo import conninfo_to_dict
        existing = str(conninfo_to_dict(dsn).get("options") or "").strip() if dsn else ""
    except Exception:
        existing = ""
    parts = [existing] if existing else []
    if "jit=" not in existing:
        parts.append("-c jit=off")
    if read_only and "default_transaction_read_only" not in existing:
        parts.append("-c default_transaction_read_only=on")
    return " ".join(parts)


class _DashboardDB:
    """Thin query layer over PostgreSQL for dashboard endpoints."""

    def __init__(self, dsn: str, read_only: bool = False, users: Any = None):
        from psycopg_pool import ConnectionPool
        # read_only: every session refuses writes (performance checks against the real DB), and the
        # startup schema checks below are skipped.
        kwargs = {"options": _pool_session_options(dsn, read_only)}
        self.read_only = read_only
        self._dsn = dsn
        # The Overview loads several panels at once while a slow one (the weekly Advisor scan) holds a
        # connection, so a pool of 3 left the rest of the page waiting. CC_DASHBOARD_POOL overrides.
        try:
            pool_max = max(2, min(int(os.environ.get("CC_DASHBOARD_POOL", "10")), 50))
        except ValueError:
            pool_max = 10
        # check: a connection that died with a restarted or failed-over server is found on checkout and replaced,
        # so the first request after the database is back does not fail on a stale connection (psycopg_pool 3.2+).
        check = getattr(ConnectionPool, "check_connection", None)
        self._pool = ConnectionPool(dsn, min_size=1, max_size=pool_max, kwargs=kwargs,
                                    **({"check": check} if check else {}))
        if not read_only:
            self._ensure_llm_usage_columns()
            self._ensure_quality_alert_columns()
            self._ensure_eval_schema()  # before _ensure_rls_schema: the tenant role gets its policies and grants on these tables
            self._ensure_trace_schema()
            self._ensure_run_schema()
            self._ensure_security_schema()
            self._ensure_catalog_schema(users)
            self._ensure_rls_schema()
        from context_compiler import rls
        from context_compiler.dashboard.scope import current_scope
        #: The tenant role (R3 RLS part 2, SO23): {"tenant_role": bool, "required": bool, "warning": str}; set up
        #: by use_tenant_role() at a shared-mode start.
        self.rls_status = {"tenant_role": False, "required": rls.rls_required(), "warning": ""}
        rls.wrap_pool(self._pool, current_scope)
        self._detect_run_columns()

    #: Optional cc_runs columns this database lacks (RUN_OPTIONAL_COLS); their stand-ins are selected instead.
    _runs_missing: frozenset = frozenset()

    def _detect_run_columns(self, conn=None) -> None:
        """Which optional cc_runs columns are missing (information_schema, current schema). Best effort: on
        failure the previous answer stays."""
        sql = """SELECT column_name FROM information_schema.columns
                 WHERE table_schema = current_schema() AND table_name = 'cc_runs'"""
        try:
            if conn is not None:
                have = {r[0] for r in conn.execute(sql).fetchall()}
            else:
                with self._pool.connection() as c:
                    have = {r[0] for r in c.execute(sql).fetchall()}
                    c.rollback()
        except Exception as e:
            logger.warning("could not read cc_runs columns: %s", type(e).__name__)
            return
        missing = frozenset(k for k in RUN_OPTIONAL_COLS if have and k not in have)
        if missing:
            logger.warning("cc_runs lacks %s: shown as 0 / empty", ", ".join(sorted(missing)))
        self._runs_missing = missing

    def _runs_query(self, conn, sql: str, params):
        """Execute a SELECT over cc_runs, reading the optional columns the database lacks as stand-ins
        (runs_source). On UndefinedColumn the columns are detected again and the query retried once."""
        import psycopg
        try:
            return conn.execute(runs_source_sql(sql, self._runs_missing), params)
        except psycopg.errors.UndefinedColumn:
            conn.rollback()
            self._detect_run_columns(conn)
            conn.rollback()
            return conn.execute(runs_source_sql(sql, self._runs_missing), params)

    def _ensure_run_schema(self) -> None:
        """cc_runs (with its own indexes) and the guarded run columns, if the proxy (which applies
        schema.sql) has not run since. Never the fact-table index builds: those are an explicit step
        (runs.apply_run_indexes). Best effort."""
        try:
            with self._pool.connection() as conn:
                conn.execute(SCHEMA_LOCK_SQL)  # one process's schema setup at a time (k replicas and dashboards)
                conn.execute("SET LOCAL lock_timeout = '5s'")  # RUN_TABLES_SQL sets it too; never queue on a lock
                conn.execute(RUN_TABLES_SQL)
                conn.commit()
        except Exception as e:
            logger.warning("could not ensure run schema: %s", type(e).__name__)
            return
        self._check_run_indexes()

    def _check_run_indexes(self) -> None:
        """Say so when the per-run indexes are missing (they are built only by an explicit step, runs.apply_run_indexes);
        with CC_AUTO_RUN_INDEXES=1 build them in the background (CONCURRENTLY: writes are never blocked). Best effort."""
        from context_compiler import runs as _runs
        try:
            with self._pool.connection() as conn:
                missing = _runs.missing_run_indexes(conn)
                conn.rollback()
        except Exception as e:
            logger.warning("could not check run indexes: %s", type(e).__name__)
            return
        if not missing:
            return
        self.missing_run_indexes = missing
        if os.environ.get("CC_AUTO_RUN_INDEXES", "").strip().lower() in ("1", "true", "yes", "on") and not self.read_only:
            import threading
            threading.Thread(target=lambda: _runs.apply_run_indexes(self._dsn), daemon=True, name="run-indexes").start()
            logger.warning("building %d missing run indexes in the background (CC_AUTO_RUN_INDEXES=1)", len(missing))
        else:
            logger.warning("%d per-run indexes are missing (%s ...): run scripts/apply_run_indexes.py --apply, or start with "
                           "CC_AUTO_RUN_INDEXES=1; run pages are slow without them", len(missing), ", ".join(missing[:3]))

    def _ensure_catalog_schema(self, users: Any = None) -> None:
        """The C3 catalog tables and their well-known rows (catalog_store.CATALOG_SCHEMA_SQL: additive, idempotent,
        no existing table altered). Created in both install modes so a later switch to shared keeps the history.
        With the dashboard user store (`users`), also the one-time R2 migration (spec 4.4) and the user mirror
        (every start; a user gone from the store is disabled). Without it (a CLI maintenance command) neither runs,
        so the migration never consumes its marker without the users it must make members of Default.
        Best effort: without them shared mode denies every scoped read."""
        from context_compiler import catalog_store
        try:
            with self._pool.connection() as conn:
                conn.execute(SCHEMA_LOCK_SQL)
                catalog_store.ensure_schema(conn)
                conn.commit()
        except Exception as e:
            logger.warning("could not ensure catalog schema: %s", type(e).__name__)
            return
        if users is not None:
            self.mirror_users(users, migrate=True)  # the one-time migration makes ws_default, which the backfill needs
        self._backfill_attribution()

    def _backfill_attribution(self) -> None:
        """Every start: a root run with no cc_run_workspaces row becomes ws_default / unattributed (with its namespace
        row), never overwriting a row (attribution.backfill_unattributed_roots). Best effort, skipped read-only."""
        if self.read_only:
            return
        from context_compiler import attribution
        try:
            with self._pool.connection() as conn:
                conn.execute(SCHEMA_LOCK_SQL)
                out = attribution.backfill_unattributed_roots(conn)
                conn.commit()
            if out["attributed"] or out["namespaced"]:
                logger.info("attribution backfill: %s", out)
        except Exception as e:
            logger.warning("attribution backfill not run: %s", type(e).__name__)

    def _ensure_rls_schema(self) -> None:
        """Row-level security on cc_runs/cc_spans (rls.py): additive, and a no-op for every session that never
        sets app.workspace_ids (see rls.py's own docstring). Needs cc_run_workspaces (catalog schema) first."""
        from context_compiler import rls
        try:
            with self._pool.connection() as conn:
                conn.execute(SCHEMA_LOCK_SQL)
                rls.ensure_schema(conn)
                conn.commit()
        except Exception as e:
            logger.warning("could not ensure RLS schema: %s", type(e).__name__)

    def use_tenant_role(self) -> None:
        """Shared mode (create_app): set up `cc_tenant` (rls.ensure_roles; a read-only dashboard only checks that it
        is there) and make every scoped checkout take it (rls.wrap_pool tenant). Without it the start is refused
        (RlsRoleRequired, naming the command to run once as a privileged user) unless CC_RLS_REQUIRED=0, which keeps
        R2's GUC backstop only and is shown as a warning (Account > Settings, /api/health)."""
        from context_compiler import rls
        from context_compiler.dashboard.scope import current_scope
        try:
            with self._pool.connection() as conn:
                if self.read_only:
                    ready = rls.role_ready(conn)
                    conn.rollback()
                    if not ready:
                        raise rls.RoleSetupError(f"the tenant role is not set up; run once: {rls.SETUP_COMMAND}")
                else:
                    rls.ensure_roles(conn)
            self.rls_status["tenant_role"] = True
            rls.wrap_pool(self._pool, current_scope, tenant=True)
        except rls.RoleSetupError as e:
            if self.rls_status["required"]:
                self._pool.close()
                raise RlsRoleRequired(f"shared mode needs the database tenant role: {e} "
                                      "(or set CC_RLS_REQUIRED=0 to start without it)") from None
            self.rls_status["warning"] = ("CC_RLS_REQUIRED=0: the database tenant role is not set up, so workspace "
                                          "isolation is enforced by the application only; run once: "
                                          + rls.SETUP_COMMAND)
            logger.warning("%s", self.rls_status["warning"])

    def mirror_users(self, users: Any, *, migrate: bool = False, complete: bool = True) -> None:
        """Mirror dashboard users into cc_principals (workspace_store.mirror_users): `users` is a UserStore (the
        whole store) or `[(username, role, active)]` (with `complete=False` for one changed user). With `migrate`,
        the one-time R2 migration runs first in the same transaction. Best effort."""
        from context_compiler import catalog_store, workspace_store
        try:
            rows = users
            if hasattr(users, "list_users"):
                rows = [(u["username"], u["role"], u["active"]) for u in users.list_users()]
            with self._pool.connection() as conn:
                if not (migrate and catalog_store.apply_r2_migration(conn, rows)):
                    workspace_store.mirror_users(conn, rows, complete=complete)
                conn.commit()
        except Exception as e:
            logger.warning("could not mirror dashboard users: %s", type(e).__name__)

    def local_workspaces_upgrade(self, users: Any, actor: str = "system") -> Optional[dict]:
        """The membership upgrade of a local install with the workspace hierarchy on (workspace_store.
        local_workspaces_upgrade), in one transaction. One audit row (`local_workspaces_upgrade`) when it changed
        something; a run that changes nothing writes nothing. None when it could not run (best effort: the dashboard
        starts, and a member-less account is refused by the scope guard until the next start)."""
        from context_compiler import workspace_store
        try:
            rows = [(u["username"], u["role"], u["active"], u.get("created_at")) for u in users.list_users()]
            with self._pool.connection() as conn:
                done = workspace_store.local_workspaces_upgrade(conn, rows, actor)
                if done["added"] or done["admin"]:
                    from context_compiler import audit_chain
                    audit_chain.append(
                        conn, action="local_workspaces_upgrade", resource_id=workspace_store.WS_DEFAULT,
                        detail=f"members_added={','.join(done['added'])} workspace_admin={done['admin'] or ''}"[:1000], actor=actor)
                conn.commit()
            return done
        except Exception as e:
            logger.warning("could not upgrade the local workspace memberships: %s", type(e).__name__)
            return None

    def _ensure_security_schema(self) -> None:
        """Columns the security fixes read and write, if the proxy (which applies schema.sql) has not run since they
        were added. Best effort. Each ADD COLUMN is skipped when the column exists (ALTER takes a lock regardless)."""
        try:
            with self._pool.connection() as conn:
                conn.execute(SCHEMA_LOCK_SQL)
                if _missing_column(conn, "cc_audit_log", "actor"):
                    conn.execute("ALTER TABLE cc_audit_log ADD COLUMN IF NOT EXISTS actor VARCHAR(255) "
                                 "NOT NULL DEFAULT 'unknown'")
                if _missing_column(conn, "cc_audit_log", "username"):  # written from actor by log_audit
                    conn.execute("ALTER TABLE cc_audit_log ADD COLUMN IF NOT EXISTS username VARCHAR(255) "
                                 "NOT NULL DEFAULT ''")
                if _missing_column(conn, "cc_audit_log", "org_id"):  # shared mode: which org wrote the row
                    from context_compiler import rls as _rls
                    for stmt in _rls.AUDIT_ORG_DDL:
                        conn.execute(stmt)
                if _missing_column(conn, "cc_content", "protection"):
                    conn.execute("ALTER TABLE cc_content ADD COLUMN IF NOT EXISTS protection VARCHAR(16)")
                try:
                    from context_compiler import privacy_mode as _pm
                    _pm.ensure_schema(conn)
                except Exception as e:
                    conn.rollback()
                    logger.warning("could not ensure the privacy settings table: %s", type(e).__name__)
                try:
                    from context_compiler import response_ladder as _rl
                    _rl.ensure_schema(conn)
                except Exception as e:
                    conn.rollback()
                    logger.warning("could not ensure the response ladder table: %s", type(e).__name__)
                try:
                    from context_compiler import page_views as _pv
                    _pv.ensure_schema(conn)
                except Exception as e:
                    conn.rollback()
                    logger.warning("could not ensure the page-view tables: %s", type(e).__name__)
                if _missing_column(conn, "cc_runs", "privacy_mode"):
                    conn.execute("ALTER TABLE cc_runs ADD COLUMN IF NOT EXISTS privacy_mode VARCHAR(12) "
                                 "NOT NULL DEFAULT 'standard'")
                if _missing_column(conn, "cc_content", "restorable"):
                    conn.execute("ALTER TABLE cc_content ADD COLUMN IF NOT EXISTS restorable BOOLEAN NOT NULL "
                                 "DEFAULT FALSE")
                conn.commit()
        except Exception as e:
            logger.warning("could not ensure security schema: %s", type(e).__name__)

    def _ensure_trace_schema(self) -> None:
        """Create cc_trace_steps and the request_id link columns if the proxy (which
        applies schema.sql) has not run since they were added. Best effort."""
        try:
            with self._pool.connection() as conn:
                conn.execute(SCHEMA_LOCK_SQL)
                conn.execute(TRACE_TABLE_DDL)
                for table in ("cc_telemetry", "cc_llm_usage"):
                    # Check first: ALTER takes an exclusive lock even when the column exists.
                    missing = conn.execute(
                        """SELECT 1 FROM information_schema.tables t WHERE t.table_name = %s
                        AND t.table_schema = current_schema() AND NOT EXISTS (
                            SELECT 1 FROM information_schema.columns c WHERE c.table_name = %s
                            AND c.table_schema = current_schema() AND c.column_name = 'request_id')""",
                        (table, table)).fetchone()
                    if missing:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS request_id UUID")
                conn.commit()
        except Exception as e:
            logger.warning("could not ensure trace schema: %s", type(e).__name__)

    def query_trace_request(self, request_id: str, packet_id: str = "") -> dict | None:
        """All trace steps of one request (pipeline order), its usage row and, if given, the packet's source."""
        with self._pool.connection() as conn:
            rows = conn.execute(
                """SELECT seq, component, action, decision, tokens_before, tokens_after, duration_ms, detail,
                          created_at, conversation_id, span_id, agent_id, run_id, turn_seq
                   FROM cc_trace_steps WHERE request_id = %s::uuid ORDER BY """ + STEP_ORDER_SQL, (request_id,)).fetchall()
            if not rows:
                return None
            u = conn.execute(
                """SELECT model, input_tokens, cache_read_tokens, cache_write_tokens, cache_write_1h_tokens,
                          output_tokens, created_at, latency_ms
                   FROM cc_llm_usage WHERE request_id = %s::uuid ORDER BY id LIMIT 1""", (request_id,)).fetchone()
            timing = next((r[7]["timing"] for r in rows if isinstance(r[7], dict)
                           and isinstance(r[7].get("timing"), dict) and "total_ms" in r[7]["timing"]), None)
            timing_since = None
            if timing is None:
                # An older request: when timing started being recorded (the first timed request after this
                # one; an index range scan on created_at, capped so a long gap can never stall the page).
                try:
                    with conn.transaction():
                        conn.execute("SET LOCAL statement_timeout = '500ms'")
                        ts = conn.execute(TIMING_SINCE_SQL, {"after": rows[0][8]}).fetchone()
                        # SET LOCAL outlives the savepoint: reset it so the later reads run unbounded.
                        conn.execute("RESET statement_timeout")
                        timing_since = ts[0].isoformat() if ts else None
                except Exception as e:
                    logger.warning("timing start lookup failed: %s", type(e).__name__)
            packet = None
            if packet_id:
                p = conn.execute("SELECT source_type, source_name FROM cc_telemetry WHERE packet_id = %s::uuid LIMIT 1",
                                 (packet_id,)).fetchone()
                if p:
                    packet = {"packet_id": packet_id, "source_type": p[0] or "", "source_name": p[1] or ""}
            run_id = rows[0][12]
            root = None
            if run_id:
                try:  # best effort: without it the run itself is the root
                    with conn.transaction():  # a savepoint, so a failure leaves the connection usable
                        root = conn.execute("SELECT COALESCE(parent_run_id, run_id) FROM cc_runs WHERE run_id = %s",
                                            (run_id,)).fetchone()
                except Exception as e:
                    logger.warning("trace root run lookup failed: %s", type(e).__name__)
        usage = None
        if u:
            usage = {"model": u[0], "input_tokens": u[1], "cache_read_tokens": u[2], "cache_write_tokens": u[3],
                     "cache_write_1h_tokens": u[4], "output_tokens": u[5], "created_at": u[6].isoformat(),
                     "latency_ms": u[7]}
        first = rows[0]
        return {
            "request_id": request_id, "created_at": first[8].isoformat(), "conversation_id": first[9] or "",
            "compression": request_compression([r[7] for r in rows]),
            "span_id": str(first[10]) if first[10] else None, "agent_id": first[11] or "",
            "run_id": str(run_id) if run_id else None, "turn_seq": first[13],
            "root_run_id": str(root[0]) if root else (str(run_id) if run_id else None),
            "steps": [{"seq": r[0], "component": r[1], "action": r[2], "decision": r[3] or "",
                       "tokens_before": r[4] or 0, "tokens_after": r[5] or 0,
                       "duration_ms": round(float(r[6] or 0.0), 3), "detail": r[7] or {}} for r in rows],
            "usage": usage, "packet": packet, "timing": timing, "timing_since": timing_since,
        }

    def query_trace_graph(self, since, detail: bool = True, requests: Optional[int] = None) -> dict:
        """Per-component and per-action aggregates since `since`, plus the 50 most recent requests.
        `detail=False` skips the "recent" list and the timing percentiles (both come back empty/None): the Overview
        graph never shows them. `requests`: the window's distinct request count when the caller already has it."""
        p = {"since": since}
        with self._pool.connection() as conn:
            # $ per component sums only usd_saved (the blended-price estimate). Steps recorded before it existed
            # carry no estimate and add $0; their list-price usd_uncached is deliberately not used (one price).
            comps = conn.execute(STAGE_STATS_SQL.format(where=""), {**p, "component": ""}).fetchall()
            acts = conn.execute(STAGE_ACTIONS_SQL.format(where=""), {**p, "component": ""}).fetchall()
            decs = conn.execute(STAGE_DECISIONS_SQL.format(where=""), {**p, "component": ""}).fetchall()
            subs = conn.execute(SUBSTAGE_SQL.format(where=""), p).fetchall()
            total = requests if requests is not None else conn.execute(
                "SELECT COUNT(DISTINCT request_id) FROM cc_trace_steps WHERE created_at >= %(since)s", p).fetchone()[0]
            recent = conn.execute(
                """SELECT request_id, MIN(created_at), MAX(conversation_id),
                          MAX(detail->>'model') FILTER (WHERE component = 'provider_policy'),
                          MAX(decision) FILTER (WHERE component = 'forward'),
                          COALESCE(SUM(GREATEST(tokens_before - tokens_after, 0)) FILTER (WHERE action = 'applied'), 0),
                          BOOL_OR(action = 'blocked'), BOOL_OR(action = 'error')
                   FROM cc_trace_steps WHERE created_at >= %(since)s
                   GROUP BY request_id ORDER BY MIN(created_at) DESC LIMIT 50""", p).fetchall() if detail else []
            tm = conn.execute(TIMING_WINDOW_SQL, p).fetchone() if detail else None
        timing = None
        if tm and tm[0]:
            def pq(i):
                return {"p50": round(float(tm[i]), 1) if tm[i] is not None else None,
                        "p95": round(float(tm[i + 1]), 1) if tm[i + 1] is not None else None}
            timing = {"requests": int(tm[0]), "since": tm[1].isoformat() if tm[1] else None,
                      "cc_pre_ms": pq(2), "upstream_ttfb_ms": pq(4), "total_ms": pq(6)}
        return {
            "timing": timing,
            "components": [_stage_row(r) for r in comps],
            "actions": [{"component": r[0], "action": r[1], "requests": r[2]} for r in acts],
            "decisions": [_decision_row(r) for r in decs],
            "substages": [tuple(r) for r in subs],
            "requests": int(total or 0),
            "recent": [{"request_id": str(r[0]), "created_at": r[1].isoformat(), "conversation_id": r[2] or "",
                        "model": r[3] or "", "forward": r[4] or "", "tokens_saved": int(r[5] or 0),
                        "blocked": bool(r[6]), "error": bool(r[7])} for r in recent],
        }

    def _run_family(self, conn, run_id: str, spend: bool = False) -> list:
        """cc_runs rows of a run and its subagent runs (the run first); [] for an unknown run. With `spend`, each
        row is followed by its lifetime spend computed from its usage rows (_run_dict applies it): every page
        that shows a run's cost or misses asks for it."""
        rows = self._runs_query(conn, _RUN_FAMILY_SQL, {"id": run_id}).fetchall()
        if not rows or str(rows[0][0]) != run_id:
            return []
        return self._with_spend(conn, rows) if spend else rows

    @staticmethod
    def _with_spend(conn, rows: list) -> list:
        """cc_runs rows, each with a trailing dict of its spend from cc_llm_usage (one query, grouped in SQL):
        cost, misses, tokens, LLM / billed / unpriced requests, the ≈ flag and the models used. The stored
        cc_runs cost and miss columns are a write-time cache and are never shown."""
        from context_compiler import spend as sp
        ids = [str(r[0]) for r in rows]
        by = sp.spend(conn, sp.FAMILY_PRE, "m.run_id::text", {"ids": ids}) if ids else {}
        return [list(r[:len(_RUN_KEYS)]) + [sp.as_run_fields(by.get(str(r[0])))] for r in rows]

    def _run_ids(self, conn, run_id: str) -> list:
        """The run's id followed by its subagent runs' ids; [] for an unknown run."""
        rows = self._runs_query(conn, _RUN_FAMILY_SQL, {"id": run_id}).fetchall()
        return [str(r[0]) for r in rows] if rows and str(rows[0][0]) == run_id else []

    @staticmethod
    def _family_spend(conn, roots: list, since=None) -> dict:
        """{root run id: {"own", "lifetime", "window"}} spends of the families of `roots` from cc_llm_usage, in one
        grouped query: the root's own rows, every row of the family, and the family's rows at or after `since`."""
        from context_compiler import spend as sp
        if not roots:
            return {}
        pre = ("u.run_id IN (SELECT k.run_id FROM cc_runs k WHERE k.run_id = ANY(%(roots)s::uuid[]) "
               "OR k.parent_run_id = ANY(%(roots)s::uuid[]))")
        win = "m.created_at >= %(since)s" if since is not None else "FALSE"
        key = (f"{sp.ROOT_KEY} || '|' || (m.run_id::text = {sp.ROOT_KEY})::text || '|' || ({win})::text")
        rows = conn.execute(sp.group_sql(sp.flagged_cte(pre), key, join="LEFT JOIN cc_runs r ON r.run_id = m.run_id"),
                            {"roots": roots, "since": since}).fetchall()
        groups = []
        for g in sp.groups_of(rows):
            root, is_own, in_win = g["key"].split("|")
            groups.append({**g, "key": root + "|lifetime"})
            if is_own == "true":
                groups.append({**g, "key": root + "|own"})
            if in_win == "true":
                groups.append({**g, "key": root + "|window"})
        out: dict = {}
        for k, v in sp.price(groups).items():
            root, part = k.split("|")
            out.setdefault(root, {})[part] = v
        return out

    def query_runs(self, since, limit: int = 100, sort: str = "recent", client: str = "", origin: str = "",
                   namespaces: Optional[list] = None, workspace: str = "ws_default", q: str = "", path: str = "", offset: Optional[int] = None,
                   only_namespace: Optional[str] = None, outcome: str = "", workspaces: Optional[list] = None,
                   owner: str = "") -> list:
        """Root runs in the window. `q` (optional): case-insensitive substring of the run id, title, client, agent name
        or model (one parameter, LIKE wildcards escaped, at most 64 characters, applied before the scope filters).
        `namespaces` (shared mode): keep only runs of `workspace` (a run with no
        attribution is in ws_default) in these namespace ids (a run with no assignment is in ns_unassigned); None: no
        filter, and the SQL is RUN_LIST_SQL unchanged."""
        sql = RUN_LIST_SQL.format(order=RUN_SORTS[sort])
        # sort=cost: the stored cc_runs.cost_usd is a write-time cache (default price for some old rows), while the
        # figure shown is recomputed from cc_llm_usage. Read three times the rows, order them by the shown figure.
        sql_limit = min(limit * 3, 1500) if sort == "cost" and offset is None else limit
        params = {"since": since, "limit": sql_limit, "client": client or "", "origin": origin or "", "path": path or "",
                  "outcome": outcome or ""}
        if offset is not None:
            paged = sql.replace(" LIMIT %(limit)s", ", r.run_id DESC LIMIT %(limit)s OFFSET %(offset)s")
            if paged == sql:  # RUN_LIST_SQL was reformatted: never serve page 1 for every page
                raise RuntimeError("the Runs list SQL has no LIMIT anchor for pagination")
            sql = paged
            params['offset'] = max(0, int(offset))
        if q and q.strip():
            esc = q.strip()[:64].replace(BS, BS + BS).replace("%", BS + "%").replace("_", BS + "_")
            params["q_like"] = "%" + esc + "%"
            sql = sql.replace("\nORDER BY ", RUN_TEXT_FILTER + "\nORDER BY ", 1)
        if namespaces is not None:
            from context_compiler.catalog_store import RUN_SCOPE_FILTER, RUN_WORKSPACE_FILTER, run_set_params
            sql = sql.replace("\nORDER BY ", RUN_SCOPE_FILTER + RUN_WORKSPACE_FILTER + "\nORDER BY ", 1)
            if RUN_SCOPE_FILTER not in sql:  # RUN_LIST_SQL was reformatted: never run it unscoped
                raise RuntimeError("the Runs list SQL has no ORDER BY anchor for the scope filter")
            params.update(run_set_params({"workspace": workspace, "namespaces": namespaces,
                                          **({"workspaces": workspaces} if workspaces is not None else {}),
                                          **({"owner": owner} if owner else {})}))
        elif workspaces is not None:  # the org level (widget `scope: "org"`): every root run of these workspaces
            from context_compiler.catalog_store import RUN_WORKSPACES_FILTER
            sql = sql.replace("\nORDER BY ", RUN_WORKSPACES_FILTER + "\nORDER BY ", 1)
            if RUN_WORKSPACES_FILTER not in sql:  # RUN_LIST_SQL was reformatted: never run it unscoped
                raise RuntimeError("the Runs list SQL has no ORDER BY anchor for the workspace filter")
            params["scope_workspaces"] = [str(w) for w in workspaces]
        elif only_namespace:  # local mode, one schema: the same assignment join as the Runs scope filter (and the tree's count)
            from context_compiler.catalog_store import RUN_SCOPE_FILTER
            sql = sql.replace("\nORDER BY ", RUN_SCOPE_FILTER + "\nORDER BY ", 1)
            if RUN_SCOPE_FILTER not in sql:
                raise RuntimeError("the Runs list SQL has no ORDER BY anchor for the schema filter")
            params["scope_namespaces"] = [only_namespace]
        with self._pool.connection() as conn:
            rows = self._runs_query(conn, sql, params).fetchall()
            fam = self._family_spend(conn, [str(r[0]) for r in rows], since)
        out = []
        for r in rows:
            d = _run_dict(r[:len(_RUN_KEYS)])
            n, cost, misses, warned, comp, comp_added, comp_usd, comp_approx, side, last = r[len(_RUN_KEYS):]
            f = fam.get(d["run_id"]) or {}
            own, life, win = f.get("own"), f.get("lifetime"), f.get("window")
            d.update(_spend_mod().as_run_fields(own))
            # subagents: children spawned by a tool call; side_calls: other children of the session (side
            # calls, other conversations of the main agent). family_ended_at: the family's last activity.
            # total_* (lifetime: every usage row of the family) and window_* (rows in the list's window) are
            # computed from cc_llm_usage; the stored cc_runs cost / miss columns are not used.
            life = life or _spend_mod().empty()
            win = win or _spend_mod().empty()
            d.update(subagents=int(n or 0), side_calls=int(side or 0),
                     family_ended_at=last.isoformat() if last else d["ended_at"],
                     total_cost_usd=round(life["cost_usd"], 6),
                     total_cache_misses=int(life["cache_misses"]),
                     total_miss_cost_usd=round(life["miss_cost_usd"], 6),
                     total_llm_requests=int(life["requests"]), total_billed_requests=int(life["billed_requests"]),
                     total_unpriced_requests=int(life["unpriced_requests"]),
                     total_cost_approximate=bool(life["approximate"]),
                     total_models_used=_spend_mod().models_used(life),
                     window_cost_usd=round(win["cost_usd"], 6), window_cache_misses=int(win["cache_misses"]),
                     window_llm_requests=int(win["requests"]), window_cost_approximate=bool(win["approximate"]),
                     cost_scope="lifetime",
                     total_warnings=d["warned"] + d["blocked"] + int(warned or 0),
                     total_compression_tokens_saved=d["compression_tokens_saved"] + int(comp or 0),
                     total_compression_tokens_added=d["compression_tokens_added"] + int(comp_added or 0),
                     total_compression_usd_saved=round(d["compression_usd_saved"] + float(comp_usd or 0.0), 6),
                     total_compression_approx_requests=d["compression_approx_requests"] + int(comp_approx or 0))
            d["trust"] = _trust_labels().for_run(d)  # again: the lifetime figures above are now on the row
            out.append(d)
        if sort == "cost" and offset is None:  # a page keeps the SQL order (stored estimate): re-sorting it would move rows between pages
            out.sort(key=lambda d: -d["total_cost_usd"])
            out = out[:limit]
        return out

    def query_subagent_runs(self, roots: list) -> list:
        """Sub-agent runs for the Runs heatmap: the child runs (parent_run_id set) of the root runs `roots` (the dicts
        query_runs returned, so the caller's scope already applied), plus any root whose origin is `subagent`. Each row
        is a run dict with its spend from cc_llm_usage, `side_call` (a child not spawned by a tool call), and its
        parent's `parent_agent` / `parent_client` / `parent_title`. Group names come from the caller."""
        parents = {r["run_id"]: r for r in roots}
        out = [{**r, "parent_run_id": r.get("parent_run_id"), "side_call": False} for r in roots if r.get("origin") == "subagent"]
        if parents:
            sql = (f"SELECT {_RUN_COLS} FROM cc_runs WHERE parent_run_id = ANY(%(roots)s::uuid[]) "
                   "ORDER BY started_at DESC LIMIT %(limit)s")
            with self._pool.connection() as conn:
                rows = self._runs_query(conn, sql, {"roots": list(parents), "limit": SUBAGENT_ROWS}).fetchall()
                rows = self._with_spend(conn, rows)
            for row in rows:
                d = _run_dict(row)
                d["side_call"] = not d.get("tool_use_id")
                out.append(d)
        for d in out:
            par = parents.get(d.get("parent_run_id") or "")
            d["parent_client"] = par["client"] if par else ""
            d["parent_agent"] = (par.get("agent_name") or par["client"]) if par else ""
            d["parent_title"] = par.get("title", "") if par else ""
            d["total_cost_usd"] = d["cost_usd"]
            d["total_warnings"] = d["warned"] + d["blocked"]
            d["family_ended_at"] = d["ended_at"]
        return out

    def query_run(self, run_id: str) -> dict | None:
        """GET /api/runs/{id}: the run (lifetime: every usage row of its family), its subagent runs, per-turn
        cost and the cost split, all grouped in SQL from cc_llm_usage and priced by context_compiler.spend (no row
        cap on any total). Cache health is the root's own conversation: its miss count is the one rule's."""
        from context_compiler import spend as sp
        from context_compiler.llm_usage import cache_health
        lim = RUN_AGGREGATE_ROWS
        with self._pool.connection() as conn:
            family = self._run_family(conn, run_id, spend=True)
            if not family:
                return None
            ids = [str(r[0]) for r in family]
            turn_spend = sp.spend(conn, sp.FAMILY_PRE, "COALESCE(m.turn_seq, 0)::text", {"ids": ids})
            turn_meta = conn.execute(RUN_TURN_META_SQL, {"ids": ids}).fetchall()
            own_rows = conn.execute(sp.flagged_cte(sp.FAMILY_PRE) + RUN_OWN_CALLS_SQL,
                                    {"ids": [run_id], "limit": lim}).fetchall()[::-1]  # newest, back in time order
            restarts = self._proxy_restarts(conn, [(c[0],) for c in own_rows])
            classic = conn.execute(RUN_CLASSIC_SPAN_SQL, {"id": run_id}).fetchone()
            first_turn_all = self._child_first_turns(conn, ids[1:])
            tool_calls = _family_tool_calls(conn, ids)  # own savepoint: a failure undoes only this read
            tool_kinds = _family_tool_kinds(conn, ids)
            human_asks = _family_human_asks(conn, ids)
        run, children = _run_dict(family[0]), [_run_dict(k) for k in family[1:]]
        children.sort(key=lambda k: k["started_at"] or "", reverse=True)  # newest subagent first
        turn_list = []
        for turn, started, ended, n_agents in sorted(turn_meta, key=lambda t: t[0] or 0, reverse=True):  # newest first
            ts = turn_spend.get(str(turn or 0)) or sp.empty()
            turn_list.append({"turn_seq": turn or 0, "started_at": started.isoformat(), "ended_at": ended.isoformat(),
                              "requests": int(ts["requests"]), "billed_requests": int(ts["billed_requests"]),
                              "cost_usd": round(ts["cost_usd"], 6), "cache_misses": int(ts["cache_misses"]),
                              "cost_approximate": bool(ts["approximate"]), "agents": int(n_agents or 0)})
        own = [{"time": ts, "model": model, "input_tokens": inp, "cache_read_tokens": cr, "cache_write_tokens": cw,
                "cache_write_1h_tokens": cw1h, "output_tokens": out, "miss": bool(miss)}
               for ts, model, inp, cr, cw, cw1h, out, miss in own_rows]
        for k in children:
            k["first_turn"] = first_turn_all.get(k["run_id"])
        life = sp.merge(turn_spend.values())
        fam = [run] + children
        n_sub = sum(1 for k in children if k.get("tool_use_id"))
        health = cache_health(own, restarts)
        # The count and cost are the rule's over every own row (own_rows may be capped; causes come from them).
        health.update(misses=run["cache_misses"], miss_cost=run["miss_cost_usd"])
        return {"run": {**run, "subagents": n_sub, "side_calls": len(children) - n_sub,
                        "status": _run_status(run), "total_tool_calls": tool_calls,
                        "cost_scope": "lifetime", "total_cost_usd": round(life["cost_usd"], 6),
                        "total_cache_misses": int(life["cache_misses"]),
                        "total_miss_cost_usd": round(life["miss_cost_usd"], 6),
                        "total_llm_requests": int(life["requests"]),
                        "total_billed_requests": int(life["billed_requests"]),
                        "total_unpriced_requests": int(life["unpriced_requests"]),
                        "total_cost_approximate": bool(life["approximate"]),
                        "total_models_used": sp.models_used(life),
                        "total_compression_tokens_saved": sum(k["compression_tokens_saved"] for k in fam),
                        "total_compression_tokens_added": sum(k["compression_tokens_added"] for k in fam),
                        "total_compression_usd_saved": round(sum(k["compression_usd_saved"] for k in fam), 6),
                        "total_compression_approx_requests": sum(k["compression_approx_requests"] for k in fam)},
                "children": children, "turns": turn_list, "tool_kinds": tool_kinds, "human_asks": human_asks,
                "cost_split": {"input": round(life["cost_input"], 6), "cache_read": round(life["cost_cache_read"], 6),
                               "cache_write": round(life["cost_cache_write"], 6),
                               "output": round(life["cost_output"], 6)},
                "cache_health": health, "truncated": len(own_rows) >= lim,
                "classic_span_id": str(classic[0]) if classic else None}

    def query_run_requests(self, run_id: str, turn: int | None = None, agent: str = "",
                           can_view_content: bool = False) -> dict | None:
        with self._pool.connection() as conn:
            ids = self._run_ids(conn, run_id)
            if not ids:
                return None
            if agent:
                if agent.lower() not in ids:
                    return {"requests": [], "truncated": False}
                ids = [agent.lower()]
            out = self._requests_of(conn, ids, turn)
            try:  # embedded runs: the per-request content state (opt-in capture); a failure costs only this field
                from context_compiler import embedded_content
                embedded_content.read_states(conn, out["requests"], can_view_content)
            except Exception as e:  # noqa: BLE001
                conn.rollback()
                logger.warning("embedded content state not read: %s", type(e).__name__)
            from context_compiler import spend as sp
            tot = sp.spend(conn, sp.FAMILY_PRE, "'all'", {"ids": ids, "turn": turn},
                           post="(%(turn)s::int IS NULL OR m.turn_seq = %(turn)s::int)").get("all") or sp.empty()
        out["requests"].reverse()  # newest first (the internal helper stays in time order)
        # The panel's totals: every usage row of the selection (lifetime), not the sum of the rows listed.
        out["totals"] = {"scope": "lifetime", "cost_usd": round(tot["cost_usd"], 6), "requests": int(tot["requests"]),
                         "billed_requests": int(tot["billed_requests"]), "cache_misses": int(tot["cache_misses"]),
                         "miss_cost_usd": round(tot["miss_cost_usd"], 6),
                         "unpriced_requests": int(tot["unpriced_requests"]), "approximate": bool(tot["approximate"])}
        return out

    @staticmethod
    def _child_first_turns(conn, child_ids: list) -> dict:
        """child run id -> turn of its first request (the turn that spawned it), uncapped (one row per child)."""
        if not child_ids:
            return {}
        rows = conn.execute(CHILD_FIRST_TURN_SQL, {"ids": child_ids}).fetchall()
        return {str(r[0]): int(r[1] or 0) for r in rows}

    @staticmethod
    def _timeline_spans(conn, ids: list) -> list:
        """The newest TIMELINE_ROWS tool / agent / run spans of the runs `ids`, in time order."""
        rows = conn.execute(TIMELINE_SPANS_SQL, {"ids": ids, "limit": TIMELINE_ROWS}).fetchall()
        return sorted(rows, key=lambda r: (r[5] is None, r[5]))

    def query_run_timeline(self, run_id: str, order: str = "desc") -> dict | None:
        """GET /api/runs/{id}/timeline: the run's and its subagent runs' tool calls, requests and subagent
        runs, grouped by turn (run_timeline.build_timeline). Every read is by run id (indexed)."""
        from context_compiler.run_timeline import build_timeline
        with self._pool.connection() as conn:
            family = self._run_family(conn, run_id, spend=True)
            if not family:
                return None
            ids = [str(r[0]) for r in family]
            reqs = self._requests_of(conn, ids, None, TIMELINE_ROWS)
            spans = self._timeline_spans(conn, ids)
            prompts = conn.execute(TIMELINE_PROMPTS_SQL, {"id": run_id, "limit": TIMELINE_ROWS}).fetchall()[::-1]
            first_turns = self._child_first_turns(conn, ids[1:])
            turn_totals = self._turn_totals(conn, ids)
        run, children = _run_dict(family[0]), [_run_dict(k) for k in family[1:]]
        out = build_timeline(run, children, reqs["requests"], spans, {int(t): text for t, text in prompts},
                             first_turns=first_turns, truncated=reqs["truncated"] or len(spans) >= TIMELINE_ROWS,
                             order=order, turn_totals=turn_totals)
        out["cost_scope"] = "lifetime"
        out["total_cost_usd"] = round(sum(float(t["cost_usd"]) for t in turn_totals.values()), 6)
        out["usage_rows"], out["usage_total"] = reqs["usage_rows"], reqs["usage_total"]
        return out

    def query_run_tool_call(self, run_id: str, span_id: str, can_view_content: bool) -> dict | None:
        """GET /api/runs/{id}/tool-calls/{span}: a tool span of the run family, and its captured command (cc_content,
        source_type 'tool_command', packet_id = span id) only when `can_view_content`. None when not in the family."""
        from context_compiler.tool_command_capture import SOURCE_TYPE
        with self._pool.connection() as conn:
            family = self._run_family(conn, run_id)
            if not family:
                return None
            ids = [str(r[0]) for r in family]
            sql = ("SELECT name, {head} FROM cc_spans WHERE span_id = %s AND kind = 'tool' "
                   "AND run_id::text = ANY(%s)")
            try:
                row = conn.execute(sql.format(head="command_head"), (span_id, ids)).fetchone()
            except Exception as e:
                if type(e).__name__ != "UndefinedColumn":  # a cc_spans not yet migrated: the row without a head
                    raise
                conn.rollback()
                row = conn.execute(sql.format(head="NULL::text"), (span_id, ids)).fetchone()
            if row is None:
                return None
            c = None
            if can_view_content:
                c = conn.execute("SELECT original_text, protection FROM cc_content WHERE packet_id = %s "
                                 "AND source_type = %s ORDER BY created_at DESC LIMIT 1",
                                 (span_id, SOURCE_TYPE)).fetchone()
        out = {"span_id": span_id, "name": row[0], "command_head": row[1], "command": None}
        if not can_view_content:
            out["command_state"] = "withheld"
        elif c is None:
            out["command_state"] = "not_recorded"
        elif c[1] == "sealed":
            text = str(c[0] or "")
            out["command"], out["command_state"] = (text if text.startswith("[SEALED") else None), "sealed"
        elif c[1] in ("redacted", "tokenized"):
            out["command"], out["command_state"] = c[0], "stored"
        else:  # encrypted (ciphertext), or anything unexpected: never shown
            out["command_state"] = "encrypted" if c[1] == "encrypted" else "withheld"
        return out

    @staticmethod
    def _turn_totals(conn, ids: list) -> dict:
        """{turn_seq: requests, cost, misses, ≈ flag, first / last row} over every usage row of the runs `ids`."""
        from context_compiler import spend as sp
        by = sp.spend(conn, sp.FAMILY_PRE, "COALESCE(m.turn_seq, 0)::text", {"ids": ids})
        out = {}
        for turn, started, ended, _agents in conn.execute(RUN_TURN_META_SQL, {"ids": ids}).fetchall():
            t = by.get(str(turn or 0)) or sp.empty()
            out[int(turn or 0)] = {"requests": int(t["requests"]), "cost_usd": t["cost_usd"],
                                   "cache_misses": int(t["cache_misses"]), "approximate": bool(t["approximate"]),
                                   "started_at": started, "ended_at": ended}
        return out

    def query_run_health(self, run_id: str) -> dict | None:
        """GET /api/runs/{id}/health: tool latency/failures, agents and turn health of the run family
        (run_health.build_health). Every read is by run id (indexed)."""
        from context_compiler.run_health import build_health
        with self._pool.connection() as conn:
            family = self._run_family(conn, run_id, spend=True)
            if not family:
                return None
            ids = [str(r[0]) for r in family]
            reqs = self._requests_of(conn, ids, None, TIMELINE_ROWS)
            spans = self._timeline_spans(conn, ids)
            stats = conn.execute(HEALTH_TOOL_STATS_SQL, {"ids": ids}).fetchall()
            slowest = conn.execute(HEALTH_SLOWEST_SQL, {"ids": ids}).fetchall()
        run, children = _run_dict(family[0]), [_run_dict(k) for k in family[1:]]
        return build_health(run, children, reqs["requests"], spans, stats, slowest,
                            truncated=reqs["truncated"] or len(spans) >= TIMELINE_ROWS)

    #: How long a "no command_head column" answer is kept before the schema is asked again (a migration may add it).
    _COMMAND_HEAD_RECHECK_S = 60.0

    def _spans_have_command_head(self, conn) -> bool:
        """Whether cc_spans has a `command_head` column (information_schema, current schema). A positive answer is
        kept; a negative one for `_COMMAND_HEAD_RECHECK_S`; a failed check (rolled back) is not kept."""
        now = _monotonic()
        known = getattr(self, "_command_head", None)  # (have, asked at)
        if known is not None and (known[0] or now - known[1] < self._COMMAND_HEAD_RECHECK_S):
            return known[0]
        try:
            have = conn.execute(
                """SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_spans' AND column_name = 'command_head'""").fetchone() is not None
            conn.rollback()
        except Exception as e:
            logger.warning("could not read cc_spans columns: %s", type(e).__name__)
            try:
                conn.rollback()
            except Exception:
                pass
            return False
        self._command_head = (have, now)
        return have

    def _time_use_inputs(self, conn, roots: list) -> dict:
        """{run id: {"run", "calls", "tools", "running", "unpriced", "truncated"}} (the shape `time_use` takes) of the
        families of `roots` ((run_id, started_at, ended_at) of runs, root or subagent): the window is the run's own
        (an open run ends now); a run's family is itself and its subagent runs. Model calls are the family's usage
        rows (relays left out, at most TIME_USE_CALL_CAP, oldest first) with the estimated recache cost of each
        (`time_use.calls_from_rows`); tool spans are the family's `kind = 'tool'` spans labelled by `command_head`
        (the tool name when absent or NULL). An open tool span counts only for a running run (an ended run's open
        span is a tool that never reported back). `truncated` when a row cap cut the data."""
        from datetime import datetime, timezone
        from context_compiler import spend as sp
        from context_compiler import time_use as tu
        if not roots:
            return {}
        now = datetime.now(timezone.utc)
        root_ids = [str(r[0]) for r in roots]
        fam = conn.execute("SELECT run_id, parent_run_id FROM cc_runs "
                           "WHERE run_id = ANY(%(r)s::uuid[]) OR parent_run_id = ANY(%(r)s::uuid[])",
                           {"r": root_ids}).fetchall()
        asked = set(root_ids)
        # each family run belongs to the requested run it is, else to its requested parent
        root_of = {str(rid): (str(rid) if str(rid) in asked else str(parent)) for rid, parent in fam}
        ids = list(root_of)
        out, end_of = {}, {}
        for rid, start, end in roots:
            end_of[str(rid)] = end or now
            out[str(rid)] = {"run": tu.run_input(start, end or now), "calls": [], "tools": [], "running": end is None,
                             "unpriced": 0, "truncated": False}
        if not ids:
            return out
        relay = sp.NOT_RELAY.replace("m.request_id", "u.request_id")
        rows = conn.execute(f"""SELECT u.run_id, u.created_at, u.latency_ms, COALESCE(u.model, ''),
            GREATEST(COALESCE(u.cache_write_tokens, 0), 0),
            LEAST(GREATEST(COALESCE(u.cache_write_1h_tokens, 0), 0), GREATEST(COALESCE(u.cache_write_tokens, 0), 0))
            FROM cc_llm_usage u WHERE u.run_id = ANY(%(ids)s::uuid[]) AND {relay}
            ORDER BY u.created_at, u.id LIMIT %(lim)s""", {"ids": ids, "lim": TIME_USE_CALL_CAP + 1}).fetchall()
        capped = len(rows) > TIME_USE_CALL_CAP
        by_run: dict = {}
        for r in rows[:TIME_USE_CALL_CAP]:
            by_run.setdefault(str(r[0]), []).append((str(r[0]),) + tuple(r[1:]))
        for run_id, run_rows in by_run.items():
            root = root_of.get(run_id)
            if root is None:
                continue
            calls, unpriced = tu.calls_from_rows(run_rows)
            out[root]["calls"].extend(calls[run_id])
            out[root]["unpriced"] += unpriced
        for v in out.values():
            v["truncated"] = capped
        label = ("COALESCE(NULLIF(command_head, ''), NULLIF(name, ''), 'tool')" if self._spans_have_command_head(conn)
                 else "COALESCE(NULLIF(name, ''), 'tool')")
        spans = conn.execute(f"""SELECT run_id, start_time, end_time, {label} FROM cc_spans
            WHERE run_id = ANY(%(ids)s::uuid[]) AND kind = 'tool' ORDER BY start_time LIMIT %(lim)s""",
                             {"ids": ids, "lim": TIME_USE_SPAN_CAP + 1}).fetchall()
        if len(spans) > TIME_USE_SPAN_CAP:
            spans = spans[:TIME_USE_SPAN_CAP]
            for v in out.values():
                v["truncated"] = True
        for run_id, start, end, name in spans:
            root = root_of.get(str(run_id))
            if root is None:
                continue
            if end is None:
                if not out[root]["running"]:
                    continue
                end = end_of[root]
            out[root]["tools"].append(tu.tool_input(start, end, name))
        return out

    def query_run_time_use(self, run_id: str) -> dict | None:
        """GET /api/runs/{id}/time-use: where the run family's wall-clock went (`context_compiler.time_use`, Rust
        `cc_analytics::time_use`), plus `copy.idle`. Every read is by run id (indexed)."""
        from context_compiler import time_use as tu
        if not tu.available():
            return {"run_id": run_id, **tu.UNAVAILABLE}
        with self._pool.connection() as conn:
            family = self._run_family(conn, run_id)
            if not family:
                return None
            root = dict(zip(_RUN_KEYS, family[0]))
            who = {"client": root["client"] or "", "client_label": client_label(root["client"] or "")}
            if not root["started_at"]:
                return {"run_id": run_id, **who, "available": False, "reason": "the run has no start time"}
            inp = self._time_use_inputs(conn, [(run_id, root["started_at"], root["ended_at"])])[run_id]
        running, unpriced, truncated = inp.pop("running"), inp.pop("unpriced"), inp.pop("truncated")
        return {"run_id": run_id, **who, **tu.run_time_use(inp, running, unpriced=unpriced, truncated=truncated)}

    # ── Delegation and plans (agent-planning Task 4; Rust: cc_analytics::delegation, cc_rules::plan_shape) ──

    #: The family CTE of the delegation reads (params roots, wss: each root and its workspace). A descendant with its
    #: OWN cc_run_workspaces row naming another workspace than its root's is left out with its whole subtree (defence
    #: in depth: no path creates one today, see the Task 4 report); `cut` lists the left-out tops (ids never returned).
    _FAMILY_CTE = f"""WITH RECURSIVE fam(run_id, depth, ws, root) AS (
            SELECT x.run_id, 0, x.ws, x.run_id FROM unnest(%(roots)s::uuid[], %(wss)s::text[]) AS x(run_id, ws)
            WHERE EXISTS (SELECT 1 FROM cc_runs c WHERE c.run_id = x.run_id)
            UNION
            SELECT k.run_id, f.depth + 1, f.ws, f.root FROM cc_runs k JOIN fam f ON k.parent_run_id = f.run_id
            LEFT JOIN cc_run_workspaces kw ON kw.run_id = k.run_id
            WHERE f.depth < {DELEGATION_MAX_DEPTH} AND k.run_id <> ALL(%(roots)s::uuid[])
              AND (kw.workspace_id IS NULL OR kw.workspace_id = f.ws)),
        cut AS (SELECT DISTINCT k.run_id, f.root FROM cc_runs k JOIN fam f ON k.parent_run_id = f.run_id
            JOIN cc_run_workspaces kw ON kw.run_id = k.run_id
            WHERE kw.workspace_id <> f.ws AND k.run_id <> ALL(%(roots)s::uuid[]))
        """

    @staticmethod
    def _root_workspaces(conn, root_ids: list) -> list:
        """The workspace of each root, in order: catalog_store.workspace_of_run (nearest attributed ancestor, else
        ws_default) for one run; for many (summary roots, which have no parent) their own row, else ws_default."""
        from context_compiler import catalog_store as store
        if len(root_ids) == 1:
            return [store.workspace_of_run(conn, root_ids[0])]
        own = dict(conn.execute("SELECT run_id::text, workspace_id FROM cc_run_workspaces "
                                "WHERE run_id = ANY(%(r)s::uuid[])", {"r": root_ids}).fetchall())
        return [own.get(r, "ws_default") for r in root_ids]

    def attach_workspaces(self, runs: list, workspaces: list) -> None:
        """Add `workspace` ({"id", "name"}) to each root run row of a department or org list: the run's own
        attribution, else ws_default (the same rule as the run set). Best effort: a failed read leaves the rows as they are."""
        try:
            with self._pool.connection() as conn:
                own = dict(conn.execute("SELECT run_id::text, workspace_id FROM cc_run_workspaces WHERE run_id = ANY(%s::uuid[])",
                                        ([r["run_id"] for r in runs],)).fetchall())
                names = dict(conn.execute("SELECT workspace_id, name FROM cc_workspaces WHERE workspace_id = ANY(%s)",
                                          (list(workspaces) + ["ws_default"],)).fetchall())
                conn.rollback()
            for r in runs:
                wid = own.get(str(r["run_id"]), "ws_default")
                r["workspace"] = {"id": wid, "name": names.get(wid) or wid}
        except Exception as e:  # noqa: BLE001
            logger.warning("run workspaces not attached: %s", type(e).__name__)

    def _descendants(self, conn, root_ids: list, cap: int) -> tuple:
        """(cc_runs rows (_RUN_COLS) of `root_ids` and their descendants, redacted count). Recursive on parent_run_id,
        at most DELEGATION_MAX_DEPTH levels (a cycle stops there), at most `cap` rows (the caller asks cap + 1 to tell
        a cut). Roots come first. A descendant attributed to another workspace than its root's is left out with its
        subtree and only counted (`redacted`): its id and cost never enter the answer."""
        params = {"roots": root_ids, "wss": self._root_workspaces(conn, root_ids), "cap": cap}
        rows = self._runs_query(conn, self._FAMILY_CTE + f"""SELECT {_RUN_COLS} FROM cc_runs WHERE run_id IN (
                SELECT run_id FROM fam GROUP BY run_id ORDER BY MIN(depth), run_id LIMIT %(cap)s)
            ORDER BY run_id <> ALL(%(roots)s::uuid[]), started_at, run_id""", params).fetchall()
        redacted = int(conn.execute(self._FAMILY_CTE + "SELECT COUNT(*) FROM cut", params).fetchone()[0] or 0)
        # Under the tenant role (shared mode) another workspace's cc_run_workspaces row is invisible, so the CTE
        # cannot see it: ask again outside the role, for these ids only, and drop those runs with their subtrees.
        ws_of = dict(zip(root_ids, params["wss"]))
        parent = {str(r[0]): (str(r[1]) if r[1] else None) for r in rows}

        def root_of(rid):
            seen = set()
            while rid not in ws_of and rid in parent and rid not in seen:
                seen.add(rid)
                rid = parent[rid]
            return rid
        foreign = self._foreign_runs([rid for rid in parent if rid not in ws_of],
                                     {rid: ws_of.get(root_of(rid)) for rid in parent if rid not in ws_of})
        if foreign:
            gone = set()
            for rid in parent:
                x, seen = rid, set()
                while x is not None and x not in ws_of and x not in seen:
                    if x in foreign:
                        gone.add(rid)
                        break
                    seen.add(x)
                    x = parent.get(x)
            rows = [r for r in rows if str(r[0]) not in gone]
            # each cut once, as the CTE's `cut` counts it in local mode: a foreign run below another cut is not counted
            redacted += sum(1 for f in foreign if parent.get(f) not in gone)
        return rows, redacted

    def _foreign_runs(self, ids: list, ws_of: dict) -> set:
        """The run ids among `ids` whose own cc_run_workspaces row names another workspace than `ws_of[id]` (their
        root's). Read outside the tenant role (via _system_connection, a rls.SYSTEM_CONNECTION_CALLERS site): the role hides other
        workspaces' rows, and this check only ever REMOVES runs from an answer (ids are never returned)."""
        if not ids:
            return set()
        with self._system_connection() as conn:
            rows = conn.execute("SELECT run_id::text, workspace_id FROM cc_run_workspaces "
                                "WHERE run_id = ANY(%(ids)s::uuid[])", {"ids": ids}).fetchall()
        return {rid for rid, ws in rows if ws_of.get(rid) is not None and ws != ws_of[rid]}

    def _family_sizes(self, conn, root_ids: list) -> dict:
        """{root id: runs in its family} under the same rules as _descendants (for the whole-family cap). In shared
        mode it over-counts (another workspace's rows are invisible to the CTE), which only makes the cap conservative."""
        params = {"roots": root_ids, "wss": self._root_workspaces(conn, root_ids)}
        return {str(r): int(n) for r, n in conn.execute(
            self._FAMILY_CTE + "SELECT root, COUNT(DISTINCT run_id) FROM fam GROUP BY root", params).fetchall()}

    def _in_callers_workspace(self, conn, run_id: str, runs_filter: Optional[dict]) -> bool:
        """The RUN guard's rule checked again by the query (so the two agree): in shared mode the run's workspace
        (nearest attributed ancestor) must be the caller's; a filter that resolved nothing sees nothing. Local mode
        (None): always."""
        if runs_filter is None:
            return True
        if "workspace" not in runs_filter:
            return bool(runs_filter.get("namespaces")) or "namespaces" not in runs_filter
        return self._root_workspaces(conn, [run_id])[0] == runs_filter["workspace"]

    def _delegation_nodes(self, conn, rows: list, with_time: bool, with_redone: bool = True) -> tuple:
        """(RunNode dicts by run id, run dicts by run id, redone partial) of cc_runs rows: own cost and model calls
        from the spend CTE grouped by run_id, tool errors from the runs' tool spans, redone from
        advisor.redone_run_ids (per parent, over its children; needs the agent spans and tool names, read only
        `with_redone`), own time use from core.time_use when `with_time`. `redone partial`: the agent-span cap cut
        the spans redone is judged on."""
        from context_compiler import delegation as dl
        from context_compiler import spend as sp
        from context_compiler import time_use as tu
        ids = [str(r[0]) for r in rows]
        if not ids:
            return {}, {}, False
        raw = {str(r[0]): r for r in rows}
        i_start, i_end = _RUN_KEYS.index("started_at"), _RUN_KEYS.index("ended_at")
        by = sp.spend(conn, sp.FAMILY_PRE, "m.run_id::text", {"ids": ids})
        runs = {rid: _run_dict(list(r[:len(_RUN_KEYS)]) + [sp.as_run_fields(by.get(rid))]) for rid, r in raw.items()}
        stats = conn.execute(AGENT_TOOL_STATS_SQL, {"ids": ids}).fetchall()
        tools = {str(rid): {"calls": int(calls or 0), "tracked": int(tracked or 0), "errors": int(errors or 0),
                            "last_at": last_at, "open_start": open_start, "last_status": last}
                 for rid, calls, tracked, errors, last_at, open_start, last in stats if int(calls or 0)}
        redone: set = set()
        partial = False
        if with_redone:
            from context_compiler.advisor import redone_run_ids
            from context_compiler.run_health import agent_outcomes, span_events
            spans = conn.execute(AGENT_SPANS_SQL, {"ids": ids, "limit": AGENT_SPANS_LIMIT}).fetchall()
            partial = len(spans) >= AGENT_SPANS_LIMIT
            names: dict = {}
            for rid, name, n in conn.execute(ADVISOR_TOOL_NAMES_SQL, {"ids": ids}).fetchall():
                names.setdefault(str(rid), {})[str(name)] = int(n or 0)
            kids: dict = {}
            for rid, d in runs.items():
                if d["parent_run_id"] in runs:
                    kids.setdefault(d["parent_run_id"], []).append(d)
            events = span_events(spans)
            for parent, children in kids.items():
                status = {a["run_id"]: a["status"] for a in agent_outcomes(runs[parent], children, events, tools)}
                redone |= redone_run_ids(children, status, names)
        times: dict = {}
        if with_time:
            inputs = self._time_use_inputs(conn, [(rid, raw[rid][i_start], raw[rid][i_end]) for rid in ids
                                                  if raw[rid][i_start] is not None])
            for rid, inp in inputs.items():
                running, unpriced, trunc = inp.pop("running"), inp.pop("unpriced"), inp.pop("truncated")
                t = tu.run_time_use(inp, running, unpriced=unpriced, truncated=trunc)
                times[rid] = ({k: t.get(k) for k in DELEGATION_TIME_KEYS} if t.get("available") else None)
        nodes = {}
        for rid, d in runs.items():
            label = d.get("agent_type") or d.get("agent_name") or ("main" if not d["parent_run_id"] else "(unnamed)")
            nodes[rid] = dl.run_node(rid, d["parent_run_id"], label, d.get("client") or "", raw[rid][i_start],
                                     raw[rid][i_end], d["cost_usd"], d["llm_requests"],
                                     (tools.get(rid) or {}).get("errors", 0), rid in redone, times.get(rid))
        return nodes, runs, partial

    @_timeboxed(lambda run_id, runs_filter=None: {"run_id": run_id})
    def query_run_delegation(self, run_id: str, runs_filter: Optional[dict] = None) -> dict | None:
        """GET /api/runs/{id}/delegation: the delegation tree of the run (the run and every descendant, at most
        DELEGATION_NODE_CAP nodes) with each node's own cost, model calls, tool errors, redone flag and own time use,
        the per sub-agent type statistics and the run's client. Attribution (M1): a node's cost is its own calls only,
        and the sum over nodes equals the family cost over ALL descendants (`family_scope`; the spend pages use the
        root and its direct children, Decision 24). Descendants of another workspace are left out (`redacted_descendants`).
        `runs_filter`: the caller's run set (shared mode); a run outside it is None, as the RUN guard answers."""
        from context_compiler import delegation as dl
        from context_compiler import spend as sp
        from context_compiler import time_use as tu
        if not dl.available():
            return {"run_id": run_id, **dl.UNAVAILABLE}
        with_time = tu.available()
        with self._pool.connection() as conn:
            self._timebox(conn)
            if not self._in_callers_workspace(conn, run_id, runs_filter):
                return None
            rows, redacted = self._descendants(conn, [run_id], DELEGATION_NODE_CAP + 1)
            if not rows or str(rows[0][0]) != run_id:
                return None
            cut = len(rows) > DELEGATION_NODE_CAP
            rows = rows[:DELEGATION_NODE_CAP]
            nodes, runs, partial = self._delegation_nodes(conn, rows, with_time)
            fam = sp.spend(conn, sp.FAMILY_PRE, "'family'", {"ids": list(nodes)}).get("family") or sp.empty()
        d = dl.tree(run_id, list(nodes.values()))
        client = runs[run_id].get("client") or ""
        return {"run_id": run_id, "available": True, "client": client, "client_label": client_label(client), **d,
                "family_cost_usd": round(fam["cost_usd"], 6), "family_scope": dl.FAMILY_SCOPE,
                "family_scope_note": dl.FAMILY_SCOPE_NOTE, "attribution": dl.ATTRIBUTION,
                "redacted_descendants": redacted, "redacted_note": REDACTED_NOTE,
                "types": dl.types([n for rid, n in nodes.items() if rid != run_id]),
                "tool_error_rate_basis": dl.TOOL_ERROR_RATE_BASIS,
                "time": "available" if with_time else "not available",
                "truncated": cut, "redone_partial": partial, "node_cap": DELEGATION_NODE_CAP}

    @staticmethod
    def _plan_recorder_start(conn):
        """When the recorder wrote its first snapshot (a datetime), or None when it never has. The primary key is
        monotonic with created_at, so this is one index probe. Under row-level security the caller sees only its own
        rows, so the start can only come out later (more runs read "not recorded"), never earlier."""
        try:
            row = conn.execute("SELECT created_at FROM cc_plan_snapshots ORDER BY id LIMIT 1").fetchone()
            return row[0] if row else None
        except Exception:
            return None

    @staticmethod
    def _plan_run_recorded(started_at, has_rows: bool, recorder_start) -> bool:
        """The per-run rule (see the comment above `_plan_recorder_start`'s class constants): rows, or started after capture began."""
        if has_rows:
            return True
        try:
            if recorder_start is None or not started_at:
                return False
            from datetime import datetime
            at = datetime.fromisoformat(started_at) if isinstance(started_at, str) else started_at
            return at >= recorder_start
        except Exception:
            return False

    @staticmethod
    def _plan_rows(conn, ids: list) -> dict:
        """{run id: [snapshot rows]} of cc_plan_snapshots, oldest first (at most PLAN_SNAPSHOT_ROWS rows)."""
        out: dict = {}
        rows = conn.execute("""SELECT run_id, tool, kind, items, pending, in_progress, completed, other, statuses,
                turn_seq, created_at, span_id FROM cc_plan_snapshots WHERE run_id = ANY(%(ids)s::uuid[])
                ORDER BY run_id, created_at, id LIMIT %(lim)s""", {"ids": ids, "lim": PLAN_SNAPSHOT_ROWS}).fetchall()
        for r in rows:
            out.setdefault(str(r[0]), []).append(r)
        return out

    @_timeboxed(lambda run_id, runs_filter=None, can_view_content=False: {"run_id": run_id})
    def query_run_plan(self, run_id: str, runs_filter: Optional[dict] = None,
                       can_view_content: bool = False) -> dict | None:
        """GET /api/runs/{id}/plan: per run of the family (the run, then each sub-agent; the same family as
        /delegation, other-workspace descendants left out), the stored plan snapshots (counts only), plan metrics and
        plan-versus-actual findings. `recorded` is false for a run with no snapshot; the proxy recorder is not wired
        yet, so `no_plan` is never reported and the note says "not recorded"."""
        from context_compiler import delegation as dl
        from context_compiler import spend as sp
        if not dl.available():
            return {"run_id": run_id, **dl.UNAVAILABLE}
        with self._pool.connection() as conn:
            self._timebox(conn)
            if not self._in_callers_workspace(conn, run_id, runs_filter):
                return None
            rows, redacted = self._descendants(conn, [run_id], DELEGATION_NODE_CAP + 1)
            if not rows or str(rows[0][0]) != run_id:
                return None
            cut = len(rows) > DELEGATION_NODE_CAP
            rows = rows[:DELEGATION_NODE_CAP]
            bodies = self._plan_bodies(conn, rows, can_view_content)
        return {**bodies[0], "available": True, "recorder_live": any(b["recorded_era"] for b in bodies), "agents": bodies[1:],
                "redacted_descendants": redacted, "redacted_note": REDACTED_NOTE, "truncated": cut}

    @staticmethod
    def _plan_titles(conn, snaps: dict) -> dict:
        """{span id: (titles | None, state)} of the captured plan text (cc_content, source_type 'plan_text', packet_id =
        the snapshot's span id). States: stored (redacted titles), sealed (the marker is not shown as titles),
        encrypted (never shown: the dashboard does not decrypt), not_recorded."""
        from context_compiler.plan_text_capture import SOURCE_TYPE
        spans = sorted({str(r[11]) for rows in snaps.values() for r in rows if r[11]})
        out: dict = {}
        if not spans:
            return out
        for pid, text, prot in conn.execute(
                "SELECT DISTINCT ON (packet_id) packet_id, original_text, protection FROM cc_content "
                "WHERE packet_id = ANY(%s) AND source_type = %s ORDER BY packet_id, created_at DESC",
                (spans, SOURCE_TYPE)).fetchall():
            if prot == "redacted":  # the capture never tokenizes (no vault), so a tokenized row is not ours to show
                out[str(pid)] = ([t for t in str(text or "").split("\n") if t], "stored")
            else:
                out[str(pid)] = (None, "sealed" if prot == "sealed" else "encrypted" if prot == "encrypted" else "withheld")
        return out

    def _plan_bodies(self, conn, rows: list, with_titles: bool = False) -> list:
        """The plan body of each run of `rows` (cc_runs rows, root first): stored snapshots (counts only), plan
        metrics and plan-versus-actual findings; `recorded` is false for a run with no snapshot."""
        from context_compiler import delegation as dl
        from context_compiler import spend as sp
        ids = [str(r[0]) for r in rows]
        snaps = self._plan_rows(conn, ids)
        calls: dict = {}
        if ids:  # calls and cost so far at each snapshot, and the calls of a run with no plan (no_plan needs them)
            planned = ids
            cost = sp.spend(conn, sp.FAMILY_PRE, "m.id::text", {"ids": planned})
            for uid, rid, at in conn.execute(
                    "SELECT id, run_id, created_at FROM cc_llm_usage WHERE run_id = ANY(%(ids)s::uuid[]) "
                    "ORDER BY created_at, id LIMIT %(lim)s", {"ids": planned, "lim": PLAN_USAGE_ROWS}).fetchall():
                calls.setdefault(str(rid), []).append((at, (cost.get(str(uid)) or sp.empty())["cost_usd"]))
        recorder_start = self._plan_recorder_start(conn)
        titles = self._plan_titles(conn, snaps) if with_titles else {}

        def one(r) -> dict:
            d = _run_dict(r)
            rid = d["run_id"]
            mine, used = snaps.get(rid) or [], calls.get(rid) or []
            inp, out = [], []
            for (_r, tool, kind, items, pend, prog, done, other, statuses, turn, at, span) in mine:
                before = [c for c in used if c[0] <= at]
                inp.append({"tool": tool, "kind": kind, "items": int(items or 0), "pending": int(pend or 0),
                            "in_progress": int(prog or 0), "completed": int(done or 0), "other": int(other or 0),
                            "statuses": [int(s) for s in (statuses or [])], "calls_at": len(before),
                            "cost_at": sum(c[1] for c in before)})
                snap = {"tool": tool, "kind": kind, "items": int(items or 0), "pending": int(pend or 0),
                        "in_progress": int(prog or 0), "completed": int(done or 0),
                        "turn_seq": turn, "at": at.isoformat() if at else None}
                if with_titles:  # a `content` holder: the captured item titles, or why there are none
                    snap["titles"], snap["titles_state"] = titles.get(str(span) if span else "", (None, "not_recorded"))
                else:
                    snap["titles_state"] = "withheld"
                out.append(snap)
            era = self._plan_run_recorded(d["started_at"], bool(mine), recorder_start)
            res = dl.plan(inp, len(used), sum(c[1] for c in used), d["ended_at"] is not None,
                          ask_no_plan=era and not d["parent_run_id"])
            body = {"run_id": rid, "parent_run_id": d["parent_run_id"],
                    "label": d.get("agent_type") or d.get("agent_name") or "", "recorded": bool(mine),
                    "recorded_era": era,
                    "metrics": res["metrics"], "snapshots": out, "divergence": res["divergence"]}
            if not mine and not era:
                body["note"] = dl.NOT_RECORDED
            return body

        return [one(r) for r in rows]

    @_timeboxed(lambda days, runs_filter=None: {"days": days, "per_client": {}, "types": []})
    def query_delegation_summary(self, days: int, runs_filter: Optional[dict] = None) -> dict:
        """GET /api/delegation/summary: per client, over the root runs started in the last `days` days inside the
        caller's run set (newest DELEGATION_SUMMARY_ROOTS), the delegation shape and plan figures (Rust
        `delegation_summary`), and the per sub-agent type statistics. `runs_filter["clients"]` keeps those clients'
        runs. A family is its root and every descendant of the same workspace. The DELEGATION_SUMMARY_NODES cap cuts
        at whole families (newest first; a family that does not fit is dropped whole: `roots_dropped`), never inside
        one. TypeStats' redo rate needs `redone`, so the agent spans are read; when their cap cuts them the redo
        figures are partial (`redone_partial`), which is not `truncated` (no run is missing)."""
        from datetime import datetime, timedelta, timezone
        from context_compiler import delegation as dl
        if not dl.available():
            return dict(dl.UNAVAILABLE)
        vis, params = self._scope_vis(runs_filter)
        params = {**params, "since": datetime.now(timezone.utc) - timedelta(days=days)}
        pick = ""
        clients = (runs_filter or {}).get("clients")
        if clients is not None:
            cs, cp = client_sql(clients, "r.run_id")
            pick, params = " AND " + cs, {**params, **cp}
        with self._pool.connection() as conn:
            self._timebox(conn)
            roots = self._runs_query(conn, "SELECT r.run_id FROM cc_runs r WHERE r.parent_run_id IS NULL "
                                     "AND r.started_at >= %(since)s" + pick + vis +
                                     " ORDER BY r.started_at DESC, r.run_id LIMIT " + str(DELEGATION_SUMMARY_ROOTS + 1),
                                     params).fetchall()
            truncated = len(roots) > DELEGATION_SUMMARY_ROOTS
            root_ids = [str(r[0]) for r in roots[:DELEGATION_SUMMARY_ROOTS]]
            sizes = self._family_sizes(conn, root_ids) if root_ids else {}
            kept, used, dropped = [], 0, 0
            for r in root_ids:  # newest first; whole families only
                n = sizes.get(r, 1)
                if used + n > DELEGATION_SUMMARY_NODES:
                    dropped += 1
                    continue
                kept.append(r)
                used += n
            root_ids, truncated = kept, truncated or dropped > 0
            rows, redacted = self._descendants(conn, root_ids, DELEGATION_SUMMARY_NODES) if root_ids else ([], 0)
            nodes, runs, partial = self._delegation_nodes(conn, rows, with_time=False)
            snaps = self._plan_rows(conn, root_ids) if root_ids else {}
            recorder_start = self._plan_recorder_start(conn)
        kids: dict = {}
        for rid, n in nodes.items():
            if n["parent_run_id"] in nodes:
                kids.setdefault(n["parent_run_id"], []).append(rid)
        per_run, children = [], []
        for root in root_ids:
            if root not in nodes:
                continue
            fam, stack = [], [root]
            while stack:
                x = stack.pop()
                fam.append(nodes[x])
                stack.extend(kids.get(x, ()))
            children.extend(fam[1:])
            t = dl.tree(root, fam)
            mine = snaps.get(root) or []
            # Only the progress metrics are used here: ended=False and no calls/cost, so the end-state findings
            # (abandoned, ran_past_plan, stuck) are never computed for the summary.
            m = dl.plan([{"tool": s[1], "kind": s[2], "items": int(s[3] or 0), "pending": int(s[4] or 0),
                          "in_progress": int(s[5] or 0), "completed": int(s[6] or 0), "other": int(s[7] or 0),
                          "statuses": [int(v) for v in (s[8] or [])]} for s in mine], 0, 0.0, False)["metrics"]
            per_run.append({"client": nodes[root]["client"], "depth": t["depth"], "max_fan_out": t["max_fan_out"],
                            "subagents": t["subagents"], "serial_share": t["serial_share"],
                            "orchestrator_share": t["orchestrator_share"], "planned": bool(mine),
                            "live": self._plan_run_recorded(nodes[root].get("started_at"), bool(mine), recorder_start),
                            "completion": m["last_completion"], "replans": m["replans"]})
        return {"available": True, "days": days, "runs": len(per_run),
                "per_client": dl.summary_per_run_live(per_run),
                "types": dl.types(children), "filtered_by_client": clients is not None,
                "tool_error_rate_basis": dl.TOOL_ERROR_RATE_BASIS, "recorder_live": any(p["live"] for p in per_run),
                "redacted_descendants": redacted, "redacted_note": REDACTED_NOTE, "truncated": truncated,
                "roots_dropped": dropped,
                "redone_partial": partial, "root_cap": DELEGATION_SUMMARY_ROOTS,
                "node_cap": DELEGATION_SUMMARY_NODES}

    def _prompt_runs(self, conn, ids: list) -> tuple:
        """({run id: the `prompt_segments` run dict}, redacted, capped, partial) of the root runs `ids`: each turn's
        figures (cost, calls, cache-miss dollars, tool errors, repeats, retry, ask-first, last reply), the clarity scores
        of the human prompts and the sub-agents spawned (subtree cost and calls, redone). Structure only."""
        from context_compiler import spend as sp

        def ms(t):
            return int(t.timestamp() * 1000) if t is not None else None
        ended: dict = {}
        turns: dict = {}
        spawns: dict = {}
        scores: dict = {}
        redacted, capped, partial = 0, False, False
        if ids:
            for rid, end in conn.execute("SELECT run_id, ended_at FROM cc_runs WHERE run_id = ANY(%(i)s::uuid[])",
                                         {"i": ids}).fetchall():
                ended[str(rid)] = ms(end)
            by = sp.spend(conn, sp.FAMILY_PRE, "m.run_id::text || ':' || COALESCE(m.turn_seq, 0)::text",
                          {"ids": ids})
            keyed = {k: v for k, v in by.items()}
            span_of: dict = {}
            for rid, seq, start, span_id, kind in conn.execute(PROMPT_TURNS_SQL, {"ids": ids}).fetchall():
                t = turns.setdefault((str(rid), int(seq)), {})
                t.update(kind=kind or "", start_ms=ms(start))
                span_of[(str(rid), int(seq))] = str(span_id)
            for rid, seq, first, last in conn.execute(PROMPT_TURN_CALLS_SQL, {"ids": ids}).fetchall():
                t = turns.setdefault((str(rid), int(seq)), {"kind": ""})
                t.setdefault("start_ms", ms(first))
                t["last_reply_ms"] = ms(last)
            head = ("COALESCE(command_head, '')" if self._spans_have_command_head(conn) else "''")
            for rid, seq, errs, reps in conn.execute(PROMPT_TURN_TOOLS_SQL.format(head=head), {"ids": ids}).fetchall():
                t = turns.get((str(rid), int(seq)))
                if t is not None:
                    t["tool_errors"], t["repeated_calls"] = int(errs or 0), int(reps or 0)
            for rid, seq in conn.execute(PROMPT_TURN_RETRY_SQL, {"ids": ids}).fetchall():
                if (str(rid), int(seq)) in turns:
                    turns[(str(rid), int(seq))]["retried"] = True
            asked = {str(r[0]) for r in conn.execute(PROMPT_ASKED_SQL, {"runs": ids, "ids": list(span_of.values())}).fetchall()} \
                if span_of else set()
            for key, span_id in span_of.items():
                if span_id in asked:
                    turns[key]["asked_first"] = True
            for rid, seq, score in conn.execute(PROMPT_SCORES_SQL, {"ids": ids}).fetchall():
                scores.setdefault(str(rid), []).append([int(seq), int(score)])
            for (rid, seq), t in turns.items():
                s = keyed.get(f"{rid}:{seq}") or sp.empty()
                t.update(turn_seq=seq, cost_usd=round(s["cost_usd"], 6), calls=int(s["requests"]),
                         cache_miss_usd=round(s["miss_cost_usd"], 6))
                t.setdefault("start_ms", 0)
            rows, redacted = self._descendants(conn, ids, PROMPT_EFFECT_NODES)
            capped = len(rows) >= PROMPT_EFFECT_NODES
            nodes, _runs, partial = self._delegation_nodes(conn, rows, with_time=False)
            kids: dict = {}
            for rid, n in nodes.items():
                if n["parent_run_id"] in nodes:
                    kids.setdefault(n["parent_run_id"], []).append(rid)

            def subtree(top):
                cost, calls, stack = 0.0, 0, [top]
                while stack:
                    x = stack.pop()
                    cost += nodes[x]["self_cost_usd"]
                    calls += nodes[x]["self_calls"]
                    stack.extend(kids.get(x, ()))
                return cost, calls
            for rid in ids:
                for child in kids.get(rid, ()):
                    cost, calls = subtree(child)
                    spawns.setdefault(rid, []).append({"started_ms": nodes[child]["started_ms"],
                                                       "subtree_cost_usd": cost, "calls": calls,
                                                       "redone": nodes[child]["redone"]})
        runs = {}
        for rid in ids:
            runs[rid] = {"run_id": rid, "run_end_ms": ended.get(rid), "scores": scores.get(rid, []),
                         "spawns": spawns.get(rid, []),
                         "turns": [t for (r, _s), t in sorted(turns.items(), key=lambda kv: kv[0][1]) if r == rid]}
        return runs, redacted, capped, partial

    @staticmethod
    def _timebox(conn) -> None:
        """Bound this transaction's statements to READ_TIMEOUT_MS (SET LOCAL: gone at its end)."""
        conn.execute(f"SET LOCAL statement_timeout = {int(READ_TIMEOUT_MS)}")

    @_timeboxed(lambda minutes, runs_filter=None: {"minutes": minutes, "count": 0, "runs": [], "truncated": False})
    def query_stale_runs(self, minutes: int, runs_filter: Optional[dict] = None) -> dict:
        """GET /api/runs/stale: root runs (inside the caller's run set; `runs_filter["clients"]` narrows by client) that
        still have an open span but whose family shows no usage row and no span activity for `minutes` minutes: the
        client, the last event time and the tool in flight (its name only). No schema change: a query on the last
        activity of each open run. Worded as quiet, never as dead: a proxy cannot tell a finished run from a stopped one."""
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        vis, params = self._scope_vis(runs_filter)
        params = {**params, "cutoff": now - timedelta(minutes=minutes),
                  "open_since": now - timedelta(hours=STALE_OPEN_WINDOW_H)}
        pick = ""
        clients = (runs_filter or {}).get("clients")
        if clients is not None:
            cs, cp = client_sql(clients, "r.run_id")
            pick, params = " AND " + cs, {**params, **cp}
        shared_ws = (runs_filter or {}).get("workspace")
        if shared_ws is not None:
            params["stale_ws"] = shared_ws
        sql = _stale_sql(shared_ws is not None) + pick + vis + f" ORDER BY a.last_at DESC LIMIT {STALE_RUNS_LIMIT + 1}"
        with self._pool.connection() as conn:
            self._timebox(conn)
            rows = self._runs_query(conn, sql, params).fetchall()
        truncated = len(rows) > STALE_RUNS_LIMIT
        out = [{"run_id": str(rid), "client": client or "", "client_label": client_label(client or ""),
                "last_activity_at": last.isoformat(), "idle_s": max(0, int((now - last).total_seconds())),
                "tool_in_flight": (str(tool) if tool and _TOOL_NAME_OK.fullmatch(str(tool)) else None)}
               for rid, client, last, tool in rows[:STALE_RUNS_LIMIT]]
        return {"minutes": minutes, "count": len(out), "runs": out, "truncated": truncated,
                "note": STALE_NOTE.format(n=minutes)}

    @_timeboxed(lambda runs_filter=None: {"window_s": RUNNING_MINUTES * 60, "count": 0, "runs": [], "truncated": False})
    def query_running_runs(self, runs_filter: Optional[dict] = None) -> dict:
        """GET /api/runs/running: root runs (inside the caller's run set; `runs_filter["clients"]` narrows by client)
        active in the last RUNNING_MINUTES minutes, newest activity first, at most RUNNING_LIST_LIMIT, with the true
        `count`. Per run: client, model of the newest call, start and last activity (ISO), the tool in flight (name
        only, validated), the calls so far and their estimated cost (null when no call is recorded). No title, no
        prompt text, no schema change. Unknown values are null, never a stand-in number."""
        from datetime import datetime, timedelta, timezone
        from context_compiler.llm_usage import cost_of
        now = datetime.now(timezone.utc)
        vis, params = self._scope_vis(runs_filter)
        params = {**params, "cutoff": now - timedelta(minutes=RUNNING_MINUTES),
                  "open_since": now - timedelta(minutes=RUNNING_OPEN_SPAN_MAX_MIN)}
        pick = ""
        clients = (runs_filter or {}).get("clients")
        if clients is not None:
            cs, cp = client_sql(clients, "r.run_id")
            pick, params = " AND " + cs, {**params, **cp}
        shared_ws = (runs_filter or {}).get("workspace")
        if shared_ws is not None:
            params["stale_ws"] = shared_ws
        sql = _running_sql(shared_ws is not None) + pick + vis + f" ORDER BY a.last_at DESC, r.run_id LIMIT {RUNNING_LIST_LIMIT}"
        with self._pool.connection() as conn:
            self._timebox(conn)
            rows = self._runs_query(conn, sql, params).fetchall()
            ids = [str(r[0]) for r in rows]
            usage = []
            if ids:
                guard = (" AND NOT EXISTS (SELECT 1 FROM cc_run_workspaces w WHERE w.run_id = x.run_id AND w.workspace_id <> %(stale_ws)s)"
                         if shared_ws is not None else "")
                up = {"ids": ids}
                if shared_ws is not None:
                    up["stale_ws"] = shared_ws
                usage = self._runs_query(conn, RUNNING_USAGE_SQL.format(guard=guard), up).fetchall()
        total = int(rows[0][5]) if rows else 0
        by: dict = {}
        for root, model, n, inp, cr, cw, cw1h, out, newest in usage:
            e = by.setdefault(str(root), {"calls": 0, "cost": 0.0, "model": None, "newest": None})
            e["calls"] += int(n)
            e["cost"] += _usd_or_none(model, inp, out, cr, cw, cw1h, digits=None) or 0.0
            if model and newest is not None and (e["newest"] is None or newest > e["newest"]):
                e["model"], e["newest"] = str(model), newest
        out_rows = []
        for rid, client, started, last, tool, _total in rows:
            u = by.get(str(rid)) or {"calls": 0, "cost": 0.0, "model": None}
            out_rows.append({"run_id": str(rid), "client": client or "", "client_label": client_label(client or ""),
                             "model": u["model"], "started_at": started.isoformat() if started else None,
                             "last_activity_at": last.isoformat(),
                             "tool_in_flight": (str(tool) if tool and _TOOL_NAME_OK.fullmatch(str(tool)) else None),
                             "calls": u["calls"], "cost_usd": round(u["cost"], 6) if u["calls"] else None,
                             "cost_label": "estimate"})
        return {"window_s": RUNNING_MINUTES * 60, "count": total, "runs": out_rows, "truncated": total > len(out_rows),
                "note": RUNNING_NOTE.format(n=RUNNING_MINUTES)}

    def runs_ops_one(self, run_id: str, runs_filter: Optional[dict] = None) -> Optional[dict]:
        """One root run's operations row (state, basis, threshold, ...) inside the caller's run set, or None when it
        has no open activity or is not visible (interventions_api: which actions the run supports)."""
        d = self.query_runs_ops("all", runs_filter, only=run_id)
        return next((r for r in d.get("rows", []) if r.get("run_id") == run_id), None)

    @_timeboxed(lambda view, runs_filter=None, only=None: _runs_ops_empty(view))
    def own_run_stats(self, workspaces: list, owner: str) -> dict:
        """catalog_store.own_run_stats on a pooled connection (the User level's attribution coverage)."""
        from context_compiler.catalog_store import own_run_stats
        with self._pool.connection() as conn:
            out = own_run_stats(conn, workspaces, owner)
            conn.rollback()
        return out

    def query_runs_ops(self, view: str, runs_filter: Optional[dict] = None, only: Optional[str] = None) -> dict:
        """GET /api/runs/ops: rows read here (runs_ops SQL, inside the caller's run set; a child attributed to another
        workspace is left out in shared mode), states and views from the core. A filter that resolved no workspace
        answers nothing (never everything)."""
        from datetime import datetime, timezone
        from context_compiler import stuck_alerts
        from context_compiler.dashboard import runs_ops
        f = runs_filter or {}
        level_set = f.get("workspaces")  # a view level's set (department or org): every workspace it covers
        if runs_filter is not None and f.get("workspace") is None and level_set is None and "namespaces" in f:
            return runs_ops.empty(view)
        now = datetime.now(timezone.utc)
        vis, params = self._scope_vis(runs_filter)
        shared_ws = f.get("workspace")
        shared = shared_ws is not None or level_set is not None
        ops_wss = [str(w) for w in level_set] if level_set is not None else [str(shared_ws)]
        params = {**params, "ops_since": runs_ops.since(now)}
        if shared:
            params["ops_wss"] = ops_wss
        pick = ""
        if f.get("clients") is not None:
            cs, cp = client_sql(f["clients"], "r.run_id")
            pick, params = " AND " + cs, {**params, **cp}
        if only is not None:
            pick, params = pick + " AND r.run_id = %(ops_only)s::uuid", {**params, "ops_only": only}
        with self._pool.connection() as conn:
            self._timebox(conn)
            has_events = conn.execute("SELECT to_regclass('cc_run_events') IS NOT NULL").fetchone()[0]
            roots = self._runs_query(conn, runs_ops.candidates_sql(shared, pick, vis, has_events), params).fetchall()
            truncated = len(roots) > runs_ops.ROOTS_LIMIT
            ids = [str(r[0]) for r in roots[:runs_ops.ROOTS_LIMIT]]
            spans, usage, a2a, events = [], [], [], []
            if ids:
                p = {"ids": ids, "ops_since": params["ops_since"], **({"ops_wss": ops_wss} if shared else {})}
                spans = self._runs_query(conn, runs_ops.spans_sql(shared), p).fetchall()
                usage = self._runs_query(conn, runs_ops.usage_sql(shared), p).fetchall()
                if conn.execute("SELECT to_regclass('cc_a2a_tasks') IS NOT NULL").fetchone()[0]:
                    a2a = self._runs_query(conn, runs_ops.a2a_sql(shared), p).fetchall()
                if has_events:
                    events = self._runs_query(conn, runs_ops.events_sql(shared), p).fetchall()
            try:
                base, per_ws = stuck_alerts.workspace_settings(conn)
                # a department or org set has no single workspace override: the install's base settings apply to it
                settings = base if level_set is not None else per_ws.get(str(shared_ws or stuck_alerts.WS_DEFAULT), base)
            except Exception:  # noqa: BLE001 - an old core or no settings table: the core's defaults apply
                settings = None
        runs = runs_ops.shape(ids, spans, usage, a2a, lambda s: bool(_TOOL_NAME_OK.fullmatch(s)), events)
        try:
            from context_compiler import _core
        except ImportError:
            return runs_ops.empty(view, runs_ops.UNAVAILABLE)
        d = runs_ops.assess(_core, runs, settings, view, now)
        clients_of = {str(r[0]): r[1] or "" for r in roots}
        for r in d.get("rows", []):
            c = clients_of.get(r["run_id"], "")
            r["client"], r["client_label"] = c, client_label(c)
        d.update(truncated=truncated, note=d.get("note") or runs_ops.NOTE)
        return d

    @_timeboxed(lambda ids, runs_filter=None: {"tools": {}, "models": {}, "roots": {}, "visible": []})
    def query_eta_live_extras(self, ids: list, runs_filter: Optional[dict] = None) -> dict:
        """What /api/eta/live rows add to the estimate so one Running now row can say what the run is doing: per listed run
        its own tool in flight (the newest open tool span, name only, validated) and the model of its newest call
        (validated), its ROOT run (walked up cc_runs.parent_run_id, at most DELEGATION_MAX_DEPTH hops; absent when the chain
        is broken), and which of those roots are inside the caller's run set (`visible`, from RUN_SET_SQL; every root in local
        mode). Shared mode leaves out a run attributed to another workspace (same guard as /api/runs/running). Ids are the
        listed runs (at most MAX_LIVE_RUNS), never request content.
        Indexes: cc_spans(run_id, start_time) = idx_spans_run and cc_llm_usage(run_id, created_at) = idx_llm_usage_run, both
        created only by runs.RUN_INDEX_STATEMENTS (the explicit index step, not at startup); cc_runs by its primary key."""
        from datetime import datetime, timedelta, timezone
        out = {"tools": {}, "models": {}, "roots": {}, "visible": []}
        if not ids:
            return out
        shared_ws = (runs_filter or {}).get("workspace")
        guard = (" AND NOT EXISTS (SELECT 1 FROM cc_run_workspaces w WHERE w.run_id = {a}.run_id AND w.workspace_id <> %(stale_ws)s)"
                 if shared_ws is not None else "")
        params = {"ids": [str(i) for i in ids],
                  "open_since": datetime.now(timezone.utc) - timedelta(minutes=RUNNING_OPEN_SPAN_MAX_MIN),
                  "depth": DELEGATION_MAX_DEPTH}
        if shared_ws is not None:
            params["stale_ws"] = shared_ws
        with self._pool.connection() as conn:
            self._timebox(conn)
            for rid, name in conn.execute(
                    "SELECT DISTINCT ON (sp.run_id) sp.run_id, sp.name FROM cc_spans sp WHERE sp.run_id = ANY(%(ids)s::uuid[]) "
                    "AND sp.kind = 'tool' AND sp.end_time IS NULL AND sp.start_time >= %(open_since)s" + guard.format(a="sp") +
                    " ORDER BY sp.run_id, sp.start_time DESC", params).fetchall():
                if name and _TOOL_NAME_OK.fullmatch(str(name)):
                    out["tools"][str(rid)] = str(name)
            for rid, model in conn.execute(
                    "SELECT DISTINCT ON (u.run_id) u.run_id, u.model FROM cc_llm_usage u WHERE u.run_id = ANY(%(ids)s::uuid[])" +
                    guard.format(a="u") + " ORDER BY u.run_id, u.created_at DESC", params).fetchall():
                if model and _MODEL_NAME_OK.fullmatch(str(model)):
                    out["models"][str(rid)] = str(model)
            for start, root in self._runs_query(
                    conn, "WITH RECURSIVE up AS (SELECT run_id, parent_run_id, 0 AS d, run_id AS start FROM cc_runs "
                    "WHERE run_id = ANY(%(ids)s::uuid[]) UNION ALL SELECT p.run_id, p.parent_run_id, up.d + 1, up.start "
                    "FROM cc_runs p JOIN up ON p.run_id = up.parent_run_id WHERE up.d < %(depth)s) "
                    "SELECT start, run_id FROM up WHERE parent_run_id IS NULL", params).fetchall():
                out["roots"][str(start)] = str(root)
            roots = sorted(set(out["roots"].values()))
            if roots and runs_filter is None:
                out["visible"] = roots
            elif roots:
                vis, vp = self._scope_vis(runs_filter)
                got = self._runs_query(conn, "SELECT r.run_id FROM cc_runs r WHERE r.run_id = ANY(%(rts)s::uuid[])" + vis,
                                       {**vp, "rts": roots}).fetchall()
                out["visible"] = [str(r[0]) for r in got]
        return out

    @_timeboxed(lambda days, limit, runs_filter=None: {"days": days, "segments": 0, "per_client": {}, "worst": [], "copy": {"honesty": PROMPT_HONESTY}})
    def query_prompt_effectiveness(self, days: int, limit: int, runs_filter: Optional[dict] = None) -> dict:
        """GET /api/prompt-effectiveness: per client, over the root runs started in the last `days` days inside the
        caller's run set (newest PROMPT_EFFECT_ROOTS; `runs_filter["clients"]` keeps those clients), the outcome of
        each human prompt (a segment: cost with its sub-agents, calls, tool errors, repeats, retries, cache misses,
        ask-first, suspected rework), the waste index and the clarity-score relation (Rust `prompt_segments`,
        `prompt_relation`). Structure only: ids, counts, costs, scores; never prompt text. `idle_ms` is not read here
        (null). `worst`: the highest waste-index segments over the clients, at most `limit`."""
        import json
        from datetime import datetime, timedelta, timezone
        from context_compiler import delegation as dl
        from context_compiler import spend as sp
        fn, rel = _core_fn("prompt_segments"), _core_fn("prompt_relation")
        base = {"honesty": PROMPT_HONESTY}
        if fn is None or rel is None or not dl.available():
            return {"available": False, "reason": "prompt effectiveness needs a newer core build "
                    "(context_compiler._core.prompt_segments is missing)", "copy": base}
        vis, params = self._scope_vis(runs_filter)
        params = {**params, "since": datetime.now(timezone.utc) - timedelta(days=days)}
        pick = ""
        clients = (runs_filter or {}).get("clients")
        if clients is not None:
            cs, cp = client_sql(clients, "r.run_id")
            pick, params = " AND " + cs, {**params, **cp}

        with self._pool.connection() as conn:
            self._timebox(conn)
            roots = self._runs_query(conn, "SELECT r.run_id, r.client FROM cc_runs r WHERE r.parent_run_id IS NULL "
                                     "AND r.started_at >= %(since)s" + pick + vis +
                                     " ORDER BY r.started_at DESC, r.run_id LIMIT " + str(PROMPT_EFFECT_ROOTS + 1),
                                     params).fetchall()
            truncated = len(roots) > PROMPT_EFFECT_ROOTS
            roots = roots[:PROMPT_EFFECT_ROOTS]
            ids = [str(r[0]) for r in roots]
            client_of = {str(r[0]): (r[1] or "") for r in roots}
            runs_by_id, redacted, capped, partial = self._prompt_runs(conn, ids)
        by_client: dict = {}
        for rid in ids:
            by_client.setdefault(client_of[rid], []).append(runs_by_id[rid])
        per_client, worst, total = {}, [], 0
        for client in sorted(by_client):
            out = json.loads(fn(json.dumps({"client": client, "runs": by_client[client], "worst": limit})))
            relation = json.loads(rel(json.dumps({k: out[k] for k in ("scores", "costs", "rework", "index")})))
            total += out["segments_total"]
            label = client or dl.UNKNOWN_CLIENT
            per_client[label] = {**out["summary"], "waste_available": out["waste_available"],
                                 "waste_reason": out["reason"], "relation": relation,
                                 "client_label": client_label(client)}
            worst.extend({**w, "client_label": client_label(client)} for w in out["worst"])
        worst.sort(key=lambda w: (-(w["waste_index"] or 0.0), -w["cost_usd"], w["run_id"], w["turn_seq"]))
        res = {"available": True, "days": days, "runs": len(ids), "segments": total, "per_client": per_client,
               "worst": worst[:limit], "components": list(PROMPT_COMPONENTS), "copy": base,
               "filtered_by_client": clients is not None, "redacted_descendants": redacted,
               "redacted_note": REDACTED_NOTE, "redone_partial": partial, "truncated": truncated or capped,
               "root_cap": PROMPT_EFFECT_ROOTS, "node_cap": PROMPT_EFFECT_NODES}
        if not total:
            res["note"] = "no human prompts in this window"
        return res

    LLM_FLOOR_FIELDS = ("requests", "billed_requests", "input_tokens", "cache_read_tokens", "cache_write_tokens",
                        "cache_write_1h_tokens", "output_tokens", "request_bytes_original", "request_bytes_sent", "cost",
                        "cost_without_cache", "cache_savings", "cache_misses", "miss_cost_usd", "unpriced_requests",
                        "approx_requests")

    def floor_llm_usage(self, d: dict, hours: int, runs_filter: Optional[dict], floor: int) -> dict:
        """GET /api/llm-usage in an aggregate_only workspace: only models behind at least `floor` people are listed (the
        rest add up into "(hidden)"), the hourly series is not returned, the totals stay; nothing at all when no model
        may be shown. People are counted over the same window and run set as the figures."""
        from datetime import datetime, timedelta, timezone
        from context_compiler import group_floor_wire as gfw
        try:
            scope, params = self._model_scope(None, runs_filter)
            with self._pool.connection() as conn:
                cond, extra = gfw.person_cond(conn)
                triples = gfw.collect(conn, "SELECT COALESCE(m.model, ''), " + gfw.DAY_SQL + ", rw.principal_id FROM cc_llm_usage m "
                                      "JOIN cc_runs r ON r.run_id = m.run_id " + gfw.RW_JOIN + " WHERE m.created_at >= %(since)s AND "
                                      + scope + " AND " + cond + " GROUP BY 1, 2, 3",
                                      {**params, **extra, "since": datetime.now(timezone.utc) - timedelta(hours=hours)})
                conn.rollback()
            fields = tuple(f for f in self.LLM_FLOOR_FIELDS if all(f in m for m in d["models"]))
            shown, res = gfw.apply_to_rows(d["models"], "model", fields, triples, int(floor))
        except Exception:  # noqa: BLE001 - never the raw rows
            shown, res = [], {"suppressed_all": True}
        out = {**d, "models": shown, "hourly": [], "group_floor": {"min_group_size": int(floor),
                                                                  "suppressed": bool(res["suppressed_all"])}}
        if res["suppressed_all"]:
            out["totals"], out["split"] = dict.fromkeys(d.get("totals") or {}), None
        return out

    def query_clients(self, hours: int, runs_filter: Optional[dict] = None) -> list:
        """GET /api/clients: per client, the runs started in the last `hours` (inside the caller's run set) and the
        calls counted exactly as the filtered /api/llm-usage counts `requests` (consistency over the literal Decision
        15 SQL): every call created in the window, also of runs that started earlier, relays left out. Calls with no
        run and orphan calls (a run id with no cc_runs row) are the unknown client's; they belong to no workspace, so
        in shared mode (a workspace filter) they are left out, as the filtered /api/llm-usage leaves them out
        (Decision 24, `_spend_run_set`). Labels, merge and order are Rust's
        (`cc_rules::client_filter::client_rows`)."""
        import json
        from datetime import datetime, timedelta, timezone
        from context_compiler import spend as sp
        fn = _core_fn("client_rows")
        if fn is None:
            raise RuntimeError(CLIENT_FILTER_UNAVAILABLE)
        vis, params = self._scope_vis(runs_filter)
        params = {**params, "since": datetime.now(timezone.utc) - timedelta(hours=hours)}
        seen = f"({vis[len(' AND '):]})" if vis else "TRUE"  # shared mode: no-run and orphan calls excluded
        floor = (runs_filter or {}).get("group_floor")
        with self._pool.connection() as conn:
            runs = conn.execute("SELECT r.client, COUNT(*) FROM cc_runs r WHERE r.started_at >= %(since)s" + vis +
                                " GROUP BY r.client", params).fetchall()
            calls = conn.execute("SELECT COALESCE(r.client, ''), COUNT(*) FROM cc_llm_usage m "
                                 "LEFT JOIN cc_runs r ON r.run_id = m.run_id WHERE " + sp.WINDOW_POST + " AND " + seen +
                                 " GROUP BY 1", params).fetchall()
            triples = []
            if floor:  # the people behind each client: the same runs (window, run set) and the same calls as the counts
                from context_compiler import group_floor_wire as gfw
                cond, extra = gfw.person_cond(conn)
                params = {**params, **extra}
                triples = gfw.collect(conn, "SELECT COALESCE(r.client, ''), " + gfw.DAY_SQL + ", rw.principal_id FROM cc_runs r "
                                      + gfw.RW_JOIN + " WHERE r.started_at >= %(since)s" + vis + " AND " + cond
                                      + " GROUP BY 1, 2, 3", params)
                triples += gfw.collect(conn, "SELECT COALESCE(r.client, ''), " + gfw.DAY_SQL + ", rw.principal_id FROM cc_llm_usage m "
                                       "LEFT JOIN cc_runs r ON r.run_id = m.run_id " + gfw.RW_JOIN + " WHERE "
                                       + sp.WINDOW_POST + " AND " + seen + " AND " + cond + " GROUP BY 1, 2, 3", params)
        counts = ([{"client": c or "", "runs": int(n), "calls": 0} for c, n in runs]
                  + [{"client": c or "", "runs": 0, "calls": int(k)} for c, k in calls])
        if floor:  # fewer than `floor` people: folded into "(hidden)"; nothing at all when no group may be shown
            from context_compiler import group_floor_wire as gfw
            res = gfw.floor_groups([{"key": c["client"], "values": {"runs": c["runs"], "calls": c["calls"]}}
                                    for c in counts], triples, int(floor))
            if res["suppressed_all"]:
                return []
            counts = [{"client": r["key"], "runs": int(round(r["values"].get("runs", 0))),
                       "calls": int(round(r["values"].get("calls", 0)))} for r in res["rows"]]
        return json.loads(fn(json.dumps({"rows": counts, "no_run_calls": 0})))

    def query_time_use_daily(self, days: int, runs_filter: Optional[dict] = None):
        """GET /api/time-use/daily: per UTC day, time use summed over the root runs started that day (the newest
        TIME_USE_RUN_CAP runs of the last `days` days, inside the caller's run set); `runs_filter["run_ids"]` (a run /
        session scope) picks those runs' whole life instead."""
        from datetime import datetime, timedelta, timezone
        from context_compiler import time_use as tu
        if not tu.available():
            return {**tu.UNAVAILABLE, "days": []}
        vis, params = self._scope_vis(runs_filter)
        scope_ids = (runs_filter or {}).get("run_ids")
        if scope_ids:
            pick, params = " AND r.run_id = ANY(%(scope_ids)s::uuid[])", {**params, "scope_ids": list(scope_ids)}
        else:
            since = (datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
                     - timedelta(days=days - 1))
            pick, params = " AND r.started_at >= %(since)s", {**params, "since": since}
        clients = (runs_filter or {}).get("clients")
        if clients is not None:
            cs, cp = client_sql(clients, "r.run_id")
            pick, params = pick + " AND " + cs, {**params, **cp}
        with self._pool.connection() as conn:
            roots = self._runs_query(conn, "SELECT r.run_id, r.started_at, r.ended_at FROM cc_runs r "
                                     "WHERE r.parent_run_id IS NULL AND r.started_at IS NOT NULL" + pick + vis +
                                     " ORDER BY r.started_at DESC LIMIT " + str(TIME_USE_RUN_CAP), params).fetchall()
            inputs = self._time_use_inputs(conn, roots)
        rows, unpriced, truncated = [], 0, len(roots) >= TIME_USE_RUN_CAP
        for rid, start, _end in sorted(roots, key=lambda r: r[1]):
            inp = inputs[str(rid)]
            inp.pop("running")
            unpriced += inp.pop("unpriced")
            truncated = inp.pop("truncated") or truncated
            rows.append({"day": start.astimezone(timezone.utc).date().isoformat(), **inp})
        return tu.daily_time_use(rows, unpriced=unpriced, truncated=truncated)

    def query_run_tool_graph(self, run_id: str) -> dict | None:
        """GET /api/runs/{id}/tool-graph: per (agent run, tool) and per (agent run, MCP server) call counts, latency
        percentiles and error counts of the run family. Every read is by run id (indexed); labels, cost and the agent
        tree come from /agents."""
        with self._pool.connection() as conn:
            family = self._run_family(conn, run_id, spend=False)
            if not family:
                return None
            ids = [str(r[0]) for r in family]
            rows = conn.execute(TOOL_GRAPH_SQL, {"ids": ids}).fetchall()
        f = lambda v: None if v is None else round(float(v), 1)  # noqa: E731
        out = []
        for rid, name, server, grp, calls, open_, p50, p95, p99, mx, errors, tracked in rows:
            tracked, errors = int(tracked or 0), int(errors or 0)
            out.append({"run_id": str(rid), "name": str(name), "server": str(server or ""), "group": str(grp),
                        "calls": int(calls or 0), "open": int(open_ or 0), "p50_ms": f(p50), "p95_ms": f(p95),
                        "p99_ms": f(p99), "max_ms": f(mx), "errors": errors, "tracked_calls": tracked,
                        "error_rate": round(errors / tracked, 4) if tracked else None})
        return {"run_id": ids[0], "rows": out, "truncated": len(rows) >= 4000}

    def query_run_lineage(self, run_id: str) -> dict | None:
        """GET /api/runs/{id}/lineage: where the run family's context came from, per source (the shape of /api/lineage, one
        node per source with its rows summed) plus the evidence the console shows as classes: PII types and secret counts.
        Every read is by run id (indexed)."""
        with self._pool.connection() as conn:
            ids = self._run_ids(conn, run_id)
            if not ids:
                return None
            rows = conn.execute(RUN_LINEAGE_SQL, {"ids": ids}).fetchall()
        return {"run_id": ids[0], **self._lineage_doc(rows)}

    def query_scope_lineage(self, scope: dict, runs_filter: Optional[dict] = None) -> Optional[dict]:
        """GET /api/scope/lineage: the lineage of a run / runs / session scope (the shape of /api/runs/{id}/lineage): the
        rows of every run of the scope and its subagent runs, grouped by source, over their whole life. None when no run is
        visible to the caller."""
        fam = self.resolve_scope(scope, runs_filter)
        if not fam:
            return None
        ids = [str(r[0]) for r in fam]
        have = set(ids)
        with self._pool.connection() as conn:
            rows = conn.execute(RUN_LINEAGE_SQL, {"ids": ids}).fetchall()
        roots = [r for r in fam if r[1] is None or str(r[1]) not in have]
        return {"kind": "session" if scope.get("session") else "runs", "session_id": scope.get("session") or "",
                "run_count": len(roots), "family_count": len(fam),
                "sessions": sorted({str(r[3]) for r in fam if r[3]})[:20],
                "runs": [{"run_id": str(r[0]), "title": r[5] or "", "client": r[4] or "",
                          "started_at": r[6].isoformat() if r[6] else None} for r in roots[:50]],
                **self._lineage_doc(rows)}

    @staticmethod
    def _lineage_doc(rows) -> dict:
        nodes, total_in, total_out = [], 0, 0
        for st, name, inp, out, n, pii, secrets, blocked, redacted, ts, types in rows:
            inp, out, pii, secrets, blocked = int(inp or 0), int(out or 0), int(pii or 0), int(secrets or 0), int(blocked or 0)
            total_in += inp
            total_out += out
            tr = []
            if out < inp:
                tr.append("compressed")
            if pii > 0:
                tr.append("pii_detected")
            if redacted:
                tr.append("redacted")
            if blocked:
                tr.append("blocked")
            nodes.append({"source": f"{st}/{name or ''}", "input_tokens": inp, "output_tokens": out, "rows": int(n or 0),
                          "pii_count": pii, "secrets_count": secrets, "blocked_count": blocked, "redacted": bool(redacted),
                          "pii_types": sorted(str(x) for x in (types or [])), "transformations": tr,
                          "timestamp": ts.isoformat() if ts else ""})
        return {"nodes": nodes, "truncated": len(rows) >= 200,
                "summary": {"total_nodes": len(nodes), "total_original_tokens": total_in, "total_current_tokens": total_out,
                            "savings_pct": round((1 - total_out / max(total_in, 1)) * 100, 1)}}

    def query_run_agents(self, run_id: str) -> dict | None:
        """GET /api/runs/{id}/agents: the agent tree of the run family with per-agent stats, status and running
        flag (run_agents.build_agent_map). Every read is by run id (indexed)."""
        from context_compiler.run_agents import build_agent_map
        with self._pool.connection() as conn:
            family = self._run_family(conn, run_id, spend=True)
            if not family:
                return None
            ids = [str(r[0]) for r in family]
            spans = conn.execute(AGENT_SPANS_SQL, {"ids": ids, "limit": AGENT_SPANS_LIMIT}).fetchall()
            stats = conn.execute(AGENT_TOOL_STATS_SQL, {"ids": ids}).fetchall()
        run, children = _run_dict(family[0]), [_run_dict(k) for k in family[1:]]
        tools = {str(rid): {"calls": int(calls or 0), "tracked": int(tracked or 0), "errors": int(errors or 0),
                            "last_at": last_at, "open_start": open_start, "last_status": last}
                 for rid, calls, tracked, errors, last_at, open_start, last in stats if int(calls or 0)}
        return build_agent_map(run, children, spans, tools=tools, truncated=len(spans) >= AGENT_SPANS_LIMIT)

    def _advisor_state(self):
        """(per-run cache, its lock), created on first use."""
        st = self.__dict__.get("_advisor_state_")
        if st is None:
            st = self.__dict__.setdefault("_advisor_state_", (OrderedDict(), threading.Lock()))
        return st

    def _advisor_inputs(self, conn, family) -> dict:
        """advisor.analyze inputs of a run family. Every read is by run id (indexed) and capped."""
        from context_compiler.run_health import agent_outcomes, span_events
        from context_compiler.run_timeline import turn_title
        ids = [str(r[0]) for r in family]
        run, children = _run_dict(family[0]), [_run_dict(k) for k in family[1:]]
        reqs = self._requests_of(conn, ids, None, ADVISOR_ROWS)
        names = conn.execute(ADVISOR_TOOL_NAMES_SQL, {"ids": ids}).fetchall()
        agent_spans = conn.execute(AGENT_SPANS_SQL, {"ids": ids, "limit": AGENT_SPANS_LIMIT}).fetchall()
        stats = conn.execute(AGENT_TOOL_STATS_SQL, {"ids": ids}).fetchall()
        tool_stats = conn.execute(ADVISOR_TOOL_STATS_SQL, {"ids": ids}).fetchall()
        slowest = conn.execute(ADVISOR_SLOWEST_SQL, {"ids": ids}).fetchall()
        try:  # [] before the command_head column exists (the proxy's schema step adds it) or when the read fails
            tool_head_stats = self._soft_fetch(conn, ADVISOR_TOOL_HEAD_STATS_SQL, {"ids": ids})
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            tool_head_stats = []
        untimed = int(conn.execute(ADVISOR_UNTIMED_TOOLS_SQL, {"ids": ids}).fetchone()[0] or 0)
        requests, unidentified, usage_capped = _advisor_requests(
            reqs["requests"], conn.execute(ADVISOR_USAGE_SQL, {"ids": ids, "limit": ADVISOR_ROWS}).fetchall())
        prompts = conn.execute(ADVISOR_PROMPTS_SQL, {"id": run["run_id"], "limit": ADVISOR_ROWS}).fetchall()
        hashes = sorted({p[1] for p in prompts if p[1]})
        scores = conn.execute(ADVISOR_SCORES_SQL, {"hashes": hashes}).fetchall() if hashes else []
        window = _advisor_window(family)
        restarts = (self._proxy_restarts(conn, [(window[0],), (window[1],)], limit=ADVISOR_RESTARTS_LIMIT)
                    if window else [])
        tools = {str(rid): {"calls": int(calls or 0), "tracked": int(tracked or 0), "errors": int(errors or 0),
                            "last_at": last_at, "open_start": open_start, "last_status": last}
                 for rid, calls, tracked, errors, last_at, open_start, last in stats if int(calls or 0)}
        status = {a["run_id"]: a["status"] for a in agent_outcomes(run, children, span_events(agent_spans), tools)}
        tool_names: dict = {}
        for rid, name, n in names:
            tool_names.setdefault(str(rid), {})[str(name)] = int(n or 0)
        by_hash = {h: (s, f) for h, s, f in scores}
        prompt_map = {}
        for turn, h, text in prompts:
            s, f = by_hash.get(h, (None, []))
            prompt_map[int(turn)] = {"text": turn_title(text), "score": s,
                                     "findings": [x for x in (f or []) if isinstance(x, dict)
                                                  and x.get("severity") in ("warn", "bad")]}
        try:  # notes from guard rules (advisor_note); a missing table or a failed read is no notes
            rule_notes = self._soft_fetch(conn, ADVISOR_RULE_NOTES_SQL, {"ids": ids})
        except Exception:
            rule_notes = []
        from context_compiler.tool_decisions_store import fetch_decisions
        try:  # [] before the proxy created cc_tool_decisions, or when the read fails (e.g. no SELECT grant)
            tool_decisions = fetch_decisions(conn, run_ids=ids)
        except Exception:
            logger.debug("tool decisions unreadable for runs %s", ids, exc_info=True)
            try:
                conn.rollback()
            except Exception:
                pass
            tool_decisions = []
        return {"run": run, "children": children, "requests": requests, "restarts": restarts, "rule_notes": rule_notes,
                "tool_decisions": tool_decisions, "planning": self._advisor_planning(conn, family),
                "tool_names": tool_names, "agent_status": status, "prompts": prompt_map, "tool_stats": tool_stats,
                "tool_head_stats": tool_head_stats, "slowest": slowest, "untimed_tools": untimed, "unidentified_usage": unidentified,
                "window": [w.isoformat() if w else None for w in window] if window else None,
                "truncated": reqs["truncated"] or usage_capped or len(agent_spans) >= AGENT_SPANS_LIMIT}

    def _advisor_planning(self, conn, family) -> dict:
        """The planning and prompt-outcome inputs of the Run Advisor: the family's plan bodies, the sub-agent type
        statistics and the Rust advisor signals (serial sub-agents, rework, low clarity with high waste). The waste
        index is ranked over this run's own prompts only (never other runs: no cross-run or cross-workspace read), so
        it exists only for a run of at least 20 prompts. `available` false on an old core or a failed read."""
        import json
        from context_compiler import delegation as dl
        sig_fn, seg_fn = _core_fn("advisor_signals"), _core_fn("prompt_segments")
        if sig_fn is None or seg_fn is None or not dl.available():
            return {"available": False}
        try:
            rows = list(family)[:DELEGATION_NODE_CAP]
            root_id = str(rows[0][0])
            plans = self._plan_bodies(conn, rows)
            nodes, _runs, _partial = self._delegation_nodes(conn, rows, with_time=False)
            runs_by_id, _red, _cap, _part = self._prompt_runs(conn, [root_id])
            client = _run_dict(rows[0]).get("client") or ""
            out = json.loads(seg_fn(json.dumps({"client": client, "runs": [runs_by_id[root_id]], "worst": 0})))
            segs = [{"turn_seq": k[1], "score": sc, "rework_suspected": rw}
                    for k, sc, rw in zip(out["keys"], out["scores"], out["rework"])]
            sig = json.loads(sig_fn(json.dumps({"runs": list(nodes.values()), "segments": segs,
                                                "index": out["index"]})))
            types = dl.types([n for rid, n in nodes.items() if rid != root_id])
        except Exception:
            logger.debug("planning inputs of the advisor unreadable", exc_info=True)
            try:
                conn.rollback()
            except Exception:
                pass
            return {"available": False}
        return {"available": True, "plans": plans, "types": types, "signals": sig}

    def query_run_advisor(self, run_id: str) -> dict | None:
        """GET /api/runs/{id}/advisor, DB rules (advisor.analyze), cached per run while the family's cc_runs rows
        are unchanged (_family_sig). The returned dict is shared: callers copy before changing it."""
        from context_compiler.advisor import analyze
        cache, lock = self._advisor_state()
        with self._pool.connection() as conn:
            family = self._run_family(conn, run_id, spend=True)
            if not family:
                return None
            sig = _family_sig(family)
            with lock:
                hit = cache.get(run_id)
                if hit is not None and hit[0] == sig and _monotonic() - hit[2] < ADVISOR_CACHE_TTL_S:
                    cache.move_to_end(run_id)
                    return hit[1]
            inputs = self._advisor_inputs(conn, family)
        result = analyze(inputs)
        with lock:
            cache[run_id] = (sig, result, _monotonic())
            cache.move_to_end(run_id)
            while len(cache) > ADVISOR_CACHE_MAX:
                cache.popitem(last=False)
        return result

    @staticmethod
    def _soft_fetch(conn, sql, params=None) -> list:
        """Rows, or [] when a guard table does not exist yet (read-only dashboard on an unmigrated database)."""
        import psycopg
        try:
            return conn.execute(sql, params).fetchall()
        except psycopg.errors.UndefinedTable:
            conn.rollback()
            return []

    # ── Guard rules (cc-rules): the rule set, its writes, channels, firings; the old guard API over them ──
    def _rules_entries(self, conn) -> list:
        """The effective rule set (guard_store.effective_rules: as the proxy's loader builds it)."""
        from context_compiler.guard_store import SETTINGS_SQL, effective_rules, stored_rows
        return effective_rules(self._soft_fetch(conn, SETTINGS_SQL), _rules_config()["rules"], stored_rows(conn))

    @contextlib.contextmanager
    def _system_connection(self):
        """A pooled connection that never takes the tenant role (rls.BYPASS_SITES): only for the platform and global
        tables a tenant has no row of (rls.SYSTEM_CONNECTION_CALLERS)."""
        from context_compiler import rls
        with rls.bypass(), self._pool.connection() as conn:
            yield conn

    def write_embedded_prompt_scores(self, rows: list) -> None:
        """Upsert embedded prompt scores `(hash, dimension, score)` into cc_prompt_scores. That table is shared by hash
        (the tenant role may only read it), so the write goes through the system connection; the hashes are the
        per-run `emb_` ids the records route made, so no other workspace's rows can be touched. judge_model is `rules`
        (the rule-based scorers; no LLM judged these)."""
        if not rows:
            return
        with self._system_connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO cc_prompt_scores (hash, dimension, score, findings, judge_model)
                       VALUES (%s, %s, %s, '[]'::jsonb, 'rules') ON CONFLICT (hash, dimension)
                       DO UPDATE SET score = EXCLUDED.score, scored_at = NOW()""", list(rows))
            conn.commit()

    @contextlib.contextmanager
    def quality_ab_connection(self):
        """A connection for the quality harness tables (platform, operator-only): never takes the tenant role."""
        with self._system_connection() as conn:
            yield conn

    @contextlib.contextmanager
    def quality_switch_connection(self):
        """A connection for cc_feature_switches (platform, install-wide row): never takes the tenant role, so a
        workspace-scoped session reads the same on / tripped state as everyone, and the admin re-enable writes it."""
        with self._system_connection() as conn:
            yield conn

    @contextlib.contextmanager
    def rollup_connection(self):
        """A connection for the trace rollup (platform tables) and the raw steps it is made of: never takes the tenant
        role. Used for org-wide reads (local mode, an org admin of a one-organization install) and the refresh job."""
        with self._system_connection() as conn:
            yield conn

    @contextlib.contextmanager
    def alert_job_connection(self):
        """A connection for the scheduled alert evaluator (alert_jobs.run_once, a background thread: no request scope).
        It reads the monitoring facts of every workspace and writes only cc_monitor_alerts / cc_monitor_alert_outbox."""
        with self._system_connection() as conn:
            yield conn

    @contextlib.contextmanager
    def incident_connection(self):
        """A connection for the anomaly detector tick (a background thread: no request scope, so no tenant role). It
        reads install-wide aggregates and writes only cc_anomalies / cc_incidents / cc_incident_events / links."""
        with self._system_connection() as conn:
            yield conn

    def _rules_write(self, fn):
        """fn(conn) with a pooled connection; never on a read-only dashboard."""
        if self.read_only:
            raise PermissionError("read-only dashboard")
        with self._system_connection() as conn:
            return fn(conn)

    def _first_firing_at(self):
        """The install's first rule firing (guard_store.FIRST_FIRING_SQL), the old events' cutoff: read outside the
        tenant role, since a scoped session sees only its own runs' firings (a timestamp, no row). None: no firing."""
        from context_compiler.guard_store import FIRST_FIRING_SQL
        with self._system_connection() as sc:
            try:
                row = sc.execute(FIRST_FIRING_SQL).fetchone()
            except Exception:  # noqa: BLE001 - no cc_rule_firings: the caller reads cc_guard_events alone
                sc.rollback()
                return None
        return row[0] if row else None

    def _events_alias(self, conn, alias_sql: str, legacy_sql: str, params: dict) -> list:
        """Rows of an old-event query over cc_rule_firings + older cc_guard_events; a database without
        cc_rule_firings (a proxy from before the rule engine) reads cc_guard_events alone."""
        import psycopg
        try:
            return conn.execute(alias_sql, {**params, "firings_since": self._first_firing_at()}).fetchall()
        except psycopg.errors.UndefinedTable:
            conn.rollback()
            return self._soft_fetch(conn, legacy_sql, params)

    @staticmethod
    def _event_rows(rows, root: bool = True) -> list:
        from context_compiler.guard_store import event_kind
        out = []
        for row in rows:
            c, r, rr, q, k, a, m, u = row[:8]  # a 9th column (the rule version) is for the drill-down only
            e = {"created_at": c.isoformat(), "run_id": str(r) if r else None}
            if root:
                e.update(root_run_id=str(rr) if rr else None, request_id=str(q) if q else None)
            e.update(kind=event_kind(str(k)), action=a, message=m or "", usd=float(u or 0.0))
            out.append(e)
        return out

    def query_run_warnings(self, run_id: str, subagents: bool = True) -> dict | None:
        """GET /api/runs/{id}/warnings: the Warnings and Guard numbers of the Runs list, grouped. The headline is the
        list's own number (cc_runs warned + blocked over the family, RUN_LIST_SQL's sum); the guard totals and groups
        come from the very view guard_counts reads (guard_store.ALIAS_*). Group counts are full SQL counts."""
        from context_compiler.guard_store import (ALIAS_COUNTS_SQL, ALIAS_RUN_ROOT_EVENTS_SQL, ALIAS_RUN_ROOT_GROUPS_SQL,
                                                  EVENT_COUNTS_SQL)
        from context_compiler.run_warnings import ITEMS_PER_GROUP, build_warnings
        from context_compiler.runs import GUARD_COMPONENTS, OBSERVE_COMPONENTS
        with self._pool.connection() as conn:
            family = self._run_family(conn, run_id)
            if not family:
                return None
            n_sub = len(family) - 1
            w_idx, b_idx = _RUN_KEYS.index("warned"), _RUN_KEYS.index("blocked")
            # The Runs list numbers (the whole family) and this run's own share, so the page can show how they add up.
            fam_warnings = sum(int(r[w_idx] or 0) + int(r[b_idx] or 0) for r in family)
            own_warnings = int(family[0][w_idx] or 0) + int(family[0][b_idx] or 0)
            counts = self._events_alias(conn, ALIAS_COUNTS_SQL, EVENT_COUNTS_SQL, {"ids": [run_id]})
            fam_gw, fam_gb = (int(counts[0][1] or 0), int(counts[0][2] or 0)) if counts else (0, 0)
            if not subagents:  # the run's own agent only: its own rows, not the family's
                family = family[:1]
            ids = [str(r[0]) for r in family]
            warnings = sum(int(r[w_idx] or 0) + int(r[b_idx] or 0) for r in family)
            gw, gb = (fam_gw, fam_gb) if subagents else (0, 0)
            groups = conn.execute(WARNING_GROUPS_SQL, {"ids": ids}).fetchall()
            matched = conn.execute(WARNING_MATCHED_SQL, {"ids": ids, "skip": list(GUARD_COMPONENTS + OBSERVE_COMPONENTS)}).fetchone()[0]
            wgroups = []
            for comp, n, w, b in groups:
                items = conn.execute(WARNING_ITEMS_SQL, {"ids": ids, "component": comp, "offset": 0,
                                                         "limit": ITEMS_PER_GROUP}).fetchall()
                wgroups.append((comp, n, w, b, items))
            g_sql, g_fb, e_sql, e_fb = ALIAS_RUN_ROOT_GROUPS_SQL, ALIAS_RUN_ROOT_GROUPS_FALLBACK, ALIAS_RUN_ROOT_EVENTS_SQL, ALIAS_RUN_ROOT_EVENTS_FALLBACK
            if not subagents:  # the run's own firings: the same reads, kept to rows whose run_id is the run itself
                g_sql = g_sql.replace(" e GROUP BY", " e WHERE e.run_id = %(root)s::uuid GROUP BY", 1)
                g_fb = g_fb.replace("WHERE root_run_id = %(root)s::uuid", "WHERE root_run_id = %(root)s::uuid AND run_id = %(root)s::uuid", 1)
            ggroups = self._events_alias(conn, g_sql, g_fb, {"root": run_id})
            events = self._events_alias(conn, e_sql, e_fb, {"root": run_id, "limit": WARNINGS_ROWS})
            if not subagents:  # the newest family firings, kept to the run's own
                events = [e for e in events if str(e[1]) == run_id]
            rids = sorted({str(e[3]) for e in events if e[3] and _is_uuid(str(e[3]))})
            turns = {str(r[0]): r[1] for r in conn.execute(REQUEST_TURNS_SQL, {"rids": rids}).fetchall()} if rids else {}
        guard_events = [(str(e[4]), e[8] if len(e) > 8 else 0, "block" if e[5] == "block" else "warn", e[3] or None,
                         turns.get(str(e[3])), e[1], e[0], e[7]) for e in events]
        if not subagents:
            gw = sum(int(r[3] or 0) for r in ggroups if r[2] != "block")
            gb = sum(int(r[3] or 0) for r in ggroups if r[2] == "block")
        out = build_warnings(run_id, {"warnings": warnings, "guard_warnings": gw, "guard_blocks": gb}, wgroups, matched,
                             [(str(r[0]), r[1], "block" if r[2] == "block" else "warn", r[3], r[4]) for r in ggroups],
                             guard_events, truncated=len(events) >= WARNINGS_ROWS)
        out["scope"] = {"subagents": bool(subagents), "subagent_runs": n_sub,
                        "family": {"warnings": fam_warnings, "guard_warnings": fam_gw, "guard_blocks": fam_gb},
                        "own": {"warnings": own_warnings},
                        # trace components the Runs list's Warnings column leaves out (guard and observe-only steps)
                        "not_in_warnings": list(GUARD_COMPONENTS + OBSERVE_COMPONENTS)}
        return out

    def query_run_signals(self, run_id: str) -> dict | None:
        """GET /api/runs/{id}/signals: six signals on the agent, every turn and every run of the family. One grouped,
        capped read per source (each in its own savepoint: an unreadable source is "no data" for that signal, never 0);
        Rust (`cc_analytics::run_signals`) rolls up and classifies. The headline figures are the Runs list's own."""
        from context_compiler import run_signals as rs
        from context_compiler import spend as sp
        from context_compiler.guard_store import (ALIAS_COUNTS_SQL, ALIAS_RUN_ROOT_BY_REQUEST_SQL, EVENT_COUNTS_SQL,
                                                  EVENTS_RUN_ROOT_BY_REQUEST_SQL)
        from context_compiler.runs import GUARD_COMPONENTS, OBSERVE_COMPONENTS
        cap, hit = rs.SIGNAL_ROWS, []
        from concurrent.futures import ThreadPoolExecutor

        def read(fn):
            """One source on its own connection and transaction: an unreadable source is None ("no data"), never 0."""
            try:
                with self._pool.connection() as c:
                    with c.transaction():
                        rows = fn(c)
                    c.rollback()
            except Exception as e:
                logger.warning("run signals source failed: %s", type(e).__name__)
                return None
            if isinstance(rows, list) and len(rows) >= cap:
                hit.append(1)
            return rows

        with self._pool.connection() as conn:
            family_rows = self._run_family(conn, run_id)
            if not family_rows:
                return None
            fam = [dict(zip(_RUN_KEYS, r)) for r in family_rows]
            ids = [str(f["run_id"]) for f in fam]
            p = {"ids": ids, "cap": cap}
            turn_meta = conn.execute(RUN_TURN_META_SQL, {"ids": ids}).fetchall()
            conn.rollback()

        def guard(c):
            counts = self._events_alias(c, ALIAS_COUNTS_SQL, EVENT_COUNTS_SQL, {"ids": [run_id]})
            gw, gb = (int(counts[0][1] or 0), int(counts[0][2] or 0)) if counts else (0, 0)
            rows = self._events_alias(c, ALIAS_RUN_ROOT_BY_REQUEST_SQL, EVENTS_RUN_ROOT_BY_REQUEST_SQL, {"root": run_id, "cap": cap})
            rids = sorted({str(r[1]) for r in rows if r[1] and _is_uuid(str(r[1]))})[:rs.SIGNAL_REQUESTS]
            turns = {str(r[0]): r[1] for r in c.execute(REQUEST_TURNS_SQL, {"rids": rids}).fetchall()} if rids else {}
            if len(rows) >= cap:
                hit.append(1)
            return gw, gb, list(rows), turns

        jobs = {
            "cost": lambda c: sp.spend(c, sp.FAMILY_PRE, "m.run_id::text || '|' || COALESCE(m.turn_seq, 0)::text", {"ids": ids}),
            "saved": lambda c: c.execute(rs.SAVED_SQL, p).fetchall(),
            "safety": lambda c: c.execute(rs.SAFETY_CELLS_SQL, {**p, "skip": list(GUARD_COMPONENTS + OBSERVE_COMPONENTS)}).fetchall(),
            "quality": lambda c: c.execute(rs.QUALITY_SQL, {**p, "q_from": rs.RETENTION_FROM}).fetchall(),
            "coverage": lambda c: c.execute(rs.COVERAGE_SQL, {**p, "comp": list(rs._compression_components()),
                                                              "guard": list(GUARD_COMPONENTS)}).fetchall(),
            "incidents": lambda c: c.execute(rs.INCIDENTS_SQL, {"ids": ids, "cap": rs.SIGNAL_INCIDENTS}).fetchall(),
            "guard": guard,
        }
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = {k: pool.submit(read, fn) for k, fn in jobs.items()}
            got = {k: f.result() for k, f in futs.items()}
        cost, saved, safety, quality = got["cost"], got["saved"], got["safety"], got["quality"]
        coverage, incidents, guard_in = got["coverage"], got["incidents"], got["guard"]
        inp = rs.build_input(run_id, fam, turn_meta, cost=cost, saved=saved, safety=safety, guard=guard_in, quality=quality,
                             coverage=coverage, incidents=incidents)
        out = rs.compute(inp)
        out["quality_since"] = rs.RETENTION_FROM
        out["truncated"] = bool(hit)
        return out

    def query_run_injection(self, run_id: str) -> dict | None:
        """GET /api/runs/{id}/injection: the run family's injection-rule events, summarised in Rust."""
        from context_compiler import _core
        with self._pool.connection() as conn:
            ids = self._run_ids(conn, run_id)
            if not ids:
                return None
            rows = conn.execute(RUN_INJECTION_EVENTS_SQL, {"ids": ids}).fetchall()
            conn.rollback()
        events = [{"rule_name": r[0] or "", "action_taken": r[1] or "", "source_type": r[2] or "", "source_name": r[3] or "",
                   "turn_seq": None if r[4] is None else int(r[4]), "timestamp": None if r[5] is None else float(r[5])}
                  for r in reversed(rows)]  # oldest first
        summary = json.loads(_core.injection_summary(json.dumps(events)))
        return {"run_id": run_id, **summary, "capped": len(rows) >= 2000}

    def query_run_incidents(self, run_id: str) -> dict | None:
        """GET /api/runs/{id}/incidents: the incidents linked to the run or its subagents (the links the incident signal counts)."""
        from context_compiler import run_signals as rs
        with self._pool.connection() as conn:
            ids = self._run_ids(conn, run_id)
            if not ids:
                return None
            rows = conn.execute(rs.RUN_INCIDENTS_SQL, {"ids": ids, "cap": rs.SIGNAL_INCIDENTS}).fetchall()
            conn.rollback()
        return {"run_id": run_id, "incidents": [
            {"id": int(r[0]), "number": f"INC-{int(r[0])}", "title": r[1] or "", "severity": r[2] or "", "status": r[3] or "",
             "first_seen": None if r[4] is None else float(r[4]), "last_seen": None if r[5] is None else float(r[5]),
             "runs": sorted(r[6] or [])} for r in rows], "truncated": len(rows) >= rs.SIGNAL_INCIDENTS}

    def query_run_warning_items(self, run_id: str, component: str, offset: int, limit: int, subagents: bool = True) -> dict | None:
        """GET /api/runs/{id}/warnings/{component}: one page of a component's requests that warned or blocked."""
        from context_compiler.run_warnings import warning_items
        with self._pool.connection() as conn:
            ids = self._run_ids(conn, run_id)
            if not ids:
                return None
            if not subagents:
                ids = ids[:1]
            rows = conn.execute(WARNING_ITEMS_SQL, {"ids": ids, "component": component, "offset": offset,
                                                    "limit": limit + 1}).fetchall()
        return {"run_id": run_id, "component": component, "offset": offset, "items": warning_items(rows[:limit]),
                "has_more": len(rows) > limit}

    def guard_settings(self) -> list:
        """The old settings view (guard_store.settings_view) of the effective built-in rules."""
        from context_compiler.guard_store import settings_view
        with self._pool.connection() as conn:
            return settings_view(self._rules_entries(conn))

    def set_guard_setting(self, scope: str, limit, by: str = "dashboard") -> None:
        """The old settings write, merged into the scope's built-in rules (guard_store.set_setting)."""
        from context_compiler.guard_store import set_setting
        self._rules_write(lambda conn: set_setting(conn, scope, limit, by, _rules_config()["rules"]))

    def reset_guard_setting(self, scope: str) -> None:
        from context_compiler.guard_store import reset_setting
        self._rules_write(lambda conn: reset_setting(conn, scope))

    def guard_stops(self) -> list:
        from context_compiler.guard_store import STOPS_LIST_SQL
        with self._pool.connection() as conn:
            rows = self._soft_fetch(conn, STOPS_LIST_SQL)
        return [{"run_id": str(r), "stopped_at": a.isoformat(), "note": n or ""} for r, a, n in rows]

    def set_guard_stop(self, run_id: str, stopped: bool, note: str = "") -> None:
        from context_compiler.guard_store import STOP_DELETE_SQL, STOP_UPSERT_SQL
        if self.read_only:
            raise PermissionError("read-only dashboard")
        with self._pool.connection() as conn:
            conn.execute(STOP_UPSERT_SQL if stopped else STOP_DELETE_SQL,
                         (run_id, note) if stopped else (run_id,))
            conn.commit()

    def guard_events(self, run: str | None = None, limit: int = 100, runs_filter: Optional[dict] = None) -> list:
        """Warnings and blocks, newest first: enforced rule firings (cc_rule_firings), then the cc_guard_events rows
        older than the first firing. `runs_filter` (shared mode, `{"workspace", "namespaces"}`): only events whose
        root run is in that run set (catalog_store.RUN_SET_SQL); None: the SQL unchanged."""
        from context_compiler import guard_store as gs
        params = {"run": run, "limit": int(limit)}
        alias, legacy = gs.ALIAS_EVENTS_SQL, gs.EVENTS_SQL
        if runs_filter is not None:
            alias, legacy, params = *self._run_set_events(gs.scoped_events_sql), {**params, **_run_set(runs_filter)}
        with self._pool.connection() as conn:
            rows = self._events_alias(conn, alias, legacy, params)
        return self._event_rows(rows)

    @staticmethod
    def _run_set_events(build) -> tuple:
        """Events whose root run is in the workspace's run set, and events with no run (an OpenAI-path budget
        event) whose request was recorded in the workspace (cc_guard_event_workspaces), unless the selection shows
        nothing."""
        from context_compiler.catalog_store import RUN_SET_SQL
        return build(f"(COALESCE(root_run_id, run_id) IN ({RUN_SET_SQL})"
                     " OR (COALESCE(root_run_id, run_id) IS NULL AND cardinality(%(scope_namespaces)s::text[]) > 0"
                     " AND request_id::text IN (SELECT g.request_id::text FROM cc_guard_event_workspaces g"
                     " WHERE g.workspace_id = ANY(%(scope_workspaces)s::text[]))))")

    def guard_summary(self, since, runs_filter: Optional[dict] = None) -> dict:
        from context_compiler import guard_store as gs
        params = {"since": since}
        alias, legacy = gs.ALIAS_SUMMARY_SQL, gs.EVENTS_SUMMARY_SQL
        if runs_filter is not None:
            alias, legacy, params = *self._run_set_events(gs.scoped_summary_sql), {**params, **_run_set(runs_filter)}
        with self._pool.connection() as conn:
            rows = self._events_alias(conn, alias, legacy, params)
        w, b = rows[0] if rows else (0, 0)
        return {"warnings": int(w or 0), "blocks": int(b or 0)}

    def guard_counts(self, ids: list) -> dict:
        from context_compiler.guard_store import ALIAS_COUNTS_SQL, EVENT_COUNTS_SQL
        if not ids:
            return {}
        with self._pool.connection() as conn:
            rows = self._events_alias(conn, ALIAS_COUNTS_SQL, EVENT_COUNTS_SQL, {"ids": list(ids)})
        return {str(r): (int(w or 0), int(b or 0)) for r, w, b in rows}

    def observed_runs(self, ids: list) -> set:
        """The ids (of the caller's already scoped runs, at most 1,000) that carry the observe-only source step (an OTLP or
        Bedrock trace import): what the "Observed only" badge reads. Ids only; a failed read says nothing is observed."""
        ids = [str(i) for i in list(ids)[:1000]]
        if not ids:
            return set()
        try:
            with self._pool.connection() as conn:
                rows = conn.execute("SELECT DISTINCT run_id::text FROM cc_trace_steps WHERE component = 'observe_only' "
                                    "AND run_id = ANY(%s::uuid[])", (ids,)).fetchall()
                conn.rollback()
            return {r[0] for r in rows}
        except Exception as e:  # noqa: BLE001 - a badge is a convenience
            logger.warning("observed runs not read: %s", type(e).__name__)
            return set()

    def run_guard(self, run_id: str) -> dict | None:
        """The run page's Guard strip: limits used by this run's session (and the run itself if a subagent), the
        session's guard events, and whether the run or its session is stopped."""
        from context_compiler.guard_store import (ALIAS_COUNTS_SQL, ALIAS_EVENTS_SQL, EVENT_COUNTS_SQL, EVENTS_SQL,
                                                  STOPS_SQL, settings_view)
        with self._pool.connection() as conn:
            row = conn.execute(RUN_GUARD_SQL, {"id": run_id}).fetchone()
            if row is None:
                return None
            rid, parent, cost, root_turns, family_cost = row
            root = str(parent or rid)
            entries = self._rules_entries(conn)
            settings = {s["scope"]: s for s in settings_view(entries)}
            warn_rules = {e["rule"]["id"]: e["rule"] for e in entries}
            stops = {str(r[0]) for r in self._soft_fetch(conn, STOPS_SQL)}
            events = self._events_alias(conn, ALIAS_EVENTS_SQL, EVENTS_SQL, {"run": root, "limit": 20})
            counts = self._events_alias(conn, ALIAS_COUNTS_SQL, EVENT_COUNTS_SQL, {"ids": [root]})
        used = {"session_usd": float(family_cost or 0.0), "session_turns": int(root_turns or 0)}
        if parent is not None:
            used["subagent_usd"] = float(cost or 0.0)
        stopped = next((i for i in (str(rid), root) if i in stops), None)
        w, b = (int(counts[0][1] or 0), int(counts[0][2] or 0)) if counts else (0, 0)
        return {"run_id": str(rid), "root_run_id": root, "is_subagent": parent is not None,
                "stopped": stopped is not None, "stopped_run_id": stopped,
                "limits": [{**{k: settings[s][k] for k in ("scope", "label", "unit", "warn", "block", "enabled")},
                            "used": used[s], **_repeat_fields(warn_rules.get(f"builtin.{s}"), used[s])}
                           for s in ("session_usd", "subagent_usd", "session_turns") if s in used],
                "events": self._event_rows(events, root=False), "warnings": w, "blocks": b}

    def rules_list(self, now=None) -> list:
        """Every effective rule (built-ins first) with its plain-words description, source (default | config | db),
        errors, whether the proxy runs it (active), its row's version and author, and firing counts over the last
        RULE_COUNT_DAYS days: fired (an enforced firing with an action done; replayed deferred blocks and shadow
        firings are not), would_fire (shadow), last_fired_at (ever)."""
        from datetime import datetime, timedelta, timezone
        from context_compiler import _core
        from context_compiler.guard_store import level_set
        now = now or datetime.now(timezone.utc)
        with self._pool.connection() as conn:
            entries = self._rules_entries(conn)
            ids = [e["rule"]["id"] for e in entries]
            counts = {r[0]: r[1:] for r in self._soft_fetch(conn, RULE_COUNTS_SQL,
                                                           {"since": now - timedelta(days=RULE_COUNT_DAYS)})}
            last = dict(self._soft_fetch(conn, RULE_LAST_FIRED_SQL, {"ids": ids}))
        out = []
        for e in entries:
            r = e["rule"]
            try:
                text = _core.rules_describe(json.dumps(r))
            except ValueError:
                text = ""
            row = e["row"] or {}
            fired, would = counts.get(r["id"], (0, 0))
            item = {**r, "builtin": r["id"].startswith("builtin."), "source": e["source"],
                    "version": int(row.get("version") or r.get("version") or 1),
                    "updated_at": row["updated_at"].isoformat() if row.get("updated_at") else None,
                    "updated_by": row.get("updated_by") or None, "description": text, "errors": e["errors"],
                    "active": e["active"], "fired_7d": int(fired or 0), "would_fire_7d": int(would or 0),
                    "last_fired_at": last[r["id"]].isoformat() if last.get(r["id"]) else None}
            ls = level_set(r)
            if ls is not None:
                item["level_set"] = ls
            out.append(item)
        return out

    def save_rule(self, rule, by: str) -> dict:
        from context_compiler.guard_store import save_rule
        return self._rules_write(lambda conn: save_rule(conn, rule, by, _rules_config()["rules"]))

    def delete_rule(self, rule_id: str) -> None:
        from context_compiler.guard_store import delete_rule
        self._rules_write(lambda conn: delete_rule(conn, rule_id))

    def reset_rule(self, rule_id: str) -> None:
        from context_compiler.guard_store import reset_rule
        self._rules_write(lambda conn: reset_rule(conn, rule_id))

    def _channel_rows(self, conn) -> dict:
        """id -> (channel, updated_at) of cc_rule_channels (sanitized: a stored row that cannot work is left out)."""
        from context_compiler.rule_actions import CHANNEL_ROWS_SQL, channels_from_rows
        try:
            rows = self._soft_fetch(conn, CHANNEL_ROWS_SQL)
        except Exception as e:  # a database that predates the scope columns (read-only dashboard): every channel is an org channel
            if type(e).__name__ != "UndefinedColumn":
                raise
            conn.rollback()
            rows = [(*r, "org", "", False, "") for r in self._soft_fetch(
                conn, "SELECT id, kind, config, updated_at FROM cc_rule_channels ORDER BY id")]
        chans = channels_from_rows([r[:3] for r in rows], [(r[0], r[4], r[5], r[6], r[7]) for r in rows])
        return {cid: (ch, next(r[3] for r in rows if r[0] == cid)) for cid, ch in chans.items()}

    def channels_list(self) -> list:
        """Channels in use (cc.config.json, then the database's, which win on the same id), masked: webhook URLs as
        scheme://host/… and headers by name only."""
        from context_compiler.rule_actions import channel_view
        with self._pool.connection() as conn:
            stored = self._channel_rows(conn)
        merged = {cid: (ch, "config", None) for cid, ch in _rules_config()["channels"].items()}
        merged.update({cid: (ch, "db", at) for cid, (ch, at) in stored.items()})
        return [{**channel_view(ch), "source": src, "updated_at": at.isoformat() if at else None}
                for cid, (ch, src, at) in sorted(merged.items())]

    def channel(self, cid: str):
        """The full channel (secrets included: for sending only, never for a response), or None."""
        with self._pool.connection() as conn:
            stored = self._channel_rows(conn)
        if cid in stored:
            return stored[cid][0]
        return _rules_config()["channels"].get(cid)

    def save_channel(self, cid, kind, config, scope=None) -> dict:
        """Create or update a channel (rule_actions.merge_channel: an omitted URL or header keeps the stored one).
        Returns the masked view."""
        from context_compiler.guard_store import WRITE_LOCK_SQL, RuleWriteError
        from context_compiler.rule_actions import CHANNEL_UPSERT_SQL, channel_view, merge_channel

        def run(conn):
            with conn.transaction():
                conn.execute(WRITE_LOCK_SQL)
                stored = self._channel_rows(conn)
                old = stored.get(str(cid or "").strip(), (None, None))[0]
                try:
                    ch = merge_channel(cid, kind, config, old, scope)
                except ValueError as e:
                    raise RuleWriteError(str(e)) from None
                conn.execute(CHANNEL_UPSERT_SQL, (ch["id"], ch["kind"], json.dumps(ch["config"]), ch.get("scope_kind") or "org",
                                                  ch.get("scope_id") or "", bool(ch.get("fallback_only")), ch.get("route") or ""))
            return channel_view(ch)
        return self._rules_write(run)

    def delete_channel(self, cid: str) -> None:
        from context_compiler.guard_store import WRITE_LOCK_SQL, RuleWriteError
        from context_compiler.rule_actions import CHANNEL_DELETE_SQL

        def run(conn):
            with conn.transaction():
                conn.execute(WRITE_LOCK_SQL)
                if conn.execute(CHANNEL_DELETE_SQL, (cid,)).rowcount == 0:
                    raise RuleWriteError("channel not found (a channel from cc.config.json is removed there)",
                                         status=404)
        self._rules_write(run)

    def cache_miss_summary(self, range_id: str = "7d", block_at: float = 1.0, runs_filter: Optional[dict] = None,
                           now=None) -> dict:
        """cc_cache_misses over a window (24h | 7d | 30d): per cause the count, extra USD, tokens, unpriced rows and
        the rows a `block_at` limit would have blocked (a priced miss above it that is not a first request or `ours`);
        the top conversations by extra cost. Every number is computed in SQL; rows hold ids, causes and numbers."""
        from datetime import datetime, timedelta, timezone
        from context_compiler.catalog_store import RUN_SET_SQL
        hours = FA_RANGES.get(range_id, FA_RANGES["7d"])[0]
        now = now or datetime.now(timezone.utc)
        params = {"since": now - timedelta(hours=hours), "block_at": float(block_at)}
        scope = ""
        if runs_filter is not None:
            scope = CM_SCOPE.format(run_set=RUN_SET_SQL)
            params.update(_run_set(runs_filter))
        base = CM_BASE.format(scope=scope)
        with self._pool.connection() as conn:
            causes = self._soft_fetch(conn, base + CM_BY_CAUSE_SQL, params)
            convs = self._soft_fetch(conn, base + CM_TOP_CONVS_SQL, params)
            actions = self._soft_fetch(conn, base + CM_BY_ACTION_SQL, params)
        by_cause = [{"cause": c, "count": int(n), "extra_usd": float(u or 0), "tokens": int(t or 0),
                     "unpriced": int(up or 0), "would_block": int(wb or 0),
                     # predicted = the guard's rows; observed = the response really read 0 cached tokens
                     "observed": int(ob or 0), "observed_usd": float(obu or 0), "still_hit": int(hit or 0)}
                    for c, n, u, t, up, wb, ob, obu, hit in causes]
        first = None
        with self._pool.connection() as conn:
            row = self._soft_fetch(conn, CM_FIRST_SQL, {})
            first = row[0][0] if row and row[0][0] else None
        # first_row_at is the oldest row ever recorded; observed rows are never a subset of ranges older than it
        return {"range": range_id, "block_at": float(block_at), "by_cause": by_cause,
                "first_row_at": first.isoformat() if first else None,
                "top_conversations": [{"conversation_id": c, "count": int(n), "extra_usd": float(u or 0),
                                       "tokens": int(t or 0), "top_cause": tc, "run_id": str(r) if r else None}
                                      for c, n, u, t, tc, r in convs],
                "by_action": {a: int(n) for a, n in actions}}

    def rule_firings(self, rule: str | None = None, run: str | None = None, limit: int = 100,
                     run_ids: Optional[list] = None) -> list:
        """Rule firings, newest first, with per-action outcomes; `run` matches the run or its root run. `run_ids` (a
        resolved run / session scope): only the firings of those runs."""
        sql, params = RULE_FIRINGS_SQL, {"rule": rule, "run": run, "limit": int(limit)}
        if run_ids is not None:
            sql, params = RULE_FIRINGS_SCOPED_SQL, {"rule": rule, "scope_ids": list(run_ids), "limit": int(limit)}
        with self._pool.connection() as conn:
            rows = self._soft_fetch(conn, sql, params)
        return [{"id": int(i), "created_at": c.isoformat(), "rule_id": rid, "rule_name": name or rid,
                 "rule_version": int(v or 1), "run_id": str(r) if r else None,
                 "root_run_id": str(rr) if rr else None, "request_id": q or None, "trigger": t, "mode": m,
                 "matched": mt if isinstance(mt, dict) else {}, "actions": a if isinstance(a, list) else [],
                 "outcome": o}
                for i, c, rid, name, v, r, rr, q, t, m, mt, a, o in rows]

    def rule_activity(self, ids: list, range_id: str = "7d", runs_filter: Optional[dict] = None, now=None) -> dict:
        """Per-rule firing activity (GET /api/rules/activity): the database counts firings per rule per UTC hour (fired:
        enforced with an action that took effect; would_fire: shadow; blocked: fired with a block among the actions) and the
        Rust core (cc-rules activity) buckets, zero-fills and totals them. `runs_filter` keeps the workspace run set's firings."""
        from datetime import datetime, timedelta, timezone
        from context_compiler import _core
        from context_compiler.catalog_store import RUN_SET_SQL
        now = now or datetime.now(timezone.utc)
        days = {"24h": 1, "7d": 7, "30d": 30}.get(range_id, 7)
        params = {"since": now - timedelta(days=days + 1), "ids": list(ids)}
        scope = ""
        if runs_filter is not None and runs_filter.get("run_ids"):
            scope = " AND COALESCE(f.root_run_id, f.run_id) = ANY(%(scope_ids)s::text[])"
            params["scope_ids"] = list(runs_filter["run_ids"])
        elif runs_filter is not None:
            scope = FA_SCOPE.format(run_set=RUN_SET_SQL)
            params.update(_run_set(runs_filter))
        with self._pool.connection() as conn:
            rows = self._soft_fetch(conn, RULE_ACTIVITY_SQL.format(scope=scope), params)
        flat = []
        for rid, hour, fired, would, blocked in rows:
            for kind, n in (("fired", fired), ("would_fire", would), ("blocked", blocked)):
                if n:
                    flat.append([rid, int(hour), kind, int(n)])
        try:
            return json.loads(_core.rules_activity(json.dumps(flat), json.dumps(list(ids)), range_id, int(now.timestamp())))
        except AttributeError:
            return {"available": False, "reason": "this build of the core has no rule activity buckets yet"}

    def rule_firing_analytics(self, range_id: str = "7d", rule: str | None = None, runs_filter: Optional[dict] = None,
                              now=None) -> dict:
        """Analytics over cc_rule_firings for a window (24h | 7d | 30d) against the window before it, content-free
        (rule id and name, action, mode, counts, run ids). Every count, share and change is computed in SQL; each
        row carries the runs behind it (run_ids, at most 50) and `unlinked`, the firings with no run (an overall
        total: only local mode has them, since a workspace run set keeps runs). `runs_filter` (shared mode) keeps
        the firings whose root run is in the workspace's run set."""
        from datetime import datetime, timedelta, timezone
        from context_compiler.catalog_store import RUN_SET_SQL
        hours, unit, step = FA_RANGES.get(range_id, FA_RANGES["7d"])
        now = now or datetime.now(timezone.utc)
        since = now - timedelta(hours=hours)
        params = {"since": since, "prev_since": since - timedelta(hours=hours), "now": now, "rule": rule or None,
                  "unit": unit, "step": step, "limit": 10}
        scope = ""
        if runs_filter is not None and runs_filter.get("run_ids"):
            scope = FA_SCOPE_IDS  # a run / session scope: the ids are already inside the caller's run set
            params["scope_ids"] = list(runs_filter["run_ids"])
        elif runs_filter is not None:
            scope = FA_SCOPE.format(run_set=RUN_SET_SQL)
            params.update(_run_set(runs_filter))
        base = FA_BASE.format(scope=scope)

        def ids(x):
            return [str(i) for i in x or []]

        def group(rows):
            return [{"key": k, "count": int(n), "enforce": int(e), "shadow": int(sh),
                     "share_pct": float(p) if p is not None else None, "unlinked": int(u), "runs": int(r),
                     "run_ids": ids(i)} for k, n, e, sh, p, u, r, i in rows]

        def rule_rows(rows):
            return [{"rule_id": rid, "name": name, "count": int(n), "enforce": int(e), "shadow": int(sh),
                     "share_pct": float(p) if p is not None else None, "unlinked": int(u), "runs": int(r),
                     "run_ids": ids(i), "previous": int(pv), "change_pct": float(ch) if ch is not None else None}
                    for rid, name, n, e, sh, p, u, r, i, pv, ch in rows]

        with self._pool.connection() as conn:
            def fetch(sql, extra=None):
                return self._soft_fetch(conn, base + sql, {**params, **(extra or {})})
            t = fetch(FA_TOTAL_SQL) or [(0, 0, 0, 0, 0, 0, [])]  # [] : a database without cc_rule_firings
            top = fetch(FA_RULES_SQL.format(having=FA_RULES_TOP))
            shadow_only = fetch(FA_RULES_SQL.format(having=FA_RULES_SHADOW_ONLY), {"limit": 25})
            fired = {r[0] for r in fetch(FA_FIRED_RULES_SQL)}
            groups = {k: group(fetch(sql)) for k, sql in FA_GROUPS.items()}
            series = fetch(FA_SERIES_SQL)
            top_runs = fetch(FA_TOP_RUNS_SQL)
            never = []
            if not rule:
                entries = self._rules_entries(conn)
                never = sorted(e["rule"]["id"] for e in entries if e["active"] and e["rule"]["id"] not in fired)
        n, enf, sh, prev, unl, runs, rids = t[0]
        return {"range": range_id if range_id in FA_RANGES else "7d", "unit": unit, "since": since.isoformat(),
                "rule": rule or None,
                "total": {"count": int(n), "enforce": int(enf), "shadow": int(sh), "previous": int(prev),
                          "unlinked": int(unl), "runs": int(runs), "run_ids": ids(rids)},
                "top_rules": rule_rows(top), "shadow_only_rules": rule_rows(shadow_only), "never_fired_rules": never,
                "by_action": groups["action"], "by_mode": groups["mode"], "by_trigger": groups["trigger"],
                "by_client": groups["client"], "by_model": groups["model"], "by_namespace": groups["namespace"],
                "series": [{"bucket": b.isoformat(), "count": int(c), "enforce": int(e), "shadow": int(s2),
                            "unlinked": int(u), "runs": int(r), "run_ids": ids(i)} for b, c, e, s2, u, r, i in series],
                "top_runs": [{"run_id": str(r), "count": int(c), "enforce": int(e), "shadow": int(s2), "client": cl}
                             for r, c, e, s2, cl in top_runs],
                "by_tool": {"recorded": False, "reason": FA_NO_TOOL},
                "false_positive": {"recorded": False, "reason": FA_NO_ACK}}

    @_timeboxed(lambda kind, range_id, runs_filter=None, now=None: _guard_series.empty(kind, range_id))
    def query_guard_series(self, kind: str, range_id: str, runs_filter: Optional[dict] = None, now=None) -> dict:
        """GET /api/guard/series (dashboard/guard_series.py): bucketed counts of guard firings, tool decisions, secret and
        personal-data findings or loop stops over a window and the one before, in the caller's run set (shared mode: the
        rows whose root run is in the workspace's run set; budget events without a run only through their request's
        workspace), narrowed by `runs_filter["clients"]`. Counts only. A table a database lacks reads as no rows."""
        import psycopg
        from context_compiler.catalog_store import RUN_SET_SQL
        from context_compiler.dashboard import guard_series as gs
        win = gs.window(range_id, now)
        params = {k: v for k, v in win.items() if not k.startswith("_") and k != "now"}
        shared = runs_filter is not None and ("workspace" in runs_filter or "namespaces" in runs_filter)
        if shared:
            params.update(_run_set(runs_filter))
        clients = (runs_filter or {}).get("clients")

        def pick_for(col: str) -> str:
            if clients is None:
                return ""
            cs, cp = client_sql(clients, col)
            params.update(cp)
            return " AND " + cs

        def run_vis(col: str) -> str:  # rows keyed by a run (not nec. a root): the run's root must be in the run set
            return (f" AND {col} IN (SELECT vx.run_id FROM cc_runs vx WHERE COALESCE(vx.parent_run_id, vx.run_id) IN "
                    f"({RUN_SET_SQL}))") if shared else ""

        with self._pool.connection() as conn:
            self._timebox(conn)

            def fetch(sql: str) -> list:
                try:
                    return self._runs_query(conn, sql, params).fetchall()
                except psycopg.errors.UndefinedTable:  # a database from before the table: no rows
                    conn.rollback()
                    self._timebox(conn)
                    return []

            if kind in ("firings", "loops"):
                vis = ""
                if shared:  # root runs in the run set; a run-less budget event only by its request's workspace
                    vis = (f" AND (x.rr IN ({RUN_SET_SQL}) OR (x.rr IS NULL AND cardinality(%(scope_namespaces)s::text[]) > 0"
                           " AND x.req IN (SELECT w.request_id::text FROM cc_guard_event_workspaces w"
                           " WHERE w.workspace_id = ANY(%(scope_workspaces)s::text[]))))")
                fmt = {"vis": vis, "pick": pick_for("x.rr")}
                rows = fetch(gs.EVENT_BUCKETS_SQL.format(**fmt))
                if kind == "loops":
                    return gs.loops(rows, range_id, win)
                clients_rows = fetch(gs.EVENT_CLIENTS_SQL.format(**fmt))
                runs = (fetch(gs.EVENT_RUNS_SQL.format(**fmt)) or [(0,)])[0][0]
                ids = sorted({r[3] for r in rows if not r[0]})
                names = dict(self._soft_fetch(conn, gs.RULE_NAMES_SQL, {"ids": ids})) if ids else {}
                return gs.firings(rows, clients_rows, runs, names, range_id, win)
            if kind == "tools":
                fmt = {"vis": run_vis("d.run_id"), "pick": pick_for("d.run_id")}
                return gs.tools(fetch(gs.TOOL_BUCKETS_SQL.format(**fmt)), fetch(gs.TOOL_BY_TOOL_SQL.format(**fmt)), range_id, win)
            fmt = {"vis": run_vis("t.run_id"), "pick": pick_for("t.run_id")}
            return gs.secrets(fetch(gs.SECRET_BUCKETS_SQL.format(**fmt)), fetch(gs.PII_BUCKETS_SQL.format(**fmt)), range_id, win)

    def replay_data(self, since: float, max_runs: int, deadline: float | None = None) -> dict:
        """Recorded calls and tool events for a rule preview (guard_replay.load_recorded), in a rolled-back
        transaction; every statement (and the wait for a connection) ends by `deadline` (time.monotonic)."""
        import time as _t
        from context_compiler.guard_replay import load_recorded
        left = None if deadline is None else deadline - _t.monotonic()
        if left is not None and left <= 0:
            raise TimeoutError("no time left to load")
        with self._pool.connection(timeout=left) as conn:
            try:
                return load_recorded(conn, since, max_runs, deadline=deadline)
            finally:
                conn.rollback()

    def advisor_actions(self) -> dict:
        """finding_key -> {rule, discriminator, applied_at, run_id, note}; {} when the table does not exist yet (a
        read-only dashboard on a database the proxy has not migrated)."""
        import psycopg
        with self._pool.connection() as conn:
            try:
                rows = conn.execute(ADVISOR_ACTIONS_SQL).fetchall()
            except psycopg.errors.UndefinedTable:
                conn.rollback()
                return {}
        return {k: {"rule": r, "discriminator": d, "applied_at": a.isoformat(), "run_id": str(rid) if rid else None,
                    "note": n or ""} for k, r, d, a, rid, n in rows}

    def set_advisor_action(self, finding_key: str, rule: str, discriminator: str, applied: bool,
                           run_id: str | None = None, note: str = "") -> None:
        """Mark a finding applied (keeps the first applied_at, updates the note) or unmark it. Never read-only."""
        if self.read_only:
            raise PermissionError("read-only dashboard")
        with self._pool.connection() as conn:
            if applied:
                conn.execute(ADVISOR_ACTION_UPSERT_SQL, (finding_key, rule, discriminator, run_id, note))
            else:
                conn.execute("DELETE FROM cc_advisor_actions WHERE finding_key = %s", (finding_key,))
            conn.commit()

    def advisor_scan(self, now=None, budget_s: float = ADVISOR_SCAN_BUDGET_S) -> dict:
        """Per-run Advisor findings (DB rules; cached per run) of the newest top-level runs, within a time budget.
        The budget is checked between runs: a run already being analysed finishes, so a scan can overrun the
        budget by one run's analysis (itself bounded by ADVISOR_ROWS and the per-run caps). `partial` when the
        run cap or the budget was hit, a run failed, or a run's own analysis was partial."""
        import time
        from datetime import datetime, timedelta, timezone
        now = now or datetime.now(timezone.utc)
        since = now - timedelta(days=ADVISOR_SCAN_DAYS)
        with self._pool.connection() as conn:
            rows = conn.execute(ADVISOR_SCAN_SQL, {"since": since, "limit": ADVISOR_SCAN_LIMIT}).fetchall()
        deadline = time.monotonic() + budget_s
        out, partial = [], len(rows) >= ADVISOR_SCAN_LIMIT
        for rid, title, started in rows:
            if time.monotonic() > deadline:
                partial = True
                break
            try:
                res = self.query_run_advisor(str(rid))
            except Exception as e:
                logger.warning("advisor scan skipped a run: %s", type(e).__name__)
                partial = True
                continue
            if res is None:
                continue
            partial = partial or bool(res.get("partial"))
            out.append({"run_id": str(rid), "title": title or "", "started_at": started.isoformat(),
                        "findings": res["findings"]})
        return {"runs": out, "partial": partial, "since": since.isoformat()}

    @staticmethod
    def _requests_of(conn, ids: list, turn: int | None, lim: int | None = None) -> dict:
        """Requests of the runs `ids` (usage and trace rows merged per request id), in time order. The newest
        `lim` rows; `usage_total` is how many usage rows match (the list shows "N of M"). Each request's cost and
        miss flag come from context_compiler.spend (the miss rule sees every earlier row, not just these)."""
        from context_compiler import spend as sp
        lim = RUN_REQUEST_ROWS if lim is None else lim
        p = {"ids": ids, "turn": turn, "limit": lim}
        usage = conn.execute(sp.flagged_cte(sp.FAMILY_PRE) + RUN_USAGE_FLAGGED_SQL, p).fetchall()
        usage_total = conn.execute(RUN_USAGE_COUNT_SQL, p).fetchone()[0] if len(usage) >= lim else len(usage)
        steps = conn.execute(RUN_STEPS_SQL, p).fetchall()
        priced = sp.price([{"key": str(i), "model": u[4] or "", "miss": bool(u[11]), "requests": 1, "billed": 1,
                            "input_tokens": int(u[5] or 0), "cache_read_tokens": int(u[6] or 0),
                            "cache_write_tokens": int(u[7] or 0), "cache_write_1h_tokens": int(u[8] or 0),
                            "output_tokens": int(u[9] or 0)} for i, u in enumerate(usage)])

        def blank(rid, rrun, t, ts):
            return {"request_id": str(rid), "run_id": str(rrun) if rrun else None, "turn_seq": t, "created_at": ts,
                    "model": "", "traced": False, "has_usage": False, "warned": False, "blocked": False,
                    "error": False, "input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0,
                    "cache_write_1h_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "cache_hit_rate": 0.0,
                    "miss": False, "compression_tokens_saved": 0, "compression_tokens_added": 0,
                    "compression_usd_saved": 0.0, "retry": False, "latency_ms": None,
                    "latency_source": None}

        by: dict = {}
        for rid, rrun, t, ts, warned, blocked, error, model, c_saved, c_added, c_usd, retry, *rest in steps:
            if rid is None:
                continue
            r = by.setdefault(str(rid), blank(rid, rrun, t, ts))
            r.update(traced=True, warned=bool(warned), blocked=bool(blocked), error=bool(error), model=model or "",
                     retry=bool(retry),
                     compression_tokens_saved=int(c_saved or 0), compression_tokens_added=int(c_added or 0),
                     compression_usd_saved=round(float(c_usd or 0.0), 6))
            if rest and rest[0] is not None:  # arrival -> response finished (trace timing)
                r["latency_ms"] = round(float(rest[0]), 1)
                r["latency_source"] = "trace"
        for i, (rid, rrun, t, ts, model, inp, cr, cw, cw1h, out, latency, miss) in enumerate(usage):
            if rid is None:
                continue
            r = by.setdefault(str(rid), blank(rid, rrun, t, ts))
            total_in = inp + cr + cw
            c = priced.get(str(i)) or sp.empty()
            r.update(has_usage=True, model=model or r["model"], input_tokens=inp, cache_read_tokens=cr,
                     cache_write_tokens=cw, cache_write_1h_tokens=int(cw1h or 0), output_tokens=out,
                     cost_usd=round(c["cost_usd"], 6), priced=not c["unpriced_requests"],
                     cache_hit_rate=round(cr / total_in, 4) if total_in else 0.0, miss=bool(miss))
            if r["latency_ms"] is None and latency is not None:  # usage row latency (no trace timing)
                r["latency_ms"] = float(latency)
                r["latency_source"] = "usage"  # arrival -> reply usage received (~ response finished)
        reqs = sorted(by.values(), key=lambda r: r["created_at"])
        for r in reqs:
            r["created_at"] = r["created_at"].isoformat()
        return {"requests": reqs, "truncated": len(usage) >= lim or len(steps) >= lim,
                "usage_rows": len(usage), "usage_total": int(usage_total or 0)}

    def query_run_context(self, run_id: str, request_id: str | None = None) -> dict | None:
        """The run Context tab: every query groups in the database (no per-row fetch); cc_analytics computes the
        report. Pieces, the prompt and the fill are the root run's own conversation (its subagents' contexts are
        separate); compression strategies cover the run family, like the Overview's savings. `request_id` picks the
        request whose prompt is shown (default: the latest with telemetry)."""
        from context_compiler.trace import COMPONENTS
        comps = {c[0]: c[1] for c in COMPONENTS if c[2] == "compression"}
        with self._pool.connection() as conn:
            ids = self._run_ids(conn, run_id)
            if not ids:
                return None
            p = {"r": run_id, "ids": ids}
            pieces = conn.execute(RUN_CONTEXT_PIECES_SQL, {**p, "limit": RUN_CONTEXT_PIECES}).fetchall()
            family = conn.execute(RUN_CONTEXT_FAMILY_SQL, p).fetchone()
            usage = conn.execute(RUN_CONTEXT_USAGE_SQL, {**p, "limit": RUN_AGGREGATE_ROWS}).fetchall()[::-1]
            if request_id is None:
                row = conn.execute(RUN_CONTEXT_LATEST_REQUEST_SQL, {**p, "recent": RUN_CONTEXT_RECENT_ROWS}).fetchone()
                request_id = str(row[0]) if row else None
            req = conn.execute(RUN_CONTEXT_REQUEST_SQL, {**p, "q": request_id}).fetchall() if request_id else []
            strategies = conn.execute(RUN_CONTEXT_STRATEGIES_SQL, {**p, "comps": list(comps)}).fetchall()
        report = context_report(context_input(pieces, req, request_id, usage, strategies))
        return {**report, "run_id": run_id, "request_found": bool(req),
                "scope": {"pieces": "root run", "fill": "root run", "compression": "run family"},
                "family": {"runs": int(family[0] or 0), "pieces": int(family[1] or 0), "content": int(family[2] or 0)},
                "strategy_labels": comps,
                "truncated": {"pieces": len(pieces) >= RUN_CONTEXT_PIECES, "requests": len(usage) >= RUN_AGGREGATE_ROWS}}

    def query_run_quality(self, run_id: str, can_view_content: bool = False) -> dict | None:
        with self._pool.connection() as conn:
            ids = self._run_ids(conn, run_id)
            if not ids:
                return None
            p = {"ids": ids}
            rows = conn.execute(
                """SELECT DISTINCT ON (u.kind) u.kind, u.hash, v.tokens, LEFT(v.text, 300),
                          (SELECT COUNT(DISTINCT u2.hash) FROM cc_prompt_usage u2
                           WHERE u2.kind = u.kind AND u2.run_id = ANY(%(ids)s::uuid[]))
                   FROM cc_prompt_usage u JOIN cc_prompt_versions v ON v.hash = u.hash
                   WHERE u.run_id = ANY(%(ids)s::uuid[]) ORDER BY u.kind, u.last_used DESC""", p).fetchall()
            hashes = [r[1] for r in rows]
            scores = conn.execute("SELECT hash, dimension, score, findings FROM cc_prompt_scores WHERE hash = ANY(%s)",
                                  (hashes,)).fetchall() if hashes else []
            asks = conn.execute(
                """SELECT created_at, mode, action, p_ambiguous, clarity, questions, turn_seq
                   FROM cc_ask_first_events WHERE run_id = ANY(%(ids)s::uuid[]) ORDER BY created_at""", p).fetchall()
            cbe = conn.execute(
                """SELECT COUNT(*), AVG(overall_score), MIN(overall_score), AVG(groundedness_score),
                          AVG(relevancy_score), """ + AVG_HALLUCINATION_SQL + """ FROM cc_cbe_evaluations WHERE run_id = ANY(%(ids)s::uuid[]) AND """ + REAL_EVAL_SQL,
                p).fetchone()

        def r3(v):
            return round(float(v), 3) if v is not None else None
        out = _prompt_payload(rows, scores, asks)
        out["evaluations"] = {"count": int(cbe[0] or 0), "avg_overall": r3(cbe[1]), "min_overall": r3(cbe[2]),
                              "avg_groundedness": r3(cbe[3]), "avg_relevancy": r3(cbe[4]),
                              "avg_hallucination": r3(cbe[5])}
        from context_compiler import eval_ingest
        with self._pool.connection() as conn:
            out["outcome_evaluations"] = eval_ingest.for_runs(conn, p['ids'])
        out["ask_first"].reverse()  # newest first
        from context_compiler.readiness import views as _rv
        with self._pool.connection() as conn:
            out["readiness"] = _rv.run_rows(conn, p["ids"], can_view_content=can_view_content)
        out["run_id"] = run_id
        return out

    def run_for_span(self, span_id: str) -> dict | None:
        """Top-level run a span belongs to and the turn it ran in (for redirects from the old Agent Run
        page): {"run_id", "turn_seq"} (turn None when not recorded), or None."""
        with self._pool.connection() as conn:
            row = conn.execute(
                # Inner join: a span whose run has no cc_runs row yields no run; a parent without a row
                # falls back to the run itself, so the id returned always has a row.
                """SELECT COALESCE(p.run_id, r.run_id), s.turn_seq FROM cc_spans s JOIN cc_runs r ON r.run_id = s.run_id
                   LEFT JOIN cc_runs p ON p.run_id = r.parent_run_id
                   WHERE s.span_id = %s::uuid AND s.run_id IS NOT NULL LIMIT 1""", (span_id,)).fetchone()
        return {"run_id": str(row[0]), "turn_seq": row[1]} if row and row[0] else None

    def query_run_handoff_info(self, run_id: str) -> dict | None:
        """The run, its subagent runs and their traced requests (for handoff <-> trace notes)."""
        with self._pool.connection() as conn:
            family = self._run_family(conn, run_id)
            if not family:
                return None
            steps = conn.execute(RUN_STEPS_SQL, {"ids": [str(r[0]) for r in family], "turn": None,
                                                 "limit": HANDOFF_STEPS_LIMIT}).fetchall()
        return {"run": _run_dict(family[0]), "children": [_run_dict(k) for k in family[1:]],
                "requests": [{"request_id": str(s[0]), "run_id": str(s[1]), "turn_seq": s[2], "created_at": s[3]}
                             for s in steps if s[0] is not None],
                "truncated": len(steps) >= HANDOFF_STEPS_LIMIT}

    def set_run_cwd(self, run_id: str, cwd: str) -> None:
        """Decision 7: fill an empty cwd once. Never in read-only mode."""
        if self.read_only:
            return
        with self._pool.connection() as conn:
            conn.execute("UPDATE cc_runs SET cwd = %s WHERE run_id = %s::uuid AND cwd = ''", (cwd, run_id))
            conn.commit()

    def query_fired(self, component: str, actions: list, since, limit: int = 200, run_ids: Optional[list] = None) -> dict:
        """Requests where a component took one of `actions` since `since`, grouped by top-level run. `run_ids`: only
        steps of those runs (a scoped pipeline graph's click-through); None = every run (the Overview)."""
        scope = {} if run_ids is None else {"scope_ids": list(run_ids)}
        with self._pool.connection() as conn:
            rows = conn.execute(FIRED_SQL.format(where="" if run_ids is None else SCOPE_RUNS_WHERE.format(a="")),
                                {"component": component, "actions": list(actions), "since": since,
                                 "limit": limit, **scope}).fetchall()
            ids = sorted({str(r[1]) for r in rows if r[1]})
            runs = conn.execute(
                """SELECT k.run_id, COALESCE(p.run_id, k.run_id), COALESCE(p.title, k.title)
                   FROM cc_runs k LEFT JOIN cc_runs p ON p.run_id = k.parent_run_id
                   WHERE k.run_id = ANY(%s::uuid[])""", (ids,)).fetchall() if ids else []
        info = {str(a): (str(b), t or "") for a, b, t in runs}
        summary = self.query_stage_summary(component, since, run_ids)
        reqs, per_root = [], {}
        for rid, run_id, turn, ts, action in rows:
            root, title = info.get(str(run_id), (None, "")) if run_id else (None, "")
            reqs.append({"request_id": str(rid), "run_id": str(run_id) if run_id else None, "root_run_id": root,
                         "turn_seq": turn, "created_at": ts.isoformat(), "action": action})
            if root:
                e = per_root.setdefault(root, {"run_id": root, "title": title, "requests": 0})
                e["requests"] += 1
        return {"requests": reqs, "runs": sorted(per_root.values(), key=lambda e: -e["requests"]),
                "unattributed": sum(1 for r in reqs if not r["root_run_id"]), "truncated": len(rows) >= limit,
                "summary": summary}

    def query_stage_summary(self, component: str, since, run_ids: Optional[list] = None) -> dict:
        """One stage's counts for the click-through panel: the same statements and the same stage_summary() the graph
        boxes use, so the panel and the box cannot disagree. `run_ids`: only steps of those runs (scoped graph)."""
        p = {"since": since, "component": component}
        w = "AND component = %(component)s"
        sw, tw = "AND s.key = %(component)s", ""
        if run_ids is not None:
            p["scope_ids"] = list(run_ids)
            w += " " + SCOPE_RUNS_WHERE.format(a="")
            sw += " " + SCOPE_RUNS_WHERE.format(a="t.")
            tw = " " + SCOPE_RUNS_WHERE.format(a="")
        from context_compiler.trace import SUB_STAGE_HOSTS, substage_rows
        if component in SUB_STAGE_HOSTS:  # carried in another row's detail: counted from the same expansion
            with self._pool.connection() as conn:
                subs = conn.execute(SUBSTAGE_SQL.format(where=sw), p).fetchall()
                total = conn.execute("SELECT COUNT(DISTINCT request_id) FROM cc_trace_steps "
                                     "WHERE created_at >= %(since)s" + tw, p).fetchone()[0]
            a_rows, d_rows = substage_rows(subs)
            by_action = {r["action"]: r["requests"] for r in a_rows}
            return stage_summary(component, {}, by_action, d_rows, int(total or 0)) | {
                "by_action": by_action, "window_requests": int(total or 0)}
        with self._pool.connection() as conn:
            row = conn.execute(STAGE_STATS_SQL.format(where=w), p).fetchone()
            acts = conn.execute(STAGE_ACTIONS_SQL.format(where=w), p).fetchall()
            decs = conn.execute(STAGE_DECISIONS_SQL.format(where=w), p).fetchall()
            total = conn.execute("SELECT COUNT(DISTINCT request_id) FROM cc_trace_steps WHERE created_at >= %(since)s" + tw,
                                 p).fetchone()[0]
        return stage_summary(component, _stage_row(row) if row else {}, {a: int(n) for _, a, n in acts},
                             [_decision_row(r) for r in decs], int(total or 0)) | {
            "by_action": {a: int(n) for _, a, n in acts}, "window_requests": int(total or 0)}

    def query_overview(self, since, runs_filter: Optional[dict] = None) -> dict:
        """Overall dashboard: spend, cache, run counts, safety, top runs, component graph, unattributed data.
        Every tile uses the same `since` window. `runs_filter` (shared mode): see _workspace_overview."""
        if runs_filter is not None:
            return self._workspace_overview(since, runs_filter)
        import math
        from datetime import datetime, timezone
        from context_compiler import spend as sp
        hours = max(1, min(24 * 30, math.ceil((datetime.now(timezone.utc) - since).total_seconds() / 3600)))
        usage = self.query_llm_usage(hours, since=since)
        p = {"since": since}
        with self._pool.connection() as conn:
            agg = self._runs_query(conn, OVERVIEW_RUNS_SQL, p).fetchone()
            # One scan of the window for the three distinct-request counts (total, with a pipeline-step error,
            # not tied to a run) that were three scans.
            roll = None
            from context_compiler.dashboard import rollup as _rollup
            _src = _rollup.src_for(self, None)
            if _src is not None:  # hourly rollup + live head/tail: exact request counts, current to now
                roll = _src.overview(since)
            if roll is not None:
                total, errs, traced = roll["requests"], roll["errors"], roll["unattributed"]
            else:
                total, errs, traced = conn.execute(OVERVIEW_REQUEST_COUNTS_SQL, p).fetchone()
            facts = roll.get("facts") if roll is not None else None
            if facts is None:  # no rollup (or hours rolled before the facts table): the same facts from the steps
                facts = overview_facts_direct(conn, since)
            output_split = _overview_output_split(conn, since)
        eval_obs = self._overview_eval_obs(since, "", {}, int((usage.get('totals') or {}).get('requests') or 0), drift=True,
                                           obs_requests=(total, errs))
        if roll is not None:
            g = {"components": roll["components"], "requests": roll["requests"], "decisions": roll["decisions"],
                 "actions": [{"component": c, "action": a, "requests": n} for c, a, n in roll["actions"]],
                 "substages": roll["substages"]}
        else:
            g = self.query_trace_graph(since, detail=False, requests=total)
        t = usage.get("totals") or {}
        split = usage.pop("split", None) or {}
        in_runs, un = split.get("runs") or sp.empty(), split.get("unattributed") or sp.empty()
        both = sp.merge([in_runs, un])
        return {
            "since": since.isoformat(), "hours": hours,
            # Spend = every usage row in the window (scope "window"): in runs + unattributed (the split below).
            "spend": {**{k: t.get(k, 0) for k in ("cost", "cost_without_cache", "cache_savings", "requests",
                                                  "billed_requests", "unpriced_requests")},
                      "scope": "window", "approximate": bool(both["approximate"]),
                      "in_runs_usd": round(in_runs["cost_usd"], 6), "unattributed_usd": round(un["cost_usd"], 6),
                      "in_runs_requests": int(in_runs["requests"]), "unattributed_requests": int(un["requests"]),
                      **({} if output_split is None else {"output_split": output_split})},
            "cache": {"hit_rate": t.get("cache_hit_rate", 0.0), "misses": int(both["cache_misses"]),
                      "miss_cost_usd": round(both["miss_cost_usd"], 6), "scope": "window"},
            **_overview_run_tiles(agg, in_runs, facts),
            "top_runs": self.query_runs(since, 10, "cost", ""),
            "graph": build_graph(g["components"], g["actions"], g["requests"], since.isoformat(), [],
                                g.get("decisions"), g.get("substages")),
            "unattributed": {"llm_calls": int(un["requests"]), "cost_usd": round(un["cost_usd"], 6),
                             "traced_requests": int(traced or 0)},
            **eval_obs,
            # served from the hourly rollup: current to `as_of` (the open hours are read live)
            **({} if roll is None else {"as_of": roll["as_of"], "rollup": {"through": roll["rolled_through"]}}),
        }

    def query_origin_coverage(self, since, runs_filter: Optional[dict] = None) -> dict:
        """How well runs in the window were classified: counts by origin, `legacy` (recorded before classification
        existed, excluded from every rate), and the unknown rate over the rest, with the reason codes of the unknown
        runs that have one. `runs_filter` (shared mode): only that workspace's run families."""
        p: dict = {"since": since}
        fam = ""
        if runs_filter is not None:
            from context_compiler.catalog_store import RUN_SET_SQL
            p.update(_run_set(runs_filter))
            fam = (f" AND run_id IN (SELECT k.run_id FROM cc_runs k WHERE COALESCE(k.parent_run_id, k.run_id) "
                   f"IN ({RUN_SET_SQL}))")
        with self._pool.connection() as conn:
            try:
                rows = self._runs_query(conn, "SELECT origin, origin_reason, COUNT(*) FROM cc_runs "
                                              "WHERE ended_at >= %(since)s" + fam + " GROUP BY 1, 2", p).fetchall()
            finally:
                conn.rollback()
        return origin_coverage(rows)

    def query_client_counts(self, since, runs_filter: Optional[dict] = None) -> list:
        """Runs per client program (claude_code, codex, ...) since `since`: [{"name", "runs"}], most first; runs with no
        client label are left out. `runs_filter` (shared mode): only that workspace's run families. Figures only."""
        p: dict = {"since": since}
        fam = ""
        if runs_filter is not None:
            from context_compiler.catalog_store import RUN_SET_SQL
            p.update(_run_set(runs_filter))
            fam = (f" AND run_id IN (SELECT k.run_id FROM cc_runs k WHERE COALESCE(k.parent_run_id, k.run_id) "
                   f"IN ({RUN_SET_SQL}))")
        with self._pool.connection() as conn:
            try:
                rows = self._runs_query(conn, "SELECT client, COUNT(*) FROM cc_runs WHERE ended_at >= %(since)s AND client <> ''"
                                        + fam + " GROUP BY 1 ORDER BY 2 DESC LIMIT 12", p).fetchall()
            finally:
                conn.rollback()
        return [{"name": str(c), "runs": int(n)} for c, n in rows]

    def query_path_split(self, since, runs_filter: Optional[dict] = None) -> dict:
        """Requests, cost (cc_llm_usage rows priced by spend, as every figure) and compression savings (cc_runs, as the
        Overview's compression tile) per run path in the window. `unrecorded`: a run written before `cc_runs.path`
        existed, or a usage row with no run. `runs_filter` (shared mode): only that workspace's run families."""
        import psycopg
        from context_compiler import spend as sp
        p: dict = {"since": since}
        if runs_filter is None:
            pre, post, fam = sp.WINDOW_PRE, sp.WINDOW_POST, ""
        else:
            from context_compiler.catalog_store import RUN_SET_SQL
            family = f"(SELECT k.run_id FROM cc_runs k WHERE COALESCE(k.parent_run_id, k.run_id) IN ({RUN_SET_SQL}))"
            p.update(_run_set(runs_filter))
            pre = (f"u.run_id IN (SELECT w.run_id FROM cc_llm_usage w WHERE w.created_at >= %(since)s "
                   f"AND w.run_id IS NOT NULL) AND u.run_id IN {family}")
            post, fam = sp.WINDOW_POST, f" AND run_id IN {family}"
        try:
            with self._pool.connection() as conn:
                try:
                    cells = sp.spend(conn, pre, "COALESCE(pr.path, 'unrecorded')", p, post=post,
                                     join="LEFT JOIN cc_runs pr ON pr.run_id = m.run_id")
                    saved = conn.execute(
                        "SELECT COALESCE(path, 'unrecorded'), COUNT(*), COALESCE(SUM(compression_usd_saved), 0), "
                        "COALESCE(SUM(compression_tokens_saved), 0) FROM cc_runs WHERE ended_at >= %(since)s" + fam
                        + " GROUP BY 1", p).fetchall()
                finally:
                    conn.rollback()
        except psycopg.errors.UndefinedColumn:
            return {"available": False, "since": since.isoformat(), "paths": []}
        by = {k: {"path": k, "requests": int(v["requests"]), "cost_usd": round(v["cost_usd"], 6), "runs": 0,
                  "savings_usd": 0.0, "tokens_saved": 0, "approximate": bool(v["approximate"])} for k, v in cells.items()}
        for k, runs, usd, tok in saved:
            e = by.setdefault(k, {"path": k, "requests": 0, "cost_usd": 0.0, "runs": 0, "savings_usd": 0.0,
                                  "tokens_saved": 0, "approximate": False})
            e.update(runs=int(runs), savings_usd=round(float(usd or 0.0), 6), tokens_saved=int(tok or 0))
        order = {k: i for i, k in enumerate(("proxy", "embedded", "gateway", "hybrid", "unrecorded"))}
        rows = sorted(by.values(), key=lambda e: order.get(e["path"], 99))
        tot = {k: sum(r[k] for r in rows) for k in ("requests", "cost_usd", "savings_usd", "runs")}
        return {"available": True, "since": since.isoformat(), "paths": rows,
                "totals": {**tot, "cost_usd": round(tot["cost_usd"], 6), "savings_usd": round(tot["savings_usd"], 6)}}

    @staticmethod
    def _series_scope(runs_filter: Optional[dict]):
        """(" AND run_id IN (family)", params) for a workspace's run set; None in local mode (SQL unchanged)."""
        if runs_filter is None:
            return None
        if runs_filter.get("run_ids"):
            # a run/session scope (resolve_scope already kept only runs inside the caller's run set): the runs' whole
            # life, so "since" is overridden (series.py merges the scope params last)
            return (" AND run_id = ANY(%(scope_ids)s::uuid[])",
                    {"scope_ids": list(runs_filter["run_ids"]), "since": _EPOCH_SINCE})
        from context_compiler.catalog_store import RUN_SET_SQL
        return (" AND run_id IN " + _run_family_sql(RUN_SET_SQL), _run_set(runs_filter))

    def _scope_vis(self, runs_filter: Optional[dict]):
        """(SQL, params) keeping only runs inside the caller's run set (shared mode); ("", {}) in local mode."""
        if runs_filter is None or ("workspace" not in runs_filter and "namespaces" not in runs_filter):
            return "", {}
        from context_compiler.catalog_store import RUN_SET_SQL
        return " AND COALESCE(r.parent_run_id, r.run_id) IN (" + RUN_SET_SQL + ")", _run_set(runs_filter)

    def resolve_scope(self, scope: dict, runs_filter: Optional[dict] = None) -> list:
        """THE place a scope request ({"runs": [ids], "session": id}) becomes runs: the cc_runs rows (run_id,
        parent_run_id, tool_use_id, session_id, client, title, started_at, ended_at, compression saved / added / usd /
        approx, billed input) of the picked runs and their subagent runs, or of every run of the session, limited to the
        caller's run set. Empty when nothing is visible: callers answer 404, as for an unknown run."""
        vis, vp = self._scope_vis(runs_filter)
        if scope.get("session"):
            pick, params = SCOPE_PICK_SESSION, {"scope_session": scope["session"]}
        elif scope.get("runs"):
            pick, params = SCOPE_PICK_RUNS, {"scope_runs": list(scope["runs"])}
        else:
            return []
        with self._pool.connection() as conn:
            return self._runs_query(conn, SCOPE_ROWS_SQL.format(pick=pick, vis=vis), {**params, **vp}).fetchall()

    def query_scope_sessions(self, q: str = "", limit: int = 50, runs_filter: Optional[dict] = None) -> dict:
        """GET /api/scope/sessions: the recent sessions (newest activity first) with their runs, start, client, first
        run title and tokens saved, and how many root runs have no session recorded (they cannot be placed)."""
        vis, vp = self._scope_vis(runs_filter)
        params = {"limit": limit, **vp}
        qsql = ""
        if q.strip():
            esc = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            qsql = " AND (" + SESSION_OF + " ILIKE %(q)s OR r.title ILIKE %(q)s OR r.client ILIKE %(q)s)"
            params["q"] = "%" + esc + "%"
        with self._pool.connection() as conn:
            rows = self._runs_query(conn, SESSIONS_SQL.format(q=qsql, vis=vis), params).fetchall()
            un = self._runs_query(conn, SESSIONS_UNRECORDED_SQL.format(vis=vis), vp).fetchone()
        return {"sessions": [{"session_id": r[0], "runs": int(r[1]), "run_family": int(r[2]),
                              "started_at": r[3].isoformat() if r[3] else None,
                              "last_active": r[4].isoformat() if r[4] else None, "client": r[5] or "",
                              "title": r[6] or "", "tokens_saved": int(r[7] or 0)} for r in rows],
                "runs_without_session": int(un[0] or 0) if un else 0, "runs_total": int(un[1] or 0) if un else 0}

    def query_scope_runs_behind(self, scope: dict, metric: str, runs_filter: Optional[dict] = None) -> Optional[dict]:
        """GET /api/scope/runs-behind: the root runs of a scope (a subagent run is counted with its parent when the parent
        is in the scope) with the facts of `metric` recorded for each (series.RUNS_BEHIND), most facts first, 50 at most.
        `totals` sums the same rows, so a page figure can be checked against its list. None when no run is visible."""
        rows = self.resolve_scope(scope, runs_filter)
        if not rows:
            return None
        sql, names = RUNS_BEHIND[metric]
        ids = [str(r[0]) for r in rows]
        have = set(ids)
        with self._pool.connection() as conn:
            facts = {str(f[0]): f[1:] for f in conn.execute(sql, {"ids": ids}).fetchall()}
        groups: dict = {}
        for r in rows:
            root = str(r[1]) if r[1] is not None and str(r[1]) in have else str(r[0])
            g = groups.setdefault(root, {"run_id": root, "title": "", "client": "", "session_id": "", "started_at": None,
                                         "subagents": 0, "n": 0, "sums": [0.0] * (len(names) - 1), "weighted": 0.0})
            if str(r[0]) == root:
                g.update(title=r[5] or "", client=r[4] or "", session_id=r[3] or "",
                         started_at=r[6].isoformat() if r[6] else None)
            else:
                g["subagents"] += 1
            f = facts.get(str(r[0]))
            if f:
                n = int(f[0] or 0)
                g["n"] += n
                for i, v in enumerate(f[1:]):
                    g["sums"][i] += float(v or 0) * (n if names[i + 1].startswith("avg_") else 1)
        listed = []
        for g in groups.values():
            vals = {names[0]: g["n"]}
            for i, nm in enumerate(names[1:]):
                v = g["sums"][i]
                vals[nm] = (round(v / g["n"], 4) if g["n"] else None) if nm.startswith("avg_") else int(v)
            listed.append({"run_id": g["run_id"], "title": g["title"], "client": g["client"], "session_id": g["session_id"],
                           "started_at": g["started_at"], "subagents": g["subagents"], **vals})
        listed.sort(key=lambda g: (-g[names[0]], g["started_at"] or ""))
        total_n = sum(g[names[0]] for g in listed)
        return {"metric": metric, "kind": "session" if scope.get("session") else "runs", "session_id": scope.get("session") or "",
                "lifetime": True, "run_count": len(groups), "family_count": len(rows),
                "sessions": sorted({str(r[3]) for r in rows if r[3]})[:20],
                "without_session": sum(1 for g in groups.values() if not g["session_id"]),
                "count_key": names[0], "total": total_n, "runs": listed[:50], "runs_total": len(groups)}

    def query_scope_runs(self, scope: dict, runs_filter: Optional[dict] = None) -> Optional[dict]:
        """GET /api/scope/runs: the root runs of a scope (the picked runs, or the runs of the session) with title, client,
        session, turns, subagents and lifetime cost, newest first, at most 50 (`runs_total` is the count). None when
        no run of the scope is visible. Picked by id through resolve_scope."""
        rows = self.resolve_scope(scope, runs_filter)
        if not rows:
            return None
        have = {str(r[0]) for r in rows}
        roots = [str(r[0]) for r in rows if r[1] is None or str(r[1]) not in have]
        subs: dict = {}
        for r in rows:
            if r[1] is not None and str(r[1]) in have and r[2]:
                subs[str(r[1])] = subs.get(str(r[1]), 0) + 1
        with self._pool.connection() as conn:
            got = self._runs_query(conn, SCOPE_ROOTS_SQL, {"roots": roots}).fetchall()[:50]
            fam = self._family_spend(conn, [str(r[0]) for r in got], None)
        out = []
        for r in got:
            d = _run_dict(r)
            life = (fam.get(d["run_id"]) or {}).get("lifetime") or _spend_mod().empty()
            out.append({"run_id": d["run_id"], "title": d["title"], "client": d["client"], "session_id": d["session_id"],
                        "started_at": d["started_at"], "turns": int(d["turns"] or 0), "subagents": subs.get(d["run_id"], 0),
                        "total_cost_usd": round(life["cost_usd"], 6)})
        return {"runs": out, "runs_total": len(roots), "family_count": len(rows),
                "kind": "session" if scope.get("session") else "runs"}

    @staticmethod
    def _scope_groups(rows: list) -> dict:
        """{root run id: {run_id, title, client, session_id, started_at, ended_at, subagents, tokens_saved, tokens_added,
        usd_saved}} of resolve_scope rows: a subagent run is counted under its parent run when the parent is in the scope."""
        have = {str(r[0]) for r in rows}
        groups: dict = {}
        for r in rows:
            root = str(r[1]) if r[1] is not None and str(r[1]) in have else str(r[0])
            g = groups.setdefault(root, {"run_id": root, "title": "", "client": "", "session_id": "", "started_at": None,
                                         "ended_at": None, "subagents": 0, "tokens_saved": 0, "tokens_added": 0,
                                         "usd_saved": 0.0})
            if str(r[0]) == root:
                g.update(title=r[5] or "", client=r[4] or "", session_id=r[3] or "",
                         started_at=r[6].isoformat() if r[6] else None)
            else:
                g["subagents"] += 1
            if r[7] and (g["ended_at"] is None or r[7].isoformat() > g["ended_at"]):
                g["ended_at"] = r[7].isoformat()
            g["tokens_saved"] += int(r[8] or 0)
            g["tokens_added"] += int(r[9] or 0)
            g["usd_saved"] = round(g["usd_saved"] + float(r[10] or 0.0), 6)
        return groups

    def query_pipeline_graph(self, run_ids: list, since) -> dict:
        """The pipeline graph (trace.build_graph: the model, colours and counts of the Overview's "Pipeline across runs")
        of the steps of `run_ids` since `since`. Per-run predicates only (SCOPE_RUNS_WHERE), no per-span ancestry."""
        from context_compiler.trace import build_graph
        p = {"since": since, "scope_ids": list(run_ids)}
        where, swhere = SCOPE_RUNS_WHERE.format(a=""), SCOPE_RUNS_WHERE.format(a="t.")
        with self._pool.connection() as conn:
            comps = conn.execute(STAGE_STATS_SQL.format(where=where), p).fetchall()
            acts = conn.execute(STAGE_ACTIONS_SQL.format(where=where), p).fetchall()
            decs = conn.execute(STAGE_DECISIONS_SQL.format(where=where), p).fetchall()
            subs = conn.execute(SUBSTAGE_SQL.format(where=swhere), p).fetchall()
            total = conn.execute("SELECT COUNT(DISTINCT request_id) FROM cc_trace_steps WHERE created_at >= %(since)s "
                                 + where, p).fetchone()[0]
        return build_graph([_stage_row(r) for r in comps],
                           [{"component": r[0], "action": r[1], "requests": r[2]} for r in acts], int(total or 0),
                           since.isoformat(), [], [_decision_row(r) for r in decs], [tuple(r) for r in subs])

    def query_compression_scope(self, scope: dict, runs_filter: Optional[dict] = None, rows: Optional[list] = None) -> Optional[dict]:
        """GET /api/compression-scope: compression of a run, a few runs or a session, from the recorded per-run rows
        (the same cc_runs compression columns and cc_trace_steps the overall view sums), over the runs' whole life.
        None when no run of the scope is visible. `rows`: the resolve_scope rows when the caller already has them."""
        if rows is None:
            rows = self.resolve_scope(scope, runs_filter)
        if not rows:
            return None
        from context_compiler.dashboard import series as ser
        ids = [str(r[0]) for r in rows]
        saved = sum(int(r[8] or 0) for r in rows)
        added = sum(int(r[9] or 0) for r in rows)
        usd = sum(float(r[10] or 0.0) for r in rows)
        approx = sum(int(r[11] or 0) for r in rows)
        billed = sum(int(r[12] or 0) for r in rows)
        groups = self._scope_groups(rows)
        listed = sorted(groups.values(), key=lambda g: (-g["tokens_saved"], g["started_at"] or ""))
        where = "AND run_id = ANY(%(scope_ids)s::uuid[])"
        graph = self.query_pipeline_graph(ids, _EPOCH_SINCE)
        sessions = sorted({str(r[3]) for r in rows if r[3]})
        return {"kind": "session" if scope.get("session") else "runs", "session_id": scope.get("session") or "",
                "lifetime": True, "run_count": len(groups), "family_count": len(rows),
                "sessions": sessions[:20], "without_session": sum(1 for g in groups.values() if not g["session_id"]),
                "compression": overview_compression(saved, added, usd, billed, approx),
                "graph": {"nodes": graph.get("nodes") or []},
                "by_agent": ser.compression_by_agent(self._pool, "30d", (" " + where, {"scope_ids": ids}),
                                                     since=_EPOCH_SINCE)["by_agent"],
                "runs": listed[:50], "runs_total": len(groups)}

    def query_scope_summary(self, scope: dict, runs_filter: Optional[dict] = None) -> Optional[dict]:
        """GET /api/scope/summary: the Overview / FinSecOps figures of a run, a few runs or a session (lifetime), every
        one summed from rows that carry a run id (dashboard/scope_pages.py): spend and cache from the usage rows through
        the existing spend code, safety from the per-run counters, guard events, tool decisions and packet findings
        by run id, and compression from query_compression_scope. None when no run of the scope is visible."""
        rows = self.resolve_scope(scope, runs_filter)
        if not rows:
            return None
        from context_compiler.dashboard import scope_pages as spg
        out = self.query_compression_scope(scope, runs_filter, rows=rows)
        ids = [str(r[0]) for r in rows]
        fs = self._first_firing_at()
        with self._pool.connection() as conn:
            x = spg.scope_summary(conn, ids, fs)
        t = x["spend_total"]
        all_input = t["input_tokens"] + t["cache_read_tokens"] + t["cache_write_tokens"]
        runs = []
        for root, g in self._scope_groups(rows).items():
            sp_ = x["spend_by_root"].get(root) or {}
            rr = x["runs"].get(root) or {}
            tel = x["telemetry"]["per_run"].get(root) or {}
            runs.append({**g, "cost_usd": round(sp_.get("cost_usd", 0.0), 6), "cost_approximate": bool(sp_.get("approximate")),
                         "requests": int(sp_.get("requests", 0)), "cache_misses": int(sp_.get("cache_misses", 0)),
                         "warned": rr.get("warned", 0), "blocked": rr.get("blocked", 0), "errors": rr.get("errors", 0),
                         "guard_events": x["guard"]["per_run"].get(root, 0),
                         "decisions": x["decisions"]["per_run"].get(root, 0),
                         "pii": tel.get("pii", 0), "secrets": tel.get("secrets", 0), "packets": tel.get("packets", 0)})
        runs.sort(key=lambda g: (-g["cost_usd"], g["started_at"] or ""))
        out.update({
            "spend": {"cost": t["cost_usd"], "cost_without_cache": t["cost_without_cache"], "cache_savings": t["cache_savings"],
                      "requests": int(t["requests"]), "billed_requests": int(t["billed_requests"]),
                      "unpriced_requests": int(t["unpriced_requests"]), "approximate": bool(t["approximate"]),
                      "input_tokens": int(t["input_tokens"]), "cache_read_tokens": int(t["cache_read_tokens"]),
                      "cache_write_tokens": int(t["cache_write_tokens"]), "output_tokens": int(t["output_tokens"]),
                      "scope": "lifetime"},
            "cache": {"hit_rate": t["cache_read_tokens"] / all_input if all_input else 0.0, "misses": int(t["cache_misses"]),
                      "miss_cost_usd": round(t["miss_cost_usd"], 6), "scope": "lifetime"},
            "safety": {k: sum(v[k] for v in x["runs"].values()) for k in ("warned", "blocked", "errors")},
            "guard": {"total": x["guard"]["total"], "by_kind": x["guard"]["by_kind"]},
            "decisions": {"total": x["decisions"]["total"], "by_outcome": x["decisions"]["by_outcome"]},
            "telemetry": {k: v for k, v in x["telemetry"].items() if k != "per_run"},
            "runs": runs[:spg.LISTED], "runs_total": len(runs),
        })
        return out

    def query_budget_scope(self, scope: dict, runs_filter: Optional[dict] = None) -> Optional[dict]:
        """GET /api/budget-scope: the Budget page's token slots (agent / source type) of a scope's packets over the
        runs' whole life, per run, with the runs' spans. Monthly money budgets and limits belong to a workspace or
        namespace, not to a run: they are not read here. None when no run of the scope is visible."""
        rows = self.resolve_scope(scope, runs_filter)
        if not rows:
            return None
        from context_compiler.dashboard import scope_pages as spg
        ids = [str(r[0]) for r in rows]
        with self._pool.connection() as conn:
            x = spg.budget_slots(conn, ids)
        slots, by_source, raw, comp = {}, {}, 0, 0
        for agent, source, r_, c_, n in x["slots"]:
            slots[f"{agent}/{source}"] = {"agent_id": agent, "source_type": source, "raw_tokens": int(r_),
                                          "compressed_tokens": int(c_), "savings": int(r_) - int(c_), "count": int(n)}
            by_source[source] = by_source.get(source, 0) + int(c_)
            raw += int(r_)
            comp += int(c_)
        groups = self._scope_groups(rows)
        runs = [{"run_id": root, "title": g["title"], "client": g["client"], "started_at": g["started_at"],
                 "subagents": g["subagents"], **(x["per_run"].get(root) or {"packets": 0, "raw": 0, "compressed": 0})}
                for root, g in groups.items()]
        runs.sort(key=lambda r: (-r["compressed"], r["started_at"] or ""))
        return {"kind": "session" if scope.get("session") else "runs", "session_id": scope.get("session") or "",
                "lifetime": True, "run_count": len(groups), "family_count": len(rows), "total_raw": raw,
                "total_compressed": comp, "total_savings": raw - comp, "slots": slots,
                "by_source": [{"source_type": k, "tokens": v, "pct": round(v / comp * 100, 1) if comp else 0.0}
                              for k, v in sorted(by_source.items(), key=lambda kv: (-kv[1], kv[0]))],
                "spans": x["spans"], "runs": runs[:spg.LISTED], "runs_total": len(runs)}

    def query_compliance_scope(self, scope: dict, runs_filter: Optional[dict] = None) -> Optional[dict]:
        """GET /api/compliance-scope: stored-content protection, packet findings and restore counts of a scope. Stored
        rows reach a run through the telemetry row of the same packet; restores are the audit rows about those packets
        (read on the system connection: the tenant role may only insert audit rows, and only packet ids already inside
        the caller's scope are asked for). None when no run of the scope is visible."""
        rows = self.resolve_scope(scope, runs_filter)
        if not rows:
            return None
        from context_compiler.dashboard import scope_pages as spg
        ids = [str(r[0]) for r in rows]
        with self._pool.connection() as conn:
            sc = spg.stored_content(conn, ids)
            tel = spg.telemetry(conn, ids)
        with self._system_connection() as sconn:
            audit = spg.restore_counts(sconn, [p for p, _ in sc["packets"]])
        root_of = dict(sc["packets"])
        blank = {"stored": 0, "restorable": 0, "restores": 0, "refused": 0}
        per: dict = {}
        by_prot = {"redacted": 0, "tokenized": 0, "legacy": 0}
        restorable = restores = refused = 0
        for root, prot, rest, n in sc["counts"]:
            e = per.setdefault(root, dict(blank))
            e["stored"] += int(n)
            by_prot[prot if prot in by_prot else "legacy"] += int(n)
            if prot == "tokenized" and rest:
                e["restorable"] += int(n)
                restorable += int(n)
        for (pid, action), n in audit.items():
            e = per.setdefault(root_of.get(pid, ""), dict(blank))
            if action == "restore_content":
                e["restores"] += n
                restores += n
            else:
                e["refused"] += n
                refused += n
        key = _vault_key_present()
        runs = []
        for root, g in self._scope_groups(rows).items():
            t = tel["per_run"].get(root) or {}
            runs.append({"run_id": root, "title": g["title"], "client": g["client"], "started_at": g["started_at"],
                         "subagents": g["subagents"], **(per.get(root) or blank), "pii": t.get("pii", 0),
                         "secrets": t.get("secrets", 0), "blocked": t.get("blocked", 0), "packets": t.get("packets", 0)})
        runs.sort(key=lambda r: (-r["stored"], -r["pii"], r["started_at"] or ""))
        return {"kind": "session" if scope.get("session") else "runs", "session_id": scope.get("session") or "",
                "lifetime": True, "run_count": len(runs), "family_count": len(rows), "vault_key": key,
                "stored": sum(by_prot.values()), "by_protection": by_prot, "restorable": restorable,
                "restores": restores, "restores_refused": refused, "packets_with_run": tel["packets"],
                "pii_detections": tel["pii_detections"], "secret_detections": tel["secret_detections"],
                "blocked_packets": tel["blocked_packets"],
                "proofs": [{**_proof_of(r, key), "run_id": r[8]} for r in sc["rows"]],
                "runs": runs[:spg.LISTED], "runs_total": len(runs)}

    def query_series(self, metric: str, range_id: str, runs_filter: Optional[dict] = None) -> dict:
        """Points of one metric over 24h / 7d / 30d (dashboard/series.py), only the caller's run set when filtered."""
        from context_compiler import spend as sp
        from context_compiler.catalog_store import RUN_SET_SQL
        from context_compiler.dashboard import series as ser
        scope = self._series_scope(runs_filter)

        def cells(since, unit):
            key = (f"to_char(date_trunc('{unit}', m.created_at) AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:00:00+00:00')")
            if scope is None:
                pre, p = sp.WINDOW_PRE, {"since": since}
            else:
                pre = ("u.run_id = ANY(%(scope_ids)s::uuid[])" if "scope_ids" in scope[1] else
                       f"u.run_id IN (SELECT w.run_id FROM cc_llm_usage w WHERE w.created_at >= %(since)s "
                       f"AND w.run_id IS NOT NULL) AND u.run_id IN {_run_family_sql(RUN_SET_SQL)}")
                p = {**scope[1], "since": since}  # the spend window stays the range
            with self._pool.connection() as conn:
                return sp.spend(conn, pre, key, p, post=sp.WINDOW_POST)
        from context_compiler.dashboard import rollup
        return ser.series(self._pool, metric, range_id, scope, spend_cells=cells, src=rollup.src_for(self, runs_filter))

    def query_evaluation(self, range_id: str, runs_filter: Optional[dict] = None) -> dict:
        """Runtime evaluation summary; drift alerts only org-wide (they are per agent, not per run set)."""
        from context_compiler.dashboard import series as ser
        out = ser.evaluation(self._pool, range_id, self._series_scope(runs_filter))
        out["drift_alerts"] = None
        if runs_filter is None:
            try:
                from datetime import datetime, timedelta, timezone
                hours = FA_RANGES.get(range_id, FA_RANGES["7d"])[0]
                out["drift_alerts"] = self.query_quality_alerts(20, since=datetime.now(timezone.utc) - timedelta(hours=hours))
                out["drift_range"] = range_id if range_id in FA_RANGES else "7d"
            except Exception as e:
                logger.warning("quality alerts not read for the evaluation page: %s", type(e).__name__)
        return out

    def query_proxy_ops(self, range_id: str, runs_filter: Optional[dict] = None, clients: Optional[list] = None) -> dict:
        """GET /api/proxy-ops, the per-call sections (dashboard/proxy_ops.py). Calls: the recorded usage rows of the
        window, relays left out, inside the caller's workspace run set (rows with no run are left out in shared mode)
        and, with `clients`, only those clients' (the unknown client '' also takes no-run and orphan rows, so the
        clients partition every row). Provider status and blocks: the `forward` trace steps, scoped the same way by
        their run id."""
        import psycopg
        from context_compiler import spend as sp
        from context_compiler.dashboard import proxy_ops as po
        from context_compiler.dashboard import series as ser
        hours, _ = ser.range_spec(range_id)
        since = ser._since(hours)
        cond, params = sp.WINDOW_POST, {"since": since}
        rs, rp = self._spend_run_set(runs_filter, "m.run_id")
        if rp:
            cond, params = f"{cond} AND {rs}", {**params, **rp}
        trace_scope = self._series_scope(runs_filter)
        run, trp = trace_scope or ("", {})
        trp = {**{"since": since}, **trp}
        if clients is not None:
            cs, cp = client_sql(clients, "m.run_id")
            cond, params = f"{cond} AND {cs}", {**params, **cp}
            ts, tp = client_sql(clients, "run_id")
            run, trp = run + " AND " + ts, {**trp, **tp}
        notes = []
        with self._pool.connection() as conn:
            try:
                calls = conn.execute(po.CALLS_SQL.format(cond=cond), params).fetchall()
                latency = conn.execute(po.LATENCY_SQL.format(cond=cond), params).fetchone()
            except psycopg.errors.UndefinedColumn:  # a database from before the completion columns
                conn.rollback()
                notes.append("the completion columns do not exist yet: stream outcomes and usage confidence are unknown")
                calls = conn.execute(po.CALLS_SQL.replace("m.completion", "NULL::text").replace(
                    "m.termination", "NULL::text").replace("m.usage_basis", "NULL::text").format(cond=cond), params).fetchall()
                latency = conn.execute(po.LATENCY_SQL.format(cond=cond), params).fetchone()
            status = conn.execute(po.STATUS_SQL.format(status=ser._STATUS, run=run), trp).fetchall()
            timing = conn.execute(po.TIMING_SQL.format(run=run), trp).fetchone()
            blocked = conn.execute(po.BLOCKED_SQL.format(run=run), trp).fetchone()[0]
            conn.rollback()
        return po.shape(range_id, calls, status, timing, latency, blocked, None, None, clients, notes)

    def query_proxy_replicas(self) -> Optional[dict]:
        """The replica registry as proxy-ops counts; None when the platform tables are not there (local mode)."""
        from context_compiler import workspace_store
        from context_compiler.dashboard import proxy_ops as po
        try:
            with self._system_connection() as conn:
                out = workspace_store.dataplane_replicas(conn)
                conn.rollback()
            return po.replica_summary(out)
        except Exception:
            return None

    def query_reliability(self, range_id: str, runs_filter: Optional[dict] = None) -> dict:
        from context_compiler.dashboard import series as ser
        from context_compiler.dashboard import rollup
        return ser.reliability(self._pool, range_id, self._series_scope(runs_filter), src=rollup.src_for(self, runs_filter))

    def query_compression_reach(self, range_id: str, runs_filter: Optional[dict] = None) -> dict:
        from context_compiler.dashboard import series as ser
        return ser.compression_reach(self._pool, range_id, self._series_scope(runs_filter))

    def query_compression_shadow(self, range_id: str, runs_filter: Optional[dict] = None) -> dict:
        """GET /api/compression/shadow (cc_compression_shadow, content-free). `runs_filter` None: every row (local
        mode); a workspace: its rows; a filter with no workspace: none (never everything)."""
        from context_compiler.dashboard import series as ser, shadow_view
        hours, _unit = ser.range_spec(range_id)
        ws, p = "", {"since": ser._since(hours)}
        if runs_filter is not None:
            if not runs_filter.get("workspace"):
                return shadow_view.build([], range_id, ever_recorded=True)
            ws, p["ws"] = " AND workspace_id = %(ws)s", runs_filter["workspace"]
        with self._pool.connection() as conn:
            if not conn.execute("SELECT to_regclass('cc_compression_shadow') IS NOT NULL").fetchone()[0]:
                return shadow_view.build([], range_id, ever_recorded=False)
            rows = conn.execute(shadow_view.SQL.format(ws=ws), p).fetchall()
            ever = bool(conn.execute("SELECT EXISTS (SELECT 1 FROM cc_compression_shadow WHERE TRUE" + ws + ")", p).fetchone()[0])
        return shadow_view.build(rows, range_id, ever_recorded=ever)

    def query_compression_breakdown(self, range_id: str, runs_filter: Optional[dict] = None) -> dict:
        from context_compiler.dashboard import series as ser
        from context_compiler.dashboard import rollup
        return ser.compression_by_agent(self._pool, range_id, self._series_scope(runs_filter),
                                        src=rollup.src_for(self, runs_filter))

    def _overview_eval_obs(self, since, run_sql: str, run_params: dict, calls: int, drift: bool,
                           obs_requests: Optional[tuple] = None) -> dict:
        """The Evaluation and Observability tiles. `run_sql` is " AND run_id IN (...)" for a workspace's run set
        (its `run_params` merged in), "" org-wide. Drift is per agent, so it is read only org-wide (`drift`).
        A failed read leaves the tile out (the other tiles still load)."""
        p = {"since": since, **run_params}
        try:
            with self._pool.connection() as conn:
                scored, avg = conn.execute(OVERVIEW_EVAL_SQL.format(run=run_sql), p).fetchone()
                reqs, errs = obs_requests if obs_requests is not None else conn.execute(
                    OVERVIEW_OBS_REQUESTS_SQL.format(run=run_sql), p).fetchone()
                lat = conn.execute(OVERVIEW_OBS_LATENCY_SQL.format(run=run_sql), p).fetchone()
            drift_n = None
            if drift:
                try:
                    drift_n = len(self.check_quality_drift())
                except Exception as e:
                    logger.warning("quality drift not read for the overview: %s", type(e).__name__)
            ev = overview_evaluation(scored, avg, calls, drift_n)
            ob = overview_observability(reqs, errs, *lat)
            overview_tile_states(ev, ob)
            return {"evaluation": ev, "observability": ob}
        except Exception as e:
            logger.warning("overview evaluation/observability not read: %s", type(e).__name__)
            return {}

    def _workspace_overview(self, since, runs_filter: dict) -> dict:
        """The Overview of one workspace's run set (`{"workspace", "namespaces", "org_wide"}`, catalog_store
        RUN_SET_SQL): spend, cache, run counts, safety, compression and top runs count only the usage rows and runs
        of that set's families. Parts with no run key (the component graph, unattributed data) are named in
        `org_only` and included only when `org_wide` (an org-wide view; they are then the organization's)."""
        import math
        from datetime import datetime, timezone
        from context_compiler import spend as sp
        from context_compiler.catalog_store import RUN_SET_SQL
        hours = max(1, min(24 * 30, math.ceil((datetime.now(timezone.utc) - since).total_seconds() / 3600)))
        family = f"(SELECT k.run_id FROM cc_runs k WHERE COALESCE(k.parent_run_id, k.run_id) IN ({RUN_SET_SQL}))"
        p = {"since": since, **_run_set(runs_filter)}
        pre = (f"u.run_id IN (SELECT w.run_id FROM cc_llm_usage w WHERE w.created_at >= %(since)s "
               f"AND w.run_id IS NOT NULL) AND u.run_id IN {family}")
        with self._pool.connection() as conn:
            cells = sp.spend(conn, pre, "'runs'", p, post=sp.WINDOW_POST)
            agg = self._runs_query(conn, OVERVIEW_RUNS_SQL + " AND run_id IN " + family, p).fetchone()
            facts = overview_facts_direct(conn, since, family, _run_set(runs_filter))
            children = (self._overview_children(conn, family, pre, p, runs_filter["workspaces"])
                        if runs_filter.get("workspaces") is not None else None)
        in_runs = cells.get("runs") or sp.empty()
        eval_obs = self._overview_eval_obs(since, " AND run_id IN " + family, _run_set(runs_filter),
                                           int(in_runs["requests"]), drift=False)
        all_input = in_runs["input_tokens"] + in_runs["cache_read_tokens"] + in_runs["cache_write_tokens"]
        out = {
            "since": since.isoformat(), "hours": hours, "workspace": runs_filter.get("workspace") or None,
            # a level's set (department or org) names itself; a one-workspace answer is byte for byte as before
            **({"level": runs_filter.get("level") or None, "workspaces": runs_filter["workspaces"]}
               if runs_filter.get("workspaces") is not None else {}),
            "spend": {"cost": in_runs["cost_usd"], "cost_without_cache": in_runs["cost_without_cache"],
                      "cache_savings": in_runs["cache_savings"], "requests": int(in_runs["requests"]),
                      "billed_requests": int(in_runs["billed_requests"]),
                      "unpriced_requests": int(in_runs["unpriced_requests"]), "scope": "window",
                      "approximate": bool(in_runs["approximate"]), "in_runs_usd": round(in_runs["cost_usd"], 6),
                      "in_runs_requests": int(in_runs["requests"])},
            "cache": {"hit_rate": in_runs["cache_read_tokens"] / all_input if all_input else 0.0,
                      "misses": int(in_runs["cache_misses"]), "miss_cost_usd": round(in_runs["miss_cost_usd"], 6),
                      "scope": "window"},
            **_overview_run_tiles(agg, in_runs, facts),
            "top_runs": self.query_runs(since, 10, "cost", "", namespaces=list(runs_filter.get("namespaces") or ()),
                                        workspace=str(runs_filter.get("workspace") or ""),
                                        **({"workspaces": runs_filter["workspaces"]} if runs_filter.get("workspaces") is not None else {})),
            "org_only": list(OVERVIEW_ORG_ONLY),
            **eval_obs,
        }
        if children is not None:  # a level's roll-up: each child's own share, which adds up to the totals above (D5)
            out["children"] = children
        if runs_filter.get("org_wide") is True:
            org = self.query_overview(since)
            out.update({k: org[k] for k in OVERVIEW_ORG_ONLY})
            out.update({k: org[k] for k in ("as_of", "rollup") if k in org})  # the graph part came from the rollup
        return out

    def _overview_children(self, conn, family: str, pre: str, p: dict, workspaces: list) -> list:
        """The roll-up of a department or org Overview, one row per workspace of the set: root runs and priced spend in
        the window, counted by the same two statements as the totals (the same run set, grouped by the root's
        workspace), so the children add up to them. `[{"workspace", "name", "runs", "requests", "cost"}]`, costliest
        first; a workspace with no run in the window is listed with zeros."""
        from context_compiler import spend as sp
        root_ws = "(SELECT w.workspace_id FROM cc_run_workspaces w WHERE w.run_id = COALESCE(cc_runs.parent_run_id, cc_runs.run_id))"
        runs = dict(conn.execute(
            f"SELECT COALESCE({root_ws}, 'ws_default'), COUNT(*) FILTER (WHERE parent_run_id IS NULL) FROM cc_runs WHERE "
            + _metric_defs.family_in_window_sql("runs") + " AND run_id IN " + family + " GROUP BY 1", p).fetchall())
        key = ("COALESCE((SELECT w.workspace_id FROM cc_run_workspaces w WHERE w.run_id = "
               "(SELECT COALESCE(k.parent_run_id, k.run_id) FROM cc_runs k WHERE k.run_id = m.run_id)), 'ws_default')")
        spend = sp.spend(conn, pre, key, p, post=sp.WINDOW_POST)
        names = dict(conn.execute("SELECT workspace_id, name FROM cc_workspaces WHERE workspace_id = ANY(%s)",
                                  (list(workspaces),)).fetchall())
        rows = [{"workspace": w, "name": names.get(w) or w, "runs": int(runs.get(w) or 0),
                 "requests": int((spend.get(w) or {}).get("requests") or 0),
                 "cost": round(float((spend.get(w) or {}).get("cost_usd") or 0.0), 6)} for w in workspaces]
        return sorted(rows, key=lambda r: (-r["cost"], r["name"]))

    def _ensure_llm_usage_columns(self) -> None:
        """Add columns newer queries read, in case the proxy (which applies
        schema.sql) has not run since they were introduced. Best effort, per column."""
        for column, ddl in (("cache_write_1h_tokens", "INTEGER NOT NULL DEFAULT 0"),
                            ("latency_ms", "INTEGER"),  # latency_ms: request latency, NULL on older rows
                            ("estimated", "BOOLEAN NOT NULL DEFAULT FALSE"),  # C3 R4: the proxy's estimate
                            # proxy hardening D5/D10: fixed status words, NULL on older rows
                            ("completion", "VARCHAR(16)"), ("termination", "VARCHAR(32)"),
                            ("usage_basis", "VARCHAR(16)"),
                            ("idem_key", "VARCHAR(80)"),  # proxy hardening D8: outbox key (index: schema.sql)
                            ("thinking_ms", "INTEGER"), ("answer_ms", "INTEGER"),  # time analytics: NULL = not timed
                            ("tool_request_ms", "INTEGER"), ("output_timing_basis", "VARCHAR(16)")):
            try:
                with self._pool.connection() as conn:
                    # Check first: ALTER takes an exclusive lock even when the column exists.
                    missing = conn.execute("""
                        SELECT 1 FROM information_schema.tables t WHERE t.table_name = 'cc_llm_usage'
                        AND t.table_schema = current_schema() AND NOT EXISTS (
                            SELECT 1 FROM information_schema.columns c WHERE c.table_name = 'cc_llm_usage'
                            AND c.table_schema = current_schema() AND c.column_name = %s)
                        """, (column,)).fetchone()
                    if missing:
                        conn.execute(f"ALTER TABLE cc_llm_usage ADD COLUMN IF NOT EXISTS {column} {ddl}")
                    conn.commit()
            except Exception as e:
                logger.warning("could not add cc_llm_usage.%s: %s", column, type(e).__name__)

    def _ensure_eval_schema(self) -> None:
        """The cc_eval_* tables (outcome evaluation), created at start as the owner. A request never runs DDL: under the
        tenant role it could not, and it would answer 503 for a table that simply was not there yet."""
        try:
            from context_compiler import eval_runner
            with self._pool.connection() as conn:
                conn.execute(f"SET LOCAL lock_timeout = '{EVAL_DDL_LOCK_TIMEOUT}'")  # a held lock: give up, log, retry next start
                eval_runner.ensure_schema(conn)
                from context_compiler import workflow_store
                conn.execute(workflow_store.SCHEMA_SQL)
                conn.commit()
        except Exception as e:
            logger.warning("could not create the eval tables (fail open; retried at the next start): %s", type(e).__name__)

    def _ensure_quality_alert_columns(self) -> None:
        """The columns the second (eval) drift source writes, in case the proxy (which applies schema.sql) has not run
        since they were introduced: without them even a CBE alert could not be recorded. Same pattern as above."""
        for column, ddl in (("source", "TEXT NOT NULL DEFAULT 'cbe'"), ("client", "TEXT NOT NULL DEFAULT ''"),
                            ("metric", "TEXT NOT NULL DEFAULT ''"), ("workspace_id", "TEXT NOT NULL DEFAULT ''")):
            try:
                with self._pool.connection() as conn:
                    missing = conn.execute("""
                        SELECT 1 FROM information_schema.tables t WHERE t.table_name = 'cc_quality_alerts'
                        AND t.table_schema = current_schema() AND NOT EXISTS (
                            SELECT 1 FROM information_schema.columns c WHERE c.table_name = 'cc_quality_alerts'
                            AND c.table_schema = current_schema() AND c.column_name = %s)
                        """, (column,)).fetchone()
                    if missing:
                        conn.execute(f"SET LOCAL lock_timeout = '{EVAL_DDL_LOCK_TIMEOUT}'")
                        conn.execute(f"ALTER TABLE cc_quality_alerts ADD COLUMN IF NOT EXISTS {column} {ddl}")
                    conn.commit()
            except Exception as e:
                logger.warning("could not add cc_quality_alerts.%s: %s", column, type(e).__name__)

    def reap_stale_spans(self, max_idle_minutes: int = 30) -> int:
        """Close any span stuck with end_time IS NULL whose owning process is
        actually gone.

        A span's end_time is normally set by the client process's own
        cleanup code when it shuts down — but a forceful kill (Stop-Process,
        SIGKILL, a crash, a power loss) skips that cleanup entirely on any
        OS, so nothing ever marks the span finished and it shows "LIVE"
        forever. There is no way to detect this from inside the dying
        process, so the fix lives here instead: treat a span as actually
        over once its last real activity (or its start time, if it never
        had any) is older than `max_idle_minutes` — regardless of whether
        the owning process ever said goodbye. This is self-healing: it runs
        automatically on every dashboard startup and periodically while it's
        up, so a stuck span is cleaned up on its own rather than requiring
        someone to notice and fix it by hand.
        """
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE cc_spans s
                    SET end_time = COALESCE(
                        (SELECT MAX(timestamp) FROM cc_telemetry t WHERE t.span_id = s.span_id),
                        s.start_time
                    )
                    WHERE s.end_time IS NULL
                      AND COALESCE(
                          (SELECT MAX(timestamp) FROM cc_telemetry t WHERE t.span_id = s.span_id),
                          s.start_time
                      ) < NOW() - make_interval(mins => %(max_idle_minutes)s)
                    """,
                    {"max_idle_minutes": max_idle_minutes},
                )
                reaped = cur.rowcount
            conn.commit()
        return reaped

    def query_stats(self, run_ids: Optional[list] = None) -> dict:
        """Telemetry summary: the last 24 hours, or (run_ids from resolve_scope) those runs' whole life."""
        where, params = ("timestamp >= NOW() - INTERVAL '24 hours'", {}) if run_ids is None else             ("run_id = ANY(%(scope_ids)s::uuid[])", {"scope_ids": list(run_ids)})
        with self._pool.connection() as conn:
            row = conn.execute("""
                SELECT
                    COUNT(*) as total_calls,
                    COALESCE(SUM(input_tokens - output_tokens), 0) as tokens_saved,
                    COALESCE(AVG(compression_ratio), 1.0) as avg_compression,
                    COALESCE(AVG(quality_score), 1.0) as avg_quality,
                    COALESCE(SUM(pii_count), 0) as total_pii,
                    COUNT(*) FILTER (WHERE blocked = true) as total_blocked,
                    COALESCE(AVG(latency_ms), 0) as avg_latency,
                    COALESCE(AVG(completeness), 1.0) as avg_completeness,
                    COALESCE(AVG(redundancy_removed), 0.0) as avg_redundancy_removed,
                    COALESCE(AVG(structure_preserved), 1.0) as avg_structure_preserved
                FROM cc_telemetry
                WHERE """ + where + """
            """, params).fetchone()
        return {
            "total_calls": row[0],
            "tokens_saved": row[1],
            "avg_compression": round(float(row[2]), 4),
            "avg_quality": round(float(row[3]), 4),
            "total_pii": row[4],
            "total_blocked": row[5],
            "avg_latency": round(float(row[6]), 2),
            "avg_completeness": round(float(row[7]), 4),
            "avg_redundancy_removed": round(float(row[8]), 4),
            "avg_structure_preserved": round(float(row[9]), 4),
        }

    def query_telemetry(self, limit: int, agent_id: str, source_type: str) -> list:
        conditions = ["1=1"]
        params: dict[str, Any] = {"limit": limit}
        if agent_id:
            conditions.append("agent_id = %(agent_id)s")
            params["agent_id"] = agent_id
        if source_type:
            conditions.append("source_type = %(source_type)s")
            params["source_type"] = source_type

        where = " AND ".join(conditions)
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT packet_id, agent_id, source_type, source_name, "
                f"input_tokens, output_tokens, compression_ratio, quality_score, "
                f"latency_ms, pii_count, blocked, timestamp, "
                f"COALESCE(completeness, 1.0), COALESCE(redundancy_removed, 0.0), COALESCE(structure_preserved, 1.0) "
                f"FROM cc_telemetry WHERE {where} "
                f"ORDER BY timestamp DESC LIMIT %(limit)s",
                params,
            ).fetchall()
        return [
            {
                "packet_id": str(r[0]),
                "agent_id": r[1],
                "source_type": r[2],
                "source_name": r[3],
                "input_tokens": r[4],
                "output_tokens": r[5],
                "compression_ratio": round(float(r[6]), 4),
                "quality_score": round(float(r[7]), 4),
                "latency_ms": round(float(r[8]), 2),
                "pii_count": r[9],
                "blocked": r[10],
                "timestamp": r[11].isoformat(),
                "completeness": round(float(r[12]), 4),
                "redundancy_removed": round(float(r[13]), 4),
                "structure_preserved": round(float(r[14]), 4),
            }
            for r in rows
        ]

    def query_timeseries(self, metric: str, interval: str, hours: int) -> list:
        # Validate interval format — whitelist only
        allowed_intervals = {"5m", "15m", "30m", "1h", "6h", "1d"}
        if interval not in allowed_intervals:
            interval = "1h"
        # metric is already validated by the caller against allowed_metrics whitelist
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT date_trunc('hour', timestamp) as bucket, "
                f"AVG({metric}) as value, COUNT(*) as count "
                f"FROM cc_telemetry "
                f"WHERE timestamp >= NOW() - make_interval(hours => %(hours)s) "
                f"GROUP BY 1 ORDER BY 1",
                {"hours": hours},
            ).fetchall()
        return [
            {"time": r[0].isoformat(), "value": round(float(r[1]), 4), "count": r[2]}
            for r in rows
        ]

    def query_agents(self) -> list:
        with self._pool.connection() as conn:
            rows = conn.execute("""
                SELECT agent_id, COUNT(*) as calls,
                    SUM(input_tokens - output_tokens) as tokens_saved,
                    AVG(compression_ratio) as avg_compression,
                    AVG(quality_score) as avg_quality,
                    SUM(pii_count) as pii_total
                FROM cc_telemetry
                WHERE timestamp >= NOW() - INTERVAL '24 hours'
                GROUP BY agent_id
                ORDER BY tokens_saved DESC
            """).fetchall()
        return [
            {
                "agent_id": r[0],
                "calls": r[1],
                "tokens_saved": r[2],
                "avg_compression": round(float(r[3]), 4),
                "avg_quality": round(float(r[4]), 4),
                "pii_total": r[5],
            }
            for r in rows
        ]

    def query_spans(self, limit: int, run_ids: Optional[list] = None, with_calls: bool = False, roots: bool = False) -> list:
        """The newest spans; with run_ids (from resolve_scope) only the spans recorded for those runs. `with_calls` keeps
        the spans that can hold model calls: run and agent spans that recorded some (or are still open), never tool or
        conversation spans, which hold none."""
        conds = [] if run_ids is None else ["run_id = ANY(%(scope_ids)s::uuid[])"]
        sp = {} if run_ids is None else {"scope_ids": list(run_ids)}
        if with_calls:
            conds.append("(kind IS NULL OR kind IN ('run', 'agent')) AND (end_time IS NULL OR call_count > 0)")
        if roots:
            conds.append("parent_span_id IS NULL")
        pick = (" WHERE " + " AND ".join(conds)) if conds else ""
        with self._pool.connection() as conn:
            # For ongoing spans (end_time IS NULL), compute live stats from cc_telemetry
            rows = conn.execute(
                """SELECT
                    s.span_id, s.agent_id, s.start_time, s.end_time,
                    CASE WHEN s.end_time IS NULL THEN COALESCE(t.live_calls, 0) ELSE s.call_count END AS call_count,
                    CASE WHEN s.end_time IS NULL THEN COALESCE(t.live_quality, 1.0) ELSE s.avg_quality END AS avg_quality,
                    CASE WHEN s.end_time IS NULL THEN COALESCE(t.live_input, 0) ELSE s.total_input_tokens END AS total_input_tokens,
                    CASE WHEN s.end_time IS NULL THEN COALESCE(t.live_output, 0) ELSE s.total_output_tokens END AS total_output_tokens,
                    CASE WHEN s.end_time IS NULL THEN COALESCE(t.live_input - t.live_output, 0) ELSE s.tokens_saved END AS tokens_saved,
                    CASE WHEN s.end_time IS NULL THEN COALESCE(t.live_pii, 0) ELSE COALESCE(s.total_pii, 0) END AS total_pii,
                    EXTRACT(EPOCH FROM (COALESCE(s.end_time, NOW()) - s.start_time)) * 1000 AS duration_ms,
                    COALESCE(s.session_id, '') AS session_id,
                    COALESCE(s.user_id, '') AS user_id,
                    COALESCE(s.metadata, '{}') AS metadata,
                    s.run_id
                -- Pick the newest spans first: the live aggregate below only
                -- runs for those, not for every span in the table.
                FROM (SELECT * FROM cc_spans""" + pick + """ ORDER BY start_time DESC LIMIT %(limit)s) s
                LEFT JOIN LATERAL (
                    SELECT COUNT(*) AS live_calls,
                           AVG(quality_score) AS live_quality,
                           COALESCE(SUM(input_tokens), 0) AS live_input,
                           COALESCE(SUM(output_tokens), 0) AS live_output,
                           COALESCE(SUM(pii_count), 0) AS live_pii
                    FROM cc_telemetry
                    WHERE span_id = s.span_id AND s.end_time IS NULL
                ) t ON TRUE
                ORDER BY s.start_time DESC""",
                {"limit": limit, **sp},
            ).fetchall()
        result = []
        for r in rows:
            duration_ms = round(float(r[10]), 1) if r[10] is not None else None
            total_input = int(r[6] or 0)
            total_output = int(r[7] or 0)
            tokens_saved = int(r[8] or 0)
            savings_pct = round((tokens_saved / total_input * 100), 1) if total_input > 0 else 0.0
            result.append({
                "span_id": str(r[0]),
                "agent_id": r[1],
                "start_time": r[2].isoformat() if r[2] else None,
                "end_time": r[3].isoformat() if r[3] else None,
                "call_count": int(r[4] or 0),
                "avg_quality": round(float(r[5] or 1.0), 4),
                "total_input_tokens": total_input,
                "total_output_tokens": total_output,
                "tokens_saved": tokens_saved,
                "savings_pct": savings_pct,
                "total_pii": int(r[9] or 0),
                "duration_ms": duration_ms,
                "name": r[1] or "",
                "session_id": r[11] or "",
                "user_id": r[12] or "",
                "metadata": dict(r[13]) if r[13] else {},
                "run_id": str(r[14]) if r[14] else None,  # the stored run of the span; None when it has none (never guessed)
            })
        self._attach_span_lineage(result)
        self._attach_span_placement(result)
        return result

    #: How many ancestors a span path walks up (a deeper chain is cut and marked `path_truncated`).
    SPAN_PATH_MAX = 12

    def query_span_placements(self, span_ids: list, max_depth: int | None = None) -> dict:
        """parent_id, depth and ancestor path of the given spans: ONE recursive query for all of them (an upward walk
        bounded by `max_depth`), then the Rust core orders and cuts the walks. {span_id: placement dict}."""
        import json as _json
        from context_compiler import _core
        if not span_ids:
            return {}
        cap = self.SPAN_PATH_MAX if max_depth is None else max_depth
        with self._pool.connection() as conn:
            rows = conn.execute(
                """WITH RECURSIVE up AS (
                       SELECT s.span_id AS origin, s.span_id, s.parent_span_id AS parent, COALESCE(s.kind, 'run') AS kind,
                              COALESCE(NULLIF(s.name, ''), s.agent_id, '') AS name, 0 AS d
                       FROM cc_spans s WHERE s.span_id = ANY(%(ids)s::uuid[])
                       UNION ALL
                       SELECT up.origin, p.span_id, p.parent_span_id, COALESCE(p.kind, 'run'),
                              COALESCE(NULLIF(p.name, ''), p.agent_id, ''), up.d + 1
                       FROM up JOIN cc_spans p ON p.span_id = up.parent WHERE up.d < %(cap)s)
                   SELECT origin, span_id, parent, kind, name, d FROM up""",
                {"ids": list(span_ids), "cap": cap}).fetchall()
            conn.rollback()
        walk = [{"origin": str(r[0]), "span_id": str(r[1]), "parent_id": str(r[2]) if r[2] else None,
                 "kind": r[3], "name": r[4], "d": int(r[5])} for r in rows]
        return {p["span_id"]: p for p in _json.loads(_core.span_placements(_json.dumps(walk), cap))}

    def query_child_counts(self, span_ids: list) -> dict:
        """{span_id: number of children} for the spans that have any: one grouped read on idx_spans_parent."""
        if not span_ids:
            return {}
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT parent_span_id, count(*) FROM cc_spans WHERE parent_span_id = ANY(%(ids)s::uuid[]) GROUP BY 1",
                {"ids": list(span_ids)}).fetchall()
            conn.rollback()
        return {str(r[0]): int(r[1]) for r in rows}

    def _attach_span_placement(self, spans: list) -> None:
        """parent_id / depth / path on each span of a list (additive fields). Best effort: when the walk fails the spans
        keep their other fields."""
        if not spans:
            return
        try:
            ids = [x["span_id"] for x in spans]
            placed = self.query_span_placements(ids)
            counts = self.query_child_counts(ids)
        except Exception as e:  # noqa: BLE001
            logger.warning("span placement failed: %s", type(e).__name__)
            return
        for sp in spans:
            sp["child_count"] = counts.get(sp["span_id"], 0)
            p = placed.get(sp["span_id"])
            if p:
                sp["parent_id"] = p["parent_id"]
                sp["depth"] = p["depth"]
                sp["path"] = p["path"]
                sp["path_truncated"] = p["truncated"]

    def query_span_tree(self, span_id: str, limit: int = 50, max_depth: int = 1) -> dict | None:
        """The subtree of a span: children (oldest first, at most `limit` per parent) down `max_depth` levels, each node
        with its true `child_count` and `has_more`, plus the span's ancestors. One lateral query per level and one count
        query; the Rust core builds the tree (cycle-safe). None when the span does not exist."""
        import json as _json
        from context_compiler import _core
        cols = ("c.span_id, c.parent_span_id, COALESCE(c.kind, 'run'), COALESCE(NULLIF(c.name, ''), c.agent_id, ''),"
                " c.agent_id, c.call_count, c.start_time, c.end_time, c.run_id")

        def node(r):
            return {"span_id": str(r[0]), "parent_id": str(r[1]) if r[1] else None, "kind": r[2], "name": r[3],
                    "extra": {"agent_id": r[4], "call_count": int(r[5] or 0),
                              "start_time": r[6].isoformat() if r[6] else None,
                              "end_time": r[7].isoformat() if r[7] else None, "run_id": str(r[8]) if r[8] else None}}
        with self._pool.connection() as conn:
            top = conn.execute(f"SELECT {cols} FROM cc_spans c WHERE c.span_id = %(id)s::uuid", {"id": span_id}).fetchall()
            if not top:
                conn.rollback()
                return None
            rows = [node(top[0])]
            seen = {rows[0]["span_id"]}
            frontier = [rows[0]["span_id"]]
            for _ in range(max_depth):
                if not frontier:
                    break
                got = conn.execute(
                    f"SELECT {cols} FROM unnest(%(ids)s::uuid[]) AS f(id) CROSS JOIN LATERAL ("
                    f"SELECT * FROM cc_spans k WHERE k.parent_span_id = f.id ORDER BY k.start_time, k.span_id LIMIT %(lim)s) c",
                    {"ids": frontier, "lim": limit}).fetchall()
                frontier = []
                for r in got:
                    n = node(r)
                    if n["span_id"] in seen:
                        continue  # a cycle: attach once
                    seen.add(n["span_id"])
                    rows.append(n)
                    frontier.append(n["span_id"])
            conn.rollback()
        counts = self.query_child_counts(list(seen))
        tree = _json.loads(_core.span_subtree(span_id, _json.dumps(rows), _json.dumps(counts), max_depth, limit))
        if tree is None:
            return None
        placed = self.query_span_placements([span_id]).get(span_id) or {"parent_id": None, "depth": 0, "path": [], "truncated": False}
        return {"span_id": span_id, "parent_id": placed["parent_id"], "depth": placed["depth"],
                "ancestors": placed["path"], "ancestors_truncated": placed["truncated"], "limit": limit,
                "max_depth": max_depth, "tree": tree}

    def _attach_span_lineage(self, spans: list) -> None:
        """Where each span came from: its kind and turn, its parent span's kind and turn, and the run (conversation with
        the client) it belongs to, with that run's client, model, start and size. A sealed title is left out (content is
        off by default). Best effort: an older database without cc_runs leaves the spans as they were."""
        if not spans:
            return
        try:
            with self._pool.connection() as conn:
                rows = conn.execute(
                    """SELECT s.span_id, s.kind, s.turn_seq, p.kind, p.turn_seq, r.run_id, r.client, r.model, r.title,
                              r.started_at, r.requests, r.origin
                       FROM cc_spans s
                       LEFT JOIN cc_spans p ON p.span_id = s.parent_span_id
                       LEFT JOIN cc_runs r ON r.run_id = s.run_id
                       WHERE s.span_id = ANY(%(ids)s::uuid[])""", {"ids": [x["span_id"] for x in spans]}).fetchall()
                conn.rollback()
        except Exception as e:  # noqa: BLE001
            logger.warning("span lineage failed: %s", type(e).__name__)
            return
        by_id = {str(r[0]): r for r in rows}
        for sp in spans:
            r = by_id.get(sp["span_id"])
            if not r:
                continue
            title = r[8] or ""
            sp["lineage"] = {
                "kind": r[1] or "", "turn": r[2], "parent_kind": r[3] or "", "parent_turn": r[4],
                "run_id": str(r[5]) if r[5] else "", "client": r[6] or "", "model": r[7] or "",
                "title": "" if title.startswith("[SEALED") else title[:120],
                "run_started": r[9].isoformat() if r[9] else None, "run_requests": int(r[10] or 0), "origin": r[11] or "",
            }

    #: The columns every span-calls query selects, in the order `_span_call_row` reads them.
    _SPAN_CALL_COLS = ("t.packet_id, t.source_type, t.source_name, t.input_tokens, t.output_tokens, t.compression_ratio, "
                       "t.quality_score, t.latency_ms, t.pii_count, t.blocked, t.timestamp, "
                       "COALESCE(t.completeness, 1.0), COALESCE(t.redundancy_removed, 0.0), "
                       "COALESCE(t.structure_preserved, 1.0)")

    @classmethod
    def _span_calls_sql(cls, limit: int | None, before: bool) -> str:
        """The span's telemetry rows as two index-driven arms, newest first: the packets recorded with the span id
        (idx_telemetry_span_time), and a proxy run's packets, which carry the run id but no span id, linked through the
        span's run inside the span's own time window (idx_telemetry_run; a run holds thousands of spans).
        The previous single `span_id = X OR (span_id IS NULL AND ... EXISTS ...)` filter made Postgres scan every
        span-less packet in the table (500k+ rows, a sub-plan per row, then JIT): 1-3 s for a span of one call, growing
        with the table. The first arm orders by (span_id, timestamp DESC) with a range on span_id so the planner walks
        idx_telemetry_span_time and stops at LIMIT instead of walking the timestamp index past millions of rows.
        `before` keeps the rows older than (:bts, :bid), the cursor of the previous page."""
        lim = " LIMIT %(limit)s" if limit is not None else ""
        cur = " AND (t.timestamp, t.packet_id) < (%(bts)s, %(bid)s::uuid)" if before else ""
        c = cls._SPAN_CALL_COLS
        return (f"SELECT * FROM ("
                f"(SELECT {c} FROM cc_telemetry t WHERE t.span_id >= %(span_id)s::uuid AND t.span_id <= %(span_id)s::uuid{cur}"
                f" ORDER BY t.span_id, t.timestamp DESC, t.packet_id DESC{lim})"
                f" UNION ALL "
                f"(SELECT {c} FROM cc_telemetry t JOIN cc_spans s ON s.span_id = %(span_id)s::uuid AND s.run_id = t.run_id"
                f" WHERE t.span_id IS NULL AND t.timestamp >= s.start_time AND t.timestamp <= COALESCE(s.end_time, now()){cur}"
                f" ORDER BY t.timestamp DESC, t.packet_id DESC{lim})"
                f") u ORDER BY timestamp DESC, packet_id DESC{lim}")

    @staticmethod
    def _span_call_row(i: int, r) -> dict:
        return {
            "seq": i + 1,
            "packet_id": str(r[0]),
            "source_type": r[1] or "llm_call",
            "source_name": r[2] or "",
            "input_tokens": r[3] or 0,
            "output_tokens": r[4] or 0,
            "compression_ratio": round(float(r[5] or 1.0), 4),
            "quality_score": round(float(r[6] or 1.0), 4),
            "latency_ms": round(float(r[7] or 0.0), 2),
            "pii_count": r[8] or 0,
            "blocked": r[9] or False,
            "timestamp": r[10].isoformat(),
            "completeness": round(float(r[11]), 4),
            "redundancy_removed": round(float(r[12]), 4),
            "structure_preserved": round(float(r[13]), 4),
        }

    def query_span_calls_window(self, span_id: str, limit: int, before: tuple | None = None) -> tuple[list, bool]:
        """One page of a span's telemetry rows: the newest `limit` (older than the `before` cursor, a
        (datetime, packet_id) pair, when given), oldest first, and whether older rows remain. Reads limit + 1 rows
        to know that, never counts."""
        params: dict = {"span_id": span_id, "limit": limit + 1}
        if before is not None:
            params["bts"], params["bid"] = before
        with self._pool.connection() as conn:
            rows = conn.execute(self._span_calls_sql(limit + 1, before is not None), params).fetchall()
            conn.rollback()
        more = len(rows) > limit
        rows = list(reversed(rows[:limit]))  # newest-first from SQL; the waterfall reads chronologically
        return [self._span_call_row(i, r) for i, r in enumerate(rows)], more

    def query_span_calls(self, span_id: str, limit: int | None = None) -> list:
        """All telemetry rows for a span, chronological. `limit` is None by
        default (unbounded) because several callers compute aggregates
        (totals, averages, attention maps) that would silently go wrong if
        quietly capped. Callers that are purely for human display (the
        `/messages`/`/calls` endpoints) should pass an explicit limit — a
        long-running span can have tens of thousands of rows, and without a
        cap there, serializing and rendering all of them is what hung the
        Agent Run page (not just the N+1 query in `/messages`, now fixed
        separately). With a limit: the most recent N, chronological."""
        params: dict = {"span_id": span_id}
        if limit is not None:
            params["limit"] = limit
        with self._pool.connection() as conn:
            rows = conn.execute(self._span_calls_sql(limit, False), params).fetchall()
            conn.rollback()
        rows = list(reversed(rows))  # newest first from SQL; every caller wants chronological
        return [self._span_call_row(i, r) for i, r in enumerate(rows)]

    def query_span_calls_page(self, span_id: str, limit: int = 0, offset: int = 0) -> tuple[list, int]:
        """One page of a span's telemetry rows, each carrying its correct
        `cumulative_tokens` (a running SUM over the whole span, computed in
        SQL via a window function — not by fetching every row and summing
        in Python, which is what made `/enriched-calls` hang on a span with
        tens of thousands of rows). Returns (rows, total_count);
        `limit <= 0` means unbounded (matches the existing API contract)."""
        query = """
            WITH ordered AS (
                SELECT packet_id, source_type, source_name,
                    input_tokens, output_tokens, compression_ratio, quality_score,
                    latency_ms, pii_count, blocked, timestamp,
                    COALESCE(completeness, 1.0) AS completeness,
                    COALESCE(redundancy_removed, 0.0) AS redundancy_removed,
                    COALESCE(structure_preserved, 1.0) AS structure_preserved,
                    SUM(output_tokens) OVER (ORDER BY timestamp ASC ROWS UNBOUNDED PRECEDING) AS cumulative_tokens,
                    COUNT(*) OVER () AS total_count, request_id
                FROM cc_telemetry
                WHERE span_id = %(span_id)s::uuid
            )
            SELECT * FROM ordered ORDER BY timestamp ASC
        """
        params: dict = {"span_id": span_id}
        if limit > 0:
            query += " LIMIT %(limit)s OFFSET %(offset)s"
            params["limit"] = limit
            params["offset"] = offset
        with self._pool.connection() as conn:
            rows = conn.execute(query, params).fetchall()
        total_count = rows[0][15] if rows else 0
        calls = [
            {
                "seq": offset + i + 1,
                "packet_id": str(r[0]),
                "source_type": r[1] or "llm_call",
                "source_name": r[2] or "",
                "input_tokens": r[3] or 0,
                "output_tokens": r[4] or 0,
                "compression_ratio": round(float(r[5] or 1.0), 4),
                "quality_score": round(float(r[6] or 1.0), 4),
                "latency_ms": round(float(r[7] or 0.0), 2),
                "pii_count": r[8] or 0,
                "blocked": r[9] or False,
                "timestamp": r[10].isoformat(),
                "completeness": round(float(r[11]), 4),
                "redundancy_removed": round(float(r[12]), 4),
                "structure_preserved": round(float(r[13]), 4),
                "cumulative_tokens": int(r[14]),
                "request_id": str(r[16]) if r[16] else None,
            }
            for i, r in enumerate(rows)
        ]
        return calls, total_count

    def query_span_aggregates(self, span_id: str) -> dict:
        """Per-tool and per-type latency, plus call-to-call lineage edges, for one span."""
        sid = {"span_id": span_id}
        with self._pool.connection() as conn:
            # Units of work: tools, sub-agents and other non-LLM sources, grouped by type and name
            tools = conn.execute(
                """SELECT source_type, COALESCE(NULLIF(source_name, ''), '(unnamed)') AS name,
                    COUNT(*), COALESCE(AVG(latency_ms), 0),
                    COALESCE(percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms), 0),
                    COALESCE(MAX(latency_ms), 0),
                    COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0)
                FROM cc_telemetry
                WHERE span_id = %(span_id)s::uuid
                  AND source_type IN ('tool', 'agent', 'mcp', 'a2a', 'rag', 'memory_read')
                GROUP BY 1, 2 ORDER BY COUNT(*) DESC, 2""",
                sid,
            ).fetchall()
            by_type = conn.execute(
                """SELECT source_type, COUNT(*), COALESCE(AVG(latency_ms), 0),
                    COALESCE(percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms), 0)
                FROM cc_telemetry WHERE span_id = %(span_id)s::uuid
                GROUP BY source_type ORDER BY COUNT(*) DESC""",
                sid,
            ).fetchall()
            edges = conn.execute(
                """WITH steps AS (
                    SELECT source_type || '/' || COALESCE(NULLIF(source_name, ''), '(unnamed)') AS node,
                           LEAD(source_type || '/' || COALESCE(NULLIF(source_name, ''), '(unnamed)'))
                               OVER (ORDER BY timestamp, packet_id) AS next_node
                    FROM cc_telemetry WHERE span_id = %(span_id)s::uuid)
                SELECT node, next_node, COUNT(*) FROM steps
                WHERE next_node IS NOT NULL GROUP BY node, next_node
                ORDER BY COUNT(*) DESC LIMIT 60""",
                sid,
            ).fetchall()
            a2a = conn.execute(
                """SELECT source_name, COUNT(*), COALESCE(AVG(latency_ms), 0),
                    COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0)
                FROM cc_telemetry WHERE span_id = %(span_id)s::uuid AND source_type = 'a2a'
                GROUP BY source_name ORDER BY COUNT(*) DESC, source_name""",
                sid,
            ).fetchall()
            node_counts = conn.execute(
                """SELECT source_type || '/' || COALESCE(NULLIF(source_name, ''), '(unnamed)'), COUNT(*)
                FROM cc_telemetry WHERE span_id = %(span_id)s::uuid GROUP BY 1""",
                sid,
            ).fetchall()
        return {
            "tools": [
                {"type": r[0], "name": r[1], "count": int(r[2]), "avg_ms": round(float(r[3]), 2),
                 "p95_ms": round(float(r[4]), 2), "max_ms": round(float(r[5]), 2),
                 "input_tokens": int(r[6]), "output_tokens": int(r[7])}
                for r in tools
            ],
            "by_type": [
                {"type": r[0] or "llm_call", "count": int(r[1]),
                 "avg_ms": round(float(r[2]), 2), "p95_ms": round(float(r[3]), 2)}
                for r in by_type
            ],
            "a2a": [
                {"name": r[0] or "(unnamed)", "count": int(r[1]), "avg_ms": round(float(r[2]), 2),
                 "payload_tokens": int(r[3]), "compressed_tokens": int(r[4])}
                for r in a2a
            ],
            "lineage": {
                "nodes": [{"id": r[0], "count": int(r[1])} for r in node_counts],
                "edges": [{"from": r[0], "to": r[1], "count": int(r[2])} for r in edges],
            },
        }

    def _content_rows(self, cols: str, tail: str, params: tuple) -> list:
        """`SELECT {cols}, protection, restorable FROM cc_content {tail}`. A database that predates those columns (a
        read-only dashboard does not migrate) reads as legacy rows `(..., None, False)`, which are redacted on read."""
        with self._pool.connection() as conn:
            try:
                return conn.execute(f"SELECT {cols}, protection, restorable FROM cc_content {tail}", params).fetchall()
            except Exception:
                conn.rollback()
                return [(*r, None, False) for r in conn.execute(f"SELECT {cols} FROM cc_content {tail}", params).fetchall()]

    def query_content(self, packet_id: str) -> dict | None:
        try:
            rows = self._content_rows(_CONTENT_TEXT_COLS, "WHERE packet_id = %s", (packet_id,))
        except Exception:
            return None
        return _content_view(rows[0]) if rows else None

    def query_content_batch(self, packet_ids: list[str]) -> dict[str, dict]:
        """Like `query_content`, for many packets in one round-trip. Used by `/api/spans/{id}/messages` — looking up
        content one packet_id at a time (one query + one pool checkout per row) hung that endpoint on a span with tens
        of thousands of calls."""
        if not packet_ids:
            return {}
        try:
            rows = self._content_rows(_CONTENT_TEXT_COLS, "WHERE packet_id = ANY(%s)", (packet_ids,))
        except Exception:
            return {}
        return {str(r[0]): _content_view(r) for r in rows}

    def query_content_for_restore(self, packet_id: str) -> tuple | None:
        """(original_text, protection, restorable) or None."""
        try:
            rows = self._content_rows("original_text", "WHERE packet_id = %s", (packet_id,))
        except Exception:
            return None
        return tuple(rows[0]) if rows else None

    def query_compliance_rows(self, limit: int = 100) -> list:
        """(packet_id, source_type, source_name, original_tokens, compressed_tokens, created_at, protection,
        restorable), newest first. No text."""
        return self._content_rows("packet_id, source_type, source_name, original_tokens, compressed_tokens, created_at",
                                  "ORDER BY created_at DESC LIMIT %s", (limit,))

    def query_restorable_content(self, limit: int = 500) -> list:
        """(packet_id, original_text, compressed_text) of the newest tokenized, restorable rows."""
        try:
            with self._pool.connection() as conn:
                return conn.execute(
                    "SELECT packet_id, original_text, compressed_text FROM cc_content "
                    "WHERE protection = 'tokenized' AND restorable ORDER BY created_at DESC LIMIT %s",
                    (limit,)).fetchall()
        except Exception:
            return []

    # --- whole-table counts over cc_content (count_cache.py: never scanned on a request) ------------------------------
    #: One pass gives both views: rows by protection (Settings > Content/Privacy) and rows under each encryption form
    #: (Settings > Key management). The encryption form is only in the text's prefix (ccenc2: envelope, ccenc1: the
    #: legacy local key); `protection = 'encrypted'` covers both, so the LIKE stays, in the background scan only.
    _COUNTS_SQL = ("SELECT protection, count(*), "
                   "count(*) FILTER (WHERE original_text LIKE 'ccenc2:%%' OR compressed_text LIKE 'ccenc2:%%'), "
                   "count(*) FILTER (WHERE original_text LIKE 'ccenc1:%%' OR compressed_text LIKE 'ccenc1:%%') "
                   "FROM cc_content GROUP BY protection")
    _COUNTS_SQL_NO_PROTECTION = ("SELECT NULL, count(*), "
                                 "count(*) FILTER (WHERE original_text LIKE 'ccenc2:%%' OR compressed_text LIKE 'ccenc2:%%'), "
                                 "count(*) FILTER (WHERE original_text LIKE 'ccenc1:%%' OR compressed_text LIKE 'ccenc1:%%') "
                                 "FROM cc_content")
    _EMPTY_COUNTS = {"rows": 0, "legacy_rows": 0, "by_protection": {}, "envelope_rows": 0, "ccenc1_rows": 0}
    #: statement_timeout for the request-path reads next to the cached counts (a short bound, never a hang).
    REQUEST_TIMEOUT = "5s"

    def _counts_scope_key(self):
        """What RLS would restrict a pool checkout of this request to (the cache key: one value per visible set).
        Computed without the database."""
        from context_compiler import rls
        from context_compiler.dashboard.scope import current_scope
        scope = current_scope()
        if scope is None:
            return ("all", None)
        try:
            if getattr(self, "rls_status", {}).get("tenant_role"):
                t = rls.tenant_scope(scope)
                return ("all", None) if t is None else ("tenant", t)
            ids = rls._workspace_ids_for_scope(scope)
            return ("all", None) if ids is None else ("ws", tuple(sorted(ids)))
        except Exception:  # noqa: BLE001 - an unresolved scope must never share the unrestricted value
            return ("unresolved", id(scope))

    @contextlib.contextmanager
    def _dedicated_connection(self, scope):
        """A connection of its own (never one of the request pool's), under the same RLS restriction a pool
        checkout would get for `scope`, closed afterwards."""
        import psycopg
        from context_compiler import rls
        pool = self._pool

        class _One:
            @contextlib.contextmanager
            def connection(_self):
                conn = psycopg.connect(pool.conninfo, **(pool.kwargs or {}))
                try:
                    yield conn
                finally:
                    conn.close()
        one = _One()
        rls.wrap_pool(one, lambda: scope, tenant=bool(getattr(self, "rls_status", {}).get("tenant_role")))
        with one.connection() as conn:
            yield conn

    def _scan_counts(self, scope) -> dict:
        """The background scan (count_cache.CountCache): one pass over cc_content with a statement_timeout."""
        from context_compiler.dashboard.count_cache import scan_timeout_seconds
        import psycopg
        timeout = f"{int(scan_timeout_seconds() * 1000)}ms"
        with self._dedicated_connection(scope) as conn:
            try:
                conn.execute(f"SET LOCAL statement_timeout = '{timeout}'")
                rows = conn.execute(self._COUNTS_SQL).fetchall()
            except psycopg.errors.UndefinedColumn:  # older database: no protection column, every row is legacy
                conn.rollback()
                conn.execute(f"SET LOCAL statement_timeout = '{timeout}'")
                rows = conn.execute(self._COUNTS_SQL_NO_PROTECTION).fetchall()
            except psycopg.errors.UndefinedTable:
                conn.rollback()
                return dict(self._EMPTY_COUNTS)
            finally:
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
        by: dict = {}
        env = enc1 = 0
        for p, n, e2, e1 in rows:
            by[p or "legacy"] = by.get(p or "legacy", 0) + int(n or 0)
            env += int(e2 or 0)
            enc1 += int(e1 or 0)
        return {"rows": sum(by.values()), "legacy_rows": by.pop("legacy", 0), "by_protection": by,
                "envelope_rows": env, "ccenc1_rows": enc1}

    def _count_cache(self):
        cache = getattr(self, "_counts", None)
        if cache is None:
            from context_compiler.dashboard.count_cache import CountCache
            scopes: dict = {}
            cache = CountCache(lambda key: self._scan_counts(scopes.get(key)))
            cache.scopes = scopes
            self._counts = cache
        return cache

    def cached_counts(self) -> dict:
        """Every count, from the cache (count_cache.py): returns at once with counts_state / counts_at."""
        from context_compiler.dashboard.scope import current_scope
        cache = self._count_cache()
        key = self._counts_scope_key()
        cache.scopes.setdefault(key, current_scope())
        return cache.get(key, self._EMPTY_COUNTS)

    def _approx_rows(self) -> Optional[int]:
        """pg_class.reltuples for cc_content (the planner's estimate; instant), or None. Bounded by REQUEST_TIMEOUT."""
        try:
            with self._pool.connection() as conn:
                try:
                    conn.execute(f"SET LOCAL statement_timeout = '{self.REQUEST_TIMEOUT}'")
                    r = conn.execute("SELECT reltuples::bigint FROM pg_class "
                                     "WHERE oid = to_regclass('cc_content')").fetchone()
                finally:
                    conn.rollback()
        except Exception:  # noqa: BLE001
            return None
        return int(r[0]) if r and r[0] is not None and r[0] >= 0 else None

    def content_counts(self) -> dict:
        """{rows, legacy_rows, by_protection, counts_state, counts_at[, approximate]} without scanning on the request.
        Until a first scan has finished (`computing` / `unavailable`), an unrestricted view gets the planner's row
        estimate as `rows` with `approximate: true`."""
        c = self.cached_counts()
        out = {k: c[k] for k in ("rows", "legacy_rows", "by_protection", "counts_state", "counts_at")}
        if c["counts_state"] in ("computing", "unavailable") and self._counts_scope_key() == ("all", None):
            est = self._approx_rows()
            if est is not None:
                out["rows"], out["approximate"] = est, True
        return out

    def key_row_counts(self) -> dict:
        """key_management.count_rows's fields (envelope_rows; legacy_rows = ccenc1 rows) from the cache."""
        c = self.cached_counts()
        return {"envelope_rows": c["envelope_rows"], "legacy_rows": c["ccenc1_rows"],
                "counts_state": c["counts_state"], "counts_at": c["counts_at"]}

    def content_workspace(self, packet_id: str) -> str | None:
        """The workspace of a stored content row (its packet's run, or that run's root, in cc_run_workspaces), or None
        (local mode, an unattributed run, a row older than its attribution). Ids only."""
        try:
            with self._pool.connection() as conn:
                row = conn.execute(
                    """SELECT rw.workspace_id FROM cc_telemetry t
                       LEFT JOIN cc_runs r ON r.run_id = t.run_id
                       JOIN cc_run_workspaces rw ON rw.run_id = COALESCE(r.parent_run_id, t.run_id)
                       WHERE t.packet_id = %s::uuid LIMIT 1""", (str(packet_id),)).fetchone()
        except Exception:
            return None
        return row[0] if row and row[0] else None

    def vault_get(self, conversation_id: str, token: str) -> str | None:
        """The ciphertext stored for `token` in this vault scope (PostgresVaultStore reads through this)."""
        with self._pool.connection() as conn:
            row = conn.execute("SELECT encrypted_value FROM cc_pii_vault WHERE conversation_id = %s AND token = %s",
                               (conversation_id, token)).fetchone()
        return row[0] if row else None

    def redact_legacy_content(self, batch: int = 500) -> int:
        """Rewrite rows stored before content protection (protection NULL) through the Rust storage gate, in place,
        one-way, committing every `batch` rows (a rerun resumes: it only selects rows still NULL). Returns how many rows
        were rewritten. A gate failure rolls back only the current batch and raises RedactionFailed; a database error
        raises RedactionDbError. A row is never overwritten with a failure marker."""
        if self.read_only:
            raise PermissionError("dashboard is read-only")
        from context_compiler.content_protect import protect_text
        def _rollback(conn) -> None:
            try:
                conn.rollback()
            except Exception:  # a dead connection: nothing of this batch was committed anyway
                pass

        done = 0
        while True:
            try:
                with self._pool.connection() as conn:
                    try:
                        rows = conn.execute("SELECT packet_id, original_text, compressed_text FROM cc_content "
                                            "WHERE protection IS NULL LIMIT %s FOR UPDATE SKIP LOCKED",
                                            (batch,)).fetchall()
                        for pid, original, compressed in rows:
                            try:
                                o = protect_text(original or "", strict=True)
                                c = o if compressed == original else protect_text(compressed or "", strict=True)
                            except BaseException as e:
                                if isinstance(e, Exception) or type(e).__name__ == "PanicException":
                                    raise RedactionFailed(done) from e
                                raise
                            conn.execute("UPDATE cc_content SET original_text = %s, compressed_text = %s, "
                                         "protection = 'redacted', restorable = FALSE WHERE packet_id = %s",
                                         (o, c, pid))
                        conn.commit()
                    except (RedactionFailed, RedactionDbError):
                        _rollback(conn)
                        raise
                    except Exception as e:
                        _rollback(conn)
                        raise RedactionDbError(type(e).__name__, done) from e
            except (RedactionFailed, RedactionDbError):
                raise
            except Exception as e:  # checking a connection out of, or back into, the pool failed
                raise RedactionDbError(type(e).__name__, done) from e
            if not rows:
                return done
            done += len(rows)

    def query_ab_tests(self, limit: int) -> list:
        with self._system_connection() as conn:
            rows = conn.execute(
                """SELECT test_id, agent_id, query, timestamp,
                    a_tool_calls, a_input_tokens, a_output_tokens, a_response_len,
                    b_tool_calls, b_total_tokens, b_response_len,
                    tokens_saved, savings_pct, quality_verdict,
                    COALESCE(a_time_ms, 0), COALESCE(b_time_ms, 0),
                    COALESCE(a_groundedness, 1.0), COALESCE(a_relevancy, 1.0),
                    COALESCE(a_hallucinations, 0), COALESCE(a_completeness, 1.0), COALESCE(a_overall, 1.0),
                    COALESCE(b_groundedness, 1.0), COALESCE(b_relevancy, 1.0),
                    COALESCE(b_hallucinations, 0), COALESCE(b_completeness, 1.0), COALESCE(b_overall, 1.0)
                FROM cc_ab_tests
                ORDER BY timestamp DESC
                LIMIT %(limit)s""",
                {"limit": limit},
            ).fetchall()
        return [
            {
                "test_id": str(r[0]), "agent_id": r[1],
                "query": r[2][:80], "timestamp": r[3].isoformat(),
                "a_tool_calls": r[4], "a_input_tokens": r[5],
                "a_output_tokens": r[6], "a_response_len": r[7],
                "b_tool_calls": r[8], "b_total_tokens": r[9], "b_response_len": r[10],
                "tokens_saved": r[11], "savings_pct": round(float(r[12]), 1),
                "quality_verdict": r[13] or "",
                "a_time_ms": round(float(r[14]), 1),
                "b_time_ms": round(float(r[15]), 1),
                "a_groundedness": round(float(r[16]), 3),
                "a_relevancy": round(float(r[17]), 3),
                "a_hallucinations": int(r[18]),
                "a_completeness": round(float(r[19]), 3),
                "a_overall": round(float(r[20]), 3),
                "b_groundedness": round(float(r[21]), 3),
                "b_relevancy": round(float(r[22]), 3),
                "b_hallucinations": int(r[23]),
                "b_completeness": round(float(r[24]), 3),
                "b_overall": round(float(r[25]), 3),
            }
            for r in rows
        ]

    def query_budget(self) -> dict:
        """Get token usage by source type, grouped per agent."""
        with self._pool.connection() as conn:
            rows = conn.execute("""
                SELECT agent_id, source_type,
                    SUM(input_tokens) as raw_total,
                    SUM(output_tokens) as compressed_total,
                    COUNT(*) as call_count
                FROM cc_telemetry
                WHERE timestamp >= NOW() - INTERVAL '24 hours'
                GROUP BY agent_id, source_type
                ORDER BY agent_id, compressed_total DESC
            """).fetchall()

        slots = {}
        total_raw = 0
        total_compressed = 0
        for r in rows:
            agent_id = r[0]
            source = r[1]
            raw = int(r[2])
            comp = int(r[3])
            key = f"{agent_id}/{source}"
            slots[key] = {
                "agent_id": agent_id,
                "source_type": source,
                "raw_tokens": raw,
                "compressed_tokens": comp,
                "savings": raw - comp,
                "count": int(r[4]),
            }
            total_raw += raw
            total_compressed += comp

        # The sum over 24 hours of every agent and run is a flow of tokens, not the content of one context window, so
        # it is never divided by a window (that gave "37415% of context used"). Only a span, which is one run's
        # timeline on one model, has a window (query_span_budget).
        alerts = []
        for src, data in slots.items():
            if total_compressed > 0 and data["compressed_tokens"] / total_compressed > 0.6:
                alerts.append(f"{src} dominates context: {data['compressed_tokens']:,} tokens")

        by_src: dict = {}
        for data in slots.values():
            by_src[data["source_type"]] = by_src.get(data["source_type"], 0) + data["compressed_tokens"]
        by_source = [{"source_type": k, "tokens": v, "pct": round(v / total_compressed * 100, 1) if total_compressed else 0.0}
                     for k, v in sorted(by_src.items(), key=lambda kv: -kv[1])]

        return {
            "window": "24h",
            "total_tokens": total_compressed,  # what the model received (after compression), the field the page reads
            "by_source": by_source, "limits": {},
            "total_raw": total_raw,
            "total_compressed": total_compressed,
            "total_savings": total_raw - total_compressed,
            "alerts": alerts,
            "slots": slots,
        }

    def query_span_budget(self, span_id: str) -> dict:
        """Per-span budget timeline — shows cumulative token usage step by step."""
        with self._pool.connection() as conn:
            rows = conn.execute(
                """SELECT source_type, source_name, input_tokens, output_tokens,
                    pii_count, latency_ms, timestamp, packet_id
                FROM cc_telemetry
                WHERE span_id = %(span_id)s::uuid
                ORDER BY timestamp ASC, id ASC""",
                {"span_id": span_id},
            ).fetchall()

        from context_compiler import cost_tracker
        with self._pool.connection() as conn:
            m = conn.execute(
                """SELECT u.model FROM cc_llm_usage u JOIN cc_spans s ON s.run_id = u.run_id
                   WHERE s.span_id = %(span_id)s::uuid AND u.model <> '' ORDER BY u.created_at DESC LIMIT 1""",
                {"span_id": span_id}).fetchone()
        model = m[0] if m else ""
        # The window of the span's own model (cost_tracker.context_window: 1M for the 5.x models, 200k for 4.x); None
        # when the model is unknown, and the page then shows the token count without a percentage.
        model_limit = cost_tracker.context_window(model)
        steps = []
        cumulative_raw = 0
        cumulative_compressed = 0

        for i, r in enumerate(rows):
            raw = int(r[2])
            comp = int(r[3])
            cumulative_raw += raw
            cumulative_compressed += comp
            pct = round((cumulative_compressed / model_limit) * 100, 2) if model_limit else None

            steps.append({
                "step": i + 1,
                "source_type": r[0],
                "source_name": r[1] or "",
                "input_tokens": raw,
                "output_tokens": comp,
                "step_tokens": comp,
                "savings": raw - comp,
                "cumulative_raw": cumulative_raw,
                "cumulative_compressed": cumulative_compressed,
                "cumulative_tokens": cumulative_compressed,
                "cumulative_savings": cumulative_raw - cumulative_compressed,
                "budget_pct": pct,
                "pii_count": int(r[4] or 0),
                "latency_ms": round(float(r[5] or 0), 1),
                "timestamp": r[6].isoformat() if r[6] else "",
                "packet_id": str(r[7]) if r[7] else "",
            })

        final_pct = steps[-1]["budget_pct"] if steps else (0 if model_limit else None)
        if final_pct is None:
            pressure = "unknown"
        elif final_pct > 90:
            pressure = "critical"
        elif final_pct > 75:
            pressure = "high"
        elif final_pct > 50:
            pressure = "medium"
        else:
            pressure = "low"

        return {
            "span_id": span_id,
            "model": model,
            "model_limit": model_limit,  # None: the model's window is not known
            "total_steps": len(steps),
            "total_raw": cumulative_raw,
            "total_compressed": cumulative_compressed,
            "total_tokens": cumulative_compressed,
            "tokens_saved": cumulative_raw - cumulative_compressed,
            "compression_ratio": round(cumulative_raw / cumulative_compressed, 3) if cumulative_compressed else None,
            "total_savings": cumulative_raw - cumulative_compressed,
            "final_budget_pct": final_pct,
            "pressure": pressure,
            "steps": steps,
        }

    def check_quality_drift(
        self,
        window_minutes: int = 60,
        baseline_hours: int = 24,
        threshold_pct: float = 15.0,
        min_samples: int = 5,
    ) -> list:
        """Compare each agent's recent CBE overall_score average against an
        earlier baseline average, and return one entry per agent whose
        recent average dropped by more than `threshold_pct` from baseline.

        This is the online counterpart to the offline dataset runner's
        regression check — instead of comparing two dataset runs, it
        compares "the last `window_minutes` of real traffic" against "the
        `baseline_hours` before that window", per agent. Mirrors the CBE
        design spec's own §8.2 "Behavior Drift" signal (recent vs. baseline
        average), which was deliberately deferred to a Postgres-side pass
        when the Rust CBE crate was built — this is that pass.

        Returns `[]` if nothing drifted, or if either window has fewer than
        `min_samples` rows for an agent (too little data to call it a trend
        rather than noise).
        """
        with self._pool.connection() as conn:
            rows = conn.execute(
                """
                WITH recent AS (
                    SELECT agent_id, AVG(overall_score) AS avg_score, COUNT(*) AS n
                    FROM cc_cbe_evaluations
                    WHERE timestamp >= NOW() - make_interval(mins => %(window_minutes)s::int)
                      AND overall_score IS NOT NULL AND """ + REAL_EVAL_SQL + """
                    GROUP BY agent_id
                ),
                baseline AS (
                    SELECT agent_id, AVG(overall_score) AS avg_score, COUNT(*) AS n
                    FROM cc_cbe_evaluations
                    WHERE timestamp >= NOW() - make_interval(hours => %(baseline_hours)s)
                      AND timestamp < NOW() - make_interval(mins => %(window_minutes)s)
                      AND overall_score IS NOT NULL AND """ + REAL_EVAL_SQL + """
                    GROUP BY agent_id
                )
                SELECT r.agent_id, r.avg_score, r.n, b.avg_score, b.n
                FROM recent r
                JOIN baseline b ON b.agent_id = r.agent_id
                WHERE r.n >= %(min_samples)s AND b.n >= %(min_samples)s
                """,
                {"window_minutes": window_minutes, "baseline_hours": baseline_hours, "min_samples": min_samples},
            ).fetchall()

        alerts = []
        for agent_id, recent_avg, recent_n, baseline_avg, baseline_n in rows:
            if baseline_avg <= 0:
                continue  # nothing meaningful to compute a % drop against
            delta_pct = round((baseline_avg - recent_avg) / baseline_avg * 100, 2)
            if delta_pct > threshold_pct:
                alerts.append({
                    "agent_id": agent_id,
                    "recent_avg": round(recent_avg, 4),
                    "baseline_avg": round(baseline_avg, 4),
                    "delta_pct": delta_pct,
                    "recent_count": recent_n,
                    "baseline_count": baseline_n,
                    "window_minutes": window_minutes,
                    "baseline_hours": baseline_hours,
                })
        return alerts

    def check_eval_drift(self, **kw) -> list:
        """Drift of JUDGED production scores per (workspace, client, agent, metric) (eval_drift, Rust maths): the second
        alert source beside `check_quality_drift`, which is unchanged. Alerts are written with `record_quality_alert`."""
        from context_compiler import eval_drift
        with self._system_connection() as conn:  # install-wide like record_quality_alert; the periodic check has no request scope
            return eval_drift.check(conn, **kw)

    def record_quality_alert(self, alert: dict) -> bool:
        """Write the alert once per (agent, window) across all replicas: a transaction-scoped advisory lock per agent
        serialises the replicas, and the row is only inserted when this agent has no alert yet inside the last
        `window_minutes`. True when this call wrote the row, False when another replica (or an earlier check in the
        same window) already did. While the drift lasts the alert repeats once per window, not once per replica and
        15-minute check."""
        alert = {"source": "cbe", "client": "", "metric": "", "workspace_id": "", **alert}
        # The CBE key is what it always was; an eval alert is one per workspace, client, agent and metric, and neither
        # source suppresses the other (the NOT EXISTS below also matches source, client, metric and workspace).
        key = ("cc_quality_alert:" + str(alert["agent_id"]) if alert["source"] == "cbe" else
               "cc_quality_alert:%s:%s:%s:%s:%s" % (alert["source"], alert["workspace_id"], alert["client"], alert["agent_id"], alert["metric"]))
        with self._system_connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
            row = conn.execute(
                """
                INSERT INTO cc_quality_alerts (
                    agent_id, recent_avg, baseline_avg, delta_pct,
                    recent_count, baseline_count, window_minutes, baseline_hours,
                    source, client, metric, workspace_id
                )
                SELECT %(agent_id)s::varchar, %(recent_avg)s::real, %(baseline_avg)s::real, %(delta_pct)s::real,
                       %(recent_count)s::int, %(baseline_count)s::int, %(window_minutes)s::int, %(baseline_hours)s::int,
                       %(source)s::text, %(client)s::text, %(metric)s::text, %(workspace_id)s::text
                WHERE NOT EXISTS (
                    SELECT 1 FROM cc_quality_alerts
                    WHERE agent_id = %(agent_id)s::varchar
                      AND source = %(source)s::text AND client = %(client)s::text
                      AND metric = %(metric)s::text AND workspace_id = %(workspace_id)s::text
                      AND timestamp > NOW() - make_interval(mins => %(window_minutes)s)
                )
                RETURNING id
                """,
                alert,
            ).fetchone()
            conn.commit()  # releases the advisory lock
        return row is not None

    def run_stuck_check(self, notify=None) -> dict:
        """One stuck-alert tick (stuck_alerts.run_tick) on the system connection: it reads every workspace's open runs
        and writes each episode under its root's workspace."""
        from context_compiler import stuck_alerts
        with self._system_connection() as conn:
            return stuck_alerts.run_tick(conn, notify=notify)

    @_timeboxed(lambda state, days, runs_filter=None: {"state": state, "days": days, "count": 0, "alerts": [],
                                                       "truncated": False})
    def query_stuck_alerts(self, state: str, days: int, runs_filter: Optional[dict] = None) -> dict:
        """GET /api/alerts/stuck: shared mode keeps the filter's workspace; a filter that resolved no workspace answers
        nothing (never everything)."""
        from context_compiler import stuck_alerts
        f = runs_filter or {}
        ws = f.get("workspace")
        level_set = f.get("workspaces")  # a view level's set (department or org)
        if runs_filter is not None and ws is None and level_set is None and "namespaces" in f:
            return {"state": state, "days": days, "count": 0, "alerts": [], "truncated": False,
                    "note": stuck_alerts.NOTE, "enabled": True, "notify": False}
        with self._pool.connection() as conn:
            self._timebox(conn)
            d = stuck_alerts.list_alerts(conn, state, days, ws, f.get("clients"), workspaces=level_set)
            try:
                eff = stuck_alerts.resolve(stuck_alerts.load_override(conn, ws or stuck_alerts.WS_DEFAULT) or None)
                d["enabled"] = bool((eff.get("effective") or {}).get("enabled", True))
                d["notify"] = bool((eff.get("effective") or {}).get("notify", False))
            except Exception:  # noqa: BLE001 - an old core: the list still answers
                d["enabled"] = stuck_alerts.install_config()["enabled"]
                d["notify"] = False
        for a in d["alerts"]:
            a["client_label"] = client_label(a["client"])
        return d

    def stuck_settings_view(self, workspace_id: str) -> dict:
        """GET /api/alerts/stuck/settings (stuck_alerts.settings_view)."""
        from context_compiler import stuck_alerts
        with self._pool.connection() as conn:
            return stuck_alerts.settings_view(conn, workspace_id)

    @contextlib.contextmanager
    def instance_settings_connection(self):
        """A connection for cc_instance_settings (platform, install-wide rows): never takes the tenant role."""
        with self._system_connection() as conn:
            yield conn

    @contextlib.contextmanager
    def feature_state_connection(self):
        """A connection for cc_feature_state (the admin feature switches: install-wide narrowings and requests that span
        every tenant). Used by the admin-gated /api/features routes only; never takes the tenant role."""
        with self._system_connection() as conn:
            yield conn

    @contextlib.contextmanager
    def compliance_connection(self):
        """A connection for cc_compliance_* (frameworks enabled per scope, scans, attestations; system rows span every tenant).
        Used by the /api/compliance routes only, which decide the caller's scope first; never takes the tenant role."""
        with self._system_connection() as conn:
            yield conn

    @contextlib.contextmanager
    def extension_connection(self):
        """A connection for cc_extensions / cc_extension_state (installs and per-scope enablement span every tenant). Used by the
        admin-gated /api/extensions routes only; never takes the tenant role."""
        with self._system_connection() as conn:
            yield conn

    def instance_settings_load(self) -> dict:
        """The stored instance settings (name -> value) at start-up; creates the table when the proxy has not yet."""
        from context_compiler import instance_settings as _is
        with self.instance_settings_connection() as conn:
            if not self.read_only:
                _is.ensure_schema(conn)
                from context_compiler import provider_keys as _pk
                _pk.ensure_schema(conn)
                conn.commit()
            return _is.load_all(conn)

    def provider_keys_status(self) -> list:
        """GET /api/connect/provider-keys (provider_keys.status): hints and sources, never a key."""
        from context_compiler import provider_keys as _pk
        with self.instance_settings_connection() as conn:
            try:
                return _pk.status(conn)
            finally:
                conn.rollback()

    def provider_keys_proxies(self) -> Optional[list]:
        """GET /api/connect/provider-keys: each live proxy's published stored-key state (scale.read_stored_keys), or
        None when it cannot be read (e.g. the stored_keys column is missing). Words only, never a key."""
        from context_compiler import scale
        with self._system_connection() as conn:
            try:
                return scale.read_stored_keys(conn)
            finally:
                conn.rollback()

    def provider_key_save(self, family: str, raw_key: str, actor: str) -> dict:
        """PUT /api/connect/provider-keys/{family}: seal and store, committed."""
        from context_compiler import provider_keys as _pk
        with self.instance_settings_connection() as conn:
            r = _pk.save(conn, family, raw_key, actor)
            conn.commit()
            return r

    def provider_key_open(self, family: str) -> Optional[str]:
        """POST /api/connect/provider-keys/check without a typed key: the stored key opened (never returned by a route)."""
        from context_compiler import provider_keys as _pk
        with self.instance_settings_connection() as conn:
            try:
                return _pk.stored_key(conn, family)
            finally:
                conn.rollback()

    def provider_key_clear(self, family: str, actor: str) -> dict:
        """DELETE /api/connect/provider-keys/{family}: remove the stored key, committed."""
        from context_compiler import provider_keys as _pk
        with self.instance_settings_connection() as conn:
            r = _pk.clear(conn, family, actor)
            conn.commit()
            return r

    def instance_settings_view(self, env, started) -> dict:
        """GET /api/settings/instance (instance_settings.view)."""
        from context_compiler import instance_settings as _is
        with self.instance_settings_connection() as conn:
            return _is.view(conn, env, started)

    def instance_setting_save(self, name: str, value: str, actor: str) -> dict:
        """PUT /api/settings/instance/{name}: store, commit, then refresh the process snapshot."""
        from context_compiler import instance_settings as _is
        with self.instance_settings_connection() as conn:
            r = _is.save(conn, name, value, actor)
            conn.commit()
            _is.refresh(conn)
            return r

    def instance_setting_clear(self, name: str, actor: str) -> dict:
        """DELETE /api/settings/instance/{name}: remove the stored value, commit, refresh the snapshot."""
        from context_compiler import instance_settings as _is
        with self.instance_settings_connection() as conn:
            r = _is.clear(conn, name, actor)
            conn.commit()
            _is.refresh(conn)
            return r

    def debug_switch_read(self):
        """The stored console switch for debug mode (a JSON record text) or None; reads cc_instance_settings."""
        from context_compiler import debug_switch as _ds
        with self.instance_settings_connection() as conn:
            rec = _ds.read_record(conn)
            conn.rollback()
            return rec

    def debug_switch_save(self, record: dict, actor: str) -> None:
        """PUT /api/debug/setup/switch: store the record Rust planned, committed. The proxy picks it up within seconds."""
        from context_compiler import debug_switch as _ds, instance_settings as _is
        with self.instance_settings_connection() as conn:
            if not self.read_only:
                _is.ensure_schema(conn)
            _ds.write_record(conn, record, actor)
            conn.commit()

    def readiness_settings_view(self, workspace_id: str) -> dict:
        """GET /api/settings/readiness (readiness.config.settings_view)."""
        from context_compiler.readiness import config as rc
        with self._pool.connection() as conn:
            return rc.settings_view(conn, workspace_id)

    def protection_rows(self, workspace_id: str):
        """(org privacy mode, this workspace's protection overrides) from cc_privacy_settings."""
        from context_compiler import privacy_mode as pm, protection_settings as pset
        with self._pool.connection() as conn:
            try:
                return pset.read_rows(conn, workspace_id)
            except Exception:  # table or columns not there yet (a read-only dashboard does not migrate)
                conn.rollback()
                return None, {"privacy_mode": None, "content_storage": None, "debug_logs": None,
                              "updated_at": None, "updated_by": None}

    def protection_save(self, workspace_id: str, override: dict, actor: str) -> None:
        """PUT /api/settings/protection (protection_settings.save), committed."""
        from context_compiler import protection_settings as pset
        with self._pool.connection() as conn:  # the columns come from the start-up migration (the tenant role
            pset.save(conn, workspace_id, override, actor)  # of shared mode may not run DDL)
            conn.commit()

    def eval_judging_view(self, workspace_id: str, privacy_mode, store_content, ceiling: str, can_edit: bool) -> dict:
        """GET /api/settings/evaluation (eval_judging.view)."""
        from context_compiler import eval_judging as ejs
        with self._pool.connection() as conn:
            return ejs.view(conn, workspace_id, environ=os.environ, ceiling=ceiling, privacy_mode=privacy_mode,
                            store_content=store_content, can_edit=can_edit)

    def eval_judging_values(self, workspace_id: str, ceiling: str) -> dict:
        """The resolved judging settings of a workspace (name -> value), for the one-call judge test."""
        from context_compiler import eval_judging as ejs
        with self._pool.connection() as conn:
            return ejs.values_of(ejs.resolve(ejs.load_row(conn, workspace_id)["settings"], os.environ, ceiling))

    def eval_judging_save(self, workspace_id: str, changes: dict, actor: str, privacy_mode, store_content, ceiling: str,
                          dry_run: bool = False) -> dict:
        """PUT /api/settings/evaluation (eval_judging.save), committed; a dry run validates, then rolls back."""
        from context_compiler import eval_judging as ejs
        with self._pool.connection() as conn:
            try:
                r = ejs.save(conn, workspace_id, changes, actor, environ=os.environ, ceiling=ceiling,
                             privacy_mode=privacy_mode, store_content=store_content)
            except Exception:
                conn.rollback()
                raise
            if dry_run:
                conn.rollback()
            else:
                conn.commit()
            return r

    def readiness_settings_save(self, workspace_id: str, override: dict, actor: str) -> dict:
        """PUT /api/settings/readiness (readiness.config.save_override), committed."""
        from context_compiler.readiness import config as rc
        with self._pool.connection() as conn:
            r = rc.save_override(conn, workspace_id, override, actor)
            conn.commit()
            return r

    def stuck_settings_save(self, workspace_id: str, override: dict, actor: str) -> dict:
        """PUT /api/alerts/stuck/settings (stuck_alerts.save_override), committed."""
        from context_compiler import stuck_alerts
        with self._pool.connection() as conn:
            r = stuck_alerts.save_override(conn, workspace_id, override, actor)
            conn.commit()
            return r

    def query_quality_alerts(self, limit: int = 50, since=None) -> list:
        """Drift alerts, newest first; `since` (a datetime) keeps only the alerts raised at or after it (the
        Evaluation page passes its selected range)."""
        # cc_quality_alerts is a platform table (no row level security): the listing is scoped here. A judged-score (eval)
        # alert belongs to one workspace and is shown only to that workspace (or to an org-wide view, with its workspace
        # named); CBE alerts are agent-level and unchanged.
        from context_compiler.dashboard import scope as _scope_mod
        wf = _scope_mod.workspace_filter()
        level_set = wf.get("workspaces") if wf is not None else None  # a view level's set (department or org)
        only_ws = None if wf is None or wf.get("org_wide") or level_set is not None else (wf.get("workspace") or "")
        # a department's or the org's set: the judged-score alerts of exactly those workspaces; the agent-level (CBE)
        # alerts carry no workspace, so they are shown at the organization level only, never under a department
        placed = None if level_set is None else [str(w) for w in level_set]
        org_level = level_set is not None and bool(wf.get("org_wide"))
        with self._system_connection() as conn:
            rows = conn.execute(
                """
                SELECT agent_id, timestamp, recent_avg, baseline_avg, delta_pct,
                       recent_count, baseline_count, window_minutes, baseline_hours,
                       source, client, metric, workspace_id
                FROM cc_quality_alerts
                WHERE (%s::timestamptz IS NULL OR timestamp >= %s::timestamptz)
                  AND (%s::text IS NULL OR source <> 'eval' OR workspace_id = %s::text)
                  AND (%s::text[] IS NULL OR (source = 'eval' AND workspace_id = ANY(%s::text[])) OR (%s AND source <> 'eval'))
                ORDER BY timestamp DESC
                LIMIT %s
                """,
                (since, since, only_ws, only_ws, placed, placed, org_level, limit),
            ).fetchall()
        return [
            {
                "agent_id": r[0], "timestamp": r[1].isoformat(),
                "recent_avg": r[2], "baseline_avg": r[3], "delta_pct": r[4],
                "recent_count": r[5], "baseline_count": r[6],
                "window_minutes": r[7], "baseline_hours": r[8],
                "source": r[9], "client": r[10], "metric": r[11], "workspace_id": r[12],
            }
            for r in rows
        ]

    def query_data_handled(self, days: int, offset: int = 0) -> dict:
        """Counts for the Data handled strip over the last `days` days: requests with personal data / secrets found
        (and how each was handled: redacted, blocked, or passed), stored content protected (redacted / tokenized /
        restorable), vault tokens held and restores done (audit rows). Only what the tables record."""
        with self._pool.connection() as conn:
            t = conn.execute("""
                SELECT COUNT(*),
                    COUNT(*) FILTER (WHERE pii_count > 0),
                    COUNT(*) FILTER (WHERE pii_count > 0 AND pii_redacted),
                    COUNT(*) FILTER (WHERE pii_count > 0 AND blocked),
                    COUNT(*) FILTER (WHERE pii_count > 0 AND NOT pii_redacted AND NOT blocked),
                    COUNT(*) FILTER (WHERE secrets_count > 0),
                    COUNT(*) FILTER (WHERE secrets_count > 0 AND blocked),
                    COALESCE(SUM(pii_count), 0), COALESCE(SUM(secrets_count), 0)
                FROM cc_telemetry WHERE timestamp >= NOW() - make_interval(days => %s)
                  AND timestamp < NOW() - make_interval(days => %s)""", (days + offset, offset)).fetchone()
            c = conn.execute("""
                SELECT COUNT(*) FILTER (WHERE protection = 'redacted'),
                       COUNT(*) FILTER (WHERE protection = 'tokenized'),
                       COUNT(*) FILTER (WHERE protection = 'tokenized' AND restorable)
                FROM cc_content WHERE created_at >= NOW() - make_interval(days => %s)
                  AND created_at < NOW() - make_interval(days => %s)""", (days + offset, offset)).fetchone()
            v = conn.execute("SELECT COUNT(*) FROM cc_pii_vault").fetchone()
        # cc_audit_log is append-only for the tenant role (rls.py global_append: INSERT, no SELECT), so this one count
        # reads on the system connection as query_audit does; the caller has passed the org-wide view check.
        with self._system_connection() as sconn:
            r = sconn.execute("""SELECT COUNT(*) FROM cc_audit_log WHERE action = 'restore_content'
                                 AND timestamp >= NOW() - make_interval(days => %s)
                                 AND timestamp < NOW() - make_interval(days => %s)""", (days + offset, offset)).fetchone()
        n = lambda x: int(x or 0)  # noqa: E731
        return {"days": days, "requests": n(t[0]),
                "personal_data": {"requests": n(t[1]), "detections": n(t[7]), "redacted": n(t[2]),
                                  "blocked": n(t[3]), "passed": n(t[4])},
                "secret": {"requests": n(t[5]), "detections": n(t[8]), "blocked": n(t[6])},
                "stored": {"redacted": n(c[0]), "tokenized": n(c[1]), "restorable": n(c[2])},
                "vault_tokens": n(v[0]), "restored": n(r[0])}

    def query_safety(self, run_ids: Optional[list] = None, runs_filter: Optional[dict] = None) -> dict:
        """PII and guardrail summary. `run_ids` (a resolved scope): the lifetime of those runs, from the rows that carry
        one of those run ids (rows with no run id cannot be placed and are not counted), plus `scope`: the runs behind
        the figures. `runs_filter` (a view level's run set, department or org): the last 24 hours of the rows placed in
        the runs of that set (rows with no run id cannot be placed and are not counted). None: the last 24 hours
        overall, SQL unchanged."""
        if run_ids is not None:
            return self._safety_of_runs(run_ids)
        if runs_filter is not None:
            return self._safety_of_set(runs_filter)
        with self._pool.connection() as conn:
            row = conn.execute("""
                SELECT
                    COALESCE(SUM(pii_count), 0) as total_pii,
                    COALESCE(SUM(secrets_count), 0) as total_secrets,
                    COUNT(*) FILTER (WHERE blocked = true) as blocks,
                    COUNT(*) FILTER (WHERE guardrail_triggered = true) as guardrail_count
                FROM cc_telemetry
                WHERE timestamp >= NOW() - INTERVAL '24 hours'
            """).fetchone()
            # The dashboard widgets (SecurityWidget, FinSecOps, Security page)
            # all do `safety.guardrail_events.filter(e => e.action === ...)` —
            # they need the actual event records, not a count. Returning the
            # COUNT(*) under this key (as before) made `guardrail_events`
            # sometimes a truthy number, which crashed `.filter()` with
            # "N.filter is not a function" whenever the count was non-zero.
            events = conn.execute("""
                SELECT rule_name, action_taken, source_type, source_name, timestamp
                FROM cc_guardrail_events
                WHERE timestamp >= NOW() - INTERVAL '24 hours'
                ORDER BY timestamp DESC
                LIMIT 200
            """).fetchall()
        return {
            "total_pii": row[0],
            "total_secrets": row[1],
            "blocks": row[2],
            "guardrail_count": row[3],
            "guardrail_events": [
                {
                    "rule_name": e[0],
                    "action": e[1],
                    "source_type": e[2],
                    "source_name": e[3],
                    "timestamp": e[4].isoformat() if e[4] else None,
                }
                for e in events
            ],
        }


    def _safety_of_set(self, runs_filter: dict) -> dict:
        """query_safety over a department's or the org's run set: the same four figures and the same event list, from the
        rows whose run is in the set (catalog_store.run_set_clause)."""
        from context_compiler.catalog_store import run_set_clause
        clause, p = run_set_clause(runs_filter)
        with self._pool.connection() as conn:
            row = conn.execute("""SELECT COALESCE(SUM(pii_count), 0), COALESCE(SUM(secrets_count), 0),
                       COUNT(*) FILTER (WHERE blocked = true), COUNT(*) FILTER (WHERE guardrail_triggered = true)
                FROM cc_telemetry WHERE timestamp >= NOW() - INTERVAL '24 hours'""" + clause, p).fetchone()
            events = conn.execute("""SELECT rule_name, action_taken, source_type, source_name, timestamp
                FROM cc_guardrail_events WHERE timestamp >= NOW() - INTERVAL '24 hours'""" + clause +
                                  " ORDER BY timestamp DESC LIMIT 200", p).fetchall()
        return {"total_pii": row[0], "total_secrets": row[1], "blocks": row[2], "guardrail_count": row[3],
                "guardrail_events": [{"rule_name": e[0], "action": e[1], "source_type": e[2], "source_name": e[3],
                                      "timestamp": e[4].isoformat() if e[4] else None} for e in events],
                "note": "Rows with no run id cannot be placed in a workspace and are not counted at this level."}

    def _safety_of_runs(self, run_ids: list) -> dict:
        p = {"ids": list(run_ids)}
        with self._pool.connection() as conn:
            tot = conn.execute(SAFETY_SCOPE_TOTAL_SQL, p).fetchone()
            by_run = conn.execute(SAFETY_SCOPE_RUNS_SQL, p).fetchall()
            events = conn.execute(SAFETY_SCOPE_EVENTS_SQL, p).fetchall()
        return {
            "total_pii": int(tot[0]), "total_secrets": int(tot[1]), "blocks": int(tot[2]), "guardrail_count": int(tot[3]),
            "guardrail_events": [{"rule_name": e[0], "action": e[1], "source_type": e[2], "source_name": e[3],
                                  "timestamp": e[4].isoformat() if e[4] else None, "run_id": str(e[5])} for e in events],
            "scope": {"lifetime": True, "runs_in_scope": len(run_ids), "runs_with_rows": int(tot[4]),
                      "runs": [{"run_id": str(r[0]), "pii": int(r[1]), "secrets": int(r[2]), "blocks": int(r[3]),
                                "guardrails": int(r[4])} for r in by_run]},
        }

    def query_moderation(self, run_ids: Optional[list] = None) -> dict:
        if run_ids is not None:
            with self._pool.connection() as conn:
                row = conn.execute(MODERATION_SCOPE_SQL, {"ids": list(run_ids)}).fetchone()
            return {"total_scanned": int(row[0]), "total_blocked": int(row[1]),
                    "avg_safety_score": round(float(row[2]), 3), "categories": MODERATION_CATEGORIES,
                    "scope": {"lifetime": True, "runs_in_scope": len(run_ids), "runs_with_rows": int(row[3])}}
        with self._pool.connection() as conn:
            row = conn.execute("""
                SELECT COUNT(*) as total,
                       COUNT(*) FILTER (WHERE blocked = true) as blocked,
                       COALESCE(AVG(quality_score), 1.0) as avg_quality
                FROM cc_telemetry
                WHERE timestamp >= NOW() - INTERVAL '24 hours'
            """).fetchone()
        return {
            "total_scanned": int(row[0]),
            "total_blocked": int(row[1]),
            "avg_safety_score": round(float(row[2]), 3),
            "categories": MODERATION_CATEGORIES,
        }

    def purge_old_data(self, retention_days: int = 30) -> dict:
        from context_compiler.metrics.postgres import purge_old_rows
        with self._system_connection() as conn:
            return purge_old_rows(conn, retention_days)

    def log_audit(self, action: str, resource_id: str, ip_address: str, user_agent: str, *, actor: str,
                  detail: str = "") -> None:
        """One audit row. `actor` is required: the signed-in user, api-key, push-token or anonymous. The legacy
        `username` column gets the same value so older readers see it."""
        from context_compiler import audit_chain
        with self._pool.connection() as conn:
            # hash-chained (audit_chain.py): the row, its hash and the chain head move in this one transaction
            audit_chain.append(conn, action=action, actor=actor or "unknown", resource_id=resource_id or "",
                               ip_address=ip_address or "", user_agent=user_agent or "", detail=detail or "")
            conn.commit()

    def query_dataplane(self) -> dict:
        """Account › Data plane: the replicas (platform tables cc_dataplane_replicas / cc_dataplane_replica_state)."""
        from context_compiler import workspace_store
        with self._system_connection() as conn:
            out = workspace_store.dataplane_replicas(conn)
            conn.rollback()
        return out

    def query_audit(self, limit: int, orgs: Optional[list] = None, resources: Optional[list] = None) -> list:
        """Recent audit rows. `orgs` None: every row; else only rows whose org is in the list (the caller's orgs; an
        empty list reads nothing). In shared mode this runs under the request's tenant role, whose policy applies the
        same rule again (rls.audit_org_filter)."""
        sql = ("SELECT id, timestamp, action, resource_id, ip_address, user_agent, detail, actor "
               "FROM cc_audit_log{} ORDER BY timestamp DESC LIMIT %s")
        with self._pool.connection() as conn:
            if orgs is None:
                rows = conn.execute(sql.format(""), (limit,)).fetchall()
            elif resources is None:
                rows = conn.execute(sql.format(" WHERE org_id = ANY(%s)"), (list(orgs), limit)).fetchall()
            else:  # a department auditor (D-E1b): only rows about its departments, workspaces and applications
                rows = conn.execute(sql.format(" WHERE org_id = ANY(%s) AND resource_id = ANY(%s)"),
                                    (list(orgs), list(resources), limit)).fetchall()
            conn.rollback()
        return [
            {
                "id": r[0],
                "timestamp": r[1].isoformat(),
                "action": r[2],
                "resource_id": r[3] or "",
                "ip_address": r[4] or "",
                "user_agent": r[5] or "",
                "detail": r[6] or "",
                "actor": r[7] or "unknown",
            }
            for r in rows
        ]

    #: The cc_audit_log actions that are sign-in events: success, failure, rate-limit lockout, SSO and break-glass.
    SIGNIN_ACTIONS = ("login", "login_failed", "login_rate_limited", "password_login_refused_sso", "break_glass_login",
                      "sso_login", "sso_failed", "mfa_success", "mfa_failed", "mfa_lockout")

    def query_signins(self, limit: int, orgs: Optional[list] = None) -> list:
        """Sign-in events from cc_audit_log, newest first, in the shape of the in-memory log ({timestamp (epoch s),
        username, action, resource, detail, ip}). `orgs` as `query_audit`. Content-free: the attempted user name,
        address, outcome and reason code, never a password or code. Raises on a database failure (the caller falls
        back to the in-memory buffer)."""
        sql = ("SELECT timestamp, actor, action, resource_id, ip_address, detail FROM cc_audit_log "
               "WHERE action = ANY(%s){} ORDER BY timestamp DESC LIMIT %s")
        with self._pool.connection() as conn:
            if orgs is None:
                rows = conn.execute(sql.format(""), (list(self.SIGNIN_ACTIONS), limit)).fetchall()
            else:
                rows = conn.execute(sql.format(" AND org_id = ANY(%s)"),
                                    (list(self.SIGNIN_ACTIONS), list(orgs), limit)).fetchall()
            conn.rollback()
        out = []
        for ts, actor, action, resource, ip, detail in rows:
            who = actor or "unknown"
            if who in ("anonymous", "unknown") and (detail or "").startswith("username="):
                who = (detail or "")[len("username="):].split(";")[0] or who
            out.append({"timestamp": ts.timestamp(), "username": who, "action": action, "resource": resource or "",
                        "detail": detail or "", "ip": ip or ""})
        return out

# ── Cost tracking ──────────────────────────────────────────────

    @staticmethod
    def _llm_usage_scope(hours: int, span_id: str | None, since=None):
        """(CTE prefix, WHERE clause, params) selecting cc_llm_usage rows.

        With span_id: the whole tree the span belongs to, ignoring the window.
        Usage is recorded on run spans, but Agent Run may have a single tool
        step selected, so walk up to the top of the tree first. Returns None
        for an invalid span_id.
        """
        import uuid as _uuid
        params = {"h": hours, "s": None}
        if not span_id and since is not None:
            # An exact window start (the Overview tiles) instead of whole hours before now.
            params["since"] = since
            return "", "created_at >= %(since)s", params
        if not span_id:
            return "", "created_at >= NOW() - make_interval(hours => %(h)s)", params
        try:
            params["s"] = str(_uuid.UUID(span_id))
        except ValueError:
            return None
        scope = """WITH RECURSIVE up AS (
                SELECT %(s)s::uuid AS span_id, (SELECT parent_span_id FROM cc_spans WHERE span_id = %(s)s::uuid LIMIT 1) AS parent
                UNION SELECT p.span_id, p.parent_span_id FROM cc_spans p JOIN up ON p.span_id = up.parent),
              root AS (SELECT span_id FROM up WHERE parent IS NULL LIMIT 1),
              tree AS (
                SELECT span_id FROM root
                UNION SELECT c.span_id FROM cc_spans c JOIN tree t ON c.parent_span_id = t.span_id)
            """
        return scope, "span_id IN (SELECT span_id FROM tree)", params

    @staticmethod
    def _run_prompt_fields(conn, run_ids: list) -> dict:
        """{span_id: {prompt_min_score, prompt_scores, ask_first_action}}: per-kind scores (see
        run_prompt_scores), the worst of them, and the latest ask-first action."""
        if not run_ids:
            return {}
        prompt_rows = conn.execute("""
            SELECT u.span_id, u.kind, s.hash, s.score FROM cc_prompt_usage u
            JOIN cc_prompt_scores s ON s.hash = u.hash
            WHERE u.span_id = ANY(%(ids)s::uuid[]) AND s.score IS NOT NULL""", {"ids": run_ids}).fetchall()
        ask_rows = conn.execute("""
            SELECT DISTINCT ON (span_id) span_id, action FROM cc_ask_first_events
            WHERE span_id = ANY(%(ids)s::uuid[]) ORDER BY span_id, created_at DESC""", {"ids": run_ids}).fetchall()
        scored = run_prompt_scores(prompt_rows)
        ask_action = {str(sid): a for sid, a in ask_rows}
        from context_compiler.readiness import views as _rv
        ready = _rv.run_chips(conn, run_ids)  # task readiness R5: the Runs chip (empty before the table exists)
        return {sid: {**scored.get(sid, NO_PROMPT_FIELDS), "ask_first_action": ask_action.get(sid),
                      "readiness": ready.get(sid)}
                for sid in set(scored) | set(ask_action) | set(ready)}

    def run_prompt_fields(self, run_ids: list) -> dict:
        with self._pool.connection() as conn:
            return self._run_prompt_fields(conn, [str(i) for i in run_ids])

    def query_prompt_scores(self, span_id: str) -> dict:
        """Latest version of each prompt kind used in the span's tree, with scores and ask-first events."""
        s = self._llm_usage_scope(0, span_id)
        if s is None:
            return {"prompts": {}, "ask_first": []}
        scope, _where, params = s
        in_tree = "SELECT span_id FROM tree"
        with self._pool.connection() as conn:
            rows = conn.execute(scope + f"""
                SELECT DISTINCT ON (u.kind) u.kind, u.hash, v.tokens, LEFT(v.text, 300),
                       (SELECT COUNT(DISTINCT u2.hash) FROM cc_prompt_usage u2
                        WHERE u2.kind = u.kind AND u2.span_id IN ({in_tree}))
                FROM cc_prompt_usage u JOIN cc_prompt_versions v ON v.hash = u.hash
                WHERE u.span_id IN ({in_tree})
                ORDER BY u.kind, u.last_used DESC""", params).fetchall()
            hashes = [r[1] for r in rows]
            scores = conn.execute("SELECT hash, dimension, score, findings FROM cc_prompt_scores WHERE hash = ANY(%s)",
                                  (hashes,)).fetchall() if hashes else []
            asks = conn.execute(scope + f"""
                SELECT created_at, mode, action, p_ambiguous, clarity, questions FROM cc_ask_first_events
                WHERE span_id IN ({in_tree}) ORDER BY created_at""", params).fetchall()
        return _prompt_payload(rows, scores, asks)

    @staticmethod
    def _spend_run_set(runs_filter: Optional[dict], col: str):
        """(SQL, params) keeping the rows whose run (`col`) is in the caller's workspace run set (a root run of the set
        or one of its subagents); ("TRUE", {}) without a workspace filter (local mode: every row). Shared mode leaves
        out rows with no run: they belong to no workspace (Decision 24)."""
        if runs_filter is None or ("workspace" not in runs_filter and "namespaces" not in runs_filter):
            return "TRUE", {}
        from context_compiler.catalog_store import RUN_SET_SQL
        return f"{col} IN {_run_family_sql(RUN_SET_SQL)}", _run_set(runs_filter)

    def query_readiness_summary(self, hours: int = 24, runs_filter: Optional[dict] = None) -> dict:
        """GET /api/readiness/summary (readiness.views.summary) over the caller's run set."""
        from context_compiler.readiness import views as _rv
        rs, rp = self._spend_run_set(runs_filter, "run_id")
        with self._pool.connection() as conn:
            return _rv.summary(conn, hours, rs, rp)

    def query_ask_first(self, hours: int = 24, runs_filter: Optional[dict] = None) -> dict:
        ev_rs, rp = self._spend_run_set(runs_filter, "run_id")
        u_rs = self._spend_run_set(runs_filter, "u.run_id")[0]
        with self._pool.connection() as conn:
            # One row per (event, model): each model's calls are priced at that model's prices.
            rows = conn.execute(f"""
                WITH ev AS (
                    SELECT id, created_at, span_id, mode, action, p_ambiguous, clarity, questions
                    FROM cc_ask_first_events WHERE created_at >= NOW() - make_interval(hours => %(h)s) AND {ev_rs}
                    ORDER BY created_at DESC LIMIT 500)
                SELECT e.id, e.created_at, e.span_id, e.mode, e.action, e.p_ambiguous, e.clarity, e.questions,
                       u.model, COUNT(u.id), COALESCE(SUM(u.input_tokens), 0), COALESCE(SUM(u.output_tokens), 0),
                       COALESCE(SUM(u.cache_read_tokens), 0), COALESCE(SUM(u.cache_write_tokens), 0),
                       COALESCE(SUM(u.cache_write_1h_tokens), 0)
                FROM ev e LEFT JOIN cc_llm_usage u ON u.span_id = e.span_id AND {u_rs}
                GROUP BY e.id, e.created_at, e.span_id, e.mode, e.action, e.p_ambiguous, e.clarity, e.questions, u.model
                ORDER BY e.created_at DESC, e.id""", {"h": hours, **rp}).fetchall()
        return ask_first_payload(rows)

    def query_span_context(self, span_id: str) -> dict:
        """The classic span view (span_context): the span's distinct pieces grouped in SQL, and its context fill."""
        with self._pool.connection() as conn:
            rows = conn.execute(SPAN_CONTEXT_PIECES_SQL, {"s": span_id, "limit": SPAN_CONTEXT_LIMIT}).fetchall()
        return span_context(rows, self.query_llm_context(span_id))

    def query_llm_context(self, span_id: str, by_run: bool = False) -> dict | None:
        """llm_usage.context_fill of the latest LLM call in the span's tree (by_run: of the run `span_id`
        itself, not its subagents, whose contexts are separate), or None without one."""
        from context_compiler.llm_usage import context_fill
        cols = "SELECT model, input_tokens, cache_read_tokens, cache_write_tokens, created_at FROM cc_llm_usage"
        if by_run:
            sql, params = cols + " WHERE run_id = %(r)s::uuid ORDER BY created_at DESC LIMIT 1", {"r": span_id}
        else:
            s = self._llm_usage_scope(0, span_id)
            if s is None:
                return None
            scope, where, params = s
            sql = scope + f"{cols} WHERE {where} ORDER BY created_at DESC LIMIT 1"
        with self._pool.connection() as conn:
            row = conn.execute(sql, params).fetchone()
        if not row:
            return None
        return {**context_fill(row[0] or "", row[1], row[2], row[3]), "at": row[4].isoformat() if row[4] else None}

    #: Output-speed sample: measured calls of the last SPEED_DAYS days, at most SPEED_CAP per model, and the floor
    #: below which the model family's default speed is used instead of the median (Rust `median_speed`).
    SPEED_DAYS, SPEED_CAP, SPEED_MIN_N = 7, 500, 20
    #: A row whose times the proxy measured on the stream (Task 6 columns filled, basis 'measured').
    _MEASURED = ("output_timing_basis = 'measured' AND thinking_ms IS NOT NULL AND answer_ms IS NOT NULL "
                 "AND tool_request_ms IS NOT NULL")

    def _model_speeds(self, conn, models, clients: Optional[list] = None, runs_filter: Optional[dict] = None) -> dict:
        """{model: (median measured output tokens/s or None, valid samples)}: the speed is a property of the MODEL
        over the timed calls of the last SPEED_DAYS days (one grouped query, the newest SPEED_CAP per model), narrowed
        only by the client filter (`clients`: those clients' calls only, so a client is never estimated with another
        client's speed); the span, run and window scope of the read are ignored. Timed = output_timing_basis
        'measured' with the three times filled; a row with output_timing_basis NULL (an older writer) is unmeasured
        even if the time columns are filled. Relay rows are left out (spend.NOT_RELAY, as in every spend figure: a
        relay is the same generation as its outer call). gen_ms = thinking_ms + answer_ms + tool_request_ms, the
        streamed generation time; time to first token is not recorded on cc_llm_usage, and latency_ms would include
        it and the queueing before it. Bias: the per-block first-to-last delta drops each block's first token and the
        gaps between blocks, so a measured speed reads slightly high (estimates slightly short). None (below
        SPEED_MIN_N samples) = the model family's default, applied in Rust from the model id."""
        import json
        from context_compiler import spend as sp
        fn = _core_fn("median_speed")
        models = sorted(set(models))
        if fn is None or not models:
            return {}
        cs, params = "TRUE", {"models": models, "days": self.SPEED_DAYS, "cap": self.SPEED_CAP}
        if clients is not None:
            cs, cp = client_sql(clients, "m.run_id")
            params.update(cp)
        rs, rp = self._spend_run_set(runs_filter, "m.run_id")  # shared mode: the caller's run set only (Decision 24)
        if rp:
            cs = f"{cs} AND {rs}"
            params.update(rp)
        rows = conn.execute(f"""SELECT model, output_tokens, gen_ms FROM (
                SELECT m.model, m.output_tokens, (m.thinking_ms + m.answer_ms + m.tool_request_ms) AS gen_ms,
                       row_number() OVER (PARTITION BY m.model ORDER BY m.created_at DESC) AS rn
                FROM cc_llm_usage m
                WHERE m.created_at >= NOW() - make_interval(days => %(days)s) AND m.model = ANY(%(models)s::text[])
                  AND m.output_timing_basis = 'measured' AND m.thinking_ms IS NOT NULL AND m.answer_ms IS NOT NULL
                  AND m.tool_request_ms IS NOT NULL AND m.output_tokens > 0
                  AND (m.thinking_ms + m.answer_ms + m.tool_request_ms) > 0 AND {sp.NOT_RELAY} AND {cs}) x
            WHERE rn <= %(cap)s""", params).fetchall()
        by: dict = {}
        for model, out, gen in rows:
            by.setdefault(model or "", []).append([int(out), float(gen or 0)])
        return {m: (fn(json.dumps(by.get(m, [])), self.SPEED_MIN_N), len(by.get(m, []))) for m in models}

    @staticmethod
    def _speed_fields(speed) -> dict:
        """The speed provenance shown with every estimate: 'measured_median' with the samples used, or 'default'
        (the model family's default speed) with 0."""
        v, n = speed if speed else (None, 0)
        return {"speed_basis": "default", "speed_samples": 0} if v is None else \
            {"speed_basis": "measured_median", "speed_samples": int(n)}

    @staticmethod
    def _timing_rows(items) -> Optional[list]:
        """Rust `output_timing` over `items` [(model, measured triple | None, split triple | None, tokens_per_s)];
        None on a core without it (an old build), so callers leave the field out rather than fail. A None speed is
        the model family's default, chosen in Rust from the model id."""
        import json
        fn = _core_fn("output_timing")
        if fn is None:
            return None
        rows = [{"model": m or "", "tokens_per_s": v,
                 "measured": None if me is None else dict(zip(("thinking_ms", "answer_ms", "tool_request_ms"), me)),
                 "split": None if sp is None else dict(zip(("thinking", "text", "tool"), sp))}
                for m, me, sp, v in items]
        out = json.loads(fn(json.dumps(rows)))
        if len(out) != len(rows):
            raise ValueError("output_timing returned %d rows for %d" % (len(out), len(rows)))
        return out

    @staticmethod
    def _timing_inputs(th_ms, an_ms, tr_ms, tbasis, th, tx, tl, sbasis):
        """(measured triple | None, split triple | None) of a stored row: measured only when the proxy stored the
        three times with basis 'measured'; a split only when one was recorded (basis other than '' / 'none')."""
        me = ((int(th_ms), int(an_ms), int(tr_ms)) if tbasis == "measured" and None not in (th_ms, an_ms, tr_ms)
              else None)
        sp = None if (sbasis or "none") == "none" else (int(th or 0), int(tx or 0), int(tl or 0))
        return me, sp

    def query_llm_calls(self, span_id: str, limit: int = 500, clients: Optional[list] = None,
                        runs_filter: Optional[dict] = None) -> dict:
        """Each LLM call in the span's tree with its prompt-cache split and cost."""
        from context_compiler.cost_tracker import get_pricing
        from context_compiler.llm_usage import cost_of, cache_write_prices
        s = self._llm_usage_scope(0, span_id)
        if s is None:
            return {"calls": [], "pricing": {}}
        scope, where, params = s
        params["lim"] = limit
        from context_compiler.llm_usage import cache_health, miss_cause
        from context_compiler import spend as sp
        tree = "SELECT span_id FROM tree"
        pre = (f"(u.span_id IN ({tree}) OR u.run_id IN (SELECT w.run_id FROM cc_llm_usage w "
               f"WHERE w.span_id IN ({tree}) AND w.run_id IS NOT NULL))")
        if clients is not None:
            cs, cp = client_sql(clients, "u.run_id")
            pre, params = f"{pre} AND {cs}", {**params, **cp}
        rs, rp = self._spend_run_set(runs_filter, "u.run_id")  # shared mode: no foreign run's call (Decision 24)
        if rp:
            pre, params = f"{pre} AND {rs}", {**params, **rp}
        with self._pool.connection() as conn:
            rows = conn.execute(sp.flagged_cte(pre, scope) + f"""
                SELECT m.created_at, m.model, m.inp, m.cr, m.cw, m.out, m.cw1h, m.miss,
                       x.thinking_ms, x.answer_ms, x.tool_request_ms, x.output_timing_basis,
                       x.thinking_tokens, x.text_tokens, x.tool_tokens, x.output_split_basis
                FROM m JOIN cc_llm_usage x ON x.id = m.id
                WHERE m.span_id IN ({tree}) ORDER BY m.created_at, m.id LIMIT %(lim)s""", params).fetchall()
            restarts = self._proxy_restarts(conn, rows)
            timing = None
            try:  # thinking time per call; fails open (an old core or a bad result: no output_timing field)
                if _core_fn("output_timing") is not None and rows:
                    speeds = self._model_speeds(conn, [r[1] or "" for r in rows], clients, runs_filter)
                    timing = self._timing_rows(
                        [(r[1], *self._timing_inputs(*r[8:16]), (speeds.get(r[1] or "") or (None, 0))[0])
                         for r in rows])
                    for r, t in zip(rows, timing or []):
                        t.update(self._speed_fields(speeds.get(r[1] or "")))
            except Exception as e:
                logger.warning("output_timing skipped: %s", type(e).__name__)
                timing = None
            rows = [r[:8] for r in rows]
        from context_compiler.llm_usage import _cause, cache_ttl, wrote_1h
        calls, raws, pricing, prev, uses_1h = [], [], {}, {}, False
        for i, (ts, model, inp, cr, cw, out, cw1h, miss) in enumerate(rows):
            raw = {"time": ts, "model": model, "input_tokens": inp, "cache_read_tokens": cr,
                   "cache_write_tokens": cw, "cache_write_1h_tokens": cw1h, "output_tokens": out, "miss": bool(miss)}
            raws.append(raw)
            # The miss is the one rule's (cc_rules::spend); only its cause is worked out here.
            cause = _cause(prev.get(model), raw, restarts, cache_ttl(uses_1h)) if miss else None
            uses_1h = uses_1h or wrote_1h(raw)
            prev[model] = raw
            if model not in pricing:
                p = get_pricing(model)
                w5, w1 = cache_write_prices(model)
                pricing[model] = {"input": p["input"], "cache_read": p["cached_input"],
                                  "cache_write": w5, "cache_write_1h": w1, "output": p["output"]}
            total_in = inp + cr + cw
            calls.append({"n": i + 1, "time": ts.isoformat(), "model": model, "input_tokens": inp,
                          "cache_read_tokens": cr, "cache_write_tokens": cw, "cache_write_1h_tokens": cw1h,
                          "output_tokens": out,
                          "hit_rate": cr / total_in if total_in else 0.0,
                          "miss": bool(miss), "miss_cause": cause,
                          **_cost_or_unpriced(model, inp, out, cr, cw, cw1h),
                          **({} if timing is None else {"output_timing": timing[i]})})
        health = cache_health(raws, restarts)
        return {"calls": calls, "pricing": pricing, "health": health}

    @staticmethod
    def _proxy_restarts(conn, rows, limit: int | None = None) -> list:
        """Proxy start times within the span of these usage rows (from its session spans); the first `limit`."""
        if not rows:
            return []
        sql = """
            SELECT start_time FROM cc_spans WHERE name = 'claude-code-session'
            AND start_time BETWEEN %s - INTERVAL '10 minutes' AND %s"""
        params: tuple = (rows[0][0], rows[-1][0])
        if limit is not None:
            sql += " ORDER BY start_time LIMIT %s"
            params += (int(limit),)
        return [r[0] for r in conn.execute(sql, params).fetchall()]

    def query_cache_health(self, hours: int = 24, runs_filter: Optional[dict] = None) -> dict:
        """Cache health per conversation over the window, worst first."""
        from context_compiler.llm_usage import cache_health
        from context_compiler import spend as sp
        pre = sp.WINDOW_PRE.replace("%(since)s", "NOW() - make_interval(hours => %(h)s)")
        rs, rp = self._spend_run_set(runs_filter, "u.run_id")  # shared mode: the caller's run set (Decision 24)
        if rp:
            pre = f"({pre}) AND {rs}"
        prefix = """WITH RECURSIVE up AS (
                    SELECT u.id, u.span_id AS cur, s.parent_span_id AS parent
                    FROM cc_llm_usage u LEFT JOIN cc_spans s ON s.span_id = u.span_id
                    WHERE u.created_at >= NOW() - make_interval(hours => %(h)s)
                    UNION ALL
                    SELECT up.id, p.span_id, p.parent_span_id FROM up JOIN cc_spans p ON p.span_id = up.parent)"""
        with self._pool.connection() as conn:
            rows = conn.execute(sp.flagged_cte(pre, prefix) + """
                SELECT up.cur AS root, m.created_at, m.model, m.inp, m.cr, m.cw, m.out, m.cw1h, m.miss
                FROM up JOIN m ON m.id = up.id
                WHERE up.parent IS NULL ORDER BY m.created_at, m.id""", {"h": hours, **rp}).fetchall()
            restarts = self._proxy_restarts(conn, [r[1:] for r in rows])
        by_conv = {}
        for root, *rest in rows:
            ts, model, inp, cr, cw, out, cw1h, miss = rest
            by_conv.setdefault(str(root), []).append({"time": ts, "model": model, "input_tokens": inp,
                                                      "cache_read_tokens": cr, "cache_write_tokens": cw,
                                                      "cache_write_1h_tokens": cw1h, "output_tokens": out,
                                                      "miss": bool(miss)})
        out = []
        for root, calls in by_conv.items():
            h = cache_health(calls, restarts)
            out.append({"conversation_id": root, "calls": len(calls), "last_call": calls[-1]["time"].isoformat(), **h})
        out.sort(key=lambda c: (c["status"] != "warning", -c["miss_cost"]))
        return {"hours": hours, "conversations": out, "conversations_total": len(out),
                "misses": sum(c["misses"] for c in out), "miss_cost": sum(c["miss_cost"] for c in out),
                "warnings": sum(c["status"] == "warning" for c in out)}

    @staticmethod
    def _merge_model_stats(models: list, lat_by: dict) -> None:
        """Add the per-model derived figures (Rust `cc_rules::model_stats`) to each entry of `models`. Fails open:
        a core without `model_stats` (an old build) or a bad result leaves the entries as they were."""
        import json
        if not models:
            return
        rows = []
        for m in models:
            n, p50, p95 = lat_by.get(m["model"], (0, None, None))
            rows.append({"model": m["model"], "requests": m["requests"], "cost": m["cost"],
                         "cache_savings": m["cache_savings"], "input_tokens": m["input_tokens"],
                         "output_tokens": m["output_tokens"], "cache_read_tokens": m["cache_read_tokens"],
                         "cache_write_tokens": m["cache_write_tokens"],
                         "unpriced_requests": m["unpriced_requests"],
                         "p50_ms": None if p50 is None else float(p50),
                         "p95_ms": None if p95 is None else float(p95), "timed_requests": n})
        try:
            from context_compiler import _core
            fn = getattr(_core, "model_stats", None)
            if fn is None:
                return
            stats = json.loads(fn(json.dumps(rows)))
            if len(stats) != len(models):
                raise ValueError("model_stats returned %d rows for %d models" % (len(stats), len(models)))
            fields = ("share", "concentrated", "unpriced", "cache_hit_rate", "avg_cost_per_call", "savings_note",
                      "p50_ms", "p95_ms")
            # Build every update before applying any, so a bad result never leaves a half-updated model.
            updates = [{**{k: st[k] for k in fields}, "timed_requests": r["timed_requests"]}
                       for r, st in zip(rows, stats)]
        except Exception as e:
            logger.warning("model_stats skipped: %s", type(e).__name__)
            return
        for m, u in zip(models, updates):
            m.update(u)

    def _model_thinking(self, conn, scope, where, params, clients, runs_filter: Optional[dict] = None) -> dict:
        """{model: {speed_basis, speed_samples[, thinking_ms_total, thinking_basis]}} over the scoped rows: measured times summed as stored, the
        rest estimated per call by Rust `output_timing` at the model's measured median speed (or its family's
        default). thinking_basis is 'measured', 'estimated' or 'mixed'; every model of the scoped rows carries the speed fields,
        and a model with neither measured nor estimated thinking has no thinking_ms_total / thinking_basis. Fails open
        ({} on an old core or any error)."""
        if _core_fn("output_timing") is None:
            return {}
        try:
            rows = conn.execute(scope + f"""SELECT model,
                       COALESCE(SUM(thinking_ms) FILTER (WHERE {self._MEASURED}), 0),
                       COUNT(*) FILTER (WHERE {self._MEASURED}) FROM cc_llm_usage WHERE {where} GROUP BY model""",
                                params).fetchall()
            # Estimated calls grouped by their thinking tokens (each call estimated and rounded as on its own).
            est = conn.execute(scope + f"""SELECT model, thinking_tokens, COUNT(*) FROM cc_llm_usage
                       WHERE ({where}) AND NOT COALESCE(({self._MEASURED}), FALSE)
                       AND COALESCE(output_split_basis, '') NOT IN ('', 'none')
                       AND thinking_tokens > 0 GROUP BY model, thinking_tokens""", params).fetchall()
            speeds = self._model_speeds(conn, [r[0] or "" for r in rows], clients, runs_filter)
            t = self._timing_rows([(r[0], None, (int(r[1]), 0, 0), (speeds.get(r[0] or "") or (None, 0))[0])
                                   for r in est]) if est else []
            out: dict = {}
            for model, ms, n in rows:
                out[model or ""] = self._speed_fields(speeds.get(model or ""))
                if n:
                    out[model or ""].update({"thinking_ms_total": int(ms), "thinking_basis": "measured"})
            for (model, _tok, n), tm in zip(est, t):
                e = out.setdefault(model or "", {})
                if "thinking_basis" not in e:
                    e.update({"thinking_ms_total": 0, "thinking_basis": "estimated"})
                e["thinking_ms_total"] += int(tm["thinking_ms"] or 0) * int(n)
                if e["thinking_basis"] == "measured":
                    e["thinking_basis"] = "mixed"
            return out
        except Exception as e:
            logger.warning("thinking time skipped: %s", type(e).__name__)
            return {}

    def query_llm_usage(self, hours: int = 24, span_id: str | None = None, since=None, run_ids: Optional[list] = None,
                        clients: Optional[list] = None, runs_filter: Optional[dict] = None) -> dict:
        """Totals, per-model breakdown and hourly series of real LLM usage and cost, grouped in SQL and priced by
        context_compiler.spend (the same rules as every run figure).

        With span_id: the whole tree that span belongs to, ignoring the time window. With run_ids (resolved by
        resolve_scope): exactly those runs' rows over their whole life.
        """
        from context_compiler import spend as sp
        s = ("", "run_id = ANY(%(scope_ids)s::uuid[])", {"scope_ids": list(run_ids)}) if run_ids is not None             else self._llm_usage_scope(hours, span_id, since)
        if s is None:
            return {"hours": hours, "totals": {}, "models": [], "hourly": []}
        scope, where, params = s
        if run_ids is not None:
            pre, post, prefix = "u.run_id = ANY(%(scope_ids)s::uuid[])", sp.NOT_RELAY, ""
        elif span_id:
            pre, post, prefix = "u.span_id IN (SELECT span_id FROM tree)", "TRUE", scope
        else:
            if "since" not in params:
                from datetime import datetime, timedelta, timezone
                params["since"] = datetime.now(timezone.utc) - timedelta(hours=hours)
            pre, post, prefix = sp.WINDOW_PRE, sp.WINDOW_POST, ""
        if clients is not None:  # intersected with the window / span / run scope (whole runs, so whole conversations)
            cs, cp = client_sql(clients, "u.run_id")
            pre, params = f"({pre}) AND {cs}", {**params, **cp}
            where = f"({where}) AND " + client_sql(clients, "run_id")[0]
        rs, rp = self._spend_run_set(runs_filter, "u.run_id")  # shared mode: the caller's run set; no-run rows out
        if rp:
            pre, params = f"({pre}) AND {rs}", {**params, **rp}
            where = f"({where}) AND " + self._spend_run_set(runs_filter, "run_id")[0]
        # One grouped scan: per (hour, in a run or not); per model, per hour and the split are sums of it.
        key = ("to_char(date_trunc('hour', m.created_at) AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:00:00+00:00') "
               "|| '|' || CASE WHEN m.run_id IS NULL THEN 'unattributed' ELSE 'runs' END")
        with self._pool.connection() as conn:
            cells = sp.spend(conn, pre, key, params, post=post, prefix=prefix)
            b = conn.execute(scope + f"""SELECT COALESCE(SUM(request_bytes_original), 0),
                       COALESCE(SUM(request_bytes_sent), 0), model FROM cc_llm_usage WHERE {where}
                       GROUP BY model""", params).fetchall()
            lat = conn.execute(scope + f"""SELECT model, COUNT(latency_ms),
                       percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms),
                       percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)
                       FROM cc_llm_usage WHERE {where} AND latency_ms IS NOT NULL
                       GROUP BY model""", params).fetchall()
            thinking = self._model_thinking(conn, scope, where, params, clients, runs_filter)
        lat_by = {(r[0] or ""): (int(r[1] or 0), r[2], r[3]) for r in lat}
        bytes_by = {(r[2] or ""): (int(r[0] or 0), int(r[1] or 0)) for r in b}
        hours_of: dict = {}
        split_of: dict = {}
        for k, v in cells.items():
            hr, part = k.rsplit("|", 1)
            hours_of.setdefault(hr, []).append(v)
            split_of.setdefault(part, []).append(v)
        hourly = {hr: sp.merge(v) for hr, v in hours_of.items()}
        split = {part: sp.merge(v) for part, v in split_of.items()}
        by_model = sp.merge(cells.values())["by_model"]
        keys = ("requests", "billed_requests", "input_tokens", "cache_read_tokens", "cache_write_tokens",
                "cache_write_1h_tokens", "output_tokens", "request_bytes_original", "request_bytes_sent", "cost",
                "cost_without_cache", "cache_savings", "cache_misses", "miss_cost_usd", "unpriced_requests",
                "approx_requests")
        totals = dict.fromkeys(keys, 0)
        models = []
        for model, t in sorted(by_model.items(), key=lambda kv: -kv[1]["requests"]):
            b_orig, b_sent = bytes_by.get(model, (0, 0))
            m = {"model": model, "requests": t["requests"], "billed_requests": t["billed_requests"],
                 "input_tokens": t["input_tokens"], "cache_read_tokens": t["cache_read_tokens"],
                 "cache_write_tokens": t["cache_write_tokens"], "cache_write_1h_tokens": t["cache_write_1h_tokens"],
                 "output_tokens": t["output_tokens"], "request_bytes_original": b_orig, "request_bytes_sent": b_sent,
                 "cost": t["cost_usd"], "cost_without_cache": t["cost_without_cache"],
                 "cache_savings": t["cache_savings"], "cache_misses": t["cache_misses"],
                 "miss_cost_usd": t["miss_cost_usd"], "unpriced_requests": t["unpriced_requests"],
                 "approx_requests": t["approx_requests"], "priced": not t["unpriced_requests"],
                 "cost_approximate": t["approx_requests"] > 0}
            models.append(m)
            for k in keys:
                totals[k] += m[k]
        self._merge_model_stats(models, lat_by)
        for m in models:
            m.update(thinking.get(m["model"], {}))
        totals["cost_approximate"] = totals["approx_requests"] > 0
        all_input = totals["input_tokens"] + totals["cache_read_tokens"] + totals["cache_write_tokens"]
        totals["cache_hit_rate"] = totals["cache_read_tokens"] / all_input if all_input else 0.0
        b = totals["request_bytes_original"]
        totals["cc_request_reduction"] = (b - totals["request_bytes_sent"]) / b if b else 0.0
        series = [{"hour": hr, "cost": t["cost_usd"], "cache_savings": t["cache_savings"],
                   "uncached_input": t["input_tokens"], "cache_read": t["cache_read_tokens"],
                   "cache_write": t["cache_write_tokens"]} for hr, t in sorted(hourly.items())]
        return {"hours": hours, "totals": totals, "models": models, "hourly": series, "split": split}

    def _model_scope(self, clients: Optional[list], runs_filter: Optional[dict], model: Optional[str] = None):
        """(SQL, params) over cc_llm_usage alias `m` for the model analytics reads: relays left out, the client filter, the
        caller's run set (shared mode: no-run rows out, as every spend read) and, for one model, that model."""
        from context_compiler import spend as sp
        parts, params = [sp.NOT_RELAY], {}
        if clients is not None:
            cs, cp = client_sql(clients, "m.run_id")
            parts.append(cs)
            params.update(cp)
        rs, rp = self._spend_run_set(runs_filter, "m.run_id")
        if rp:
            parts.append(rs)
            params.update(rp)
        if model is not None:
            parts.append("m.model = %(model)s")
            params["model"] = model
        return " AND ".join(parts), params

    def _model_spend_cells(self, conn, hours: int, bucket_s: int, since, clients, runs_filter) -> dict:
        """{bucket|client|agent type: Spend} of the window (one scan, priced by the core)."""
        from context_compiler import spend as sp
        from context_compiler.dashboard import model_analytics as ma
        pre, params = sp.WINDOW_PRE, {"since": since}
        if clients is not None:
            cs, cp = client_sql(clients, "u.run_id")
            pre, params = f"({pre}) AND {cs}", {**params, **cp}
        rs, rp = self._spend_run_set(runs_filter, "u.run_id")
        if rp:
            pre, params = f"({pre}) AND {rs}", {**params, **rp}
        return sp.spend(conn, pre, ma.series_key(bucket_s), params, post=sp.WINDOW_POST,
                        join="LEFT JOIN cc_runs r ON r.run_id = m.run_id")

    @_timeboxed(lambda range_id, runs_filter=None: {"range": range_id, "models": [], "totals": {},
                                                    "series": {"top": [], "other": "__other", "points": []}})
    def query_models_summary(self, range_id: str, runs_filter: Optional[dict] = None) -> dict:
        """GET /api/models/summary: one row per model of the window (inside the caller's run set; `runs_filter["clients"]`
        narrows by client) and the per-model spend / calls / p95 latency over time (<= 120 buckets, the top models one by
        one, the rest as "__other"). Counts, costs and times only."""
        import time
        from datetime import datetime, timedelta, timezone
        from context_compiler import cost_tracker
        from context_compiler.dashboard import model_analytics as ma
        from context_compiler.dashboard import series as ser
        hours, _unit = ser.range_spec(range_id)
        clients = (runs_filter or {}).get("clients")
        since = datetime.now(timezone.utc) - timedelta(hours=hours)
        scope, sp_params = self._model_scope(clients, runs_filter)
        bs = ma.BUCKET_S[range_id]
        p = {"since": since, **sp_params}
        with self._pool.connection() as conn:
            self._timebox(conn)  # one connection, one statement timeout over every scan below
            cells = self._model_spend_cells(conn, hours, bs, since, clients, runs_filter)  # the spend engine runs once
            extras = conn.execute(ma.EXTRAS_SQL.format(scope=scope), p).fetchall()
            lat = conn.execute(ma.LATENCY_SERIES_SQL.format(b=ma.bucket_expr(bs), scope=scope), p).fetchall()
            try:
                ttft = conn.execute(ma.TTFT_SQL.format(scope=scope), p).fetchall()
            except Exception as e:  # a read without trace steps (older install): the column stays a dash
                if type(e).__name__ == "QueryCanceled":
                    raise
                ttft = []
            triples = []
            if runs_filter and runs_filter.get("group_floor"):  # the people behind each model: the same rows and filters
                from context_compiler import group_floor_wire as gfw
                cond, extra = gfw.person_cond(conn)
                triples = gfw.collect(conn, "SELECT COALESCE(m.model, ''), " + gfw.DAY_SQL + ", rw.principal_id FROM cc_llm_usage m "
                                      "JOIN cc_runs r ON r.run_id = m.run_id " + gfw.RW_JOIN + " WHERE m.created_at >= %(since)s AND "
                                      + scope + " AND " + cond + " GROUP BY 1, 2, 3", {**p, **extra})
            conn.rollback()
        # the per-model totals come from the same spend cells as the series: the LLM spend panel's own figures
        models, totals = ma.models_from_spend(cells)
        lat_by = {(r[0] or ""): (int(r[17]), r[18], r[19]) for r in extras}
        self._merge_model_stats(models, lat_by)
        rows = ma.merge_extras(models, extras, ttft, cost_tracker.price_known, cost_tracker.context_window)
        totals = {k: totals.get(k) for k in ("requests", "cost", "cost_without_cache", "cache_savings", "cache_hit_rate",
                                             "unpriced_requests", "cost_approximate")}
        totals["models"] = len(rows)
        floor = (runs_filter or {}).get("group_floor")
        if not floor:
            return ma.build_summary(range_id, time.time(), rows, cells, lat, totals)
        return ma.floored_summary(range_id, time.time(), rows, cells, lat, totals, triples, int(floor))

    @_timeboxed(lambda model, range_id, runs_filter=None: {"model": model, "range": range_id, "points": [], "by_client": [],
                                                           "by_agent_type": [], "latency_histogram": [], "tools": {"available": False}})
    def query_model_series(self, model: str, range_id: str, runs_filter: Optional[dict] = None) -> dict:
        """GET /api/models/{model}/series: one model over the window: spend, calls, cache hit and latency per bucket, the
        latency histogram, by client and by agent type, context use against the model's window (when known) and the
        tools it asked for (names and counts only). Counts, costs and times only."""
        import time
        from datetime import datetime, timedelta, timezone
        from context_compiler import cost_tracker
        from context_compiler.dashboard import model_analytics as ma
        from context_compiler.dashboard import series as ser
        hours, _unit = ser.range_spec(range_id)
        clients = (runs_filter or {}).get("clients")
        since = datetime.now(timezone.utc) - timedelta(hours=hours)
        scope, p = self._model_scope(clients, runs_filter, model)
        p = {"since": since, **p}
        all_scope, all_p = self._model_scope(clients, runs_filter)
        bs = ma.BUCKET_S[range_id]
        tools = None
        with self._pool.connection() as conn:
            self._timebox(conn)
            cells = self._model_spend_cells(conn, hours, bs, since, clients, runs_filter)  # all models: the miss rule sees whole conversations
            lat = conn.execute(ma.LATENCY_SERIES_SQL.format(b=ma.bucket_expr(bs), scope=scope), p).fetchall()
            hist = conn.execute(ma.LATENCY_HIST_SQL.format(scope=scope), p).fetchall()
            ctx = conn.execute("SELECT AVG(" + ma._TOTAL_IN + "), percentile_cont(0.95) WITHIN GROUP (ORDER BY " + ma._TOTAL_IN
                               + "), MAX(" + ma._TOTAL_IN + "), COUNT(*) FROM cc_llm_usage m WHERE m.created_at >= %(since)s AND "
                               + scope, p).fetchone()
            if conn.execute("SELECT to_regclass('cc_tool_decisions') IS NOT NULL").fetchone()[0]:
                tools = [(t, n) for t, n in conn.execute(ma.TOOLS_SQL.format(scope=scope), p).fetchall()
                         if _TOOL_NAME_OK.fullmatch(str(t))]
            conn.rollback()
        return ma.build_series(model, range_id, time.time(), cells, lat, hist, ctx, cost_tracker.context_window(model),
                               tools, lambda c: client_label(c) if c else None)

    def query_cost(self) -> dict:
        """AQ compression over the last 24 hours: content before / after AQ (cc_telemetry, AQ's own token
        estimate, not LLM tokens) and the est. $ saved, which is the per-request compression_usd_saved (each
        request's blended input price; the same source as the Overview and the run pages)."""
        with self._pool.connection() as conn:
            row = conn.execute("""
                SELECT
                    COALESCE(SUM(input_tokens), 0) as total_input,
                    COALESCE(SUM(output_tokens), 0) as total_output,
                    COALESCE(SUM(input_tokens - output_tokens), 0) as tokens_saved
                FROM cc_telemetry
                WHERE timestamp >= NOW() - INTERVAL '24 hours'
            """).fetchone()
            comp = conn.execute("""
                SELECT COUNT(*), COALESCE(SUM(usd), 0), COALESCE(SUM(saved), 0) FROM (
                    SELECT request_id, MAX((detail->>'compression_usd_saved')::float8) AS usd,
                           MAX((detail->>'compression_tokens_saved')::bigint) AS saved
                    FROM cc_trace_steps
                    WHERE created_at >= NOW() - INTERVAL '24 hours' AND detail ? 'compression_usd_saved'
                    GROUP BY request_id) x""").fetchone()
        return cost_payload(row, comp)

    # ── Human annotations ──────────────────────────────────────────

    def create_annotation(self, data: dict) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO cc_annotations (span_id, packet_id, rating, note, annotator) "
                "VALUES (%s, %s, %s, %s, %s)",
                (
                    data.get("span_id"),
                    data.get("packet_id"),
                    data.get("rating", "neutral"),
                    data.get("note", ""),
                    data.get("annotator", "anonymous"),
                ),
            )
            conn.commit()

    def query_annotations(self, span_id: str) -> list:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT id, span_id, packet_id, rating, note, annotator, timestamp "
                "FROM cc_annotations WHERE span_id = %s ORDER BY timestamp DESC",
                (span_id,),
            ).fetchall()
        return [
            {
                "id": r[0],
                "span_id": str(r[1]),
                "packet_id": str(r[2]) if r[2] else None,
                "rating": r[3],
                "note": r[4],
                "annotator": r[5],
                "timestamp": r[6].isoformat(),
            }
            for r in rows
        ]

    # ── Session / user grouping ────────────────────────────────────

    def query_sessions(self, limit: int) -> list:
        with self._pool.connection() as conn:
            rows = conn.execute(
                """SELECT session_id,
                    COUNT(DISTINCT span_id) as span_count,
                    COUNT(*) as call_count,
                    COALESCE(SUM(input_tokens - output_tokens), 0) as tokens_saved,
                    COALESCE(AVG(quality_score), 1.0) as avg_quality,
                    MIN(timestamp) as first_seen,
                    MAX(timestamp) as last_seen
                FROM cc_telemetry
                WHERE session_id IS NOT NULL AND session_id != ''
                GROUP BY session_id
                ORDER BY last_seen DESC
                LIMIT %(limit)s""",
                {"limit": limit},
            ).fetchall()
        return [
            {
                "session_id": r[0],
                "span_count": r[1],
                "call_count": r[2],
                "tokens_saved": int(r[3]),
                "avg_quality": round(float(r[4]), 4),
                "first_seen": r[5].isoformat() if r[5] else None,
                "last_seen": r[6].isoformat() if r[6] else None,
            }
            for r in rows
        ]

    def query_users(self, limit: int) -> list:
        with self._pool.connection() as conn:
            rows = conn.execute(
                """SELECT user_id,
                    COUNT(DISTINCT span_id) as span_count,
                    COUNT(*) as call_count,
                    COALESCE(SUM(input_tokens - output_tokens), 0) as tokens_saved,
                    COALESCE(AVG(quality_score), 1.0) as avg_quality,
                    MIN(timestamp) as first_seen,
                    MAX(timestamp) as last_seen
                FROM cc_telemetry
                WHERE user_id IS NOT NULL AND user_id != ''
                GROUP BY user_id
                ORDER BY last_seen DESC
                LIMIT %(limit)s""",
                {"limit": limit},
            ).fetchall()
        return [
            {
                "user_id": r[0],
                "span_count": r[1],
                "call_count": r[2],
                "tokens_saved": int(r[3]),
                "avg_quality": round(float(r[4]), 4),
                "first_seen": r[5].isoformat() if r[5] else None,
                "last_seen": r[6].isoformat() if r[6] else None,
            }
            for r in rows
        ]

    # ── A/B summary ────────────────────────────────────────────────

    def query_ab_summary(self) -> dict:
        with self._pool.connection() as conn:
            # A variant: agent_id NOT ending in /B
            a_row = conn.execute("""
                SELECT COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0), COUNT(*)
                FROM cc_telemetry WHERE agent_id NOT LIKE '%/B' AND timestamp >= NOW() - INTERVAL '24 hours'
            """).fetchone()
            # B variant: agent_id ending in /B
            b_row = conn.execute("""
                SELECT COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0), COUNT(*)
                FROM cc_telemetry WHERE agent_id LIKE '%/B' AND timestamp >= NOW() - INTERVAL '24 hours'
            """).fetchone()
            # Per source breakdown
            rows = conn.execute("""
                SELECT source_type, source_name,
                    SUM(CASE WHEN agent_id NOT LIKE '%/B' THEN output_tokens ELSE 0 END) as a_tokens,
                    SUM(CASE WHEN agent_id LIKE '%/B' THEN output_tokens ELSE 0 END) as b_tokens
                FROM cc_telemetry WHERE timestamp >= NOW() - INTERVAL '24 hours'
                GROUP BY source_type, source_name
                HAVING SUM(CASE WHEN agent_id LIKE '%/B' THEN 1 ELSE 0 END) > 0
            """).fetchall()

        a_total = int(a_row[1])
        b_total = int(b_row[1])
        savings = ab_savings_pct(a_total, b_total)
        has_b = int(b_row[2]) > 0

        return {
            "tests": int(a_row[2]) if has_b else 0,
            "a_total_tokens": a_total,
            "b_total_tokens": b_total,
            "savings_pct": savings,
            "per_source": [
                {"source": f"{r[0]}/{r[1]}", "a_tokens": int(r[2]), "b_tokens": int(r[3]),
                 "savings_pct": ab_savings_pct(int(r[2]), int(r[3]))}
                for r in rows
            ],
        }

    # ── Dataset management ────────────────────────────────────────

    def query_datasets(self) -> list:
        with self._system_connection() as conn:
            rows = conn.execute("SELECT id, name, description, row_count, created_at FROM cc_datasets ORDER BY created_at DESC").fetchall()
        return [{"id": str(r[0]), "name": r[1], "description": r[2], "row_count": r[3], "created_at": r[4].isoformat()} for r in rows]

    def create_dataset(self, name: str, description: str) -> dict:
        import uuid
        ds_id = str(uuid.uuid4())
        with self._system_connection() as conn:
            conn.execute("INSERT INTO cc_datasets (id, name, description) VALUES (%s, %s, %s)", (ds_id, name, description))
            conn.commit()
        return {"id": ds_id, "name": name}

    def delete_dataset(self, dataset_id: str) -> None:
        with self._system_connection() as conn:
            conn.execute("DELETE FROM cc_datasets WHERE id = %s", (dataset_id,))
            conn.commit()

    def insert_rows(self, dataset_id: str, rows: list) -> dict:
        import json as _json
        with self._system_connection() as conn:
            for i, row in enumerate(rows):
                text = row if isinstance(row, str) else row.get("text", str(row))
                meta = row.get("metadata", {}) if isinstance(row, dict) else {}
                conn.execute(
                    "INSERT INTO cc_dataset_rows (dataset_id, row_index, input_text, metadata) VALUES (%s, %s, %s, %s)",
                    (dataset_id, i, text, _json.dumps(meta)),
                )
            conn.execute("UPDATE cc_datasets SET row_count = %s WHERE id = %s", (len(rows), dataset_id))
            conn.commit()
        return {"inserted": len(rows)}

    def query_rows(self, dataset_id: str, limit: int, offset: int) -> list:
        with self._system_connection() as conn:
            rows = conn.execute(
                "SELECT id, row_index, input_text, metadata FROM cc_dataset_rows WHERE dataset_id = %s ORDER BY row_index LIMIT %s OFFSET %s",
                (dataset_id, limit, offset),
            ).fetchall()
        return [{"id": str(r[0]), "row_index": r[1], "preview": r[2][:200], "metadata": r[3]} for r in rows]

    def create_run(self, dataset_id: str, level: str) -> str:
        import uuid
        run_id = str(uuid.uuid4())
        with self._system_connection() as conn:
            conn.execute("INSERT INTO cc_dataset_runs (id, dataset_id, level, status) VALUES (%s, %s, %s, 'running')", (run_id, dataset_id, level))
            conn.commit()
        return run_id

    def execute_run(self, run_id: str, level: str) -> None:
        """Execute batch compression OR CBE evaluation (runs in background thread)."""
        import json as _json
        try:
            with self._system_connection() as conn:
                row = conn.execute("SELECT dataset_id FROM cc_dataset_runs WHERE id = %s", (run_id,)).fetchone()
                dataset_id = str(row[0])
                rows = conn.execute(
                    "SELECT input_text, metadata FROM cc_dataset_rows WHERE dataset_id = %s ORDER BY row_index",
                    (dataset_id,),
                ).fetchall()

            if level == "cbe":
                results, aggregate = self._execute_cbe_rows(rows)
            else:
                results, aggregate = self._execute_compression_rows(rows, level)

            with self._system_connection() as conn:
                conn.execute(
                    "UPDATE cc_dataset_runs SET status = 'complete', results = %s, aggregate = %s WHERE id = %s",
                    (_json.dumps(results), _json.dumps(aggregate), run_id),
                )
                conn.commit()
        except Exception as e:
            with self._system_connection() as conn:
                conn.execute("UPDATE cc_dataset_runs SET status = %s WHERE id = %s", (f"error: {e}"[:190], run_id))
                conn.commit()

    def _execute_compression_rows(self, rows, level: str) -> tuple:
        """Run batch compression over dataset rows. Returns (results, aggregate)."""
        from context_compiler import ContextCompiler
        import time as _time
        compiler = ContextCompiler(level=level, safety=True)

        results = []
        for r in rows:
            input_text = r[0]
            start = _time.perf_counter()
            cr = compiler.compile(input_text)
            elapsed = (_time.perf_counter() - start) * 1000
            results.append({
                "input_tokens": cr.stats.input_tokens,
                "output_tokens": cr.stats.output_tokens,
                "ratio": round(cr.stats.compression_ratio, 4),
                "quality": round(cr.stats.quality_score, 4),
                "pii_count": cr.safety.pii_count if hasattr(cr, "safety") else 0,
                "latency_ms": round(elapsed, 2),
            })

        total_in = sum(r["input_tokens"] for r in results)
        total_out = sum(r["output_tokens"] for r in results)
        aggregate = {
            "avg_ratio": round(sum(r["ratio"] for r in results) / max(len(results), 1), 4),
            "avg_quality": round(sum(r["quality"] for r in results) / max(len(results), 1), 4),
            "total_input": total_in,
            "total_output": total_out,
            "total_pii": sum(r["pii_count"] for r in results),
        }
        return results, aggregate

    def _execute_cbe_rows(self, rows) -> tuple:
        """Run CBE evaluation over dataset rows. Returns (results, aggregate)."""
        import os
        from context_compiler import cbe
        from context_compiler._core import GuardrailEngine, PolicyEngine

        # Same engines the online proxy (proxy/cc_proxy.py) passes, so offline
        # scores are comparable to online ones. Loaded once per run, not per row.
        guardrail_engine = None
        try:
            guardrail_engine = GuardrailEngine.default_presets()
        except Exception:
            pass  # offline eval still works without safety signals if this fails

        policy_engine = PolicyEngine.empty()
        policy_path = os.environ.get("CC_POLICY_PATH", "")
        if policy_path:
            try:
                policy_engine = PolicyEngine.from_file(policy_path)
            except Exception:
                pass  # falls back to the empty engine, same as cc_proxy.py's pattern

        results = []
        error_count = 0
        for input_text, metadata in rows:
            meta = metadata or {}
            context_text = meta.get("context", "") if isinstance(meta, dict) else ""
            task_text = meta.get("task", "") if isinstance(meta, dict) else ""
            try:
                evaluation = cbe.evaluate_for_storage(
                    context=context_text, task=task_text, response=input_text,
                    guardrail_engine=guardrail_engine, policy_engine=policy_engine,
                )
            except Exception as e:
                error_count += 1
                evaluation = {
                    "overall_score": None, "groundedness_score": None, "hallucination_score": None,
                    "relevancy_score": None, "signal_count": 0, "latency_us": None,
                    "policy_score": None, "policy_violations": [], "breakdown": {}, "error": str(e),
                }
            results.append(evaluation)

        def _avg(key):
            vals = [r[key] for r in results if r.get(key) is not None]
            return round(sum(vals) / len(vals), 4) if vals else None

        avg_overall = _avg("overall_score")
        aggregate = {
            # Existing keys the frontend reads (server.py's compiled JS bundle expects these
            # exact names on EVERY run's aggregate, confirmed during this plan's exploration)
            # — kept present for a CBE-type run (no compression happened, so ratio/totals
            # are 1/0/0/0). avg_quality is the CBE overall average; when nothing scored
            # (empty dataset or every row errored) it is 0.0, NOT 1.0 — a failed run
            # must never read as a perfect one. cbe.error_count disambiguates.
            "avg_ratio": 1.0,
            "avg_quality": avg_overall if avg_overall is not None else 0.0,
            "total_input": 0,
            "total_output": 0,
            "total_pii": 0,
            # New, additive CBE-specific fields
            "cbe": {
                "avg_overall": avg_overall,
                "avg_groundedness": _avg("groundedness_score"),
                "avg_hallucination": _avg("hallucination_score"),
                "avg_relevancy": _avg("relevancy_score"),
                "avg_policy_score": _avg("policy_score"),
                "total_policy_violations": sum(len(r.get("policy_violations") or []) for r in results),
                "row_count": len(results),
                "error_count": error_count,
            },
        }
        return results, aggregate

    def query_dataset_run(self, run_id: str) -> dict:
        with self._system_connection() as conn:
            row = conn.execute("SELECT id, dataset_id, level, status, results, aggregate, created_at FROM cc_dataset_runs WHERE id = %s", (run_id,)).fetchone()
        if not row: return {"error": "Run not found"}
        return {"id": str(row[0]), "dataset_id": str(row[1]), "level": row[2], "status": row[3], "results": row[4] or [], "aggregate": row[5] or {}, "created_at": row[6].isoformat()}

    def compare_runs(self, dataset_id: str) -> list:
        with self._system_connection() as conn:
            rows = conn.execute(
                "SELECT id, level, status, aggregate, created_at FROM cc_dataset_runs WHERE dataset_id = %s AND status = 'complete' ORDER BY created_at DESC",
                (dataset_id,),
            ).fetchall()
        return [{"id": str(r[0]), "level": r[1], "status": r[2], "aggregate": r[3] or {}, "created_at": r[4].isoformat()} for r in rows]


def overall_score(dimensions: dict) -> int | None:
    scores = [d["score"] for d in dimensions.values() if d.get("score") is not None]
    return round(sum(scores) / len(scores)) if scores else None


PROMPT_KINDS = ("system", "domain", "user")
NO_PROMPT_FIELDS = {"prompt_min_score": None, "prompt_scores": {k: None for k in PROMPT_KINDS}}


def run_prompt_scores(rows) -> dict:
    """rows of (span_id, kind, hash, score) -> {span_id: {prompt_scores, prompt_min_score}}.
    A version's overall is the mean of its non-null dimension scores; when a run used
    several versions of one kind, that kind shows the lowest. The min is over the kinds."""
    per_version: dict = {}
    for sid, kind, h, score in rows:
        if score is not None:
            per_version.setdefault(str(sid), {}).setdefault(kind, {}).setdefault(h, []).append(score)
    out = {}
    for sid, kinds in per_version.items():
        scores = {k: (min(round(sum(v) / len(v)) for v in kinds[k].values()) if k in kinds else None)
                  for k in PROMPT_KINDS}
        present = [v for v in scores.values() if v is not None]
        out[sid] = {"prompt_scores": scores, "prompt_min_score": min(present) if present else None}
    return out


#: Per span, the requests that carry a compression outcome (trace.TraceRecorder.rows puts it on one row per
#: request): how many, their est. $ saved and tokens saved. Same window as the cc_spans content sizes: only spans
#: started in the window are listed, and all their steps are recorded after the span started, so the created_at
#: bound drops none of them; it is there so idx_trace_steps_created applies.
SPAN_COMPRESSION_SQL = """SELECT span_id, COUNT(*), SUM(usd), SUM(saved) FROM (
    SELECT span_id, request_id, MAX((detail->>'compression_usd_saved')::float8) AS usd,
           MAX((detail->>'compression_tokens_saved')::bigint) AS saved
    FROM cc_trace_steps
    WHERE span_id = ANY(%(ids)s) AND detail ? 'compression_usd_saved'
      AND created_at >= NOW() - make_interval(hours => %(hours)s)
    GROUP BY span_id, request_id) x GROUP BY span_id"""

#: The per-kind LLM fields of a run row / the totals (llm_usage.token_kinds keys, prefixed llm_).
RUN_KIND_FIELDS = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens",
                   "output_tokens", "total_input_tokens", "cost_input", "cost_cache_read", "cost_cache_write",
                   "cost_output")


def _spend_as_run_spend(t: dict) -> dict:
    """A context_compiler.spend Spend in add_run_spend's accumulator shape (for _run_spend)."""
    return {"llm_calls": int(t["requests"]), "llm_cost": t["cost_usd"], "cost_without_cache": t["cost_without_cache"],
            "cache_savings": t["cache_savings"], **{k: t[k] for k in RUN_KIND_FIELDS}}


def _usd_or_none(model, inp, out, cr, cw, cw1h, digits=6):
    """The shared helper's USD for one row or group (llm_usage.priced_cost), None when it has no price."""
    from context_compiler.llm_usage import priced_cost
    c = priced_cost(model or "", inp, out, cr, cw, cw1h)
    if c is None:
        return None
    return c["cost"] if digits is None else round(c["cost"], digits)


def _cost_or_unpriced(model, inp, out, cr, cw, cw1h) -> dict:
    """cost_of's three figures through the shared helper; an unpriced model gives zeros and `unpriced: True`."""
    from context_compiler.llm_usage import priced_cost
    c = priced_cost(model or "", inp, out, cr, cw, cw1h)
    if c is None:
        return {"cost": 0.0, "cost_without_cache": 0.0, "cache_savings": 0.0, "unpriced": True}
    return {**c, "unpriced": False}


def add_run_spend(s: dict, model, n, inp, out, cr, cw, cw1h) -> dict:
    """Adds one (run, model) group of cc_llm_usage sums into the run's spend accumulator `s` (in place): calls,
    cost / cost without cache / cache savings (cost_of) and the four token kinds with their costs (token_kinds),
    each priced by that group's own model."""
    from context_compiler.llm_usage import add_token_kinds, cost_of, token_kinds
    vals = [int(v or 0) for v in (inp, out, cr, cw, cw1h)]
    c = _cost_or_unpriced(model, *vals)
    k = token_kinds(model or "", *vals)
    return add_token_kinds(s, {"llm_calls": int(n or 0), "llm_cost": c["cost"],
                               "cost_without_cache": c["cost_without_cache"], "cache_savings": c["cache_savings"],
                               **k})


def cost_payload(content_row, comp_row) -> dict:
    """GET /api/compression-savings (alias /api/cost) body. content_row: (before, after, saved) AQ content tokens; comp_row: (requests, usd,
    tokens saved) of the requests carrying compression_usd_saved. `savings` keeps its name for compatibility and is
    that est. $ (it used to be content tokens priced at gpt-4o-mini's input price)."""
    before, after, saved = (int(v or 0) for v in (content_row or (0, 0, 0)))
    n, usd, comp_saved = comp_row or (0, 0.0, 0)
    usd = round(float(usd or 0.0), 6)
    return {"content_before_cc_tokens": before, "content_after_cc_tokens": after,
            "total_input_tokens": before, "total_output_tokens": after, "tokens_saved": saved,
            "compression_requests": int(n or 0), "compression_tokens_saved": int(comp_saved or 0),
            "compression_usd_saved": usd, "savings": usd,
            "savings_note": "estimate: tokens AQ removed x each request's blended input price"}


def ask_first_payload(rows) -> dict:
    """Ask-first events with what each run then cost. rows: (event id, created_at, span_id, mode, action,
    p_ambiguous, clarity, questions, model, calls, input, output, cache read, cache write, cache write 1h), one per
    (event, model) in event order; the run cost sums cost_of per model (never one model's price for all calls)."""
    from context_compiler.llm_usage import cost_of
    events, counts, by_id = [], {}, {}
    for eid, t, sid, mode, action, p, c, q, model, n, inp, out, cr, cw, cw1h in rows or ():
        e = by_id.get(eid)
        if e is None:
            counts[action] = counts.get(action, 0) + 1
            e = by_id[eid] = {"time": t.isoformat(), "span_id": str(sid) if sid else None, "mode": mode,
                              "action": action, "p_ambiguous": p, "clarity": c, "questions": q or [],
                              "run_llm_calls": 0, "run_cost": 0.0}
            events.append(e)
        if n:
            e["run_llm_calls"] += int(n)
            e["run_cost"] += _usd_or_none(model, inp, out, cr, cw, cw1h, digits=None) or 0.0
    for e in events:
        e["run_cost"] = round(e["run_cost"], 4)
    return {"events": events, "counts": counts}


def _run_spend(s: dict | None) -> dict:
    """LLM cost, prompt-cache savings and per-kind token fields for a run (None if no usage recorded). The kinds
    are prefixed llm_: llm_input_tokens is uncached input; llm_total_input_tokens = input + cache read + write."""
    if not s:
        return {"llm_calls": 0, "llm_cost": None, "cost_without_cache": None,
                "cache_savings": None, "cache_savings_pct": None, "cache_hit_rate": None,
                **{f"llm_{k}": None for k in RUN_KIND_FIELDS}}
    w = s["cost_without_cache"]
    total_in = s.get("total_input_tokens", 0)
    return {
        "llm_calls": s["llm_calls"],
        "llm_cost": round(s["llm_cost"], 4),
        "cost_without_cache": round(w, 4),
        "cache_savings": round(s["cache_savings"], 4),
        "cache_savings_pct": round(s["cache_savings"] / w * 100, 1) if w else 0.0,
        "cache_hit_rate": round(s.get("cache_read_tokens", 0) / total_in, 3) if total_in else 0.0,
        **{f"llm_{k}": (round(s.get(k, 0), 6) if k.startswith("cost_") else int(s.get(k, 0)))
           for k in RUN_KIND_FIELDS},
    }


def _span_compression(c) -> dict:
    """AQ compression $ fields of a run / the totals from SPAN_COMPRESSION_SQL rows (requests, usd, tokens
    saved): None when no request of it carries a compression outcome (SDK runs, or traces older than the field)."""
    if not c or not c[0]:
        return {"compression_usd_saved": None, "compression_tokens_saved": None, "compression_requests": 0}
    return {"compression_usd_saved": round(float(c[1]), 6), "compression_tokens_saved": int(c[2]),
            "compression_requests": int(c[0])}


def _run_cache_misses(h: dict | None) -> dict:
    """Cache-miss fields for a run's row (warm-up misses excluded)."""
    if not h:
        return {"cache_misses": 0, "cache_miss_cost": 0.0, "cache_miss_causes": {}, "cache_alert": False}
    return {"cache_misses": h["misses"], "cache_miss_cost": round(h["miss_cost"], 4),
            "cache_miss_causes": h["causes"], "cache_alert": h["status"] == "warning",
            "cache_advice": [r["advice"] for r in h["recommendations"]]}


def _rate_limit_per_min() -> int:
    """Requests per minute per client address (the TCP peer) before 429: `CC_DASHBOARD_RATE_LIMIT_PER_MIN`, default
    5000. Behind a reverse proxy the peer is the proxy, so everyone behind it shares this budget on each replica:
    raise it for a team install (docs/deployment/customer-guide.md)."""
    try:
        return max(1, int(os.environ.get("CC_DASHBOARD_RATE_LIMIT_PER_MIN", "5000")))
    except ValueError:
        return 5000


def _get_db(dsn: str, users: Any = None) -> _DashboardDB | None:
    """Create DB connection if DSN is provided."""
    if not dsn:
        dsn = os.environ.get("CC_METRICS_DSN", "")
    if not dsn:
        logger.warning("No CC_METRICS_DSN configured — analytics endpoints will return empty data")
        return None
    try:
        db = _DashboardDB(dsn, read_only=os.environ.get("CC_DASHBOARD_READ_ONLY", "").strip() == "1", users=users)
        from context_compiler import key_management
        if key_management.get_ring()._get_conn is None:
            import psycopg
            key_management.set_ring(key_management.KeyRing(lambda: psycopg.connect(dsn)))
        return db
    except Exception as e:
        logger.warning("Failed to connect to PostgreSQL: %s", type(e).__name__)
        return None
