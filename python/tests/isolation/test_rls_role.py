"""The Task 8 table loop against the seeded world: every tenant table, every session, 0 foreign rows."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres

from . import checks_rls, suite

pytestmark = requires_postgres


def test_every_tenant_table_has_a_result(world):
    res = suite.area(world, "rls_role")
    assert checks_rls.coverage(res) == [], "a tenant table the suite did not check (or one the schema does not create)"


@pytest.mark.parametrize("table", checks_rls.expected_tables())
def test_no_foreign_rows_under_the_tenant_role(world, table):
    res = suite.area(world, "rls_role").of("rls_role")
    assert table in res, f"{table}: no check ran"
    assert res[table].foreign_count == 0, res[table].line()


@pytest.mark.parametrize("table", checks_rls.expected_tables())
def test_every_session_sees_the_rows_it_owns(world, table):
    res = suite.area(world, "rls_role").of("rls_role_own")
    assert table in res and res[table].foreign_count == 0, f"{table}: sessions miss their own rows"


def test_the_loop_notices_a_table_whose_policy_is_gone(world):
    """Negative control: with row level security off on one table the role sees every workspace's rows there, and the
    loop counts them. The world is put back before the assertion."""
    from .report import Results
    table = "cc_workspace_budgets"
    with world.connect(autocommit=True) as c:
        c.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
        try:
            res = checks_rls.run(world, Results(), only=(table,))
        finally:
            c.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    assert res.of("rls_role")[table].foreign_count > 0
    again = checks_rls.run(world, Results(), only=(table,))
    assert again.of("rls_role")[table].foreign_count == 0
