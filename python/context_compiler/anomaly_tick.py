"""The anomaly detector tick (plan 2026-11-05, Part 2, slice I-4): off by default, a background thread of the dashboard
process. Each tick reads compact per-bucket aggregates (counts and numbers only, never content) with read-only queries,
runs the Rust detector over the trailing window (`baseline.replay`), stores new detections and folds them into
incidents (`incident_store`, exactly once across replicas), closes incidents whose series has been inside its baseline
long enough, and notifies through `AlertManager` on open, reopen and escalation only.

Settings (admin-editable in the dashboard, Rust registry `cc-safety::instance_settings`; an environment variable is the
installation ceiling or default, see `instance_settings.effective`): `CC_ANOMALY=off|on` (default off),
`CC_ANOMALY_INTERVAL_S` (default 300, an environment value is a minimum), `CC_ANOMALY_WEBHOOK_URL`,
`CC_ANOMALY_WEBHOOK_KIND` (`webhook` or `slack`; without a URL the notice is logged), `CC_INCIDENT_ESCALATE_H`.
The ticker thread always runs and re-reads these every few seconds, so a change needs no restart; off means idle.

Fail safe: any error is logged once per exception type and the tick does nothing more; nothing is written outside the
four incident tables. The queries are the ones of scripts/anomaly_replay.py (the replay that chose the defaults).
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Optional

from context_compiler import baseline, incident_store

logger = logging.getLogger("context_compiler.anomaly_tick")

HOUR, DAY = 3600, 86400
LOOKBACK_DAYS = 16  # the longest baseline window (14 days) plus a day to judge
RECENT_S = DAY  # only detections that ended within the last day open or extend incidents (no storm on first enable)
MIN_GROUP_RUNS = 30  # cost per run: a (origin, agent_type) group needs this many runs
MIN_HISTORY_DAYS = 7  # hourly and daily series: the catalogue's minimum history
DEFAULT_INTERVAL_S = 300.0
POLL_S = 5.0  # how often the idle or waiting ticker re-reads its settings
REPLAY_RESULT = ("Replayed over the last 30 days of one install's own data with these defaults, the detector raised "
                 "1.57 incidents a week on average (budget: 3).")

# Each query returns the rows named in its collector; %(days)s is the lookback.
Q_HOUR_USAGE = """
select extract(epoch from date_trunc('hour', created_at))::bigint as t,
       avg(input_tokens + cache_read_tokens + cache_write_tokens + output_tokens) as tokens,
       avg(latency_ms) filter (where latency_ms is not null) as latency,
       case when sum(cache_read_tokens + cache_write_tokens + input_tokens) > 0
            then sum(cache_write_tokens)::float / sum(cache_read_tokens + cache_write_tokens + input_tokens) end as miss,
       count(*) as n, count(latency_ms) as n_lat
from cc_llm_usage where created_at > now() - make_interval(days => %(days)s) and {ws} group by 1 order by 1"""
Q_DAY_RATIO = """
select extract(epoch from date_trunc('day', created_at))::bigint as t,
       case when sum(request_bytes_original) > 0
            then 1 - sum(request_bytes_sent)::float / sum(request_bytes_original) end as ratio, count(*) as n
from cc_llm_usage where created_at > now() - make_interval(days => %(days)s) and {ws} group by 1 order by 1"""
Q_RUNS = """
select coalesce(origin, '') || '/' || coalesce(agent_type, '') as scope,
       extract(epoch from coalesce(ended_at, started_at))::bigint as t, cost_usd
from cc_runs where cost_usd > 0 and started_at > now() - make_interval(days => %(days)s) and {ws} order by 2"""
Q_GUARD = """
select extract(epoch from date_trunc('hour', created_at))::bigint as t, count(*)
from cc_guard_events where kind <> 'cache_loss_usd' and created_at > now() - make_interval(days => %(days)s) and {ws}
group by 1 order by 1"""
Q_TOOLS = """
select extract(epoch from date_trunc('hour', created_at))::bigint as t,
       (count(*) filter (where outcome = 'failed'))::float / count(*) as err, count(*)
from cc_tool_decisions where created_at > now() - make_interval(days => %(days)s) and {ws} group by 1 order by 1"""
# A guard stop of kind security in a window: such a detection is never suppressed by an expectation.
Q_SECURITY = """select count(*) from cc_guard_events where created_at >= to_timestamp(%(a)s) and created_at < to_timestamp(%(b)s)
  and (kind ilike 'security%%' or kind ilike 'secret%%' or kind ilike 'injection%%') and {ws}"""
# Earliest data per source, for the "how much history" state.
Q_MIN = {
    "usage": "select min(created_at) from cc_llm_usage",
    "guard": "select min(created_at) from cc_guard_events",
    "tools": "select min(created_at) from cc_tool_decisions",
    "runs": "select min(started_at), count(*) filter (where cost_usd > 0) from cc_runs",
}
#: series id -> the source it is built from
SOURCE = {"tokens_per_request": "usage", "latency_ms": "usage", "cache_miss_rate": "usage", "compression_ratio": "usage",
          "guard_blocks": "guard", "tool_error_rate": "tools", "cost_per_run": "runs"}


def _eff(name: str, env: Any = None) -> str:
    from context_compiler import instance_settings
    return instance_settings.effective(name, env)


def enabled(env: Any = None) -> bool:
    """`env` None: the live effective value (environment ceiling, then the stored admin value, then off)."""
    return _eff("CC_ANOMALY", env).strip().lower() in ("on", "1", "true", "yes")


def interval_s(env: Any = None) -> float:
    try:
        v = float(_eff("CC_ANOMALY_INTERVAL_S", env).strip() or DEFAULT_INTERVAL_S)
    except ValueError:
        v = DEFAULT_INTERVAL_S
    return min(max(v, 30.0), DAY)


DEFAULT_WS = incident_store.WORKSPACE


def ws_clause(conn: Any, table: str, ws: Optional[str]) -> str:
    """The SQL condition that keeps only `ws`'s rows of `table` (a run-keyed table; `%(ws)s` is the parameter). A row belongs to the
    workspace of its root run (`cc_run_workspaces`); one with no run, or no attribution row, belongs to the Default workspace, the
    way `attribution` files unattributed runs. `ws` None: every row (the install-wide read). Without the attribution tables or the
    run column (a bare metrics database) everything is the Default workspace's and no other workspace has data."""
    if ws is None:
        return "true"
    try:
        ok = conn.execute("""select to_regclass('cc_run_workspaces') is not null and to_regclass('cc_runs') is not null
            and exists (select 1 from information_schema.columns where table_name = %s and column_name = 'run_id'
                        and table_schema = any (current_schemas(false)))""", (table,)).fetchone()[0]
    except Exception:  # noqa: BLE001
        ok = False
    if not ok:
        return "true" if ws == DEFAULT_WS else "false"
    root = (f"cc_runs.parent_run_id, cc_runs.run_id" if table == "cc_runs" else
            f"(select r.parent_run_id from cc_runs r where r.run_id = {table}.run_id), {table}.run_id")
    return (f"coalesce((select rw.workspace_id from cc_run_workspaces rw where rw.run_id = coalesce({root})), '{DEFAULT_WS}') "
            f"= %(ws)s")


def _rows(conn: Any, sql: str, days: int = LOOKBACK_DAYS, ws: Optional[str] = None, table: str = "") -> list:
    return conn.execute(sql.format(ws=ws_clause(conn, table, ws) if table else "true"), {"days": days, "ws": ws}).fetchall()


def _grain(series: str) -> int:
    for s in baseline.catalogue():
        if s["id"] == series:
            return int(s["params"]["grain_secs"])
    return 0


def _complete(history: list[dict], grain: int, now: int) -> list[dict]:
    """Drop the bucket still in progress: a half-filled hour is not a fair value."""
    return [b for b in history if grain == 0 or b["t"] + grain <= now]


def collect(conn: Any, now: int, days: int = LOOKBACK_DAYS, ws: Optional[str] = None) -> list[dict]:
    """The jobs to replay: `[{series, scope, history}]` over the last `days` days (the tick's own 16; the expectation
    preview reads 46). `ws`: only that workspace's rows (the tick); None reads the whole install. A source whose table is
    missing is skipped (savepoint)."""
    jobs: list[dict] = []

    def run(name: str, fn: Callable[[], None]) -> None:
        try:
            with conn.transaction():
                fn()
        except Exception as e:  # noqa: BLE001 - a missing table or column: that source has no series
            logger.debug("anomaly source %s skipped: %s", name, type(e).__name__)

    def usage() -> None:
        rows = _rows(conn, Q_HOUR_USAGE, days, ws, "cc_llm_usage")
        for series, idx, cnt in (("tokens_per_request", 1, 4), ("latency_ms", 2, 5), ("cache_miss_rate", 3, 4)):
            h = [{"t": int(r[0]), "value": float(r[idx]), "count": float(r[cnt])} for r in rows if r[idx] is not None]
            jobs.append({"series": series, "scope": "all", "history": _complete(h, HOUR, now)})
        day_rows = _rows(conn, Q_DAY_RATIO, days, ws, "cc_llm_usage")
        h = [{"t": int(r[0]), "value": float(r[1]), "count": float(r[2])} for r in day_rows if r[1] is not None]
        jobs.append({"series": "compression_ratio", "scope": "all", "history": _complete(h, DAY, now)})
        first = int(rows[0][0]) if rows else now

        def hourly_counts(sql: str) -> list[dict]:
            got = {int(t): float(c) for t, c in _rows(conn, sql, days, ws, "cc_guard_events")}
            return [{"t": t, "value": got.get(t, 0.0), "count": 1.0}
                    for t in range(first - first % HOUR, now - now % HOUR, HOUR)]
        run("guard", lambda: jobs.append({"series": "guard_blocks", "scope": "all", "history": hourly_counts(Q_GUARD)}))

    run("usage", usage)

    def tools() -> None:
        h = [{"t": int(r[0]), "value": float(r[1]), "count": float(r[2])} for r in _rows(conn, Q_TOOLS, days, ws, "cc_tool_decisions") if r[1] is not None]
        jobs.append({"series": "tool_error_rate", "scope": "all", "history": _complete(h, HOUR, now)})
    run("tools", tools)

    def runs() -> None:
        by: dict[str, list[dict]] = {}
        for scope, t, cost in _rows(conn, Q_RUNS, days, ws, "cc_runs"):
            by.setdefault(scope, []).append({"t": int(t), "value": float(cost), "count": 1.0})
        for scope, h in by.items():
            if len(h) >= MIN_GROUP_RUNS:
                jobs.append({"series": "cost_per_run", "scope": scope, "history": h})
    run("runs", runs)
    return jobs


def history_days(conn: Any, now: Optional[float] = None) -> dict:
    """Per series: `{history_days, needed, enough}`. `needed` is days for the bucketed series and runs for cost per run."""
    now = now if now is not None else time.time()
    first: dict[str, Optional[float]] = {}
    runs_n = 0
    for name, sql in Q_MIN.items():
        try:
            with conn.transaction():
                r = conn.execute(sql).fetchone()
            first[name] = None if r is None or r[0] is None else r[0].timestamp()
            if name == "runs" and r is not None:
                runs_n = int(r[1] or 0)
        except Exception:  # noqa: BLE001
            first[name] = None
    out = {}
    for spec in baseline.catalogue():
        sid = spec["id"]
        src = first.get(SOURCE.get(sid, ""))
        days = 0.0 if src is None else max(0.0, (now - src) / DAY)
        if sid == "cost_per_run":
            out[sid] = {"history_days": round(days, 1), "needed": MIN_GROUP_RUNS, "unit": "runs", "have": runs_n,
                        "enough": runs_n >= MIN_GROUP_RUNS}
        else:
            out[sid] = {"history_days": round(days, 1), "needed": MIN_HISTORY_DAYS, "unit": "days", "have": round(days, 1),
                        "enough": days >= MIN_HISTORY_DAYS}
    return out


def _run_links(conn: Any, ws: Optional[str] = None) -> Callable[[dict], list]:
    """Up to five costliest runs that ended in an anomaly's window (and, for cost per run, in its group), of workspace `ws`."""
    def links(a: dict) -> list:
        try:
            with conn.transaction():
                w = ws_clause(conn, "cc_runs", ws)
                p = {"ws": ws, "a": a["window_start"], "b": a["window_end"] + 1}
                if a["series"] == "cost_per_run" and "/" in a["scope"]:
                    p["origin"], p["agent"] = a["scope"].split("/", 1)
                    rows = conn.execute(
                        f"""select run_id, cost_usd, extract(epoch from coalesce(ended_at, started_at)) from cc_runs where coalesce(origin,'') = %(origin)s and coalesce(agent_type,'') = %(agent)s
                           and coalesce(ended_at, started_at) >= to_timestamp(%(a)s) and coalesce(ended_at, started_at) < to_timestamp(%(b)s) and {w}
                           order by cost_usd desc limit 5""", p).fetchall()
                else:
                    p["b"] = a["window_end"]
                    rows = conn.execute(
                        f"""select run_id, cost_usd, extract(epoch from coalesce(ended_at, started_at)) from cc_runs where coalesce(ended_at, started_at) >= to_timestamp(%(a)s)
                           and coalesce(ended_at, started_at) < to_timestamp(%(b)s) and {w} order by cost_usd desc limit 5""", p).fetchall()
            return [{"run_id": str(r[0]), "cost_usd": float(r[1] or 0), "at": int(r[2] or 0)} for r in rows]
        except Exception:  # noqa: BLE001
            return []
    return links


def _mark_security(conn: Any, anomalies: list[dict], ws: Optional[str] = None) -> None:
    """Set `security` on the guard-block detections whose window holds a security-kind guard stop. An error leaves the
    flag true (the detection is then never suppressed): the safe side."""
    for a in anomalies:
        if a["series"] != "guard_blocks":
            continue
        try:
            with conn.transaction():
                n = conn.execute(Q_SECURITY.format(ws=ws_clause(conn, "cc_guard_events", ws)),
                                 {"a": a["window_start"], "b": a["window_end"], "ws": ws}).fetchone()[0]
            a["security"] = bool(n)
        except Exception:  # noqa: BLE001
            a["security"] = True


def escalate_hours(env: Any = None) -> int:
    """`CC_INCIDENT_ESCALATE_H`: hours open and unacknowledged before the one-time escalation (default 24; 0 or off = never)."""
    return int(baseline.lifecycle("escalation_hours", {"raw": _eff("CC_INCIDENT_ESCALATE_H", env)})["hours"])


def notifier_target(env: Any = None) -> tuple:
    """(url, kind) the notifier would use now."""
    return _eff("CC_ANOMALY_WEBHOOK_URL", env).strip(), _eff("CC_ANOMALY_WEBHOOK_KIND", env).strip().lower()


def make_notifier(env: Any = None) -> Callable[[dict], None]:
    from context_compiler.alerts import AlertManager
    mgr = AlertManager()
    url, kind = notifier_target(env)
    mgr.add_rule("incident", condition="incident", threshold=0, action=(kind if url and kind in ("slack", "webhook") else "log"),
                 target=url, cooldown=0)

    def notify(n: dict) -> None:
        verb = {"opened": "Incident opened", "reopened": "Incident reopened", "escalated": "Incident escalated",
                "unacknowledged": "Incident not acknowledged"}.get(n["kind"], "Incident")
        text = f"{verb}: INC-{n['incident_id']} {n['title']} ({n['severity']})"
        if n["kind"] == "unacknowledged":
            text += f", open and unacknowledged for {n.get('hours', 0)} hours"
        text += f", owner: {n['owner']}" if n.get("owner") else ", unassigned"
        mgr.fire("incident", "critical" if n["kind"] == "unacknowledged" and n["severity"] == "critical" else
                 {"suspected": "info", "confirmed": "warning", "critical": "critical"}.get(n["severity"], "warning"),
                 text, agent_id="")
    return notify


def plan_workspaces(conn: Any) -> dict:
    """Which workspaces this tick runs for: `{"run": [ids], "skipped": [{id, level, via, reason}]}`. The facts are gathered here
    (the active workspaces and the feature narrowings in force for each, resolved by the Rust `narrowing_resolve`, so a workspace
    override counts only where its org allows `override_at`); Rust (`detector_pass`) decides. A database without the catalog
    has just the Default workspace; a narrowings read that fails leaves that workspace on (the feature's own kill switch and the
    install level still apply, as in `feature_scope`). The Default workspace is always considered: runs and usage with no
    attribution row belong to it."""
    import json
    from context_compiler import _core, catalog, feature_control as fc
    ids: list[str] = []
    try:
        ids = [r[0] for r in conn.execute("SELECT workspace_id FROM cc_workspaces WHERE status = 'active' ORDER BY created_at, workspace_id").fetchall()]
    except Exception:  # noqa: BLE001 - no catalog schema: a local install with the one Default workspace
        conn.rollback()
    conn.rollback()
    if DEFAULT_WS not in ids:
        ids.insert(0, DEFAULT_WS)
    items = []
    for w in ids:
        try:
            off = fc.narrowings_for_workspace(conn, w, catalog.ORG_DEFAULT)
        except Exception:  # noqa: BLE001
            off = {}
        conn.rollback()
        items.append({"id": w, "scope_off": off})
    return json.loads(_core.feature_detector_pass_json(json.dumps({"feature_id": "incident_detector", "workspaces": items})))


def run_once(conn: Any, now: int, notify: Optional[Callable[[dict], None]] = None, escalate_h: Optional[int] = None,
             workspaces: Optional[list] = None) -> dict:
    """One tick on a system connection: the pass below for each workspace the feature is on for (`workspaces` overrides the
    plan, for a test or a one-workspace run). Each workspace reads only its own runs and writes its own incidents."""
    incident_store.ensure_schema(conn)
    conn.commit()
    plan = {"run": list(workspaces), "skipped": []} if workspaces is not None else plan_workspaces(conn)
    total = {"series": 0, "detections": 0, "notices": 0, "resolved": 0, "escalations": 0}
    per: dict[str, dict] = {}
    for ws in plan["run"]:
        r = _run_workspace(conn, ws, now, notify, escalate_h)
        per[ws] = r
        for k in total:
            total[k] += r[k]
    return {**total, "workspaces": per, "skipped": plan["skipped"]}


def _run_workspace(conn: Any, ws: str, now: int, notify: Optional[Callable[[dict], None]], escalate_h: Optional[int]) -> dict:
    """One workspace's pass. Reads in a read-only transaction, then writes the incident tables (rows tagged `ws`)."""
    conn.execute("SET TRANSACTION READ ONLY")
    conn.execute("SET LOCAL statement_timeout = '30s'")
    jobs = collect(conn, now, ws=ws)
    conn.rollback()
    recent: list[dict] = []
    seen_series = set()
    for j in jobs:
        seen_series.add(j["series"])
        for a in baseline.replay(j["series"], j["history"], scope=j["scope"]):
            if a["window_end"] >= now - RECENT_S:
                recent.append(a)
    _mark_security(conn, recent, ws)
    conn.rollback()
    notices = incident_store.record_anomalies(conn, recent, now, ws=ws, links=_run_links(conn, ws))
    open_rows = conn.execute("SELECT signature, extract(epoch FROM last_seen)::bigint FROM cc_incidents "
                             "WHERE workspace_id = %s AND status <> 'resolved'", (ws,)).fetchall()
    conn.rollback()
    last_seen = {sig: int(ts) for sig, ts in open_rows}
    closed: list[int] = []
    for j in jobs:
        sig = baseline.signature(j["series"], j["scope"])
        if sig in last_seen:
            n = baseline.trailing_in_baseline(j["series"], j["history"], last_seen[sig])
            closed += incident_store.auto_resolve(conn, sig, n, ws)
    try:
        hours = escalate_hours() if escalate_h is None else int(escalate_h)
    except Exception:  # noqa: BLE001 - an older core: no escalation, the rest of the tick goes on
        hours = 0
    escalations = incident_store.escalate_unacknowledged(conn, now, hours, ws) if hours > 0 else []
    notices = notices + [e for e in escalations if e["incident_id"] not in closed]
    sent = 0
    for n in notices:
        if n["incident_id"] in closed:
            continue  # opened and already back inside its baseline: nothing for a person to do
        n.setdefault("workspace_id", ws)
        if notify is not None:
            notify(n)
            sent += 1
    return {"series": len(jobs), "detections": len(recent), "notices": sent, "resolved": len(closed),
            "escalations": len(escalations)}


class AnomalyTicker:
    """The background thread. `state()` is what /api/anomaly/status reports."""

    def __init__(self, get_db: Callable[[], Any], env: Any = None, clock: Callable[[], float] = time.time):
        self._get_db = get_db
        self._env = env
        self._clock = clock
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._logged: set = set()
        self._lock = threading.Lock()
        self._state: dict = {"on": enabled(env), "interval_s": interval_s(env), "last_tick_at": None, "last_ok_at": None,
                             "last_error": None, "ticks": 0, "last_result": None}
        self._target = notifier_target(env)
        self._notify = make_notifier(env)

    def tick(self) -> None:
        """One tick; never raises. An error is logged once per exception type."""
        now = int(self._clock())
        try:
            db = self._get_db()
            if db is None or getattr(db, "read_only", False):
                raise RuntimeError("no writable database")
            target = notifier_target(self._env)
            if target != self._target:  # the admin changed the notification target: no restart needed
                self._target, self._notify = target, make_notifier(self._env)
            with db.incident_connection() as conn:
                result = run_once(conn, now, self._notify)
            with self._lock:
                self._state.update(last_tick_at=now, last_ok_at=now, last_error=None, last_result=result)
        except Exception as e:  # noqa: BLE001
            name = type(e).__name__
            if name not in self._logged:
                self._logged.add(name)
                logger.warning("anomaly tick failed (%s); logged once per error type, the tick does nothing until it recovers", name)
            with self._lock:
                self._state.update(last_tick_at=now, last_error=name)
        finally:
            with self._lock:
                self._state["ticks"] += 1

    def due(self, now: float) -> bool:
        """Re-read the live settings; True when a tick should run now. Off idles (and clears nothing)."""
        on, every = enabled(self._env), interval_s(self._env)
        with self._lock:
            self._state.update(on=on, interval_s=every)
            last = self._state["last_tick_at"]
        return on and (last is None or now - last >= every)

    def _loop(self) -> None:
        while not self._stop.wait(POLL_S):
            if self.due(self._clock()):
                self.tick()

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="cc-anomaly-tick", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def state(self) -> dict:
        with self._lock:
            return dict(self._state)
