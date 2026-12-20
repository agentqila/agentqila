"""C3 R2 slice 2 storage: the tool registry (R1 assets of kind `tool` and `mcp_server`), the org tool policy, tool
access decision records and per-minute counts (the `-- R2 slice 2` tables of catalog_store.CATALOG_SCHEMA_SQL).
Postgres I/O only; every decision about a tool is cc-catalog's (context_compiler.catalog).

Each function takes the caller's connection and runs inside the caller's transaction; the caller commits. Writes that
can take a tool away (registration, unregistration, policy set to `withhold`) withdraw access: `cc_auth_meta.epoch`
is bumped and `NOTIFY cc_auth` queued in the same transaction (slice 1 spec 6.4); every registry or policy write also
bumps `cc_catalog_meta.version` so policy snapshots rebuild. Refused writes raise ToolAccessWriteError with a fixed
message that never echoes input. Nothing here stores a tool's arguments or schema: decision rows hold ids, the tool
key and codes only."""
from __future__ import annotations

import json
import uuid
from typing import Any, Iterable, Optional

from context_compiler import catalog, catalog_store
from context_compiler.catalog_store import TOOL_KINDS, _bump

POLICIES = ("allow", "withhold")
#: `mcp_list` / `mcp_call`: the MCP gateway's records (C3 R3 M17); `a2a_card` (a withheld card) / `a2a_call` (a refused
#: message): the A2A gateway's (C3 R4 AG29, key `a2a__<agent>`);
#: `execute`: a tool decision taken when a framework runs the tool (C3 R5 FM31, the embedded runtime's `tool_execute`).
PHASES = ("request", "reply", "mcp_list", "mcp_call", "a2a_card", "a2a_call", "execute")
#: `would_deny`: capability governance in `observe` (G1); stored only once the G1 migration widened the CHECK.
DECISION_OUTCOMES = ("withheld", "refused", "would_deny")
MINUTE_OUTCOMES = ("allowed", "withheld", "unregistered", "refused")
#: The only columns a decision row has; insert_decisions reads exactly these keys of each row.
DECISION_COLUMNS = ("request_id", "run_id", "workspace_id", "principal_id", "chain", "phase", "tool", "asset_id",
                    "outcome", "reason", "chain_failed", "policy_version")


class ToolAccessWriteError(ValueError):
    """A tool registry or policy write the store refuses; the message is fixed and safe to show."""


def _days(days: Any) -> int:
    return max(1, min(int(days), 90))


def _iso(v: Any) -> Optional[str]:
    return v.isoformat() if v is not None else None


# --- registry and policy -------------------------------------------------------------------------------------------

def read_registry(conn: Any, org_id: str = catalog.ORG_DEFAULT) -> tuple[list, str, int]:
    """(registry `[{"asset_id", "kind", "name", "namespace"}]` in asset-id order, the org's `unregistered_tools`
    policy, `cc_catalog_meta.version`) in one round trip, for the policy snapshot. An asset a connector mirrors is
    never a registration (C3 R3: the mirror stores functions as `dataset` assets; this is the second guard)."""
    rows = conn.execute("""SELECT m.version, p.unregistered_tools, a.asset_id, a.kind, a.name, a.namespace_id
                           FROM cc_catalog_meta m
                           JOIN cc_tool_policy p ON p.org_id = %s
                           LEFT JOIN cc_assets a ON a.kind = ANY(%s) AND NOT EXISTS (
                               SELECT 1 FROM cc_connector_nodes cn WHERE cn.node_id = a.asset_id)
                           WHERE m.id = 1 ORDER BY a.asset_id""", (org_id, list(TOOL_KINDS))).fetchall()
    if not rows:
        raise ToolAccessWriteError("the tool tables are not ready")
    registry = [{"asset_id": a, "kind": k, "name": n, "namespace": ns} for _, _, a, k, n, ns in rows if a is not None]
    return registry, rows[0][1], int(rows[0][0])


def register_tool(conn: Any, namespace_id: str, kind: str, name: str, description: str, actor: str) -> str:
    """Register a governed tool (`kind` tool: exact name; `mcp_server`: every `mcp__<name>__*`) in a schema.
    Validates the name (slice 2 spec 4.1), bumps the version and withdraws access. Returns the asset id."""
    if kind not in TOOL_KINDS:
        raise ToolAccessWriteError("kind must be tool or mcp_server")
    if description is not None and (not isinstance(description, str) or len(description) > 500):
        raise ToolAccessWriteError("description must be at most 500 characters")
    try:
        return catalog_store.add_asset(conn, namespace_id, kind, name, description or "", actor)
    except catalog_store.ConnectorOwned:  # a connector's schema: answered 409 by the caller
        raise
    except catalog_store.CatalogWriteError as e:  # fixed messages, never the input
        raise ToolAccessWriteError(str(e)) from None


def unregister_tool(conn: Any, asset_id: str, actor: str) -> bool:
    """Delete a `tool` or `mcp_server` asset; when one was deleted, bump the version and withdraw access. False when
    there is no such registration (an asset of another kind is not touched). Raises catalog_store.ConnectorOwned for
    an asset of a connector's catalog."""
    del actor  # recorded by the caller's audit row
    if not isinstance(asset_id, str):
        return False
    catalog_store.refuse_connector_owned(conn, asset_id)  # a mirrored function is the connector's (ConnectorOwned)
    from context_compiler import mcp_store
    mcp_store.delete_for_asset(conn, asset_id)  # its MCP gateway row, snapshots and sessions (withdrawn below)
    row = conn.execute("DELETE FROM cc_assets WHERE asset_id = %s AND kind = ANY(%s) RETURNING asset_id",
                       (asset_id, list(TOOL_KINDS))).fetchone()
    if row is None:
        return False
    # contract 5: grants on the asset go with it (no orphan row a revoke could no longer reach)
    conn.execute("DELETE FROM cc_catalog_grants WHERE scope_id = %s", (asset_id,))
    from context_compiler import workspace_store
    _bump(conn)
    workspace_store.withdraw(conn)
    return True


def get_policy(conn: Any, org_id: str = catalog.ORG_DEFAULT) -> dict:
    """`{"unregistered_tools", "updated_at", "updated_by"}`."""
    row = conn.execute("SELECT unregistered_tools, updated_at, updated_by FROM cc_tool_policy WHERE org_id = %s",
                       (org_id,)).fetchone()
    if row is None:
        raise ToolAccessWriteError("the tool tables are not ready")
    return {"unregistered_tools": row[0], "updated_at": row[1].isoformat(), "updated_by": row[2]}


def put_policy(conn: Any, unregistered_tools: str, actor: str, org_id: str = catalog.ORG_DEFAULT) -> bool:
    """Set the org's `unregistered_tools` policy. A change bumps the version; a change to `withhold` also withdraws
    access. True when something changed."""
    if unregistered_tools not in POLICIES:
        raise ToolAccessWriteError("unregistered_tools must be allow or withhold")
    row = conn.execute("SELECT unregistered_tools FROM cc_tool_policy WHERE org_id = %s FOR UPDATE",
                       (org_id,)).fetchone()
    if row is None:
        raise ToolAccessWriteError("the tool tables are not ready")
    if row[0] == unregistered_tools:
        return False
    conn.execute("""UPDATE cc_tool_policy SET unregistered_tools = %s, updated_at = NOW(), updated_by = %s
                    WHERE org_id = %s""", (unregistered_tools, actor, org_id))
    _bump(conn)
    if unregistered_tools == "withhold":
        from context_compiler import workspace_store
        workspace_store.withdraw(conn)
    return True


# --- records -------------------------------------------------------------------------------------------------------

def _uuid(v: Any) -> Optional[str]:
    try:
        return str(uuid.UUID(str(v))) if v is not None else None
    except ValueError:
        return None


def _decision_row(r: dict) -> Optional[tuple]:
    """One row's content-free values in DECISION_COLUMNS order, or None when it cannot be stored."""
    if not isinstance(r, dict):
        return None
    request_id = _uuid(r.get("request_id"))
    tool, ws, reason = r.get("tool"), r.get("workspace_id"), r.get("reason")
    if (request_id is None or r.get("phase") not in PHASES or r.get("outcome") not in DECISION_OUTCOMES
            or not isinstance(tool, str) or not tool or not isinstance(ws, str) or not ws
            or not isinstance(reason, str) or not reason):
        return None
    chain = [str(x) for x in (r.get("chain") or ()) if isinstance(x, str)]
    principal, asset = r.get("principal_id"), r.get("asset_id")
    failed = r.get("chain_failed")
    return (request_id, _uuid(r.get("run_id")), ws[:48], principal[:255] if isinstance(principal, str) else None,
            json.dumps(chain), r["phase"], tool[:128], asset[:48] if isinstance(asset, str) else None, r["outcome"],
            reason[:32], int(failed) if isinstance(failed, int) and not isinstance(failed, bool) else None,
            int(r.get("policy_version") or 0))


def insert_decisions(conn: Any, rows: Iterable[dict]) -> int:
    """Insert tool access decision rows (one per withheld or refused tool per request). Only DECISION_COLUMNS are
    read from each row; a row that cannot be stored (no request id, unknown phase or outcome) is skipped. Returns the
    rows inserted. The caller commits (one transaction)."""
    from context_compiler import privacy_stage
    values = []
    for v in (_decision_row(r) for r in rows or ()):
        if v is None:
            continue
        # principal and chain as the workspace's works-council mode stores them (privacy_stage: Standard unchanged)
        ws, principal = v[2], v[3]
        if principal is not None:
            principal = privacy_stage.person(conn, ws, principal)
        chain = json.dumps(privacy_stage.people(conn, ws, json.loads(v[4])))
        values.append(v[:3] + (principal, chain) + v[5:])
    if values:
        with conn.cursor() as cur:
            cur.executemany(f"""INSERT INTO cc_tool_access_decisions ({', '.join(DECISION_COLUMNS)})
                                VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s)""", values)
    return len(values)


def upsert_minutes(conn: Any, counts: dict) -> int:
    """Add `{(minute_epoch_s, workspace_id, tool, outcome): n}` to `cc_tool_access_minutes` (the minute in Unix
    seconds, truncated to the minute here). Unknown outcomes and non-positive counts are skipped. Returns rows
    written."""
    values = []
    for key, n in (counts or {}).items():
        try:
            minute, ws, tool, outcome = key
        except (TypeError, ValueError):
            continue
        if (outcome not in MINUTE_OUTCOMES or not isinstance(ws, str) or not isinstance(tool, str) or not tool
                or not isinstance(n, int) or isinstance(n, bool) or n <= 0):
            continue
        values.append((int(minute) // 60 * 60, ws[:48], tool[:128], outcome, n))
    if values:
        with conn.cursor() as cur:
            cur.executemany("""INSERT INTO cc_tool_access_minutes (minute, workspace_id, tool, outcome, count)
                               VALUES (to_timestamp(%s), %s, %s, %s, %s)
                               ON CONFLICT (minute, workspace_id, tool, outcome)
                               DO UPDATE SET count = cc_tool_access_minutes.count + EXCLUDED.count""", values)
    return len(values)


# --- reads ---------------------------------------------------------------------------------------------------------

def _stored_principal(conn: Any, workspace_id: str, principal_id: Optional[str]) -> Optional[str]:
    from context_compiler import privacy_stage
    return privacy_stage.person(conn, workspace_id, principal_id) if principal_id else principal_id


def workspace_access(conn: Any, workspace_id: str, principal_id: Optional[str] = None, days: int = 7,
                     limit: int = 500) -> dict:
    """A workspace's last `days` days: `{"counts": [{"tool", "outcome", "count", "last_seen"}], "rows": [decision
    rows, newest first, at most `limit`]}`. With `principal_id` the rows are only that principal's (a member sees
    their own); counts are for everyone."""
    days, limit = _days(days), max(1, min(int(limit), 500))
    counts = [{"tool": t, "outcome": o, "count": int(n), "last_seen": _iso(last)} for t, o, n, last in conn.execute(
        """SELECT tool, outcome, SUM(count), MAX(minute) FROM cc_tool_access_minutes
           WHERE workspace_id = %s AND minute >= NOW() - make_interval(days => %s)
           GROUP BY 1, 2 ORDER BY 3 DESC, 1, 2""", (workspace_id, days)).fetchall()]
    # stored principals are pseudonyms in the pseudonymous modes: filter by this epoch's pseudonym. A principal asked
    # for whose pseudonym cannot be made ("") matches nothing (never the rows stored with "": fail closed).
    wanted = _stored_principal(conn, workspace_id, principal_id)
    rows = [] if principal_id and not wanted else conn.execute(
        """SELECT id, created_at, request_id::text, run_id::text, principal_id, chain, phase, tool, asset_id, outcome,
                  reason, chain_failed, policy_version
           FROM cc_tool_access_decisions
           WHERE workspace_id = %(w)s AND created_at >= NOW() - make_interval(days => %(d)s)
             AND (%(p)s::text IS NULL OR principal_id = %(p)s::text)
           ORDER BY created_at DESC, id DESC LIMIT %(n)s""",
        {"w": workspace_id, "d": days, "n": limit, "p": wanted}).fetchall()
    keys = ("id", "created_at", "request_id", "run_id", "principal_id", "chain", "phase", "tool", "asset_id",
            "outcome", "reason", "chain_failed", "policy_version")
    out = []
    for r in rows:
        d = dict(zip(keys, r))
        d["created_at"] = _iso(d["created_at"])
        out.append(d)
    return {"counts": counts, "rows": out}


def account_access(conn: Any, days: int = 7) -> list:
    """Counts over the last `days` days by workspace, tool and outcome: `[{"workspace", "tool", "outcome", "count",
    "last_seen"}]`."""
    return [{"workspace": w, "tool": t, "outcome": o, "count": int(n), "last_seen": _iso(last)}
            for w, t, o, n, last in conn.execute(
                """SELECT workspace_id, tool, outcome, SUM(count), MAX(minute) FROM cc_tool_access_minutes
                   WHERE minute >= NOW() - make_interval(days => %s)
                   GROUP BY 1, 2, 3 ORDER BY 1, 2, 3""", (_days(days),)).fetchall()]


def top_unregistered(conn: Any, days: int = 7, limit: int = 200) -> list:
    """The most-seen unregistered tools over the last `days` days: `[{"tool", "count", "workspaces", "last_seen"}]`,
    most seen first."""
    return [{"tool": t, "count": int(n), "workspaces": int(w), "last_seen": _iso(last)}
            for t, n, w, last in conn.execute(
                """SELECT tool, SUM(count), COUNT(DISTINCT workspace_id), MAX(minute) FROM cc_tool_access_minutes
                   WHERE outcome = 'unregistered' AND minute >= NOW() - make_interval(days => %s)
                   GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT %s""",
                (_days(days), max(1, min(int(limit), 200)))).fetchall()]


def registrations(conn: Any) -> list:
    """Every registration: `[{"asset_id", "kind", "name", "description", "namespace_id", "namespace", "catalog_id",
    "catalog", "created_at", "created_by", "workspaces": [{"id", "name"}]}]` where `workspaces` are those bound to the
    registration's catalog (where it is reachable)."""
    rows = conn.execute(
        """SELECT a.asset_id, a.kind, a.name, a.description, a.namespace_id, n.name, c.catalog_id, c.name,
                  a.created_at, a.created_by,
                  COALESCE((SELECT json_agg(json_build_object('id', w.workspace_id, 'name', w.name)
                                            ORDER BY w.name, w.workspace_id)
                            FROM cc_workspace_bindings b JOIN cc_workspaces w ON w.workspace_id = b.workspace_id
                            WHERE b.catalog_id = c.catalog_id), '[]'::json)
           FROM cc_assets a JOIN cc_namespaces n ON n.namespace_id = a.namespace_id
           JOIN cc_catalogs c ON c.catalog_id = n.catalog_id
           WHERE a.kind = ANY(%s)
             AND NOT EXISTS (SELECT 1 FROM cc_connector_nodes cn WHERE cn.node_id = a.asset_id)
           ORDER BY a.name, a.asset_id""", (list(TOOL_KINDS),)).fetchall()
    keys = ("asset_id", "kind", "name", "description", "namespace_id", "namespace", "catalog_id", "catalog",
            "created_at", "created_by", "workspaces")
    out = []
    for r in rows:
        d = dict(zip(keys, r))
        d["created_at"] = _iso(d["created_at"])
        out.append(d)
    return out
