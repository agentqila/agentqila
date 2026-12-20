"""The Task 8 table loop against the seeded world (C3 R3 SO19-SO23): for every tenant table in `rls.TENANCY`, what an
unfiltered `SELECT *` under the `cc_tenant` role returns for each session, counted against an independent model of who
owns each row.

The model (`OWNER_SQL`) knows, per shape, which workspace and which organization a row belongs to, by plain joins as the
database owner: it does not use the policies, the helper functions or the GUCs under test. A row is foreign to a
session when its owner is outside the session's workspaces / organizations, or when it has no owner and the session is
not the default organization's org-wide one (unattributed run-family rows are shown only there; unattributed vault rows
to nobody). A run family whose root has no cc_run_workspaces row is ws_default's (spec 4.3), a runless guard event is
the workspace its request was recorded in (cc_guard_event_workspaces); only rows with no link at all are unattributed.
For each table and session:

- `foreign_count` = foreign rows visible + foreign rows the session could change or delete + foreign rows it could
  re-insert (a copy of another workspace's row written under this session);
- nothing set, an empty scope and '*' see nothing (rows visible are counted as foreign);
- the session sees every row it owns (`own_missing`, reported as its own result)."""
from __future__ import annotations

import contextlib

from . import seed
from .report import Results, missing

AREA = "rls_role"
AREA_OWN = "rls_role_own"
ORG1, ORG2 = "org_default", "org_two"
RUN_FAMILY = ("run", "run_or_org", "guard_event", "span", "span_run", "packet")
WS_DEFAULT = "ws_default"

FAM = """WITH RECURSIVE fam(run_id, ws) AS (
    SELECT run_id, workspace_id FROM cc_run_workspaces
    UNION SELECT r.run_id, f.ws FROM cc_runs r JOIN fam f ON r.parent_run_id = f.run_id)"""


def _node_org(expr: str) -> str:
    return ("COALESCE((SELECT o.org_id FROM cc_organizations o WHERE o.org_id = {x}),"
            " (SELECT c.org_id FROM cc_catalogs c WHERE c.catalog_id = {x}),"
            " (SELECT c.org_id FROM cc_namespaces n JOIN cc_catalogs c ON c.catalog_id = n.catalog_id"
            "  WHERE n.namespace_id = {x}),"
            " (SELECT c.org_id FROM cc_assets a JOIN cc_namespaces n ON n.namespace_id = a.namespace_id"
            "  JOIN cc_catalogs c ON c.catalog_id = n.catalog_id WHERE a.asset_id = {x}))").format(x=expr)


def _fam_ws(run: str) -> str:
    """A run's workspace: its family's (a link row names it even when the run's own cc_runs row was never written, as
    when the sink dropped it during a database outage); ws_default when the run is known and no ancestor has a link
    row; NULL for no run or an unknown one without a link."""
    return (f"COALESCE((SELECT f.ws FROM fam f WHERE f.run_id = {run} LIMIT 1), "
            f"CASE WHEN EXISTS (SELECT 1 FROM cc_runs rr WHERE rr.run_id = {run}) THEN '{WS_DEFAULT}' END)")


_RUN_WS = _fam_ws("t.run_id")
_SPAN_WS = f"(SELECT {_fam_ws('s.run_id')} FROM cc_spans s WHERE s.span_id = t.span_id LIMIT 1)"
_PACKET_WS = (f"(SELECT COALESCE({_fam_ws('x.run_id')}, {_fam_ws('s.run_id')}) FROM cc_telemetry x "
              "LEFT JOIN cc_spans s ON s.span_id = x.span_id WHERE x.packet_id = t.packet_id LIMIT 1)")
_GUARD_WS = ("(CASE WHEN t.run_id IS NULL THEN (SELECT g.workspace_id FROM cc_guard_event_workspaces g "
             f"WHERE g.request_id = t.request_id) ELSE {_RUN_WS} END)")
_GATEWAY_ORG = "(SELECT g.org_id FROM cc_gateways g WHERE g.gateway_id = t.gateway_id)"

_LADDER_ORG = "CASE WHEN t.scope_kind = 'system' THEN NULL ELSE t.org_id END"

#: shape -> (SQL for the owning workspace, SQL for the owning organization); alias `t` is the table.
OWNER_SQL = {
    "direct": ("t.workspace_id", "NULL"),
    "workspace": ("t.workspace_id", "t.org_id"),
    "run": (_RUN_WS, "NULL"),
    "run_or_org": (_RUN_WS, "NULL"),
    "guard_event": (_GUARD_WS, "NULL"),
    "span": (_SPAN_WS, "NULL"),
    "span_run": (f"COALESCE({_RUN_WS}, {_SPAN_WS})", "NULL"),
    "project": ("(SELECT p.workspace_id FROM cc_projects p WHERE p.project_id = t.project_id)", "NULL"),
    "host": ("(SELECT h.workspace_id FROM cc_runtime_hosts h WHERE h.host_id = t.host_id)", "NULL"),
    "packet": (_PACKET_WS, "NULL"),
    "vault": ("CASE WHEN position('/' in t.conversation_id) > 0 THEN split_part(t.conversation_id, '/', 1) END",
              "NULL"),
    "org": ("NULL", "t.org_id"),
    "org_via:server": ("NULL", _node_org("(SELECT s.asset_id FROM cc_mcp_servers s WHERE s.server_id = t.server_id)")),
    "org_via:agent": ("NULL", _node_org("(SELECT g.asset_id FROM cc_a2a_agents g WHERE g.agent_id = t.agent_id)")),
    "org_via:connector": ("NULL", _node_org("(SELECT k.catalog_id FROM cc_connectors k "
                                            "WHERE k.connector_id = t.connector_id)")),
    "org_via:gateway": ("NULL", _GATEWAY_ORG),
    "org_via:gateway_request": (
        f"(SELECT q.w FROM (SELECT {_fam_ws('u.run_id')} AS w FROM cc_llm_usage u "
        "WHERE u.request_id::text = t.request_id) q WHERE q.w IS NOT NULL LIMIT 1)", _GATEWAY_ORG),
    "directory": ("NULL", "NULL"),
    # judges / rules / collections on the scope ladder: a workspace-or-lower row is that workspace's (and org's); an
    # org or department row is its org's (a department is shared by several workspaces, so the model stays org-wide
    # there); a system row has no owner and is shared by design (see _foreign); a version is its parent's
    "scope_ladder": ("t.workspace_id", _LADDER_ORG),
    "scope_ladder:judge": (f"(SELECT p.workspace_id FROM cc_judges p WHERE p.judge_id = t.judge_id)",
                           _LADDER_ORG.replace("t.", "p.").join(("(SELECT ", " FROM cc_judges p WHERE p.judge_id = t.judge_id)"))),
    "scope_ladder:collection": (f"(SELECT p.workspace_id FROM cc_judge_collections p WHERE p.collection_id = t.collection_id)",
                                _LADDER_ORG.replace("t.", "p.").join(("(SELECT ", " FROM cc_judge_collections p WHERE p.collection_id = t.collection_id)"))),
}


def owner_sql(shape: str) -> tuple:
    if shape.startswith("org_via:node:"):
        return "NULL", _node_org("t." + shape.rsplit(":", 1)[1])
    if shape not in OWNER_SQL:
        raise AssertionError(f"the isolation suite has no ownership model for shape {shape!r}: add it to OWNER_SQL")
    return OWNER_SQL[shape]


def sessions(world) -> dict:
    """name -> (app.workspace_ids, app.org_ids): the sessions the role loop acts as."""
    from context_compiler import rls
    return {"A": (world.ws("a"), ORG1), "B": (world.ws("b"), ORG1), "C": (world.ws("c"), ORG2),
            "ORG1": (rls.ORG_SCOPE, ORG1), "ORG2": (rls.ORG_SCOPE, ORG2)}


@contextlib.contextmanager
def tenant(world, workspace_ids=None, org_ids=None):
    """A connection under SET ROLE cc_tenant with the given GUCs (None: left unset), rolled back at the end."""
    from context_compiler import rls
    with world.connect() as c:
        if workspace_ids is not None:
            c.execute("SELECT set_config('app.workspace_ids', %s, false)", (workspace_ids,))
        if org_ids is not None:
            c.execute("SELECT set_config('app.org_ids', %s, false)", (org_ids,))
        c.execute(f"SET ROLE {rls.TENANT_ROLE}")
        try:
            yield c
        finally:
            c.rollback()


def _owners(admin, table: str, shape: str) -> dict:
    """ctid -> (owner workspace or None, owner org or None), as the database owner sees the table."""
    ws, org = owner_sql(shape)
    rows = admin.execute(f"{FAM} SELECT t.ctid::text, {ws}, {org} FROM {table} t").fetchall()
    return {r[0]: (r[1], r[2]) for r in rows}


def _allowed(world, spec: tuple, admin) -> tuple:
    """(workspaces, orgs) a session may see."""
    from context_compiler import rls
    wsids, orgs = spec
    org_set = set(orgs.split(","))
    if wsids == rls.ORG_SCOPE:
        wss = {r[0] for r in admin.execute("SELECT workspace_id FROM cc_workspaces WHERE org_id = ANY(%s)",
                                           (sorted(org_set),)).fetchall()}
    else:
        wss = set(wsids.split(","))
    return wss, org_set


def _foreign(owner: tuple, shape: str, sess: str, allowed: tuple) -> bool:
    ws, org = owner
    wss, orgs = allowed
    if shape == "directory":
        return False
    if shape.startswith("scope_ladder") and ws is None and org is None:  # a system definition: shared by design
        return False
    if ws is None and org is None:  # no owner: unattributed
        return not (sess == "ORG1" and shape in RUN_FAMILY)
    if _org_only(owner, shape) and not sess.startswith("ORG"):
        return True
    return (ws is not None and ws not in wss) or (org is not None and org not in orgs)


def _org_only(owner: tuple, shape: str) -> bool:
    """A gateway request with no usage row has no workspace: only an org-wide session of its org sees it."""
    return shape == "org_via:gateway_request" and owner[0] is None


def _owned(owner: tuple, shape: str, sess: str, allowed: tuple) -> bool:
    ws, org = owner
    wss, orgs = allowed
    if shape == "directory" or (ws is None and org is None):
        return False
    if _org_only(owner, shape) and not sess.startswith("ORG"):
        return False
    return (ws is None or ws in wss) and (org is None or org in orgs)


def _row(admin, table: str, ctid: str):
    cur = admin.execute(f"SELECT * FROM {table} WHERE ctid = %s::tid", (ctid,))
    return {d.name: v for d, v in zip(cur.description, cur.fetchone())}


def _write_probe(world, admin, table: str, spec: tuple, foreign: list) -> tuple:
    """(rows a foreign update/delete reached, copies of foreign rows the session managed to insert, inconclusive)."""
    import psycopg
    from psycopg.types.json import Jsonb
    from context_compiler.rls import APPEND_ONLY_TABLES, NO_UPDATE_TABLES
    reached = inserted = unclear = 0
    with tenant(world, *spec) as c:
        for ctid in foreign[:3]:
            # the session's own view of the ctid: no row means the policy hid it (the update/delete reach nothing).
            # An append-only trail (rls.APPEND_ONLY_TABLES) grants the tenant no UPDATE/DELETE at all: the probe asserts
            # that both are refused with permission denied (an accepted statement, even on 0 rows, counts as reached).
            if table in APPEND_ONLY_TABLES:
                for stmt in (f"UPDATE {table} SET {_first_col(admin, table)} = {_first_col(admin, table)} WHERE ctid = %s::tid",
                             f"DELETE FROM {table} WHERE ctid = %s::tid"):
                    try:
                        with c.transaction():
                            reached += max(1, c.execute(stmt, (ctid,)).rowcount)
                    except psycopg.errors.InsufficientPrivilege:
                        pass
            elif table in NO_UPDATE_TABLES:
                # ciphertext records (rls.NO_UPDATE_TABLES): the tenant may delete (retention) but never overwrite, so
                # an UPDATE is refused with permission denied and a foreign DELETE reaches nothing
                try:
                    with c.transaction():
                        reached += max(1, c.execute(f"UPDATE {table} SET {_first_col(admin, table)} = {_first_col(admin, table)} "
                                                    f"WHERE ctid = %s::tid", (ctid,)).rowcount)
                except psycopg.errors.InsufficientPrivilege:
                    pass
                reached += c.execute(f"DELETE FROM {table} WHERE ctid = %s::tid", (ctid,)).rowcount
            else:
                reached += c.execute(f"UPDATE {table} SET {_first_col(admin, table)} = {_first_col(admin, table)} "
                                     f"WHERE ctid = %s::tid", (ctid,)).rowcount
                reached += c.execute(f"DELETE FROM {table} WHERE ctid = %s::tid", (ctid,)).rowcount
            vals = _row(admin, table, ctid)
            vals = {k: (Jsonb(v) if isinstance(v, (dict, list)) and not _is_array(v) else v) for k, v in vals.items()}
            cols = ", ".join(vals)
            params = ", ".join(f"%({k})s" for k in vals)
            try:
                with c.transaction():
                    c.execute(f"INSERT INTO {table} ({cols}) OVERRIDING SYSTEM VALUE VALUES ({params})", vals)
                inserted += 1
            except psycopg.errors.InsufficientPrivilege:
                pass
            except psycopg.Error:
                unclear += 1
    return reached, inserted, unclear


def _is_array(v) -> bool:
    return isinstance(v, list) and all(not isinstance(x, (dict, list)) for x in v)


_FIRST: dict = {}


def _first_col(admin, table: str) -> str:
    if table not in _FIRST:
        _FIRST[table] = admin.execute("SELECT column_name FROM information_schema.columns "
                                      "WHERE table_schema = current_schema() AND table_name = %s "
                                      "ORDER BY ordinal_position LIMIT 1", (table,)).fetchone()[0]
    return _FIRST[table]


def expected_tables() -> list:
    from context_compiler import rls
    return sorted(rls.tenant_tables())


def run(world, results: Results, only: tuple = ()) -> Results:
    from context_compiler import rls
    sess = sessions(world)
    with world.connect(autocommit=True) as admin:
        existing = {r[0] for r in admin.execute(
            r"SELECT relname FROM pg_class WHERE relkind IN ('r', 'p') AND relnamespace = current_schema()::regnamespace "
            r"AND relname LIKE 'cc\_%'").fetchall()}
        for table in only or expected_tables():
            if table not in existing:
                continue  # the coverage test fails the run: a tenant table the schema does not create
            shape = rls.TENANCY[table]
            owners = _owners(admin, table, shape)
            foreign_n, own_missing, detail = 0, 0, []
            closed = 0
            for label, spec in (("unset", (None, None)), ("empty", ("", "")), ("star", ("*", "*"))):
                with tenant(world, *spec) as c:
                    closed += len(c.execute(f"SELECT ctid::text FROM {table}").fetchall())
            foreign_n += closed
            if closed:
                detail.append(f"closed sessions see {closed}")
            for name, spec in sess.items():
                allowed = _allowed(world, spec, admin)
                with tenant(world, *spec) as c:
                    seen = {r[0] for r in c.execute(f"SELECT ctid::text FROM {table}").fetchall()}
                foreign = sorted(k for k, o in owners.items() if _foreign(o, shape, name, allowed))
                leaked = [k for k in foreign if k in seen]
                foreign_n += len(leaked)
                own = {k for k, o in owners.items() if _owned(o, shape, name, allowed)}
                own_missing += len(own - seen)
                if leaked:
                    detail.append(f"{name} sees {len(leaked)} foreign")
                if own - seen:
                    detail.append(f"{name} misses {len(own - seen)} own")
                if foreign and shape != "directory":
                    reached, inserted, _ = _write_probe(world, admin, table, spec, foreign)
                    foreign_n += reached + inserted
                    if reached or inserted:
                        detail.append(f"{name} changes {reached} / inserts {inserted} foreign")
            results.add(AREA, table, foreign_n, "; ".join(detail))
            results.add(AREA_OWN, table, own_missing)
    return results


def expected() -> list:
    return expected_tables()


def coverage(results: Results) -> list:
    """Tenant tables (TENANCY, now) with no result: a table cannot be skipped."""
    return missing(expected_tables(), results.of(AREA))
