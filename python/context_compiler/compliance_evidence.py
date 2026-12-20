"""Evidence for the compliance scanner: values read from modules that already compute them (privacy mode, key management,
the audit log, access reviews, identity settings, instance settings, egress and moderation switches). Nothing is recomputed
here. A value that cannot be read is LEFT OUT, so the control that needs it is "not assessed", never compliant. Values are
facts (a mode, a count, a flag), never content, keys or secrets.

The catalogue of keys lives in Rust (`cc_compliance::evidence`)."""
from __future__ import annotations

import logging
import os
from typing import Any, Mapping, Optional

logger = logging.getLogger("context_compiler.compliance_evidence")


def _try(name: str, fn) -> Any:
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 - an unreadable source is "not assessed", never a pass
        logger.info("compliance evidence %s unavailable: %s", name, type(e).__name__)
        return None


def _scalar(conn: Any, sql: str, params: tuple = ()) -> Any:
    row = conn.execute(sql, params).fetchone()
    return row[0] if row else None


def collect(conn: Optional[Any], *, org_id: str = "", workspace_id: str = "", shared: bool = False,
            env: Optional[Mapping[str, str]] = None, proxy_status: Optional[dict] = None) -> dict:
    """The evidence map for one scope. `conn` is a system connection (read only here) or None (no database)."""
    env = os.environ if env is None else env
    ev: dict = {}

    def put(key: str, value: Any) -> None:
        if value is not None:
            ev[key] = value

    if conn is not None:
        def privacy_mode() -> Any:
            from context_compiler import privacy_mode as pm
            v = pm.view(conn)
            if workspace_id and workspace_id in v["workspaces"]:
                return v["workspaces"][workspace_id]["effective"]
            return v["floor"]
        put("privacy.mode", _try("privacy.mode", privacy_mode))

        def keys_health() -> Any:
            from context_compiler import key_management as km
            org = org_id or "org_default"
            return km.status(conn, km.get_ring(), org, live=False, counts={"envelope_rows": 0, "legacy_rows": 0})["health"]
        put("keys.health", _try("keys.health", keys_health))

        put("audit.rows_30d", _try("audit.rows_30d", lambda: int(_scalar(
            conn, "SELECT COUNT(*) FROM cc_audit_log WHERE timestamp > NOW() - INTERVAL '30 days'"))))

        if shared:
            put("access.reviews_closed_90d", _try("access.reviews_closed_90d", lambda: int(_scalar(
                conn, "SELECT COUNT(*) FROM cc_access_reviews WHERE status = 'closed' AND closed_at > NOW() - INTERVAL '90 days'"
                      + (" AND org_id = %s" if org_id else ""), (org_id,) if org_id else ()))))

        def retention() -> Any:
            # the workspace's own period, else the shortest any workspace sets, else the default every workspace starts with
            from context_compiler import privacy_stage
            if workspace_id:
                return int(privacy_stage.of(conn, workspace_id).retention_days)
            n = _scalar(conn, "SELECT MIN((settings -> 'telemetry_schema' ->> 'retention_days')::int) FROM cc_workspace_settings "
                              "WHERE settings -> 'telemetry_schema' ->> 'retention_days' ~ '^[0-9]+$'")
            return int(n) if n is not None else int(privacy_stage.DEFAULT.retention_days)
        put("retention.days", _try("retention.days", retention))

        # Model connections: what the data-handling guard (cc-models) may send a third party, and whether we can see where it runs.
        # `content_allowed` is the admin's explicit allow the guard reads; a hosted provider other than Bedrock/Vertex has no region field.
        org_sql = " AND org_id = %s" if org_id else ""
        org_args = (org_id,) if org_id else ()

        def third_party_content() -> Any:
            top = _scalar(conn, "SELECT MAX(CASE content_allowed WHEN 'full' THEN 2 WHEN 'redacted' THEN 1 ELSE 0 END) FROM cc_model_connections "
                                "WHERE enabled AND data_class = 'third_party'" + org_sql, org_args)
            return ("none", "redacted", "full")[int(top or 0)]
        put("models.third_party_content", _try("models.third_party_content", third_party_content))

        put("residency.unknown_location_connections", _try("residency.unknown_location_connections", lambda: int(_scalar(
            conn, "SELECT COUNT(*) FROM cc_model_connections WHERE enabled AND data_class = 'third_party' "
                  "AND COALESCE(settings ->> 'region', '') = ''" + org_sql, org_args))))

        # Agentic-risk evidence (OWASP Top 10 for Agentic Applications). Each read runs in its own savepoint, so a missing table
        # or a failed query leaves only that key out and never poisons the connection for the next read.
        def guarded(fn):
            def run() -> Any:
                with conn.transaction():
                    return fn()
            return run

        def unregistered_policy() -> Any:
            v = _scalar(conn, "SELECT unregistered_tools FROM cc_tool_policy WHERE org_id = %s", (org_id or "org_default",))
            return v if v in ("allow", "withhold") else None
        put("tools.unregistered_policy", _try("tools.unregistered_policy", guarded(unregistered_policy)))

        def owner_pct() -> Any:
            if workspace_id:
                row = conn.execute("SELECT COUNT(*), COUNT(*) FILTER (WHERE btrim(COALESCE(owner_principal_id, '')) <> '') FROM cc_agents "
                                   "WHERE workspace_id = %s", (workspace_id,)).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*), COUNT(*) FILTER (WHERE btrim(COALESCE(a.owner_principal_id, '')) <> '') FROM cc_agents a "
                                   "JOIN cc_workspaces w ON w.workspace_id = a.workspace_id" + (" WHERE w.org_id = %s" if org_id else ""),
                                   (org_id,) if org_id else ()).fetchone()
            total, owned = int(row[0]), int(row[1])
            return None if total == 0 else int(owned * 100 // total)  # no agents: nothing to assess
        put("identity.agents_with_owner_pct", _try("identity.agents_with_owner_pct", guarded(owner_pct)))

        def quarantined() -> Any:
            n = 0
            for sql in ("SELECT COUNT(*) FROM cc_mcp_servers m WHERE m.status = 'quarantined'",
                        "SELECT COUNT(*) FROM cc_a2a_agents g WHERE g.status = 'quarantined'"):
                n += int(_scalar(conn, sql) or 0)
            return n
        put("gateways.quarantined_count", _try("gateways.quarantined_count", guarded(quarantined)))

        def a2a_no_credential() -> Any:
            total = int(_scalar(conn, "SELECT COUNT(*) FROM cc_a2a_agents WHERE status <> 'disabled'") or 0)
            if total == 0:
                return None  # no agents behind the gateway: nothing to assess
            return int(_scalar(conn, "SELECT COUNT(*) FROM cc_a2a_agents WHERE status <> 'disabled' AND credential_ref IS NULL") or 0)
        put("a2a.agents_without_credential", _try("a2a.agents_without_credential", guarded(a2a_no_credential)))

        def budget_levels() -> Any:
            q = [("SELECT COUNT(*) FROM cc_workspace_budgets b JOIN cc_workspaces w ON w.workspace_id = b.workspace_id" + (" WHERE w.org_id = %s" if org_id else ""), (org_id,) if org_id else ()),
                 ("SELECT COUNT(*) FROM cc_department_budgets" + (" WHERE org_id = %s" if org_id else ""), (org_id,) if org_id else ()),
                 ("SELECT COUNT(*) FROM cc_namespace_budgets", ())]
            return sum(1 for sql, args in q if int(_scalar(conn, sql, args) or 0) > 0)
        put("budgets.configured_levels", _try("budgets.configured_levels", guarded(budget_levels)))

        def sso() -> Any:
            from context_compiler import idp_store
            s = idp_store.get_settings(conn, org_id) if org_id else idp_store.get_settings(conn)
            return bool(s.get("sso_enabled")) and bool(s.get("issuer"))
        put("access.sso_configured", _try("access.sso_configured", sso))

    def inst(name: str) -> Any:
        from context_compiler import instance_settings as iset
        return iset.effective(name, env)

    tok = _try("access.token_enforcement", lambda: inst("CC_LOCAL_TOKEN_ENFORCEMENT"))
    # outside local workspaces mode there is no per-workspace token rule to read; shared installs always require a token
    put("access.token_enforcement", "require_token" if shared else tok)
    put("monitoring.anomaly_enabled", _try("monitoring.anomaly_enabled", lambda: str(inst("CC_ANOMALY")).strip().lower() in ("1", "true", "yes", "on")))
    put("egress.strict", str(env.get("CC_EGRESS_STRICT", "")).strip().lower() in ("1", "true", "yes", "on"))
    put("moderation.enabled", str(env.get("CC_MODERATION", "1")).strip() != "0")

    def dsr() -> Any:
        from context_compiler import privacy_requests  # noqa: F401 - the export and erase tooling is importable
        return True
    put("dsr.available", _try("dsr.available", dsr))

    def telemetry() -> Any:
        from context_compiler.dashboard import platform_status
        t = platform_status._extras(proxy_status or {}).get("telemetry")
        return None if t is None else bool(t.get("export_enabled"))
    put("telemetry.export_enabled", _try("telemetry.export_enabled", telemetry))  # the proxy's own report; left out when it is unreachable

    def guard_present() -> Any:
        from context_compiler import _core
        return True if hasattr(_core, "secret_guard_detect") else None  # the guard is compiled into the request path
    put("guard.secret_scan", _try("guard.secret_scan", guard_present))
    put("guard.pii_redaction", _try("guard.pii_redaction", guard_present))

    def injection_present() -> Any:
        from context_compiler import _core
        return True if hasattr(_core, "GuardrailEngine") else None  # the injection presets ship in the request path's guardrail engine
    put("guard.injection_scan", _try("guard.injection_scan", injection_present))
    return ev
