"""Row-level security (rls.py) on every scoped table, against a scratch Postgres database (never ccdb).

CC_TEST_POSTGRES_DSN's user is typically a superuser (CI's is), and a superuser always bypasses RLS regardless of
FORCE ROW LEVEL SECURITY — so every test here does the real check as a plain, non-superuser role (SET ROLE within
the scratch connection), the only way to prove the policy actually restricts anything rather than silently no-op'ing
under a bypass-everything connection."""
from __future__ import annotations

import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store, project_store, rls

pytestmark = requires_postgres

ROLE = "cc_rls_test_role"


@pytest.fixture
def conn():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_rls") as dsn, psycopg.connect(dsn, autocommit=True) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        rls.ensure_schema(c)
        c.test_dsn = dsn  # a second real connection to the same scratch db, for lock-contention tests
        c.execute(f"DROP ROLE IF EXISTS {ROLE}")
        c.execute(f"CREATE ROLE {ROLE} NOLOGIN")
        c.execute(f"GRANT ALL ON ALL TABLES IN SCHEMA public TO {ROLE}")
        try:
            yield c
        finally:
            c.execute("RESET ROLE")
            c.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {ROLE}")
            c.execute(f"DROP ROLE IF EXISTS {ROLE}")


def _run_and_span(c, workspace_id=None):
    run_id = str(uuid.uuid4())
    span_id = str(uuid.uuid4())
    c.execute("INSERT INTO cc_runs (run_id, title) VALUES (%s, %s)", (run_id, "t"))
    c.execute("INSERT INTO cc_spans (span_id, agent_id, start_time, run_id) VALUES (%s, 'a', NOW(), %s)",
              (span_id, run_id))
    if workspace_id is not None:
        c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                  (workspace_id, "org_default", workspace_id))
        c.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id) VALUES (%s, %s)", (run_id, workspace_id))
    return run_id, span_id


def _workspace(c, workspace_id):
    c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
              (workspace_id, "org_default", workspace_id))


def _principal(c, principal_id):
    c.execute("INSERT INTO cc_principals (principal_id, kind) VALUES (%s, 'user') ON CONFLICT DO NOTHING",
              (principal_id,))


def _team_project(c, workspace_id):
    """A team project in this workspace with one member and one bound catalog (so every project table has a row)."""
    _workspace(c, workspace_id)
    _principal(c, f"user_{workspace_id}")
    cat = f"cat_{workspace_id}"
    c.execute("INSERT INTO cc_catalogs (catalog_id, org_id, name) VALUES (%s, 'org_default', %s) "
              "ON CONFLICT DO NOTHING", (cat, cat))
    c.execute("INSERT INTO cc_workspace_bindings (workspace_id, catalog_id, bound_by) VALUES (%s, %s, 'test') "
              "ON CONFLICT DO NOTHING", (workspace_id, cat))
    return project_store.create_project(c, workspace_id, f"proj_{workspace_id}", [f"user_{workspace_id}"], [cat],
                                        "test")


#: The data-modifying CTEs of one application (and the service principal it needs) in the workspace `%(workspace_id)s`.
_APP_CTES = (
    "p AS (INSERT INTO cc_principals (principal_id, kind, display_name, created_by) "
    "VALUES ('sp_' || %(workspace_id)s, 'service_principal', 'a', 'test')), "
    "a AS (INSERT INTO cc_applications (application_id, workspace_id, principal_id, name, environment, "
    "client_profile, created_by) VALUES ('app_' || %(workspace_id)s, %(workspace_id)s, "
    "'sp_' || %(workspace_id)s, 'a', 'production', 'codex', 'test'))")


def _direct_rows(table):
    """(insert_sql, pk_column) for each DIRECT_TABLES member: workspace_id is a plain column, so each insert just
    needs its own-table-specific required columns plus a %(workspace_id)s placeholder."""
    specs = {
        "cc_workspace_budgets": (
            "INSERT INTO cc_workspace_budgets (workspace_id, limit_usd) VALUES (%(workspace_id)s, 10)",
            "workspace_id"),
        "cc_budget_ledger": (
            "INSERT INTO cc_budget_ledger (workspace_id, period, replica_id) "
            "VALUES (%(workspace_id)s, '2026-01', 'r1')", "workspace_id"),
        "cc_budget_events": (
            "INSERT INTO cc_budget_events (minute, workspace_id, outcome) "
            "VALUES (NOW(), %(workspace_id)s, 'warned')", "workspace_id"),
        "cc_guard_event_workspaces": (
            "INSERT INTO cc_guard_event_workspaces (request_id, workspace_id) "
            "VALUES (gen_random_uuid(), %(workspace_id)s)", "workspace_id"),
        "cc_tool_access_decisions": (
            "INSERT INTO cc_tool_access_decisions (request_id, workspace_id, phase, tool, outcome, reason, "
            "policy_version) VALUES (gen_random_uuid(), %(workspace_id)s, 'request', 't', 'withheld', 'r', 1)",
            "workspace_id"),
        "cc_tool_access_minutes": (
            "INSERT INTO cc_tool_access_minutes (minute, workspace_id, tool, outcome) "
            "VALUES (NOW(), %(workspace_id)s, 't', 'withheld')", "workspace_id"),
        "cc_application_defaults": (
            "INSERT INTO cc_application_defaults (workspace_id) VALUES (%(workspace_id)s)", "workspace_id"),
        "cc_applications": (
            "WITH p AS (INSERT INTO cc_principals (principal_id, kind, display_name, created_by) "
            "VALUES ('sp_' || %(workspace_id)s, 'service_principal', 'a', 'test')) "
            "INSERT INTO cc_applications (application_id, workspace_id, principal_id, name, environment, "
            "client_profile, created_by) VALUES ('app_' || %(workspace_id)s, %(workspace_id)s, "
            "'sp_' || %(workspace_id)s, 'a', 'production', 'codex', 'test')", "workspace_id"),
        "cc_application_use_minutes": (
            "WITH p AS (INSERT INTO cc_principals (principal_id, kind, display_name, created_by) "
            "VALUES ('sp_' || %(workspace_id)s, 'service_principal', 'a', 'test')), "
            "a AS (INSERT INTO cc_applications (application_id, workspace_id, principal_id, name, environment, "
            "client_profile, created_by) VALUES ('app_' || %(workspace_id)s, %(workspace_id)s, "
            "'sp_' || %(workspace_id)s, 'a', 'production', 'codex', 'test')) "
            "INSERT INTO cc_application_use_minutes (minute, workspace_id, application_id, tool, verdict) "
            "VALUES (NOW(), %(workspace_id)s, 'app_' || %(workspace_id)s, 't', 'allow')", "workspace_id"),
        "cc_projects": (
            "INSERT INTO cc_projects (project_id, workspace_id, name, kind, created_by) "
            "VALUES ('prj_' || %(workspace_id)s, %(workspace_id)s, 'p', 'team', 'test')", "workspace_id"),
        "cc_mcp_sessions": (  # a session needs its gateway server, which needs its mcp_server asset
            "WITH a AS (INSERT INTO cc_assets (asset_id, namespace_id, kind, name) VALUES "
            "('asset_' || substr(md5(%(workspace_id)s), 1, 16), 'ns_default', 'mcp_server', 'srv' || %(workspace_id)s) "
            "RETURNING asset_id), s AS (INSERT INTO cc_mcp_servers (server_id, asset_id, endpoint, created_by) "
            "SELECT 'mcp_' || substr(md5(%(workspace_id)s), 1, 16), asset_id, 'https://h/mcp', 'test' FROM a "
            "RETURNING server_id) INSERT INTO cc_mcp_sessions (session_hash, server_id, workspace_id, principal_id, "
            "credential_id, expires_at) SELECT md5(%(workspace_id)s) || md5(%(workspace_id)s), server_id, "
            "%(workspace_id)s, 'p', 'c', NOW() + INTERVAL '1 hour' FROM s", "workspace_id"),
        "cc_gateway_workspace_keys": (  # a workspace key needs its gateway row
            "WITH g AS (INSERT INTO cc_gateways (gateway_id, org_id, name, kind, base_url, admin_url, created_by, "
            "updated_by) VALUES ('gw_' || substr(md5(%(workspace_id)s), 1, 16), 'org_default', 'g' || %(workspace_id)s, "
            "'litellm', 'https://h', 'https://h', 't', 't') RETURNING gateway_id) INSERT INTO cc_gateway_workspace_keys "
            "(gateway_id, workspace_id, key_ref, updated_by) SELECT gateway_id, %(workspace_id)s, 'env:CC_GW_SECRET_K', "
            "'t' FROM g", "workspace_id"),
        "cc_workspace_runtime": (
            "INSERT INTO cc_workspace_runtime (workspace_id) VALUES (%(workspace_id)s)", "workspace_id"),
        "cc_budget_leases": (
            "INSERT INTO cc_budget_leases (lease_id, workspace_id, host_id, period, micros, limit_micros, granted_at, "
            "expires_at) VALUES ('lease_' || substr(md5(%(workspace_id)s), 1, 24), %(workspace_id)s, 'host_aaaaaaaa', "
            "'2026-10', 1, 10, NOW(), NOW() + INTERVAL '1 minute')", "workspace_id"),
        "cc_runtime_hosts": (
            "INSERT INTO cc_runtime_hosts (host_id, workspace_id, principal_id, sdk_language) "
            "VALUES ('host_' || %(workspace_id)s, %(workspace_id)s, 'p', 'python')", "workspace_id"),
        "cc_runtime_charges": (
            "INSERT INTO cc_runtime_charges (workspace_id, request_id, period, model, micros) "
            "VALUES (%(workspace_id)s, 'req_1', '2026-10', 'm', 1)", "workspace_id"),
        # agent registry and application attribution: each needs the workspace's application (and its principal)
        "cc_agent_instances": (
            "WITH " + _APP_CTES + " INSERT INTO cc_agent_instances (workspace_id, application_id, agent_id, instance_id, "
            "sdk_version, config_version, workspace_config_version, sequence) VALUES (%(workspace_id)s, "
            "'app_' || %(workspace_id)s, 'agent', 'inst', '1.0', 1, 1, 1)", "workspace_id"),
        "cc_application_proposals": (
            "INSERT INTO cc_application_proposals (workspace_id, name) VALUES (%(workspace_id)s, 'proposed')",
            "workspace_id"),
        "cc_agent_proposals": (
            "WITH " + _APP_CTES + " INSERT INTO cc_agent_proposals (workspace_id, application_id, agent) VALUES "
            "(%(workspace_id)s, 'app_' || %(workspace_id)s, 'proposed')", "workspace_id"),
        "cc_run_applications": (
            "WITH " + _APP_CTES + " INSERT INTO cc_run_applications (run_id, workspace_id, application_id, "
            "config_version, config_snapshot) VALUES (gen_random_uuid(), %(workspace_id)s, 'app_' || %(workspace_id)s, "
            "1, '{}')", "workspace_id"),
        "cc_agents": (
            "INSERT INTO cc_agents (workspace_id, name) VALUES (%(workspace_id)s, 'agent')", "workspace_id"),
        "cc_agent_applications": (
            "WITH " + _APP_CTES + ", g AS (INSERT INTO cc_agents (workspace_id, name) VALUES (%(workspace_id)s, "
            "'agent')) INSERT INTO cc_agent_applications (workspace_id, agent_name, application_id) VALUES "
            "(%(workspace_id)s, 'agent', 'app_' || %(workspace_id)s)", "workspace_id"),
        "cc_run_agents": (
            "INSERT INTO cc_run_agents (run_id, agent_name, workspace_id, application_id) VALUES "
            "(gen_random_uuid(), 'agent', %(workspace_id)s::text, 'app_' || %(workspace_id)s::text)", "workspace_id"),
        # departments: the workspace's department assignment needs the org's department
        "cc_workspace_departments": (
            "WITH d AS (INSERT INTO cc_departments (department_id, org_id, name, created_by) VALUES "
            "('dept_' || %(workspace_id)s, 'org_default', 'dept ' || %(workspace_id)s, 'test')) "
            "INSERT INTO cc_workspace_departments (workspace_id, org_id, department_id, updated_by) VALUES "
            "(%(workspace_id)s, 'org_default', 'dept_' || %(workspace_id)s, 'test')", "workspace_id"),
        "cc_dashboards": (
            "INSERT INTO cc_dashboards (dashboard_id, workspace_id, page, name, spec, created_by, updated_by) VALUES "
            "('dash_' || %(workspace_id)s, %(workspace_id)s, 'overview', 'd', '{}', 'test', 'test')", "workspace_id"),
        "cc_embedded_content": (
            "INSERT INTO cc_embedded_content (workspace_id, request_id, seq, packet_id, role) VALUES "
            "(%(workspace_id)s, gen_random_uuid(), 0, gen_random_uuid(), 'user')", "workspace_id"),
        "cc_capability_coverage_daily": (
            "INSERT INTO cc_capability_coverage_daily (workspace_id, day, angle) VALUES (%(workspace_id)s, CURRENT_DATE, 'audit')",
            "workspace_id"),
        "cc_otlp_spans_seen": (
            "INSERT INTO cc_otlp_spans_seen (workspace_id, trace_id, span_id) VALUES (%(workspace_id)s, "
            "repeat('a', 32), 'span_1')", "workspace_id"),
        "cc_client_tool_events": (
            "INSERT INTO cc_client_tool_events (workspace_id, client, phase) VALUES (%(workspace_id)s, 'claude', 'start')",
            "workspace_id"),
        "cc_judge_executions": (
            "INSERT INTO cc_judge_executions (workspace_id, judge_id, judge_version, trigger, state) "
            "VALUES (%(workspace_id)s, 'judge_x', 1, 'manual', 'queued')", "workspace_id"),
        "cc_judge_spend_day": (
            "INSERT INTO cc_judge_spend_day (workspace_id, day) VALUES (%(workspace_id)s, CURRENT_DATE)", "workspace_id"),
        "cc_judge_cap_events": (
            "INSERT INTO cc_judge_cap_events (workspace_id, day, code) VALUES (%(workspace_id)s, CURRENT_DATE, 'rule_cap')",
            "workspace_id"),
        "cc_ingest_batches": (
            "INSERT INTO cc_ingest_batches (workspace_id, host_id, batch_seq) VALUES (%(workspace_id)s, 'host_x', 1)", "workspace_id"),
        "cc_shadow_runs": (
            "INSERT INTO cc_shadow_runs (workspace_id, request_id) VALUES (%(workspace_id)s, 'req_x')", "workspace_id"),
        "cc_shadow_spend_day": (
            "INSERT INTO cc_shadow_spend_day (workspace_id, day) VALUES (%(workspace_id)s, CURRENT_DATE)", "workspace_id"),
        "cc_shadow_cap_events": (
            "INSERT INTO cc_shadow_cap_events (workspace_id, day, code) VALUES (%(workspace_id)s, CURRENT_DATE, 'workspace_cap')",
            "workspace_id"),
        "cc_judge_test_sets": (
            "INSERT INTO cc_judge_test_sets (set_id, workspace_id, name) VALUES ('ts_' || %(workspace_id)s, %(workspace_id)s, 'set')",
            "workspace_id"),
        "cc_judge_action_log": (
            "INSERT INTO cc_judge_action_log (workspace_id, judge_id, action) VALUES (%(workspace_id)s, 'judge_x', 'flag')", "workspace_id"),
        "cc_judge_breaches": (
            "INSERT INTO cc_judge_breaches (workspace_id, judge_id, judge_version, day) VALUES (%(workspace_id)s, 'judge_x', 1, CURRENT_DATE)",
            "workspace_id"),
        "cc_managed_checks": (
            "INSERT INTO cc_managed_checks (minute, workspace_id, principal_id) VALUES (date_trunc('minute', NOW()), %(workspace_id)s, 'p_x')",
            "workspace_id"),
    }
    return specs[table]


def _run_rows(table, run_id):
    specs = {
        "cc_tool_decisions": (
            "INSERT INTO cc_tool_decisions (request_id, run_id, outcome) "
            "VALUES (gen_random_uuid(), %(run_id)s, 'passed') RETURNING run_id", "run_id"),
        "cc_attachment_events": (
            "INSERT INTO cc_attachment_events (request_id, run_id, event) "
            "VALUES (gen_random_uuid(), %(run_id)s, 'seen') RETURNING run_id", "run_id"),
        "cc_run_projects": (
            "INSERT INTO cc_run_projects (run_id, project_id) "
            "VALUES (%(run_id)s, %(project_id)s) RETURNING run_id", "run_id"),
    }
    sql, pk = specs[table]
    return sql, pk


def _span_rows(table, span_id):
    specs = {
        "cc_telemetry": (
            "INSERT INTO cc_telemetry (packet_id, agent_id, span_id, input_tokens, output_tokens, "
            "compression_ratio, quality_score, latency_ms) "
            "VALUES (gen_random_uuid(), 'a', %(span_id)s, 1, 1, 1.0, 1.0, 1.0) RETURNING span_id", "span_id"),
        "cc_annotations": (
            "INSERT INTO cc_annotations (span_id, rating) VALUES (%(span_id)s, 'good') RETURNING span_id",
            "span_id"),
        "cc_prompt_usage": (
            "INSERT INTO cc_prompt_usage (span_id, hash, kind) VALUES (%(span_id)s, 'hash0000000000', 'system') "
            "RETURNING span_id", "span_id"),
    }
    sql, pk = specs[table]
    return sql, pk


@pytest.mark.parametrize("table", rls.DIRECT_TABLES)
def test_every_direct_table_enforces_workspace_isolation(conn, table):
    sql, pk = _direct_rows(table)
    _workspace(conn, "ws_a")
    _workspace(conn, "ws_b")
    conn.execute(sql, {"workspace_id": "ws_a"})
    conn.execute(sql, {"workspace_id": "ws_b"})
    conn.execute(f"SET ROLE {ROLE}")
    rls.set_scope(conn, ["ws_a"])
    seen = {str(r[0]) for r in conn.execute(f"SELECT {pk} FROM {table}").fetchall()}
    assert "ws_a" in seen, f"{table}: own workspace's row should be visible"
    assert "ws_b" not in seen, f"{table}: another workspace's row leaked through with no WHERE clause of its own"


def test_runtime_batches_are_scoped_through_their_host(conn):
    for w in ("ws_a", "ws_b"):
        _workspace(conn, w)
        conn.execute("INSERT INTO cc_runtime_hosts (host_id, workspace_id, principal_id, sdk_language) "
                     "VALUES (%s, %s, 'p', 'python')", (f"host_{w}", w))
        conn.execute("INSERT INTO cc_runtime_batches (batch_key, host_id) VALUES (%s, %s)",
                     (f"host_{w}/b1", f"host_{w}"))
    conn.execute(f"SET ROLE {ROLE}")
    rls.set_scope(conn, ["ws_a"])
    assert [r[0] for r in conn.execute("SELECT batch_key FROM cc_runtime_batches")] == ["host_ws_a/b1"]
    assert [r[0] for r in conn.execute("SELECT host_id FROM cc_runtime_hosts")] == ["host_ws_a"]
    rls.set_scope(conn, ["ws_b"])
    assert [r[0] for r in conn.execute("SELECT batch_key FROM cc_runtime_batches")] == ["host_ws_b/b1"]


@pytest.mark.parametrize("table", rls.RUN_TABLES[2:])  # cc_runs/cc_spans already covered above in depth
def test_every_run_scoped_table_enforces_workspace_isolation(conn, table):
    run_a, _ = _run_and_span(conn, "ws_a")
    run_b, _ = _run_and_span(conn, "ws_b")
    sql, pk = _run_rows(table, run_a)
    conn.execute(sql, {"run_id": run_a, "project_id": _team_project(conn, "ws_a")})
    conn.execute(sql, {"run_id": run_b, "project_id": _team_project(conn, "ws_b")})
    conn.execute(f"SET ROLE {ROLE}")
    rls.set_scope(conn, ["ws_a"])
    seen = {str(r[0]) for r in conn.execute(f"SELECT {pk} FROM {table}").fetchall()}
    assert run_a in seen, f"{table}: own workspace's row should be visible"
    assert run_b not in seen, f"{table}: another workspace's row leaked through with no WHERE clause of its own"


@pytest.mark.parametrize("table", rls.PROJECT_TABLES)
def test_every_project_scoped_table_enforces_workspace_isolation(conn, table):
    proj_a = _team_project(conn, "ws_a")
    proj_b = _team_project(conn, "ws_b")
    conn.execute(f"SET ROLE {ROLE}")
    sql = f"SELECT project_id FROM {table}"  # deliberately no WHERE: the policy alone must restrict
    rls.set_scope(conn, ["ws_a"])
    assert {r[0] for r in conn.execute(sql).fetchall()} == {proj_a}
    rls.set_scope(conn, ["ws_b"])
    assert {r[0] for r in conn.execute(sql).fetchall()} == {proj_b}
    rls.set_scope(conn, [])
    assert conn.execute(sql).fetchall() == []
    rls.set_scope(conn, None)
    assert {r[0] for r in conn.execute(sql).fetchall()} == {proj_a, proj_b}
    import psycopg
    with psycopg.connect(conn.test_dsn, autocommit=True) as fresh:  # never touched the GUC: reads NULL, unrestricted
        fresh.execute(f"SET ROLE {ROLE}")
        assert {r[0] for r in fresh.execute(sql).fetchall()} == {proj_a, proj_b}


def test_ensure_schema_upgrades_a_database_that_has_rls_on_the_older_tables_only(conn):
    """The upgrade path: an install from before the project tables, where every older table already has RLS. The
    skip-check's bool_and over SCOPED_TABLES must be false, so ensure_schema applies and covers the new four."""
    new = rls.PROJECT_TABLES + ("cc_projects", "cc_run_projects")
    for t in new:
        conn.execute(f"ALTER TABLE {t} NO FORCE ROW LEVEL SECURITY")
        conn.execute(f"ALTER TABLE {t} DISABLE ROW LEVEL SECURITY")
    old = [t for t in rls.SCOPED_TABLES if t not in new]
    assert conn.execute(
        "SELECT bool_and(relrowsecurity AND relforcerowsecurity) FROM pg_class WHERE relname = ANY(%s)",
        (old,)).fetchone()[0] is True
    rls.ensure_schema(conn)
    assert conn.execute(
        "SELECT bool_and(relrowsecurity AND relforcerowsecurity) FROM pg_class WHERE relname = ANY(%s)",
        (list(new),)).fetchone()[0] is True
    proj_a = _team_project(conn, "ws_a")
    _team_project(conn, "ws_b")
    conn.execute(f"SET ROLE {ROLE}")
    rls.set_scope(conn, ["ws_a"])
    assert {r[0] for r in conn.execute("SELECT project_id FROM cc_project_members").fetchall()} == {proj_a}


@pytest.mark.parametrize("table", rls.SPAN_TABLES)
def test_every_span_scoped_table_enforces_workspace_isolation(conn, table):
    run_a, span_a = _run_and_span(conn, "ws_a")
    run_b, span_b = _run_and_span(conn, "ws_b")
    sql, pk = _span_rows(table, span_a)
    conn.execute(sql, {"span_id": span_a})
    conn.execute(sql, {"span_id": span_b})
    conn.execute(f"SET ROLE {ROLE}")
    rls.set_scope(conn, ["ws_a"])
    seen = {str(r[0]) for r in conn.execute(f"SELECT {pk} FROM {table}").fetchall()}
    assert span_a in seen, f"{table}: own workspace's row should be visible"
    assert span_b not in seen, f"{table}: another workspace's row leaked through with no WHERE clause of its own"


def test_a_session_that_never_sets_the_guc_sees_everything_unrestricted(conn):
    """The default everywhere today: no behavior change for code that doesn't know about this feature."""
    run_id, span_id = _run_and_span(conn, "ws_a")
    conn.execute(f"SET ROLE {ROLE}")
    assert conn.execute("SELECT run_id FROM cc_runs WHERE run_id = %s", (run_id,)).fetchone() is not None
    assert conn.execute("SELECT span_id FROM cc_spans WHERE span_id = %s", (span_id,)).fetchone() is not None


def test_applying_the_schema_and_the_tenant_functions_leaves_the_scope_unrestricted(conn):
    """A function created with a SET clause for app.workspace_ids defines that placeholder as '' in the creating
    session, which R2 reads as an explicit empty scope: the session that applies the schema (a pooled connection that is
    then reused) would see nothing. Neither the schema nor ensure_roles may leave it so."""
    assert conn.execute("SELECT current_setting('app.workspace_ids', true)").fetchone()[0] is None
    rls.ensure_roles(conn)
    assert conn.execute("SELECT current_setting('app.workspace_ids', true)").fetchone()[0] in (None, rls.BYPASS)
    run_id, _ = _run_and_span(conn, "ws_a")
    conn.execute(f"SET ROLE {ROLE}")
    assert conn.execute("SELECT run_id FROM cc_runs WHERE run_id = %s", (run_id,)).fetchone() is not None


def test_a_scoped_session_sees_only_its_own_workspace_s_rows(conn):
    run_a, span_a = _run_and_span(conn, "ws_a")
    run_b, span_b = _run_and_span(conn, "ws_b")
    conn.execute(f"SET ROLE {ROLE}")
    rls.set_scope(conn, ["ws_a"])
    # A query with NO workspace filter of its own: exactly "a route forgot its WHERE clause".
    seen_runs = {str(r[0]) for r in conn.execute("SELECT run_id FROM cc_runs").fetchall()}
    seen_spans = {str(r[0]) for r in conn.execute("SELECT span_id FROM cc_spans").fetchall()}
    assert run_a in seen_runs and run_b not in seen_runs
    assert span_a in seen_spans and span_b not in seen_spans


def test_an_empty_scope_sees_nothing_scoped(conn):
    """A principal visible to zero workspaces: string_to_array('', ',') is {''}, not {}, so this must still exclude
    every row rather than (via an empty array's ANY() being vacuously true-ish in some other formulation) leaking
    everything. Regression test for that exact SQL footgun."""
    run_a, _ = _run_and_span(conn, "ws_a")
    conn.execute(f"SET ROLE {ROLE}")
    rls.set_scope(conn, [])
    seen = {r[0] for r in conn.execute("SELECT run_id FROM cc_runs").fetchall()}
    assert run_a not in seen


def test_an_unattributed_run_is_invisible_under_a_real_scope(conn):
    """No cc_run_workspaces row at all (legacy/unattributed data): excluded under a real scope, same as the
    application's own workspace-scoped queries already exclude it via the same join."""
    run_id, span_id = _run_and_span(conn, workspace_id=None)
    conn.execute(f"SET ROLE {ROLE}")
    rls.set_scope(conn, ["ws_a"])
    assert conn.execute("SELECT run_id FROM cc_runs WHERE run_id = %s", (run_id,)).fetchone() is None
    assert conn.execute("SELECT span_id FROM cc_spans WHERE span_id = %s", (span_id,)).fetchone() is None


def test_resetting_the_scope_restores_unrestricted_visibility(conn):
    """set_scope(conn, None) after set_scope(conn, [...]) on the SAME session: the pool wrapper's own cleanup
    path, proven directly."""
    run_a, _ = _run_and_span(conn, "ws_a")
    conn.execute(f"SET ROLE {ROLE}")
    rls.set_scope(conn, ["ws_b"])
    assert conn.execute("SELECT run_id FROM cc_runs WHERE run_id = %s", (run_a,)).fetchone() is None
    rls.set_scope(conn, None)
    assert conn.execute("SELECT run_id FROM cc_runs WHERE run_id = %s", (run_a,)).fetchone() is not None


def test_writes_are_never_restricted_by_scope(conn):
    """INSERT/UPDATE/DELETE get fully-open policies: a scoped session can still write rows outside its own scope
    (the point of this change is read-side defense in depth, not write-side restriction)."""
    conn.execute(f"SET ROLE {ROLE}")
    rls.set_scope(conn, ["ws_only_this"])
    run_id = str(uuid.uuid4())
    conn.execute("INSERT INTO cc_runs (run_id, title) VALUES (%s, %s)", (run_id, "written while scoped"))
    conn.execute("UPDATE cc_runs SET title = %s WHERE run_id = %s", ("renamed", run_id))
    conn.execute("DELETE FROM cc_runs WHERE run_id = %s", (run_id,))


def test_wrap_pool_sets_and_clears_the_guc_per_checkout(conn):
    """wrap_pool itself, against a tiny fake pool (no real connection pooling needed to prove the wiring)."""
    import contextlib

    calls = []

    class FakePool:
        @contextlib.contextmanager
        def connection(self):
            calls.append("checkout")
            yield conn

    pool = FakePool()
    scopes = iter([
        {"mode": "shared", "all": False, "org_wide": False, "snapshot": object(), "principal2": {"id": "p"}},
        None,
    ])
    from unittest import mock
    run_a, _ = _run_and_span(conn, "ws_a")
    conn.execute(f"SET ROLE {ROLE}")
    with mock.patch("context_compiler.catalog.workspaces", return_value=[{"id": "ws_a"}]):
        rls.wrap_pool(pool, lambda: next(scopes))
        with pool.connection() as c:
            assert c.execute("SELECT run_id FROM cc_runs WHERE run_id = %s", (run_a,)).fetchone() is not None
        with pool.connection() as c:  # scope is None this time: unrestricted again
            assert c.execute("SELECT run_id FROM cc_runs").fetchone() is not None
    assert calls == ["checkout", "checkout"]


def test_ensure_schema_is_a_true_no_op_once_already_applied(conn):
    """The second call (every dashboard start after the first) must not need the ACCESS EXCLUSIVE lock at all:
    proven by holding a conflicting lock from a second real connection and confirming ensure_schema still
    returns immediately."""
    import psycopg
    with psycopg.connect(conn.test_dsn, autocommit=True) as other:
        other.execute("BEGIN")
        other.execute("SELECT * FROM cc_runs")  # an AccessShareLock, held open (idle in transaction)
        rls.ensure_schema(conn)  # must not block on the lock other is holding
        other.execute("ROLLBACK")


def test_ensure_schema_fails_fast_instead_of_hanging_when_not_yet_applied_and_locked(conn):
    """The real incident this change guards against: some other connection left idle-in-transaction on cc_runs
    blocks the ACCESS EXCLUSIVE lock a first-time (or re-forced) apply needs. Without SET LOCAL lock_timeout this
    hangs forever; with it, ensure_schema raises within the timeout instead of wedging the caller (a dashboard
    startup) indefinitely."""
    import time
    import psycopg
    conn.execute("ALTER TABLE cc_runs NO FORCE ROW LEVEL SECURITY")
    conn.execute("ALTER TABLE cc_runs DISABLE ROW LEVEL SECURITY")
    with psycopg.connect(conn.test_dsn, autocommit=True) as other:
        other.execute("BEGIN")
        other.execute("SELECT * FROM cc_runs")
        started = time.monotonic()
        with pytest.raises(psycopg.errors.LockNotAvailable):
            rls.ensure_schema(conn)
        elapsed = time.monotonic() - started
        other.execute("ROLLBACK")
    assert elapsed < 10, f"ensure_schema should fail within the ~5s lock_timeout, took {elapsed:.1f}s"
    rls.ensure_schema(conn)  # restore RLS for anything running after this test in the same session


def test_the_shared_snapshot_rebuild_is_never_filtered_by_a_restricted_scope(conn):
    from context_compiler import catalog
    proj_a = _team_project(conn, "ws_a")
    proj_b = _team_project(conn, "ws_b")
    store._bump(conn)  # the catalog version moves, so the cache must rebuild
    conn.execute(f"SET ROLE {ROLE}")
    rls.set_scope(conn, ["ws_a"])
    snap = store.SnapshotCache("shared").get(conn)
    assert conn.execute("SELECT current_setting('app.workspace_ids', true)").fetchone()[0] == "ws_a"
    member_b = catalog.principal2("user_ws_b", "operator", memberships=[{"workspace": "ws_b", "ws_role": "user"}])
    assert catalog.prj_enter(snap, [member_b], proj_b, within="ws_b")["allowed"] is True
    assert proj_b in [p["id"] for p in catalog.projects_of(snap, member_b)]
    member_a = catalog.principal2("user_ws_a", "operator", memberships=[{"workspace": "ws_a", "ws_role": "user"}])
    assert catalog.prj_enter(snap, [member_a], proj_a, within="ws_a")["allowed"] is True
