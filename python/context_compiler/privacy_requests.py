"""Operator-reviewed data-subject export/erase of explicitly identified activity.

No identity is inferred from prompt text or workspace membership. A controller must
verify the subject and review the scope manifest. Backups/providers are separate.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any


def validate(manifest: dict) -> dict:
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be an object")
    if set(manifest) - {"case_id", "org_id", "workspace_id", "run_ids", "eval_run_ids"}:
        raise ValueError("unknown manifest field")
    out = {}
    for key in ("case_id", "org_id", "workspace_id"):
        value = manifest.get(key)
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", value):
            raise ValueError(f"invalid {key}")
        out[key] = value
    for key in ("run_ids", "eval_run_ids"):
        values = manifest.get(key, [])
        if (not isinstance(values, list) or len(values) > 10000
                or any(not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", v) for v in values)):
            raise ValueError(f"invalid {key}")
        out[key] = sorted(set(values))
    if not out["run_ids"] and not out["eval_run_ids"]:
        raise ValueError("explicit run selection required")
    return out


def _inventory(conn):
    rows = conn.execute("""SELECT c.table_name, c.column_name FROM information_schema.columns c
        JOIN information_schema.tables t ON t.table_schema=c.table_schema AND t.table_name=c.table_name
        WHERE c.table_schema=current_schema() AND t.table_type='BASE TABLE'
        AND left(c.table_name,3)='cc_'""").fetchall()
    tables = {}
    for table, column in rows:
        tables.setdefault(table, set()).add(column)
    return tables


def _order(conn, tables):
    """Delete referencing tables first. Refuse cycles rather than disable constraints."""
    rows = conn.execute("""SELECT a.relname, b.relname FROM pg_constraint k
        JOIN pg_class a ON a.oid=k.conrelid JOIN pg_class b ON b.oid=k.confrelid
        JOIN pg_namespace n ON n.oid=a.relnamespace
        WHERE k.contype='f' AND n.nspname=current_schema() AND a.oid<>b.oid""").fetchall()
    pending = set(tables)
    result = []
    while pending:
        ready = sorted(t for t in pending if not any(child in pending and parent == t for child, parent in rows))
        if not ready:
            raise ValueError("activity foreign-key cycle requires manual review")
        result.extend(ready)
        pending.difference_update(ready)
    return result


def process(conn: Any, manifest: dict, *, action: str, apply: bool = False,
            actor: str = "operator-cli", max_rows: int = 10000) -> dict:
    """One transaction; caller supplies a fresh, idle, privileged connection.

    Export returns protected stored values (no decryption). Erase defaults to counts.
    Unknown/unassigned/foreign roots refuse the whole operation. No commits on failure.
    """
    from psycopg import sql
    m = validate(manifest)
    if action not in ("export", "erase") or not isinstance(max_rows, int) or max_rows < 1:
        raise ValueError("invalid privacy operation")
    if conn.info.transaction_status != 0:
        raise ValueError("privacy operation requires an idle connection")
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        conn.execute("SET LOCAL lock_timeout='5s'")
        conn.execute("SET LOCAL statement_timeout='30s'")
        if not conn.execute("SELECT 1 FROM cc_workspaces WHERE workspace_id=%s AND org_id=%s FOR UPDATE",
                            (m["workspace_id"], m["org_id"])).fetchone():
            raise ValueError("workspace outside requested organization")
        if m["run_ids"]:
            found = conn.execute("""SELECT r.run_id::text FROM cc_runs r JOIN cc_run_workspaces w USING(run_id)
                WHERE w.workspace_id=%s AND r.run_id::text=ANY(%s) FOR UPDATE OF r""",
                (m["workspace_id"], m["run_ids"])).fetchall()
            if {r[0] for r in found} != set(m["run_ids"]):
                raise ValueError("unknown, unassigned or foreign run")
            if conn.execute("""SELECT 1 FROM cc_runs WHERE parent_run_id::text=ANY(%s)
                AND NOT (run_id::text=ANY(%s)) LIMIT 1""", (m["run_ids"], m["run_ids"])).fetchone():
                raise ValueError("review and explicitly include descendant runs")
        if m["eval_run_ids"]:
            allowed_eval = [m["workspace_id"]] + (["default"] if m["workspace_id"] == "ws_default" else [])
            found = conn.execute("""SELECT run_id FROM cc_eval_runs WHERE workspace_id=ANY(%s)
                AND run_id=ANY(%s) FOR UPDATE""", (allowed_eval, m["eval_run_ids"])).fetchall()
            if {r[0] for r in found} != set(m["eval_run_ids"]):
                raise ValueError("unknown or foreign evaluation run")
        inventory = _inventory(conn)
        spans = []
        if "cc_spans" in inventory:
            spans = [r[0] for r in conn.execute("SELECT span_id::text FROM cc_spans WHERE run_id::text=ANY(%s)",
                                              (m["run_ids"],)).fetchall()]
        packets = []
        if "cc_telemetry" in inventory:
            packets = [r[0] for r in conn.execute("""SELECT packet_id::text FROM cc_telemetry
                WHERE run_id::text=ANY(%s) OR span_id::text=ANY(%s)""", (m["run_ids"], spans)).fetchall()]
        plan = {}
        for table, columns in inventory.items():
            # Financial/security records can have separate lawful retention requirements.
            if table in ("cc_audit_log", "cc_auth_events", "cc_budget_ledger", "cc_runtime_charges", "cc_budget_leases"):
                continue
            candidates = {"run_id": m["eval_run_ids"] if table.startswith("cc_eval_") else m["run_ids"],
                          "span_id": spans, "packet_id": packets}
            clauses, args = [], []
            for column, values in candidates.items():
                if column in columns and values:
                    clauses.append(sql.SQL("{}::text=ANY(%s)").format(sql.Identifier(column)))
                    args.append(values)
            if not clauses:
                continue
            where = sql.SQL(" OR ").join(clauses)
            if "workspace_id" in columns:
                # Legacy eval data has a documented 'default' alias only for ws_default.
                allowed = [m["workspace_id"]]
                if table.startswith("cc_eval_") and m["workspace_id"] == "ws_default":
                    allowed.append("default")
                conflict = sql.SQL("SELECT 1 FROM {} WHERE ({}) AND (workspace_id IS NULL OR NOT (workspace_id=ANY(%s))) LIMIT 1").format(
                    sql.Identifier(table), where)
                if conn.execute(conflict, [*args, allowed]).fetchone():
                    raise ValueError("linked activity has inconsistent workspace ownership; manual review required")
                where = sql.SQL("({}) AND workspace_id=ANY(%s)").format(where)
                args.append(allowed)
            plan[table] = where, args
        counts, data = {}, {}
        for table, (where, args) in plan.items():
            query = sql.SQL("SELECT count(*) FROM {} WHERE {}").format(sql.Identifier(table), where)
            counts[table] = conn.execute(query, args).fetchone()[0]
        if sum(counts.values()) > max_rows:
            raise ValueError("row limit exceeded; review a smaller scope or raise --max-rows")
        if action == "export":
            for table, (where, args) in plan.items():
                data[table] = [r[0] for r in conn.execute(
                    sql.SQL("SELECT to_jsonb(t) FROM {} t WHERE {}").format(sql.Identifier(table), where), args).fetchall()]
        elif apply:
            for table in _order(conn, plan):
                where, args = plan[table]
                conn.execute(sql.SQL("DELETE FROM {} WHERE {}").format(sql.Identifier(table), where), args)
        receipt = {"case_id": m["case_id"], "action": action, "applied": action == "erase" and apply,
                   "counts": counts, "coverage": "selected activity records only",
                   "manual_review": ["identity/accounts", "audit/security/financial retention", "datasets/shared workflow artifacts",
                                     "vault/checkpoints/request-only activity", "rollups", "outbox/files/logs", "providers/exports/backups"]}
        # A failure to record the receipt rolls back erasure. No names or prompt text in the audit entry.
        digest = hashlib.sha256(json.dumps(m, sort_keys=True).encode()).hexdigest()
        if action == "export" or apply:
            from context_compiler import audit_chain
            audit_chain.append(
                conn, action="privacy_" + action, resource_id=m["case_id"], actor=actor,
                detail=json.dumps({"manifest_sha256": digest, "rows": sum(counts.values()), "coverage": receipt["coverage"]}),
                org=m["org_id"] if "org_id" in inventory.get("cc_audit_log", set()) else audit_chain.SESSION_ORG)
        if action == "export":
            receipt["records"] = data
        return receipt
