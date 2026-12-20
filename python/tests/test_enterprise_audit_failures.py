"""Audit availability must not look like an empty, healthy trail."""
import contextlib
from types import SimpleNamespace

import pytest

from context_compiler import key_management as km
from context_compiler.dashboard import server
from context_compiler.dashboard.auth import Role
from _dash import auth, make_user, remote_client


@pytest.mark.parametrize("available", [False, True])
def test_audit_endpoint_reports_unavailable_without_disclosing_database_error(monkeypatch, available):
    def broken(**kwargs):
        raise RuntimeError("private-database-details")

    db = SimpleNamespace(read_only=False, reap_stale_spans=lambda *a, **k: None, query_audit=broken)
    monkeypatch.setattr(server, "_get_db", lambda *a, **k: db if available else None)
    app = server.create_app("")
    admin = make_user(app, Role.ADMIN)
    response = remote_client(app).get("/api/audit", headers=auth(admin.token))
    assert response.status_code == 503
    assert response.json() == {"error": "audit_unavailable"}


def test_database_audit_failure_propagates_instead_of_returning_empty_rows():
    @contextlib.contextmanager
    def connection():
        raise RuntimeError("database unavailable")
        yield

    db = object.__new__(server._DashboardDB)
    db._pool = SimpleNamespace(connection=connection)
    with pytest.raises(RuntimeError, match="database unavailable"):
        db.query_audit(10)


def test_key_events_are_committed_with_org_and_without_extra_payload():
    calls = []
    class Connection:
        def execute(self, sql, args=None):
            if "pg_attribute" in sql:  # audit_chain._state: a table with the plain columns and no chain functions
                cols = ["action", "resource_id", "ip_address", "user_agent", "detail", "actor", "username", "org_id"]
                return SimpleNamespace(fetchone=lambda: (cols, False, False))
            calls.append((sql, args))
            return SimpleNamespace(fetchone=lambda: None)
        def commit(self):
            calls.append("committed")

    @contextlib.contextmanager
    def connection():
        yield Connection()

    ring = km.KeyRing(connection)
    ring._on_event({"op": "unwrap", "outcome": "ok", "key_id": "key-1", "cache_hit": True,
                    "context": "org=org-a|workspace=ws-a|column=content.text", "text": "never-store-this"})
    assert calls[-1] == "committed"
    assert calls[0][1][-1] == "org-a"
    assert "never-store-this" not in repr(calls)
    assert ring.counts["audit:persisted"] == 1


def test_failed_key_audit_is_counted():
    def unavailable(event):
        raise RuntimeError("sink down")
    ring = km.KeyRing(audit=unavailable)
    ring._on_event({"op": "unwrap", "outcome": "ok"})
    assert ring.counts["audit:failed"] == 1
    assert ring.counts["audit:persisted"] == 0


def test_rotation_never_authorizes_key_retirement_with_unverified_stores(monkeypatch):
    from context_compiler import envelope_rotation as rotation
    monkeypatch.setattr(km, "_rewrap_rows", lambda *a: {"rewrapped": 0, "failed": 0, "skipped": 0,
                                                      "scanned": 0, "last": "", "more": False})
    monkeypatch.setattr(rotation, "_batch", lambda *a: ([], False))
    result = rotation.rewrap(None, None, "org-a", {"key_version": 1}, None, 10, "")
    assert result["more"] is False
    assert result["safe_to_retire_old_key"] is False
    assert result["coverage_complete"] is False
    assert "prompt_versions" in result["unverified_stores"]
