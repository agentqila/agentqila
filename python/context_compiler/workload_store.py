"""Admin-configured mappings from a cloud workload identity to a service principal and workspace (table
`cc_workload_mappings`, classified `direct`: it carries a workspace). Two providers: `aws_iam` (an IAM role ARN, with
an optional pattern for the session name) and `oidc` (an issuer, an audience and a subject pattern: Entra managed
identity / workload tokens, GCP ID tokens). Whether a mapping is acceptable and which one an identity selects are
Rust's decisions (`idp.workload_check_mapping`, `idp.workload_resolve`); this module keeps the rows."""
from __future__ import annotations

import secrets
from typing import Any

from context_compiler import idp
from context_compiler.workspace_store import WorkspaceWriteError

COLUMNS = ("mapping_id", "provider", "match_value", "session_match", "issuer", "audience", "principal_id",
           "workspace_id")
MAX_MAPPINGS = 500


def _row(r: tuple) -> dict:
    return dict(zip(COLUMNS, r))


def rust_form(m: dict) -> dict:
    """A stored row in the shape the core takes."""
    out = {"mapping_id": m["mapping_id"], "provider": m["provider"], "match": m["match_value"],
           "principal_id": m["principal_id"], "workspace_id": m["workspace_id"]}
    for k in ("session_match", "issuer", "audience"):
        if m.get(k):
            out[k] = m[k]
    return out


def active(conn: Any) -> list:
    """Every unrevoked mapping, in the core's shape."""
    rows = conn.execute(f"SELECT {', '.join(COLUMNS)} FROM cc_workload_mappings WHERE revoked_at IS NULL "
                        "ORDER BY created_at, mapping_id LIMIT %s", (MAX_MAPPINGS,)).fetchall()
    return [rust_form(_row(r)) for r in rows]


def list_all(conn: Any) -> list:
    rows = conn.execute(f"SELECT {', '.join(COLUMNS)}, created_at, created_by, revoked_at FROM cc_workload_mappings "
                        "ORDER BY created_at DESC, mapping_id LIMIT %s", (MAX_MAPPINGS,)).fetchall()
    out = []
    for r in rows:
        d = _row(r[:len(COLUMNS)])
        d["created_at"], d["created_by"] = r[-3].isoformat(), r[-2]
        d["revoked_at"] = r[-1].isoformat() if r[-1] is not None else None
        out.append(d)
    return out


def create(conn: Any, fields: dict, actor: str) -> dict:
    """Add a mapping. The service principal (or agent) must exist and be active, the workspace must exist, and the
    core must accept the row. Returns the stored row."""
    if not isinstance(fields, dict):
        raise WorkspaceWriteError("expected an object")
    allowed = {"provider", "match", "session_match", "issuer", "audience", "principal_id", "workspace_id"}
    if set(fields) - allowed:
        raise WorkspaceWriteError("unknown field: " + ", ".join(sorted(set(fields) - allowed)))
    mapping_id = "wm_" + secrets.token_hex(8)
    candidate = {"mapping_id": mapping_id, **{k: v for k, v in fields.items() if v not in (None, "")}}
    for k, v in candidate.items():
        if not isinstance(v, str):
            raise WorkspaceWriteError(f"{k} must be a string")
    verdict = idp.workload_check_mapping(candidate)
    if not verdict["valid"]:
        raise WorkspaceWriteError("invalid mapping: " + str(verdict["reason"]))
    p = conn.execute("SELECT kind, status FROM cc_principals WHERE principal_id = %s",
                     (candidate["principal_id"],)).fetchone()
    if p is None or p[0] not in ("service_principal", "agent") or p[1] != "active":
        raise WorkspaceWriteError("principal_id must be an active service principal or agent")
    if conn.execute("SELECT 1 FROM cc_workspaces WHERE workspace_id = %s", (candidate["workspace_id"],)).fetchone() is None:
        raise WorkspaceWriteError("workspace_id: unknown workspace")
    conn.execute("""INSERT INTO cc_workload_mappings (mapping_id, provider, match_value, session_match, issuer,
                    audience, principal_id, workspace_id, created_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                 (mapping_id, candidate["provider"], candidate["match"], candidate.get("session_match"),
                  candidate.get("issuer"), candidate.get("audience"), candidate["principal_id"],
                  candidate["workspace_id"], actor))
    return {"mapping_id": mapping_id, "provider": candidate["provider"], "match_value": candidate["match"],
            "session_match": candidate.get("session_match"), "issuer": candidate.get("issuer"),
            "audience": candidate.get("audience"), "principal_id": candidate["principal_id"],
            "workspace_id": candidate["workspace_id"]}


def revoke(conn: Any, mapping_id: str, actor: str) -> bool:
    """Revoke a mapping and the live `sp_access` tokens it issued is not tracked per mapping: tokens expire in 15
    minutes. True when it was active."""
    row = conn.execute("UPDATE cc_workload_mappings SET revoked_at = NOW() WHERE mapping_id = %s AND revoked_at IS NULL "
                       "RETURNING 1", (mapping_id,)).fetchone()
    return row is not None
