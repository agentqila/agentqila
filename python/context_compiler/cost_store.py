"""C3 R2 slice 4 storage: workspace budgets, the org cost setting, the shared spend ledger, budget event counts (the
`-- R2 slice 4` tables of catalog_store.CATALOG_SCHEMA_SQL) and the cost queries the Account › Cost pages read.
Postgres I/O only; every budget decision is cc-rules' (`budget.rs`, through context_compiler.budgets) and every
dollar on a page is `cc_llm_usage` priced by cc_rules::spend (context_compiler.spend), as the Overview.

Each function takes the caller's connection and runs inside the caller's transaction; the caller commits. Refused
writes raise CostWriteError with a fixed code that never echoes input. Every budget or cost-setting write adds a
`cc_audit_log` row (actor, action, workspace id, old and new values) in the same transaction, so a write without its
record cannot commit. Records hold ids and numbers only; nothing here reads or stores request content.

Workspace of a usage row (spec 7.2): its run family's root run's `cc_run_workspaces` row, `ws_default` when the root
run has none, and `""` (unattributed) when the row has no run or its run is unknown. So the per-workspace rows plus
the unattributed row are every usage row in the window. Relayed rows (C3 R3 G15, `cc_request_gateways.relay_of`) are
left out: a AQ -> gateway -> AQ relay is counted once, by the outer request."""
from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any, Iterable, Optional

from context_compiler import budgets
from context_compiler import catalog
from context_compiler import spend as sp

WS_DEFAULT = "ws_default"
ENFORCE = ("warn", "block")
FAIL_MODES = ("open", "closed")
EVENT_OUTCOMES = ("warned", "exceeded", "blocked", "unknown", "unavailable")
#: The largest budget (spec 4.1's CHECK), in dollars.
MAX_LIMIT_USD = Decimal("10000000")
PERIOD_RE = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")
#: C3 R3 embedded SDK (EM13): what an active budget lease (`cc_budget_leases`, runtime_store) adds to every budget
#: read: its unused part. Its usage is already in the ledger (replica id `embedded`), so a lease counts as spent in
#: full while active and nothing counts twice once it is settled or expired (runtime_store's module docs).
LEASE_RESERVE = "GREATEST(micros - used_micros, 0)"

_ROOT = "COALESCE(r.parent_run_id, r.run_id)"
#: A flagged usage row `m`'s run `r` and its root run's cc_run_workspaces row `rw` (run_id is its key, so at most one
#: row each). A join, not a correlated subquery per row: ~3x faster at 100k usage rows.
USAGE_JOIN = f"LEFT JOIN cc_runs r ON r.run_id = m.run_id LEFT JOIN cc_run_workspaces rw ON rw.run_id = {_ROOT}"
#: The root run's workspace (join USAGE_JOIN), `ws_default` when the root has no cc_run_workspaces row, `''` when
#: the row has no run or the run is unknown (unattributed).
WS_KEY = f"CASE WHEN r.run_id IS NULL THEN '' ELSE COALESCE(rw.workspace_id, '{WS_DEFAULT}') END"
#: The principal of the row's root run (`''` when none recorded).
PRINCIPAL_KEY = "COALESCE(rw.principal_id, '')"
_DAY = "to_char(m.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD')"


def _withdraw(conn: Any) -> None:
    """A budget write changes what embedded bundles and leases hold: bump the auth epoch in the same transaction
    (every host's epoch poll refetches, C3 R3 embedded SDK EM11)."""
    from context_compiler.workspace_store import withdraw
    withdraw(conn)


class CostWriteError(ValueError):
    """A budget or cost-setting write the store refuses; the message is a fixed code, safe to show."""


# --- helpers ---------------------------------------------------------------------------------------------------------

def _iso(v: Any) -> Optional[str]:
    return v.isoformat() if v is not None else None


def _int(v: Any) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def limit_usd(value: Any) -> str:
    """A budget limit as the stored decimal text (`"500.00"`): a decimal string or number, > 0, at most
    MAX_LIMIT_USD, at most 2 decimals (decided by cc_rules::budget::usd_to_micros through budgets.usd_to_micros).
    Anything else raises CostWriteError("invalid_limit")."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise CostWriteError("invalid_limit")
    if isinstance(value, Decimal):
        text = format(value, "f") if value.is_finite() else ""
    elif isinstance(value, float):
        text = repr(value)
        text = text[:-2] if text.endswith(".0") else text
    else:
        text = str(value)
    micros = budgets.usd_to_micros(text.strip())
    if micros is None:
        raise CostWriteError("invalid_limit")
    return f"{micros // 1_000_000}.{micros % 1_000_000 // 10_000:02d}"


def _audit(conn: Any, actor: str, action: str, resource_id: str, old: Any, new: Any) -> None:
    """One cc_audit_log row in the caller's transaction (ids and numbers only). The legacy `username` column, where
    the dashboard has added it, gets the actor too. No audit table: the write is refused."""
    cols = {c for (c,) in conn.execute("""SELECT column_name FROM information_schema.columns
                                          WHERE table_schema = current_schema() AND table_name = 'cc_audit_log'""")}
    if not {"action", "resource_id", "detail", "actor"} <= cols:
        raise CostWriteError("audit_unavailable")
    who = (actor or "unknown")[:255]
    detail = json.dumps({"old": old, "new": new}, sort_keys=True)
    from context_compiler import audit_chain
    audit_chain.append(conn, action=action[:50], resource_id=resource_id[:255], detail=detail, actor=who)


_BUDGET_COLS = "b.workspace_id, w.name, w.status, b.limit_usd::text, b.warn_pct, b.enforce, b.period, " \
               "b.updated_at, b.updated_by"


def _budget_row(row: tuple) -> dict:
    ws, name, status, limit, warn, enforce, period, at, by = row
    return {"workspace_id": ws, "name": name, "status": status, "limit_usd": limit, "warn_pct": int(warn),
            "enforce": enforce, "period": period, "updated_at": _iso(at), "updated_by": by}


# --- the book (the proxy's sync) -------------------------------------------------------------------------------------

def read_book(conn: Any, periods: Iterable[str], org_id: str = catalog.ORG_DEFAULT) -> dict:
    """What a replica's budget book loads, in one round trip: `{"budgets": [{workspace, limit_usd, warn_pct,
    enforce}], "department_budgets": [{department, limit_usd, warn_pct, enforce, workspaces: [ids]}], "fail": "open" | "closed", "totals": [{workspace, period, micros}], "names": {workspace: name}}`, the
    totals being the ledger's sums over every replica for `periods` (`YYYY-MM`) plus every active embedded lease's
    unused part (LEASE_RESERVE: a lease counts as spent in full until it is settled or expires) and `names` the
    budgeted workspaces' display names (what a refusal quotes). `fail` is `open` when the setting row is missing."""
    ps = [p for p in (periods or ()) if isinstance(p, str) and PERIOD_RE.fullmatch(p)]
    row = conn.execute(
        f"""SELECT (SELECT cost_rules_fail FROM cc_cost_settings WHERE org_id = %(org)s),
                  (SELECT COALESCE(json_agg(json_build_object('workspace', workspace_id, 'limit_usd', limit_usd::text,
                                                              'warn_pct', warn_pct, 'enforce', enforce)
                                            ORDER BY workspace_id), '[]'::json) FROM cc_workspace_budgets),
                  (SELECT COALESCE(json_agg(json_build_object('workspace', t.workspace_id, 'period', t.period,
                                                              'micros', t.micros)
                                            ORDER BY t.workspace_id, t.period), '[]'::json)
                   FROM (SELECT workspace_id, period, SUM(m)::bigint AS micros FROM (
                             SELECT workspace_id, period, usd_micros AS m FROM cc_budget_ledger
                             WHERE period = ANY(%(ps)s::text[])
                             UNION ALL
                             SELECT workspace_id, period, {LEASE_RESERVE} FROM cc_budget_leases
                             WHERE state = 'active' AND period = ANY(%(ps)s::text[])) u
                         GROUP BY 1, 2) t),
                  (SELECT json_object_agg(b.workspace_id, w.name) FROM cc_workspace_budgets b
                   JOIN cc_workspaces w ON w.workspace_id = b.workspace_id),
                  (SELECT COALESCE(json_agg(json_build_object('department', d.department_id,
                                                              'limit_usd', d.limit_usd::text, 'warn_pct', d.warn_pct,
                                                              'enforce', d.enforce, 'workspaces', COALESCE(
                                      (SELECT json_agg(m.workspace_id ORDER BY m.workspace_id)
                                       FROM cc_workspace_departments m WHERE m.department_id = d.department_id),
                                      '[]'::json))
                                            ORDER BY d.department_id), '[]'::json) FROM cc_department_budgets d)""",
        {"org": org_id, "ps": ps}).fetchone()
    fail, budgets, totals, names, departments = row
    return {"budgets": list(budgets or []), "department_budgets": list(departments or []),
            "fail": fail if fail in FAIL_MODES else "open",
            "totals": [{**t, "micros": int(t["micros"])} for t in totals or []],
            "names": {k: v for k, v in (names or {}).items() if isinstance(v, str)}}


def flush(conn: Any, replica_id: str, deltas: Iterable[dict]) -> int:
    """Add `[{workspace, period, micros, requests}]` (a book's take_deltas) to this replica's ledger rows
    (`usd_micros + delta`, `requests + delta`). Entries with a bad workspace, period or numbers, or nothing to add,
    are skipped. Returns the rows written."""
    if not isinstance(replica_id, str) or not replica_id or len(replica_id) > 48:
        raise CostWriteError("invalid_replica")
    values = []
    for d in deltas or ():
        if not isinstance(d, dict):
            continue
        ws, period = d.get("workspace"), d.get("period")
        micros, requests = _int(d.get("micros", 0)), _int(d.get("requests", 0))
        if (not isinstance(ws, str) or not ws or len(ws) > 48 or not isinstance(period, str)
                or not PERIOD_RE.fullmatch(period) or micros is None or requests is None
                or micros < 0 or requests < 0 or (micros == 0 and requests == 0)):
            continue
        values.append((ws, period, replica_id, micros, requests))
    if values:
        with conn.cursor() as cur:
            cur.executemany("""INSERT INTO cc_budget_ledger (workspace_id, period, replica_id, usd_micros, requests)
                               VALUES (%s, %s, %s, %s, %s)
                               ON CONFLICT (workspace_id, period, replica_id) DO UPDATE SET
                                   usd_micros = cc_budget_ledger.usd_micros + EXCLUDED.usd_micros,
                                   requests = cc_budget_ledger.requests + EXCLUDED.requests,
                                   updated_at = NOW()""", values)
    return len(values)


def ledger_totals(conn: Any, period: str) -> dict:
    """`{workspace_id: {"micros", "requests", "replicas"}}` of the ledger for `period` (`YYYY-MM`), active embedded
    leases counted as spent (LEASE_RESERVE; `replicas` counts ledger rows only)."""
    if not isinstance(period, str) or not PERIOD_RE.fullmatch(period):
        return {}
    rows = conn.execute(f"""SELECT workspace_id, SUM(m)::bigint, SUM(n)::bigint, COUNT(r) FROM (
                                SELECT workspace_id, usd_micros AS m, requests AS n, replica_id AS r
                                FROM cc_budget_ledger WHERE period = %(p)s
                                UNION ALL
                                SELECT workspace_id, {LEASE_RESERVE}, 0, NULL FROM cc_budget_leases
                                WHERE state = 'active' AND period = %(p)s) u
                            GROUP BY 1 ORDER BY 1""", {"p": period}).fetchall()
    return {ws: {"micros": int(m), "requests": int(n), "replicas": int(k)} for ws, m, n, k in rows}


def upsert_events(conn: Any, counts: dict) -> int:
    """Add `{(minute_epoch_s, workspace_id, outcome): n}` to `cc_budget_events` (the minute truncated here). Unknown
    outcomes and non-positive counts are skipped. Returns rows written."""
    values = []
    for key, n in (counts or {}).items():
        try:
            minute, ws, outcome = key
        except (TypeError, ValueError):
            continue
        if (outcome not in EVENT_OUTCOMES or not isinstance(ws, str) or not ws or _int(n) is None or n <= 0
                or _int(minute) is None and not isinstance(minute, float)):
            continue
        values.append((int(minute) // 60 * 60, ws[:48], outcome, n))
    if values:
        with conn.cursor() as cur:
            cur.executemany("""INSERT INTO cc_budget_events (minute, workspace_id, outcome, count)
                               VALUES (to_timestamp(%s), %s, %s, %s)
                               ON CONFLICT (minute, workspace_id, outcome)
                               DO UPDATE SET count = cc_budget_events.count + EXCLUDED.count""", values)
    return len(values)


def outcome_counts(conn: Any, since: Any) -> dict:
    """`{workspace_id: {outcome: n}}` of `cc_budget_events` since `since` (a datetime)."""
    out: dict = {}
    for ws, outcome, n in conn.execute("""SELECT workspace_id, outcome, SUM(count)::bigint FROM cc_budget_events
                                          WHERE minute >= %s GROUP BY 1, 2""", (since,)).fetchall():
        out.setdefault(ws, {})[outcome] = int(n)
    return out


# --- budgets and the cost setting (Account console writes) -----------------------------------------------------------

def list_budgets(conn: Any) -> list:
    """Every budget `[{workspace_id, name, status, limit_usd, warn_pct, enforce, period, updated_at, updated_by}]`,
    by workspace name."""
    rows = conn.execute(f"""SELECT {_BUDGET_COLS} FROM cc_workspace_budgets b
                            JOIN cc_workspaces w ON w.workspace_id = b.workspace_id
                            ORDER BY w.name, b.workspace_id""").fetchall()
    return [_budget_row(r) for r in rows]


def get_budget(conn: Any, workspace_id: str) -> Optional[dict]:
    """One workspace's budget (list_budgets' shape), or None."""
    row = conn.execute(f"""SELECT {_BUDGET_COLS} FROM cc_workspace_budgets b
                           JOIN cc_workspaces w ON w.workspace_id = b.workspace_id
                           WHERE b.workspace_id = %s""", (workspace_id,)).fetchone()
    return _budget_row(row) if row else None


def _audit_view(b: Optional[dict]) -> Optional[dict]:
    return None if b is None else {k: b[k] for k in ("limit_usd", "warn_pct", "enforce")}


def put_budget(conn: Any, workspace_id: str, limit: Any, warn_pct: Any = 80, enforce: Any = "warn",
               actor: str = "system", org_admin: bool = True) -> dict:
    """Set a workspace's budget (one per workspace; replaces any). `limit` is dollars (limit_usd), `warn_pct` 1-100,
    `enforce` warn or block. Unless `org_admin`, the limit may not exceed what the workspace's department budget has left
    to give (scope_ladders.check_workspace_limit; CostWriteError("exceeds_department_headroom")). Unknown workspace → CostWriteError("workspace_not_found"); archived →
    CostWriteError("workspace_archived"). Audited (`budget.set`). Returns the stored budget."""
    stored_limit = limit_usd(limit)
    pct = _int(warn_pct)
    if pct is None or not 1 <= pct <= 100:
        raise CostWriteError("invalid_warn_pct")
    if enforce not in ENFORCE:
        raise CostWriteError("invalid_enforce")
    if not isinstance(workspace_id, str) or not workspace_id or len(workspace_id) > 48:
        raise CostWriteError("workspace_not_found")
    ws = conn.execute("SELECT status FROM cc_workspaces WHERE workspace_id = %s FOR SHARE", (workspace_id,)).fetchone()
    if ws is None:
        raise CostWriteError("workspace_not_found")
    if ws[0] == "archived":
        raise CostWriteError("workspace_archived")
    if not org_admin:
        from context_compiler import scope_ladders
        verdict = scope_ladders.check_workspace_limit(conn, workspace_id, float(stored_limit), False)
        if not verdict.get("ok"):
            raise CostWriteError(str(verdict.get("code") or "exceeds_department_headroom"))
    conn.execute("SELECT 1 FROM cc_workspace_budgets WHERE workspace_id = %s FOR UPDATE", (workspace_id,))
    old = get_budget(conn, workspace_id)
    conn.execute("""INSERT INTO cc_workspace_budgets (workspace_id, limit_usd, warn_pct, enforce, updated_by)
                    VALUES (%s, %s::numeric, %s, %s, %s)
                    ON CONFLICT (workspace_id) DO UPDATE SET limit_usd = EXCLUDED.limit_usd,
                        warn_pct = EXCLUDED.warn_pct, enforce = EXCLUDED.enforce, updated_at = NOW(),
                        updated_by = EXCLUDED.updated_by""",
                 (workspace_id, stored_limit, pct, enforce, (actor or "unknown")[:255]))
    new = get_budget(conn, workspace_id)
    _audit(conn, actor, "budget.set", workspace_id, _audit_view(old), _audit_view(new))
    _withdraw(conn)
    return new


def delete_budget(conn: Any, workspace_id: str, actor: str = "system") -> bool:
    """Remove a workspace's budget; True when one was removed (audited `budget.delete`)."""
    if not isinstance(workspace_id, str):
        return False
    row = conn.execute("""DELETE FROM cc_workspace_budgets WHERE workspace_id = %s
                          RETURNING limit_usd::text, warn_pct, enforce""", (workspace_id,)).fetchone()
    if row is None:
        return False
    old = {"limit_usd": row[0], "warn_pct": int(row[1]), "enforce": row[2]}  # the deleted row, not a prior read
    _audit(conn, actor, "budget.delete", workspace_id, old, None)
    _withdraw(conn)
    return True


# --- department budgets (2026-11-24) ---------------------------------------------------------------------------------

def _dept_row(row: tuple) -> dict:
    dep, name, limit, warn, enforce, at, by = row
    return {"department_id": dep, "name": name, "limit_usd": limit, "warn_pct": int(warn), "enforce": enforce,
            "period": "month", "updated_at": _iso(at), "updated_by": by}


_DEPT_COLS = "b.department_id, d.name, b.limit_usd::text, b.warn_pct, b.enforce, b.updated_at, b.updated_by"


def list_department_budgets(conn: Any) -> list:
    """Every department budget `[{department_id, name, limit_usd, warn_pct, enforce, period, updated_at, updated_by}]`."""
    rows = conn.execute(f"""SELECT {_DEPT_COLS} FROM cc_department_budgets b
                            JOIN cc_departments d ON d.department_id = b.department_id ORDER BY d.name, b.department_id""").fetchall()
    return [_dept_row(r) for r in rows]


def get_department_budget(conn: Any, department_id: str) -> Optional[dict]:
    """One department's budget (list_department_budgets' shape), or None."""
    row = conn.execute(f"""SELECT {_DEPT_COLS} FROM cc_department_budgets b
                           JOIN cc_departments d ON d.department_id = b.department_id
                           WHERE b.department_id = %s""", (department_id,)).fetchone()
    return _dept_row(row) if row else None


def put_department_budget(conn: Any, department_id: str, limit: Any, warn_pct: Any = 80, enforce: Any = "warn",
                          actor: str = "system") -> dict:
    """Set a department's monthly budget (one per department; replaces any). It caps the sum of its workspaces' spend;
    Rust (scope_ladders) computes its status and headroom. Unknown or archived department → CostWriteError(
    "department_not_found" / "department_archived"). Audited (`department_budget.set`)."""
    stored_limit = limit_usd(limit)
    pct = _int(warn_pct)
    if pct is None or not 1 <= pct <= 100:
        raise CostWriteError("invalid_warn_pct")
    if enforce not in ENFORCE:
        raise CostWriteError("invalid_enforce")
    if not isinstance(department_id, str) or not department_id or len(department_id) > 48:
        raise CostWriteError("department_not_found")
    dep = conn.execute("SELECT org_id, status FROM cc_departments WHERE department_id = %s FOR SHARE", (department_id,)).fetchone()
    if dep is None:
        raise CostWriteError("department_not_found")
    if dep[1] == "archived":
        raise CostWriteError("department_archived")
    conn.execute("SELECT 1 FROM cc_department_budgets WHERE department_id = %s FOR UPDATE", (department_id,))
    old = get_department_budget(conn, department_id)
    conn.execute("""INSERT INTO cc_department_budgets (department_id, org_id, limit_usd, warn_pct, enforce, updated_by)
                    VALUES (%s, %s, %s::numeric, %s, %s, %s)
                    ON CONFLICT (department_id) DO UPDATE SET limit_usd = EXCLUDED.limit_usd,
                        warn_pct = EXCLUDED.warn_pct, enforce = EXCLUDED.enforce, updated_at = NOW(),
                        updated_by = EXCLUDED.updated_by""",
                 (department_id, dep[0], stored_limit, pct, enforce, (actor or "unknown")[:255]))
    new = get_department_budget(conn, department_id)
    _audit(conn, actor, "department_budget.set", department_id, _audit_view(old), _audit_view(new))
    return new


def delete_department_budget(conn: Any, department_id: str, actor: str = "system") -> bool:
    """Remove a department's budget; True when one was removed (audited `department_budget.delete`)."""
    if not isinstance(department_id, str):
        return False
    row = conn.execute("""DELETE FROM cc_department_budgets WHERE department_id = %s
                          RETURNING limit_usd::text, warn_pct, enforce""", (department_id,)).fetchone()
    if row is None:
        return False
    _audit(conn, actor, "department_budget.delete", department_id,
           {"limit_usd": row[0], "warn_pct": int(row[1]), "enforce": row[2]}, None)
    return True


def get_settings(conn: Any, org_id: str = catalog.ORG_DEFAULT) -> dict:
    """`{"cost_rules_fail", "updated_at", "updated_by"}`."""
    row = conn.execute("SELECT cost_rules_fail, updated_at, updated_by FROM cc_cost_settings WHERE org_id = %s",
                       (org_id,)).fetchone()
    if row is None:
        raise CostWriteError("cost_tables_not_ready")
    return {"cost_rules_fail": row[0], "updated_at": _iso(row[1]), "updated_by": row[2]}


def put_settings(conn: Any, cost_rules_fail: Any, actor: str = "system", org_id: str = catalog.ORG_DEFAULT) -> bool:
    """Set the org's `cost_rules_fail` (open or closed). True when it changed (audited `cost_settings.set`)."""
    if cost_rules_fail not in FAIL_MODES:
        raise CostWriteError("invalid_cost_rules_fail")
    row = conn.execute("SELECT cost_rules_fail FROM cc_cost_settings WHERE org_id = %s FOR UPDATE",
                       (org_id,)).fetchone()
    if row is None:
        raise CostWriteError("cost_tables_not_ready")
    if row[0] == cost_rules_fail:
        return False
    conn.execute("""UPDATE cc_cost_settings SET cost_rules_fail = %s, updated_at = NOW(), updated_by = %s
                    WHERE org_id = %s""", (cost_rules_fail, (actor or "unknown")[:255], org_id))
    _audit(conn, actor, "cost_settings.set", org_id, {"cost_rules_fail": row[0]},
           {"cost_rules_fail": cost_rules_fail})
    return True


# --- cost queries (cc_llm_usage priced by cc_rules::spend) -----------------------------------------------------------

def _usage_spend(conn: Any, since: Any, key: str, workspace_id: Optional[str]) -> dict:
    """{key: Spend} over the usage rows created at or after `since` (spend.WINDOW_PRE / WINDOW_POST, so the miss rule
    sees whole conversations as the Overview does), optionally only rows of `workspace_id`."""
    post, params = sp.WINDOW_POST, {"since": since}
    if workspace_id is not None:
        post += f" AND ({WS_KEY}) = %(ws)s"
        params["ws"] = workspace_id
    return sp.spend(conn, sp.WINDOW_PRE, key, params, post=post, join=USAGE_JOIN)


def workspace_spend(conn: Any, since: Any, workspace_id: Optional[str] = None) -> dict:
    """`{workspace_id: Spend}` (spend.price's dicts) of the usage rows since `since`; `""` is the unattributed
    rows. With `workspace_id`, only that workspace's entry (absent when it has no rows)."""
    return _usage_spend(conn, since, WS_KEY, workspace_id)


def principal_spend(conn: Any, since: Any, workspace_id: str) -> dict:
    """`{principal_id: Spend}` of one workspace's usage rows since `since` (`""`: no principal recorded)."""
    return _usage_spend(conn, since, PRINCIPAL_KEY, workspace_id)


def model_spend(conn: Any, since: Any, workspace_id: str) -> dict:
    """`{model: Spend}` of one workspace's usage rows since `since` (`""`: no model reported)."""
    return _usage_spend(conn, since, "m.model", workspace_id)


def people_triples(conn: Any, since: Any, dim_sql: str, workspace_id: Optional[str] = None) -> list:
    """`(key, "day|workspace", principal)` of the usage rows of the same window and relay rule as `workspace_spend`,
    keyed by `dim_sql` (a `cc_llm_usage m` expression): the people behind each group, for the aggregate-only group
    floor (group_floor_wire). Rows with no principal are no person."""
    from context_compiler import group_floor_wire as gfw
    cond, extra = gfw.person_cond(conn)
    post, params = sp.WINDOW_POST + " AND " + cond, {"since": since, **extra}
    if workspace_id is not None:
        post += " AND rw.workspace_id = %(ws)s"
        params["ws"] = workspace_id
    return gfw.collect(conn, f"SELECT {dim_sql}, {gfw.DAY_SQL}, rw.principal_id FROM cc_llm_usage m "
                             f"JOIN cc_runs r ON r.run_id = m.run_id {gfw.RW_JOIN} WHERE {post} GROUP BY 1, 2, 3", params)


_SPLIT_BASES = "('reported', 'estimated')"


def output_split_rows(conn: Any, since: Any, workspace_id: Optional[str] = None) -> list:
    """Per (workspace, model, harness) sums of the output split over the same rows, window and workspace filter as
    `workspace_spend`: `[{ws, model, harness, thinking, acting, answering, estimated, unsplit}]` in tokens. Split
    rows (basis reported or estimated) add their thinking / tool / text tokens (`estimated`: the output tokens of
    the estimated ones); every other row (basis '', 'none', NULL or an unknown value) adds its output tokens to `unsplit`, so an old row never reads
    as zero thinking. The same flagged rows (relays left out) and row filters as the other cost queries."""
    post, params = sp.WINDOW_POST, {"since": since}
    if workspace_id is not None:
        post += f" AND ({WS_KEY}) = %(ws)s"
        params["ws"] = workspace_id
    basis = "COALESCE(u.output_split_basis, '')"
    sql = (sp.flagged_cte(sp.WINDOW_PRE) + f"""SELECT {WS_KEY}, m.model, COALESCE(u.harness, ''),
        COALESCE(SUM(u.thinking_tokens) FILTER (WHERE {basis} IN {_SPLIT_BASES}), 0),
        COALESCE(SUM(u.tool_tokens) FILTER (WHERE {basis} IN {_SPLIT_BASES}), 0),
        COALESCE(SUM(u.text_tokens) FILTER (WHERE {basis} IN {_SPLIT_BASES}), 0),
        COALESCE(SUM(u.thinking_tokens + u.tool_tokens + u.text_tokens) FILTER (WHERE {basis} = 'estimated'), 0),
        COALESCE(SUM(m.out) FILTER (WHERE {basis} NOT IN {_SPLIT_BASES}), 0)
FROM m JOIN cc_llm_usage u ON u.id = m.id {USAGE_JOIN} WHERE {post} GROUP BY 1, 2, 3""")
    return [{"ws": "" if r[0] is None else str(r[0]), "model": r[1] or "", "harness": r[2] or "",
             "thinking": int(r[3]), "acting": int(r[4]), "answering": int(r[5]), "estimated": int(r[6]),
             "unsplit": int(r[7])} for r in conn.execute(sql, params).fetchall()]


def daily_spend(conn: Any, since: Any, workspace_id: Optional[str] = None) -> dict:
    """`{workspace_id: {"YYYY-MM-DD" (UTC): Spend}}` of the usage rows since `since` (`""`: unattributed)."""
    out: dict = {}
    for k, s in _usage_spend(conn, since, f"({WS_KEY}) || '|' || {_DAY}", workspace_id).items():
        ws, _, day = k.rpartition("|")
        out.setdefault(ws, {})[day] = s
    return out


#: Compression dollars the proxy priced for each REQUEST in the window (trace_steps detail.compression_usd_saved,
#: one value per request), by the root run's workspace. A request the guard blocked was never sent and saved nothing.
_WINDOW_COMPRESSION_SQL = f"""SELECT t.ws, COALESCE(SUM(t.usd), 0) FROM (
        SELECT COALESCE(rw.workspace_id, '{WS_DEFAULT}') AS ws, x.usd
        FROM (SELECT (ARRAY_AGG(s.run_id) FILTER (WHERE s.run_id IS NOT NULL))[1] AS run_id,
                     MAX((s.detail->>'compression_usd_saved')::float8) AS usd
              FROM cc_trace_steps s WHERE s.created_at >= %(since)s
              GROUP BY s.request_id
              HAVING NOT BOOL_OR(s.component IN ('cache_check', 'cache_guard', 'runaway_guard', 'rule_actions',
                                                 'content_moderation') AND s.action = 'blocked')) x
        LEFT JOIN cc_runs r ON r.run_id = x.run_id
        LEFT JOIN cc_run_workspaces rw ON rw.run_id = {_ROOT}
        WHERE x.run_id IS NOT NULL AND x.usd IS NOT NULL) t
    WHERE %(ws)s::text IS NULL OR t.ws = %(ws)s::text GROUP BY 1"""

#: The legacy source: cc_runs.compression_usd_saved is a LIFETIME counter of every run active in the window.
_LIFETIME_COMPRESSION_SQL = f"""SELECT t.ws, COALESCE(SUM(t.usd), 0) FROM (
                SELECT COALESCE((SELECT rw.workspace_id FROM cc_run_workspaces rw WHERE rw.run_id = {_ROOT}),
                                '{WS_DEFAULT}') AS ws, r.compression_usd_saved AS usd
                FROM cc_runs r WHERE r.ended_at >= %(since)s) t
            WHERE %(ws)s::text IS NULL OR t.ws = %(ws)s::text GROUP BY 1"""

SCOPE_WINDOW = "window"
SCOPE_LIFETIME = "lifetime of runs active in this window"


def compression_scope(conn: Any, since: Any) -> str:
    """Where compression_savings reads from for this window: `window` (per-request trace facts), or
    `lifetime of runs active in this window` when the window has no traced requests (cc_runs counters)."""
    has = conn.execute("SELECT 1 FROM cc_trace_steps WHERE created_at >= %(since)s AND run_id IS NOT NULL "
                       "AND detail ? 'compression_usd_saved' LIMIT 1", {"since": since}).fetchone()
    return SCOPE_WINDOW if has else SCOPE_LIFETIME


def compression_savings(conn: Any, since: Any, workspace_id: Optional[str] = None) -> dict:
    """`{workspace_id: usd}` of compression savings in the window, by the root run's workspace (the Overview's
    compression source). Counted per request IN the window from the trace steps (`compression_scope` = window); a
    window with no traced compression falls back to the cc_runs lifetime counters of the runs active in it."""
    params = {"since": since, "ws": workspace_id}
    rows = conn.execute(_WINDOW_COMPRESSION_SQL, params).fetchall()
    if not rows and compression_scope(conn, since) == SCOPE_LIFETIME:
        rows = conn.execute(_LIFETIME_COMPRESSION_SQL, params).fetchall()
    return {ws: round(float(usd or 0.0), 6) for ws, usd in rows}
