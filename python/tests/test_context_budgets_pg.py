"""Per-workspace context budgets (C3 R3 CT25, Task 14) on a scratch Postgres, shared mode.

- The store: strict validation, an audited write, a snapshot bump (the `runtime` kind and the auth epoch), `{}` = defaults.
- The routes: `GET/PUT /api/w/{workspace}/context-budgets`: members read, workspace admins write (anyone else 403/404).
- The proxy reads the budgets from its policy snapshot (`ContextBudgetCache`, the `runtime` kind) into the request.
- Embedded reads them from the bundle (an old bundle without the field means the defaults).
- Both placements apply the same budget: Task 10's Bash case (`{"tool": {"*": 200000, "Bash": 2000}}`) through the proxy's
  request path and through an embedded runtime trims the Bash output to the same bytes and leaves Read alone."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
pytest.importorskip("fastapi")

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _embedded_pg as epg  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402
# the proxy fixtures and the Bash case of Task 10 (fixtures are used by name below)
from test_tool_output_budgets import (BUDGETS, _post, lines, live, proxy, results, tokens)  # noqa: E402,F401
from test_tool_output_budgets import body as bash_body  # noqa: E402

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import identity, idp_store, project_store, runtime_api, scale  # noqa: E402
from context_compiler import runtime_store as rs  # noqa: E402
from context_compiler import workspace_store as ws  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import ROUTE_SCOPES, WS_MANAGE, WS_MEMBER  # noqa: E402


@pytest.fixture
def b(monkeypatch):
    import psycopg
    seed = runtime_api.new_seed()
    for k, v in epg.runtime_env(seed).items():
        monkeypatch.setenv(k, v)
    with scratch_dsn("cc_ctx_budgets") as dsn:
        epg.schema(dsn)
        app = epg.app_for(dsn)
        roles = {"member": Role.VIEWER, "wsadm": Role.VIEWER, "other": Role.VIEWER, "admin": Role.ADMIN}
        users = {n: make_user(app, r) for n, r in roles.items()}
        nm = {n: u.name for n, u in users.items()}
        with psycopg.connect(dsn) as conn:
            ws.mirror_users(conn, [(nm[n], r, True) for n, r in roles.items()], complete=False)
            wid = ws.create_workspace(conn, "Budget team", "", [], None, [nm["member"]], [nm["wsadm"]], False, "setup")
            sp = idp_store.create_service_principal(conn, "budget-sp", "setup")["principal_id"]
            ws.set_member(conn, wid, sp, "user", "setup")
            rs.set_runtime(conn, wid, {"placement": "proxy_or_embedded"}, "setup")
            prj = project_store.create_project(conn, wid, "Budget project", [sp], [], "setup")
            tok = ws.create_token(conn, wid, sp, "rt", 30)
            conn.commit()
        yield SimpleNamespace(dsn=dsn, app=app, ws=wid, users=users, nm=nm, c=remote_client(app), prj=prj, tok=tok)
        identity.close_auth_events()
        resolver = app.state.runtime_resolver()
        if resolver is not None:
            resolver.close()


def _conn(b):
    import psycopg
    return psycopg.connect(b.dsn)


def _put(b, who, body, path=None):
    return b.c.put(path or f"/api/w/{b.ws}/context-budgets", json=body, headers=auth(b.users[who].token))


def _get(b, who, path=None):
    return b.c.get(path or f"/api/w/{b.ws}/context-budgets", headers=auth(b.users[who].token))


def _set(b, budgets):
    with _conn(b) as c:
        ws.put_context_budgets(c, b.ws, budgets, "setup")
        c.commit()


# ---- the store ------------------------------------------------------------------------------------------------

GOOD = {"tool": {"*": 3000, "Bash": 500, "Read": None}, "code": 1200, "document": 200, "table": 200000}


def test_validation_is_strict():
    assert ws.validate_context_budgets({}) == {}
    assert ws.validate_context_budgets(GOOD) == GOOD
    assert ws.validate_context_budgets({"code": None}) == {"code": None}
    long_name = "x" * 128
    assert ws.validate_context_budgets({"tool": {long_name: 200}}) == {"tool": {long_name: 200}}
    for bad in (None, [], "code", {"pdf": 1000}, {"code": 199}, {"code": 200_001}, {"code": 1000.0}, {"code": "1000"},
                {"code": True}, {"tool": []}, {"tool": {"": 1000}}, {"tool": {"x" * 129: 1000}},
                {"tool": {"a\nb": 1000}}, {"tool": {"Bash": 1.5}}, {"tool": {"Bash": 0}},
                {"tool": {f"t{i}": 1000 for i in range(101)}}):
        with pytest.raises(ws.WorkspaceWriteError):
            ws.validate_context_budgets(bad)


def test_a_write_is_audited_and_bumps_the_snapshots(b):
    with _conn(b) as c:
        assert ws.get_context_budgets(c, b.ws) == {"budgets": {}, "updated_at": None, "updated_by": None}
        versions = scale.read_versions(c).get("runtime")
        epoch = ws.current_epoch(c)
        assert ws.put_context_budgets(c, b.ws, GOOD, "alice") is True
        c.commit()
        got = ws.get_context_budgets(c, b.ws)
        assert got["budgets"] == GOOD and got["updated_by"] == "alice" and got["updated_at"]
        assert scale.read_versions(c).get("runtime") != versions  # the proxies' snapshot kind moved
        assert ws.current_epoch(c) == epoch + 1  # embedded hosts refetch their bundle
        assert ws.read_context_budgets(c) == {b.ws: GOOD}
        assert ws.put_context_budgets(c, b.ws, dict(GOOD), "alice") is False  # unchanged: nothing written
        assert ws.current_epoch(c) == epoch + 1
        rows = c.execute("SELECT actor, resource_id, detail FROM cc_audit_log WHERE action = 'context_budgets.set' "
                         "ORDER BY id").fetchall()
        assert len(rows) == 1 and rows[0][:2] == ("alice", b.ws)
        detail = rows[0][2] if isinstance(rows[0][2], dict) else json.loads(rows[0][2])
        assert detail == {"old": {}, "new": GOOD}
        assert ws.put_context_budgets(c, b.ws, {}, "alice") is True  # empty means the defaults
        c.commit()
        assert ws.get_context_budgets(c, b.ws)["budgets"] == {} and ws.read_context_budgets(c) == {}
        with pytest.raises(ws.WorkspaceWriteError, match="^workspace_not_found$"):
            ws.put_context_budgets(c, "ws_nope", GOOD, "alice")


def test_runtime_settings_keep_their_updated_stamp_semantics(b):
    _set(b, GOOD)
    with _conn(b) as c:  # a placement change leaves the budgets alone
        rs.set_runtime(c, b.ws, {"bundle_ttl_s": 90}, "setup")
        c.commit()
        assert ws.get_context_budgets(c, b.ws)["budgets"] == GOOD
        assert rs.get_runtime(c, b.ws)["placement"] == "proxy_or_embedded"


# ---- the routes -----------------------------------------------------------------------------------------------

def test_the_routes_are_in_both_tables():
    get, put = ("GET", "/api/w/{workspace_id}/context-budgets"), ("PUT", "/api/w/{workspace_id}/context-budgets")
    assert ROUTE_SCOPES[get] == WS_MEMBER and ROUTE_SCOPES[put] == WS_MANAGE
    assert ROUTE_PERMISSIONS[get] == ROUTE_PERMISSIONS[put] == "read"


def test_members_read_and_workspace_admins_write(b):
    r = _get(b, "member")
    assert r.status_code == 200 and r.json()["budgets"] == {}
    assert r.json()["limits"]["min"] == 200 and r.json()["limits"]["max"] == 200_000
    assert _put(b, "member", GOOD).status_code == 403  # a member who is not a workspace admin: fails closed
    assert _put(b, "other", GOOD).status_code == 404  # not a member at all
    assert _get(b, "other").status_code == 404
    r = _put(b, "wsadm", GOOD)
    assert r.status_code == 200 and r.json()["changed"] is True and r.json()["budgets"] == GOOD, r.text
    assert _get(b, "member").json()["budgets"] == GOOD
    assert _put(b, "admin", {}).status_code == 200  # an org admin manages every workspace
    with _conn(b) as c:
        audit = c.execute("SELECT count(*) FROM cc_audit_log WHERE action = 'context_budgets.set'").fetchone()[0]
    assert audit >= 1


@pytest.mark.parametrize("bad", [{"pdf": 1}, {"code": 199}, {"code": 200_001}, {"code": 1.5}, {"code": "9"},
                                 {"tool": {"": 500}}, {"tool": {"x" * 129: 500}}, {"tool": {"Bash": True}},
                                 [], "x"])
def test_bad_bodies_are_a_400_and_change_nothing(b, bad):
    assert _put(b, "wsadm", bad).status_code == 400
    with _conn(b) as c:
        assert ws.get_context_budgets(c, b.ws)["budgets"] == {}


def test_an_empty_body_means_the_defaults(b):
    _set(b, GOOD)
    r = _put(b, "wsadm", {})
    assert r.status_code == 200 and r.json()["budgets"] == {}
    assert _get(b, "member").json()["budgets"] == {}


# ---- the proxy's snapshot -------------------------------------------------------------------------------------

def test_the_proxy_snapshot_follows_the_write(b):
    from psycopg_pool import ConnectionPool
    pool = ConnectionPool(b.dsn, min_size=1, max_size=3, open=True, timeout=2.0)
    try:
        cache = ws.ContextBudgetCache(pool, retry_s=0.1)
        assert cache.get(b.ws) is None  # the defaults
        _set(b, {"tool": {"*": 200000, "Bash": 2000}})
        cache.invalidate()
        assert cache.get(b.ws) == {"tool": {"*": 200000, "Bash": 2000}}
        assert cache.get("ws_other") is None
        _set(b, {})
        cache.invalidate()
        assert cache.get(b.ws) is None
    finally:
        pool.close()


# ---- the bundle -----------------------------------------------------------------------------------------------

def _facts(b):
    rt = epg.runtime_for(b.c, b.tok["token"], b.ws)
    epg.call(rt, project=b.prj)
    return rt, rt._held[""].facts


def test_an_old_bundle_without_the_field_means_the_defaults(b):
    rt, facts = _facts(b)
    assert "context_budgets" not in facts
    assert b.ws == facts["workspace"]
    rt.close()


def test_the_bundle_carries_the_budgets_and_a_change_reaches_the_next_bundle(b):
    _set(b, GOOD)
    rt, facts = _facts(b)
    assert facts["context_budgets"] == GOOD
    _set(b, {"code": 900})
    rt2, facts2 = _facts(b)
    assert facts2["context_budgets"] == {"code": 900}
    rt.close()
    rt2.close()


# ---- both placements apply the same budget (Task 10's Bash case) -------------------------------------------------

def _embedded_results(b, payload):
    rt = epg.runtime_for(b.c, b.tok["token"], b.ws)
    headers = {"content-type": "application/json", "X-CC-Project": b.prj}
    call = rt.begin("/v1/messages", headers, json.dumps(payload).encode())
    sent = json.loads(call.body)
    call.close()
    rt.close()
    return results(sent)


def test_embedded_and_the_proxy_apply_the_same_budget(b, live, monkeypatch):
    proxy_mod, addr, _sink, _make = live
    bash, read = lines("b"), lines("r")
    assert tokens(bash) > 9000
    _set(b, BUDGETS)  # {"tool": {"*": 200000, "Bash": 2000}} through the store, as the dashboard writes it

    # embedded: the bundle's budgets, then the compressor
    emb = _embedded_results(b, bash_body(bash, read))

    # the proxy: the same store through its snapshot cache and its request path
    from psycopg_pool import ConnectionPool
    pool = ConnectionPool(b.dsn, min_size=1, max_size=3, open=True, timeout=2.0)
    try:
        monkeypatch.setattr(proxy_mod, "CONTEXT_BUDGETS", ws.ContextBudgetCache(pool))
        monkeypatch.setattr(proxy_mod.CCProxyHandler, "_identify", lambda self, trace, path: (
            {"org": "org_default", "workspace": b.ws, "principal": None, "role": None, "credential_id": None,
             "chain": [], "unattributed": True, "project": None, "conversation": ""}, None))
        status, _ = _post(addr, bash_body(bash, read))
        assert status == 200
        from test_tool_output_budgets import _Up
        prx = results(json.loads(_Up.bodies[-1]))
    finally:
        pool.close()

    for got in (emb, prx):
        assert tokens(got[0]) <= 2000 + 100  # the Bash output is trimmed to its budget
        assert got[1] == read  # Read keeps the 200,000 wildcard
    # the same budget, so the same bytes for the trimmed output
    assert tokens(emb[0]) == tokens(prx[0])
    assert emb[0] == prx[0]
