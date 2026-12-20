"""What my agents use: gather the facts, call Rust, return the answer (catalog re-plan, phase 1).

The rules (shadow, unused 30 days, new this week, MCP folding, health, findings, the effective-policy list) are Rust
(`cc-catalog` `usage_registry`, through `_core.catalog_usage_registry`). This module only reads facts with grouped SQL:

- observed tools: `cc_tool_decisions` (one row per tool call the client sent a result for), grouped by tool name;
- observed agents: `cc_run_agents` joined to `cc_runs` (requests and cost per run and agent), grouped by agent name;
- registrations: `cc_assets` of kind tool / mcp_server / agent in the namespaces the caller may read, plus the workspace
  agent identities (`cc_agents`) that someone set up (an identity the proxy created on sight, `proxy-observed`, is still shadow).

Tool cost is not recorded per call. It is the share of the model turn that proposed the call (that turn's usage row,
priced as the run pages price it, split equally among the calls proposed in the same turn); a call whose proposing turn is
unknown adds calls and no cost. Agent cost is `cc_run_agents.cost_usd`. A name with no priced part has cost `None`.
"""
from __future__ import annotations

import json
import time
from typing import Any, Optional

from context_compiler import _core

WINDOW_DAYS = 30
MAX_REGISTERED = 5000
KINDS = ("tool", "mcp_server", "agent")
#: The list filters of the page (fixed set; the first is "All").
FILTERS = ("all", "shadow", "unused", "new", "no_owner", "unclassified", "no_policy")

_TOOLS_SQL = """SELECT tool, EXTRACT(EPOCH FROM MIN(created_at))::bigint, EXTRACT(EPOCH FROM MAX(created_at))::bigint, COUNT(*)
FROM cc_tool_decisions WHERE created_at >= to_timestamp(%(since)s) AND tool <> ''{SET} GROUP BY tool"""
# First seen ever, for the names that appeared in the last week only (a name first seen inside the window may be older).
_TOOLS_FIRST_SQL = """SELECT tool, EXTRACT(EPOCH FROM MIN(created_at))::bigint FROM cc_tool_decisions
WHERE tool = ANY(%(names)s){SET} GROUP BY tool"""
# Cost: the proposing turn's usage, split equally over the calls proposed in that turn (n), grouped by tool and model.
_TOOL_COST_SQL = """SELECT d.tool, u.model, SUM(u.input_tokens::float8 / n.c), SUM(u.output_tokens::float8 / n.c),
       SUM(u.cache_read_tokens::float8 / n.c), SUM(u.cache_write_tokens::float8 / n.c),
       SUM(u.cache_write_1h_tokens::float8 / n.c)
FROM cc_tool_decisions d
JOIN (SELECT prev_request_id, COUNT(*) AS c FROM cc_tool_decisions
      WHERE created_at >= to_timestamp(%(since)s) AND prev_request_id IS NOT NULL GROUP BY prev_request_id) n
  ON n.prev_request_id = d.prev_request_id
JOIN LATERAL (SELECT model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cache_write_1h_tokens
              FROM cc_llm_usage WHERE request_id = d.prev_request_id LIMIT 1) u ON TRUE
WHERE d.created_at >= to_timestamp(%(since)s) AND d.tool <> ''{SET}
GROUP BY d.tool, u.model"""
_AGENTS_SQL = """SELECT g.agent_name, EXTRACT(EPOCH FROM MIN(r.started_at))::bigint, EXTRACT(EPOCH FROM MAX(r.started_at))::bigint,
       COALESCE(SUM(g.requests), 0), COALESCE(SUM(g.cost_usd), 0)
FROM cc_run_agents g JOIN cc_runs r ON r.run_id = g.run_id
WHERE r.started_at >= to_timestamp(%(since)s){SET} GROUP BY g.agent_name"""


def _soft(conn: Any, sql: str, params: dict) -> list:
    """Rows, or [] when a table does not exist yet (a read-only dashboard on an unmigrated database)."""
    try:
        import psycopg
        undefined: Any = (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn)
    except ImportError:
        undefined = ()
    try:
        return conn.execute(sql, params).fetchall()
    except undefined:
        conn.rollback()
        return []


def observed_facts(conn: Any, now_s: int, run_set: Optional[dict] = None) -> list:
    """The names seen in traffic over the window, as Rust's `Observed` rows."""
    from context_compiler.catalog_store import run_set_clause
    since = now_s - WINDOW_DAYS * 86400
    clause, set_params = run_set_clause(run_set)
    p = {"since": since, **set_params}
    tools = {t: {"kind": "tool", "name": t, "first_seen_s": f, "last_seen_s": l, "calls": int(n), "cost_usd": None}
             for t, f, l, n in _soft(conn, _TOOLS_SQL.replace("{SET}", clause), p)}
    recent = [t for t, v in tools.items() if v["first_seen_s"] is not None and v["first_seen_s"] >= now_s - 7 * 86400]
    if recent:  # the all-time first call of the names that look new
        for t, f in _soft(conn, _TOOLS_FIRST_SQL.replace("{SET}", clause), {"names": recent, **set_params}):
            tools[t]["first_seen_s"] = f
    from context_compiler.llm_usage import priced_cost
    costs: dict = {}
    for t, model, i, o, cr, cw, cw1 in _soft(conn, _TOOL_COST_SQL.replace("{SET}", run_set_clause(run_set, "d.run_id")[0]), p):
        c = priced_cost(model, round(i), round(o), round(cr), round(cw), round(cw1))
        if c is not None and t in tools:
            costs[t] = costs.get(t, 0.0) + float(c["cost"])
    for t, usd in costs.items():
        tools[t]["cost_usd"] = round(usd, 6)
    agents = [{"kind": "agent", "name": n, "first_seen_s": f, "last_seen_s": l, "calls": int(req or 0),
               "cost_usd": round(float(c or 0), 6)}
              for n, f, l, req, c in _soft(conn, _AGENTS_SQL.replace("{SET}", run_set_clause(run_set, "g.run_id")[0]), p)]
    return list(tools.values()) + agents


def registered_facts(conn: Any, namespaces: list, with_identities: bool, with_namespace: bool = False) -> list:
    """The registrations Rust joins to the traffic: assets in `namespaces` (tool, mcp_server, agent) and, when the
    caller sees the whole organization, the workspace agent identities somebody set up."""
    from context_compiler import catalog_store as store
    out: list = []
    migrated = store.governance_e1_ready(conn)
    if namespaces:
        cols = ", governance_status, risk_class, owner" if migrated else ""
        ns_col = ", namespace_id" if with_namespace else ""  # last column: the roll-up groups registrations by schema
        for row in conn.execute(f"SELECT asset_id, kind, name{cols}{ns_col} FROM cc_assets WHERE kind = ANY(%s) "
                                f"AND namespace_id = ANY(%s) ORDER BY asset_id LIMIT %s",
                                (list(KINDS), list(namespaces), MAX_REGISTERED)).fetchall():
            r = {"kind": row[1], "name": row[2], "asset_id": row[0], "governance_known": migrated,
                 "owner_known": migrated}
            if migrated:
                r.update({"approval": row[3], "risk_class": row[4], "owner": row[5]})
            if with_namespace:
                r["namespace_id"] = row[-1]
            out.append(r)
    if with_identities:
        # an identity the proxy made on sight is not a registration; one linked to an application or made by a person is
        sql = ("SELECT a.name, COALESCE(NULLIF(a.owner_principal_id, ''), NULLIF(a.owner, '')) FROM cc_agents a WHERE "
               "a.created_by <> 'proxy-observed' OR EXISTS (SELECT 1 FROM cc_agent_applications l WHERE "
               "l.workspace_id = a.workspace_id AND l.agent_name = a.name) ORDER BY a.name LIMIT %(n)s")
        for name, owner in _soft(conn, sql, {"n": MAX_REGISTERED}):
            out.append({"kind": "agent", "name": name, "owner": owner, "governance_known": False})
    return out


def assess(observed: list, registered: list, now_s: Optional[int] = None, attributed_only: bool = False) -> dict:
    """Rust's rows, health and findings for the two fact lists. With `attributed_only` (a level below the organization) the
    names seen in traffic that nobody registered are left out. Raises RuntimeError when the core is too old or refuses."""
    fn = getattr(_core, "catalog_usage_registry", None)
    if fn is None:
        raise RuntimeError("core_too_old")
    req = {"now_s": int(now_s if now_s is not None else time.time()), "observed": observed, "registered": registered}
    if attributed_only:
        req["attributed_only"] = True
    out = json.loads(fn(json.dumps(req)))
    if not out.get("ok"):
        raise RuntimeError(str(out.get("error") or "engine_error"))
    return out


def registry_actions(conn: Any, now_s: Optional[int] = None) -> list:
    """The Action Center records of the registry findings (shadow tools / MCP servers / agents, unowned assets, unused 30
    days) for an organization-wide reader: Rust builds them (`finding_actions`), this only reads the facts. Raises
    RuntimeError when the core is too old to return them."""
    now = int(now_s if now_s is not None else time.time())
    ns = [r[0] for r in _soft(conn, "SELECT DISTINCT namespace_id FROM cc_assets", {})]
    out = assess(observed_facts(conn, now), registered_facts(conn, ns, True), now)
    if "actions" not in out:
        raise RuntimeError("core_too_old")
    return out["actions"]


def effective_policy(facts: dict) -> dict:
    """Rust's read-only effective-policy list for one asset's facts (`governance`, `edits`, `access`)."""
    fn = getattr(_core, "catalog_usage_registry", None)
    if fn is None:
        raise RuntimeError("core_too_old")
    out = json.loads(fn(json.dumps({"op": "effective_policy", "policy": facts})))
    if not out.get("ok"):
        raise RuntimeError(str(out.get("error") or "engine_error"))
    return out


def policy_facts(conn: Any, asset_id: str, access: Optional[dict]) -> dict:
    """The facts of `effective_policy`: the governance row, the last audited edit of each field, the viewer's access."""
    from context_compiler import catalog_store as store
    facts: dict = {"access": access}
    _policy_rows(conn, asset_id, facts)
    if not store.governance_e1_ready(conn):
        return facts
    g = store.asset_governance(conn, asset_id)
    if g is None:
        return facts
    facts["governance"] = {"status": g["status"], "environment": g["environment"], "risk_class": g["risk_class"],
                           "visibility": g["visibility"], "owner": g["owner"]}
    edits: dict = {}
    for field, actor, at in conn.execute(
            "SELECT DISTINCT ON (field) field, actor, EXTRACT(EPOCH FROM created_at)::bigint FROM cc_asset_governance_events "
            "WHERE asset_id = %s AND field <> 'binding' ORDER BY field, created_at DESC", (asset_id,)).fetchall():
        edits[field] = {"actor": actor, "at_s": at}
    facts["edits"] = edits
    return facts


def _policy_rows(conn: Any, asset_id: str, facts: dict) -> None:
    """The locks on the asset's path and its open exceptions (empty before the policy tables exist)."""
    from context_compiler import policy_store
    try:
        with conn.transaction():
            facts["locks"] = policy_store.asset_locks(conn, asset_id)
            facts["exceptions"] = [e for e in policy_store.exceptions_list(conn, asset_id) if e["state"] in ("pending", "approved")]
    except Exception:  # noqa: BLE001 - tables not there yet (a read-only dashboard on an older database): no locks
        facts.setdefault("locks", [])
        facts.setdefault("exceptions", [])


def catalog_health(observed: list, registered: list, now_s: Optional[int] = None, traffic_shown: bool = True,
                   attributed_only: bool = False) -> dict:
    """Rust's catalog-health strip (`op: catalog_health`): five tiles (owned, classified, under a policy, used in 30 days,
    shadow tools) from the same rows as the registry list, so each count equals its Browse filter. A tile with no data has
    `recorded: false`. `traffic_shown` is False when the caller may not see traffic (those two tiles are then not recorded)."""
    fn = getattr(_core, "catalog_usage_registry", None)
    if fn is None:
        raise RuntimeError("core_too_old")
    out = json.loads(fn(json.dumps({"op": "catalog_health", "now_s": int(now_s if now_s is not None else time.time()),
                                    "observed": observed, "registered": registered, "traffic_shown": bool(traffic_shown),
                                    **({"attributed_only": True} if attributed_only else {})})))
    if not out.get("ok") or "tiles" not in out:
        raise RuntimeError(str(out.get("error") or "core_too_old"))
    return out
