"""Scoped alert channels on a scratch Postgres database: the routing step of RuleActionRunner._notify (workspace >
department > org, route match, fallback_only), and the scope_kind CHECK constraints of the tables that gained the
department rung (they accept 'department' and still refuse anything else). Decisions are Rust's
(cc_policy::scope_ladders); these tests check that rows reach it through the runner and come back."""
from __future__ import annotations

import contextlib
import json
import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store
from context_compiler import rule_actions as ra
from context_compiler import workspace_store as ws

pytestmark = requires_postgres

USERS = [("alice", "admin", True)]


@pytest.fixture
def conn():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_chan") as dsn, psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        c.commit()
        yield c


def _dept(c, dep: str) -> str:
    c.execute("INSERT INTO cc_departments (department_id, org_id, name, created_by) VALUES (%s, 'org_default', %s, 'alice')",
              (dep, dep))
    return dep


def _workspace(c, name: str, dep: str = None) -> str:
    wid = ws.create_workspace(c, name, "", [], None, [], [], False, "alice", dep)
    c.commit()
    return wid


def _run(c, workspace_id: str) -> str:
    rid = str(uuid.uuid4())
    c.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id) VALUES (%s, %s, 'alice')", (rid, workspace_id))
    c.commit()
    return rid


def _put(c, cid: str, scope_kind: str = "org", scope_id: str = "", route: str = "", fallback_only: bool = False,
         enabled: bool = True) -> None:
    ch = ra.merge_channel(cid, "statusline", {}, None, {"scope_kind": scope_kind, "scope_id": scope_id, "route": route,
                                                        "fallback_only": fallback_only})
    c.execute(ra.CHANNEL_UPSERT_SQL, (ch["id"], ch["kind"], json.dumps(ch["config"]), ch["scope_kind"], ch["scope_id"],
                                      ch["fallback_only"], ch["route"]))
    c.commit()


class _Pool:
    """The runner's `.connection(timeout=)` over the test's own connection."""

    def __init__(self, c):
        self.c = c

    @contextlib.contextmanager
    def connection(self, timeout=None):
        yield self.c


def _routed(c, channel: str, run_id: str = "") -> list:
    """The channel ids one notify action on `channel` reaches (the runner's own _notify; the send is recorded)."""
    rows = c.execute("SELECT id, kind, config FROM cc_rule_channels").fetchall()
    chans = ra.channels_from_rows(rows, c.execute(ra.CHANNEL_SCOPES_SQL).fetchall())
    runner = ra.RuleActionRunner(_Pool(c), lambda: chans, start=False)
    sent: list = []
    runner._notify_one = lambda rec, f, ctx, action, ch, cid, rule_id: sent.append(cid) or "done"
    f = {"rule_id": "r1", "actions": [{"type": "notify", "channel": channel}]}
    outcome = runner._notify(ra._Rec(f, {"root_run_id": run_id} if run_id else {}, runner), 0)
    return sent if sent else [outcome]


def test_an_alert_reaches_workspace_then_department_then_org_channels_of_its_route(conn):
    dep = _dept(conn, "dep_fin")
    w1, w2, w3 = _workspace(conn, "Fin One", dep), _workspace(conn, "Fin Two", dep), _workspace(conn, "Elsewhere")
    _put(conn, "ops")  # org channel, id doubles as the route
    _put(conn, "ops-dept", "department", dep, route="ops")
    _put(conn, "ops-w1", "workspace", w1, route="ops")
    _put(conn, "other-dept", "department", dep, route="pager")  # another route: never applies
    assert _routed(conn, "ops", _run(conn, w1)) == ["ops-w1", "ops-dept", "ops"]
    assert _routed(conn, "ops", _run(conn, w2)) == ["ops-dept", "ops"]  # same department, no own channel
    assert _routed(conn, "ops", _run(conn, w3)) == ["ops"]  # another department's channels never apply
    assert _routed(conn, "pager", _run(conn, w1)) == ["other-dept"]


def test_an_org_channel_marked_fallback_only_receives_an_alert_only_when_nothing_lower_applied(conn):
    dep = _dept(conn, "dep_fb")
    w1, w3 = _workspace(conn, "In dept", dep), _workspace(conn, "Elsewhere")
    _put(conn, "ops-team", "department", dep, route="ops")
    _put(conn, "ops-all", "org", route="ops")
    _put(conn, "ops-fallback", "org", route="ops", fallback_only=True)
    assert _routed(conn, "ops", _run(conn, w1)) == ["ops-team", "ops-all"]  # the fallback one stays out
    assert _routed(conn, "ops", _run(conn, w3)) == ["ops-all", "ops-fallback"]  # nothing lower applied
    assert _routed(conn, "ops") == ["ops-all", "ops-fallback"]  # a firing without a run: workspace unknown, org only


def test_an_unknown_route_is_skipped_and_without_scoped_channels_the_single_channel_path_runs(conn):
    dep = _dept(conn, "dep_none")
    w1 = _workspace(conn, "W", dep)
    _put(conn, "ops")
    # no scoped channel exists: the old path, the named channel only (a plain id is its own route)
    assert _routed(conn, "ops", _run(conn, w1)) == ["ops"]
    assert _routed(conn, "nope", _run(conn, w1)) == ["skipped: unknown channel"]
    _put(conn, "ops-w", "workspace", w1, route="ops")  # now channels are scoped: the engine routes
    assert _routed(conn, "nope", _run(conn, w1)) == ["skipped: unknown channel"]
    assert _routed(conn, "ops", _run(conn, w1)) == ["ops-w", "ops"]


@pytest.mark.parametrize("table,cols,vals", [
    ("cc_rule_channels", "id, kind", "'{k}x', 'desktop'"),
    ("cc_extensions", "extension_id, version, name, kind", "'acme.{k}x', '1.0.0', 'n', 'pack'"),
    ("cc_integration_connectors", "connector_id, org_id, kind, name", "'{k}x', 'org_default', 'alert_slack', 'n'"),
])
def test_scope_kind_checks_accept_department_and_refuse_anything_else(conn, table, cols, vals):
    import psycopg
    defs = [r[0] for r in conn.execute(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = %s::regclass AND contype = 'c' "
        "AND pg_get_constraintdef(oid) LIKE '%%scope_kind%%'", (table,))]
    assert len(defs) == 1, defs
    for ok in ("org", "workspace", "department"):
        assert f"'{ok}'" in defs[0], (table, ok, defs[0])
    for i, kind in enumerate(("department", "team", "Department", "department ", "", "org; DROP")):
        stmt = f"INSERT INTO {table} ({cols}, scope_kind) VALUES ({vals.format(k=f'k{i}')}, %s)"
        if kind == "department":
            conn.execute(stmt, (kind,))
            conn.commit()
        else:
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(stmt, (kind,))
            conn.rollback()


def _user(c, name: str) -> dict:
    c.execute("INSERT INTO cc_principals (principal_id, kind, status, display_name) VALUES (%s, 'user', 'active', %s) "
              "ON CONFLICT DO NOTHING", (name, name))
    c.commit()
    return {"sub": name, "role": "viewer"}


def test_delegated_admission_of_channel_routes_is_limited_to_the_callers_own_scope(conn):
    from context_compiler import delegated_access as da, delegation_store
    dep_a, dep_b = _dept(conn, "dep_a"), _dept(conn, "dep_b")
    wa, wb = _workspace(conn, "In A", dep_a), _workspace(conn, "In B", dep_b)
    dana, wendy, nobody = _user(conn, "dana"), _user(conn, "wendy"), _user(conn, "nobody")
    delegation_store.create(conn, "org_default", {"principal_id": "dana", "role": "department_admin", "scope_kind": "department",
                                                  "scope_id": dep_a}, "alice", "org_admin")
    conn.commit()
    _put(conn, "org-ch")
    _put(conn, "a-dept", "department", dep_a, route="ops")
    _put(conn, "b-dept", "department", dep_b, route="ops")
    wa_admin = lambda w: w == wa  # noqa: E731 - the catalog's workspace-admin fact for wendy
    never = lambda w: False  # noqa: E731

    def post(who, scope_kind, scope_id="", cid="new-ch", ws_admin=never):
        body = json.dumps({"id": cid, "kind": "statusline", "config": {}, "scope_kind": scope_kind, "scope_id": scope_id}).encode()
        return da.admit(conn, who, ("POST", "/api/rules/channels"), {}, body, ws_admin)

    def call(who, method, path, cid, ws_admin=never):
        return da.admit(conn, who, (method, path), {"cid": cid}, None, ws_admin)

    assert post(dana, "department", dep_a)["allowed"]  # its own department
    assert post(dana, "workspace", wa)["allowed"]  # a workspace of its department
    assert not post(dana, "department", dep_b)["allowed"]  # another department
    assert not post(dana, "workspace", wb)["allowed"]
    assert post(dana, "org")["reason"] == "org_level_needs_org_admin"  # organization channels stay with org admins
    assert post(dana, "department", dep_a, cid="org-ch")["reason"] == "org_level_needs_org_admin"  # cannot rescope an org channel
    assert not post(dana, "department", dep_a, cid="b-dept")["allowed"]  # nor take over another department's
    assert not post(nobody, "department", dep_a)["allowed"]
    # a workspace admin: its workspace only, never the department, never the department's other workspaces
    assert post(wendy, "workspace", wa, ws_admin=wa_admin)["allowed"]
    assert not post(wendy, "department", dep_a, ws_admin=wa_admin)["allowed"]
    assert not post(wendy, "workspace", wb, ws_admin=wa_admin)["allowed"]
    # delete and test-send follow the stored scope
    for method, path in (("DELETE", "/api/rules/channels/{cid}"), ("POST", "/api/rules/channels/{cid}/test")):
        assert call(dana, method, path, "a-dept")["allowed"]
        assert not call(dana, method, path, "b-dept")["allowed"]
        assert call(dana, method, path, "org-ch")["reason"] == "org_level_needs_org_admin"
        assert call(dana, method, path, "missing") is None  # the handler answers as today
    # the list: only for a holder of a department or workspace
    lst = lambda who, ws_admin=never: da.admit(conn, who, ("GET", "/api/rules/channels"), {}, None, ws_admin)  # noqa: E731
    assert lst(dana)["allowed"] and lst(wendy, wa_admin)["allowed"] and not lst(nobody)["allowed"]
