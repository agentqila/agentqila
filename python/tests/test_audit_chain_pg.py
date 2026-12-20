"""The audit log hash chain against a real (scratch) Postgres: appends, concurrent writers, tampering of every kind,
the unchained prefix and the head export. The encoding and the walk are Rust (cc_integrations::audit_chain, its own
unit tests); this file proves the database side: the head lock, the transaction, the schema step. Needs
CC_TEST_POSTGRES_DSN; the non-database checks at the top run without it."""
from __future__ import annotations

import threading

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

from context_compiler import audit_chain
from context_compiler.metrics import postgres as pg


def test_schema_sql_carries_the_chain_step_verbatim():
    assert audit_chain.CHAIN_DDL.strip().replace("\r\n", "\n") in pg.SCHEMA_SQL.replace("\r\n", "\n")


def test_a_failure_is_counted_and_logged_without_the_row(caplog):
    before = audit_chain.failures()["count"]
    with caplog.at_level("ERROR", logger="context_compiler.audit_chain"):
        audit_chain.note_failure("role_change", ValueError("secret detail"))
    assert audit_chain.failures()["count"] == before + 1
    assert audit_chain.failures()["last_action"] == "role_change"
    assert "role_change" in caplog.text and "ValueError" in caplog.text and "secret detail" not in caplog.text


psycopg = pytest.importorskip("psycopg")


@pytest.fixture
def db():
    with scratch_dsn("cc_audit") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(pg.SCHEMA_SQL)
            conn.commit()
        yield dsn


def _append(dsn, n, *, org=audit_chain.SESSION_ORG, prefix="a"):
    with psycopg.connect(dsn) as conn:
        for i in range(n):
            audit_chain.append(conn, action=f"{prefix}{i}", actor="alice", resource_id="/x", detail=f"d{i}", org=org)
        conn.commit()


def _super(dsn, sql, params=()):
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql, params)


@requires_postgres
def test_an_untouched_chain_verifies_and_exports_its_head(db):
    _append(db, 5)
    _append(db, 3, org="org-b", prefix="b")
    with psycopg.connect(db) as conn:
        out = audit_chain.verify(conn)
    assert out["status"] == "ok" and out["first_break"] is None
    by = {c["chain"]: c for c in out["chains"]}
    assert by[""]["rows"] == 5 and by["org-b"]["rows"] == 3
    assert len(out["head_export"]["lines"]) == 2 and len(out["head_export"]["digest"]) == 64


@requires_postgres
def test_a_changed_row_is_reported_by_id_without_its_contents(db):
    _append(db, 5)
    _super(db, "UPDATE cc_audit_log SET detail = 'tampered-secret' WHERE chain_seq = 3")
    with psycopg.connect(db) as conn:
        out = audit_chain.verify(conn)
        rid = conn.execute("SELECT id FROM cc_audit_log WHERE chain_seq = 3").fetchone()[0]
    assert out["status"] == "broken"
    assert out["first_break"]["reason"] == "row_hash_mismatch" and out["first_break"]["seq"] == 3
    assert out["first_break"]["id"] == rid
    assert "tampered-secret" not in str(out)
    assert out["head_export"] is None


@requires_postgres
def test_a_removed_middle_row_and_a_removed_tail_are_reported(db):
    _append(db, 5)
    _super(db, "DELETE FROM cc_audit_log WHERE chain_seq = 2")
    with psycopg.connect(db) as conn:
        assert audit_chain.verify(conn)["first_break"]["reason"] == "sequence_gap"
    _super(db, "UPDATE cc_audit_log SET chain_seq = chain_seq - 1 WHERE chain_seq > 2")  # re-number: still wrong
    with psycopg.connect(db) as conn:
        assert audit_chain.verify(conn)["status"] == "broken"
    with scratch_dsn("cc_audit") as other:
        with psycopg.connect(other) as conn:
            conn.execute(pg.SCHEMA_SQL)
            conn.commit()
        _append(other, 4)
        _super(other, "DELETE FROM cc_audit_log WHERE chain_seq = 4")
        with psycopg.connect(other) as conn:
            assert audit_chain.verify(conn)["first_break"]["reason"] == "tail_missing"


@requires_postgres
def test_rows_from_before_the_chain_are_an_unverified_prefix_and_a_later_plain_row_is_a_break():
    with scratch_dsn("cc_audit") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(pg.SCHEMA_SQL.split("-- Audit log hash chain")[0])  # everything before the chain step
            conn.execute("INSERT INTO cc_audit_log (action, actor) VALUES ('old1', 'a'), ('old2', 'b')")
            conn.commit()
            conn.execute(pg.SCHEMA_SQL)
            conn.commit()
        _append(dsn, 2)
        with psycopg.connect(dsn) as conn:
            out = audit_chain.verify(conn)
        assert out["status"] == "ok"
        assert out["unchained_prefix"]["rows_recorded"] == 2 and out["unchained_prefix"]["verified"] is False
        _super(dsn, "DELETE FROM cc_audit_log WHERE action = 'old1'")
        with psycopg.connect(dsn) as conn:
            assert audit_chain.verify(conn)["first_break"]["reason"] == "prefix_rows_changed"
        _super(dsn, "INSERT INTO cc_audit_log (action, actor) VALUES ('sneaky', 'x')")
        with psycopg.connect(dsn) as conn:
            out = audit_chain.verify(conn)
        assert out["status"] == "broken"
        assert "unchained_row" in str(out["first_break"]) or out["first_break"]["reason"] == "prefix_rows_changed"


@requires_postgres
def test_concurrent_writers_of_one_chain_get_one_gapless_sequence(db):
    errors = []

    def work(k):
        try:
            _append(db, 6, prefix=f"t{k}_")
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    threads = [threading.Thread(target=work, args=(k,)) for k in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors, errors
    with psycopg.connect(db) as conn:
        out = audit_chain.verify(conn)
        seqs = [r[0] for r in conn.execute("SELECT chain_seq FROM cc_audit_log ORDER BY chain_seq").fetchall()]
    assert out["status"] == "ok" and seqs == list(range(1, 37))


@requires_postgres
def test_a_rolled_back_transaction_undoes_the_row_and_the_head_together(db):
    _append(db, 2)
    with psycopg.connect(db) as conn:
        audit_chain.append(conn, action="never", actor="alice")
        conn.rollback()
    _append(db, 1, prefix="after")
    with psycopg.connect(db) as conn:
        out = audit_chain.verify(conn)
        rows = [r[0] for r in conn.execute("SELECT action FROM cc_audit_log ORDER BY chain_seq").fetchall()]
    assert out["status"] == "ok" and rows == ["a0", "a1", "after0"]


@requires_postgres
def test_the_verify_command_exits_zero_when_intact_and_one_when_broken(db):
    from context_compiler import cli
    _append(db, 3)
    lines = []
    assert cli.db_audit_verify(db, out=lines.append) == 0
    assert any(line.strip().startswith("cc-audit-head/v1") for line in lines)
    _super(db, "UPDATE cc_audit_log SET detail = 'tampered-secret' WHERE chain_seq = 2")
    lines = []
    assert cli.db_audit_verify(db, out=lines.append) == 1
    text = "\n".join(lines)
    assert "row_hash_mismatch" in text and "tampered-secret" not in text


@requires_postgres
def test_protect_is_a_dry_run_unless_yes_and_then_removes_update_and_delete(db):
    import uuid
    from context_compiler import cli
    role = f"cc_aud_app_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(db, autocommit=True) as conn:
        conn.execute(f"CREATE ROLE {role}")
        conn.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON cc_audit_log TO {role}")
    try:
        def can(priv):
            with psycopg.connect(db, autocommit=True) as conn:
                return conn.execute("SELECT has_table_privilege(%s, 'cc_audit_log', %s)", (role, priv)).fetchone()[0]
        lines = []
        assert cli.db_audit_protect(db, [role], yes=False, out=lines.append) == 0
        assert "dry run" in "\n".join(lines) and can("UPDATE") and can("DELETE")
        assert cli.db_audit_protect(db, [role], yes=True, out=lambda *_: None) == 0
        assert not can("UPDATE") and not can("DELETE") and can("INSERT") and can("SELECT")
        with psycopg.connect(db, autocommit=True) as conn:
            def on_heads(priv):
                return conn.execute("SELECT has_table_privilege(%s, 'cc_audit_chain_heads', %s)", (role, priv)).fetchone()[0]
            conn.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON cc_audit_chain_heads, cc_audit_chain_meta TO {role}")
        assert cli.db_audit_protect(db, [role], yes=True, out=lambda *_: None) == 0
        with psycopg.connect(db, autocommit=True) as conn:
            assert on_heads("SELECT") and not on_heads("INSERT") and not on_heads("UPDATE") and not on_heads("DELETE")
        # the application's own role can still run the verification walk
        with psycopg.connect(db, autocommit=True) as conn:
            conn.execute(f"SET ROLE {role}")
            assert audit_chain.verify(conn)["status"] in ("ok", "broken")
    finally:
        with psycopg.connect(db, autocommit=True) as conn:
            conn.execute(f"REVOKE ALL ON cc_audit_log, cc_audit_chain_heads, cc_audit_chain_meta FROM {role}")
            conn.execute(f"REVOKE ALL ON FUNCTION cc_audit_chain_lock(text), cc_audit_chain_advance(text, bigint, text) FROM {role}")
            conn.execute(f"DROP ROLE IF EXISTS {role}")


@requires_postgres
def test_a_row_with_row_hash_but_no_chain_seq_is_reported_and_the_schema_refuses_it(db):
    _append(db, 2)
    with pytest.raises(psycopg.errors.CheckViolation):
        _super(db, "INSERT INTO cc_audit_log (timestamp, action, actor, row_hash) VALUES ('2020-01-01', 'x', 'a', 'x')")
    # a constraint that is not there (or an older row): verify must still see the row
    _super(db, "ALTER TABLE cc_audit_log DROP CONSTRAINT cc_audit_chain_columns_together")
    _super(db, "INSERT INTO cc_audit_log (id, timestamp, action, actor, row_hash) "
               "VALUES (-5, '2020-01-01', 'role_change', 'alice', 'x')")
    with psycopg.connect(db) as conn:
        out = audit_chain.verify(conn)
    assert out["status"] == "broken"
    assert out["first_break"]["reason"] in ("unchained_row", "prefix_rows_changed")


@requires_postgres
def test_plain_rows_before_the_first_chained_row_are_part_of_the_prefix_later_ones_are_breaks():
    with scratch_dsn("cc_audit") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(pg.SCHEMA_SQL.split("-- Audit log hash chain")[0])
            conn.execute("INSERT INTO cc_audit_log (action, actor) VALUES ('old1', 'a')")
            conn.commit()
            conn.execute(pg.SCHEMA_SQL)
            conn.commit()
        with psycopg.connect(dsn) as conn:  # nothing chained yet: the log is intact
            assert audit_chain.verify(conn)["status"] == "ok"
        _super(dsn, "INSERT INTO cc_audit_log (action, actor) VALUES ('old-writer', 'a')")  # a rolling upgrade
        with psycopg.connect(dsn) as conn:
            assert audit_chain.verify(conn)["status"] == "ok"
        _append(dsn, 2)
        with psycopg.connect(dsn) as conn:
            out = audit_chain.verify(conn)
        assert out["status"] == "ok" and out["unchained_prefix"]["rows_recorded"] == 2
        _super(dsn, "INSERT INTO cc_audit_log (action, actor) VALUES ('too-late', 'a')")
        with psycopg.connect(dsn) as conn:
            assert audit_chain.verify(conn)["first_break"]["reason"] == "unchained_row"


def _tenant_roles(conn):
    from context_compiler import catalog_store, rls, runs
    conn.execute(runs.RUN_TABLES_SQL)
    catalog_store.ensure_schema(conn)
    rls.ensure_roles(conn)


@requires_postgres
def test_a_tenant_session_can_only_lock_and_move_its_own_chain(db):
    from context_compiler import rls
    with psycopg.connect(db, autocommit=True) as conn:
        _tenant_roles(conn)
        rls.enter_tenant(conn, "", "org-a")
        try:
            assert conn.execute("SELECT seq FROM cc_audit_chain_lock('org-a')").fetchone()[0] == 0
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT * FROM cc_audit_chain_lock('org-b')")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT cc_audit_chain_advance('org-b', 1, repeat('0', 64))")
        finally:
            conn.execute("RESET ROLE")


@requires_postgres
def test_a_tenant_session_without_a_single_org_can_still_append(db):
    from context_compiler import rls
    with psycopg.connect(db, autocommit=True) as conn:
        _tenant_roles(conn)
    with psycopg.connect(db) as conn:
        rls.enter_tenant(conn, "", "org-a,org-b")  # cc_audit_org() is NULL: the row cannot be read back by its writer
        try:
            audit_chain.append(conn, action="two_orgs", actor="alice")
            conn.commit()
        finally:
            rls.leave_tenant(conn, False)
    with psycopg.connect(db) as conn:
        assert audit_chain.verify(conn)["status"] == "ok"


@requires_postgres
def test_the_verify_route_walks_once_at_a_time_and_reuses_a_fresh_answer(db, monkeypatch):
    import time
    pytest.importorskip("fastapi")
    from context_compiler.dashboard import server
    from _dash import auth, local_client, make_user
    _append(db, 2)
    calls = []
    real = audit_chain.verify

    def slow(conn, **kw):
        calls.append(1)
        time.sleep(0.4)
        return real(conn, **kw)

    monkeypatch.setattr(audit_chain, "verify", slow)
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    app = server.create_app(db)
    client, hdr = local_client(app), auth(make_user(app, "admin").token)
    results = []
    threads = [threading.Thread(target=lambda: results.append(client.get("/api/audit/verify", headers=hdr)))
               for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert [r.status_code for r in results] == [200] * 4 and {r.json()["status"] for r in results} == {"ok"}
    assert len(calls) == 1
    assert client.get("/api/audit/verify", headers=hdr).status_code == 200 and len(calls) == 1
    monkeypatch.setattr(server, "AUDIT_VERIFY_TTL_S", 0.0)
    assert client.get("/api/audit/verify", headers=hdr).status_code == 200 and len(calls) == 2
