"""Prompt registry store and API (Confident AI parity Task 8) on a scratch Postgres database, shared mode. The logic is
Rust (`cc_catalog::prompts`, contract 8); these tests check what the store and the routes add: the read-modify-write is
atomic (two writers with the same `base`: one wins, the other is 409), the audit event goes in the same transaction and
carries no body, every route is in both route tables and RBAC is Rust's decision on the prompt asset, an outsider gets
404 (never a 403 that confirms the prompt exists), and hostile input (oversize, repeated keys, wrong content type,
malformed JSON, SQL in names, unicode, huge label lists) is refused before anything is stored."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from fastapi.routing import APIRoute  # noqa: E402

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import CATALOG, ROUTE_SCOPES  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402

ROUTES = {
    ("GET", "/api/prompts/schema"),
    ("GET", "/api/prompts"),
    ("POST", "/api/prompts"),
    ("GET", "/api/prompts/{name}"),
    ("POST", "/api/prompts/{name}/versions"),
    ("PUT", "/api/prompts/{name}/labels/{label}"),
    ("POST", "/api/prompts/{name}/rollback"),
    ("POST", "/api/prompts/{name}/archive"),
    ("GET", "/api/prompts/{name}/resolve"),
}
BODY = "Dear {{name}}, your balance is ready."
MARK = "ZZ-PROMPT-BODY-MARK-ZZ"


@pytest.fixture
def w(monkeypatch):
    """ws_fin bound to Finance (namespace Payments); ws_oth bound to Other (namespace Misc). admin is an org admin;
    alice (member of ws_fin) reads Payments; bob (member) only browses it; carol (member, no grant) sees nothing;
    mgr (member, manage grant on Payments, but a viewer role: capped below manage); eve belongs to ws_oth only."""
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_prompts") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            fin = store.create_catalog(conn, "Finance", "setup")
            pay = store.create_namespace(conn, fin, "Payments", "setup")
            pay2 = store.create_namespace(conn, fin, "Payroll", "setup")
            oth = store.create_catalog(conn, "Other", "setup")
            misc = store.create_namespace(conn, oth, "Misc", "setup")
            conn.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        roles = {"admin": Role.ADMIN, "alice": Role.VIEWER, "bob": Role.VIEWER, "carol": Role.VIEWER,
                 "mgr": Role.VIEWER, "eve": Role.VIEWER}
        users = {n: make_user(app, r) for n, r in roles.items()}
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(users[n].name, r, True) for n, r in roles.items()], complete=False)
            ws = wstore.create_workspace(conn, "Fin team", "", [{"catalog": fin, "access": "read_write"}], None,
                                         [users[n].name for n in ("alice", "bob", "carol", "mgr")], [], False,
                                         "setup")
            ws2 = wstore.create_workspace(conn, "Other team", "", [{"catalog": oth, "access": "read_write"}], None,
                                          [users["eve"].name], [], False, "setup")
            store.set_grant(conn, users["alice"].name, pay, "read", "setup")
            store.set_grant(conn, users["bob"].name, pay, "browse", "setup")
            store.set_grant(conn, users["mgr"].name, pay, "manage", "setup")
            conn.commit()
        yield SimpleNamespace(app=app, dsn=dsn, users=users, ws=ws, ws2=ws2, pay=pay, pay2=pay2, misc=misc,
                              c=remote_client(app), seen=[])


def _call(w, who, method, path, body=None, workspace=None, raw=None, ctype=None, client=None):
    headers = auth(w.users[who].token)
    headers["X-CC-Workspace"] = workspace if workspace is not None else w.ws
    kw = {"headers": headers}
    if raw is not None:
        kw["content"] = raw
        headers["Content-Type"] = ctype or "application/json"
    elif body is not None:
        kw["json"] = body
    r = (client or w.c).request(method, path, **kw)
    w.seen.append(r.text)
    return r


def _sql(w, q, args=()):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        cur = conn.execute(q, args)
        return cur.fetchall() if cur.description else []


def _make(w, name="greeter", ns=None, workspace=None):
    r = _call(w, "admin", "POST", "/api/prompts", {"name": name, "namespace_id": ns or w.pay}, workspace=workspace)
    assert r.status_code == 200, r.text
    return r.json()["prompt_id"]


def _q(w, ns=None):
    return f"namespace={ns or w.pay}"


def _version(w, name="greeter", template=BODY, base=0, who="admin", client=None, **kw):
    return _call(w, who, "POST", f"/api/prompts/{name}/versions?{_q(w)}",
                 {"template": template, "base": base, **kw}, client=client)


# ---------------------------------------------------------------- routes and schema

def test_every_route_is_in_both_tables(w):
    served = {(m, r.path) for r in w.app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}
              if r.path.startswith("/api/prompts")}
    assert served == ROUTES
    for k in ROUTES:
        assert ROUTE_PERMISSIONS[k] == "read" and ROUTE_SCOPES[k] == CATALOG, k


def test_schema_lists_reserved_labels(w):
    r = _call(w, "carol", "GET", "/api/prompts/schema")
    assert r.status_code == 200
    out = r.json()
    assert out["reserved_labels"] == ["production", "staging", "latest"]
    assert out["computed_labels"] == ["latest"]
    assert out["label_pattern"] == "^[a-z][a-z0-9_-]{0,31}$"
    assert out["max_labels"] == 64 and out["max_template_bytes"] == 65536
    assert out["max_state_bytes"] == 3_670_016 and "max_versions" not in out
    assert out["approx_max_versions_at_max_template"] == 56


# ---------------------------------------------------------------- create, version, resolve

def test_create_version_is_idempotent_by_hash(w):
    pid = _make(w)
    r = _version(w)
    assert r.status_code == 200 and r.json()["version"] == 1 and r.json()["created"] is True
    vid = r.json()["version_id"]
    again = _version(w, base=1)  # identical content: the same version, nothing appended
    assert again.status_code == 200
    assert again.json() == {"ok": True, "prompt_id": pid, "version": 1, "version_id": vid, "created": False}
    retry = _version(w, base=0)  # a retry of the first call after it succeeded: still the same answer, not a 409
    assert retry.status_code == 200 and retry.json()["created"] is False and retry.json()["version"] == 1
    assert _sql(w, "SELECT COALESCE(jsonb_array_length(state->'versions'), 0) FROM cc_prompt_state WHERE asset_id = %s",
                (pid,)) == [(1,)]
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_events WHERE asset_id = %s", (pid,)) == [(1,)]
    changed = _version(w, template=BODY + " Thanks.", base=1)
    assert changed.json()["version"] == 2 and changed.json()["version_id"] != vid
    # a different parameter set is a different version (the id covers model params)
    p = _version(w, template=BODY + " Thanks.", base=2, params={"variables": ["name"], "metadata_schema": {"a": 1}})
    assert p.status_code == 200 and p.json()["version"] == 3


def test_resolve_by_label_version_and_latest(w):
    pid = _make(w)
    _version(w)
    _version(w, template="Hi {{name}}", base=1)
    r = _call(w, "admin", "PUT", "/api/prompts/greeter/labels/production?" + _q(w), {"version": 1, "base": 0})
    assert r.status_code == 200 and r.json()["version"] == 1
    got = _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}&label=production").json()
    assert got == {"prompt_id": pid, "version": 1, "version_id": got["version_id"], "label": "production",
                   "mode": "inline", "template": BODY, "params": {"variables": ["name"]}}
    got = _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}&version=2").json()
    assert got["version"] == 2 and got["template"] == "Hi {{name}}" and got["label"] is None
    got = _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}").json()  # no selector: latest
    assert got["version"] == 2 and got["label"] == "latest"
    both = _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}&label=production&version=1")
    assert both.status_code == 400
    assert _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}&label=nope").status_code == 404
    assert _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}&version=9").status_code == 404
    assert _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}&version=abc").status_code == 400
    assert _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}&label=Bad%20Label").status_code == 400


def test_detail_and_list_carry_no_template(w):
    pid = _make(w)
    _version(w, template=BODY + MARK)
    detail = _call(w, "alice", "GET", f"/api/prompts/greeter?{_q(w)}")
    assert detail.status_code == 200 and MARK not in detail.text
    d = detail.json()
    assert d["prompt_id"] == pid and d["name"] == "greeter" and d["labels"] == {}
    assert [(v["number"], v["created_by"]) for v in d["versions"]] == [(1, w.users["admin"].name)]
    assert "template" not in d["versions"][0]
    listed = _call(w, "alice", "GET", f"/api/prompts?{_q(w)}")
    assert listed.status_code == 200 and MARK not in listed.text
    assert listed.json()["prompts"] == [{"prompt_id": pid, "name": "greeter", "namespace_id": w.pay,
                                         "versions": 1, "mode": "inline", "labels": {}, "can_manage": False}]
    assert listed.json()["can_manage"] is False and d["can_manage"] is False  # alice reads; she may not manage
    assert _call(w, "carol", "GET", f"/api/prompts?{_q(w)}").json()["prompts"] == []  # sees nothing, not a 403
    _call(w, "admin", "PUT", f"/api/prompts/greeter/labels/production?{_q(w)}", {"version": 1, "base": 0})
    assert _call(w, "bob", "GET", f"/api/prompts?{_q(w)}").json()["prompts"] == [
        {"prompt_id": pid, "name": "greeter", "namespace_id": w.pay, "can_manage": False}]  # browse-only: the name, not labels or counts
    assert _call(w, "alice", "GET", f"/api/prompts?{_q(w)}").json()["prompts"][0]["labels"] == {"production": 1}
    # the admin (manage) is told so, in the list, the namespace and the detail: the page shows write controls only then
    adm = _call(w, "admin", "GET", f"/api/prompts?{_q(w)}").json()
    assert adm["can_manage"] is True and adm["prompts"][0]["can_manage"] is True
    assert _call(w, "admin", "GET", f"/api/prompts/greeter?{_q(w)}").json()["can_manage"] is True


# ---------------------------------------------------------------- labels, rollback, audit

def test_label_move_writes_audit_row(w):
    pid = _make(w)
    _version(w)
    _version(w, template="Hi {{name}}", base=1)
    _call(w, "admin", "PUT", f"/api/prompts/greeter/labels/staging?{_q(w)}", {"version": 1, "base": 0})
    moved = _call(w, "admin", "PUT", f"/api/prompts/greeter/labels/staging?{_q(w)}", {"version": 2, "base": 1})
    assert moved.status_code == 200
    rows = _sql(w, "SELECT action, actor, event->>'label', (event->>'from'), (event->>'to'), event->>'workspace' "
                   "FROM cc_prompt_events WHERE asset_id = %s ORDER BY event_id", (pid,))
    admin = w.users["admin"].name
    assert [r[0] for r in rows] == ["prompt_version", "prompt_version", "prompt_label", "prompt_label"]
    assert all(r[1] == admin and r[5] == w.ws for r in rows)
    last = rows[-1]
    assert last[:2] == ("prompt_label", admin) and last[2:5] == ("staging", "1", "2")
    # the durable event time is the server's: a stored timestamp near now, never a caller value
    (age,) = _sql(w, "SELECT EXTRACT(EPOCH FROM (NOW() - MAX(at))) FROM cc_prompt_events WHERE asset_id = %s", (pid,))[0]
    assert 0 <= float(age) < 120
    audit = _sql(w, "SELECT actor, detail FROM cc_audit_log WHERE action = 'prompt_label' AND resource_id = %s", (pid,))
    assert audit and all(a == admin for a, _ in audit)


def test_rollback_moves_the_label_back_and_is_audited(w):
    pid = _make(w)
    _version(w)
    _version(w, template="Hi {{name}}", base=1)
    _call(w, "admin", "PUT", f"/api/prompts/greeter/labels/production?{_q(w)}", {"version": 2, "base": 0})
    r = _call(w, "admin", "POST", f"/api/prompts/greeter/rollback?{_q(w)}&label=production", {"to": 1, "base": 2})
    assert r.status_code == 200 and r.json()["version"] == 1
    got = _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}&label=production").json()
    assert got["version"] == 1
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_events WHERE asset_id = %s AND action = 'prompt_rollback'",
                (pid,)) == [(1,)]
    stale = _call(w, "admin", "POST", f"/api/prompts/greeter/rollback?{_q(w)}&label=production", {"to": 1, "base": 2})
    assert stale.status_code == 409 and stale.json()["error"] == "stale_base"
    forward = _call(w, "admin", "POST", f"/api/prompts/greeter/rollback?{_q(w)}&label=production", {"to": 2, "base": 1})
    assert forward.status_code == 400 and forward.json()["error"] == "not_a_rollback"
    nolabel = _call(w, "admin", "POST", f"/api/prompts/greeter/rollback?{_q(w)}", {"to": 1, "base": 1})
    assert nolabel.status_code == 400


def test_latest_and_reserved_names_cannot_be_set(w):
    _make(w)
    _version(w)
    for label in ("latest", "v1"):
        r = _call(w, "admin", "PUT", f"/api/prompts/greeter/labels/{label}?{_q(w)}", {"version": 1, "base": 0})
        assert r.status_code == 400 and r.json()["error"] == "reserved_label", label
    r = _call(w, "admin", "PUT", f"/api/prompts/greeter/labels/Prod?{_q(w)}", {"version": 1, "base": 0})
    assert r.status_code == 400


# ---------------------------------------------------------------- RBAC and IDOR

def test_resolve_requires_namespace_read(w):
    _make(w)
    _version(w, template=BODY + MARK)
    r = _call(w, "bob", "GET", f"/api/prompts/greeter/resolve?{_q(w)}")  # may browse, may not read
    assert r.status_code == 403 and MARK not in r.text
    r = _call(w, "carol", "GET", f"/api/prompts/greeter/resolve?{_q(w)}")  # cannot even browse: no existence oracle
    assert r.status_code == 404 and MARK not in r.text
    assert _call(w, "carol", "GET", f"/api/prompts/nosuch/resolve?{_q(w)}").status_code == 404
    assert _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}").status_code == 200
    assert _call(w, "bob", "GET", f"/api/prompts/greeter?{_q(w)}").status_code == 403


def test_writes_need_manage_and_a_denied_write_changes_nothing(w):
    pid = _make(w)
    for who, status in (("alice", 403), ("bob", 403), ("mgr", 403), ("carol", 404)):
        for method, path, body in (
                ("POST", f"/api/prompts/greeter/versions?{_q(w)}", {"template": "x", "base": 0}),
                ("PUT", f"/api/prompts/greeter/labels/production?{_q(w)}", {"version": 1, "base": 0}),
                ("POST", f"/api/prompts/greeter/rollback?{_q(w)}&label=production", {"to": 1, "base": 1})):
            r = _call(w, who, method, path, body)
            assert r.status_code == status, (who, path, r.text)
    r = _call(w, "alice", "POST", "/api/prompts", {"name": "other", "namespace_id": w.pay})
    assert r.status_code == 403
    r = _call(w, "carol", "POST", "/api/prompts", {"name": "other", "namespace_id": w.pay})
    assert r.status_code == 404
    assert _sql(w, "SELECT COALESCE(jsonb_array_length(state->'versions'), 0) FROM cc_prompt_state WHERE asset_id = %s",
                (pid,)) == [(0,)]
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_events") == [(0,)]
    assert _sql(w, "SELECT COUNT(*) FROM cc_assets WHERE kind = 'prompt'") == [(1,)]


def test_cross_workspace_and_cross_org_idor_on_every_route(w):
    pid = _make(w)
    _version(w, template=BODY + MARK)
    _call(w, "admin", "PUT", f"/api/prompts/greeter/labels/production?{_q(w)}", {"version": 1, "base": 0})
    attacks = (
        ("GET", f"/api/prompts?{_q(w)}", None),
        ("POST", "/api/prompts", {"name": "evil", "namespace_id": w.pay}),
        ("GET", f"/api/prompts/greeter?{_q(w)}", None),
        ("POST", f"/api/prompts/greeter/versions?{_q(w)}", {"template": "pwn", "base": 1}),
        ("PUT", f"/api/prompts/greeter/labels/production?{_q(w)}", {"version": 1, "base": 1}),
        ("POST", f"/api/prompts/greeter/rollback?{_q(w)}&label=production", {"to": 1, "base": 1}),
        ("GET", f"/api/prompts/greeter/resolve?{_q(w)}&label=production", None),
    )
    # eve is a member of ws_oth only: her own workspace header, the victim's namespace
    for method, path, body in attacks:
        for ws in (w.ws2, w.ws):
            r = _call(w, "eve", method, path, body, workspace=ws)
            assert r.status_code in (403, 404) or (method == "GET" and path.startswith("/api/prompts?")
                                                   and r.json()["prompts"] == []), (method, path, ws, r.status_code, r.text)
            assert MARK not in r.text and pid not in r.text, (method, path, r.text)
    # the admin may name a workspace the namespace is not bound to: no decision there, so nothing is read or written
    r = _call(w, "admin", "GET", f"/api/prompts/greeter/resolve?{_q(w)}&label=production", workspace=w.ws2)
    assert r.status_code in (403, 404) and MARK not in r.text
    r = _call(w, "admin", "POST", f"/api/prompts/greeter/versions?{_q(w)}", {"template": "pwn", "base": 1}, workspace=w.ws2)
    assert r.status_code in (403, 404)
    assert _sql(w, "SELECT COALESCE(jsonb_array_length(state->'versions'), 0) FROM cc_prompt_state WHERE asset_id = %s",
                (pid,)) == [(1,)]
    assert _sql(w, "SELECT COUNT(*) FROM cc_assets WHERE kind = 'prompt'") == [(1,)]
    # a prompt of the other workspace is invisible to ws_fin users by name, too
    other = _make(w, name="other-one", ns=w.misc, workspace=w.ws2)
    assert other
    r = _call(w, "alice", "GET", f"/api/prompts/other-one/resolve?namespace={w.misc}")
    assert r.status_code == 404


def test_unauthenticated_requests_are_refused(w):
    r = w.c.get("/api/prompts/schema")
    assert r.status_code == 401
    r = w.c.post("/api/prompts", json={"name": "x", "namespace_id": w.pay})
    assert r.status_code == 401
    assert _sql(w, "SELECT COUNT(*) FROM cc_assets WHERE kind = 'prompt'") == [(0,)]


# ---------------------------------------------------------------- atomicity

def test_two_writers_with_the_same_base_never_both_succeed(w):
    _make(w)
    results: list = []
    gate = threading.Barrier(8)

    def writer(i):
        c = remote_client(w.app)
        gate.wait()
        r = _version(w, template=f"writer {i} {{{{name}}}}", base=0, client=c)
        results.append(r.status_code)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert sorted(results) == [200] + [409] * 7, results
    assert _sql(w, "SELECT COALESCE(jsonb_array_length(state->'versions'), 0) FROM cc_prompt_state") == [(1,)]
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_events WHERE action = 'prompt_version'") == [(1,)]


def test_two_label_writers_with_the_same_base_never_both_succeed(w):
    _make(w)
    _version(w)
    _version(w, template="Hi {{name}}", base=1)
    results: list = []
    gate = threading.Barrier(6)

    def writer(i):
        c = remote_client(w.app)
        gate.wait()
        r = _call(w, "admin", "PUT", f"/api/prompts/greeter/labels/production?{_q(w)}",
                  {"version": 1 + i % 2, "base": 0}, client=c)
        results.append(r.status_code)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert sorted(results) == [200] + [409] * 5, results
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_events WHERE action = 'prompt_label'") == [(1,)]


def test_store_level_lost_update_is_impossible_with_separate_connections(w):
    """Two transactions on separate connections: the second blocks on the row lock until the first commits, then its
    base is stale. Driven through the store, not the routes."""
    import psycopg
    from context_compiler import catalog, prompt_registry as pr
    from context_compiler.dashboard import scope
    pid = _make(w)
    out: dict = {}
    first_in = threading.Event()
    release = threading.Event()

    def writer(tag, hold):
        with psycopg.connect(w.dsn) as conn:
            snap = catalog.snapshot("shared", *_rows(conn))
            who2 = catalog.principal2(w.users["admin"].name, "admin", "user", [], [], [])
            if hold:
                st = pr.lock_state(conn, pid)
                first_in.set()
                release.wait(30)
                conn.rollback()
                out[tag] = st is not None
                return
            first_in.wait(30)
            threading.Timer(1.0, release.set).start()  # the first transaction ends while this one waits
            r = pr.write(conn, snap, [who2], w.ws, pid, "prompt_version", {"template": "a", "base": 0})
            conn.commit()
            out[tag] = r["ok"]

    def _rows(conn):
        version, nodes = store.read_nodes(conn)
        workspaces, bindings = wstore.read_workspaces(conn)
        return nodes, version, workspaces, bindings, None, "allow", None, store.read_assets(conn, nodes)

    a = threading.Thread(target=writer, args=("hold", True))
    b = threading.Thread(target=writer, args=("write", False))
    a.start(); b.start(); a.join(60); b.join(60)
    assert out == {"hold": True, "write": True}


def test_events_are_append_only(w):
    import psycopg
    pid = _make(w)
    _version(w)
    with psycopg.connect(w.dsn) as conn:
        with pytest.raises(psycopg.Error):
            conn.execute("UPDATE cc_prompt_events SET actor = 'mallory'")
        conn.rollback()
        with pytest.raises(psycopg.Error):
            conn.execute("DELETE FROM cc_prompt_events")
        conn.rollback()
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_events WHERE asset_id = %s", (pid,)) == [(1,)]


def test_the_state_is_only_what_the_core_returned(w):
    pid = _make(w)
    _version(w)
    (state,) = _sql(w, "SELECT state FROM cc_prompt_state WHERE asset_id = %s", (pid,))[0]
    assert state["kind"] == "prompt" and state["name"] == "greeter" and state["asset"] == {"id": pid, "namespace": w.pay}
    assert [v["number"] for v in state["versions"]] == [1] and state["versions"][0]["template"] == BODY
    assert state["versions"][0]["created_by"] == w.users["admin"].name  # from the principal, never from the body
    r = _call(w, "admin", "POST", f"/api/prompts/greeter/versions?{_q(w)}",
              {"template": "x", "base": 1, "actor": "mallory"})
    assert r.status_code == 400
    r = _call(w, "admin", "POST", f"/api/prompts/greeter/versions?{_q(w)}",
              {"template": "x", "base": 1, "at_ms": 5, "need": "read"})
    assert r.status_code == 400
    assert _sql(w, "SELECT COALESCE(jsonb_array_length(state->'versions'), 0) FROM cc_prompt_state") == [(1,)]


# ---------------------------------------------------------------- hostile input

def test_hostile_bodies(w):
    _make(w)
    path = f"/api/prompts/greeter/versions?{_q(w)}"
    big = json.dumps({"template": "a" * (300 * 1024), "base": 0})
    r = _call(w, "admin", "POST", path, raw=big)
    assert r.status_code == 413
    r = _call(w, "admin", "POST", path, {"template": "a" * 65537, "base": 0})  # over the 64 KiB body cap
    assert r.status_code in (400, 413) and r.json()["error"]
    assert _call(w, "admin", "POST", path, raw="{not json").status_code == 400
    assert _call(w, "admin", "POST", path, raw="[1, 2]").status_code == 400
    assert _call(w, "admin", "POST", path, raw="").status_code == 400
    assert _call(w, "admin", "POST", path, raw='{"template": "a", "base": 0}', ctype="text/plain").status_code == 415
    dup = _call(w, "admin", "POST", path, raw='{"template": "a", "template": "b", "base": 0}')
    assert dup.status_code == 400
    dup = _call(w, "admin", "POST", path, raw='{"template": "a", "base": 0, "base": 1}')
    assert dup.status_code == 400
    nested = _call(w, "admin", "POST", path, raw='{"template": "a", "base": 0, "params": {"variables": [], "x": {"y": 1, "y": 2}}}')
    assert nested.status_code == 400
    for bad in ({"base": 0}, {"template": 5, "base": 0}, {"template": "a"}, {"template": "a", "base": -1},
                {"template": "a", "base": "0"}, {"template": "a", "base": 1.5}, {"template": "a", "base": True},
                {"template": "a", "base": 0, "unknown": 1}, {"template": "{{ spaced }}", "base": 0},
                {"template": "a‮b", "base": 0}, {"template": "a\x00b", "base": 0},
                {"template": "a", "base": 0, "params": "x"}):
        r = _call(w, "admin", "POST", path, bad)
        assert r.status_code in (400, 422), (bad, r.status_code, r.text)
    assert _sql(w, "SELECT COALESCE(jsonb_array_length(state->'versions'), 0) FROM cc_prompt_state") == [(0,)]
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_events") == [(0,)]


def test_sql_injection_in_names_and_unicode(w):
    for name in ("x'; DROP TABLE cc_assets; --", "a b", "ünï", "日本", "A", "-a", "a" * 65, "schema", "", "a/b", "a%00"):
        r = _call(w, "admin", "POST", "/api/prompts", {"name": name, "namespace_id": w.pay})
        assert r.status_code == 400, (name, r.status_code, r.text)
    for ns in ("ns_x'; DROP TABLE cc_assets;--", "cat_whatever", "", "ns_" + "0" * 40, None, 5):
        r = _call(w, "admin", "POST", "/api/prompts", {"name": "fine", "namespace_id": ns})
        assert r.status_code in (400, 404), (ns, r.status_code, r.text)
    for path in ("/api/prompts/x'%3B%20DROP%20TABLE%20cc_assets%3B--/resolve?namespace=" + w.pay,
                 "/api/prompts/%E6%97%A5%E6%9C%AC/resolve?namespace=" + w.pay,
                 f"/api/prompts/fine/resolve?namespace={w.pay}&label=x%27%3BDROP",
                 "/api/prompts/fine/resolve?namespace=ns_%27%3B--"):
        r = _call(w, "admin", "GET", path)
        assert r.status_code in (400, 404), (path, r.status_code)
    assert _sql(w, "SELECT COUNT(*) FROM cc_assets WHERE kind = 'prompt'") == [(0,)]
    # SQL text inside a template is data: stored and returned verbatim
    _make(w)
    sql = "'; DROP TABLE cc_prompt_state; -- \" \\ {{name}}"
    assert _version(w, template=sql).status_code == 200
    assert _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}").json()["template"] == sql
    uni = "Grüße {{name}} \U0001F600 日本語 é"
    assert _version(w, template=uni, base=1).status_code == 200
    assert _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}&version=2").json()["template"] == uni
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_state") == [(1,)]


def test_duplicate_names_and_repeated_query_keys(w):
    _make(w)
    again = _call(w, "admin", "POST", "/api/prompts", {"name": "greeter", "namespace_id": w.pay})
    assert again.status_code == 409
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_state") == [(1,)]
    r = _call(w, "admin", "GET", f"/api/prompts/greeter/resolve?{_q(w)}&label=a&label=b")
    assert r.status_code == 400
    r = _call(w, "admin", "GET", f"/api/prompts/greeter/resolve?{_q(w)}&namespace={w.misc}")
    assert r.status_code == 400
    r = _call(w, "admin", "GET", "/api/prompts/greeter/resolve")  # namespace is required
    assert r.status_code == 400
    r = _call(w, "admin", "POST", "/api/prompts", {"name": "x", "namespace_id": w.pay, "extra": 1})
    assert r.status_code == 400


def test_huge_label_lists_are_capped(w):
    pid = _make(w)
    _version(w)
    statuses = []
    for i in range(70):
        r = _call(w, "admin", "PUT", f"/api/prompts/greeter/labels/l{i}?{_q(w)}", {"version": 1, "base": 0})
        statuses.append(r.status_code)
    assert statuses[:64] == [200] * 64 and all(s in (400, 409, 422) for s in statuses[64:]), statuses
    (n,) = _sql(w, "SELECT (SELECT COUNT(*) FROM jsonb_object_keys(state->'labels')) FROM cc_prompt_state "
                   "WHERE asset_id = %s", (pid,))[0]
    assert n == 64


def test_the_write_rate_is_capped_per_principal(w, monkeypatch):
    from context_compiler import prompt_api
    _make(w)
    monkeypatch.setattr(prompt_api, "WRITES_PER_MINUTE", 3)
    prompt_api.reset_write_limits()
    codes = [_version(w, template=f"t{i} {{{{x}}}}", base=i).status_code for i in range(6)]
    assert codes[:3] == [200, 200, 200] and set(codes[3:]) == {429}, codes
    # reads are not limited by it
    assert _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}").status_code == 200


# ---------------------------------------------------------------- no body in audit or logs

def test_no_prompt_body_in_audit_rows_events_or_logs(w, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    pid = _make(w)
    _version(w, template=MARK + " {{name}}")
    _call(w, "admin", "PUT", f"/api/prompts/greeter/labels/production?{_q(w)}", {"version": 1, "base": 0})
    _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}&label=production")
    _call(w, "admin", "POST", f"/api/prompts/greeter/versions?{_q(w)}", {"template": MARK + "{{", "base": 1})  # an error
    assert MARK not in caplog.text
    events = json.dumps([r[0] for r in _sql(w, "SELECT event FROM cc_prompt_events")])
    assert MARK not in events
    assert MARK not in json.dumps(_sql(w, "SELECT detail, resource_id, action FROM cc_audit_log"))
    ver = _call(w, "admin", "POST", f"/api/prompts/greeter/versions?{_q(w)}", {"template": MARK + " second", "base": 1})
    assert MARK not in ver.text
    actions = {a for (a,) in _sql(w, "SELECT action FROM cc_audit_log WHERE resource_id = %s", (pid,))}
    assert {"prompt_create", "prompt_version", "prompt_label"} <= actions


def test_local_mode_works_for_the_local_admin(monkeypatch):
    """One user on loopback: the same routes, the local admin manages every namespace (the core answers `local_mode`)."""
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    monkeypatch.setenv("CC_INSTALL_MODE", "local")
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    with scratch_dsn("cc_prompts_local") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            cat = store.create_catalog(conn, "Finance", "setup")
            ns = store.create_namespace(conn, cat, "Payments", "setup")
            conn.commit()
        app = server.create_app(dsn)
        admin = make_user(app, Role.ADMIN)
        c = remote_client(app)
        h = auth(admin.token)
        r = c.post("/api/prompts", json={"name": "greeter", "namespace_id": ns}, headers=h)
        assert r.status_code == 200, r.text
        r = c.post(f"/api/prompts/greeter/versions?namespace={ns}", json={"template": BODY, "base": 0}, headers=h)
        assert r.status_code == 200 and r.json()["version"] == 1, r.text
        r = c.get(f"/api/prompts/greeter/resolve?namespace={ns}", headers=h)
        assert r.status_code == 200 and r.json()["template"] == BODY
        r = c.post(f"/api/prompts/greeter/versions?namespace={ns}", json={"template": "x", "base": 0}, headers=h)
        assert r.status_code == 409 and r.json()["error"] == "stale_base"


# ---------------------------------------------------------------- fix round 1

def _each_route(w):
    q = _q(w)
    return (("POST", "/api/prompts", {"name": "zzz", "namespace_id": w.pay}),
            ("GET", f"/api/prompts/greeter?{q}", None),
            ("POST", f"/api/prompts/greeter/versions?{q}", {"template": "x", "base": 0}),
            ("PUT", f"/api/prompts/greeter/labels/production?{q}", {"version": 1, "base": 0}),
            ("POST", f"/api/prompts/greeter/rollback?{q}&label=production", {"to": 1, "base": 1}),
            ("GET", f"/api/prompts/greeter/resolve?{q}", None))


def test_outsider_is_404_and_browse_only_is_403_on_each_route(w):
    _make(w)
    _version(w)
    for method, path, body in _each_route(w):
        assert _call(w, "carol", method, path, body).status_code == 404, ("outsider", method, path)
        assert _call(w, "bob", method, path, body).status_code == 403, ("browse-only", method, path)
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_events") == [(1,)]


def test_a_prompt_addressed_with_another_namespace_is_404(w):
    _make(w)
    _version(w)
    other = f"namespace={w.pay2}"  # a namespace the admin manages, but the prompt is not in it
    for method, path, body in (("GET", f"/api/prompts/greeter?{other}", None),
                               ("POST", f"/api/prompts/greeter/versions?{other}", {"template": "y", "base": 1}),
                               ("PUT", f"/api/prompts/greeter/labels/production?{other}", {"version": 1, "base": 0}),
                               ("GET", f"/api/prompts/greeter/resolve?{other}", None)):
        r = _call(w, "admin", method, path, body)
        assert r.status_code == 404, (method, path, r.text)
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_events") == [(1,)]


def test_two_creators_racing_on_one_name(w):
    results: list = []
    gate = threading.Barrier(6)

    def creator():
        c = remote_client(w.app)
        gate.wait()
        results.append(_call(w, "admin", "POST", "/api/prompts", {"name": "racer", "namespace_id": w.pay}, client=c).status_code)

    threads = [threading.Thread(target=creator) for _ in range(6)]
    [t.start() for t in threads]
    [t.join(120) for t in threads]
    assert sorted(results) == [200] + [409] * 5, results
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_state") == [(1,)]
    assert _sql(w, "SELECT COUNT(*) FROM cc_assets WHERE kind = 'prompt'") == [(1,)]


def test_truncate_of_events_is_refused_even_for_the_owner(w):
    import psycopg
    _make(w)
    _version(w)
    with psycopg.connect(w.dsn) as conn:
        with pytest.raises(psycopg.Error):
            conn.execute("TRUNCATE cc_prompt_events")
        conn.rollback()
        with pytest.raises(psycopg.Error):
            conn.execute("DELETE FROM cc_prompt_events")
        conn.rollback()
        with pytest.raises(psycopg.Error):
            conn.execute("UPDATE cc_prompt_events SET actor = 'x'")
        conn.rollback()
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_events") == [(1,)]


def test_deleting_assets_and_namespaces_with_prompts_leaves_no_orphans(w):
    import psycopg
    from context_compiler import connector_store as cs
    pid = _make(w)
    _version(w)
    pid2 = _make(w, name="second", ns=w.pay2)
    _call(w, "admin", "POST", f"/api/prompts/second/versions?namespace={w.pay2}", {"template": "z", "base": 0})
    with psycopg.connect(w.dsn) as conn:
        cs._remove_nodes(conn, [(w.pay2, "schema")])  # a namespace holding a prompt, as a connector removes it
        conn.commit()
    assert _sql(w, "SELECT COUNT(*) FROM cc_assets WHERE asset_id = %s", (pid2,)) == [(0,)]
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_state WHERE asset_id = %s", (pid2,)) == [(0,)]
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_events WHERE asset_id = %s", (pid2,)) == [(0,)]
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_events WHERE asset_id = %s", (pid,)) == [(1,)]  # the other is intact
    with psycopg.connect(w.dsn) as conn:  # one asset by id, through the store's erase (audited)
        from context_compiler import prompt_registry as pr
        assert pr.erase(conn, [pid]) == 1
        conn.execute("DELETE FROM cc_assets WHERE asset_id = %s", (pid,))
        conn.commit()
    assert _sql(w, "SELECT (SELECT COUNT(*) FROM cc_prompt_state), (SELECT COUNT(*) FROM cc_prompt_events)") == [(0, 0)]
    audit = _sql(w, "SELECT detail FROM cc_audit_log WHERE action = 'prompt_events_erased'")
    assert audit and all(MARK not in d for (d,) in audit)


def test_ordinary_roles_cannot_use_the_erase_path(w):
    import psycopg
    pid = _make(w)
    _version(w)
    role = "cc_prompt_probe_" + w.dsn.split("dbname=")[-1].split()[0][-8:].replace("-", "_")
    with psycopg.connect(w.dsn, autocommit=True) as admin:
        admin.execute(f"CREATE ROLE {role} NOLOGIN")
        try:
            admin.execute(f"GRANT SELECT, INSERT, UPDATE ON cc_prompt_events, cc_prompt_state TO {role}")
            admin.execute(f"GRANT USAGE ON SCHEMA public TO {role}")
            for stmt in ("SELECT cc_prompt_events_erase(ARRAY['x'])",
                         "SET LOCAL cc.prompt_erase = 'on'; DELETE FROM cc_prompt_events"):
                with admin.transaction():
                    admin.execute(f"SET LOCAL ROLE {role}")
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        for part in stmt.split(";"):
                            admin.execute(part)
        finally:
            admin.execute(f"DROP OWNED BY {role}")
            admin.execute(f"DROP ROLE {role}")
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_events WHERE asset_id = %s", (pid,)) == [(1,)]


def test_the_state_cap_refuses_a_write_cleanly_and_resolve_still_works(w, monkeypatch):
    from context_compiler import prompt_registry as pr
    _make(w)
    monkeypatch.setattr(pr, "STATE_MAX_BYTES", 3000)
    codes = []
    for i in range(10):
        r = _version(w, template=f"version {i} " + "x" * 600, base=i if i < 3 else 3)
        codes.append(r.status_code)
        if r.status_code != 200:
            assert r.status_code == 413 and r.json()["error"] == "prompt_state_too_large" and "archive" in r.json()["hint"]
            break
    assert codes[:3] == [200, 200, 200] and codes[-1] == 413, codes
    assert _sql(w, "SELECT COALESCE(jsonb_array_length(state->'versions'), 0) FROM cc_prompt_state") == [(3,)]
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_events") == [(3,)]  # the refused write left no event
    for v in (1, 3):
        assert _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}&version={v}").status_code == 200
    # a label move is a write too: it is refused when the state is at the cap and the move would grow it past it
    monkeypatch.setattr(pr, "STATE_MAX_BYTES", 10)
    r = _call(w, "admin", "PUT", f"/api/prompts/greeter/labels/production?{_q(w)}", {"version": 1, "base": 0})
    assert r.status_code == 413 and r.json()["error"] == "prompt_state_too_large"


def test_the_real_state_cap_at_full_size_bodies(w):
    """Full-size (about 60 KB) templates: writes are accepted until the state would pass 3.5 MiB, then refused with a
    clear 413; every accepted version still resolves (the core's 4 MiB request cap is never reached)."""
    from context_compiler import prompt_registry as pr
    _make(w)
    accepted = 0
    for i in range(70):
        r = _version(w, template=f"{i:04d} " + "a" * 60_000, base=accepted)
        if r.status_code == 413:
            assert r.json()["error"] == "prompt_state_too_large"
            break
        assert r.status_code == 200, r.text
        accepted += 1
    assert 50 <= accepted <= 60, accepted
    (size,) = _sql(w, "SELECT octet_length(state::text) FROM cc_prompt_state")[0]
    assert size <= pr.STATE_MAX_BYTES
    assert _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}").status_code == 200
    assert _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}&version=1").status_code == 200


def test_a_stale_core_is_503_on_every_prompt_route(w, monkeypatch):
    from context_compiler import catalog
    pid = _make(w)
    _version(w)
    monkeypatch.setattr(catalog, "_PROMPTS_SUPPORTED", False)
    for method, path, body in _each_route(w):
        r = _call(w, "admin", method, path, body)
        if method == "GET" and path.startswith("/api/prompts/greeter?"):
            continue  # metadata only: no core call
        assert r.status_code == 503, (method, path, r.status_code, r.text)
    assert _sql(w, "SELECT COUNT(*) FROM cc_assets WHERE kind = 'prompt'") == [(1,)]  # create made nothing
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_events WHERE asset_id = %s", (pid,)) == [(1,)]


def test_duplicate_detection_uses_the_structured_field_not_the_message(w, monkeypatch):
    from context_compiler import prompt_registry as pr
    _make(w)
    assert _version(w).json()["version"] == 1
    real = pr.ask

    def reworded(*a, **k):
        out = real(*a, **k)
        if out.get("error") == "duplicate_version":
            out["detail"] = "an entirely different sentence"
        return out
    monkeypatch.setattr(pr, "ask", reworded)
    again = _version(w, base=1)
    assert again.status_code == 200 and again.json()["created"] is False and again.json()["version"] == 1
    retry = _version(w, base=0)  # stale base, same content
    assert retry.status_code == 200 and retry.json()["created"] is False


def test_an_event_without_a_server_time_is_refused(w, monkeypatch):
    from context_compiler import prompt_registry as pr
    pid = _make(w)
    real = pr.ask

    def no_time(*a, **k):
        out = real(*a, **k)
        out.get("event", {}).pop("at_ms", None)
        return out
    monkeypatch.setattr(pr, "ask", no_time)
    r = _version(w)
    assert r.status_code == 503
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_events WHERE asset_id = %s", (pid,)) == [(0,)]
    assert _sql(w, "SELECT COALESCE(jsonb_array_length(state->'versions'), 0) FROM cc_prompt_state") == [(0,)]


def test_rate_limit_counts_only_valid_authenticated_writes_per_principal(w, monkeypatch):
    from context_compiler import prompt_api
    _make(w)
    monkeypatch.setattr(prompt_api, "WRITES_PER_MINUTE", 3)
    prompt_api.reset_write_limits()
    path = f"/api/prompts/greeter/versions?{_q(w)}"
    for _ in range(6):  # malformed and unauthorised requests do not use the quota
        assert _call(w, "admin", "POST", path, raw="{bad").status_code == 400
        assert _call(w, "carol", "POST", path, {"template": "x", "base": 0}).status_code == 404
    assert w.c.post(path, json={"template": "x", "base": 0}).status_code == 401
    codes = [_version(w, template=f"t{i} {{{{x}}}}", base=i).status_code for i in range(4)]
    assert codes == [200, 200, 200, 429], codes
    # another principal has a bucket of its own
    assert _call(w, "alice", "POST", path, {"template": "x", "base": 3}).status_code == 403


def test_content_length_lies_and_chunked_bodies_over_the_cap(w):
    _make(w)
    path = f"/api/prompts/greeter/versions?{_q(w)}"
    huge = b'{"template": "' + b"a" * (300 * 1024) + b'", "base": 0}'

    def chunks():
        for i in range(0, len(huge), 8192):
            yield huge[i:i + 8192]
    r = _call(w, "admin", "POST", path, raw=chunks())  # chunked: no Content-Length at all
    assert r.status_code == 413
    headers = {**auth(w.users["admin"].token), "X-CC-Workspace": w.ws, "Content-Type": "application/json",
               "Content-Length": "10"}
    r = w.c.post(path, content=huge, headers=headers)  # a lie: says 10, sends 300 KiB
    assert r.status_code in (400, 413)
    assert _sql(w, "SELECT COALESCE(jsonb_array_length(state->'versions'), 0) FROM cc_prompt_state") == [(0,)]


def test_bool_float_and_negative_bases_and_odd_label_paths(w):
    _make(w)
    _version(w)
    path = f"/api/prompts/greeter/versions?{_q(w)}"
    for base in (True, False, 1.0, 0.5, -1, "1", None, [1], 2 ** 40):
        r = _call(w, "admin", "POST", path, {"template": "other", "base": base})
        assert r.status_code == 400, (base, r.status_code, r.text)
    for label in ("%2F", "a%2Fb", "%C3%BC", "%E6%97%A5", "..", "a%00b", "A", "x" * 65):
        r = _call(w, "admin", "PUT", f"/api/prompts/greeter/labels/{label}?{_q(w)}", {"version": 1, "base": 0})
        assert r.status_code in (400, 404, 405), (label, r.status_code, r.text)
    assert _sql(w, "SELECT COALESCE((SELECT COUNT(*) FROM jsonb_object_keys(state->'labels')), 0) FROM cc_prompt_state") == [(0,)]


# ---------------------------------------------------------------- Task 8 re-review carry-overs

def test_the_erase_audit_row_names_every_erased_id(w):
    import psycopg
    from context_compiler import prompt_registry as pr
    ids = [_make(w, name=f"p{i}") for i in range(3)]
    for i in range(3):
        _call(w, "admin", "POST", f"/api/prompts/p{i}/versions?{_q(w)}", {"template": f"t{i}", "base": 0})
    with psycopg.connect(w.dsn) as conn:
        assert pr.erase(conn, ids) == 3
        conn.commit()
    (rid, detail), = _sql(w, "SELECT resource_id, detail FROM cc_audit_log WHERE action = 'prompt_events_erased'")
    assert all(i in detail for i in ids), detail
    assert "assets=3" in detail and "events=3" in detail
    assert all(i in rid for i in ids), rid  # three ids fit the 255-char column
    # many ids: the column holds first..last and the count, the detail every id
    assert pr.erase_resource_id([f"asset_{n:040d}" for n in range(20)]) == \
        f"asset_{0:040d}..asset_{19:040d} (+18)"


def test_the_erase_function_pins_search_path_with_pg_temp_last(w):
    (cfg,), = _sql(w, "SELECT proconfig FROM pg_proc WHERE proname = 'cc_prompt_events_erase'")
    assert cfg == ["search_path=public, pg_temp"], cfg


def test_a_role_holding_delete_cannot_use_the_flag_by_hand(w):
    """The trigger honours the flag only when the deleting role is the erase function's definer, so a role that was
    (wrongly) granted DELETE gets nothing from SET LOCAL cc.prompt_erase. The owner itself can still do it; the guard
    is against accidents and ordinary roles, not the owner (who could drop the trigger)."""
    import psycopg
    pid = _make(w)
    _version(w)
    role = "cc_prompt_del_" + w.dsn.split("dbname=")[-1].split()[0][-8:].replace("-", "_")
    with psycopg.connect(w.dsn, autocommit=True) as admin:
        admin.execute(f"CREATE ROLE {role} NOLOGIN BYPASSRLS")  # RLS aside: only the trigger is under test
        try:
            admin.execute(f"GRANT SELECT, DELETE ON cc_prompt_events TO {role}")
            admin.execute(f"GRANT USAGE ON SCHEMA public TO {role}")
            with pytest.raises(psycopg.errors.RaiseException), admin.transaction():
                admin.execute(f"SET LOCAL ROLE {role}")
                admin.execute("SET LOCAL cc.prompt_erase = 'on'")
                admin.execute("DELETE FROM cc_prompt_events")
        finally:
            admin.execute(f"DROP OWNED BY {role}")
            admin.execute(f"DROP ROLE {role}")
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_events WHERE asset_id = %s", (pid,)) == [(1,)]


def test_a_second_organisation_cannot_see_or_write_prompt_rows_under_the_tenant_role(w):
    """Org B's tenant session (the `cc_tenant` role, '*org' over org B) sees none of org A's prompt state or events and
    cannot insert or change them. Through the routes a second org cannot be reached: principals have no org of their
    own yet (rls.tenant_scope maps every principal to catalog.ORG_DEFAULT), so the route-level isolation is the
    cross-workspace IDOR test above."""
    import psycopg
    from context_compiler import rls, prompt_registry as pr
    pid_a = _make(w)
    _version(w, template=BODY + MARK)
    with psycopg.connect(w.dsn) as conn:
        conn.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_b', 'B')")
        cat_b = store.create_catalog(conn, "B cat", "setup", org_id="org_b")
        ns_b = store.create_namespace(conn, cat_b, "B ns", "setup")
        pid_b = pr.create(conn, ns_b, "b-prompt", "setup")
        conn.execute("INSERT INTO cc_prompt_events (asset_id, at, action, actor, event) "
                     "VALUES (%s, now(), 'prompt_version', 'setup', '{}'::jsonb)", (pid_b,))
        conn.commit()
    with psycopg.connect(w.dsn) as c:
        rls.enter_tenant(c, rls.ORG_SCOPE, "org_b")
        try:
            assert c.execute("SELECT asset_id FROM cc_prompt_state").fetchall() == [(pid_b,)]
            assert {r[0] for r in c.execute("SELECT asset_id FROM cc_prompt_events")} == {pid_b}
            assert MARK not in json.dumps(c.execute("SELECT state FROM cc_prompt_state").fetchall())
            with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
                c.execute("INSERT INTO cc_prompt_events (asset_id, at, action, actor, event) "
                          "VALUES (%s, now(), 'x', 'evil', '{}'::jsonb)", (pid_a,))
            with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
                c.execute("INSERT INTO cc_prompt_state (asset_id, state, updated_by) VALUES (%s, '{}'::jsonb, 'e')",
                          (pid_a,))
            assert c.execute("UPDATE cc_prompt_state SET updated_by = 'evil' WHERE asset_id = %s",
                             (pid_a,)).rowcount == 0
        finally:
            rls.leave_tenant(c, True)
    with psycopg.connect(w.dsn) as c:  # and org A's session does not see org B's
        from context_compiler import catalog
        rls.enter_tenant(c, rls.ORG_SCOPE, catalog.ORG_DEFAULT)
        try:
            assert c.execute("SELECT asset_id FROM cc_prompt_state").fetchall() == [(pid_a,)]
        finally:
            rls.leave_tenant(c, True)
    assert _sql(w, "SELECT updated_by FROM cc_prompt_state WHERE asset_id = %s", (pid_a,)) != [("evil",)]


def test_a_planted_same_named_erase_function_in_another_schema_gets_nothing(w):
    """The trigger names `public.cc_prompt_events_erase(text[])` and pins its own search_path, so a role (granted DELETE
    by mistake) that owns a same-named function in a schema earlier on its search_path cannot pass as the definer."""
    import psycopg
    pid = _make(w)
    _version(w)
    role = "cc_prompt_plant_" + w.dsn.split("dbname=")[-1].split()[0][-8:].replace("-", "_")
    with psycopg.connect(w.dsn, autocommit=True) as admin:
        admin.execute(f"CREATE ROLE {role} NOLOGIN BYPASSRLS")
        try:
            admin.execute(f"CREATE SCHEMA {role} AUTHORIZATION {role}")
            admin.execute(f"GRANT SELECT, DELETE ON cc_prompt_events TO {role}")
            admin.execute(f"GRANT USAGE ON SCHEMA public TO {role}")
            with pytest.raises(psycopg.errors.RaiseException), admin.transaction():
                admin.execute(f"SET LOCAL ROLE {role}")
                admin.execute(f"CREATE FUNCTION {role}.cc_prompt_events_erase(ids text[]) RETURNS bigint "
                              "LANGUAGE sql AS 'SELECT 0::bigint'")
                admin.execute(f"SET LOCAL search_path = {role}, public")
                admin.execute("SET LOCAL cc.prompt_erase = 'on'")
                admin.execute("DELETE FROM cc_prompt_events")
        finally:
            admin.execute(f"DROP SCHEMA IF EXISTS {role} CASCADE")
            admin.execute(f"DROP OWNED BY {role}")
            admin.execute(f"DROP ROLE {role}")
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_events WHERE asset_id = %s", (pid,)) == [(1,)]
    (cfg,), = _sql(w, "SELECT proconfig FROM pg_proc WHERE proname = 'cc_prompt_events_append_only'")
    assert cfg == ["search_path=public, pg_temp"], cfg
