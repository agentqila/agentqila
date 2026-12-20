"""Thin wrapper over the Rust delegation and plan analytics (`cc_analytics::delegation`, `cc_rules::plan_shape`,
through `_core.delegation_tree` / `delegation_types` / `plan_metrics` / `delegation_summary`): JSON in, JSON out.
The figures are structure only (ids, labels, counts, costs, times), never content. An old core without the symbols
makes every caller answer `UNAVAILABLE` (HTTP 200, never 500)."""
from __future__ import annotations

import json
from typing import Any, Optional

UNAVAILABLE = {"available": False,
               "reason": "delegation analytics need a newer core build (context_compiler._core.delegation_tree "
                         "is missing)"}
#: tool_error_rate is tool errors divided by model calls (it can exceed 1): the label every response carries.
TOOL_ERROR_RATE_BASIS = "tool errors per model call"
#: The M1 attribution contract (Tasks 6/7 rely on it).
ATTRIBUTION = ("each node's self_cost_usd is its own model calls only; the family cost is the root and every "
               "descendant, and equals the sum of the nodes' own costs")
#: A run that started before the proxy's plan recorder wrote its first snapshot (or before capture is deployed).
NOT_RECORDED = ("not recorded: this run started before plan snapshots were captured, so a missing plan does not mean "
                "the agent did not plan")
UNKNOWN_CLIENT = "(unknown)"
#: What /delegation's family_cost_usd covers (the Task 6/7 attribution contract).
FAMILY_SCOPE = "all_descendants"
FAMILY_SCOPE_NOTE = ("the delegation family is the root and ALL its descendants; spend pages count the root and its "
                     "direct children only (Decision 24), so the two differ from depth 2")
_NAMES = ("delegation_tree", "delegation_types", "plan_metrics", "delegation_summary")


def _fn(name: str):
    try:
        from context_compiler import _core
    except Exception:
        return None
    return getattr(_core, name, None)


def available() -> bool:
    """Whether this core has every delegation / plan binding."""
    return all(_fn(n) is not None for n in _NAMES)


def _call(name: str, payload: dict) -> Any:
    return json.loads(_fn(name)(json.dumps(payload)))


def run_node(run_id: str, parent: Optional[str], label: str, client: str, started, ended, cost: float, calls: int,
             tool_errors: int, redone: bool, self_time: Optional[dict]) -> dict:
    """One `RunNode` (times as Unix ms; an open run has no end)."""
    ms = (lambda t: int(t.timestamp() * 1000) if t is not None else None)  # noqa: E731
    return {"run_id": run_id, "parent_run_id": parent, "agent_label": label or "", "client": client or "",
            "started_ms": ms(started) or 0, "ended_ms": ms(ended), "self_cost_usd": float(cost or 0.0),
            "self_calls": int(calls or 0), "tool_errors": int(tool_errors or 0), "redone": bool(redone),
            "self_time": self_time}


def tree(root_id: str, runs: list) -> dict:
    return _call("delegation_tree", {"root_id": root_id, "runs": runs})


def types(children: list) -> list:
    return _call("delegation_types", {"children": children})


def plan(snapshots: list, run_calls: int, run_cost: float, ended: bool, ask_no_plan: bool = False) -> dict:
    return _call("plan_metrics", {"snapshots": snapshots, "run_calls": int(run_calls), "run_cost": float(run_cost),
                                  "ended": bool(ended), "ask_no_plan": bool(ask_no_plan)})


def summary(runs: list, recorder_live: bool = False) -> dict:
    """{client label: figures}; the empty client is labelled UNKNOWN_CLIENT. While the plan recorder is not live,
    planned_share is null with planned_share_note "not recorded"."""
    out = _call("delegation_summary", {"runs": runs, "recorder_live": bool(recorder_live)})
    return {(k or UNKNOWN_CLIENT): v for k, v in out.items()}


def summary_per_run_live(runs: list) -> dict:
    """`summary` with the per-run recorder rule: the shape figures cover every run, the plan figures (planned_share,
    completion, replans) only the runs with `live` true (rows, or started after capture began). A client with no live
    run keeps planned_share null with the "not recorded" note."""
    out = summary(runs, False)
    live = [r for r in runs if r.get("live")]
    if live:
        for client, v in summary(live, True).items():
            if client in out:
                for k in ("planned_share", "planned_share_note", "plan_recorded_runs", "median_completion", "replans_per_run"):
                    out[client][k] = v[k]
    return out


# --- Delegated administration scopes (enterprise model D-E1). Contract with the monitoring build (E2): names and
# shapes are fixed. Facts only: the Rust core (`cc_catalog::delegated`) decides what a scope allows.
_SCOPE_FAILURES = {"count": 0}


def _empty_scopes() -> dict:
    return {"department_admin": [], "application_owner": [], "auditor": {"org": False, "departments": []}}


def scope_failures() -> int:
    """How many delegated-scope reads failed (database errors answered as empty scopes)."""
    return _SCOPE_FAILURES["count"]


def delegated_scopes(conn, principal_id: str) -> dict:
    """`{"department_admin": [department_id], "application_owner": [application_id], "auditor": {"org": bool,
    "departments": [department_id]}}` of the principal's active delegations. Never raises: a database error answers
    the same shape empty and is counted (`scope_failures`)."""
    try:
        from context_compiler import delegation_store
        return delegation_store.scopes_of(conn, str(principal_id or ""))
    except Exception as e:  # noqa: BLE001 - fail closed: no delegated authority
        _SCOPE_FAILURES["count"] += 1
        import logging
        logging.getLogger("context_compiler.delegation").warning("delegated scopes unreadable: %s", type(e).__name__)
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return _empty_scopes()


def effective_scope_for(conn, principal_id, role) -> dict:
    """What `role` covers for the principal: `{"kind": "org"|"department"|"workspace"|"application"|"none",
    "department_ids", "workspace_ids", "application_ids"}`. A department admin's departments resolve to ALL their
    workspaces (cc_workspace_departments); an org auditor is `org`; a department auditor `department`; an
    application owner `application` (with each application's workspace). Unknown role or nothing held: `none`."""
    out = {"kind": "none", "department_ids": [], "workspace_ids": [], "application_ids": []}
    s = delegated_scopes(conn, principal_id)
    try:
        if role == "auditor" and s["auditor"]["org"]:
            return {**out, "kind": "org"}
        deps = s["department_admin"] if role == "department_admin" else (
            s["auditor"]["departments"] if role == "auditor" else [])
        if deps:
            rows = conn.execute("SELECT workspace_id FROM cc_workspace_departments WHERE department_id = ANY(%s) "
                                "ORDER BY workspace_id", (deps,)).fetchall()
            return {**out, "kind": "department", "department_ids": sorted(deps), "workspace_ids": [r[0] for r in rows]}
        if role == "application_owner" and s["application_owner"]:
            apps = s["application_owner"]
            rows = conn.execute("SELECT DISTINCT workspace_id FROM cc_applications WHERE application_id = ANY(%s) "
                                "ORDER BY workspace_id", (apps,)).fetchall()
            return {**out, "kind": "application", "application_ids": sorted(apps), "workspace_ids": [r[0] for r in rows]}
    except Exception as e:  # noqa: BLE001
        _SCOPE_FAILURES["count"] += 1
        import logging
        logging.getLogger("context_compiler.delegation").warning("effective scope unreadable: %s", type(e).__name__)
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
    return out


def decide(actor: dict, action: str, resource: dict, target_role: str = "", exceeds_policy: bool = False) -> dict:
    """The Rust delegated decision (`cc_catalog::delegated::decide` through `_core.catalog_decide`): `{"allowed",
    "reason", "held_as"?}`. Any failure (old core, bad answer) is a denial `engine_unavailable`."""
    try:
        from context_compiler import _core
        out = json.loads(_core.catalog_decide(json.dumps({"op": "delegated_decide", "ask": {
            "actor": actor, "action": action, "resource": resource, "target_role": target_role,
            "exceeds_policy": bool(exceeds_policy)}})))
        if out.get("ok") is True and isinstance(out.get("allowed"), bool):
            return out
    except Exception:  # noqa: BLE001 - fail closed
        pass
    return {"allowed": False, "reason": "engine_unavailable"}


def core_op(op: str) -> Optional[dict]:
    """A read-only op of the delegated engine (`delegated_roles`, `delegated_actions`, `delegated_matrix`); None when
    the core lacks it."""
    try:
        from context_compiler import _core
        out = json.loads(_core.catalog_decide(json.dumps({"op": op})))
        return out if out.get("ok") is True else None
    except Exception:  # noqa: BLE001
        return None
