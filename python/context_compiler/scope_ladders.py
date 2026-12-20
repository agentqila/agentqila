"""Scope ladders, the outer layer: alert channel routing, the department rung of extensions and integrations, and
department budgets. Every decision is `cc_policy::scope_ladders` (Rust, through `_core.scope_ladder_json`); this module
gathers ids and rows and hands them over (docs/superpowers/specs/2026-11-24-admin-scope-ladders.md)."""
from __future__ import annotations

import json
from typing import Any, Iterable, Optional

from context_compiler import catalog


class LadderError(ValueError):
    """The engine is unavailable or refused the input; the message is a fixed code."""


def op(name: str, **kw: Any) -> dict:
    """One engine operation: `resolve`, `route`, `channel_scope`, `department_status`, `check_workspace_limit`."""
    from context_compiler import _core
    try:
        out = json.loads(_core.scope_ladder_json(json.dumps({"op": name, **kw}, default=str)))
    except Exception as e:  # noqa: BLE001 - an old core is a refusal, never a guess
        raise LadderError("engine_unavailable") from e
    if not isinstance(out, dict) or out.get("error") in ("bad_input", "unknown_op"):
        raise LadderError(str((out or {}).get("error") or "engine_unavailable"))
    return out


def resolve(rows: Iterable[dict], *, org_id: str = "", department_id: str = "", workspace_id: str = "") -> dict:
    """`{"chain": rows that apply to the workspace, most specific first, "winner": first or None}` (workspace >
    department > org > system)."""
    return op("resolve", viewer={"org_id": org_id, "department_id": department_id, "workspace_id": workspace_id},
              rows=list(rows))


def viewer_of(conn: Any, workspace_id: str) -> tuple:
    """`(org_id, department_id)` of a workspace (cc_workspaces, cc_workspace_departments); `("", "")` when unknown."""
    r = conn.execute("SELECT w.org_id, COALESCE(m.department_id, '') FROM cc_workspaces w "
                     "LEFT JOIN cc_workspace_departments m ON m.workspace_id = w.workspace_id WHERE w.workspace_id = %s",
                     (workspace_id,)).fetchone()
    return (r[0], r[1]) if r else ("", "")


def route_channels(channels: Iterable[dict], route: str, *, workspace_id: str = "", department_id: str = "") -> list:
    """The channel ids an alert for `workspace_id` reaches when a rule asks for `route`: workspace channels first, then
    its department's, then the org's (a 'fallback only' org channel only when none of the first two exist)."""
    out = op("route", route=route, workspace_id=workspace_id, department_id=department_id, channels=list(channels))
    return list(out.get("targets") or [])


def channel_scope(scope_kind: Any, scope_id: Any, fallback_only: Any) -> dict:
    """The validated channel scope `{"ok", "scope_kind", "scope_id", "fallback_only"}` or `{"ok": False, "error"}`."""
    return op("channel_scope", scope_kind=scope_kind or "org", scope_id=scope_id or "", fallback_only=bool(fallback_only))


def department_budget(conn: Any, department_id: str, spent_by_ws: Optional[dict] = None) -> dict:
    """The department budget's figures (cc_policy::scope_ladders::department_budget_status) from the stored row, its
    workspaces' budgets and their spend (`{workspace_id: usd}`, absent = 0)."""
    row = conn.execute("SELECT limit_usd::float8, warn_pct, enforce FROM cc_department_budgets WHERE department_id = %s",
                       (department_id,)).fetchone()
    ws = conn.execute("SELECT m.workspace_id, COALESCE(b.limit_usd::float8, 0) FROM cc_workspace_departments m "
                      "LEFT JOIN cc_workspace_budgets b ON b.workspace_id = m.workspace_id WHERE m.department_id = %s",
                      (department_id,)).fetchall()
    spent = spent_by_ws or {}
    return op("department_status", limit_usd=row[0] if row else 0, warn_pct=row[1] if row else 80,
              enforce=row[2] if row else "warn",
              workspaces=[{"id": w, "limit_usd": float(lim), "spent_usd": float(spent.get(w, 0.0))} for w, lim in ws])


def check_workspace_limit(conn: Any, workspace_id: str, limit_usd: float, org_admin: bool) -> dict:
    """May this workspace's limit be set under its department's budget (Rust decides; org admins are never refused)."""
    r = conn.execute("SELECT m.department_id, d.limit_usd::float8 FROM cc_workspace_departments m "
                     "LEFT JOIN cc_department_budgets d ON d.department_id = m.department_id WHERE m.workspace_id = %s",
                     (workspace_id,)).fetchone()
    if not r or not r[1]:
        return {"ok": True}
    others = conn.execute("SELECT COALESCE(SUM(b.limit_usd), 0)::float8 FROM cc_workspace_departments m "
                          "JOIN cc_workspace_budgets b ON b.workspace_id = m.workspace_id "
                          "WHERE m.department_id = %s AND m.workspace_id <> %s", (r[0], workspace_id)).fetchone()[0]
    return op("check_workspace_limit", limit_usd=float(limit_usd), org_admin=bool(org_admin),
              department={"limit_usd": r[1], "others_usd": float(others)})


def options_for(guard: Any, principal: Optional[dict], get_db: Any) -> dict:
    """The scopes this viewer may administer, for a dropdown: `{"kinds", "org", "departments", "workspaces"}` (Rust:
    scope_options over the facts the view levels use). No signed-in principal is the one admin of a local install."""
    from context_compiler import view_scopes_api
    facts = view_scopes_api._facts(guard, principal or {"role": "admin"}, get_db)
    out = op("scope_options", facts=facts)
    if out.get("org"):
        out["org"] = {"id": catalog.ORG_DEFAULT, "name": (out["org"] or {}).get("name") or "Organization"}
    return out


def allowed(options_facts_guard: Any, principal: Optional[dict], get_db: Any, scope_kind: str, scope_id: str) -> bool:
    """May the viewer administer `(scope_kind, scope_id)` (Rust: scope_allowed)."""
    from context_compiler import view_scopes_api
    facts = view_scopes_api._facts(options_facts_guard, principal or {"role": "admin"}, get_db)
    return bool(op("scope_allowed", facts=facts, scope_kind=scope_kind, scope_id=scope_id).get("allowed"))


def allowed_many(guard: Any, principal: Optional[dict], get_db: Any, pairs: Iterable[tuple]) -> list:
    """`allowed` for several `(scope_kind, scope_id)` pairs over one reading of the viewer's facts (an org scope ignores its
    id)."""
    from context_compiler import view_scopes_api
    facts = view_scopes_api._facts(guard, principal or {"role": "admin"}, get_db)
    return [bool(op("scope_allowed", facts=facts, scope_kind=k or "org", scope_id="" if (k or "org") == "org" else i or "")
                 .get("allowed")) for k, i in pairs]


ORG_DEFAULT = catalog.ORG_DEFAULT
