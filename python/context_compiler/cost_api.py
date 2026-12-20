"""Account › Cost and workspace budget routes of C3 R2 slice 4 (spec 7.1). Registered by dashboard/server.py with one
call (register_routes); every route is in ROUTE_PERMISSIONS and ROUTE_SCOPES (the ScopeGuard has already checked
org admin (`account`) or membership (`ws_member`) before a handler runs).

Every number comes from one source (spec 7.2): spend, requests and provider cache savings are `cc_llm_usage` priced
by cc_rules::spend (cost_store's queries, the workspace being the root run's), compression savings are
`cc_runs.compression_usd_saved`, and budget status and forecast are budget.rs' answers (budgets.status_of
and its forecast_micros) over the period's usage total. Python converts a priced dollar figure to integer micro-dollars
and decides nothing. Budget and cost-setting writes are audited by cost_store in the same transaction. Errors are fixed
messages (no driver text, which can carry the DSN)."""
from __future__ import annotations

import logging
import math
import re
import time
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import budgets, privacy_stage
from context_compiler import cost_store as cs
from context_compiler import spend as sp
from context_compiler.catalog_api import _bad, _json_body, _principal_dict

logger = logging.getLogger("context_compiler.cost_api")

FAIL_CLOSED_FLOOR = 1_000_000
MAX_ROWS = 1000
WS_ID = re.compile(r"^ws_[A-Za-z0-9_]{1,45}$")
#: The windows a page may ask for: the current budget period (UTC calendar month) or the last N days.
WINDOWS = {"period": None, "7d": 7, "30d": 30, "90d": 90}
#: A budget or setting change reaches every proxy replica with the next 1 s sync (spec 6.2, 14).
APPLIES_WITHIN_S = 2
_STATUS = {"workspace_not_found": 404, "workspace_archived": 409, "cost_tables_not_ready": 503,
           "audit_unavailable": 503, "department_not_found": 404, "department_archived": 409,
           "exceeds_department_headroom": 409}
DEPT_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,48}$")


def _is_org_admin() -> bool:
    """The signed-in role holds the organization Manage ceiling; no role at all (a local install with no sign-in) is the one
    admin of that install."""
    role = str(_principal_dict().get("role") or "")
    if not role:
        return True
    from context_compiler.dashboard import permissions
    return permissions.org_admin(role)


def micros(usd: Any) -> int:
    """A priced dollar figure (spend.price's float) as integer micro-dollars: the float's exact value rounded half
    to even, so it always equals the 6-decimal `*_usd` figure beside it (`usd * 1e6` rounds the product first and
    can land a micro-dollar off). A non-finite figure is refused (ValueError), never shown as a number."""
    v = float(usd or 0.0)
    if not math.isfinite(v):
        raise ValueError("non-finite dollar figure")
    return int(round(Fraction(v) * 1_000_000))


def _usd(v: Any) -> float:
    return round(float(v or 0.0), 6)


def window_since(window: str, now: float) -> Optional[datetime]:
    """The start of `window` at `now` (the period's start from budget.rs' period_of); None for an unknown window."""
    if window not in WINDOWS:
        return None
    days = WINDOWS[window]
    if days is None:
        return datetime.fromtimestamp(budgets.period_of(now)["start_s"], timezone.utc)
    return datetime.fromtimestamp(now, timezone.utc) - timedelta(days=days)


def _figures(s: Optional[dict], compression: float = 0.0) -> dict:
    s = s or sp.empty()
    return {"spend_usd": _usd(s["cost_usd"]), "spend_micros": micros(s["cost_usd"]), "requests": int(s["requests"]),
            "cache_savings_usd": _usd(s["cache_savings"]), "compression_savings_usd": _usd(compression),
            "unpriced_requests": int(s["unpriced_requests"]), "approximate": bool(s["approximate"])}


def _split_fields(rows: list) -> dict:
    """The split figures of rows (cost_store.output_split_rows dicts). Dollars are tokens x that model's output price
    per million (cost_tracker's table, the Rust spend's twin; an unpriced model is 0, as spend counts it unpriced),
    summed per row group (tokens of an unpriced model are counted but their dollars are 0), so they add up to the output part of the same rows' cost."""
    from context_compiler.cost_tracker import _lookup
    th = ac = an = est = un = 0
    usd = [0.0, 0.0, 0.0]
    for r in rows:
        p = _lookup(r["model"])
        price = (p["output"] / 1e6) if p else 0.0
        th, ac, an = th + r["thinking"], ac + r["acting"], an + r["answering"]
        est, un = est + r["estimated"], un + r["unsplit"]
        for i, k in enumerate(("thinking", "acting", "answering")):
            usd[i] += r[k] * price
    split = th + ac + an
    return {"thinking_usd": round(usd[0], 12), "acting_usd": round(usd[1], 12), "answering_usd": round(usd[2], 12),
            "thinking_tokens": th, "acting_tokens": ac, "answering_tokens": an, "unsplit_tokens": un,
            "estimated_share": (est / split) if split else 0.0}


def _split_block(rows: list, hide: Optional[dict] = None) -> dict:
    """`{output_split, by_model, by_harness}` of the split rows of one scope (a workspace, the unattributed rows or
    all of them). `hide` ({"model"|"harness": {key: shown key}}, aggregate-only): the groups the minimum group size hid
    are summed under the key they are shown as, so the split still adds up to the output_split."""
    def by(key: str) -> list:
        groups: dict = {}
        shown = (hide or {}).get(key) or {}
        for r in rows:
            groups.setdefault(shown.get(r[key], r[key]), []).append(r)
        out = [{key: k, **_split_fields(g)} for k, g in groups.items()]
        out.sort(key=lambda x: (-(x["thinking_tokens"] + x["acting_tokens"] + x["answering_tokens"]
                                  + x["unsplit_tokens"]), x[key]))
        return out[:MAX_ROWS]
    return {"output_split": _split_fields(rows), "by_model": by("model"), "by_harness": by("harness")}


def _daily(days: Optional[dict]) -> list:
    """`[{day, spend_usd, requests, cache_savings_usd}]` by day (UTC)."""
    return [{"day": d, "spend_usd": _usd(s["cost_usd"]), "requests": int(s["requests"]),
             "cache_savings_usd": _usd(s["cache_savings"])} for d, s in sorted((days or {}).items())][:MAX_ROWS]


def _book_def(b: dict) -> dict:
    return {"workspace": b["workspace_id"], "limit_usd": b["limit_usd"], "warn_pct": b["warn_pct"],
            "enforce": b["enforce"]}


def _status(b: Optional[dict], spent_micros: int, now: float, fail: str) -> dict:
    """budget.rs' status over the period's usage total, with or without a stored budget. Its `forecast_micros` is the
    workspace's forecast everywhere (the run-rate, or the period spend when the workspace is blocked: it cannot grow)."""
    return budgets.status_of(_book_def(b) if b else None, spent_micros, now, fail)


def _budget(b: Optional[dict], status: dict) -> Optional[dict]:
    """A stored budget with its status (`_status`), or None."""
    if b is None:
        return None
    return {"limit_usd": b["limit_usd"], "warn_pct": b["warn_pct"], "enforce": b["enforce"], "period": b["period"],
            "updated_at": b["updated_at"], "updated_by": b["updated_by"], "status": status}


def _workspaces(conn: Any) -> list:
    """`[(workspace_id, name, status)]` of every workspace, archived included (they keep their history)."""
    return conn.execute("SELECT workspace_id, name, status FROM cc_workspaces ORDER BY name, workspace_id").fetchall()


def _fail_mode(conn: Any) -> str:
    try:
        return cs.get_settings(conn)["cost_rules_fail"]
    except cs.CostWriteError:
        return "open"


def _period_spend(conn: Any, window: str, since: datetime, now: float, by_ws: dict,
                  workspace_id: Optional[str] = None) -> tuple:
    """(period start, {workspace: Spend} of the period): the window's answer when the window is the period."""
    start = window_since("period", now)
    if window == "period":
        return start, by_ws
    return start, cs.workspace_spend(conn, start, workspace_id)


def _defs() -> dict:
    """The shared definitions of the figures this view shows (cc_observe::metric_defs). `blocked` here counts the budget
    enforcement outcomes (`blocked_scope: budget`), not the guard's blocked requests."""
    from context_compiler import metric_defs
    return metric_defs.definitions("spend", "requests", "budget_metered")


def org_cost(conn: Any, window: str, now: float) -> dict:
    """GET /api/account/cost: one row per workspace, the unattributed row, org totals, a daily series each."""
    since = window_since(window, now)
    spend = cs.workspace_spend(conn, since)
    daily = cs.daily_spend(conn, since)
    compression = cs.compression_savings(conn, since)
    events = cs.outcome_counts(conn, since)
    split_rows = cs.output_split_rows(conn, since)
    period_start, period = _period_spend(conn, window, since, now, spend)
    fail = _fail_mode(conn)
    budget_of = {b["workspace_id"]: b for b in cs.list_budgets(conn)}
    known = _workspaces(conn)
    ids = {ws for ws, _, _ in known}
    extra = sorted(k for k in set(spend) | set(compression) if k and k not in ids)  # usage of a removed workspace
    rows = []
    ao = {w: privacy_stage.of(conn, w).min_group_size for w in privacy_stage.any_aggregate_only_workspaces(conn)}
    if not privacy_stage.any_aggregate_only_known():  # never read (cold start / only errors): fail closed, floor 1e6
        ao = {w: FAIL_CLOSED_FLOOR for w in {*ids, *extra, ""}}
    for ws, name, status in [*known, *((k, k, None) for k in extra)]:
        spent = micros((period.get(ws) or sp.empty())["cost_usd"])
        b = budget_of.get(ws)
        st = _status(b, spent, now, fail)
        row = {"workspace_id": ws, "name": name, **({"status": status} if status else {}),
               **_figures(spend.get(ws), compression.get(ws, 0.0)),
               "forecast_micros": st["forecast_micros"], "period_spend_micros": spent,
               "warned": int(events.get(ws, {}).get("warned", 0)),
               "blocked": int(events.get(ws, {}).get("blocked", 0)),
               "budget": _budget(b, st), "daily": _daily(daily.get(ws)),
               **_split_block([r for r in split_rows if r["ws"] == ws])}
        if ws in ao:  # an aggregate-only workspace: groups floored, no series, everything withheld when it is small
            if _population(conn, since, ws) < max(int(ao[ws]), 2):
                _blank(row, ao[ws])
            else:
                row.update(_floor_split(conn, since, ws, [r for r in split_rows if r["ws"] == ws], ao[ws]))
                row["daily"] = []
        rows.append(row)
    un = spend.get("")
    total = sp.merge(spend.values())
    # The org forecast: the sum of budget.rs' per-workspace forecasts (every workspace row, before the MAX_ROWS cut);
    # a blocked workspace counts at its period spend (budget.rs, spec §14). None only when the binding failed.
    forecast = sum(r["forecast_micros"] or 0 for r in rows)
    out = {"window": window, "since": since.isoformat(), "period": budgets.period_of(now)["key"],
           "period_start": period_start.isoformat(), "cost_rules_fail": fail,
           "definitions": _defs(), "blocked_scope": "budget",
           "workspaces": rows[:MAX_ROWS], "compression_scope": cs.compression_scope(conn, since),
           "unattributed": _figures(un) | {"daily": _daily(daily.get(""))}
           | _split_block([r for r in split_rows if r["ws"] == ""]),
           "totals": _figures(total, sum(compression.values()))
           | {"forecast_micros": forecast, "forecast_usd": _usd(Fraction(forecast, 1_000_000))}
           | _split_block(split_rows)}
    if ao:  # org-wide figures mix in aggregate-only workspaces: the largest floor, people = MAX over workspaces
        floor = max(ao.values())
        if _population(conn, since, None) < max(int(floor), 2):
            _blank(out["totals"], floor)
            _blank(out["unattributed"], floor)
        else:
            out["totals"] |= _floor_split(conn, since, None, split_rows, floor)
            out["totals"]["daily"] = []
            out["unattributed"] |= {"daily": [], "by_model": [], "by_harness": []}
    return out


def _breakdown(spends: dict, key: str, cap: bool = True) -> list:
    rows = [{key: k, **_figures(s)} for k, s in spends.items()]
    rows.sort(key=lambda r: (-r["spend_micros"], r[key]))
    return [{k: v for k, v in r.items() if k != "compression_savings_usd"} for r in rows][:MAX_ROWS if cap else None]


#: The figures of a model row that add up into the "(hidden)" row.
_MODEL_FIELDS = ("spend_usd", "spend_micros", "requests", "cache_savings_usd", "unpriced_requests")


_HEADLINE = ("spend_usd", "spend_micros", "requests", "cache_savings_usd", "compression_savings_usd",
             "unpriced_requests", "approximate", "forecast_micros", "forecast_usd", "period_spend_micros", "warned",
             "blocked", "budget", "reconciliation", "output_split")


def _blank(out: dict, min_size: int) -> dict:
    """An aggregate-only read of fewer people than the floor: every headline figure (spend, requests, outcomes, budget,
    reconciliation, split totals), group and series is withheld; identifiers stay."""
    for k in _HEADLINE:
        if k in out:
            out[k] = None
    for k in ("models", "daily", "by_model", "by_harness"):
        if k in out:
            out[k] = []
    out["group_floor"] = {"min_group_size": int(min_size), "suppressed": True}
    return out


def _population(conn: Any, since: Any, workspace_id: Optional[str]) -> int:
    from context_compiler import group_floor_wire as gfw
    return gfw.population(cs.people_triples(conn, since, "''", workspace_id))


def _floor_models(conn: Any, since: Any, workspace_id: str, min_size: int) -> tuple:
    """(model rows, result) of an aggregate-only workspace: models behind fewer than `min_size` people are one
    "(hidden)" row (group_floor_wire; the Rust reducer decides). No rows when no model may be shown."""
    from context_compiler import group_floor_wire as gfw
    full = _breakdown(cs.model_spend(conn, since, workspace_id), "model", cap=False)
    rows, res = gfw.apply_to_rows(full, "model", _MODEL_FIELDS, cs.people_triples(conn, since, "COALESCE(m.model, '')",
                                                                                     workspace_id), min_size)
    for r in rows:
        if r["model"] == gfw.HIDDEN:
            r["approximate"] = any(f["approximate"] for f in full if res["folded_into"].get(f["model"]) == gfw.HIDDEN)
    rows.sort(key=lambda r: (r["model"] == gfw.HIDDEN, -(r["spend_micros"] or 0), r["model"]))
    return rows[:MAX_ROWS], res


def _floor_split(conn: Any, since: Any, workspace_id: Optional[str], split_rows: list, min_size: int) -> dict:
    """The `_split_block` of aggregate-only rows (one workspace, or `None`: every workspace of an org view): by_model
    and by_harness each have their own floor (people per model, per harness); hidden groups are summed under the key
    they are shown as, so the split still adds up; a floor that shows nothing leaves that list empty."""
    from context_compiler import group_floor_wire as gfw
    hide, empty = {}, {}
    for key, dim in (("model", "COALESCE(m.model, '')"), ("harness", "COALESCE(m.harness, '')")):
        tokens: dict = {}
        for r in split_rows:
            tokens[r[key]] = tokens.get(r[key], 0) + r["thinking"] + r["acting"] + r["answering"] + r["unsplit"]
        _rows, res = gfw.apply_to_rows([{key: k, "tokens": v} for k, v in tokens.items()], key, ("tokens",),
                                       cs.people_triples(conn, since, dim, workspace_id), min_size)
        hide[key], empty[key] = res.get("folded_into") or {}, bool(res["suppressed_all"])
    block = _split_block(split_rows, hide)
    for key in ("model", "harness"):
        if empty[key]:
            block["by_" + key] = []
    return block


def workspace_cost(conn: Any, workspace_id: str, window: str, now: float, custodian: bool = False) -> Optional[dict]:
    """GET /api/account/cost/{workspace_id}: by principal, by model, daily; budget status; ledger vs usage for the
    period. None for an unknown workspace. In an aggregate-only workspace the `principals` key is left out unless the
    caller is the custodian."""
    row = conn.execute("SELECT name, status FROM cc_workspaces WHERE workspace_id = %s", (workspace_id,)).fetchone()
    if row is None:
        return None
    since = window_since(window, now)
    spend = cs.workspace_spend(conn, since, workspace_id)
    period_start, period = _period_spend(conn, window, since, now, spend, workspace_id)
    spent = micros((period.get(workspace_id) or sp.empty())["cost_usd"])
    key = budgets.period_of(now)["key"]
    ledger = cs.ledger_totals(conn, key).get(workspace_id) or {"micros": 0, "requests": 0, "replicas": 0}
    diff = (ledger["micros"] - spent) / spent * 100 if spent else (0.0 if ledger["micros"] == 0 else None)
    events = cs.outcome_counts(conn, since).get(workspace_id, {})
    b = cs.get_budget(conn, workspace_id)
    st = _status(b, spent, now, _fail_mode(conn))
    ao = not custodian and privacy_stage.of(conn, workspace_id).mode == "aggregate_only"
    split_rows = cs.output_split_rows(conn, since, workspace_id)
    daily = _daily(cs.daily_spend(conn, since, workspace_id).get(workspace_id))
    small = False
    if ao:  # the minimum group size: every grouped figure is floored, and the whole read when the population is small
        min_size = privacy_stage.of(conn, workspace_id).min_group_size
        small = _population(conn, since, workspace_id) < max(int(min_size), 2)
        models, split = ([], _split_block([])) if small else (
            _floor_models(conn, since, workspace_id, min_size)[0], _floor_split(conn, since, workspace_id, split_rows, min_size))
        daily = []  # no time series in this mode: a day of few people is not a group
    else:
        models, split = _breakdown(cs.model_spend(conn, since, workspace_id), "model"), _split_block(split_rows)
    out = {"workspace_id": workspace_id, "name": row[0], "status": row[1], "window": window,
            "since": since.isoformat(), "period": key, "period_start": period_start.isoformat(),
            "definitions": _defs(), "blocked_scope": "budget",
            "compression_scope": cs.compression_scope(conn, since),
            **_figures(spend.get(workspace_id), cs.compression_savings(conn, since, workspace_id).get(workspace_id, 0)),
            "forecast_micros": st["forecast_micros"], "period_spend_micros": spent,
            "warned": int(events.get("warned", 0)), "blocked": int(events.get("blocked", 0)),
            "budget": _budget(b, st),
            "principals": _breakdown(cs.principal_spend(conn, since, workspace_id), "principal_id"),
            "models": models,
            "daily": daily,
            **split,
            "reconciliation": {"period": key, "ledger_usd": _usd(ledger["micros"] / 1_000_000),
                               "ledger_micros": ledger["micros"], "ledger_requests": ledger["requests"],
                               "replicas": ledger["replicas"], "usage_usd": _usd(spent / 1_000_000),
                               "usage_micros": spent,
                               "diff_pct": None if diff is None else round(diff, 4)}}
    if ao:
        del out["principals"]
        if small:
            _blank(out, min_size)
            out["by_model"], out["by_harness"] = [], []
    return out


def budgets_with_status(conn: Any, now: float) -> dict:
    """GET /api/account/budgets: every budget with budget.rs' status for the current period. Each row is the stored
    budget with the workspace's own state as `workspace_status` (active | archived) and budget.rs' status as
    `budget_status`, so neither hides the other."""
    start = window_since("period", now)
    period = cs.workspace_spend(conn, start)
    fail = _fail_mode(conn)
    out = []
    for b in cs.list_budgets(conn)[:MAX_ROWS]:
        spent = micros((period.get(b["workspace_id"]) or sp.empty())["cost_usd"])
        row = {k: v for k, v in b.items() if k != "status"}
        out.append({**row, "workspace_status": b.get("status"),
                    "budget_status": budgets.status_of(_book_def(b), spent, now, fail)})
    return {"period": budgets.period_of(now)["key"], "cost_rules_fail": fail, "budgets": out}


def department_budgets_with_status(conn: Any, now: float) -> dict:
    """GET /api/account/department-budgets: each department budget with scope_ladders' status (limit, spent, headroom,
    allocated to its workspaces, what is left to allocate) for the current period."""
    from context_compiler import scope_ladders
    since = window_since("period", now)
    spend = cs.workspace_spend(conn, since)
    out = []
    for b in cs.list_department_budgets(conn)[:MAX_ROWS]:
        members = [r[0] for r in conn.execute("SELECT workspace_id FROM cc_workspace_departments WHERE department_id = %s",
                                              (b["department_id"],)).fetchall()]
        st = scope_ladders.department_budget(conn, b["department_id"], {w: float((spend.get(w) or {}).get("cost_usd", 0.0)) for w in members})
        out.append({**b, "budget_status": st})
    return {"period": budgets.period_of(now)["key"], "department_budgets": out,
            "options": scope_ladders.op("department_status").get("options", {})}


def member_budget(conn: Any, workspace_id: str, now: float) -> Optional[dict]:
    """GET /api/w/{workspace_id}/budget: this period for members (read only)."""
    row = conn.execute("SELECT name FROM cc_workspaces WHERE workspace_id = %s", (workspace_id,)).fetchone()
    if row is None:
        return None
    start = window_since("period", now)
    s = cs.workspace_spend(conn, start, workspace_id).get(workspace_id)
    spent = micros((s or sp.empty())["cost_usd"])
    b = cs.get_budget(conn, workspace_id)
    fail = _fail_mode(conn)
    status = _status(b, spent, now, fail)
    p = budgets.period_of(now)
    return {"workspace_id": workspace_id, "name": row[0], "period": p["key"], "period_start": start.isoformat(),
            **_figures(s, cs.compression_savings(conn, start, workspace_id).get(workspace_id, 0)),
            "spent_micros": spent, "limit_micros": status.get("limit_micros") if b else None,
            "pct": status.get("pct") if b else None, "forecast_micros": status["forecast_micros"],
            "resets_at_s": p["end_s"], "enforce": b["enforce"] if b else None,
            "warn_pct": b["warn_pct"] if b else None, "limit_usd": b["limit_usd"] if b else None,
            "status": status}


def register_routes(app: Any, get_db: Callable[[], Any]) -> None:
    def read(fn):
        """fn(conn) on a pooled connection, rolled back; (result, None) or (None, error response)."""
        db = get_db()
        if db is None:
            return None, _bad(503, "No database")
        try:
            with db._pool.connection() as conn:
                out = fn(conn)
                conn.rollback()
                return out, None
        except cs.CostWriteError as e:
            return None, _bad(_STATUS.get(str(e), 400), str(e))
        except Exception as e:
            logger.warning("cost read failed: %s", type(e).__name__)
            return None, _bad(503, "cost read failed")

    def write(fn):
        """fn(conn, actor) in one transaction (cost_store writes its own audit row in it); (result, None) or
        (None, error response). A result of None is a missing target (rolled back; 404 by the caller)."""
        db = get_db()
        if db is None:
            return None, _bad(503, "No database")
        if getattr(db, "read_only", False):
            return None, _bad(403, "dashboard is read-only")
        actor = str(_principal_dict().get("sub") or "unknown")
        try:
            with db._pool.connection() as conn:
                out = fn(conn, actor)
                if out is None:
                    conn.rollback()
                else:
                    conn.commit()
                return out, None
        except cs.CostWriteError as e:
            return None, _bad(_STATUS.get(str(e), 400), str(e))
        except Exception as e:
            logger.warning("cost write failed: %s", type(e).__name__)
            return None, _bad(503, "cost write failed")

    def bad_ws(workspace_id: str):
        return None if WS_ID.match(workspace_id or "") else _bad(404, "workspace_not_found")

    def bad_window(window: str):
        return None if window in WINDOWS else _bad(400, "window must be one of: " + ", ".join(WINDOWS))

    @app.get("/api/account/cost")
    def account_cost(window: str = "period"):
        if bad_window(window):
            return bad_window(window)
        out, err = read(lambda conn: org_cost(conn, window, time.time()))
        return err or out

    @app.get("/api/account/cost/{workspace_id}")
    def account_cost_workspace(request: Request, workspace_id: str, window: str = "period"):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        if bad_window(window):
            return bad_window(window)
        from context_compiler.dashboard.scope import is_custodian
        out, err = read(lambda conn: workspace_cost(conn, workspace_id, window, time.time(),
                                                    is_custodian(request, workspace_id)))
        return err or (out if out is not None else _bad(404, "workspace_not_found"))

    @app.get("/api/account/budgets")
    def account_budgets():
        out, err = read(lambda conn: budgets_with_status(conn, time.time()))
        return err or out

    @app.put("/api/account/budgets/{workspace_id}")
    async def account_put_budget(workspace_id: str, request: Request):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        body, err = await _json_body(request)
        if err:
            return err
        if set(body) - {"limit_usd", "warn_pct", "enforce"} or "limit_usd" not in body:
            return _bad(400, "a budget is {limit_usd, warn_pct, enforce}")
        admin = _is_org_admin()  # a department admin may not give a workspace more than its department has left
        out, err = await run_in_threadpool(write, lambda c, actor: cs.put_budget(
            c, workspace_id, body["limit_usd"], body.get("warn_pct", 80), body.get("enforce", "warn"), actor, admin))
        return err or {**out, "applies_within_s": APPLIES_WITHIN_S}

    @app.delete("/api/account/budgets/{workspace_id}")
    async def account_delete_budget(workspace_id: str):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        out, err = await run_in_threadpool(write, lambda c, actor: cs.delete_budget(c, workspace_id, actor) or None)
        if err is not None:
            return err
        return {"ok": True, "applies_within_s": APPLIES_WITHIN_S} if out else _bad(404, "budget_not_found")

    def bad_dept(department_id: str):
        return None if DEPT_ID.match(department_id or "") else _bad(404, "department_not_found")

    @app.get("/api/account/department-budgets")
    def account_department_budgets():
        """Every department budget with Rust's status and headroom over its workspaces' limits and this month's spend."""
        out, err = read(lambda conn: department_budgets_with_status(conn, time.time()))
        return err or out

    @app.put("/api/account/department-budgets/{department_id}")
    async def account_put_department_budget(department_id: str, request: Request):
        if bad_dept(department_id):
            return bad_dept(department_id)
        body, err = await _json_body(request)
        if err:
            return err
        if set(body) - {"limit_usd", "warn_pct", "enforce"} or "limit_usd" not in body:
            return _bad(400, "a department budget is {limit_usd, warn_pct, enforce}")
        if not _is_org_admin():
            return _bad(403, "only an organization admin may set a department budget")
        out, err = await run_in_threadpool(write, lambda c, actor: cs.put_department_budget(
            c, department_id, body["limit_usd"], body.get("warn_pct", 80), body.get("enforce", "warn"), actor))
        return err or {**out, "applies_within_s": APPLIES_WITHIN_S}

    @app.delete("/api/account/department-budgets/{department_id}")
    async def account_delete_department_budget(department_id: str):
        if bad_dept(department_id):
            return bad_dept(department_id)
        if not _is_org_admin():
            return _bad(403, "only an organization admin may remove a department budget")
        out, err = await run_in_threadpool(write, lambda c, actor: cs.delete_department_budget(c, department_id, actor) or None)
        if err is not None:
            return err
        return {"ok": True, "applies_within_s": APPLIES_WITHIN_S} if out else _bad(404, "budget_not_found")

    @app.get("/api/account/cost-settings")
    def account_cost_settings():
        out, err = read(cs.get_settings)
        return err or out

    @app.put("/api/account/cost-settings")
    async def account_put_cost_settings(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        if set(body) != {"cost_rules_fail"}:
            return _bad(400, "cost settings are {cost_rules_fail}")
        out, err = await run_in_threadpool(write, lambda c, actor: {
            "changed": cs.put_settings(c, body["cost_rules_fail"], actor), **cs.get_settings(c)})
        return err or {**out, "applies_within_s": APPLIES_WITHIN_S}

    @app.get("/api/w/{workspace_id}/budget")
    def ws_budget(workspace_id: str):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        out, err = read(lambda conn: member_budget(conn, workspace_id, time.time()))
        return err or (out if out is not None else _bad(404, "workspace_not_found"))
