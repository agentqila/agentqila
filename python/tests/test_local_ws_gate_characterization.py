"""Safety net for local-mode workspaces (plan 2026-11-19, phase L1): the scope + access gate's outcome for every
declared route x credential (admin, operator, viewer, custodian, a viewer who is workspace admin, pusher, anonymous)
x install mode, recorded from the code BEFORE the local-workspace work and compared after.

- shared mode: must be byte-identical (0 diffs). Needs a scratch Postgres (never ccdb).
- local mode with CC_LOCAL_WORKSPACES=off: identical, except the one intended closure (see _local_off_intended): a
  signed-in non-admin no longer passes an `account`-class route that its role permission alone let through.

Regenerate only with CC_RECORD_GOLDEN=1, and only to record an intended change of who may do what, never as part of a
refactor. The fixture is fixtures/access/gate_matrix_<mode>.json (one case per line)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from _scratch_pg import requires_postgres, scratch_dsn  # noqa: E402
import _gate_matrix as gm  # noqa: E402
from context_compiler.dashboard import scope  # noqa: E402

@pytest.fixture(autouse=True)
def _never_the_live_database(monkeypatch):
    """The machine's CC_METRICS_DSN points at the real database: no test here may reach it."""
    for name in ("CC_METRICS_DSN", "CC_PROXY_DSN", "CC_METRICS_DSN_FILE"):
        monkeypatch.delenv(name, raising=False)


FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "access"
RECORD = bool(os.environ.get("CC_RECORD_GOLDEN"))


def _fixture(name: str) -> Path:
    return FIXTURES / f"gate_matrix_{name}.json"


def _account_only_cases() -> set:
    """Case labels of the account-class routes (the closed gap)."""
    return {label for key in gm.routes() if scope.scope_class(key) == scope.ACCOUNT for label, _p, _h in gm.cases(key)}


def _compare(name: str, now: dict, intended=None) -> None:
    path = _fixture(name)
    if RECORD:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(gm.dump(now), encoding="utf-8")
        return
    want = json.loads(path.read_text(encoding="utf-8"))
    # A recorded case that disappeared is a change. A case that was not recorded is a route added to the table after the
    # fixture was written (other branches register routes): it has no "before" to compare with, so it must at least keep
    # the one outcome that can never change: an anonymous caller never gets a 200.
    assert not (set(want) - set(now)), sorted(set(want) - set(now))[:10]
    for label in sorted(set(now) - set(want)):
        assert not str(now[label].get("anonymous", "")).startswith("200"), (label, now[label].get("anonymous"))
    diffs = []
    for label, row in want.items():
        for cred, was in row.items():
            if now[label][cred] != was and not (intended and intended(label, cred, was, now[label][cred])):
                diffs.append((label, cred, was, now[label][cred]))
    assert not diffs, f"{len(diffs)} unexpected diffs of {sum(len(r) for r in want.values())}, first: {diffs[:6]}"


def _local_off_intended():
    accounts = _account_only_cases()

    def intended(label, cred, was, now):
        """Local mode used to pass an account-class route to any role its permission allowed; now only the admin role
        does (403 account_only). Nothing else may move."""
        return (label in accounts and cred in ("operator", "viewer", "custodian", "wsadmin")
                and was.startswith("200") and now == "403 account_only")
    return intended



def test_local_mode_with_workspaces_off_keeps_every_gate_outcome():
    app = gm.build_app("local", None, local_off=True)  # no database at all: local-off never reads one
    assert gm.misrouted(app) == []
    now = gm.compute(app, "local")
    _compare("local_off", now, _local_off_intended())


def _shared_world(dsn: str) -> None:
    """ws_default with the five accounts as members (wsadmin its workspace admin), and ws_other, empty."""
    import psycopg
    from context_compiler import catalog, catalog_store, department_store, workspace_store
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as conn:
        conn.execute(SCHEMA_SQL)
        catalog_store.ensure_schema(conn)
        catalog_store.apply_r2_migration(conn, [(gm.username(c), r, True) for c, r in gm.ACCOUNTS.items()])  # ws_default + members
        workspace_store.set_member(conn, "ws_default", gm.username("wsadmin"), "admin", "setup")
        conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name, created_by) VALUES ('ws_other', %s, 'Other', 'setup')",
                     (catalog.ORG_DEFAULT,))
        department_store.assign(conn, catalog.ORG_DEFAULT, "ws_other", department_store.default_department(conn, catalog.ORG_DEFAULT), "setup")
        conn.commit()


@requires_postgres
def test_shared_mode_keeps_every_gate_outcome(monkeypatch):
    from context_compiler.dashboard import server
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    with scratch_dsn("cc_gate") as dsn:
        _shared_world(dsn)
        db = server._get_db(dsn)
        app = gm.build_app("shared", db)
        assert gm.misrouted(app) == []
        now = gm.compute(app, "shared")
    _compare("shared", now)
