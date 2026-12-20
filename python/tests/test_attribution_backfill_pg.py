"""attribution.backfill_unattributed_roots on a scratch PostgreSQL: a root run with no cc_run_workspaces row becomes the
explicit state 'unattributed, ws_default' (with its runs-schema namespace row, written together); an existing row is
never overwritten (a shared-mode workspace's explicit row included); children inherit through their root; a second
call writes nothing. And attribute_run writes both rows together for an unattributed run."""
import uuid

import pytest
from _scratch_pg import requires_postgres, scratch_dsn

from context_compiler import attribution, catalog_store
from context_compiler import workspace_store as ws


@pytest.fixture
def conn():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_attrbf") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            catalog_store.ensure_schema(c)
            catalog_store.apply_r2_migration(c, [("admin", "admin", True)])
            c.commit()
            yield c


def _run(c, parent=None):
    rid = uuid.uuid4()
    c.execute("INSERT INTO cc_runs (run_id, parent_run_id) VALUES (%s, %s)", (rid, parent))
    return rid


def _row(c, rid):
    return c.execute("SELECT workspace_id, principal_id, credential_id, unattributed FROM cc_run_workspaces "
                     "WHERE run_id = %s", (rid,)).fetchone()


def _ns(c, rid):
    r = c.execute("SELECT namespace_id, assigned_by FROM cc_run_namespaces WHERE run_id = %s", (rid,)).fetchone()
    return r


@requires_postgres
def test_roots_without_a_row_become_explicit_default_unattributed(conn):
    a, b = _run(conn), _run(conn)
    child = _run(conn, a)
    orphan = _run(conn, uuid.uuid4())  # a root whose parent is gone
    out = attribution.backfill_unattributed_roots(conn)
    assert out == {"attributed": 3, "namespaced": 3}
    for r in (a, b, orphan):
        assert _row(conn, r) == ("ws_default", None, None, True)
        assert _ns(conn, r) == ("ns_default", attribution.ASSIGNED_BY)
    assert _row(conn, child) is None and _ns(conn, child) is None  # children follow their root


@requires_postgres
def test_existing_rows_are_never_overwritten_and_it_is_idempotent(conn):
    conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name, runs_schema_id) "
                 "VALUES ('ws_b', 'org_default', 'B', NULL) ON CONFLICT DO NOTHING")
    explicit = _run(conn)
    ws.attribute_run(conn, {"run_id": explicit, "workspace": "ws_b", "principal": "bob", "chain": ["bob"]})
    before = _row(conn, explicit)
    assert before[0] == "ws_b" and before[1] is not None
    pending = _run(conn)
    first = attribution.backfill_unattributed_roots(conn)
    assert first["attributed"] == 1
    assert _row(conn, explicit) == before and _ns(conn, explicit) is None  # untouched, shared workspace row included
    assert _row(conn, pending)[0] == "ws_default"
    assert attribution.backfill_unattributed_roots(conn) == {"attributed": 0, "namespaced": 0}


@requires_postgres
def test_a_default_row_missing_its_namespace_row_gets_it_and_an_admin_assignment_wins(conn):
    lone, assigned = _run(conn), _run(conn)
    for r in (lone, assigned):  # the shape live has: a ws_default unattributed row with no namespace row
        conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, unattributed) VALUES (%s, 'ws_default', TRUE)",
                     (r,))
    conn.execute("INSERT INTO cc_namespaces (namespace_id, catalog_id, name, created_by) "
                 "SELECT 'ns_admin', catalog_id, 'admin ns', 'admin' FROM cc_namespaces WHERE namespace_id = 'ns_default'")
    conn.execute("INSERT INTO cc_run_namespaces (run_id, namespace_id, assigned_by) VALUES (%s, 'ns_admin', 'alice')",
                 (assigned,))
    out = attribution.backfill_unattributed_roots(conn)
    assert out == {"attributed": 0, "namespaced": 1}
    assert _ns(conn, lone) == ("ns_default", attribution.ASSIGNED_BY)
    assert _ns(conn, assigned) == ("ns_admin", "alice")


@requires_postgres
def test_an_unattributed_run_writes_both_rows_together(conn):
    r = _run(conn)
    ws.attribute_run(conn, {"run_id": r, "workspace": "ws_default", "principal": None, "unattributed": True})
    assert _row(conn, r) == ("ws_default", None, None, True)
    assert _ns(conn, r) == ("ns_default", attribution.WRITE_ASSIGNED_BY)
    assert attribution.backfill_unattributed_roots(conn) == {"attributed": 0, "namespaced": 0}


def test_the_default_workspace_is_the_catalogs():
    assert attribution.DEFAULT_WORKSPACE == "ws_default"


@requires_postgres
def test_without_the_default_workspace_nothing_is_written_and_nothing_raises_until_it_exists():
    """A fresh install has its catalog tables before the one-time migration makes ws_default: the backfill then has
    nowhere to attribute to. It must skip (the foreign key would refuse every row), and attribute once it exists."""
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_attrbf0") as dsn, psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        catalog_store.ensure_schema(c)
        c.commit()
        c.execute("DELETE FROM cc_workspaces WHERE workspace_id = 'ws_default'")  # as before the migration
        rid = _run(c)
        assert attribution.backfill_unattributed_roots(c) == {"attributed": 0, "namespaced": 0}
        assert _row(c, rid) is None
        c.commit()
        catalog_store.apply_r2_migration(c, [("admin", "admin", True)])
        assert attribution.backfill_unattributed_roots(c) == {"attributed": 1, "namespaced": 1}
        assert _row(c, rid) == ("ws_default", None, None, True)
