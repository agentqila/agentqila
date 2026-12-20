"""Compliance frameworks: the row functions over `cc_compliance_frameworks`, `cc_compliance_scans` and
`cc_compliance_attestations` (metrics/schema.sql; the scope-ladder RLS shape). No rule lives here: which control passes,
whether an attestation is valid and how readiness is computed are Rust's answers (`compliance_core`). A scope is
`(scope_kind, scope_id, org_id, workspace_id)` with scope_kind system | org | department | workspace."""
from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone
from typing import Any, Optional

KINDS = ("system", "org", "department", "workspace")
MAX_HISTORY = 100


def new_scan_id() -> str:
    return "cs_" + secrets.token_hex(12)


def new_attestation_id() -> str:
    return "ca_" + secrets.token_hex(12)


def epoch(ts: Any) -> Optional[int]:
    if ts is None:
        return None
    return int(ts.timestamp())


def from_epoch(n: Optional[int]) -> Optional[datetime]:
    return None if n is None else datetime.fromtimestamp(int(n), tz=timezone.utc)


# --- enablement -------------------------------------------------------------------------------------------------------

def set_enabled(conn: Any, framework: str, scope: tuple, enabled: bool, actor: str) -> None:
    kind, sid, org, ws = scope
    conn.execute(
        """INSERT INTO cc_compliance_frameworks (framework_id, scope_kind, scope_id, org_id, workspace_id, enabled, changed_by, changed_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
           ON CONFLICT (framework_id, scope_kind, scope_id)
           DO UPDATE SET enabled = EXCLUDED.enabled, changed_by = EXCLUDED.changed_by, changed_at = NOW()""",
        (framework, kind, sid, org, ws, enabled, actor[:255]))


def enabled_map(conn: Any, scope: tuple) -> dict:
    """framework id -> {enabled, changed_by, changed_at} at one scope."""
    kind, sid = scope[0], scope[1]
    rows = conn.execute("SELECT framework_id, enabled, changed_by, changed_at FROM cc_compliance_frameworks WHERE scope_kind = %s AND scope_id = %s",
                        (kind, sid)).fetchall()
    return {r[0]: {"enabled": bool(r[1]), "changed_by": r[2], "changed_at": r[3].isoformat() if r[3] else None} for r in rows}


def is_enabled(conn: Any, framework: str, scope: tuple) -> bool:
    return bool(enabled_map(conn, scope).get(framework, {}).get("enabled"))


# --- scans ------------------------------------------------------------------------------------------------------------

def save_scan(conn: Any, scan_id: str, scope: tuple, result: dict, actor: str, trigger: str = "manual") -> None:
    kind, sid, org, ws = scope
    conn.execute(
        """INSERT INTO cc_compliance_scans (scan_id, framework_id, scope_kind, scope_id, org_id, workspace_id, readiness_pct, counts, result, trigger, scanned_by, scanned_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, to_timestamp(%s))""",
        (scan_id, result["framework"], kind, sid, org, ws, int(result["readiness_pct"]), json.dumps(result["counts"]),
         json.dumps(result), trigger, actor[:255], int(result["scanned_at"])))


def history(conn: Any, framework: str, scope: tuple, limit: int = 20) -> list:
    rows = conn.execute(
        """SELECT scan_id, readiness_pct, counts, trigger, scanned_by, scanned_at FROM cc_compliance_scans
           WHERE framework_id = %s AND scope_kind = %s AND scope_id = %s ORDER BY scanned_at DESC LIMIT %s""",
        (framework, scope[0], scope[1], max(1, min(int(limit), MAX_HISTORY)))).fetchall()
    return [{"scan_id": r[0], "readiness_pct": r[1], "counts": r[2] if isinstance(r[2], dict) else json.loads(r[2]), "trigger": r[3],
             "scanned_by": r[4], "scanned_at": epoch(r[5])} for r in rows]


def latest(conn: Any, framework: str, scope: tuple) -> Optional[dict]:
    """The newest stored scan result (full), with its id, or None."""
    r = conn.execute(
        """SELECT scan_id, result, scanned_by, trigger FROM cc_compliance_scans
           WHERE framework_id = %s AND scope_kind = %s AND scope_id = %s ORDER BY scanned_at DESC LIMIT 1""",
        (framework, scope[0], scope[1])).fetchone()
    if r is None:
        return None
    res = r[1] if isinstance(r[1], dict) else json.loads(r[1])
    return {**res, "scan_id": r[0], "scanned_by": r[2], "trigger": r[3]}


def latest_summaries(conn: Any, scope: tuple) -> dict:
    """framework id -> {scan_id, readiness_pct, counts, scanned_at} of its newest scan at one scope."""
    rows = conn.execute(
        """SELECT DISTINCT ON (framework_id) framework_id, scan_id, readiness_pct, counts, scanned_at FROM cc_compliance_scans
           WHERE scope_kind = %s AND scope_id = %s ORDER BY framework_id, scanned_at DESC""", (scope[0], scope[1])).fetchall()
    return {r[0]: {"scan_id": r[1], "readiness_pct": r[2], "counts": r[3] if isinstance(r[3], dict) else json.loads(r[3]),
                   "scanned_at": epoch(r[4])} for r in rows}


# --- attestations -----------------------------------------------------------------------------------------------------

def add_attestation(conn: Any, att_id: str, framework: str, scope: tuple, control_id: str, outcome: str, note: str, by: str,
                    at: int, expires_at: Optional[int]) -> None:
    kind, sid, org, ws = scope
    conn.execute(
        """INSERT INTO cc_compliance_attestations (attestation_id, framework_id, control_id, scope_kind, scope_id, org_id, workspace_id,
                                                   outcome, note, attested_by, attested_at, expires_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, to_timestamp(%s), %s)""",
        (att_id, framework, control_id, kind, sid, org, ws, outcome, note, by[:255], int(at), from_epoch(expires_at)))


def attestations(conn: Any, framework: str, scope: tuple) -> list:
    """Every attestation at a scope as the Rust scan reads them (`control_id, by, at, note, expires_at, outcome`); the scan
    takes the newest per control."""
    rows = conn.execute(
        """SELECT attestation_id, control_id, attested_by, attested_at, note, expires_at, outcome FROM cc_compliance_attestations
           WHERE framework_id = %s AND scope_kind = %s AND scope_id = %s ORDER BY attested_at DESC LIMIT 2000""",
        (framework, scope[0], scope[1])).fetchall()
    return [{"attestation_id": r[0], "control_id": r[1], "by": r[2], "at": epoch(r[3]), "note": r[4], "expires_at": epoch(r[5]), "outcome": r[6]}
            for r in rows]
