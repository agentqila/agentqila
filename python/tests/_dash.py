"""Dashboard test clients (a peer on this machine, or a remote one) and users of any role. No port is bound."""
from __future__ import annotations

import contextlib
import secrets
from types import SimpleNamespace

from fastapi.testclient import TestClient

from _isolate import ensure_throwaway, in_real_state
from context_compiler.dashboard.auth import create_token

ensure_throwaway()  # also when imported outside python/tests (no conftest.py): users never reach the real store

LOCAL = {"base_url": "http://127.0.0.1:8741", "client": ("127.0.0.1", 50000)}
REMOTE = {"base_url": "http://dash.example:8741", "client": ("203.0.113.7", 50000)}


class AlertJobsStub:
    """Mix into a fake dashboard database: create_app hands `_db.alert_job_connection` to the scheduled alert evaluator,
    which a fake never runs (the loop only starts in shared mode). Like the real one it is a context manager."""

    @contextlib.contextmanager
    def alert_job_connection(self):
        raise RuntimeError("the scheduled alert evaluator is not run against a fake database")
        yield


def local_client(app, **kw) -> TestClient:
    return TestClient(app, raise_server_exceptions=False, **LOCAL, **kw)


def remote_client(app, **kw) -> TestClient:
    return TestClient(app, raise_server_exceptions=False, **REMOTE, **kw)


def _enrol_like_a_restart(app) -> None:
    """A local install with the workspace hierarchy on makes an account created through the dashboard a member of
    ws_default (the route does it) and picks up one made in the user store on the next start (the upgrade step): a
    test that writes the store directly does what the next start would do, so a request of that account is not a
    non-member's 404 `workspace_not_found`. A no-op without a database, in shared mode or with the hierarchy off."""
    db = getattr(app.state, "database", lambda: None)()
    if db is None or getattr(db, "read_only", True) or not hasattr(db, "mirror_users") \
            or getattr(app.state, "install_mode", "") != "local" or not getattr(app.state, "workspace_ui", False):
        return
    db.mirror_users(app.state.users)
    if hasattr(db, "local_workspaces_upgrade"):  # a fake database may not implement the upgrade step (the app guards it the same way)
        db.local_workspaces_upgrade(app.state.users)


def make_user(app, role: str, enrol: bool = True) -> SimpleNamespace:
    """A new user of `role` in the app's store: `.name`, `.password`, `.token`. `enrol=False` leaves the account out of
    ws_default (a test of an account that belongs to no workspace)."""
    store_path = getattr(app.state.users, "_path", None)
    if store_path is None or in_real_state(store_path):
        raise RuntimeError("refusing to add a test user to the real ~/.context-compiler users file: build the app "
                           "after importing _dash (or under python/tests), so it gets the throwaway store")
    name, password = f"{role}-{secrets.token_hex(4)}", secrets.token_urlsafe(18)
    app.state.users.create_user(name, password, role)
    if enrol:
        _enrol_like_a_restart(app)
    return SimpleNamespace(name=name, password=password, token=create_token(name, role))


def auth(token: str) -> dict:
    return {"Authorization": "Bearer " + token}
