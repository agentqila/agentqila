"""The usage-pull host (connector kinds `usage_pull_*`): a thin loop over the Rust contract (`cc_integrations::usage_pull`).

Rust decides: whether a pull is due and which window of complete UTC days to read (`pull_plan`), the exact GET of every page
(`pull_request`), whether another page follows (`pull_page`), what each attempt's outcome means, honouring `Retry-After`
on a 429 (`pull_settle`), and how the response pages become reconciliation lines (`pull_normalise`, the cc-trust parsers).
This module reads the clock and the secret reference, makes the GET calls (egress-checked, no redirects), and writes rows:
the connector's standing import (`reconcile.upsert_pulled`: idempotent, keyed provider/day/model), the run history
(`cc_usage_pull_runs`: counts and an error class, never a body, a URL or a key), the state counters and metadata-only dead
letters. A run writes data only after every page was read, so a failed run changes nothing but its own record.

Read-only toward the provider: GET requests to the usage and cost reports. The admin key is read from its reference for the
call and never stored, logged or returned."""
from __future__ import annotations

import json
import os
import time
from typing import Any, Callable, Mapping, Optional

from context_compiler import catalog
from context_compiler import integrations_core as core
from context_compiler import integrations_store as st
from context_compiler import reconcile as rc

#: One standing import per connector; these are its provider words (Rust owns the mapping).
RUN_COLS = ("run_id", "outcome", "trigger_kind", "started_at", "finished_at", "window_start", "window_end", "pages", "requests", "day_rows", "error_class")


def _state(c: Any, row: dict) -> dict:
    try:
        d = json.loads(st.get_cursor(c, row) or "{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def _plan(row: dict, state: dict, now_ms: int, force: bool = False) -> dict:
    return core.op("pull_plan", {"kind": row["kind"], "config": row["config"], "now_ms": now_ms, "last_run_ms": int(state.get("last_ok_ms") or 0),
                                 "through": state.get("through") or "", "retry_at_ms": int(state.get("retry_at_ms") or 0), "force": force})


def due(c: Any, row: dict, now_ms: int) -> bool:
    """Cheap check the worker makes every tick (no network, no lock)."""
    return bool(_plan(row, _state(c, row), now_ms).get("due"))


def _fetch(row: dict, req_name: str, plan: dict, *, env: Optional[Mapping[str, str]], get: Callable, now_ms: Callable, sleep: Callable,
           jitter: Callable) -> tuple:
    """Every page of one request kind. `(bodies, requests, error_class, reason)`; `error_class` is empty on success."""
    bodies: list = []
    requests = 0
    page: Optional[str] = None
    for _ in range(int(plan["max_pages"])):
        req = core.op("pull_request", {"kind": row["kind"], "config": row["config"], "request": req_name, "window": plan["window"], "page": page})
        if not req.get("ok"):
            return bodies, requests, "bad_request", "bad_request"
        key = core.resolve_secret(str(row["config"].get(req["auth"]["field"]) or ""), env)
        if key is None:
            return bodies, requests, "secret_unavailable", "refused"
        headers = {**req["headers"], req["auth"]["header"]: req["auth"]["prefix"] + key}
        first, attempt = now_ms(), 0
        while True:
            attempt += 1
            requests += 1
            got = get(req["url"], headers)
            s = core.op("pull_settle", {"attempt": attempt, "outcome": got.outcome, "retry_after_s": got.retry_after_s, "first_at_ms": first,
                                        "now_ms": now_ms(), "jitter_seed": jitter()})
            if s["next"] == "done":
                break
            if s["next"] == "give_up":
                return bodies, requests, s["error_class"] or "unknown", s["reason"] or "give_up"
            sleep(s["delay_ms"] / 1000.0)
        pg = core.op("pull_page", {"body": got.body})
        if not pg.get("ok"):
            return bodies, requests, "bad_response", "bad_response"
        bodies.append(got.body)
        if not pg["has_more"]:
            return bodies, requests, "", ""
        page = pg["next_page"]
    return bodies, requests, "bad_response", "too_many_pages"


def run(c: Any, row: dict, *, env: Optional[Mapping[str, str]] = None, get: Callable = core.get_once,
        now_ms: Callable[[], int] = lambda: int(time.time() * 1000), sleep: Callable = time.sleep,
        jitter: Callable[[], int] = lambda: int.from_bytes(os.urandom(4), "big"), trigger: str = "schedule") -> dict:
    """One pull of one connector on connection `c` (the caller commits). Answers `{outcome, ...}`:
    `not_due`, `busy` (another process is pulling), `ok` (`rows`, `window`), `nothing` (a quiet window) or `failed` (`error_class`)."""
    cid = row["connector_id"]
    state = _state(c, row)
    now = now_ms()
    plan = _plan(row, state, now, force=trigger == "manual")
    if not plan.get("ok"):
        return {"outcome": "failed", "error_class": "unknown_kind"}
    if not plan["due"]:
        return {"outcome": "not_due", "reason": plan["reason"]}
    if not c.execute("SELECT pg_try_advisory_xact_lock(hashtext(%s))", ("cc_usage_pull:" + cid,)).fetchone()[0]:
        return {"outcome": "busy"}
    provider = plan["provider"]
    w = plan["window"]
    run_id = c.execute("INSERT INTO cc_usage_pull_runs (connector_id, org_id, provider, trigger_kind, window_start, window_end) "
                       "VALUES (%s,%s,%s,%s,%s,%s) RETURNING run_id", (cid, row["org_id"], provider, trigger, w["start_day"], w["end_day"])).fetchone()[0]

    def finish(outcome: str, *, pages: int = 0, requests: int = 0, rows: int = 0, error_class: str = "", reason: str = "") -> dict:
        c.execute("UPDATE cc_usage_pull_runs SET outcome = %s, finished_at = NOW(), pages = %s, requests = %s, day_rows = %s, error_class = %s WHERE run_id = %s",
                  (outcome, pages, requests, rows, error_class, run_id))
        if outcome in ("ok", "nothing"):
            state.update({"last_ok_ms": now, "through": plan["through_day"], "retry_at_ms": 0})
            st.set_cursor(c, cid, json.dumps(state))
            st.record_result(c, row, delivered=True)
        else:
            state["retry_at_ms"] = now + int(plan["fail_backoff_ms"])
            st.set_cursor(c, cid, json.dumps(state))
            letter = core.op("dead_letter", {"connector_id": cid, "event_id": f"pull:{provider}:{w['start_day']}..{w['end_day']}", "event_class": "usage_pull",
                                             "error_class": error_class or "unknown", "reason": reason or "give_up", "attempts": max(requests, 1), "at_ms": now})
            st.record_result(c, row, delivered=False, error_class=letter["error_class"], dead_letter=letter)
        return {"outcome": outcome, "run_id": run_id, "window": w, "rows": rows, "pages": pages, "requests": requests, "error_class": error_class}

    got: dict = {}
    total_req = pages = 0
    for name in plan["requests"]:
        bodies, n, err, reason = _fetch(row, name, plan, env=env, get=get, now_ms=now_ms, sleep=sleep, jitter=jitter)
        total_req += n
        pages += len(bodies)
        if err:
            return finish("failed", pages=pages, requests=total_req, error_class=err, reason=reason)
        got[name] = bodies
    norm = core.op("pull_normalise", {"kind": row["kind"], **got})
    if not norm.get("ok"):
        return finish("failed", pages=pages, requests=total_req, error_class=norm.get("error_class") or "bad_response", reason="bad_response")
    rc.upsert_pulled(c, row["org_id"] or catalog.ORG_DEFAULT, norm["provider"], cid, norm["lines"], w["start_day"], w["end_day"])
    return finish("ok" if norm["lines"] else "nothing", pages=pages, requests=total_req, rows=len(norm["lines"]))


def runs(c: Any, connector_id: str, limit: int = 30) -> list:
    """The run history, newest first (metadata only)."""
    rows = c.execute(f"SELECT {', '.join(RUN_COLS)} FROM cc_usage_pull_runs WHERE connector_id = %s ORDER BY started_at DESC, run_id DESC LIMIT %s",
                     (connector_id, max(1, min(int(limit), 100)))).fetchall()
    out = []
    for r in rows:
        d = dict(zip(RUN_COLS, r))
        for k in ("started_at", "finished_at", "window_start", "window_end"):
            d[k] = d[k].isoformat() if d[k] is not None else None
        out.append(d)
    return out


def test_connection(kind: str, config: dict, env: Optional[Mapping[str, str]] = None, get: Callable = core.get_once,
                    now_ms: Callable[[], int] = lambda: int(time.time() * 1000)) -> dict:
    """Test connection: one request for one day with `limit=1`, the same call a pull makes. Answers `{ok, latency_bucket, error_class}`
    only (the response is never read or kept). A key that cannot be read is `secret_unavailable`."""
    plan = core.op("pull_plan", {"kind": kind, "config": config, "now_ms": now_ms(), "force": True})
    req = core.op("pull_request", {"kind": kind, "config": config, "request": "probe", "window": plan["probe_window"]})
    if not req.get("ok"):
        return {"ok": False, "latency_bucket": "lt_100ms", "error_class": "refused"}
    key = core.resolve_secret(str(config.get(req["auth"]["field"]) or ""), env)
    if key is None:
        return {"ok": False, "latency_bucket": "lt_100ms", "error_class": "secret_unavailable"}
    got = get(req["url"], {**req["headers"], req["auth"]["header"]: req["auth"]["prefix"] + key})
    return core.op("test_result", {"outcome": got.outcome, "latency_ms": got.ms})

