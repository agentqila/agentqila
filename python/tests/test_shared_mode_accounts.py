"""Where shared mode reads accounts. Decision (docs/handoff/fix-small/decisions.md D2): the password hashes live only in
the users file (CC_DASHBOARD_USERS_PATH) in BOTH modes; Postgres holds the mirrored principals (identity, status, grants),
never a credential. Shared mode therefore signs in from that file, and the docs say so."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import make_user, remote_client  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


def test_shared_mode_signs_in_from_the_users_file(monkeypatch):
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    monkeypatch.setattr(server, "_get_db", lambda dsn: None)
    app = server.create_app("")
    assert app.state.install_mode == "shared"
    u = make_user(app, Role.VIEWER)
    c = remote_client(app)
    ok = c.post("/api/auth/login", json={"username": u.name, "password": u.password})
    assert ok.status_code == 200 and ok.json()["username"] == u.name
    assert c.post("/api/auth/login", json={"username": u.name, "password": "not-it-at-all-1"}).status_code == 401
    assert c.post("/api/auth/login", json={"username": "ghost", "password": u.password}).status_code == 401


def test_no_credential_is_stored_in_postgres():
    for name in ("schema.sql",):
        for f in (ROOT / "python" / "context_compiler").rglob(name):
            assert not re.search(r"password_hash|password", f.read_text(encoding="utf-8"), re.I), f
    assert "password_hash" not in (ROOT / "python/context_compiler/workspace_store.py").read_text(encoding="utf-8")


def test_docs_do_not_claim_accounts_are_postgres_rows():
    text = (ROOT / "docs/security.md").read_text(encoding="utf-8")
    assert "this file does not\nexist" not in text and "accounts are rows in Postgres" not in text
