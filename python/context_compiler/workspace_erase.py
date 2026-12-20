"""Erase one workspace's recorded activity from the shared database (docs/deployment/customer-guide.md, "Retention and
deletion"). Run by an operator with the database owner's DSN through `python -m context_compiler.cli db erase-workspace`.

What goes: the workspace's runs and everything hung on them (spans, telemetry, stored content, PII-vault values,
LLM usage, trace steps, tool decisions, guard events, rule firings, attachment events, evaluations, annotations),
its tool-access decisions and counters, budget events, checkpoint rows, MCP sessions, auth events, A2A tasks and
device codes. What stays: the workspace row, its members, tokens, bindings, quotas, budget limits and delegations
(cc_delegations: application owners of its applications; configuration:
revoke or remove those in the dashboard), and the budget ledger, leases and runtime charges unless `include_ledger`
(the ledger is the money record: kept at least 400 days by the retention rules).

One transaction: everything or nothing. `dry_run` runs the same deletes and rolls back, so the counts are exact."""
from __future__ import annotations

from typing import Any, Dict, Optional

#: Tables with these link columns, deleted before the rows they hang on. (table, columns that link to the run set R
#: and the span set S): a row goes when ANY listed link matches.
_BY_RUN_OR_SPAN = (
    ("cc_annotations", (None, "span_id")), ("cc_breakpoint_events", (None, "span_id")),
    ("cc_telemetry", ("run_id", "span_id")), ("cc_trace_steps", ("run_id", "span_id")),
    ("cc_ask_first_events", ("run_id", "span_id")), ("cc_cbe_evaluations", ("run_id", "span_id")),
    ("cc_guardrail_events", ("run_id", "span_id")), ("cc_llm_usage", ("run_id", "span_id")),
    ("cc_prompt_usage", ("run_id", "span_id")),
)
_BY_RUN = ("cc_tool_decisions", "cc_attachment_events", "cc_run_projects", "cc_guard_stops", "cc_rule_firings",
           "cc_run_namespaces", "cc_turn_repairs", "cc_advisor_actions", "cc_cache_misses",
           "cc_plan_snapshots")
#: Tables with a workspace_id column that hold activity or ephemeral state (not configuration).
_BY_WORKSPACE = ("cc_client_tool_events", "cc_tool_access_decisions", "cc_tool_access_minutes", "cc_application_use_minutes", "cc_budget_events", "cc_guard_event_workspaces",
                 "cc_auth_events", "cc_otlp_spans_seen", "cc_managed_checks", "cc_mcp_sessions", "cc_checkpoint_pins", "cc_checkpoint_seen",
                 "cc_checkpoint_conversations",
                 "cc_response_chain", "cc_device_codes", "cc_a2a_tickets", "cc_a2a_push_configs", "cc_a2a_tasks", "cc_a2a_contexts",
                 "cc_compression_shadow", "cc_finding_state", "cc_finding_audit", "cc_action_state", "cc_action_previews", "cc_action_meta", "cc_run_events", "cc_context_manifest", "cc_flight_events", "cc_interventions", "cc_assurance_records", "cc_assurance_nonces", "cc_assurance_heads", "cc_peer_requests",
                 # task readiness: assessments, and the per-workspace settings overrides (stuck alerts, readiness)
                 "cc_readiness", "cc_readiness_settings", "cc_eval_judging_settings", "cc_stuck_settings",
                 "cc_eval_quality_thresholds",
                 "cc_eval_jobs",
                 # telemetry schema profile and its audit (digests and actor names only)
                 "cc_workspace_settings", "cc_privacy_audit",
                 # re-identification requests and approvals (the sealed copies go with cc_run_workspaces above)
                 "cc_reident_approvals", "cc_reident_requests",
                 # stored alert episodes of the workspace's own scope and their outbox rows (alert_jobs; content-free)
                 "cc_monitor_alert_outbox", "cc_monitor_alerts")
_LEDGER = ("cc_budget_ledger", "cc_budget_leases", "cc_runtime_charges")

_R = "(SELECT run_id FROM cc_run_workspaces WHERE workspace_id = %(ws)s)"
_S = f"(SELECT span_id FROM cc_spans WHERE run_id IN {_R})"
_P = (f"(SELECT packet_id FROM cc_telemetry WHERE packet_id IS NOT NULL AND "
      f"(run_id IN {_R} OR span_id IN {_S}))")


def _exists(conn: Any, table: str) -> bool:
    return conn.execute("SELECT to_regclass(%s) IS NOT NULL", (table,)).fetchone()[0]


def _delete(conn: Any, out: Dict[str, Optional[int]], table: str, where: str, ws: str) -> None:
    if not _exists(conn, table):
        out[table] = None
        return
    # table and where are constants of this module; the workspace id is always a bound parameter
    out[table] = conn.execute(f"DELETE FROM {table} WHERE {where}", {"ws": ws}).rowcount


def erase_workspace_data(conn: Any, workspace_id: str, *, include_ledger: bool = False,
                         dry_run: bool = False, actor: str = "operator-cli",
                         commit: bool = True) -> Dict[str, Optional[int]]:
    """Delete the workspace's activity (see the module doc) in one transaction; {table: rows deleted, None when the
    table does not exist in this database}. Raises ValueError for an unknown workspace. `dry_run` rolls back."""
    ws = str(workspace_id or "").strip()
    if not ws:
        raise ValueError("a workspace id is required")
    out: Dict[str, Optional[int]] = {}
    try:
        if not conn.execute("SELECT 1 FROM cc_workspaces WHERE workspace_id = %s", (ws,)).fetchone():
            raise ValueError(f"no workspace {ws}")
        has_runs = _exists(conn, "cc_run_workspaces") and _exists(conn, "cc_spans") and _exists(conn, "cc_telemetry")
        if has_runs:
            _delete(conn, out, "cc_content", f"packet_id IN {_P}", ws)
            for table, (rcol, scol) in _BY_RUN_OR_SPAN:
                parts = ([f"{rcol} IN {_R}"] if rcol else []) + [f"{scol} IN {_S}"]
                _delete(conn, out, table, " OR ".join(parts), ws)
            for table in _BY_RUN:
                _delete(conn, out, table, f"run_id IN {_R}", ws)
            if _exists(conn, "cc_guard_events"):
                _delete(conn, out, "cc_guard_events",
                        f"run_id IN {_R} OR root_run_id IN {_R} OR request_id IN "
                        f"(SELECT request_id FROM cc_guard_event_workspaces WHERE workspace_id = %(ws)s)", ws)
            _delete(conn, out, "cc_spans", f"run_id IN {_R}", ws)
            _delete(conn, out, "cc_runs", f"run_id IN {_R}", ws)
            _delete(conn, out, "cc_run_workspaces", "workspace_id = %(ws)s", ws)
        # the PII vault keys values as '<workspace_id>/<conversation>' (SO24)
        _delete(conn, out, "cc_pii_vault", "left(conversation_id, length(%(ws)s) + 1) = %(ws)s || '/'", ws)
        for table in _BY_WORKSPACE:
            _delete(conn, out, table, "workspace_id = %(ws)s", ws)
        if _exists(conn, "cc_monitor_alerts"):  # org / department alerts ABOUT the workspace (subject), and their outbox
            _delete(conn, out, "cc_monitor_alert_outbox", "alert_key IN (SELECT alert_key FROM cc_monitor_alerts WHERE "
                    "subject_id = %(ws)s)", ws)
            _delete(conn, out, "cc_monitor_alerts", "subject_id = %(ws)s", ws)
        if include_ledger:
            for table in _LEDGER:
                _delete(conn, out, table, "workspace_id = %(ws)s", ws)
    except BaseException:
        conn.rollback()
        raise
    if dry_run:
        conn.rollback()
    else:
        from context_compiler import audit_chain
        audit_chain.append(conn, action="workspace_data_erased", resource_id=ws[:255],
                           detail=f"rows={sum(v or 0 for v in out.values())}; ledger={'yes' if include_ledger else 'no'}", actor=actor)
        if commit:  # the workspace delete owns its transaction and commits once at the end
            conn.commit()
    return out
