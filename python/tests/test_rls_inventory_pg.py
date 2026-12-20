"""RLS part 2 (C3 R3 SO19-SO23): every cc_ table classified in rls.TENANCY, the fail-closed `cc_tenant` role, its
restrictive policies on reads and writes, and its grants per shape — against a scratch Postgres database (never ccdb).

One database is built per module: every schema the code creates, then `rls.ensure_schema` (R2) and
`rls.ensure_roles`, then rows for three workspaces — A and B in org 1, C in org 2 — in every tenant table (`_seed`
knows each shape's join path through the ids it gives each workspace's base rows). Each test runs in its own
connection and rolls back."""
from __future__ import annotations

import ast
import contextlib
import datetime as dt
import os
import time
import uuid
from pathlib import Path

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store, rls

pytestmark = requires_postgres

TAGS = ("a", "b", "c")
ORG_OF = {"a": "org_t1", "b": "org_t1", "c": "org_t2"}
WS_OF = {t: f"ws_t{t}" for t in TAGS}
PKG = Path(rls.__file__).resolve().parent


def apply_all_schemas(c) -> None:
    """Every `ensure_schema` the code has (the proxy's schema.sql, the run block, the catalog store, the trace,
    attachment, tool-decision and turn-repair tables), as the proxy and the dashboard apply them at start."""
    from context_compiler import attachments_store, runs, runs_turn_repair, tool_decisions_store, trace
    from context_compiler import migrations
    from context_compiler.metrics.postgres import SCHEMA_SQL
    c.execute(SCHEMA_SQL)
    c.execute(migrations.VERSION_TABLE_SQL)  # the proxy's start records the schema version
    with c.transaction():
        c.execute(runs.RUN_TABLES_SQL)
    store.ensure_schema(c)
    c.execute(trace.TRACE_TABLE_DDL)
    c.execute(attachments_store.ATTACHMENTS_DDL)
    c.execute(tool_decisions_store.TOOL_DECISIONS_DDL)
    c.execute(runs_turn_repair._CREATE)
    c.execute(runs_turn_repair._CREATE_META)


def _ids(tag: str) -> dict:
    """The ids of one workspace's base rows: every link column of every shape points at these."""
    u = uuid.UUID(int=TAGS.index(tag) + 1)
    return {"workspace_id": WS_OF[tag], "org_id": ORG_OF[tag], "run_id": uuid.UUID(int=0x100 + u.int),
            "span_id": uuid.UUID(int=0x200 + u.int), "packet_id": uuid.UUID(int=0x300 + u.int),
            "project_id": f"prj_t{tag}", "host_id": f"host_t{tag}", "catalog_id": f"cat_t{tag}",
            "namespace_id": f"ns_t{tag}", "asset_id": f"asset_t{tag}", "scope_id": f"cat_t{tag}",
            "node_id": f"cat_t{tag}", "connector_id": f"con_t{tag}", "server_id": f"mcp_t{tag}",
            "gateway_id": f"gw_t{tag}", "agent_id": f"a2a_t{tag}", "task_id": f"a2at_t{tag}", "principal_id": f"user_t{tag}", "member_id": f"user_t{tag}",
            "group_id": f"grp_t{tag}", "token_id": f"tok_t{tag}".ljust(16, "0"),
            "conversation_id": f"{WS_OF[tag]}/conv", "username": f"user_t{tag}",
            "workflow_id": uuid.UUID(int=0x400 + u.int), "version_id": uuid.UUID(int=0x500 + u.int),
            "experiment_id": uuid.UUID(int=0x600 + u.int)}


#: Columns whose CHECK constraints or meaning need a specific value: (table, column) -> value, or a callable(tag).
OVERRIDES = {
    # delegated administration (D-E1): an org-scope auditor row (scope_id must equal its org_id)
    ("cc_delegations", "role"): "auditor", ("cc_delegations", "scope_kind"): "org",
    ("cc_delegations", "scope_id"): lambda tag: _ids(tag)["org_id"],
    ("cc_delegations", "department_id"): None, ("cc_delegations", "application_id"): None,
    ("cc_access_reviews", "scope_kind"): "org", ("cc_access_reviews", "status"): "open",  # access reviews (access plan E): checked sets
    ("cc_access_reviews", "scope_id"): lambda tag: _ids(tag)["org_id"],
    ("cc_access_review_items", "node_kind"): "org", ("cc_access_review_items", "node_id"): lambda tag: _ids(tag)["org_id"],
    ("cc_custom_roles", "level"): "org",  # custom roles (access plan C): the level and node kinds are checked sets
    ("cc_role_assignments", "node_kind"): "org", ("cc_role_assignments", "node_id"): lambda tag: _ids(tag)["org_id"],
    # automatic identity (directory sync): checked sets
    ("cc_identity_sync_config", "scope"): "mapped", ("cc_identity_sync_config", "ceiling"): "viewer",
    ("cc_identity_sync_config", "interval_s"): 3600, ("cc_identity_sync_config", "max_remove_pct"): 20,
    ("cc_identity_group_mappings", "level"): "org", ("cc_identity_group_mappings", "role"): "viewer",
    ("cc_identity_group_mappings", "target_id"): "",
    ("cc_identity_sync_runs", "mode"): "preview", ("cc_identity_sync_runs", "outcome"): "ok",
    ("cc_identity_sync_grants", "level"): "org", ("cc_identity_sync_grants", "role"): "viewer",
    ("cc_identity_sync_grants", "target_id"): "",
    ("cc_assurance_records", "kind"): "observer",
    ("cc_assurance_records", "revision"): "a" * 64,
    ("cc_assurance_records", "actor_ref"): "b" * 64,
    ("cc_assurance_records", "state"): "pending",
    ("cc_assurance_records", "ciphertext"): "ccenc2:inventory-only",
    ("cc_assurance_heads", "kind"): "observer",
    ("cc_assurance_heads", "revision"): "a" * 64,
    ("cc_assurance_nonces", "purpose"): "peer_call",
    ("cc_assurance_nonces", "issuer_ref"): "b" * 64,
    ("cc_flight_events", "payload"): '{"kind":"request","messages":[]}',
    ("cc_rule_firings", "rule_digest"): "a" * 64,
    ("cc_rule_firings", "tool_call_ref"): "b" * 64,
    ("cc_workflow_artifacts", "ciphertext"): "ccenc1:inventory-only",
    ("cc_workflow_experiments", "ciphertext"): "ccenc1:inventory-only",
    ("cc_workflow_approvals", "approver_ref"): "a" * 64,  # a person or the rule, never both
    ("cc_workflow_approvals", "rule_id"): None,
    ("cc_workflow_approval_policy", "policy"): "manual",
    ("cc_workflow_promotions", "target"): "baseline",
    ("cc_principals", "kind"): "user",
    ("cc_assets", "kind"): "mcp_server",
    ("cc_catalog_grants", "privilege"): "read",
    ("cc_catalog_grants", "principal"): lambda t: f"user_t{t}",
    ("cc_workspace_members", "ws_role"): "user",
    ("cc_workspace_bindings", "access"): "read_write",
    ("cc_projects", "kind"): "team",
    ("cc_projects", "status"): "active",
    ("cc_checkpoint_conversations", "scope_id"): bytes([1]) * 16,
    ("cc_checkpoint_pins", "scope_id"): bytes([1]) * 16,
    ("cc_checkpoint_seen", "scope_id"): bytes([1]) * 16,
    ("cc_checkpoint_conversations", "namespace"): "proxy",
    ("cc_checkpoint_pins", "namespace"): "proxy",
    ("cc_checkpoint_seen", "namespace"): "proxy",
    ("cc_budget_events", "outcome"): "warned",
    ("cc_tool_access_decisions", "phase"): "request",
    ("cc_tool_access_decisions", "outcome"): "withheld",
    ("cc_tool_access_minutes", "outcome"): "withheld",
    ("cc_application_use_minutes", "verdict"): "would_deny",
    ("cc_monitor_alerts", "scope_kind"): "workspace",  # alert_jobs: CHECK-constrained enums
    ("cc_monitor_alerts", "state"): "open",
    ("cc_monitor_alert_outbox", "event"): "opened",
    ("cc_monitor_alert_outbox", "channel"): "feed",
    ("cc_monitor_alert_outbox", "status"): "pending",
    ("cc_tool_decisions", "outcome"): "passed",
    ("cc_attachment_events", "event"): "seen",
    ("cc_annotations", "rating"): "good",
    ("cc_prompt_usage", "kind"): "system",
    ("cc_gateways", "kind"): "litellm",
    ("cc_gateways", "base_url"): "https://h",
    ("cc_gateways", "admin_url"): "https://h",
    ("cc_gateways", "outbound"): False,
    ("cc_gateways", "principal_id"): None,
    ("cc_org_keys", "provider"): "aws",
    ("cc_org_keys", "status"): "active",
    ("cc_gateway_workspace_keys", "key_ref"): "env:CC_GW_SECRET_K",
    ("cc_mcp_servers", "endpoint"): "https://h/mcp",
    ("cc_a2a_agents", "card_url"): "https://h/.well-known/agent-card.json",
    ("cc_a2a_tickets", "expires_at"): lambda t: dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=5),
    ("cc_a2a_tasks", "deadline"): lambda t: dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=5),
    ("cc_a2a_tickets", "depth"): 1,
    ("cc_request_gateways", "direction"): "outbound",
    ("cc_request_gateways", "correlation"): "none",
    ("cc_gateway_reconciliations", "direction"): "outbound",
    ("cc_runtime_hosts", "sdk_language"): "python",
    ("cc_eval_labels", "kind"): "binary",
    ("cc_eval_scores", "score"): 1.0,  # unscored is false, so a score is required (CHECK unscored = (score IS NULL))
    ("cc_gateway_reconciliations", "verdict"): "ok",
    ("cc_reident_requests", "status"): "requested",  # CHECK status IN (requested, approved, released, expired)
    ("cc_capmesh_registries", "token_ref"): "env:CC_CAPMESH_TOKEN",  # CHECK: a reference only
    ("cc_capmesh_assets", "kind"): "skill",  # CHECK kind IN (skill, mcp_server, tool)
    ("cc_dashboards", "page"): "overview",  # CHECK page IN (overview, control_tower, cost)
    ("cc_budget_leases", "expires_at"): lambda t: dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1),
    # A deployment under traffic sweeps expired (and, after the grace, other-compat) checkpoint conversations on its own
    # clock; a seeded row stamped "now" is deleted by the sweeper at some point during a long isolation run, which the
    # scaled G2 saw as a probe changing the world's rows (3 tables at once, a different route each run).
    ("cc_checkpoint_conversations", "last_used_at"): lambda t: dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1),
    ("cc_checkpoint_conversations", "expires_at"): lambda t: dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2),
    ("cc_connector_runs", "outcome"): "ok",
    ("cc_connector_unmatched", "kind"): "user",
    ("cc_connectors", "kind"): "databricks",
    ("cc_device_codes", "status"): "pending",
    ("cc_org_role_mappings", "role"): "viewer",
    ("cc_group_mappings", "ws_role"): "user",
    ("cc_workload_mappings", "provider"): "aws_iam",
    ("cc_auth_events", "outcome"): "ok",
    ("cc_guard_events", "kind"): "warn",
    ("cc_rule_firings", "mode"): "enforce",
    # judges, rules and collections (design 2026-11-21): CHECK-bound columns; workspace-level definitions; versions point
    # at their parent row of the same tag
    ("cc_judges", "judge_id"): lambda t: f"j_{t}", ("cc_judges", "slug"): lambda t: f"judge_{t}",
    ("cc_judges", "scope_kind"): "workspace", ("cc_judges", "scope_id"): lambda t: _ids(t)["workspace_id"],
    ("cc_judge_versions", "judge_id"): lambda t: f"j_{t}", ("cc_judge_versions", "state"): "draft",
    ("cc_judge_versions", "body"): "{}",
    ("cc_judge_rules", "scope_kind"): "workspace", ("cc_judge_rules", "scope_id"): lambda t: _ids(t)["workspace_id"],
    ("cc_judge_rules", "target_kind"): "judge", ("cc_judge_rules", "trigger"): "run_completed",
    ("cc_judge_collections", "collection_id"): lambda t: f"c_{t}", ("cc_judge_collections", "slug"): lambda t: f"coll_{t}",
    ("cc_judge_collections", "scope_kind"): "workspace",
    ("cc_judge_collections", "scope_id"): lambda t: _ids(t)["workspace_id"],
    # connector instances (track E4): CHECK-bound scope and the kind slug
    **{(t, "scope_kind"): "workspace" for t in ("cc_integration_connectors", "cc_integration_state", "cc_integration_dead_letters")},
    **{(t, "scope_id"): (lambda tag: _ids(tag)["workspace_id"]) for t in ("cc_integration_connectors", "cc_integration_state", "cc_integration_dead_letters")},
    ("cc_integration_connectors", "kind"): "alert_webhook", ("cc_integration_connectors", "name"): lambda t: f"conn_{t}",
    ("cc_judge_collection_versions", "collection_id"): lambda t: f"c_{t}",
    ("cc_judge_collection_versions", "state"): "draft", ("cc_judge_collection_versions", "members"): "[]",
    # model connections and roles (E16): CHECK-bound columns; workspace-level rows; a binding points at its workspace's connection
    ("cc_model_connections", "connection_id"): lambda t: f"mc_{t}", ("cc_model_connections", "provider"): "ollama",
    ("cc_model_connections", "data_class"): "local", ("cc_model_connections", "scope_kind"): "workspace",
    ("cc_model_connections", "scope_id"): lambda t: _ids(t)["workspace_id"],
    ("cc_model_bindings", "role"): "judge", ("cc_model_bindings", "connection_id"): lambda t: f"mc_{t}",
    ("cc_model_bindings", "scope_kind"): "workspace", ("cc_model_bindings", "scope_id"): lambda t: _ids(t)["workspace_id"],
    ("cc_judge_executions", "trigger"): "rule", ("cc_judge_executions", "state"): "done",
    ("cc_judge_cap_events", "code"): "rule_cap",
    # admin feature switches (E3): a narrowing at the workspace level, one per workspace
    # extensions (E10): CHECK-bound columns; workspace-level rows
    ("cc_extensions", "extension_id"): lambda t: f"acme.ext-{t}", ("cc_extensions", "kind"): "pack",
    ("cc_extensions", "scope_kind"): "workspace", ("cc_extensions", "scope_id"): lambda t: _ids(t)["workspace_id"],
    ("cc_extension_state", "state_id"): lambda t: f"es_{t}", ("cc_extension_state", "extension_id"): lambda t: f"acme.ext-{t}",
    ("cc_extension_state", "scope_kind"): "workspace", ("cc_extension_state", "scope_id"): lambda t: _ids(t)["workspace_id"],
    ("cc_extension_state", "state"): "enabled",
    # extensions (E10): CHECK-bound columns; workspace-level rows
    ("cc_extensions", "extension_id"): lambda t: f"acme.ext-{t}", ("cc_extensions", "kind"): "pack",
    ("cc_extensions", "scope_kind"): "workspace", ("cc_extensions", "scope_id"): lambda t: _ids(t)["workspace_id"],
    ("cc_extension_state", "state_id"): lambda t: f"es_{t}", ("cc_extension_state", "extension_id"): lambda t: f"acme.ext-{t}",
    ("cc_extension_state", "scope_kind"): "workspace", ("cc_extension_state", "scope_id"): lambda t: _ids(t)["workspace_id"],
    ("cc_extension_state", "state"): "enabled",
    ("cc_feature_state", "request_id"): lambda t: f"fs_{t}", ("cc_feature_state", "feature_id"): "quality_monitor",
    ("cc_feature_state", "scope_kind"): "workspace", ("cc_feature_state", "scope_id"): lambda t: _ids(t)["workspace_id"],
    ("cc_feature_state", "desired"): "off", ("cc_feature_state", "state"): "active",
    # compliance frameworks (2026-11-23): CHECK-bound scope columns; workspace-level rows
    **{(t, "scope_kind"): "workspace" for t in ("cc_compliance_frameworks", "cc_compliance_scans", "cc_compliance_attestations")},
    **{(t, "scope_id"): (lambda t: _ids(t)["workspace_id"]) for t in ("cc_compliance_frameworks", "cc_compliance_scans", "cc_compliance_attestations")},
    # enforcement coverage (governance plan G-D): the daily roll-up is workspace scoped, a target names its scope
    ("cc_coverage_daily", "scope_id"): lambda t: _ids(t)["workspace_id"],
    ("cc_coverage_targets", "scope_kind"): "workspace", ("cc_coverage_targets", "scope_id"): lambda t: _ids(t)["workspace_id"],
    ("cc_judge_policy", "policy_id"): lambda t: f"jp_{t}", ("cc_judge_policy", "scope_kind"): "workspace",
    ("cc_judge_policy", "scope_id"): lambda t: _ids(t)["workspace_id"],
    ("cc_judge_test_sets", "set_id"): lambda t: f"ts_{t}", ("cc_judge_test_sets", "name"): "set",
}


#: A second row a table needs per workspace (a group principal for the group tables to point at).
EXTRA_ROWS = {"cc_principals": [{"principal_id": lambda t: f"grp_t{t}", "kind": "group"}]}


def _filler(dtype: str, maxlen, tag: str, k: int):
    if dtype in ("character varying", "text", "character"):
        s = f"x{tag}{k}"
        return s[:maxlen] if maxlen else s
    if dtype in ("integer", "bigint", "smallint"):
        return 1
    if dtype in ("double precision", "numeric", "real"):
        return 1.0
    if dtype == "boolean":
        return False
    if dtype.startswith("timestamp"):
        return dt.datetime.now(dt.timezone.utc)
    if dtype == "date":
        return dt.date.today()
    if dtype == "uuid":
        return uuid.uuid4()
    if dtype in ("json", "jsonb"):
        from psycopg.types.json import Jsonb
        return Jsonb({})
    if dtype == "bytea":
        return os.urandom(16)
    if dtype == "ARRAY":
        return []
    raise AssertionError(f"no filler for {dtype}")


def _columns(c, table):
    return c.execute("""SELECT column_name, data_type, is_nullable = 'YES', column_default IS NOT NULL OR
                               is_identity = 'YES', character_maximum_length
                        FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = %s
                        ORDER BY ordinal_position""", (table,)).fetchall()


def row_values(c, table: str, tag: str, k: int = 0) -> dict:
    """One row of `table` for workspace `tag`: link columns from _ids, CHECK-bound columns from OVERRIDES, other
    required columns filled by type (`k` makes them unique for a second row)."""
    ids = _ids(tag)
    out = {}
    for name, dtype, nullable, has_default, maxlen in _columns(c, table):
        if (table, name) in OVERRIDES:
            v = OVERRIDES[(table, name)]
            out[name] = v(tag) if callable(v) else v
        elif name in ids and isinstance(ids[name], uuid.UUID) == (dtype == "uuid"):
            out[name] = ids[name]
        elif not nullable and not has_default:
            out[name] = _filler(dtype, maxlen, tag, k)
    return out


def insert_sql(table: str, values: dict, *, on_conflict: bool) -> str:
    cols = ", ".join(values)
    params = ", ".join(f"%({n})s" for n in values)
    return (f"INSERT INTO {table} ({cols}) VALUES ({params})" + (" ON CONFLICT DO NOTHING" if on_conflict else "")
            + " RETURNING ctid::text")


def _fk_order(c, tables) -> list:
    deps = {t: set() for t in tables}
    for child, parent in c.execute("""SELECT cl.relname, pr.relname FROM pg_constraint k
                                      JOIN pg_class cl ON cl.oid = k.conrelid JOIN pg_class pr ON pr.oid = k.confrelid
                                      WHERE k.contype = 'f'""").fetchall():
        if child in deps and parent in deps and child != parent:
            deps[child].add(parent)
    order, done = [], set()
    while len(order) < len(deps):
        ready = sorted(t for t in deps if t not in done and deps[t] <= done)
        assert ready, f"foreign key cycle among {set(deps) - done}"
        order += ready
        done |= set(ready)
    return order


def _seed(c) -> dict:
    """Rows for A, B and C in every tenant table that exists: {table: {tag: {ctid, ...}}}."""
    tables = [t for t in rls.tenant_tables()
              if c.execute("SELECT to_regclass(%s)", (t,)).fetchone()[0] is not None]
    seeded = {}
    for table in _fk_order(c, tables):
        seeded[table] = {}
        for tag in TAGS:
            values = row_values(c, table, tag)
            row = c.execute(insert_sql(table, values, on_conflict=True), values).fetchone()
            seeded[table][tag] = {row[0]} if row else set()
            for extra in EXTRA_ROWS.get(table, ()):
                more = {**values, **{k: (v(tag) if callable(v) else v) for k, v in extra.items()}}
                row = c.execute(insert_sql(table, more, on_conflict=True), more).fetchone()
                seeded[table][tag] |= {row[0]} if row else set()
    return seeded


@pytest.fixture(scope="module")
def world():
    import psycopg
    with scratch_dsn("cc_rls2") as dsn, psycopg.connect(dsn, autocommit=True) as c:
        apply_all_schemas(c)
        rls.ensure_schema(c)
        rls.ensure_roles(c)
        seeded = _seed(c)
        yield {"dsn": dsn, "seeded": seeded}


@contextlib.contextmanager
def tenant(world, workspace_ids=None, org_ids=None):
    """A connection under SET ROLE cc_tenant with the given GUCs (None: left unset), rolled back at the end."""
    import psycopg
    with psycopg.connect(world["dsn"]) as c:
        if workspace_ids is not None:
            c.execute("SELECT set_config('app.workspace_ids', %s, false)", (workspace_ids,))
        if org_ids is not None:
            c.execute("SELECT set_config('app.org_ids', %s, false)", (org_ids,))
        c.execute(f"SET ROLE {rls.TENANT_ROLE}")
        try:
            yield c
        finally:
            c.rollback()


def _visible(c, table) -> set:
    return {r[0] for r in c.execute(f"SELECT ctid::text FROM {table}").fetchall()}


def _rows(world, table, tags) -> set:
    return set().union(*(world["seeded"][table][t] for t in tags))


def _org_level(shape: str) -> bool:
    return shape == "org" or shape.startswith("org_via:")


#: The column a write names its workspace / org by, per shape (span_run: both links).
_LINKS = {"direct": ("workspace_id",), "workspace": ("workspace_id",), "run": ("run_id",),
          "run_or_org": ("run_id",), "guard_event": ("run_id",), "span": ("span_id",),
          "span_run": ("run_id", "span_id"), "project": ("project_id",), "host": ("host_id",),
          "packet": ("packet_id",), "vault": ("conversation_id",), "org": ("org_id",),
          "org_via:server": ("server_id",), "org_via:agent": ("agent_id",), "org_via:connector": ("connector_id",),
          "org_via:gateway": ("gateway_id",), "org_via:gateway_request": ("gateway_id",),
          "scope_ladder": ("workspace_id",), "scope_ladder:judge": ("judge_id",), "scope_ladder:collection": ("collection_id",)}


def _links(shape):
    return (shape.rsplit(":", 1)[1],) if shape.startswith("org_via:node:") else _LINKS[shape]


# --- the inventory ---------------------------------------------------------------------------------------------------

def test_every_cc_table_is_classified_and_every_classified_table_exists(world):
    import psycopg
    with psycopg.connect(world["dsn"]) as c:
        tables = {r[0] for r in c.execute(r"""SELECT relname FROM pg_class WHERE relkind IN ('r', 'p')
                                              AND relnamespace = current_schema()::regnamespace
                                              AND relname LIKE 'cc\_%'""").fetchall()}
    assert sorted(tables - set(rls.TENANCY)) == [], "unclassified tables: add them to rls.TENANCY"
    assert sorted(set(rls.TENANCY) - tables) == [], "TENANCY names tables no ensure_schema creates"


def test_every_tenant_table_has_a_restrictive_policy_for_all_commands_with_a_check(world):
    import psycopg
    with psycopg.connect(world["dsn"]) as c:
        rows = {r[0]: r[1:] for r in c.execute(
            """SELECT tablename, permissive, cmd, roles, qual IS NOT NULL, with_check IS NOT NULL
               FROM pg_policies WHERE policyname = 'cc_tenant_rls'""").fetchall()}
        forced = {r[0] for r in c.execute("SELECT relname FROM pg_class WHERE relrowsecurity AND relforcerowsecurity")}
        r2 = {r[0] for r in c.execute("SELECT tablename FROM pg_policies WHERE policyname LIKE '%%_rls_select'")}
    for t in rls.tenant_tables():
        assert rows.get(t) == ("RESTRICTIVE", "ALL", [rls.TENANT_ROLE], True, True), t
        assert t in forced, t
    assert r2 == set(rls.SCOPED_TABLES), "R2's permissive policies stay as they were"
    assert set(rows) - set(rls.tenant_tables()) == {"cc_audit_log", "cc_privacy_settings"}, "no ALL-command tenant policy on a non-tenant table but the audit log and the privacy settings"


def test_grants_follow_the_shape(world):
    import psycopg
    privs = ("SELECT", "INSERT", "UPDATE", "DELETE")
    want = {"global_config": {"SELECT"}, "shared_by_hash": {"SELECT"}, "global_append": {"INSERT"}, "audit_org": {"SELECT", "INSERT"},
            "platform": set()}
    with psycopg.connect(world["dsn"]) as c:
        for t, shape in rls.TENANCY.items():
            have = {p for p in privs if c.execute("SELECT has_table_privilege(%s, %s, %s)",
                                                  (rls.TENANT_ROLE, t, p)).fetchone()[0]}
            expect = {"SELECT", "INSERT"} if t in rls.APPEND_ONLY_TABLES else {"SELECT", "INSERT", "DELETE"} if t in rls.NO_UPDATE_TABLES else want.get(shape, set(privs))
            assert have == expect, (t, shape, have)
        for table, column in (("cc_catalog_meta", "version"), ("cc_auth_meta", "epoch")):  # only through the bumps
            assert not c.execute("SELECT has_column_privilege(%s, %s, %s, 'UPDATE')",
                                 (rls.TENANT_ROLE, table, column)).fetchone()[0]
        seqs = c.execute("""SELECT s.relname, t.relname FROM pg_class s
                            JOIN pg_depend d ON d.objid = s.oid AND d.deptype IN ('a', 'i')
                            JOIN pg_class t ON t.oid = d.refobjid WHERE s.relkind = 'S'""").fetchall()
        for seq, table in seqs:
            usage = c.execute("SELECT has_sequence_privilege(%s, %s, 'USAGE')", (rls.TENANT_ROLE, seq)).fetchone()[0]
            inserts = rls.TENANCY.get(table) not in ("platform", "global_config", "shared_by_hash")
            assert usage == inserts, (seq, table)


@pytest.mark.parametrize("table", ["cc_schema_migrations", "cc_single_use", "cc_counter_windows", "cc_datasets"])
def test_a_platform_table_under_the_role_is_permission_denied(world, table):
    import psycopg
    with tenant(world, WS_OF["a"], ORG_OF["a"]) as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(f"SELECT * FROM {table}")


def test_global_tables_under_the_role_read_but_do_not_write(world):
    import psycopg
    with tenant(world, WS_OF["a"], ORG_OF["a"]) as c:
        assert c.execute("SELECT version FROM cc_catalog_meta").fetchone() is not None
        v = c.execute("SELECT version FROM cc_catalog_meta").fetchone()[0]
        assert c.execute("SELECT cc_bump_version()").fetchone()[0] == v + 1  # counters move only by one, up
        e = c.execute("SELECT epoch FROM cc_auth_meta").fetchone()[0]
        assert c.execute("SELECT cc_bump_epoch()").fetchone()[0] == e + 1
        for stmt in ("UPDATE cc_catalog_meta SET version = 1", "UPDATE cc_auth_meta SET epoch = 1"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
                c.execute(stmt)
        c.execute("INSERT INTO cc_audit_log (action, resource_id, detail, actor) VALUES ('t', 'r', '', 'x')")
        with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
            c.execute("UPDATE cc_audit_log SET actor = 'y'")  # append-only: it may read its org's rows, never change
        with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
            c.execute("DELETE FROM cc_rules")
        with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
            c.execute("UPDATE cc_catalog_meta SET id = id")


# --- every tenant table: reads and writes ----------------------------------------------------------------------------

@pytest.mark.parametrize("table", rls.tenant_tables())
def test_the_role_sees_only_its_own_rows_and_nothing_unset(world, table):
    shape = rls.TENANCY[table]
    seeded = world["seeded"][table]
    assert all(seeded[t] for t in ("a", "c")), f"{table}: the seed made no row for A or C"
    every = _rows(world, table, TAGS)
    with tenant(world) as c:
        assert _visible(c, table) == set(), f"{table}: nothing set must see nothing"
    with tenant(world, "", "") as c:
        assert _visible(c, table) == set(), f"{table}: an empty scope must see nothing"
    with tenant(world, "*", "*") as c:
        assert _visible(c, table) == set(), f"{table}: '*' is not honoured for the role"
    with tenant(world, WS_OF["a"], ORG_OF["a"]) as c:
        seen = _visible(c, table)
    if shape == "directory":
        assert every <= seen, table
        return
    own = _rows(world, table, ("a", "b") if _org_level(shape) else ("a",))
    if table in WORKSPACELESS_ORG_ROWS:  # the seed's gateway requests have no usage row: org-wide sessions only
        own = set()
    assert seen == own, f"{table} ({shape}): with A set, only A's rows (org shapes: org 1's)"
    with tenant(world, rls.ORG_SCOPE, ORG_OF["a"]) as c:
        assert _visible(c, table) == _rows(world, table, ("a", "b")), f"{table}: '*org' over org 1 is A and B"
    with tenant(world, rls.ORG_SCOPE, ORG_OF["c"]) as c:
        assert _visible(c, table) == _rows(world, table, ("c",)), f"{table}: '*org' over org 2 is C"


#: Org tables whose rows without a workspace link (a gateway request with no usage row, scale-out OPEN 1) are seen by
#: an org-wide session only, never by a workspace session of the org.
WORKSPACELESS_ORG_ROWS = ("cc_request_gateways",)


@pytest.mark.parametrize("table", rls.tenant_tables())
def test_the_role_cannot_write_rows_naming_another_workspace(world, table):
    import psycopg
    shape = rls.TENANCY[table]
    other = "c" if _org_level(shape) else "b"
    with tenant(world) as c:  # nothing set: no write at all
        values = row_values(c, table, "a", k=7)
        with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
            c.execute(insert_sql(table, values, on_conflict=False), values)
    if shape == "directory":
        return
    writer = (rls.ORG_SCOPE if table in WORKSPACELESS_ORG_ROWS else WS_OF["a"], ORG_OF["a"])
    with tenant(world, *writer) as c:  # (a workspace session cannot see the seed's rows of such a table at all)
        values = row_values(c, table, other, k=7)
        with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
            c.execute(insert_sql(table, values, on_conflict=False), values)
        target = sorted(world["seeded"][table]["a"])[0]
        ids = _ids(other)
        sets = ", ".join(f"{col} = %({col})s" for col in _links(shape))
        params = {col: (OVERRIDES.get((table, col)) or ids[col]) for col in _links(shape)}
        params = {k: (v(other) if callable(v) else v) for k, v in params.items()}
        with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
            c.execute(f"UPDATE {table} SET {sets} WHERE ctid = %(t)s::tid", {**params, "t": target})
        hidden = sorted(world["seeded"][table][other])[0]
        if table in rls.APPEND_ONLY_TABLES:  # no UPDATE or DELETE at all for the role
            for sql in (f"UPDATE {table} SET {_links(shape)[0]} = {_links(shape)[0]} WHERE ctid = %s::tid",
                        f"DELETE FROM {table} WHERE ctid = %s::tid"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
                    c.execute(sql, (hidden,))
            return
        if table in rls.NO_UPDATE_TABLES:
            with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
                c.execute(f"UPDATE {table} SET {_links(shape)[0]} = {_links(shape)[0]} WHERE ctid = %s::tid", (hidden,))
            assert c.execute(f"DELETE FROM {table} WHERE ctid = %s::tid", (hidden,)).rowcount == 0
            return
        assert c.execute(f"UPDATE {table} SET {_links(shape)[0]} = {_links(shape)[0]} WHERE ctid = %s::tid",
                         (hidden,)).rowcount == 0, f"{table}: another workspace's row must not be updatable"
        assert c.execute(f"DELETE FROM {table} WHERE ctid = %s::tid", (hidden,)).rowcount == 0, table


def test_the_role_writes_its_own_workspace(world):
    with tenant(world, WS_OF["a"], ORG_OF["a"]) as c:
        c.execute("INSERT INTO cc_workspace_budgets (workspace_id, limit_usd) VALUES (%s, 5) "
                  "ON CONFLICT (workspace_id) DO UPDATE SET limit_usd = 5", (WS_OF["a"],))
    with tenant(world, rls.ORG_SCOPE, ORG_OF["a"]) as c:  # an account write: a new workspace of its own org
        c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_tnew', %s, 'new')",
                  (ORG_OF["a"],))
        c.execute("INSERT INTO cc_workspace_members (workspace_id, principal_id, ws_role, added_by) "
                  "VALUES ('ws_tnew', 'user_ta', 'user', 't')")


def test_the_snapshot_trigger_notifies_for_a_write_under_the_role(world):
    """cc_notify_snapshot() writes cc_rule_meta (SELECT only for the role): SECURITY DEFINER keeps it working."""
    import psycopg
    with psycopg.connect(world["dsn"], autocommit=True) as listener:
        listener.execute("LISTEN cc_snapshot")
        with psycopg.connect(world["dsn"]) as c:
            c.execute("SELECT set_config('app.workspace_ids', %s, false), set_config('app.org_ids', %s, false)",
                      (WS_OF["a"], ORG_OF["a"]))
            c.execute(f"SET ROLE {rls.TENANT_ROLE}")
            c.execute("UPDATE cc_workspace_quotas SET rpm = 7 WHERE workspace_id = %s", (WS_OF["a"],))
            c.commit()
        got = [n.payload for n in listener.notifies(timeout=2.0, stop_after=1)]
    assert got and got[0].startswith("quota:")


# --- the pool wrapper, the snapshot, local mode, idempotence, the bypass list -----------------------------------------

class _Pool:
    def __init__(self, dsn):
        import psycopg
        self.conn = psycopg.connect(dsn)

    @contextlib.contextmanager
    def connection(self):
        yield self.conn


def _shared_scope(**kw):
    from context_compiler import catalog
    who2 = catalog.principal2("user_ta", "operator", memberships=[{"workspace": WS_OF["a"], "ws_role": "user"}])
    return {"mode": "shared", "all": False, "org_wide": False, "cls": "workspace", "snapshot": object(),
            "principal": {"sub": "user_ta", "role": "operator"}, "principal2": who2, **kw}


def test_wrap_pool_takes_the_role_for_a_scoped_checkout_and_resets_it(world):
    from unittest import mock
    pool = _Pool(world["dsn"])
    scopes = iter([_shared_scope(), _shared_scope(), None, {"mode": "local", "all": True, "org_wide": True}])
    rls.wrap_pool(pool, lambda: next(scopes), tenant=True)
    with mock.patch("context_compiler.catalog.workspaces", return_value=[{"id": WS_OF["a"]}]):
        with pool.connection() as c:
            assert c.execute("SELECT current_user, current_setting('app.org_ids', true)").fetchone() == \
                (rls.TENANT_ROLE, ORG_OF["a"])
            c.rollback()  # a caller's rollback must not drop the role
            assert c.execute("SELECT current_user").fetchone()[0] == rls.TENANT_ROLE
            assert {r[0] for r in c.execute("SELECT workspace_id FROM cc_workspace_budgets")} == {WS_OF["a"]}
        with pytest.raises(ZeroDivisionError), pool.connection() as c:  # reset on error too
            c.execute("SELECT 1")
            1 / 0
        with pool.connection() as c:  # no scope: the login role, unrestricted
            assert c.execute("SELECT current_user").fetchone()[0] != rls.TENANT_ROLE
            assert len(c.execute("SELECT workspace_id FROM cc_workspace_budgets").fetchall()) >= 3
        with pool.connection() as c:  # local mode takes no role
            assert c.execute("SELECT current_user").fetchone()[0] != rls.TENANT_ROLE
    pool.conn.close()


def test_org_wide_and_account_checkouts_take_the_org_scope():
    from context_compiler import catalog
    for kw in ({"cls": "org", "org_wide": True}, {"cls": "account"}, {"principal": {"role": "admin"}}):
        assert rls.tenant_scope(_shared_scope(**kw)) == (rls.ORG_SCOPE, catalog.ORG_DEFAULT)
    assert rls.tenant_scope(None) is None
    assert rls.tenant_scope({"mode": "local"}) is None
    with rls.bypass():
        assert rls.tenant_scope(_shared_scope()) is None


def test_a_bypass_block_checks_out_without_the_role(world):
    pool = _Pool(world["dsn"])
    rls.wrap_pool(pool, _shared_scope, tenant=True)
    with rls.bypass(), pool.connection() as c:
        assert c.execute("SELECT current_user").fetchone()[0] != rls.TENANT_ROLE
    pool.conn.close()


def test_the_snapshot_rebuild_under_a_scoped_checkout_sees_every_workspace(world):
    from context_compiler import catalog
    with tenant(world, WS_OF["a"], ORG_OF["a"]) as c:
        snap = store.SnapshotCache("shared").get(c)
        assert c.execute("SELECT current_user, current_setting('app.workspace_ids', true)").fetchone() == \
            (rls.TENANT_ROLE, WS_OF["a"])
    admin = catalog.principal2("adm", "admin")
    seen = {w["id"] for w in catalog.workspaces(snap, admin)}
    assert {WS_OF["a"], WS_OF["b"], WS_OF["c"]} <= seen


def test_ensure_roles_twice_is_a_no_op_and_takes_no_lock(world):
    import psycopg
    with psycopg.connect(world["dsn"], autocommit=True) as c, \
            psycopg.connect(world["dsn"], autocommit=True) as other:
        assert rls.ensure_roles(c)["applied"] is False
        other.execute("BEGIN")
        other.execute("SELECT 1 FROM cc_runs LIMIT 1")  # held: an ALTER / CREATE POLICY would wait on it
        other.execute("SELECT 1 FROM cc_workspaces LIMIT 1")
        started = time.monotonic()
        assert rls.ensure_roles(c)["applied"] is False
        assert time.monotonic() - started < 2
        locks = other.execute("""SELECT count(*) FROM pg_locks l JOIN pg_class r ON r.oid = l.relation
                                 WHERE l.mode = 'AccessExclusiveLock' AND r.relname LIKE 'cc\\_%%'""").fetchone()[0]
        other.execute("ROLLBACK")
    assert locks == 0


def test_ensure_roles_refuses_without_the_privilege(world):
    import psycopg
    with psycopg.connect(world["dsn"], autocommit=True) as c:
        c.execute("DROP ROLE IF EXISTS cc_rls_weak")
        c.execute("CREATE ROLE cc_rls_weak NOLOGIN")
        try:
            c.execute("SET ROLE cc_rls_weak")
            with pytest.raises(rls.RoleSetupError, match="setup-roles"):
                rls.ensure_roles(c)
        finally:
            c.execute("RESET ROLE")
            c.execute("DROP ROLE IF EXISTS cc_rls_weak")


_BYPASSERS = ("bypass", "unscoped")


def _sites_in(source: str, module: str) -> set:
    """Functions of `source` that call rls.bypass / rls.unscoped however they are reached: `rls.bypass()` after
    `from context_compiler import rls [as x]` or `import context_compiler.rls as x`, or a bare `bypass()` after
    `from context_compiler.rls import bypass [as y]`."""
    tree = ast.parse(source)
    modules, names = set(), {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "context_compiler":
            modules |= {a.asname or a.name for a in node.names if a.name == "rls"}
        elif isinstance(node, ast.ImportFrom) and node.module == "context_compiler.rls":
            names.update({a.asname or a.name: a.name for a in node.names if a.name in _BYPASSERS})
        elif isinstance(node, ast.Import):
            modules |= {a.asname for a in node.names if a.name == "context_compiler.rls" and a.asname}
            if any(a.name == "context_compiler.rls" and not a.asname for a in node.names):
                modules.add("context_compiler.rls")
    sites = set()

    def dotted(n):
        return dotted(n.value) + "." + n.attr if isinstance(n, ast.Attribute) else getattr(n, "id", "")

    def hits(call):
        f = call.func
        if isinstance(f, ast.Name):
            return f.id in names
        return isinstance(f, ast.Attribute) and f.attr in _BYPASSERS and dotted(f.value) in modules

    def walk(node, path):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                walk(child, path + [child.name])
                continue
            if isinstance(child, ast.Call) and hits(child):
                sites.add(f"{module}:{'.'.join(path)}")
            walk(child, path)
    walk(tree, [])
    return sites


def _bypass_call_sites() -> set:
    sites = set()
    for path in PKG.rglob("*.py"):
        if path.name != "rls.py":
            module = "context_compiler." + ".".join(path.relative_to(PKG).with_suffix("").parts)
            sites |= _sites_in(path.read_text(encoding="utf-8"), module)
    return sites


def test_the_bypass_scan_sees_every_import_form():
    def src(*rows):
        return "".join(r + chr(10) for r in rows)

    forms = {
        "a": src("from context_compiler import rls", "def f():", "    with rls.bypass(): pass"),
        "b": src("from context_compiler import rls as r", "def f():", "    with r.unscoped(c): pass"),
        "c": src("from context_compiler.rls import bypass", "def f():", "    with bypass(): pass"),
        "d": src("from context_compiler.rls import unscoped as u", "class K:", "    def g(self):", "        u(c)"),
        "e": src("import context_compiler.rls as q", "def f():", "    q.bypass()"),
        "f": src("import context_compiler.rls", "def f():", "    context_compiler.rls.bypass()"),
    }
    for key, text in forms.items():
        assert _sites_in(text, key), key
    assert _sites_in(forms["d"], "d") == {"d:K.g"}
    assert not _sites_in(src("def bypass(): pass", "def f():", "    bypass()"), "x")  # not rls's


def test_the_bypass_list_is_exactly_the_code_that_bypasses():
    assert _bypass_call_sites() == set(rls.BYPASS_SITES)
    callers = set()
    src = (PKG / "dashboard" / "server.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.ClassDef) and node.name == "_DashboardDB":
            for fn in node.body:
                if isinstance(fn, ast.FunctionDef) and fn.name != "_system_connection" and any(
                        isinstance(n, ast.Attribute) and n.attr == "_system_connection" for n in ast.walk(fn)):
                    callers.add(f"_DashboardDB.{fn.name}")
    assert callers == set(rls.SYSTEM_CONNECTION_CALLERS)
    assert rls.BYPASS_PATHS == ("/scim/v2/", "/auth/oidc/", "/api/auth/oidc/", "/oauth/")


# --- the dashboard start (SO20, SO23) ---------------------------------------------------------------------------------

def _db(world):
    pytest.importorskip("fastapi")
    from context_compiler.dashboard import server
    return server._DashboardDB(world["dsn"])


def test_a_shared_dashboard_takes_the_role_on_scoped_checkouts_only(world, monkeypatch):
    from unittest import mock
    from context_compiler.dashboard import scope as dscope
    db = _db(world)
    try:
        db.use_tenant_role()
        assert db.rls_status["tenant_role"] is True and db.rls_status["warning"] == ""
        with db._pool.connection() as c:  # no request scope (startup, background jobs): the login role
            assert c.execute("SELECT current_user").fetchone()[0] != rls.TENANT_ROLE
        token = dscope._scope.set(_shared_scope())
        try:
            with mock.patch("context_compiler.catalog.workspaces", return_value=[{"id": WS_OF["a"]}]):
                with db._pool.connection() as c:
                    assert c.execute("SELECT current_user").fetchone()[0] == rls.TENANT_ROLE
                    assert {r[0] for r in c.execute("SELECT workspace_id FROM cc_workspaces")} == {WS_OF["a"]}
                with db._system_connection() as c:  # the platform reads bypass
                    assert c.execute("SELECT current_user").fetchone()[0] != rls.TENANT_ROLE
                    c.execute("SELECT count(*) FROM cc_datasets").fetchone()
                assert db.query_audit(5) is not None
        finally:
            dscope._scope.reset(token)
        token = dscope._scope.set({**_shared_scope(), "cls": "account"})
        try:
            with db._pool.connection() as c:  # an account route: '*org' over the default org, not org 1 or 2
                assert c.execute("SELECT current_setting('app.workspace_ids'), current_setting('app.org_ids')"
                                 ).fetchone() == (rls.ORG_SCOPE, "org_default")
                assert {r[0] for r in c.execute("SELECT org_id FROM cc_workspaces")} <= {"org_default"}
        finally:
            dscope._scope.reset(token)
    finally:
        db._pool.close()


def test_a_shared_start_without_the_role_is_refused_unless_rls_is_not_required(world, monkeypatch):
    from context_compiler.dashboard import server

    def refuse(conn, member=None):
        raise rls.RoleSetupError(f"no privilege; run once: {rls.SETUP_COMMAND}")

    monkeypatch.setattr(rls, "ensure_roles", refuse)
    monkeypatch.delenv("CC_RLS_REQUIRED", raising=False)
    db = _db(world)
    with pytest.raises(server.RlsRoleRequired, match="setup-roles"):
        db.use_tenant_role()
    monkeypatch.setenv("CC_RLS_REQUIRED", "0")
    db = _db(world)
    try:
        db.use_tenant_role()
        assert db.rls_status["tenant_role"] is False
        assert "CC_RLS_REQUIRED=0" in db.rls_status["warning"] and "setup-roles" in db.rls_status["warning"]
    finally:
        db._pool.close()


def test_health_shows_the_tenant_role_state(world, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from context_compiler.dashboard import server
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    monkeypatch.setenv("CC_RLS_REQUIRED", "0")
    monkeypatch.setattr(rls, "ensure_roles", lambda conn, member=None: (_ for _ in ()).throw(rls.RoleSetupError("x")))
    db = _db(world)
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    try:
        app = server.create_app("", bind_host="127.0.0.1")
        assert app.state.rls_status["tenant_role"] is False and app.state.rls_status["warning"]
        route = next(r for r in app.router.routes if getattr(r, "path", "") == "/api/health")
        import asyncio
        out = asyncio.run(route.endpoint())
        assert out["rls"]["tenant_role"] is False and "CC_RLS_REQUIRED=0" in out["rls"]["warning"]
    finally:
        db._pool.close()


def test_setup_roles_grants_the_role_to_the_dashboard_user(world, monkeypatch):
    """The grant to a separate app role is in test_setup_roles_leaves_the_helpers_to_the_app_role_and_closed_to_public
    (its own database: the helpers move to that role)."""
    from context_compiler import cli
    lines = []
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    monkeypatch.delenv("CC_ADMIN_DSN", raising=False)
    assert cli.db_setup_roles(world["dsn"], None, None, out=lines.append) == 2  # no user to grant it to
    assert "--app-role" in lines[-1]
    import psycopg
    with psycopg.connect(world["dsn"], autocommit=True) as c:  # a role that exists on this server (the superuser is not always named postgres)
        login = c.execute("SELECT current_user").fetchone()[0]
    assert cli.main(["db", "setup-roles", "--admin-dsn", world["dsn"], "--app-role", login]) == 0


def test_rows_without_a_run_are_for_org_wide_sessions_only(world):
    """cc_advisor_actions (run_or_org): an org-wide action has no run."""
    import psycopg
    with tenant(world, rls.ORG_SCOPE, rls._ORG_DEFAULT) as c:  # the default org's, like every unattributed row
        c.execute("INSERT INTO cc_advisor_actions (finding_key, rule) VALUES ('k:org', 'k')")
        assert c.execute("SELECT count(*) FROM cc_advisor_actions WHERE run_id IS NULL").fetchone()[0] == 1
    with tenant(world, rls.ORG_SCOPE, ORG_OF["a"]) as c:  # another org's org-wide session: no row, no write (Task 12)
        assert c.execute("SELECT count(*) FROM cc_advisor_actions WHERE run_id IS NULL").fetchone()[0] == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("INSERT INTO cc_advisor_actions (finding_key, rule) VALUES ('k:other', 'k')")
    with tenant(world, WS_OF["a"], ORG_OF["a"]) as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("INSERT INTO cc_advisor_actions (finding_key, rule) VALUES ('k:ws', 'k')")
    with tenant(world, rls.ORG_SCOPE, "") as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("INSERT INTO cc_advisor_actions (finding_key, rule) VALUES ('k:none', 'k')")


def test_a_table_lacking_a_link_column_is_narrowed_or_closed():
    assert rls.effective_shape("span_run", {"span_id"}) == "span"
    assert rls.effective_shape("span_run", {"run_id"}) == "run"
    assert rls.effective_shape("direct", {"x"}) == "deny"
    assert rls.effective_shape("org_via:node:catalog_id", {"catalog_id"}) == "org_via:node:catalog_id"
    assert rls.effective_shape("directory", set()) == "directory"
    # the run family helpers read cc_runs too (a subagent run follows its root): without it, closed
    assert rls.effective_shape("span_run", {"run_id", "span_id"}, {"cc_run_workspaces", "cc_runs"}) == "run"
    assert rls.effective_shape("run", {"run_id"}, {"cc_run_workspaces"}) == "deny"
    assert rls.effective_shape("packet", {"packet_id"}, {"cc_run_workspaces"}) == "deny"


@contextlib.contextmanager
def _app_role_database():
    """A scratch database owned by a fresh non-superuser login role (the dashboard's user), with every schema applied
    as that role: (admin DSN of the database, app DSN, app role)."""
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    from _scratch_pg import POSTGRES_DSN
    role, pw, db = f"cc_rls_app_{uuid.uuid4().hex[:8]}", uuid.uuid4().hex, f"cc_rlsown_{uuid.uuid4().hex[:8]}"
    base = conninfo_to_dict(POSTGRES_DSN)
    admin_dsn = make_conninfo(**{**base, "dbname": db})
    app_dsn = make_conninfo(**{**base, "dbname": db, "user": role, "password": pw})
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as c:
        c.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{pw}'")
        c.execute(f"CREATE DATABASE {db} OWNER {role}")
    try:
        with psycopg.connect(app_dsn, autocommit=True) as c:
            apply_all_schemas(c)
            rls.ensure_schema(c)
        yield admin_dsn, app_dsn, role
    finally:
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as c:
            c.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
            c.execute(f"DROP ROLE IF EXISTS {role}")


_HELPERS = tuple(rls.TENANT_FUNCTIONS) + tuple(getattr(rls, "BUMP_FUNCTIONS", ()))


def test_setup_roles_leaves_the_helpers_to_the_app_role_and_closed_to_public(monkeypatch):
    import psycopg
    from context_compiler import cli
    monkeypatch.delenv("CC_ADMIN_DSN", raising=False)
    with _app_role_database() as (admin_dsn, app_dsn, role):
        assert cli.db_setup_roles(admin_dsn, role, None, out=lambda *_: None) == 0
        with psycopg.connect(admin_dsn, autocommit=True) as c:
            rows = c.execute("""SELECT p.proname, pg_get_userbyid(p.proowner), p.proacl IS NOT NULL,
                                       EXISTS (SELECT 1 FROM aclexplode(p.proacl) a WHERE a.grantee = 0),
                                       has_function_privilege(%s, p.oid, 'EXECUTE'), p.proconfig
                                FROM pg_proc p WHERE p.proname = ANY(%s)""", (rls.TENANT_ROLE, list(_HELPERS))).fetchall()
            assert {r[0] for r in rows} == set(_HELPERS)
            for name, owner, has_acl, public, tenant_exec, config in rows:
                assert owner == role, name
                assert has_acl and not public, f"{name}: PUBLIC may execute it"
                assert tenant_exec, name
                if rls.TENANT_FUNCTIONS.get(name, (0, 0, True))[2]:
                    assert config == ["search_path=pg_catalog, public"], (name, config)
            assert c.execute("SELECT proconfig FROM pg_proc WHERE proname = 'cc_notify_snapshot'").fetchone()[0] ==                 ["search_path=pg_catalog, public"]
            c.execute("COMMENT ON FUNCTION cc_tenant_workspaces() IS 'stale'")  # the next start must re-apply
        from context_compiler.dashboard import server
        db = server._DashboardDB(app_dsn)
        try:
            db.use_tenant_role()  # as the app role (no superuser): re-applies, comment included
            assert db.rls_status["tenant_role"] is True
        finally:
            db._pool.close()
        with psycopg.connect(app_dsn, autocommit=True) as c:
            assert rls.ensure_roles(c)["applied"] is False
        with psycopg.connect(app_dsn) as c:  # the helpers read run families as the app role, past R2's policy
            for table in ("cc_organizations", "cc_workspaces", "cc_runs", "cc_run_workspaces"):
                _row(c, table, "a", 0, base=True)
            kid = uuid.uuid4()
            _row(c, "cc_runs", "a", 1, run_id=kid, parent_run_id=_ids("a")["run_id"])
            c.execute("SELECT set_config('app.workspace_ids', %s, true), set_config('app.org_ids', %s, true)",
                      (WS_OF["a"], ORG_OF["a"]))
            c.execute(f"SET ROLE {rls.TENANT_ROLE}")
            assert {r[0] for r in c.execute("SELECT run_id FROM cc_runs")} == {_ids("a")["run_id"], kid}
            assert c.execute("SELECT current_setting('app.workspace_ids')").fetchone()[0] == WS_OF["a"]  # put back
            c.rollback()


def test_concurrent_setups_are_serialised_and_a_lock_timeout_says_retry(world):
    import psycopg
    with psycopg.connect(world["dsn"], autocommit=True) as c, \
            psycopg.connect(world["dsn"], autocommit=True) as other:
        c.execute("COMMENT ON FUNCTION cc_tenant_workspaces() IS 'stale'")  # an apply is needed
        other.execute("BEGIN")
        other.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (rls.SETUP_LOCK,))  # another start applying
        with pytest.raises(rls.RoleSetupError) as err:
            rls.ensure_roles(c, lock_timeout_s=1)
        assert "retry" in str(err.value) and "setup-roles" not in str(err.value)
        other.execute("ROLLBACK")
        assert rls.ensure_roles(c)["applied"] is True
        assert rls.ensure_roles(c)["applied"] is False


def test_every_setup_failure_is_a_role_setup_error(world, monkeypatch):
    import psycopg
    with psycopg.connect(world["dsn"], autocommit=True) as c:
        c.execute("COMMENT ON FUNCTION cc_tenant_workspaces() IS 'stale'")
        monkeypatch.setattr(rls, "_grant_sql", lambda t, s: "GRANT NONSENSE")
        with pytest.raises(rls.RoleSetupError, match="SyntaxError") as err:
            rls.ensure_roles(c)
        assert "setup-roles" not in str(err.value)
        monkeypatch.undo()
        assert rls.ensure_roles(c)["applied"] is True


def test_setup_roles_uses_the_app_schema_not_the_admin_session_one(monkeypatch):
    """An admin whose own search_path starts elsewhere still applies everything in the app's schema."""
    import psycopg
    from context_compiler import cli
    with _app_role_database() as (admin_dsn, app_dsn, role):
        with psycopg.connect(admin_dsn, autocommit=True) as c:
            c.execute("CREATE SCHEMA cc_admin_own")  # the admin session's search_path starts here (options below)
        lines = []
        dsn = admin_dsn + " options='-c search_path=cc_admin_own,public'"
        assert cli.db_setup_roles(dsn, role, None, out=lines.append) == 0, lines
        with psycopg.connect(admin_dsn, autocommit=True) as c:
            assert c.execute("SELECT n.nspname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                             "WHERE p.proname = 'cc_tenant_workspaces'").fetchall() == [("public",)]
            assert c.execute("SELECT has_schema_privilege(%s, 'public', 'USAGE')", (rls.TENANT_ROLE,)).fetchone()[0]
        monkeypatch.setenv("CC_ADMIN_DSN", dsn)
        assert cli.main(["db", "setup-roles", "--app-role", role]) == 0


# --- run families and unattributed rows (Task 9b: Account › Cost sees every row of the org) -------------------------

def _row(c, table, tag, k, *, base=False, **links):
    values = {**row_values(c, table, tag, k), **links}
    row = c.execute(insert_sql(table, values, on_conflict=base), values).fetchone()
    return row[0] if row else None


def test_a_subagent_row_is_its_root_runs_and_unattributed_rows_are_the_default_orgs():
    """A subagent run has no cc_run_workspaces row: it belongs to its root run's workspace (cost_store, spec 7.2), for
    the workspace and its org-wide sessions. A run family without a workspace row (and its spans) is ws_default's
    (spec 4.3, as the Runs list and cost_store count it): ws_default and the default org see it, no other workspace.
    Rows linked to no workspace at all (no run, an unknown run) are seen by an org-wide session over the default org
    only; a workspace session never sees them, and the default org's session never sees another workspace's family."""
    import psycopg
    from context_compiler import catalog, workspace_store
    assert rls._ORG_DEFAULT == catalog.ORG_DEFAULT and rls._WS_DEFAULT == workspace_store.WS_DEFAULT
    with scratch_dsn("cc_rls2fam") as dsn, psycopg.connect(dsn) as c:
        apply_all_schemas(c)
        rls.ensure_schema(c)
        rls.ensure_roles(c)
        for tag in TAGS:
            for table in ("cc_organizations", "cc_workspaces", "cc_runs", "cc_run_workspaces", "cc_spans"):
                _row(c, table, tag, 0, base=True)
        kid_of = {t: uuid.uuid4() for t in ("a", "c")}
        req = {t: uuid.uuid4() for t in ("a", "c")}  # a relay mark (G15) of a gateway no org registered
        rows = {}  # name -> (table, ctid)
        for tag, kid in kid_of.items():
            _row(c, "cc_runs", tag, 1, run_id=kid, parent_run_id=_ids(tag)["run_id"])
            span = uuid.uuid4()
            _row(c, "cc_spans", tag, 1, span_id=span, run_id=kid)
            rows[f"kid_usage_{tag}"] = ("cc_llm_usage", _row(c, "cc_llm_usage", tag, 1, run_id=kid, span_id=None,
                                                             request_id=req[tag]))
            _row(c, "cc_request_gateways", tag, 1, request_id=str(req[tag]), gateway_id="gw_unregistered",
                 relay_of="x")
            rows[f"kid_span_usage_{tag}"] = ("cc_llm_usage", _row(c, "cc_llm_usage", tag, 2, run_id=None,
                                                                  span_id=span))
            rows[f"kid_note_{tag}"] = ("cc_annotations", _row(c, "cc_annotations", tag, 1, span_id=span))
        loose = uuid.uuid4()  # a run family with no cc_run_workspaces row (ws_default in cost_store)
        _row(c, "cc_runs", "b", 2, run_id=loose)
        loose_span = uuid.uuid4()
        _row(c, "cc_spans", "b", 2, span_id=loose_span, run_id=loose)
        loose_kid = uuid.uuid4()  # its subagent: ws_default's too
        _row(c, "cc_runs", "b", 3, run_id=loose_kid, parent_run_id=loose)
        unattributed = {
            "no_run": _row(c, "cc_llm_usage", "b", 3, run_id=None, span_id=None),
            "unknown_run": _row(c, "cc_llm_usage", "b", 4, run_id=uuid.uuid4(), span_id=None)}
        default_ws = {
            "loose_run": _row(c, "cc_llm_usage", "b", 5, run_id=loose, span_id=None),
            "loose_span": _row(c, "cc_llm_usage", "b", 6, run_id=None, span_id=loose_span),
            "loose_kid": _row(c, "cc_llm_usage", "b", 7, run_id=loose_kid, span_id=None)}
        loose_note = _row(c, "cc_annotations", "b", 2, span_id=loose_span)

        def seen(ws, orgs):
            c.execute("SELECT set_config('app.workspace_ids', %s, true), set_config('app.org_ids', %s, true)",
                      (ws, orgs))
            c.execute(f"SET ROLE {rls.TENANT_ROLE}")
            try:
                usage = {r[0] for r in c.execute("SELECT ctid::text FROM cc_llm_usage")}
                runs = {r[0] for r in c.execute("SELECT run_id FROM cc_runs")}
                notes = {r[0] for r in c.execute("SELECT ctid::text FROM cc_annotations")}
                relays = {r[0] for r in c.execute("SELECT request_id FROM cc_request_gateways")}
            finally:
                c.execute("RESET ROLE")
            seen.relays = relays
            return usage, runs, notes

        fam = {t: {rows[f"kid_usage_{t}"][1], rows[f"kid_span_usage_{t}"][1]} for t in kid_of}
        un = set(unattributed.values())
        dws = set(default_ws.values())
        for ws, orgs, own in ((WS_OF["a"], ORG_OF["a"], "a"), (rls.ORG_SCOPE, ORG_OF["a"], "a"),
                              (WS_OF["c"], ORG_OF["c"], "c"), (rls.ORG_SCOPE, ORG_OF["c"], "c")):
            usage, runs, notes = seen(ws, orgs)
            assert fam[own] <= usage and kid_of[own] in runs and rows[f"kid_note_{own}"][1] in notes, (ws, orgs)
            other = "c" if own == "a" else "a"
            assert not usage & (fam[other] | un | dws) and kid_of[other] not in runs and loose not in runs, (ws, orgs)
            assert loose_note not in notes and rows[f"kid_note_{other}"][1] not in notes
            assert str(req[own]) in seen.relays and str(req[other]) not in seen.relays, "a relay mark: its request's"
        usage, runs, notes = seen(WS_OF["b"], ORG_OF["b"])  # a workspace session: never the unattributed rows
        assert not usage & (un | dws | fam["a"] | fam["c"]) and loose not in runs and loose_note not in notes
        assert not seen.relays & {str(r) for r in req.values()}
        usage, runs, notes = seen(rls._WS_DEFAULT, catalog.ORG_DEFAULT)  # ws_default: its families, nothing else
        assert dws <= usage and not usage & (un | fam["a"] | fam["c"]), "ws_default holds the families with no row"
        assert {loose, loose_kid} <= runs and not runs & set(kid_of.values()) and loose_note in notes
        usage, runs, notes = seen(rls.ORG_SCOPE, catalog.ORG_DEFAULT)  # the default org: unattributed, nothing else
        assert un | dws <= usage and not usage & (fam["a"] | fam["c"])
        assert loose in runs and not runs & set(kid_of.values()) and loose_note in notes
        assert not notes & {rows["kid_note_a"][1], rows["kid_note_c"][1]}
        # writes follow the same check: an unattributed usage row only from the default org's org-wide session
        c.execute("SELECT set_config('app.workspace_ids', %s, true), set_config('app.org_ids', %s, true)",
                  (rls.ORG_SCOPE, catalog.ORG_DEFAULT))
        c.execute(f"SET ROLE {rls.TENANT_ROLE}")
        with c.transaction():
            _row(c, "cc_llm_usage", "b", 8, run_id=None, span_id=None)
        with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
            _row(c, "cc_llm_usage", "b", 9, run_id=kid_of["a"], span_id=None)
        c.execute("RESET ROLE")
        c.execute("SELECT set_config('app.workspace_ids', %s, true), set_config('app.org_ids', %s, true)",
                  (WS_OF["a"], ORG_OF["a"]))
        c.execute(f"SET ROLE {rls.TENANT_ROLE}")
        with c.transaction():
            _row(c, "cc_llm_usage", "a", 10, run_id=kid_of["a"], span_id=None)
        with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
            _row(c, "cc_llm_usage", "a", 11, run_id=None, span_id=None)
        c.execute("RESET ROLE")
        c.rollback()


def test_a_runless_guard_event_is_its_recorded_requests_workspace():
    """An OpenAI-path budget event has no run: its workspace is its request's cc_guard_event_workspaces row (the Guard
    view's rule). That workspace and its org's org-wide session see it and may write it; no other workspace, not the
    default org's org-wide session for another org's event; one with no recorded request is unattributed (only the
    default org's org-wide session)."""
    import psycopg
    from context_compiler import catalog
    with scratch_dsn("cc_rls2guard") as dsn, psycopg.connect(dsn) as c:
        apply_all_schemas(c)
        rls.ensure_schema(c)
        rls.ensure_roles(c)
        for tag in TAGS:
            for table in ("cc_organizations", "cc_workspaces"):
                _row(c, table, tag, 0, base=True)
        req = {t: uuid.uuid4() for t in TAGS}
        ev = {}
        for tag in TAGS:
            c.execute("INSERT INTO cc_guard_event_workspaces (request_id, workspace_id) VALUES (%s, %s)",
                      (req[tag], WS_OF[tag]))
            ev[tag] = _row(c, "cc_guard_events", tag, 1, run_id=None, request_id=req[tag])
        ev["none"] = _row(c, "cc_guard_events", "b", 2, run_id=None, request_id=uuid.uuid4())
        ev["no_request"] = _row(c, "cc_guard_events", "b", 3, run_id=None, request_id=None)

        def seen(ws, orgs):
            c.execute("SELECT set_config('app.workspace_ids', %s, true), set_config('app.org_ids', %s, true)",
                      (ws, orgs))
            c.execute(f"SET ROLE {rls.TENANT_ROLE}")
            try:
                return {r[0] for r in c.execute("SELECT ctid::text FROM cc_guard_events")}
            finally:
                c.execute("RESET ROLE")

        un = {ev["none"], ev["no_request"]}
        for tag in TAGS:
            assert seen(WS_OF[tag], ORG_OF[tag]) == {ev[tag]}, tag
        assert seen(rls.ORG_SCOPE, ORG_OF["a"]) == {ev["a"], ev["b"]}
        assert seen(rls.ORG_SCOPE, ORG_OF["c"]) == {ev["c"]}
        assert seen(rls._WS_DEFAULT, catalog.ORG_DEFAULT) == set()
        assert seen(rls.ORG_SCOPE, catalog.ORG_DEFAULT) == un, "another org's recorded event is never unattributed"
        c.execute("SELECT set_config('app.workspace_ids', %s, true), set_config('app.org_ids', %s, true)",
                  (WS_OF["a"], ORG_OF["a"]))
        c.execute(f"SET ROLE {rls.TENANT_ROLE}")
        with c.transaction():
            _row(c, "cc_guard_events", "a", 4, run_id=None, request_id=req["a"])
        with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
            _row(c, "cc_guard_events", "a", 5, run_id=None, request_id=req["b"])
        c.execute("RESET ROLE")
        c.rollback()


def test_setup_roles_warns_when_the_app_role_does_not_own_the_tables(monkeypatch):
    """The tenant helpers are owned by the app role, so it must own the tables too: a table owned by someone else
    gets a warning naming the role and the count (the exit code stays 0), and none once the role owns it."""
    import psycopg
    from context_compiler import cli
    monkeypatch.delenv("CC_ADMIN_DSN", raising=False)
    with _app_role_database() as (admin_dsn, app_dsn, role):
        lines = []
        assert cli.db_setup_roles(admin_dsn, role, None, out=lines.append) == 0
        assert not [x for x in lines if x.startswith("Warning:")], lines
        with psycopg.connect(admin_dsn, autocommit=True) as c:
            c.execute("ALTER TABLE cc_audit_log OWNER TO CURRENT_USER")
        lines.clear()
        assert cli.db_setup_roles(admin_dsn, role, None, out=lines.append) == 0
        warn = [x for x in lines if x.startswith("Warning:")]
        assert len(warn) == 1 and role in warn[0] and "1 cc_ table(s)" in warn[0] and "cc_audit_log" in warn[0], lines
        with psycopg.connect(admin_dsn, autocommit=True) as c:
            c.execute(f'ALTER TABLE cc_audit_log OWNER TO "{role}"')
        lines.clear()
        assert cli.db_setup_roles(admin_dsn, role, None, out=lines.append) == 0
        assert not [x for x in lines if x.startswith("Warning:")], lines


def test_a_gateway_request_without_a_usage_row_is_only_the_org_wide_sessions():
    """A `cc_request_gateways` row with no usage row (written while the database was cut) has no workspace: only an
    org-wide session of the gateway's org sees it, never a workspace session (scale-out OPEN 1, demo gate G2). A row
    whose usage row is workspace A's is A's and the org-wide session's, not B's. Another org sees neither."""
    import psycopg
    with scratch_dsn("cc_rls2gwreq") as dsn, psycopg.connect(dsn) as c:
        apply_all_schemas(c)
        rls.ensure_schema(c)
        rls.ensure_roles(c)
        for tag in TAGS:
            for table in ("cc_organizations", "cc_workspaces", "cc_runs", "cc_run_workspaces", "cc_gateways"):
                _row(c, table, tag, 0, base=True)
        orphan, owned = uuid.uuid4(), uuid.uuid4()
        _row(c, "cc_request_gateways", "a", 1, request_id=str(orphan), gateway_id=_ids("a")["gateway_id"])
        _row(c, "cc_request_gateways", "a", 2, request_id=str(owned), gateway_id=_ids("a")["gateway_id"])
        _row(c, "cc_llm_usage", "a", 1, run_id=_ids("a")["run_id"], span_id=None, request_id=owned)

        def seen(ws, orgs):
            c.execute("SELECT set_config('app.workspace_ids', %s, true), set_config('app.org_ids', %s, true)",
                      (ws, orgs))
            c.execute(f"SET ROLE {rls.TENANT_ROLE}")
            try:
                return {r[0] for r in c.execute("SELECT request_id FROM cc_request_gateways")}
            finally:
                c.execute("RESET ROLE")

        assert seen(WS_OF["a"], ORG_OF["a"]) == {str(owned)}, "A: its own request only, not the orphan"
        assert seen(WS_OF["b"], ORG_OF["b"]) == set(), "B: neither (foreign)"
        assert seen(rls.ORG_SCOPE, ORG_OF["a"]) == {str(orphan), str(owned)}, "the org-wide session: both"
        assert seen(WS_OF["c"], ORG_OF["c"]) == set() and seen(rls.ORG_SCOPE, ORG_OF["c"]) == set(), "another org"


# --- the audit log is per org (cc_audit_log, shape audit_org) ----------------------------------------------------------

def test_audit_rows_carry_the_callers_org_and_each_org_reads_only_its_own(world):
    import psycopg
    with psycopg.connect(world["dsn"], autocommit=True) as c:
        c.execute("DELETE FROM cc_audit_log WHERE action LIKE 'orgt_%%'")
        c.execute("INSERT INTO cc_audit_log (action, actor) VALUES ('orgt_old', 'x')")  # no org: like a pre-migration row
    with tenant(world, rls.ORG_SCOPE, "org_t1") as c:
        c.execute("INSERT INTO cc_audit_log (action, actor) VALUES ('orgt_1', 'x')")
        assert c.execute("SELECT org_id FROM cc_audit_log WHERE action = 'orgt_1'").fetchone()[0] == "org_t1"
        with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
            c.execute("DELETE FROM cc_audit_log")
        with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
            c.execute("UPDATE cc_audit_log SET actor = 'y'")
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level"), c.transaction():  # other org
            c.execute("INSERT INTO cc_audit_log (action, actor, org_id) VALUES ('orgt_x', 'x', 'org_t2')")
        c.commit()
    with tenant(world, rls.ORG_SCOPE, "org_t2") as c:
        c.execute("INSERT INTO cc_audit_log (action, actor) VALUES ('orgt_2', 'x')")
        c.commit()
    with tenant(world, rls.ORG_SCOPE, "org_t1") as c:
        seen = {r[0] for r in c.execute("SELECT action FROM cc_audit_log WHERE action LIKE 'orgt_%%'").fetchall()}
    assert seen == {"orgt_1"}  # not org 2's row, not the row with no org
    with tenant(world, rls.ORG_SCOPE, "org_t2") as c:
        assert {r[0] for r in c.execute("SELECT action FROM cc_audit_log WHERE action LIKE 'orgt_%%'")} == {"orgt_2"}
    with tenant(world, rls.ORG_SCOPE, rls._ORG_DEFAULT) as c:  # the platform operator's org sees all, even a NULL org
        assert {"orgt_old", "orgt_1", "orgt_2"} <= {r[0] for r in c.execute(
            "SELECT action FROM cc_audit_log WHERE action LIKE 'orgt_%%'")}
    with tenant(world) as c:  # nothing set: nothing visible
        assert c.execute("SELECT count(*) FROM cc_audit_log").fetchone()[0] == 0


def test_audit_org_filter_is_none_for_local_and_default_org_and_the_org_list_otherwise():
    assert rls.audit_org_filter(None) is None
    assert rls.audit_org_filter({"mode": "local"}) is None
    admin = {"mode": "shared", "org_wide": True, "principal": {"role": "admin"}}
    assert rls.audit_org_filter(admin) is None  # org_default admin: platform operator


# --- content privacy settings (cc_privacy_settings, shape privacy_scope) -----------------------------------------------

def test_a_workspace_tenant_cannot_touch_another_workspaces_or_the_orgs_privacy_row(world):
    import psycopg
    a, b = WS_OF["a"], WS_OF["b"]
    with psycopg.connect(world["dsn"], autocommit=True) as c:  # the login role: the system connection
        c.execute("DELETE FROM cc_privacy_settings WHERE scope IN ('org', %s, %s)", (a, b))
        c.execute("INSERT INTO cc_privacy_settings (scope, mode) VALUES ('org', 'encrypted'), (%s, 'sealed'), (%s, 'sealed')",
                  (a, b))
    with tenant(world, a) as c:
        assert {r[0] for r in c.execute("SELECT scope FROM cc_privacy_settings WHERE scope IN ('org', %s, %s)",
                                        (a, b))} == {"org", a}  # the floor and its own row, not b's override
        # the floor is visible but not writable: an UPDATE / DELETE finds no writable row (USING filters, no error)
        assert c.execute("UPDATE cc_privacy_settings SET mode = 'standard' WHERE scope = 'org'").rowcount == 0
        assert c.execute("DELETE FROM cc_privacy_settings WHERE scope = 'org'").rowcount == 0
        for stmt, args in (
                ("INSERT INTO cc_privacy_settings (scope, mode) VALUES ('org', 'standard') ON CONFLICT (scope) "
                 "DO UPDATE SET mode = 'standard'", ()),
                ("UPDATE cc_privacy_settings SET scope = 'org' WHERE scope = %s", (a,)),
                ("INSERT INTO cc_privacy_settings (scope, mode) VALUES (%s, 'standard')", (b,))):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
                c.execute(stmt, args)
        # an UPDATE / DELETE of rows it cannot see touches nothing
        assert c.execute("UPDATE cc_privacy_settings SET mode = 'standard' WHERE scope = %s", (b,)).rowcount == 0
        assert c.execute("DELETE FROM cc_privacy_settings WHERE scope = %s", (b,)).rowcount == 0
        assert c.execute("UPDATE cc_privacy_settings SET mode = 'encrypted' WHERE scope = %s", (a,)).rowcount == 1  # its own
        c.commit()
    with tenant(world, rls.ORG_SCOPE, "org_t1") as c:  # an org-wide session of a non-default org: not the floor either
        assert c.execute("UPDATE cc_privacy_settings SET mode = 'standard' WHERE scope = 'org'").rowcount == 0
    with tenant(world, rls.ORG_SCOPE, rls._ORG_DEFAULT) as c:  # the platform operator's account session sets the floor
        assert c.execute("UPDATE cc_privacy_settings SET mode = 'sealed' WHERE scope = 'org'").rowcount == 1
    with tenant(world) as c:  # nothing set: nothing visible, nothing writable
        assert c.execute("SELECT count(*) FROM cc_privacy_settings").fetchone()[0] == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
            c.execute("INSERT INTO cc_privacy_settings (scope, mode) VALUES ('org', 'standard')")
    with psycopg.connect(world["dsn"]) as c:  # the system connection still sees and writes everything
        assert {r[0]: r[1] for r in c.execute("SELECT scope, mode FROM cc_privacy_settings WHERE scope IN ('org', %s, %s)",
                                               (a, b))} == {"org": "encrypted", a: "encrypted", b: "sealed"}  # the floor kept (the operator's update rolled back)


# --- key management (cc_org_keys, shape org) ----------------------------------------------------------------------------

def test_an_org_sees_and_writes_only_its_own_key_row(world):
    import psycopg
    with psycopg.connect(world["dsn"], autocommit=True) as c:  # the system connection
        c.execute("DELETE FROM cc_org_keys WHERE org_id IN ('org_t1', 'org_t2')")
        c.execute("INSERT INTO cc_org_keys (org_id, provider, key_ref) VALUES ('org_t1', 'aws', 'arn:aws:kms:x:1:key/a'), "
                  "('org_t2', 'gcp', 'projects/p/locations/l/keyRings/r/cryptoKeys/k')")
    with tenant(world, "ws_ta", "org_t1") as c:
        assert [r[0] for r in c.execute("SELECT org_id FROM cc_org_keys")] == ["org_t1"]
        assert c.execute("UPDATE cc_org_keys SET status = 'disabled' WHERE org_id = 'org_t2'").rowcount == 0
        assert c.execute("DELETE FROM cc_org_keys WHERE org_id = 'org_t2'").rowcount == 0
        for stmt in ("INSERT INTO cc_org_keys (org_id, provider, key_ref) VALUES ('org_t2', 'aws', 'x')",
                     "UPDATE cc_org_keys SET org_id = 'org_t2' WHERE org_id = 'org_t1'"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
                c.execute(stmt)
        assert c.execute("UPDATE cc_org_keys SET status = 'disabled' WHERE org_id = 'org_t1'").rowcount == 1
    with tenant(world) as c:  # no scope: nothing visible
        assert c.execute("SELECT count(*) FROM cc_org_keys").fetchone()[0] == 0
    with psycopg.connect(world["dsn"]) as c:
        assert c.execute("SELECT count(*) FROM cc_org_keys WHERE org_id IN ('org_t1', 'org_t2')").fetchone()[0] == 2


def test_a_workspace_scoped_session_reads_the_install_wide_feature_switch_through_the_system_connection(world):
    """cc_feature_switches holds one install-wide row (workspace_id ''); a workspace-scoped tenant session must not
    see 'no row' (which would show a tripped feature as on): the table is platform, so the tenant role is refused
    and the dashboard reads and re-enables it on the system connection."""
    import psycopg
    from unittest import mock
    from context_compiler import quality_monitor as qm
    from context_compiler.dashboard import scope as dscope
    with psycopg.connect(world["dsn"], autocommit=True) as c:
        c.execute("DELETE FROM cc_feature_switches")
        c.execute("INSERT INTO cc_feature_switches (feature, workspace_id, state, reason, tripped_at) "
                  "VALUES ('stale_truncate', '', 'tripped', 'rework_worse', NOW())")
    with tenant(world, WS_OF["a"], ORG_OF["a"]) as c:  # a non-superuser tenant session: no direct read at all
        assert c.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0] is False
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("SELECT state FROM cc_feature_switches").fetchall()
    db = _db(world)
    try:
        db.use_tenant_role()
        token = dscope._scope.set(_shared_scope())
        try:
            with mock.patch("context_compiler.catalog.workspaces", return_value=[{"id": WS_OF["a"]}]):
                with db._pool.connection() as c, db.quality_switch_connection() as sc:
                    assert c.execute("SELECT current_user").fetchone()[0] == rls.TENANT_ROLE
                    v = qm.view(c, "stale_truncate", "on", WS_OF["a"], 24.0, switch_conn=sc)
                    assert v["state"] == "tripped" and v["trip"]["reason"] == "rework_worse"
                    c.rollback()
                with db.quality_switch_connection() as sc:  # the admin re-enable writes through the same path
                    assert qm.reenable(sc, "stale_truncate", "admin") is True
                    sc.commit()
        finally:
            dscope._scope.reset(token)
    finally:
        db._pool.close()
    with psycopg.connect(world["dsn"], autocommit=True) as c:
        assert c.execute("SELECT state FROM cc_feature_switches").fetchone()[0] == "active"


# --- admin feature switches (E3): the scope ladder over narrowings and requests ----------------------------------------

def test_feature_state_follows_the_scope_ladder_and_never_leaks(world):
    """System rows are every tenant's; an org's rows are its workspaces'; a workspace's rows are that workspace's: A (org 1)
    sees system, org 1 and its own, never B's workspace row (same org) or anything of org 2; nothing set sees only the system rows; a write
    for another scope is refused by the policy's check."""
    import psycopg
    ids = {t: _ids(t) for t in TAGS}
    with psycopg.connect(world["dsn"], autocommit=True) as c:
        c.execute("DELETE FROM cc_feature_state")
        for rid, fid, kind, sid, org, ws in (
                ("fs_sys", "judges_rules", "system", "", "", None),
                ("fs_org1", "quality_monitor", "org", ORG_OF["a"], ORG_OF["a"], None),
                ("fs_org2", "quality_monitor", "org", ORG_OF["c"], ORG_OF["c"], None),
                ("fs_wsa", "incident_detector", "workspace", WS_OF["a"], ORG_OF["a"], WS_OF["a"]),
                ("fs_wsb", "incident_detector", "workspace", WS_OF["b"], ORG_OF["b"], WS_OF["b"]),
                ("fs_wsc", "incident_detector", "workspace", WS_OF["c"], ORG_OF["c"], WS_OF["c"])):
            c.execute("INSERT INTO cc_feature_state (request_id, feature_id, scope_kind, scope_id, org_id, workspace_id, desired, state) "
                      "VALUES (%s,%s,%s,%s,%s,%s,'off','active')", (rid, fid, kind, sid, org, ws))
    def seen(ws, org):
        with tenant(world, ws, org) as t:
            return {r[0] for r in t.execute("SELECT request_id FROM cc_feature_state").fetchall()}
    assert seen(WS_OF["a"], ORG_OF["a"]) == {"fs_sys", "fs_org1", "fs_wsa"}
    assert seen(WS_OF["b"], ORG_OF["b"]) == {"fs_sys", "fs_org1", "fs_wsb"}
    assert seen(WS_OF["c"], ORG_OF["c"]) == {"fs_sys", "fs_org2", "fs_wsc"}
    assert seen(WS_OF["a"] + "," + WS_OF["b"], ORG_OF["a"]) == {"fs_sys", "fs_org1", "fs_wsa", "fs_wsb"}
    with tenant(world) as t:
        assert {r[0] for r in t.execute("SELECT request_id FROM cc_feature_state").fetchall()} == {"fs_sys"}, "only the install's own rows"
    with tenant(world, WS_OF["a"], ORG_OF["a"]) as t:
        with pytest.raises(psycopg.errors.InsufficientPrivilege), t.transaction():
            t.execute("INSERT INTO cc_feature_state (request_id, feature_id, scope_kind, scope_id, org_id, workspace_id, desired, state) "
                      "VALUES ('fs_evil','quality_monitor','workspace',%s,%s,%s,'off','active')", (WS_OF["c"], ORG_OF["c"], WS_OF["c"]))


# --- extensions (E10): installs and per-scope enablement on the scope ladder ---------------------------------------------

def test_extension_state_follows_the_scope_ladder_and_never_leaks(world):
    """Install rows are system-level (every tenant may read what is installed); an enablement row is visible to the scope it names:
    the install, that org's workspaces, or that workspace only. A write for another scope is refused by the policy's check."""
    import psycopg
    with psycopg.connect(world["dsn"], autocommit=True) as c:
        c.execute("DELETE FROM cc_extension_state")
        c.execute("DELETE FROM cc_extensions")
        c.execute("INSERT INTO cc_extensions (extension_id, version, name, kind, scope_kind, scope_id) VALUES ('acme.sys', '1.0.0', 'Sys', 'pack', 'system', '')")
        for sid, kind, scope, org, ws in (
                ("es_sys", "system", "", "", None),
                ("es_org1", "org", ORG_OF["a"], ORG_OF["a"], None),
                ("es_org2", "org", ORG_OF["c"], ORG_OF["c"], None),
                ("es_wsa", "workspace", WS_OF["a"], ORG_OF["a"], WS_OF["a"]),
                ("es_wsb", "workspace", WS_OF["b"], ORG_OF["b"], WS_OF["b"]),
                ("es_wsc", "workspace", WS_OF["c"], ORG_OF["c"], WS_OF["c"])):
            c.execute("INSERT INTO cc_extension_state (state_id, extension_id, scope_kind, scope_id, org_id, workspace_id, state) "
                      "VALUES (%s,'acme.sys',%s,%s,%s,%s,'enabled')", (sid, kind, scope, org, ws))
    def seen(ws, org):
        with tenant(world, ws, org) as t:
            return {r[0] for r in t.execute("SELECT state_id FROM cc_extension_state").fetchall()}
    assert seen(WS_OF["a"], ORG_OF["a"]) == {"es_sys", "es_org1", "es_wsa"}
    assert seen(WS_OF["b"], ORG_OF["b"]) == {"es_sys", "es_org1", "es_wsb"}
    assert seen(WS_OF["c"], ORG_OF["c"]) == {"es_sys", "es_org2", "es_wsc"}
    with tenant(world) as t:
        assert {r[0] for r in t.execute("SELECT state_id FROM cc_extension_state").fetchall()} == {"es_sys"}, "only the install's own rows"
        assert t.execute("SELECT count(*) FROM cc_extensions").fetchone()[0] == 1, "what is installed is readable"
    with tenant(world, WS_OF["a"], ORG_OF["a"]) as t:
        with pytest.raises(psycopg.errors.InsufficientPrivilege), t.transaction():
            t.execute("INSERT INTO cc_extension_state (state_id, extension_id, scope_kind, scope_id, org_id, workspace_id, state) "
                      "VALUES ('es_bad','acme.sys','workspace',%s,%s,%s,'enabled')", (WS_OF["c"], ORG_OF["c"], WS_OF["c"]))
