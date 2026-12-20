"""`db migrate --apply` leaves the tenant policies of every tenant table in place, so an application role that may not
run DDL starts on an upgraded database (the Helm migration Job runs only `migrate --apply`). Scratch Postgres only."""
import uuid

import pytest

from _scratch_pg import POSTGRES_DSN, requires_postgres, scratch_dsn
from context_compiler import migrations as m
from context_compiler import rls

pytestmark = requires_postgres

NEW = ("cc_prompt_state", "cc_prompt_events", "cc_prompt_archive")


def _state(c, tables):
    return {t: tuple(c.execute("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = %s", (t,)).fetchone())
            for t in tables}


def _policies(c, table):
    return {r[0] for r in c.execute("SELECT policyname FROM pg_policies WHERE tablename = %s", (table,))}


def _upgradable(dsn, app_role):
    """The pre-release database: everything built and set up for `app_role`, then the three new tables removed and the
    recorded baseline checksum made stale (what a database from the previous build looks like to this one)."""
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("DROP FUNCTION IF EXISTS cc_prompt_events_erase(text[])")
    m.apply(dsn)
    with psycopg.connect(dsn, autocommit=True) as c:
        for t in ("cc_prompt_archive", "cc_prompt_events", "cc_prompt_state"):
            c.execute(f"DROP TABLE {t} CASCADE")
        c.execute("UPDATE cc_schema_version SET checksum = 'previous-build' WHERE version = 1")
    return dsn


def test_migrate_apply_sets_up_policies_so_a_non_owner_app_role_starts(monkeypatch):
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    role, pw = f"cc_mig_app_{uuid.uuid4().hex[:8]}", uuid.uuid4().hex
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as c:
        c.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{pw}'")
    try:
        with scratch_dsn("cc_migrls") as dsn:
            _upgradable(dsn, role)
            assert m.status(dsn)["action"] != "ok"  # the previous build's database needs the migration
            out = m.apply(dsn, app_role=role)
            assert out["applied"] == [1] and out["rls"]["applied"] is True
            with psycopg.connect(dsn, autocommit=True) as c:
                assert _state(c, NEW) == {t: (True, True) for t in NEW}
                for t in NEW:
                    assert {"cc_tenant_rls", "cc_tenant_open"} <= _policies(c, t), t
                assert c.execute("SELECT has_table_privilege(%s, 'cc_prompt_state', 'SELECT')", (rls.TENANT_ROLE,)).fetchone()[0]
                owner = c.execute("SELECT pg_get_userbyid(relowner) FROM pg_class WHERE relname = 'cc_prompt_state'").fetchone()[0]
                assert owner != role  # the app role is NOT the table owner
                # a deployment grant of a split-owner install (the helper functions, owned by the app role, read the org
                # tables; the start-up check reads the version table). The tenant role's own access is what migrate set.
                c.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {role}")
            # re-running is a no-op that changes nothing
            again = m.apply(dsn, app_role=role)
            assert again["applied"] == [] and again["rls"]["applied"] is False

            app_dsn = make_conninfo(**{**conninfo_to_dict(dsn), "user": role, "password": pw})
            monkeypatch.setenv("CC_SCHEMA_AUTO_MIGRATE", "0")  # start-up DDL off: the app role needs no DDL rights
            with psycopg.connect(app_dsn, autocommit=True) as c:
                assert rls.role_ready(c)
                assert rls.ensure_roles(c)["applied"] is False  # the dashboard's own start-up step: nothing to do
                m.require_current(c)
            from test_rls_inventory_pg import _seed, ORG_OF, WS_OF
            with psycopg.connect(dsn, autocommit=True) as c:  # rows for workspaces a, b (org_t1) and c (org_t2)
                seeded = _seed(c)
            for t in NEW:
                assert seeded[t]["a"] and seeded[t]["c"], t
            with psycopg.connect(app_dsn) as c:  # the application role, as the dashboard's pool uses it
                for scope_ws, scope_org, mine, other in ((WS_OF["a"], ORG_OF["a"], "a", "c"), (WS_OF["c"], ORG_OF["c"], "c", "a")):
                    c.execute("SELECT set_config('app.workspace_ids', %s, false), set_config('app.org_ids', %s, false)",
                              (scope_ws, scope_org))
                    c.execute(f"SET ROLE {rls.TENANT_ROLE}")
                    for t in NEW:
                        seen = {r[0] for r in c.execute(f"SELECT ctid::text FROM {t}")}
                        assert seen & seeded[t][mine], (t, "own org rows are visible")
                        assert not seen & seeded[t][other], (t, "another org's rows are not")
                    c.execute("RESET ROLE")
                c.execute("SELECT set_config('app.workspace_ids', 'ws_none', false), set_config('app.org_ids', 'org_none', false)")
                c.execute(f"SET ROLE {rls.TENANT_ROLE}")
                for t in NEW:
                    assert c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] == 0  # an org with no rows: zero
                c.rollback()
    finally:
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as c:
            c.execute(f"DROP ROLE IF EXISTS {role}")
