"""Stuck agents and tool calls as rule-based alerts (docs/stuck-alerts.md).

Thin wrapper: the thresholds, the settings rules (a workspace may only tighten), the episode state machine, the dedup
keys, the cooldown, the auto-resolve, the reaped-while-quiet rule and the notification rate limit are Rust
(`cc_analytics::stuck`, bound as `_core.stuck_settings` / `_core.stuck_evaluate`). This module reads rows, hands them
to the core and writes what it returns.

The periodic check runs in the dashboard process (`run_tick`, on the system connection: it reads every workspace's
families and writes each episode under its root's workspace). One transaction per tick under a try-advisory lock, so
two replicas never both raise; every read has a LIMIT and the transaction a statement timeout. With only the proxy
running (no dashboard), nothing is checked and no alert fires.

Install settings come from the environment (`CC_STUCK*`, see `install_config`); a workspace override lives in
`cc_stuck_settings` and may only tighten.
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

logger = logging.getLogger("context_compiler.stuck_alerts")

WS_DEFAULT = "ws_default"
DETECTORS = ("agent", "tool", "model")
DEFAULT_INTERVAL_S = 60.0
#: Statement timeout of one tick (SET LOCAL).
TICK_TIMEOUT_MS = 5_000
#: Open spans older than this are not candidates (the reaper closes a span idle for 30 minutes anyway).
OPEN_WINDOW_H = 24
ROOTS_LIMIT = 500
MEMBERS_LIMIT = 5_000
OPEN_TOOLS_LIMIT = 2_000
EPISODES_LIMIT = 5_000
LIST_LIMIT = 200
#: Levels below a root that belong to its family (child, grandchild, ...).
FAMILY_DEPTH = 4
#: The whole tick (reads and writes) must finish inside this budget; a tick over it is abandoned and recorded as failing.
TICK_BUDGET_S = 8.0
#: Timeout of one outbound notification (sent after the tick's transaction committed).
NOTIFY_TIMEOUT_S = 3.0
NAME_OK = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
NOTE = ("no activity for N min is a quiet signal, not a verdict: the proxy sees requests, not process exits, so it "
        "cannot tell a finished run from one that stopped or is waiting. A span idle for 30 minutes is closed by the "
        "dashboard's reaper, so no threshold exceeds 25 minutes. Alerts are checked only while the dashboard runs.")
UNAVAILABLE = "stuck alerts need a newer core build (context_compiler._core.stuck_evaluate is missing)"


def _core():
    try:
        from context_compiler import _core as core
    except Exception:  # noqa: BLE001
        return None
    return core if hasattr(core, "stuck_evaluate") and hasattr(core, "stuck_settings") else None


def _int(env: Any, name: str) -> Optional[int]:
    try:
        v = str(env.get(name, "")).strip()
        return int(v) if v else None
    except ValueError:
        return None


def _names(raw: str) -> list:
    return [n.strip() for n in str(raw or "").split(",") if n.strip()]


def _map(raw: str) -> dict:
    """`name=minutes,name=minutes` (or a JSON object) as a dict; bad entries are dropped (the core clamps)."""
    raw = str(raw or "").strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        try:
            d = json.loads(raw)
            return {str(k): int(v) for k, v in d.items() if isinstance(v, (int, float))}
        except Exception:  # noqa: BLE001
            return {}
    out = {}
    for part in raw.split(","):
        k, _, v = part.partition("=")
        try:
            out[k.strip()] = int(v)
        except ValueError:
            continue
    return out


def webhook(env: Any = os.environ) -> tuple:
    """(url, kind) of the stuck-alert channel: CC_STUCK_WEBHOOK_URL only (no fallback to another channel). ('', '')
    when none."""
    url = str(env.get("CC_STUCK_WEBHOOK_URL", "")).strip()
    kind = str(env.get("CC_STUCK_WEBHOOK_KIND", "")).strip().lower()
    return (url, kind if kind in ("slack", "webhook") else "webhook") if url else ("", "")


def install_config(env: Any = os.environ) -> dict:
    """The install-level settings object from the environment: CC_STUCK (on|off, default on), CC_STUCK_AGENT_MIN (15),
    CC_STUCK_TOOL_MIN (10), CC_STUCK_MODEL_MIN (10), CC_STUCK_TOOLS / CC_STUCK_CLIENTS / CC_STUCK_AGENT_TYPES
    (`name=min,...`), CC_STUCK_IGNORE_TOOLS / _CLIENTS / _AGENT_TYPES (comma lists), CC_STUCK_COOLDOWN_MIN (30),
    CC_STUCK_NOTIFY_PER_HOUR (5), CC_STUCK_ALLOW_WS_DISABLE (0: a workspace may not switch detection off or add
    ignores). Notifications are on only when CC_STUCK_WEBHOOK_URL is set and CC_STUCK_NOTIFY is not `off`."""
    cfg: dict = {"enabled": str(env.get("CC_STUCK", "on")).strip().lower() not in ("0", "off", "false", "no"),
                 "allow_ws_disable": str(env.get("CC_STUCK_ALLOW_WS_DISABLE", "0")).strip().lower()
                 in ("1", "on", "true", "yes"),
                 "notify": bool(webhook(env)[0]) and str(env.get("CC_STUCK_NOTIFY", "on")).strip().lower()
                 not in ("0", "off", "false", "no")}
    for key, name in (("agent_min", "CC_STUCK_AGENT_MIN"), ("tool_min", "CC_STUCK_TOOL_MIN"),
                      ("model_min", "CC_STUCK_MODEL_MIN"), ("cooldown_min", "CC_STUCK_COOLDOWN_MIN"),
                      ("notify_per_hour", "CC_STUCK_NOTIFY_PER_HOUR")):
        v = _int(env, name)
        if v is not None and v >= 0:
            cfg[key] = v
    for key, name in (("tools", "CC_STUCK_TOOLS"), ("clients", "CC_STUCK_CLIENTS"),
                      ("agent_types", "CC_STUCK_AGENT_TYPES")):
        m = {k: v for k, v in _map(env.get(name, "")).items() if v >= 0}
        if m:
            cfg[key] = m
    for key, name in (("ignore_tools", "CC_STUCK_IGNORE_TOOLS"), ("ignore_clients", "CC_STUCK_IGNORE_CLIENTS"),
                      ("ignore_agent_types", "CC_STUCK_IGNORE_AGENT_TYPES")):
        lst = _names(env.get(name, ""))
        if lst:
            cfg[key] = lst
    return cfg


def interval_s(env: Any = os.environ) -> float:
    """CC_STUCK_INTERVAL_S (default 60, at least 15)."""
    try:
        return max(15.0, float(str(env.get("CC_STUCK_INTERVAL_S", "")).strip() or DEFAULT_INTERVAL_S))
    except ValueError:
        return DEFAULT_INTERVAL_S


def resolve(workspace: Optional[dict] = None, env: Any = os.environ, core=None) -> dict:
    """The core's settings answer: `{ok, install, effective | errors, limits}`."""
    core = core or _core()
    if core is None:
        raise RuntimeError(UNAVAILABLE)
    body: dict = {"install": install_config(env)}
    if workspace is not None:
        body["workspace"] = workspace
    try:
        return json.loads(core.stuck_settings(json.dumps(body)))
    except ValueError as e:  # an unknown field or a wrong type
        return {"ok": False, "errors": [str(e)[:300]], "install": None, "limits": None}


# ---- settings store ------------------------------------------------------------------------------------------------

def load_override(conn, workspace_id: str) -> dict:
    row = conn.execute("SELECT settings FROM cc_stuck_settings WHERE workspace_id = %s", (workspace_id,)).fetchone()
    return dict(row[0]) if row and isinstance(row[0], dict) else {}


def settings_view(conn, workspace_id: str, env: Any = os.environ) -> dict:
    """GET /api/alerts/stuck/settings: install defaults, this workspace's override, the effective settings, limits."""
    ov = load_override(conn, workspace_id)
    r = resolve(ov or None, env)
    if not r.get("ok"):  # a stored override the rules no longer allow (the install tightened): the install applies
        r = {**resolve(None, env), "stored_errors": r.get("errors")}
    row = conn.execute("SELECT updated_at, updated_by FROM cc_stuck_settings WHERE workspace_id = %s",
                       (workspace_id,)).fetchone()
    return {"workspace_id": workspace_id, "install": r["install"], "override": ov, "effective": r["effective"],
            "limits": r["limits"], "stored_errors": r.get("stored_errors"),
            "updated_at": row[0].isoformat() if row else None, "updated_by": row[1] if row else None,
            "notify_channel": bool(webhook(env)[0]), "interval_s": interval_s(env)}


def save_override(conn, workspace_id: str, override: dict, actor: str, env: Any = os.environ) -> dict:
    """Validate (the core: tighten only) and store a workspace override. `{ok: False, errors}` refuses it unchanged."""
    if not isinstance(override, dict):
        return {"ok": False, "errors": ["send a JSON object of settings"]}
    r = resolve(override, env)
    if not r.get("ok"):
        return {"ok": False, "errors": r.get("errors") or ["invalid settings"]}
    conn.execute("""INSERT INTO cc_stuck_settings (workspace_id, settings, updated_at, updated_by)
                    VALUES (%s, %s::jsonb, NOW(), %s)
                    ON CONFLICT (workspace_id) DO UPDATE SET settings = EXCLUDED.settings, updated_at = NOW(),
                    updated_by = EXCLUDED.updated_by""", (workspace_id, json.dumps(override), actor[:255]))
    return {"ok": True, "effective": r["effective"]}


# ---- the periodic check --------------------------------------------------------------------------------------------

def _ms(ts) -> Optional[int]:
    return None if ts is None else int(round(ts.timestamp() * 1000))


def _ts(ms: int):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def _name(v) -> str:
    return str(v) if v and NAME_OK.fullmatch(str(v)) else ""


def _has_table(conn, name: str) -> bool:
    return conn.execute("SELECT to_regclass(%s) IS NOT NULL", (name,)).fetchone()[0]


def collect(conn, now: datetime) -> dict:
    """The core's TickIn (without settings): candidate families, open and recent episodes, closed spans, sent counts.
    A family is a root and its descendants down to FAMILY_DEPTH levels (a grandchild's activity is its root's). A
    descendant attributed to another workspace than its root's (a missing attribution counts as ws_default on both
    sides) is left out with its subtree: no foreign span, usage or tool name reaches the root's alert."""
    ws_tbl = _has_table(conn, "cc_run_workspaces")
    wsof = (lambda col: f"COALESCE((SELECT w.workspace_id FROM cc_run_workspaces w WHERE w.run_id = {col}), 'ws_default')"
            if ws_tbl else "'ws_default'")
    roots = conn.execute(f"""
        WITH RECURSIVE up AS (
            SELECT f.run_id, f.parent_run_id, 0 AS d FROM cc_runs f
            WHERE f.run_id IN (SELECT DISTINCT s.run_id FROM cc_spans s
                               WHERE s.end_time IS NULL AND s.run_id IS NOT NULL AND s.start_time >= %(since)s)
            UNION
            SELECT p.run_id, p.parent_run_id, u.d + 1 FROM up u JOIN cc_runs p ON p.run_id = u.parent_run_id
            WHERE u.d < {FAMILY_DEPTH}),
        cand AS (SELECT run_id AS root FROM up WHERE parent_run_id IS NULL
                 UNION SELECT root_run_id FROM cc_stuck_alerts WHERE resolved_at IS NULL)
        SELECT r.run_id, r.client, COALESCE(r.agent_type, ''), r.started_at, {wsof('r.run_id')}
        FROM cc_runs r JOIN cand c ON c.root = r.run_id WHERE r.parent_run_id IS NULL
        ORDER BY r.started_at DESC LIMIT {ROOTS_LIMIT}""", {"since": now - timedelta(hours=OPEN_WINDOW_H)}).fetchall()
    ids = [str(r[0]) for r in roots]
    fams: dict = {}
    for rid, client, atype, started, ws in roots:
        fams[str(rid)] = {"root_run_id": str(rid), "workspace_id": str(ws or WS_DEFAULT), "client": str(client or ""),
                          "agent_type": _name(atype), "started_ms": _ms(started), "last_usage_ms": None,
                          "last_span_ms": None, "open_spans": 0, "open_tools": [], "last_tool": None,
                          "last_subagent": None}
    members: dict = {}
    if ids:
        for run_id, root, atype in conn.execute(
                f"""WITH RECURSIVE down AS (
                        SELECT r.run_id, r.run_id AS root, ''::text AS atype, {wsof('r.run_id')} AS ws, 0 AS d
                        FROM cc_runs r WHERE r.run_id = ANY(%(ids)s::uuid[])
                        UNION ALL
                        SELECT c.run_id, d.root, COALESCE(c.agent_type, '')::text, d.ws, d.d + 1
                        FROM down d JOIN cc_runs c ON c.parent_run_id = d.run_id
                        WHERE d.d < {FAMILY_DEPTH} AND {wsof('c.run_id')} = d.ws)
                    SELECT run_id, root, atype FROM down LIMIT {MEMBERS_LIMIT}""", {"ids": ids}).fetchall():
            members[str(run_id)] = (str(root), _name(atype))
    mids = list(members)
    sub_last: dict = {}
    if mids:
        for run_id, last in conn.execute("SELECT run_id, MAX(created_at) FROM cc_llm_usage WHERE run_id = ANY(%s::uuid[]) "
                                         "GROUP BY run_id", (mids,)).fetchall():
            root, atype = members[str(run_id)]
            f, ms = fams[root], _ms(last)
            f["last_usage_ms"] = max(f["last_usage_ms"] or ms, ms)
            if str(run_id) != root:
                sub_last[root] = max(sub_last.get(root, (0, "", "")), (ms, str(run_id), atype))
        for run_id, last, n_open in conn.execute(
                "SELECT run_id, MAX(GREATEST(start_time, COALESCE(end_time, start_time))), "
                "COUNT(*) FILTER (WHERE end_time IS NULL) FROM cc_spans WHERE run_id = ANY(%s::uuid[]) GROUP BY run_id",
                (mids,)).fetchall():
            root, atype = members[str(run_id)]
            f, ms = fams[root], _ms(last)
            f["last_span_ms"] = max(f["last_span_ms"] or ms, ms)
            f["open_spans"] += int(n_open)
            if str(run_id) != root:
                sub_last[root] = max(sub_last.get(root, (0, "", "")), (ms, str(run_id), atype))
        for span_id, run_id, name, start in conn.execute(
                f"""SELECT span_id, run_id, name, start_time FROM cc_spans WHERE run_id = ANY(%s::uuid[])
                    AND kind = 'tool' AND end_time IS NULL ORDER BY start_time LIMIT {OPEN_TOOLS_LIMIT}""",
                (mids,)).fetchall():
            root, atype = members[str(run_id)]
            fams[root]["open_tools"].append({"span_id": str(span_id), "run_id": str(run_id), "name": _name(name),
                                             "agent_type": atype if str(run_id) != root else "",
                                             "start_ms": _ms(start)})
        newest: dict = {}
        for run_id, name, start in conn.execute(
                "SELECT DISTINCT ON (run_id) run_id, name, start_time FROM cc_spans WHERE run_id = ANY(%s::uuid[]) "
                "AND kind = 'tool' ORDER BY run_id, start_time DESC", (mids,)).fetchall():
            root = members[str(run_id)][0]
            if root not in newest or start > newest[root][0]:
                newest[root] = (start, _name(name))
        for root, (_, name) in newest.items():
            fams[root]["last_tool"] = name or None
    for root, (_, run_id, atype) in sub_last.items():
        fams[root]["last_subagent"] = [run_id, atype]
    eps = conn.execute(f"""SELECT dedup_key, detector, root_run_id, span_id, quiet_since, last_seen_at, threshold_min,
                                  resolved_at, workspace_id, notify_outcome, notified_at, notify_attempts
                           FROM cc_stuck_alerts
                           WHERE resolved_at IS NULL OR resolved_at >= %s ORDER BY resolved_at NULLS FIRST
                           LIMIT {EPISODES_LIMIT}""", (now - timedelta(days=1),)).fetchall()
    episodes = [{"key": k, "detector": d, "root_run_id": str(r), "span_id": str(s) if s else None,
                 "quiet_since_ms": _ms(q), "last_seen_ms": _ms(seen), "threshold_min": int(t),
                 "resolved_ms": _ms(res), "workspace_id": str(ws), "notify_outcome": out, "notified_ms": _ms(nat),
                 "notify_attempts": int(att or 0)} for k, d, r, s, q, seen, t, res, ws, out, nat, att in eps]
    open_tool_ids = {o["span_id"] for f in fams.values() for o in f["open_tools"]}
    want = [e["span_id"] for e in episodes if e["detector"] == "tool" and e["resolved_ms"] is None
            and e["span_id"] and e["span_id"] not in open_tool_ids]
    closed = {}
    if want:
        closed = {str(s): _ms(end) for s, end in conn.execute(
            "SELECT span_id, end_time FROM cc_spans WHERE span_id = ANY(%s::uuid[]) AND end_time IS NOT NULL",
            (want,)).fetchall()}
    sent = {str(ws): int(n) for ws, n in conn.execute(
        "SELECT workspace_id, COUNT(*) FROM cc_stuck_alerts WHERE notified_at >= %s AND notify_outcome = 'sent' "
        "GROUP BY 1", (now - timedelta(hours=1),)).fetchall()}
    if _has_table(conn, "cc_interventions"):  # run interventions share the workspace's hourly cap
        for ws, n in conn.execute("SELECT workspace_id, COUNT(*) FROM cc_interventions WHERE action = 'notify_owner' "
                                  "AND outcome = 'sent' AND at >= %s GROUP BY 1", (now - timedelta(hours=1),)).fetchall():
            sent[str(ws)] = sent.get(str(ws), 0) + int(n)
    return {"families": list(fams.values()), "episodes": episodes, "closed_spans": closed, "sent_last_hour": sent}


def sent_last_hour(conn, workspace_id: str) -> int:
    """Notifications SENT for a workspace in the last hour: stuck alerts and run interventions (one shared cap)."""
    n = conn.execute("SELECT COUNT(*) FROM cc_stuck_alerts WHERE workspace_id = %s AND notified_at >= NOW() - interval '1 hour' "
                     "AND notify_outcome = 'sent'", (workspace_id,)).fetchone()[0]
    if _has_table(conn, "cc_interventions"):
        n += conn.execute("SELECT COUNT(*) FROM cc_interventions WHERE workspace_id = %s AND action = 'notify_owner' "
                          "AND outcome = 'sent' AND at >= NOW() - interval '1 hour'", (workspace_id,)).fetchone()[0]
    return int(n)


def workspace_settings(conn, env: Any = os.environ, core=None) -> tuple:
    """(default effective settings, {workspace: effective}) from the install config and the stored overrides. A stored
    override the rules no longer allow falls back to the install settings (logged)."""
    base = resolve(None, env, core)["effective"]
    out = {}
    for ws, ov in conn.execute("SELECT workspace_id, settings FROM cc_stuck_settings LIMIT 10000").fetchall():
        r = resolve(ov if isinstance(ov, dict) else {}, env, core)
        if r.get("ok"):
            out[str(ws)] = r["effective"]
        else:
            logger.warning("stuck settings of workspace %s no longer valid; install settings apply", ws)
    return base, out


#: The last ticks of this process (GET /api/alerts/stuck shows them): when, the last success, a short error code.
STATUS: dict = {"last_tick_at": None, "last_ok_at": None, "last_error": None, "fail_count": 0, "available": None}


def _status(ok: bool, error: Optional[str] = None) -> None:
    STATUS["last_tick_at"] = datetime.now(timezone.utc).isoformat()
    if ok:
        STATUS.update(last_ok_at=STATUS["last_tick_at"], last_error=None, fail_count=0)
    else:
        STATUS.update(last_error=error, fail_count=int(STATUS["fail_count"]) + 1)


class _Budget:
    """The tick's overall time budget: each statement gets at most the time left (SET LOCAL statement_timeout)."""

    def __init__(self, conn, seconds: float):
        import time
        self.conn, self.end, self._t = conn, time.monotonic() + seconds, time.monotonic

    def arm(self) -> None:
        left_ms = int((self.end - self._t()) * 1000)
        if left_ms <= 50:
            raise TimeoutError("budget")
        self.conn.execute(f"SET LOCAL statement_timeout = {min(TICK_TIMEOUT_MS, left_ms)}")


def run_tick(conn, now: Optional[datetime] = None, env: Any = os.environ,
             notify: Optional[Callable[[dict], str]] = None, core=None, budget_s: float = TICK_BUDGET_S) -> dict:
    """One tick on a system connection: lock, read, evaluate (core), write, commit; then, outside the transaction,
    send the notifications (synchronously, NOTIFY_TIMEOUT_S each) and record each REAL outcome. `now` defaults to the
    database clock. A tick over `budget_s` is abandoned (rolled back: nothing partial is written) and recorded as
    failing with the code `budget`; a statement timeout as `timeout`."""
    import psycopg
    core = core or _core()
    STATUS["available"] = core is not None
    if core is None:
        _status(False, "no_core")
        return {"skipped": "no_core"}
    b = _Budget(conn, budget_s)
    try:
        b.arm()
        if not conn.execute("SELECT pg_try_advisory_xact_lock(hashtextextended('cc_stuck_check', 0))").fetchone()[0]:
            conn.rollback()
            _status(True)
            return {"skipped": "locked"}
        now = now or conn.execute("SELECT now()").fetchone()[0]
        default, per_ws = workspace_settings(conn, env, core)
        b.arm()
        tick = {"now_ms": _ms(now), "default": default, "settings": per_ws, **collect(conn, now)}
        out = json.loads(core.stuck_evaluate(json.dumps(tick)))
        b.arm()
        to_notify = []
        for r in out["raise"]:
            row = conn.execute(
                """INSERT INTO cc_stuck_alerts (dedup_key, workspace_id, detector, root_run_id, run_id, span_id, tool,
                       agent_type, client, quiet_since, raised_at, last_seen_at, age_s, threshold_min, severity)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (dedup_key) DO NOTHING RETURNING id""",
                (r["key"], r["workspace_id"], r["detector"], r["root_run_id"], r["run_id"] or None, r["span_id"],
                 r["tool"] or None, r["agent_type"] or None, r["client"][:32], _ts(r["quiet_since_ms"]), now, now,
                 int(r["age_s"]), int(r["threshold_min"]), r["severity"])).fetchone()
            if row is not None and r["notify"]:
                to_notify.append((row[0], r))
        for u in out["update"]:
            conn.execute("UPDATE cc_stuck_alerts SET age_s = %s, severity = %s, last_seen_at = %s "
                         "WHERE dedup_key = %s AND resolved_at IS NULL", (int(u["age_s"]), u["severity"], now, u["key"]))
        for z in out["resolve"]:
            conn.execute("UPDATE cc_stuck_alerts SET resolved_at = %s, resolve_reason = %s, quiet_s = %s "
                         "WHERE dedup_key = %s AND resolved_at IS NULL", (now, z["reason"], int(z["quiet_s"]), z["key"]))
        for key in out.get("renotify") or []:
            row = conn.execute(
                """SELECT id, dedup_key, workspace_id, detector, root_run_id::text, COALESCE(run_id::text, ''),
                          span_id::text, tool, COALESCE(agent_type, ''), client, age_s, threshold_min, severity
                   FROM cc_stuck_alerts WHERE dedup_key = %s""", (key,)).fetchone()
            if row:
                to_notify.append((row[0], dict(zip(("key", "workspace_id", "detector", "root_run_id", "run_id", "span_id",
                                                    "tool", "agent_type", "client", "age_s", "threshold_min",
                                                    "severity"), row[1:]))))
        conn.commit()
    except (psycopg.errors.QueryCanceled, TimeoutError) as e:
        conn.rollback()
        _status(False, "budget" if isinstance(e, TimeoutError) else "timeout")
        return {"skipped": STATUS["last_error"]}
    except Exception:
        conn.rollback()
        _status(False, "error")
        raise
    sent = 0
    if to_notify and notify is not None:
        outcomes = []
        for rid, r in to_notify:  # outside the transaction: a slow receiver never holds the lock or a row
            try:
                outcome = notify(r) or "failed"
            except Exception:  # noqa: BLE001
                outcome = "failed"
            outcomes.append((outcome[:32], rid))
            sent += outcome == "sent"
        conn.execute("SET LOCAL statement_timeout = 2000")
        for outcome, rid in outcomes:
            conn.execute("UPDATE cc_stuck_alerts SET notified_at = now(), notify_outcome = %s, "
                         "notify_attempts = notify_attempts + 1 WHERE id = %s", (outcome, rid))
        conn.commit()
    _status(True)
    return {"raised": len(out["raise"]), "updated": len(out["update"]), "resolved": len(out["resolve"]),
            "deferred": out.get("deferred", 0), "notified": sent, "renotified": len(out.get("renotify") or [])}


def notice_text(r: dict) -> str:
    """The outbound message: ids, validated names and minutes only."""
    mins = max(0, int(r.get("age_s", 0)) // 60)
    what = {"agent": "has had no activity", "tool": "has a tool call open", "model": "has had no model reply"}
    tool = f"; tool: {r['tool']}" if r.get("tool") else ""
    who = f" (agent type {r['agent_type']})" if r.get("agent_type") else ""
    return (f"Stuck {r['detector']} [{r['severity']}]: run {r['root_run_id'][:8]}{who} {what.get(r['detector'], '')} "
            f"for {mins} min{tool}; workspace {r['workspace_id']}. The proxy cannot tell a finished run from a crashed one.")


def _payload(r: dict, kind: str, text: Optional[str] = None) -> dict:
    text = text or notice_text(r)
    sev = "critical" if r.get("severity") == "critical" else "warning"
    if kind == "slack":
        return {"attachments": [{"color": "#ff0000" if sev == "critical" else "#ff9900", "title": "AQ stuck alert",
                                 "text": text}]}
    return {"rule": "stuck", "severity": sev, "message": text, "detector": r.get("detector"),
            "run_id": r.get("root_run_id"), "workspace_id": r.get("workspace_id")}


def send_notice(r: dict, url: str, kind: str = "webhook", timeout: float = NOTIFY_TIMEOUT_S, opener=None,
                text: Optional[str] = None) -> str:
    """POST one notice and return its REAL outcome: `sent` (2xx), `refused_by_outbound_policy` (not an allowed
    target: private, link-local, metadata or non-http(s); a redirect is never followed), `timeout`, `failed`."""
    import socket
    import urllib.error
    import urllib.request
    from context_compiler.outbound_url import outbound_allowed, pinned_opener
    if opener is None and not outbound_allowed(url):
        return "refused_by_outbound_policy"
    req = urllib.request.Request(url, data=json.dumps(_payload(r, kind, text)).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    op = opener or pinned_opener(follow_redirects=False)  # F-08: the validated address; a 3xx is an error
    try:
        with op.open(req, timeout=timeout) as resp:
            return "sent" if 200 <= resp.status < 300 else "failed"
    except urllib.error.HTTPError:
        return "failed"
    except (socket.timeout, TimeoutError):
        return "timeout"
    except urllib.error.URLError as e:
        if isinstance(e.reason, (socket.timeout, TimeoutError)):
            return "timeout"
        return "refused_by_outbound_policy" if "outbound" in str(e.reason).lower() else "failed"
    except Exception as e:  # noqa: BLE001
        return "refused_by_outbound_policy" if type(e).__name__ == "OutboundUrlError" else "failed"


def make_notifier(env: Any = os.environ) -> Optional[Callable[[dict], str]]:
    """A synchronous notifier (send_notice to CC_STUCK_WEBHOOK_URL), or None when no channel is set."""
    url, kind = webhook(env)
    if not url:
        return None
    return lambda r: send_notice(r, url, kind)


# ---- the read route ------------------------------------------------------------------------------------------------

def list_alerts(conn, state: str, days: int, workspace: Optional[str], clients: Optional[list], now=None,
                workspaces: Optional[list] = None) -> dict:
    """GET /api/alerts/stuck: open episodes (newest first) or those resolved within `days`. `workspace` (shared mode)
    keeps only that workspace's rows; None = every workspace (local mode, labelled). `workspaces` (a view level's set,
    a department's or the organization's) keeps the rows of exactly those workspaces."""
    now = now or datetime.now(timezone.utc)
    where = ["resolved_at IS NULL"] if state == "open" else ["resolved_at >= %(since)s"]
    params: dict = {"since": now - timedelta(days=days)}
    if workspaces is not None:
        where.append("workspace_id = ANY(%(wss)s::text[])")
        params["wss"] = [str(w) for w in workspaces]
    elif workspace is not None:
        where.append("workspace_id = %(ws)s")
        params["ws"] = workspace
    if clients is not None:
        where.append("client = ANY(%(clients)s::text[])")
        params["clients"] = list(clients)
    rows = conn.execute(
        f"""SELECT dedup_key, workspace_id, detector, root_run_id, run_id, span_id, tool, agent_type, client,
                   quiet_since, raised_at, last_seen_at, age_s, threshold_min, severity, resolved_at, resolve_reason,
                   quiet_s, notified_at, notify_outcome
            FROM cc_stuck_alerts WHERE {' AND '.join(where)}
            ORDER BY {'raised_at' if state == 'open' else 'resolved_at'} DESC LIMIT {LIST_LIMIT + 1}""",
        params).fetchall()
    out = []
    for (key, ws, det, root, run, span, tool, atype, client, since, raised, seen, age, thr, sev, res, reason, quiet_s,
         notified, outcome) in rows[:LIST_LIMIT]:
        out.append({"key": key, "workspace_id": ws, "detector": det, "root_run_id": str(root),
                    "run_id": str(run) if run else str(root), "span_id": str(span) if span else None,
                    "tool": _name(tool) or None, "agent_type": _name(atype) or None, "client": client or "",
                    "quiet_since": since.isoformat(), "raised_at": raised.isoformat(), "last_seen_at": seen.isoformat(),
                    "age_s": int(age), "threshold_min": int(thr), "severity": sev,
                    "resolved_at": res.isoformat() if res else None, "resolve_reason": reason,
                    "quiet_s": quiet_s, "notified": outcome if notified else None})
    d = {"state": state, "days": days, "count": len(out), "truncated": len(rows) > LIST_LIMIT, "alerts": out,
         "note": NOTE, "check": dict(STATUS), "available": _core() is not None}
    if workspace is None and workspaces is None:  # org-wide: say which workspaces suppress alerts by their override (counts only)
        sup = []
        for ws, ov in conn.execute("SELECT workspace_id, settings FROM cc_stuck_settings LIMIT 1000").fetchall():
            ov = ov if isinstance(ov, dict) else {}
            n = sum(len(ov.get(k) or []) for k in ("ignore_tools", "ignore_clients", "ignore_agent_types"))
            if n or ov.get("enabled") is False:
                sup.append({"workspace_id": str(ws), "ignore_entries": n, "disabled": ov.get("enabled") is False})
        d["suppressed"] = sup
    return d
