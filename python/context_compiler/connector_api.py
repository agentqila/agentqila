"""Connectors in the Account console (`/api/account/connectors/*`, C3 R3 Databricks mirror) and the background sync
runner. Registered by dashboard/server.py; every route is in ROUTE_PERMISSIONS (`config`) and ROUTE_SCOPES (ACCOUNT:
org admins), and answers 404 outside shared mode.

The client secret is a reference (`env:CC_DBX_<NAME>` or `file:` inside CC_CONNECTOR_SECRETS_DIR): a request carrying a
secret value is refused, and only the reference is ever stored, returned or audited; its resolved value is read by the
sync alone. Every write writes one audit row after commit (actor, action, ids, field names; never a secret). Errors are
fixed messages (no driver text).

The runner (ConnectorRunner) is one asyncio task in the dashboard process (shared mode, writable database only): every
TICK_S seconds it picks the enabled connectors whose last attempt (the newer of `last_sync_at` and the last recorded
run) plus `sync_interval_s` plus a per-connector jitter has passed, and runs `connector_sync.sync` for each, one at a
time, in a worker thread, so the event loop never blocks. A sync already running elsewhere answers `busy` (the
per-connector advisory lock) and is retried at the next tick."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import catalog_store
from context_compiler import connector_store as cn
from context_compiler import workspace_store as ws_store
from context_compiler.catalog_api import _bad, _json_body, _principal_dict

logger = logging.getLogger("context_compiler.connector_api")

CONNECTOR_ID = re.compile(r"^dbx_[0-9a-f]{12}$")
CREATE_REQUIRED = ("name", "host", "client_id", "client_secret_ref")
CREATE_OPTIONAL = ("enabled", "sync_interval_s", "sync_deadline_s")
#: Seconds between runner ticks.
TICK_S = 30
#: The most a connector's start is pushed back: min(JITTER_MAX_S, a tenth of its interval).
JITTER_MAX_S = 30.0
MAX_ROWS = 1000
#: How long shutdown waits for a sync already running in a worker thread.
STOP_WAIT_S = 5.0
_SECRET_KEYS = ("client_secret", "secret", "client_secret_value")


def _read_only(db: Any) -> bool:
    return bool(getattr(db, "read_only", False))


def default_jitter(connector_id: str, interval_s: int) -> float:
    """A stable per-connector delay in [0, min(JITTER_MAX_S, interval/10)): connectors created together spread out."""
    span = min(JITTER_MAX_S, max(0, int(interval_s)) / 10.0)
    if span <= 0:
        return 0.0
    h = int(hashlib.sha256(connector_id.encode("utf-8")).hexdigest()[:8], 16)
    return span * (h / 0x100000000)


def _attempts(conn: Any, connector_id: Optional[str] = None) -> list:
    """`[(connector_id, enabled, sync_interval_s, last attempt or None)]` (every connector, or just one): never-run
    first, then oldest attempt; ties by creation."""
    return conn.execute("""SELECT c.connector_id, c.enabled, c.sync_interval_s,
                                  GREATEST(c.last_sync_at, (SELECT max(r.started_at) FROM cc_connector_runs r
                                                            WHERE r.connector_id = c.connector_id)) AS last
                           FROM cc_connectors c WHERE %(id)s::text IS NULL OR c.connector_id = %(id)s::text
                           ORDER BY last NULLS FIRST, c.created_at, c.connector_id""",
                        {"id": connector_id}).fetchall()


def _next_at(cid: str, interval: int, last: Optional[datetime], jitter: Callable[[str, int], float]) -> float:
    """Epoch seconds when the connector is next due (0 when it never ran)."""
    if last is None:
        return 0.0
    return last.timestamp() + int(interval) + float(jitter(cid, int(interval)))


def due_connectors(conn: Any, now: float, jitter: Callable[[str, int], float] = default_jitter) -> list:
    """The enabled connectors due at `now` (epoch seconds), most overdue first."""
    return [cid for cid, enabled, interval, last in _attempts(conn)
            if enabled and _next_at(cid, interval, last, jitter) <= now]


class ConnectorRunner:
    """The background sync loop. `sync(db, connector_id)` defaults to `connector_sync.sync`; `clock` and `jitter`
    are injectable for tests. `tick(now)` is one blocking pass (runs in a worker thread under `run`)."""

    def __init__(self, get_db: Callable[[], Any], *, sync: Optional[Callable[[Any, str], Any]] = None,
                 clock: Callable[[], float] = time.time, jitter: Callable[[str, int], float] = default_jitter,
                 tick_s: float = TICK_S):
        self.get_db = get_db
        self._sync = sync
        self.clock = clock
        self.jitter = jitter
        self.tick_s = tick_s
        self.current: Optional[str] = None
        self.last_tick: Optional[float] = None
        self._task: Optional[asyncio.Task] = None
        self._stopping = threading.Event()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def sync_fn(self) -> Callable[[Any, str], Any]:
        if self._sync is not None:
            return self._sync
        from context_compiler import connector_sync
        return connector_sync.sync

    def due(self, now: float) -> list:
        db = self.get_db()
        if db is None or _read_only(db) or not hasattr(db, "_pool"):
            return []
        with db._pool.connection() as conn:
            out = due_connectors(conn, now, self.jitter)
            conn.rollback()
        return out

    def tick(self, now: Optional[float] = None) -> list:
        """Sync every due connector, one at a time; returns the ids attempted. Never raises."""
        try:
            now = self.clock() if now is None else float(now)
            self.last_tick = now
            due = self.due(now)
            sync = self.sync_fn()
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("connector runner: preparing a tick failed: %s", type(e).__name__)
            return []
        done = []
        for cid in due:
            if self._stopping.is_set():
                break
            self.current = cid
            try:
                out = sync(self.get_db(), cid)
                if isinstance(out, dict) and out.get("outcome") not in (None, "ok"):
                    logger.info("connector %s: scheduled sync %s %s", cid, out.get("outcome"), out.get("error_code"))
            except Exception as e:  # noqa: BLE001 - one connector never stops the loop; only the type is logged
                logger.warning("connector %s: scheduled sync failed: %s", cid, type(e).__name__)
            finally:
                self.current = None
            done.append(cid)
        return done

    async def run(self) -> None:
        await asyncio.sleep(random.uniform(0, min(self.tick_s, JITTER_MAX_S)))  # a jittered start
        while not self._stopping.is_set():
            try:
                await run_in_threadpool(self.tick)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - the loop never dies silently; only the type is logged
                logger.warning("connector runner: a tick failed: %s", type(e).__name__)
            await asyncio.sleep(self.tick_s)

    def start(self) -> None:
        if self.running:
            return
        self._stopping.clear()
        self._task = asyncio.get_running_loop().create_task(self.run())

    async def stop(self) -> None:
        """Stop the loop. A sync already in a worker thread cannot be interrupted: it finishes its connector (bounded
        by the connector's deadline) and starts no other; shutdown waits for it at most STOP_WAIT_S."""
        self._stopping.set()
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait({task}, timeout=STOP_WAIT_S)
            except Exception:  # noqa: BLE001 - stopping never raises
                pass


from context_compiler import workspace_mode  # noqa: E402


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Callable] = None,
                    runner: Optional[ConnectorRunner] = None) -> None:
    def shared() -> bool:
        return getattr(app.state, "install_mode", "local") == "shared"

    def actor() -> str:
        return str(_principal_dict().get("sub") or "unknown")

    def the_runner() -> Optional[ConnectorRunner]:
        return runner if runner is not None else getattr(app.state, "connector_runner", None)

    def view(conn: Any, row: dict, lasts: Optional[dict] = None) -> dict:
        """A connector row with the runner's status: `syncing` and `next_sync_at`. The secret is only its ref.
        `lasts` (`{connector_id: last attempt}` from one `_attempts` query) saves a query per row of a list."""
        r = the_runner()
        if lasts is None:
            lasts = {cid: at for cid, _, _, at in _attempts(conn, row["connector_id"])}
        last = lasts.get(row["connector_id"])
        jitter = r.jitter if r is not None else default_jitter
        nxt = None
        if row["enabled"]:
            at = _next_at(row["connector_id"], row["sync_interval_s"], last, jitter)
            nxt = datetime.fromtimestamp(at, timezone.utc).isoformat() if at else None
        return {**row, "syncing": r is not None and r.current == row["connector_id"], "next_sync_at": nxt}

    def run(fn: Callable, write: bool):
        """fn(conn) in one transaction: `(result, replicas, None)` or `(None, None, error response)`; a result of
        None is a missing target. A write that moved the auth epoch waits for the replicas to acknowledge it."""
        from context_compiler import identity
        db = get_db()
        if db is None:
            return None, None, _bad(503, "No database")
        if write and _read_only(db):
            return None, None, _bad(403, "dashboard is read-only")
        try:
            with db._pool.connection() as conn:
                before = ws_store.current_epoch(conn)
                out = fn(conn)
                after = ws_store.current_epoch(conn)
                if out is None or not write:
                    conn.rollback()
                    return out, None, None
                conn.commit()
        except cn.ConnectorBusy:  # before CatalogWriteError, its base: a sync of the connector is running
            return None, None, _bad(409, "busy")
        except catalog_store.CatalogWriteError as e:  # ConnectorError is one: its messages never carry a secret
            return None, None, _bad(400, str(e))
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("connector request failed: %s", type(e).__name__)
            return None, None, _bad(503, "connector request failed")
        replicas = None
        if after != before:
            try:
                replicas = identity.wait_for_ack(db._pool.connection, after)
            except Exception as e:  # noqa: BLE001
                logger.warning("replica acknowledgement failed: %s", type(e).__name__)
                replicas = {"acked": 0, "pending": -1}
        return out, replicas, None

    async def record(request: Request, action: str, resource: str, detail: str = "",
                     replicas: Optional[dict] = None) -> None:
        if audit is None:
            return
        if replicas is not None:
            detail = (detail + " " if detail else "") + f"acked={replicas['acked']} pending={replicas['pending']}"
        try:
            await audit(actor(), action, resource, request, detail[:1000])
        except Exception:  # noqa: BLE001 - auditing never breaks a request
            pass

    def not_found():
        return _bad(404, "connector not found")

    def secret_in(body: dict):
        if any(k in body for k in _SECRET_KEYS):
            return _bad(400, "give client_secret_ref (env:CC_DBX_<NAME> or file:<path>); a secret value is never "
                             "accepted")
        return None

    @app.get("/api/account/connectors")
    async def connectors_list(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_hosted_control_plane", "connector not found")
        def rows(c):
            lasts = {cid: at for cid, _, _, at in _attempts(c)}
            return [view(c, r, lasts) for r in cn.list_connectors(c)[:MAX_ROWS]]

        out, _, err = await run_in_threadpool(run, rows, False)
        return err or {"connectors": out}

    @app.post("/api/account/connectors")
    async def connectors_create(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_hosted_control_plane", "connector not found")
        from context_compiler import capabilities  # capabilities: connector:databricks switched off
        excluded = capabilities.check_connector("databricks")
        if excluded is not None:
            return _bad(403, f"capability_excluded: {capabilities.message(excluded)}")
        body, err = await _json_body(request)
        if err:
            return err
        err = secret_in(body)
        if err:
            return err
        unknown = set(body) - set(CREATE_REQUIRED) - set(CREATE_OPTIONAL)
        if unknown:
            return _bad(400, "unknown field: " + ", ".join(sorted(str(k)[:64] for k in unknown)))
        if not all(isinstance(body.get(k), str) for k in CREATE_REQUIRED):
            return _bad(400, "name, host, client_id and client_secret_ref are required")
        who = actor()

        def work(conn):
            cid = cn.create_connector(conn, body["name"], body["host"], body["client_id"], body["client_secret_ref"],
                                      who)
            extra = {k: body[k] for k in CREATE_OPTIONAL if k in body}
            if extra:
                cn.update_connector(conn, cid, extra)
            return view(conn, cn.get_connector(conn, cid))

        out, replicas, err = await run_in_threadpool(run, work, True)
        if err is not None:
            return err
        await record(request, "connector_create", out["connector_id"],
                     f"catalog={out['catalog_id']} host={out['host']} enabled={out['enabled']}", replicas)
        return {"ok": True, "connector": out}

    @app.get("/api/account/connectors/{connector_id}")
    async def connectors_get(connector_id: str, request: Request):
        if not shared() or not CONNECTOR_ID.match(connector_id):
            return not_found()

        def one(conn):
            row = cn.get_connector(conn, connector_id)
            return None if row is None else view(conn, row)

        out, _, err = await run_in_threadpool(run, one, False)
        if err is not None:
            return err
        return {"connector": out} if out is not None else not_found()

    @app.patch("/api/account/connectors/{connector_id}")
    async def connectors_update(connector_id: str, request: Request):
        if not shared() or not CONNECTOR_ID.match(connector_id):
            return not_found()
        body, err = await _json_body(request)
        if err:
            return err
        err = secret_in(body)
        if err:
            return err
        if not body:
            return _bad(400, "nothing to change")

        def work(conn):
            if not cn.update_connector(conn, connector_id, body):
                return None
            return view(conn, cn.get_connector(conn, connector_id))

        out, replicas, err = await run_in_threadpool(run, work, True)
        if err is not None:
            return err
        if out is None:
            return not_found()
        await record(request, "connector_update", connector_id, "fields=" + ",".join(sorted(body)), replicas)
        return {"ok": True, "connector": out}

    @app.delete("/api/account/connectors/{connector_id}")
    async def connectors_delete(connector_id: str, request: Request):
        if not shared() or not CONNECTOR_ID.match(connector_id):
            return not_found()
        out, replicas, err = await run_in_threadpool(
            run, lambda c: cn.delete_connector(c, connector_id) or None, True)
        if err is not None:
            return err
        if out is None:
            return not_found()
        await record(request, "connector_delete", connector_id, f"catalog={cn.catalog_id_for(connector_id)}",
                     replicas)
        return {"ok": True, **({"replicas": replicas} if replicas is not None else {})}

    @app.post("/api/account/connectors/{connector_id}/sync")
    async def connectors_sync(connector_id: str, request: Request):
        if not shared() or not CONNECTOR_ID.match(connector_id):
            return not_found()
        db = get_db()
        if db is None:
            return _bad(503, "No database")
        if _read_only(db):
            return _bad(403, "dashboard is read-only")
        row, _, err = await run_in_threadpool(run, lambda c: cn.get_connector(c, connector_id), False)
        if err is not None:
            return err
        if row is None:
            return not_found()
        if not row["enabled"]:
            return _bad(409, "disabled")
        try:
            sync = the_runner().sync_fn() if the_runner() is not None else ConnectorRunner(get_db).sync_fn()
            out = await run_in_threadpool(sync, db, connector_id)
        except Exception as e:  # noqa: BLE001 - sync records its own failures; this is a lost connection
            logger.warning("connector %s: sync request failed: %s", connector_id, type(e).__name__)
            return _bad(503, "connector sync failed")
        out = out if isinstance(out, dict) else {"outcome": "error", "error_code": "internal"}
        outcome = out.get("outcome")
        if outcome == "not_found":
            return not_found()
        if outcome == "busy":
            return _bad(409, "busy")
        await record(request, "connector_sync", connector_id,
                     f"outcome={outcome} error_code={out.get('error_code') or ''} run={out.get('run_id')}",
                     out.get("replicas"))
        return out

    @app.get("/api/account/connectors/{connector_id}/runs")
    async def connectors_runs(connector_id: str, request: Request, limit: int = 20):
        if not shared() or not CONNECTOR_ID.match(connector_id):
            return not_found()
        if not 1 <= limit <= cn.RUN_HISTORY:
            return _bad(400, f"limit must be 1-{cn.RUN_HISTORY}")

        def runs(conn):
            if cn.get_connector(conn, connector_id) is None:
                return None
            return cn.list_runs(conn, connector_id, limit)

        out, _, err = await run_in_threadpool(run, runs, False)
        if err is not None:
            return err
        return {"runs": out} if out is not None else not_found()

    @app.get("/api/account/connectors/{connector_id}/unmatched")
    async def connectors_unmatched(connector_id: str, request: Request):
        if not shared() or not CONNECTOR_ID.match(connector_id):
            return not_found()

        def rows(conn):
            if cn.get_connector(conn, connector_id) is None:
                return None
            return cn.list_unmatched(conn, connector_id)

        out, _, err = await run_in_threadpool(run, rows, False)
        if err is not None:
            return err
        if out is None:
            return not_found()
        return {"unmatched": out[:MAX_ROWS], "truncated": len(out) > MAX_ROWS}

