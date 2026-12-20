"""The first-level response ladder by agent criticality: store, view and audit helpers (thin: Rust decides).

Every rule (tiers, steps, modes, bounds, defaults, resolution, validation, the tighten-only and ordering rules) is
`cc_baseline::ladder`, bound as `_core.baseline_ladder`. This module reads and writes the stored overrides, checks the
optimistic version and builds the view the dashboard renders; it never decides what a value means.

Store: `cc_response_ladder` (RLS shape `org`: org_id on every row). One row per (org, scope): scope `org` is the
organization's override, any other scope is a workspace id. `config` is the sparse override (`{tiers: {tier: {step:
{mode, after_min}}}}`), `version` counts changes of the row (0 = no row yet) and is what a save must quote.

Nothing here acts on an anomaly: the ladder is the policy a responder (an owner, a later automatic step) reads.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple

from context_compiler import _core

ORG_SCOPE = "org"
AUDIT_ACTION = "response_ladder_change"


class LadderError(Exception):
    """Refused: `status` is the HTTP code, `code` a fixed word, `errors` the `{field, code}` list from Rust."""

    def __init__(self, code: str, errors: Optional[List[dict]] = None, status: int = 422, extra: Optional[dict] = None):
        super().__init__(code)
        self.code, self.errors, self.status, self.extra = code, errors or [], status, extra or {}


#: Kept identical to the block in metrics/schema.sql (a test checks it): the dashboard creates the table itself when the
#: proxy, which applies schema.sql, has not run since it was added. Additive and idempotent.
SCHEMA_SQL = """CREATE TABLE IF NOT EXISTS cc_response_ladder (
    org_id     VARCHAR(64) NOT NULL,
    scope      VARCHAR(64) NOT NULL,
    config     JSONB NOT NULL DEFAULT '{}',
    version    INTEGER NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by VARCHAR(255) NOT NULL DEFAULT 'system',
    PRIMARY KEY (org_id, scope)
)"""


def ensure_schema(conn: Any) -> None:
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    if conn.execute("SELECT to_regclass('cc_response_ladder') IS NOT NULL").fetchone()[0]:
        return
    conn.execute(SCHEMA_SQL)


def _call(op: str, args: Optional[dict] = None) -> Any:
    return json.loads(_core.baseline_ladder(op, json.dumps(args or {})))


def schema() -> dict:
    """Tiers, steps, modes, bounds and defaults, from Rust."""
    return _call("schema")


def digest(config: Optional[dict]) -> str:
    return hashlib.sha256(json.dumps(config or {}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def load_row(conn: Any, org_id: str, scope: str) -> Dict[str, Any]:
    row = conn.execute("SELECT config, version, updated_at, updated_by FROM cc_response_ladder "
                       "WHERE org_id = %s AND scope = %s", (org_id, scope)).fetchone()
    if not row:
        return {"config": {}, "version": 0, "updated_at": None, "updated_by": None}
    cfg = row[0]
    if isinstance(cfg, str):
        cfg = json.loads(cfg)
    at = row[2]
    return {"config": cfg if isinstance(cfg, dict) else {}, "version": int(row[1]),
            "updated_at": at.isoformat() if hasattr(at, "isoformat") else at, "updated_by": row[3]}


def org_of_workspace(conn: Any, workspace: str, default: str) -> str:
    try:
        row = conn.execute("SELECT org_id FROM cc_workspaces WHERE workspace_id = %s", (workspace,)).fetchone()
    except Exception:
        conn.rollback()
        return default
    return str(row[0]) if row and row[0] else default


def view(conn: Any, org_id: str, workspace: str, can_edit_workspace: bool, can_edit_org: bool) -> Dict[str, Any]:
    org, ws = load_row(conn, org_id, ORG_SCOPE), load_row(conn, org_id, workspace)
    eff = _call("resolve", {"org": org["config"], "workspace": ws["config"]})
    return {"workspace_id": workspace, "org_id": org_id, "schema": schema(), "effective": eff["tiers"],
            "org": org, "workspace": ws, "can_edit_workspace": bool(can_edit_workspace),
            "can_edit_org": bool(can_edit_org), "edit_note": None if can_edit_workspace else
            "Only a workspace admin can change this. Ask an admin of this workspace."}


def validate(level: str, config: Any, org_config: dict) -> dict:
    """The canonical sparse override for `level` (`org` or `workspace`); raises LadderError with Rust's refusals."""
    if not isinstance(config, dict):
        raise LadderError("invalid_config", [{"field": "", "code": "not_an_object"}], 400)
    out = _call("validate", {"level": level, "config": config, "org": org_config})
    if not out.get("ok"):
        raise LadderError("invalid_config", out.get("errors") or [], 422)
    return out["config"]


def check_org_against_workspaces(conn: Any, org_id: str, new_org: dict) -> None:
    """An org change must not leave a stored workspace override looser than the new floor (raises LadderError)."""
    rows = conn.execute("SELECT scope, config FROM cc_response_ladder WHERE org_id = %s AND scope <> %s",
                        (org_id, ORG_SCOPE)).fetchall()
    ws = {}
    for scope, cfg in rows:
        ws[scope] = json.loads(cfg) if isinstance(cfg, str) else cfg
    out = _call("check_org", {"org": new_org, "workspaces": ws})
    if not out.get("ok"):
        raise LadderError("workspace_override_looser", out.get("errors") or [], 409)


def save(conn: Any, org_id: str, scope: str, config: dict, expected_version: Any, actor: str) -> int:
    """Store `config` (already validated) when the row is still at `expected_version` (0 = no row). Returns the new
    version; raises LadderError 409 `version_conflict` otherwise. The caller commits."""
    if type(expected_version) is not int or expected_version < 0:
        raise LadderError("expected_version_required", [], 400)
    payload = json.dumps(config)
    if expected_version == 0:
        row = conn.execute("""INSERT INTO cc_response_ladder (org_id, scope, config, version, updated_by)
                              VALUES (%s, %s, %s::jsonb, 1, %s) ON CONFLICT (org_id, scope) DO NOTHING
                              RETURNING version""", (org_id, scope, payload, actor[:255])).fetchone()
    else:
        row = conn.execute("""UPDATE cc_response_ladder SET config = %s::jsonb, version = version + 1,
                                     updated_at = NOW(), updated_by = %s
                              WHERE org_id = %s AND scope = %s AND version = %s RETURNING version""",
                           (payload, actor[:255], org_id, scope, expected_version)).fetchone()
    if row is None:
        raise LadderError("version_conflict", [], 409)
    return int(row[0])


def audit_detail(level: str, scope: str, before: dict, after: dict, expected_version: int) -> str:
    """Audit text: who changed which level, from which version, and the digests; the cells that differ are named
    (tier.step), their values are the ladder itself (policy, no secret)."""
    changed = sorted({f"{t}.{s}" for t, ts in ((after.get("tiers") or {}).items()) for s in ts
                      if ((before.get("tiers") or {}).get(t) or {}).get(s) != ts[s]}
                     | {f"{t}.{s}" for t, ts in ((before.get("tiers") or {}).items()) for s in ts
                        if s not in ((after.get("tiers") or {}).get(t) or {})})
    return json.dumps({"level": level, "scope": scope, "from_version": expected_version, "before": digest(before),
                       "after": digest(after), "cells": changed}, sort_keys=True)
