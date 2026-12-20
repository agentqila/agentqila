"""C3 v3 project tables and store (spec 2026-10-20 section 6)."""
import re
import threading

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog, catalog_store as store, project_store as ps, workspace_store as ws

pytestmark = requires_postgres
USERS = [("alice", "admin", True), ("bob", "operator", True), ("carol", "operator", True)]


@pytest.fixture
def dsn():
    with scratch_dsn("cc_prj") as d:
        yield d


@pytest.fixture
def conn(dsn):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        c.commit()
        yield c


def _ws(c, name="Finance"):
    cat = store.create_catalog(c, name, "alice")
    other = store.create_catalog(c, name + " archive", "alice")
    wid = ws.create_workspace(c, name, "", [{"catalog": cat, "access": "read_write"},
                                           {"catalog": other, "access": "read_only"}],
                              None, ["bob", "carol"], [], False, "alice")
    c.commit()
    return wid, cat, other


def _block() -> str:
    sql = store.CATALOG_SCHEMA_SQL.split("-- C3 v3 scopes", 1)[1].split("-- C3 R3 identity", 1)[0]
    return sql.split("\n", 1)[1]  # past the marker line


def _count(c):
    return c.execute("SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = current_schema()").fetchone()


def test_the_block_is_additive_and_applying_twice_changes_nothing(conn):
    block = _block()
    assert not re.search(r"\b(ALTER|DROP|UPDATE|DELETE)\b", block, re.IGNORECASE)
    for stmt in [s.strip() for s in block.split(";") if s.strip() and not s.strip().startswith("--")]:
        assert stmt.upper().startswith(("CREATE TABLE IF NOT EXISTS", "CREATE INDEX IF NOT EXISTS")), stmt
    before = _count(conn)
    store.ensure_schema(conn)
    conn.commit()
    assert _count(conn) == before


def test_a_team_project_and_the_snapshot(conn):
    wid, cat, _ = _ws(conn)
    v0 = store.hierarchy_version(conn)
    pid = ps.create_project(conn, wid, "Month close", ["bob"], [cat], "alice")
    conn.commit()
    assert re.fullmatch(r"prj_[0-9a-f]{16}", pid) and store.hierarchy_version(conn) > v0
    (p,) = [p for p in ps.read_projects(conn) if p["id"] == pid]
    assert p == {"id": pid, "workspace": wid, "name": "Month close", "kind": "team", "owner": None,
                 "status": "active", "members": ["bob"], "catalogs": [cat]}
    snap = store.SnapshotCache("shared").get(conn)
    bob = catalog.principal2("bob", "operator", memberships=[{"workspace": wid, "ws_role": "user"}])
    assert catalog.prj_enter(snap, [bob], pid)["allowed"] is True


def test_a_catalog_must_be_bound_to_the_workspace(conn):
    wid, _, _ = _ws(conn)
    stray = store.create_catalog(conn, "Stray", "alice")
    with pytest.raises(ValueError, match="catalog_not_bound"):
        ps.create_project(conn, wid, "X", [], [stray], "alice")


def test_a_duplicate_team_name_is_refused(conn):
    wid, _, _ = _ws(conn)
    ps.create_project(conn, wid, "Dup", [], [], "alice")
    with pytest.raises(ValueError, match="name_taken"):
        ps.create_project(conn, wid, "Dup", [], [], "alice")


def test_unbinding_a_catalog_from_the_workspace_removes_it_from_projects(conn):
    wid, cat, other = _ws(conn)
    pid = ps.create_project(conn, wid, "Both", [], [cat, other], "alice")
    ws.remove_binding(conn, wid, other, "alice")
    conn.commit()
    (p,) = [p for p in ps.read_projects(conn) if p["id"] == pid]
    assert p["catalogs"] == [cat]
    store.SnapshotCache("shared").get(conn)  # still builds


def test_the_personal_project_is_created_once_even_under_a_race(dsn, conn):
    import psycopg
    wid, _, _ = _ws(conn)
    ids, errors = [], []

    def first_request():
        try:
            with psycopg.connect(dsn) as c:
                ids.append(ps.personal_project(c, wid, "bob"))
                c.commit()
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=first_request) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors and len(set(ids)) == 1
    assert conn.execute("SELECT COUNT(*) FROM cc_projects WHERE kind = 'personal' AND owner_id = 'bob'").fetchone()[0] == 1


def test_the_database_allows_one_personal_project_per_workspace_and_owner(conn):
    import psycopg
    wid, _, _ = _ws(conn)
    ps.personal_project(conn, wid, "bob")
    conn.commit()
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("INSERT INTO cc_projects (project_id, workspace_id, name, kind, owner_id, created_by) "
                     "VALUES ('prj_x1', %s, 'another name', 'personal', 'bob', 'system')", (wid,))
    conn.rollback()
    # a different workspace is fine
    wid2, _, _ = _ws(conn, "Legal")
    assert ps.personal_project(conn, wid2, "bob") != ps.personal_project(conn, wid, "bob")


def test_run_attribution_is_content_free_and_idempotent(conn):
    wid, cat, _ = _ws(conn)
    pid = ps.personal_project(conn, wid, "bob")
    row = {"run_id": "6f1c2b8e-0000-4000-8000-000000000001", "project": pid, "conversation": "conv-1"}
    ps.attribute_run(conn, row)
    ps.attribute_run(conn, dict(row, conversation="conv-2"))
    conn.commit()
    assert conn.execute("SELECT project_id, conversation_id FROM cc_run_projects").fetchall() == [(pid, "conv-1")]
