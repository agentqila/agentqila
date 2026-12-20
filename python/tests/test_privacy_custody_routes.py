"""Custody routes and scope.is_custodian (telemetry stage 2, S5b). Shared-mode world of test_workspace_scope.

Contract under test: the actor is the signed-in account; the custodian flag is the Rust decision for that account in
its own workspace; request needs privacy_reident_request (admin), approve and release need the `custodian` role
(admin does not hold it); a non-custodian gets the same not_found as an unknown id; nothing is read from the body."""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres
from test_workspace_scope import ws_world  # noqa: F401
from _dash import auth, make_user, remote_client

from context_compiler import privacy_custody as pc
from context_compiler import workspace_store as wstore
from context_compiler.dashboard import scope as scope_mod
from context_compiler.dashboard.auth import Role

PSEUDO = "0123456789abcdef"
REASON = "suspected credential misuse, ticket SEC-1234"
SEALED = "enc1:custodian-1:AAAA"


def _connect(w):
    import psycopg
    return psycopg.connect(w.dsn)


@pytest.fixture
def world(ws_world):  # noqa: F811
    w = ws_world
    for name in ("c1", "c2", "c_out", "c_sup"):
        w.users[name] = make_user(w.app, Role.CUSTODIAN)
    with _connect(w) as conn:
        wstore.mirror_users(conn, [(w.users[n].name, "custodian", True) for n in ("c1", "c2", "c_out", "c_sup")],
                            complete=False)
        for n, ws in (("c1", w.ws_fin), ("c2", w.ws_fin), ("c_sup", w.ws_sup)):
            wstore.set_member(conn, ws, w.users[n].name, "user", "setup")
        for ws in (w.ws_fin, w.ws_sup):
            conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id, principal_sealed) "
                         "VALUES (%s, %s, %s, %s)", (str(uuid.uuid4()), ws, PSEUDO, SEALED))
        conn.commit()
    return w


def _call(w, who, method, path, ws=None, **kw):
    h = {**(auth(w.users[who].token) if who else {}), **kw.pop("headers", {})}
    if ws:
        h["X-CC-Workspace"] = ws
    return remote_client(w.app).request(method, path, headers=h, **kw)


def _ask(w, who="admin", ws=None, **extra):
    return _call(w, who, "POST", "/api/privacy/reident", ws or w.ws_fin,
                 json={"pseudonym": PSEUDO, "reason": REASON, **extra})


@requires_postgres
def test_unauthenticated_callers_are_refused(world):
    w = world
    rid = str(uuid.uuid4())
    for m, p in (("POST", "/api/privacy/reident"), ("GET", "/api/privacy/reident"),
                 ("POST", f"/api/privacy/reident/{rid}/approve"), ("POST", f"/api/privacy/reident/{rid}/release")):
        assert _call(w, None, m, p, w.ws_fin).status_code in (401, 403), p


@requires_postgres
def test_admin_requests_but_cannot_approve_or_release_and_others_cannot_ask(world):
    w = world
    r = _ask(w)
    assert r.status_code == 200 and r.json()["status"] == "requested", r.text
    rid = r.json()["id"]
    for step in ("approve", "release"):
        assert _call(w, "admin", "POST", f"/api/privacy/reident/{rid}/{step}", w.ws_fin).status_code == 403
    for who in ("c1", "fin", "sup"):  # custodian, operator, viewer do not ask
        assert _ask(w, who).status_code == 403, who
    assert _call(w, "fin", "GET", "/api/privacy/reident", w.ws_fin).status_code == 403
    assert _call(w, "admin", "GET", "/api/privacy/reident", w.ws_fin).status_code == 200
    assert _call(w, "c1", "GET", "/api/privacy/reident", w.ws_fin).status_code == 200


@requires_postgres
def test_two_distinct_custodians_approve_then_release_once(world):
    w = world
    rid = _ask(w, extra_field="x", actor="somebody-else", is_custodian=True).json()["id"]
    url = f"/api/privacy/reident/{rid}"
    listing = _call(w, "admin", "GET", "/api/privacy/reident", w.ws_fin).json()["requests"]
    row = [x for x in listing if x["id"] == rid][0]
    assert row["requested_by"] == w.users["admin"].name.casefold()  # the signed-in account, not the body's actor
    assert SEALED not in str(row)
    assert _call(w, "c1", "POST", url + "/approve", w.ws_fin).json()["status"] == "requested"  # one is not enough
    assert _call(w, "c1", "POST", url + "/release", w.ws_fin).status_code == 409  # not approved yet
    assert _call(w, "c1", "POST", url + "/approve", w.ws_fin).status_code == 409  # the same custodian twice
    assert _call(w, "c2", "POST", url + "/approve", w.ws_fin).json()["status"] == "approved"
    r = _call(w, "c2", "POST", url + "/release", w.ws_fin)
    assert r.status_code == 200 and r.json()["tokens"] == [SEALED]
    assert _call(w, "c1", "POST", url + "/release", w.ws_fin).status_code == 409  # single use


@requires_postgres
def test_a_requester_cannot_approve_their_own_request(world):
    w = world
    rid = str(uuid.uuid4())
    with _connect(w) as conn:
        conn.execute("INSERT INTO cc_reident_requests (id, workspace_id, requested_by, reason, subject_pseudonym, status, "
                     "created_at, expires_at) VALUES (%s, %s, %s, %s, %s, 'requested', NOW(), NOW() + interval '1 day')",
                     (rid, w.ws_fin, w.users["c1"].name.casefold(), REASON, PSEUDO))
        conn.commit()
    assert _call(w, "c1", "POST", f"/api/privacy/reident/{rid}/approve", w.ws_fin).status_code == 403


@requires_postgres
def test_non_custodians_and_foreign_ids_all_answer_not_found_whatever_the_body_says(world):
    w = world
    rid = _ask(w).json()["id"]
    unknown = str(uuid.uuid4())
    for who, ws in (("c_out", w.ws_fin),   # a custodian, but not a member of this workspace
                    ("c_sup", w.ws_fin),   # a member of another workspace only
                    ("c_sup", w.ws_sup)):  # right workspace, but the id belongs to ws_fin: invisible
        for step in ("approve", "release"):
            a = _call(w, who, "POST", f"/api/privacy/reident/{rid}/{step}?is_custodian=1", ws,
                      json={"is_custodian": True, "actor": w.users["c1"].name}, headers={"X-CC-Custodian": "1"})
            b = _call(w, who, "POST", f"/api/privacy/reident/{unknown}/{step}", ws)
            assert (a.status_code, a.json()) == (b.status_code, b.json()) == (404, {"error": "not_found"}), (who, step)
    assert _call(w, "c1", "POST", f"/api/privacy/reident/{rid}/approve", w.ws_fin).status_code == 200  # a member can


@requires_postgres
def test_scope_is_custodian_cases(world):
    w = world

    class _Pool:
        def connection(self):
            return _connect(w)

    def guard(mode="shared"):
        return scope_mod.ScopeGuard(lambda *a, **k: None, routes_app=w.app, mode=mode,
                                    get_db=lambda: SimpleNamespace(_pool=_Pool()))

    roles = {"admin": "admin", "fin": "operator", "sup": "viewer"}

    def check(who, ws, g="shared"):
        user = None if who is None else {"sub": w.users[who].name, "role": roles.get(who, "custodian")}
        g = guard(g) if isinstance(g, str) else g
        return scope_mod.is_custodian(SimpleNamespace(state=SimpleNamespace(user=user, cc_scope_guard=g)), ws)

    assert check("c1", w.ws_fin) is True and check("c_sup", w.ws_sup) is True
    assert check("c1", w.ws_sup) is False and check("c_out", w.ws_fin) is False  # not a member
    assert check("admin", w.ws_fin) is False and check("fin", w.ws_fin) is False  # admin is not a custodian
    assert check(None, w.ws_fin) is False
    assert check("c1", w.ws_fin, g=None) is False  # no guard on the request: fail closed
    assert check("c1", "ws_default", "local") is True and check("admin", "ws_default", "local") is False
    with _connect(w) as conn:  # a disabled account is no member
        wstore.mirror_users(conn, [(w.users["c1"].name, "custodian", False)], complete=False)
        conn.commit()
    assert check("c1", w.ws_fin) is False


@requires_postgres
def test_the_admin_purge_calls_the_custody_purge(world, monkeypatch):
    w = world
    seen = []
    monkeypatch.setattr(pc, "purge", lambda conn, ws, now=None: seen.append(ws) or
                        {"requests": 1, "approvals": 0, "sealed_cleared": 0})
    r = _call(w, "admin", "POST", "/api/admin/purge?retention_days=30")
    assert r.status_code == 200, r.text
    assert set(seen) >= {w.ws_fin, w.ws_sup} and r.json()["privacy_custody"]["requests"] == len(seen)


@requires_postgres
def test_the_custody_purge_still_runs_when_the_main_purge_raises(world, monkeypatch):
    w = world
    seen = []
    monkeypatch.setattr(pc, "purge", lambda conn, ws, now=None: seen.append(ws) or
                        {"requests": 0, "approvals": 0, "sealed_cleared": 0})
    from context_compiler.dashboard import server
    monkeypatch.setattr(server._DashboardDB, "purge_old_data",
                        lambda self, days: (_ for _ in ()).throw(RuntimeError("boom")))
    r = remote_client(w.app).post("/api/admin/purge?retention_days=30", headers=auth(w.users["admin"].token))
    assert r.status_code == 500 and set(seen) >= {w.ws_fin, w.ws_sup}
