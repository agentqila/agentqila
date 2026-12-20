"""release-4 review: a local install keeps eval rows under workspace 'default'. With the RLS roles installed, a local
checkout bypasses (tenant_scope None) and sees them, and a tenant session whose workspace set is 'default' sees exactly
those rows. Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import eval_runner as er
from context_compiler import rls

pytestmark = requires_postgres


def test_default_workspace_rows_are_visible_locally_and_to_a_default_tenant_set():
    import psycopg
    from context_compiler import catalog_store, runs
    from context_compiler.metrics.postgres import SCHEMA_SQL
    assert rls.tenant_scope({"mode": "local", "workspace": "default"}) is None
    assert rls.tenant_scope(None) is None
    with scratch_dsn("cc_evrlsdef") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
            c.execute(runs.RUN_TABLES_SQL)
            catalog_store.ensure_schema(c)
            er.ensure_schema(c)
            rls.ensure_roles(c)
            for ws, rid in (("default", "r-def"), ("ws_b", "r-b")):
                c.execute("INSERT INTO cc_eval_runs (run_id, workspace_id, dataset_name, dataset_version, dataset_hash) "
                          "VALUES (%s, %s, 'd', 'v', 'h')", (rid, ws))
            assert {r[0] for r in c.execute("SELECT run_id FROM cc_eval_runs")} == {"r-def", "r-b"}  # local: no role
            rls.enter_tenant(c, "default", "")
            try:
                seen = {r[0] for r in c.execute("SELECT run_id FROM cc_eval_runs")}
            finally:
                c.execute("RESET ROLE")
        assert seen == {"r-def"}
