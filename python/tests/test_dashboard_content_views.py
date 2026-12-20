"""Content views when storage is off, legacy raw rows, and restore through the vault (spec S6)."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from context_compiler import dashboard  # noqa: E402
from context_compiler.content_protect import CONTENT_VAULT_SCOPE, protect_pair  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402
from _leak_corpus import CORPUS, EMAIL, PII_ONLY, TEXT  # noqa: E402
from _scratch_pg import requires_postgres, scratch_dsn  # noqa: E402

KEY_E, KEY_V = "ab" * 32, "cd" * 32
P1 = "11111111-1111-1111-1111-111111111111"


class ContentDB:
    read_only = False

    def __init__(self, rows=None, vault=None):
        self.rows, self.vault, self.audit = rows or {}, vault or {}, []

    def reap_stale_spans(self, *a, **k):
        return 0

    def log_audit(self, **kw):
        self.audit.append(kw)

    def query_content(self, pid):
        r = self.rows.get(pid)
        return None if r is None else {"original": r[0], "compressed": r[0], "original_tokens": 1,
                                       "compressed_tokens": 1, "source_type": "tool", "source_name": "Read",
                                       "protection": r[1], "restorable": r[2]}

    def query_content_for_restore(self, pid):
        r = self.rows.get(pid)
        return None if r is None else (r[0], r[1], r[2])

    def vault_get(self, scope, token):
        return self.vault.get(token) if scope == CONTENT_VAULT_SCOPE else None

    def query_compliance_rows(self, limit):
        return [(pid, "tool", "Read", 10, 5, None, r[1], r[2]) for pid, r in self.rows.items()]

    def query_restorable_content(self, limit):
        return [(pid, r[0], r[0]) for pid, r in self.rows.items() if r[1] == "tokenized" and r[2]]

    def content_counts(self):
        return {"rows": len(self.rows), "legacy_rows": 0, "by_protection": {}}


def _app(monkeypatch, db, proxy=None):
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    monkeypatch.setattr(server, "_proxy_status", lambda: proxy or {"reachable": False})
    return server.create_app("")


def _tokenized_db(monkeypatch):
    monkeypatch.setenv("CC_ENCRYPTION_KEY", KEY_E)
    vault = {}
    p = protect_pair(PII_ONLY, PII_ONLY, vault_key=KEY_V, vault_store=vault)
    assert p.protection == "tokenized" and p.restorable
    return ContentDB({P1: (p.original, "tokenized", True)}, vault)


def test_missing_content_says_storage_is_off(monkeypatch):
    app = _app(monkeypatch, ContentDB())
    a = make_user(app, Role.ADMIN)
    r = remote_client(app).get(f"/api/content/{P1}", headers=auth(a.token))
    assert r.status_code == 200 and r.json()["stored"] is False
    assert "CC_PROXY_STORE_CONTENT" in r.json()["error"]


def test_stored_content_is_marked_with_its_protection(monkeypatch):
    app = _app(monkeypatch, ContentDB({P1: ("[EMAIL_1] hi", "redacted", False)}))
    a = make_user(app, Role.ADMIN)
    body = remote_client(app).get(f"/api/content/{P1}", headers=auth(a.token)).json()
    assert body["stored"] is True and body["protection"] == "redacted" and body["original"] == "[EMAIL_1] hi"


def test_restore_through_the_vault_needs_a_reason_and_is_audited(monkeypatch):
    db = _tokenized_db(monkeypatch)
    app = _app(monkeypatch, db)
    a = make_user(app, Role.ADMIN)
    c = remote_client(app)
    assert c.post(f"/api/content/{P1}/restore", headers=auth(a.token), json={}).status_code == 400
    r = c.post(f"/api/content/{P1}/restore", headers=auth(a.token), json={"reason": "incident 42"})
    assert r.status_code == 200, r.text
    assert r.json()["original"] == PII_ONLY and r.json()["complete"] is True
    row = [x for x in db.audit if x["action"] == "restore_content"][0]
    assert row["actor"] == a.name and "incident 42" in row["detail"] and row["resource_id"] == P1


@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR])
def test_restore_is_admin_only(monkeypatch, role):
    app = _app(monkeypatch, _tokenized_db(monkeypatch))
    u = make_user(app, role)
    r = remote_client(app).post(f"/api/content/{P1}/restore", headers=auth(u.token), json={"reason": "x"})
    assert r.status_code == 403


def test_redacted_rows_cannot_be_restored(monkeypatch):
    app = _app(monkeypatch, ContentDB({P1: ("[EMAIL_1]", "redacted", False)}))
    a = make_user(app, Role.ADMIN)
    r = remote_client(app).post(f"/api/content/{P1}/restore", headers=auth(a.token), json={"reason": "x"})
    assert r.status_code == 409 and "not kept" in r.json()["reason"]


def test_restore_without_the_key_is_refused(monkeypatch):
    app = _app(monkeypatch, _tokenized_db(monkeypatch))
    monkeypatch.delenv("CC_ENCRYPTION_KEY")
    a = make_user(app, Role.ADMIN)
    r = remote_client(app).post(f"/api/content/{P1}/restore", headers=auth(a.token), json={"reason": "x"})
    assert r.status_code == 409 and "CC_ENCRYPTION_KEY" in r.json()["reason"] and EMAIL not in r.text


def test_restore_with_a_wrong_key_is_refused(monkeypatch):
    app = _app(monkeypatch, _tokenized_db(monkeypatch))
    monkeypatch.setenv("CC_ENCRYPTION_KEY", "ef" * 32)
    a = make_user(app, Role.ADMIN)
    r = remote_client(app).post(f"/api/content/{P1}/restore", headers=auth(a.token), json={"reason": "x"})
    assert r.status_code == 409 and r.json()["reason"] == "decrypt_failed" and EMAIL not in r.text


def test_missing_vault_entry_is_reported_incomplete(monkeypatch):
    db = _tokenized_db(monkeypatch)
    db.vault.clear()
    app = _app(monkeypatch, db)
    a = make_user(app, Role.ADMIN)
    r = remote_client(app).post(f"/api/content/{P1}/restore", headers=auth(a.token), json={"reason": "x"})
    assert r.status_code == 200 and r.json()["complete"] is False and r.json()["unresolved"] == 1


def test_compliance_is_honest_about_restore(monkeypatch):
    db = _tokenized_db(monkeypatch)
    db.rows["22222222-2222-2222-2222-222222222222"] = ("[EMAIL_1]", "redacted", False)
    app = _app(monkeypatch, db)
    v = make_user(app, Role.VIEWER)
    body = remote_client(app).get("/api/compliance", headers=auth(v.token)).json()
    by = {p["packet_id"]: p for p in body["proofs"]}
    assert body["vault_key"] is True
    assert by[P1]["restorable"] is True and by[P1]["restore_note"] == "restorable through the vault"
    assert by["22222222-2222-2222-2222-222222222222"]["restorable"] is False
    assert "not kept" in by["22222222-2222-2222-2222-222222222222"]["restore_note"]


def test_compliance_without_the_key_says_how_to_restore(monkeypatch):
    db = _tokenized_db(monkeypatch)
    monkeypatch.delenv("CC_ENCRYPTION_KEY")
    app = _app(monkeypatch, db)
    a = make_user(app, Role.ADMIN)
    c = remote_client(app)
    proof = c.get("/api/compliance", headers=auth(a.token)).json()["proofs"][0]
    assert proof["restorable"] is False and "CC_ENCRYPTION_KEY" in proof["restore_note"]
    v = c.post("/api/compliance/verify", headers=auth(a.token)).json()
    assert v["verified"] == 0 and v["unverifiable"] == 1 and "CC_ENCRYPTION_KEY" in v["reason"]


def test_verify_really_decrypts(monkeypatch):
    app = _app(monkeypatch, _tokenized_db(monkeypatch))
    a = make_user(app, Role.ADMIN)
    c = remote_client(app)
    assert c.post("/api/compliance/verify", headers=auth(a.token)).json() == {
        "verified": 1, "failed": 0, "incomplete": 0, "total": 1}
    monkeypatch.setenv("CC_ENCRYPTION_KEY", "ef" * 32)
    assert c.post("/api/compliance/verify", headers=auth(a.token)).json()["failed"] == 1


def test_content_storage_status_says_what_the_proxy_records(monkeypatch):
    off = {"reachable": True, "recording": {"store_content": False, "content_protection": None, "debug_log": False}}
    app = _app(monkeypatch, ContentDB(), proxy=off)
    v = make_user(app, Role.VIEWER)
    body = remote_client(app).get("/api/content-storage", headers=auth(v.token)).json()
    assert body["message"].startswith("Content storage is off") and body["recording"]["store_content"] is False
    app2 = _app(monkeypatch, ContentDB())
    v2 = make_user(app2, Role.VIEWER)
    assert "did not report" in remote_client(app2).get("/api/content-storage", headers=auth(v2.token)).json()["message"]


OLD_CONTENT_DDL = """CREATE TABLE cc_content (packet_id UUID PRIMARY KEY, original_text TEXT NOT NULL,
    compressed_text TEXT NOT NULL, original_tokens INTEGER NOT NULL, compressed_tokens INTEGER NOT NULL,
    source_type VARCHAR(20) NOT NULL, source_name VARCHAR(255), created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())"""


def _old_db_with_a_raw_row(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        conn.execute(OLD_CONTENT_DDL)
        conn.execute("INSERT INTO cc_content VALUES (%s, %s, %s, 1, 1, 'tool', 'Read')", (P1, TEXT, TEXT))
        conn.commit()


@requires_postgres
def test_legacy_rows_are_redacted_on_read():
    from context_compiler.dashboard.server import _DashboardDB
    with scratch_dsn() as dsn:
        _old_db_with_a_raw_row(dsn)
        for read_only in (True, False):  # a read-only dashboard does not migrate, and still never shows raw text
            db = _DashboardDB(dsn, read_only=read_only)
            try:
                one = db.query_content(P1)
                batch = db.query_content_batch([P1])[P1]
                for view in (one, batch):
                    assert view["protection"] == "legacy" and view["restorable"] is False
                    assert not any(v in view["original"] or v in view["compressed"] for v in CORPUS)
            finally:
                db._pool.close()


@requires_postgres
def test_redact_legacy_content_rewrites_rows_in_place(monkeypatch, capsys):
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    with scratch_dsn() as dsn:
        _old_db_with_a_raw_row(dsn)
        monkeypatch.setattr(dashboard, "_config_paths", lambda: [])
        dashboard.main(["--redact-legacy-content", "--dsn", dsn])
        assert "Redacted 1 " in capsys.readouterr().out
        with psycopg.connect(dsn) as conn:
            original, protection = conn.execute("SELECT original_text, protection FROM cc_content").fetchone()
        assert protection == "redacted" and not any(v in original for v in CORPUS)
        db = _DashboardDB(dsn)
        try:
            assert db.redact_legacy_content() == 0
            db.content_counts()  # starts the background count (dashboard/count_cache.py)
            db._count_cache().wait()
            c = db.content_counts()
            assert {k: c[k] for k in ("rows", "legacy_rows", "by_protection", "counts_state")} ==                 {"rows": 1, "legacy_rows": 0, "by_protection": {"redacted": 1}, "counts_state": "fresh"}
        finally:
            db._pool.close()


def test_mixed_secret_and_pii_row_is_tokenized_but_not_restorable(monkeypatch):
    """The restore signal is the restorable column, never the protection label."""
    monkeypatch.setenv("CC_ENCRYPTION_KEY", KEY_E)
    vault = {}
    mixed = PII_ONLY + " key " + "AK" + "IA" + "ABCDEFGHIJKLMNOP"
    p = protect_pair(mixed, mixed, vault_key=KEY_V, vault_store=vault)
    assert p.protection == "tokenized" and not p.restorable
    db = ContentDB({P1: (p.original, "tokenized", False)}, vault)
    app = _app(monkeypatch, db)
    a = make_user(app, Role.ADMIN)
    r = remote_client(app).post(f"/api/content/{P1}/restore", headers=auth(a.token), json={"reason": "why"})
    assert r.status_code == 409 and r.json()["restored"] is False
    assert EMAIL not in r.text
    row = [x for x in db.audit if x["action"] == "restore_refused"]
    assert row and "reason=why" in row[0]["detail"]
    body = remote_client(app).get("/api/compliance", headers=auth(a.token)).json()["proofs"][0]
    assert body["restorable"] is False and "not losslessly" in body["restore_note"]


def test_refused_restore_is_audited_with_its_reason(monkeypatch):
    db = ContentDB({P1: ("[EMAIL_1]", "redacted", False)})
    app = _app(monkeypatch, db)
    a = make_user(app, Role.ADMIN)
    remote_client(app).post(f"/api/content/{P1}/restore", headers=auth(a.token), json={"reason": "audit me"})
    row = [x for x in db.audit if x["action"] == "restore_refused"][0]
    assert row["actor"] == a.name and "audit me" in row["detail"] and row["resource_id"] == P1


def test_restore_route_permissions():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    assert ROUTE_PERMISSIONS[("POST", "/api/content/{packet_id}/restore")] == "restore"
    assert ROUTE_PERMISSIONS[("GET", "/api/content-storage")] == "read"


P2 = "22222222-2222-2222-2222-222222222222"


@requires_postgres
def test_gate_failure_keeps_committed_batches_and_leaves_the_rest(monkeypatch, capsys):
    import psycopg
    from context_compiler import _core
    from context_compiler.dashboard.server import RedactionFailed, _DashboardDB
    with scratch_dsn() as dsn:
        _old_db_with_a_raw_row(dsn)
        with psycopg.connect(dsn) as conn:
            conn.execute("INSERT INTO cc_content VALUES (%s, %s, %s, 1, 1, 'tool', 'Read')", (P2, TEXT, TEXT))
            conn.commit()
        real, calls = _core.safety_protect_for_storage, []

        def second_fails(*a, **k):
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("gate down")
            return real(*a, **k)
        monkeypatch.setattr(_core, "safety_protect_for_storage", second_fails)
        db = _DashboardDB(dsn)
        try:
            with pytest.raises(RedactionFailed) as e:
                db.redact_legacy_content(batch=1)
            assert e.value.done == 1
        finally:
            db._pool.close()
        with psycopg.connect(dsn) as conn:
            rows = conn.execute("SELECT original_text, protection FROM cc_content").fetchall()
        assert sorted(p or "" for _t, p in rows) == ["", "redacted"]
        assert [t for t, p in rows if p is None] == [TEXT]
        assert not any(v in t for t, p in rows if p == "redacted" for v in CORPUS)
        # through the CLI: its own message, exit 2
        calls.clear()
        monkeypatch.setattr(_core, "safety_protect_for_storage", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
        monkeypatch.setattr(dashboard, "_config_paths", lambda: [])
        with pytest.raises(SystemExit) as ex:
            dashboard.main(["--redact-legacy-content", "--dsn", dsn])
        assert ex.value.code == 2
        assert "redaction failed after 0 row(s) redacted; remaining rows unchanged" in capsys.readouterr().out


@requires_postgres
def test_database_error_has_its_own_message(monkeypatch, capsys):
    from context_compiler.dashboard.server import _DashboardDB
    with scratch_dsn() as dsn:
        _old_db_with_a_raw_row(dsn)
        monkeypatch.setattr(dashboard, "_config_paths", lambda: [])
        monkeypatch.setattr(_DashboardDB, "redact_legacy_content",
                            lambda self, batch=500: (_ for _ in ()).throw(
                                __import__("context_compiler.dashboard.server", fromlist=["x"]).RedactionDbError("LockNotAvailable")))
        with pytest.raises(SystemExit) as ex:
            dashboard.main(["--redact-legacy-content", "--dsn", dsn])
        assert ex.value.code == 2
        out = capsys.readouterr().out
        assert "database error: LockNotAvailable; remaining rows unchanged" in out and "redaction failed" not in out


def test_commit_and_rollback_failures_are_database_errors():
    """A failing commit (or a rollback on a dead connection) maps to RedactionDbError, not a raw driver error."""
    from contextlib import contextmanager
    from context_compiler.dashboard.server import RedactionDbError, _DashboardDB

    class _Rows:
        def fetchall(self):
            return []

    class _Conn:
        def execute(self, *a, **k):
            return _Rows()

        def commit(self):
            raise ConnectionError("server closed the connection")

        def rollback(self):
            raise ConnectionError("connection is closed")

    class _Pool:
        @contextmanager
        def connection(self):
            yield _Conn()

    db = object.__new__(_DashboardDB)
    db.read_only, db._pool = False, _Pool()
    with pytest.raises(RedactionDbError) as e:
        db.redact_legacy_content()
    assert "ConnectionError" in str(e.value)

    class _BadPool:
        @contextmanager
        def connection(self):
            raise TimeoutError("pool exhausted")
            yield  # pragma: no cover

    db._pool = _BadPool()
    with pytest.raises(RedactionDbError):
        db.redact_legacy_content()


@requires_postgres
def test_redact_legacy_cli_refuses_when_read_only(monkeypatch, capsys):
    from context_compiler.dashboard.server import _DashboardDB
    monkeypatch.setattr(dashboard, "_config_paths", lambda: [])
    monkeypatch.setenv("CC_DASHBOARD_READ_ONLY", "1")
    with scratch_dsn() as dsn:
        _old_db_with_a_raw_row(dsn)
        with pytest.raises(SystemExit) as ex:
            dashboard.main(["--redact-legacy-content", "--dsn", dsn])
        assert ex.value.code == 2 and "dashboard is read-only; refusing to redact" in capsys.readouterr().out
        db = _DashboardDB(dsn, read_only=True)
        try:
            with pytest.raises(PermissionError):
                db.redact_legacy_content()
        finally:
            db._pool.close()
        monkeypatch.delenv("CC_DASHBOARD_READ_ONLY")
        monkeypatch.setattr(_DashboardDB, "__init__", lambda self, dsn, read_only=False: (_ for _ in ()).throw(PermissionError("x")))
        with pytest.raises(PermissionError):
            _DashboardDB(dsn)


def test_restore_audit_failure_returns_no_plaintext(monkeypatch):
    db = _tokenized_db(monkeypatch)
    app = _app(monkeypatch, db)
    a = make_user(app, Role.ADMIN)

    def boom(**kw):
        if kw["action"] == "restore_content":
            raise RuntimeError("audit down")
        db.audit.append(kw)
    db.log_audit = boom
    r = remote_client(app).post(f"/api/content/{P1}/restore", headers=auth(a.token), json={"reason": "x"})
    assert r.status_code == 503 and "nothing restored" in r.json()["error"] and EMAIL not in r.text


def test_restore_is_refused_on_a_read_only_database(monkeypatch):
    db = _tokenized_db(monkeypatch)
    db.read_only = True
    app = _app(monkeypatch, db)
    a = make_user(app, Role.ADMIN)
    r = remote_client(app).post(f"/api/content/{P1}/restore", headers=auth(a.token), json={"reason": "x"})
    assert r.status_code == 409 and "read-only" in r.json()["error"] and EMAIL not in r.text


def test_restore_body_is_bounded(monkeypatch):
    app = _app(monkeypatch, _tokenized_db(monkeypatch))
    a = make_user(app, Role.ADMIN)
    c = remote_client(app)
    r = c.post(f"/api/content/{P1}/restore", headers=auth(a.token), json={"reason": "x" * 401})
    assert r.status_code == 400 and r.json()["error"] == "reason too long (max 400)"
    r = c.post(f"/api/content/{P1}/restore", headers=auth(a.token), json={"reason": "x", "pad": "y" * 5000})
    assert r.status_code == 413


def test_successful_restore_audit_records_completeness(monkeypatch):
    db = _tokenized_db(monkeypatch)
    db.vault.clear()
    app = _app(monkeypatch, db)
    a = make_user(app, Role.ADMIN)
    remote_client(app).post(f"/api/content/{P1}/restore", headers=auth(a.token), json={"reason": "r"})
    d = [x for x in db.audit if x["action"] == "restore_content"][0]["detail"]
    assert "complete=false" in d and "unresolved=1" in d


@requires_postgres
def test_security_schema_adds_content_columns_unless_read_only():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    with scratch_dsn() as dsn:
        _old_db_with_a_raw_row(dsn)
        ro = _DashboardDB(dsn, read_only=True)
        ro._pool.close()
        with psycopg.connect(dsn) as conn:
            cols = {r[0] for r in conn.execute("SELECT column_name FROM information_schema.columns "
                                               "WHERE table_name='cc_content'").fetchall()}
        assert "protection" not in cols
        rw = _DashboardDB(dsn)
        rw._pool.close()
        with psycopg.connect(dsn) as conn:
            cols = {r[0] for r in conn.execute("SELECT column_name FROM information_schema.columns "
                                               "WHERE table_name='cc_content'").fetchall()}
        assert {"protection", "restorable"} <= cols

