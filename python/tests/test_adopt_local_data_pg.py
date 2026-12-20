"""scripts/adopt_local_data.py on a scratch PostgreSQL: dry run writes nothing, apply attaches root runs to ws_default and
ns_default, a second apply writes nothing, ids/grants/memberships are unchanged, and the live-database guard."""
import importlib.util
import os
import pathlib
import time
import uuid

import pytest
from _scratch_pg import requires_postgres, scratch_dsn

from context_compiler import catalog_store

_PATH = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "adopt_local_data.py"
_spec = importlib.util.spec_from_file_location("adopt_local_data", _PATH)
adopt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(adopt)


def test_guard_refuses_live_looking_dsn_without_fresh_backup(tmp_path):
    adopt.guard("postgresql://u:p@127.0.0.1:5548/cc_rehearse", None)  # a lab copy passes
    for dsn in ("postgresql://u:p@127.0.0.1:5432/x", "postgresql://u:p@127.0.0.1:5548/ccdb", "dbname=ccdb port=1"):
        with pytest.raises(SystemExit):
            adopt.guard(dsn, None)
        with pytest.raises(SystemExit):
            adopt.guard(dsn, str(tmp_path / "missing.dump"))
    dump = tmp_path / "ccdb.dump"
    dump.write_bytes(b"PGDMP")
    adopt.guard("postgresql://u:p@127.0.0.1:5432/ccdb", str(dump))
    old = time.time() - 25 * 3600
    os.utime(dump, (old, old))
    with pytest.raises(SystemExit):
        adopt.guard("postgresql://u:p@127.0.0.1:5432/ccdb", str(dump))


@pytest.fixture
def db():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_adopt") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            catalog_store.ensure_schema(conn)
            catalog_store.apply_r2_migration(conn, [("admin", "admin", True)])
            roots = [uuid.uuid4() for _ in range(7)]
            for r in roots:
                conn.execute("INSERT INTO cc_runs (run_id) VALUES (%s)", (r,))
                conn.execute("INSERT INTO cc_runs (run_id, parent_run_id) VALUES (%s, %s)", (uuid.uuid4(), r))
            orphan = uuid.uuid4()
            conn.execute("INSERT INTO cc_runs (run_id, parent_run_id) VALUES (%s, %s)", (orphan, uuid.uuid4()))
            # one run already assigned by an admin to the legacy namespace: that assignment must win
            conn.execute("INSERT INTO cc_run_namespaces (run_id, namespace_id, assigned_by) "
                         "VALUES (%s, 'ns_unassigned', 'admin')", (roots[0],))
            conn.commit()
        yield dsn, roots, orphan


def test_dry_run_then_apply_then_idempotent(db):
    import psycopg
    dsn, roots, orphan = db
    dry = adopt.run(dsn, apply=False, out=lambda *_: None)
    assert dry["would_write"] == 8 and dry["after"]["run_workspaces"] == 0
    first = adopt.run(dsn, apply=True, batch=3, out=lambda *_: None)
    assert first["written"] == 8 and first["namespaces_written"] == 7 and first["batches"] == 3
    assert first["after"]["pending_root_runs"] == 0 and first["unchanged_tables_changed"] == []
    second = adopt.run(dsn, apply=True, out=lambda *_: None)
    assert second["written"] == 0 and second["after"] == first["after"]
    with psycopg.connect(dsn) as conn:
        rows = conn.execute("SELECT workspace_id, principal_id, credential_id, chain::text, unattributed, principal_sealed "
                            "FROM cc_run_workspaces").fetchall()
        assert len(rows) == 8 and set(rows) == {("ws_default", None, None, "[]", True, None)}
        # subagents get no row of their own (they follow their parent), the admin's assignment stayed
        assert conn.execute("SELECT COUNT(*) FROM cc_run_workspaces rw JOIN cc_runs r USING (run_id) "
                            "WHERE r.parent_run_id IS NOT NULL AND r.run_id <> %s", (orphan,)).fetchone()[0] == 0
        assert conn.execute("SELECT namespace_id FROM cc_run_namespaces WHERE run_id = %s",
                            (roots[0],)).fetchone()[0] == "ns_unassigned"
        assert conn.execute("SELECT COUNT(*) FROM cc_run_namespaces WHERE namespace_id = 'ns_default' "
                            "AND assigned_by = %s", (adopt.ASSIGNED_BY,)).fetchone()[0] == 7


def test_refuses_without_default_department(db):
    import psycopg
    dsn, _, _ = db
    with psycopg.connect(dsn) as conn:
        conn.execute("DELETE FROM cc_workspace_departments WHERE workspace_id = 'ws_default'")
        conn.commit()
    with pytest.raises(SystemExit, match="default department"):
        adopt.run(dsn, apply=True, out=lambda *_: None)
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cc_run_workspaces").fetchone()[0] == 0
