"""Tool registry, tool access and tool policy API (R2 slice 2, Task 9; spec 7.1, 8) on a scratch Postgres database
(never ccdb), in shared mode: every route is in both tables; account routes are org-admin only; workspace routes are
404 to non-members; the Tools page verdicts are tool_filter's answers on the caller's chain; withdrawing writes
(register, unregister, policy to withhold, grant revoke, grant lowered) answer the replica acknowledgement and audit
it; a member sees their own decision rows, a workspace admin all; counts equal the rows they count."""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from fastapi.routing import APIRoute  # noqa: E402

from context_compiler import catalog  # noqa: E402
from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import tool_access_store as tstore  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import scope, server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import ACCOUNT, ROUTE_SCOPES, WS_MEMBER  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402

TOOL_ROUTES = {
    ("GET", "/api/w/{workspace_id}/tools"): ("read", WS_MEMBER),
    ("GET", "/api/w/{workspace_id}/tool-access"): ("read", WS_MEMBER),
    ("GET", "/api/account/tools"): ("config", ACCOUNT),
    ("POST", "/api/account/tools"): ("config", ACCOUNT),
    ("DELETE", "/api/account/tools/{asset_id}"): ("config", ACCOUNT),
    ("GET", "/api/account/tool-access"): ("config", ACCOUNT),
    ("GET", "/api/account/tool-policy"): ("config", ACCOUNT),
    ("PUT", "/api/account/tool-policy"): ("config", ACCOUNT),
}
TOOL_KEYS = {"asset_id", "kind", "name", "catalog_id", "catalog_name", "namespace_id", "namespace_name", "verdict",
             "chain_failed"}


@pytest.fixture
def w(monkeypatch):
    """ws_fin bound to Finance (schema Payments: refund_payment, mcp server github); Support (schema Tickets:
    ticket_lookup) is bound nowhere. alice (member, read on Payments), bob (member, no grant), wsadm (ws admin of
    ws_fin), out (no workspace), admin (org admin)."""
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_toolapi") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            fin = store.create_catalog(conn, "Finance", "setup")
            pay = store.create_namespace(conn, fin, "Payments", "setup")
            sup = store.create_catalog(conn, "Support", "setup")
            tic = store.create_namespace(conn, sup, "Tickets", "setup")
            refund = tstore.register_tool(conn, pay, "tool", "refund_payment", "pays money back", "setup")
            github = tstore.register_tool(conn, pay, "mcp_server", "github", "", "setup")
            ticket = tstore.register_tool(conn, tic, "tool", "ticket_lookup", "", "setup")
            conn.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        roles = {"alice": Role.VIEWER, "bob": Role.VIEWER, "wsadm": Role.VIEWER, "out": Role.VIEWER,
                 "admin": Role.ADMIN}
        users = {n: make_user(app, r) for n, r in roles.items()}
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(users[n].name, r, True) for n, r in roles.items()], complete=False)
            ws = wstore.create_workspace(conn, "Fin team", "", [{"catalog": fin, "access": "read_write"}], None,
                                         [users["alice"].name, users["bob"].name], [users["wsadm"].name], False,
                                         "setup")
            store.set_grant(conn, users["alice"].name, pay, "read", "setup")
            conn.commit()
        yield SimpleNamespace(app=app, dsn=dsn, users=users, ws=ws, fin=fin, pay=pay, sup=sup, tic=tic,
                              refund=refund, github=github, ticket=ticket, c=remote_client(app))


def _call(w, who, method, path, body=None):
    kw = {"headers": auth(w.users[who].token)}
    if body is not None:
        kw["json"] = body
    return w.c.request(method, path, **kw)


def _fill(path, w, **ids):
    for k, v in {"workspace_id": w.ws, "asset_id": "asset_" + "0" * 16, **ids}.items():
        path = path.replace("{" + k + "}", v)
    return path


def _sql(w, q, args=(), commit=False):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        cur = conn.execute(q, args)
        rows = cur.fetchall() if cur.description else []
        if commit:
            conn.commit()
        return rows


def _replica(w):
    """One live replica far ahead of any epoch: it has acknowledged every withdrawal."""
    _sql(w, """INSERT INTO cc_dataplane_replicas (replica_id, kind, started_at, heartbeat_at, auth_epoch)
               VALUES ('r1', 'proxy', NOW(), NOW(), 1000000000)""", commit=True)


def test_every_new_route_is_in_both_tables(w):
    served = {(m, r.path) for r in w.app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}}
    tools = {k for k in served if k[1].startswith(("/api/w/", "/api/account/")) and "tool" in k[1]}
    assert tools == set(TOOL_ROUTES)
    for k, (perm, cls) in TOOL_ROUTES.items():
        assert ROUTE_PERMISSIONS[k] == perm and ROUTE_SCOPES[k] == cls, k


def test_account_tool_routes_refuse_non_admins_403(w):
    account = [k for k, (_, cls) in TOOL_ROUTES.items() if cls == ACCOUNT]
    for who in ("alice", "bob", "wsadm", "out"):
        for method, path in account:
            r = _call(w, who, method, _fill(path, w), {} if method in ("POST", "PUT") else None)
            assert r.status_code == 403, (who, method, path, r.text)
    assert _call(w, "admin", "GET", "/api/account/tools").status_code == 200


def test_ws_tool_routes_answer_404_to_non_members(w):
    for method, path in [k for k, (_, cls) in TOOL_ROUTES.items() if cls == WS_MEMBER]:
        r = _call(w, "out", method, _fill(path, w))
        assert r.status_code == 404 and r.json() == {"error": "workspace_not_found"}, (method, path, r.text)
        r2 = _call(w, "alice", method, _fill(path, w, workspace_id="ws_0000000000000000"))
        assert (r2.status_code, r2.json()) == (r.status_code, r.json())


def _decide_directly(w, who, keys, op=None):
    """tool_filter's (or `op`'s) answer for `who` from the database, as the proxy's snapshot would give it."""
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        version, nodes = store.read_nodes(conn)
        workspaces, bindings = wstore.read_workspaces(conn)
        registry, policy, _ = tstore.read_registry(conn)
        snap = catalog.snapshot("shared", nodes, version, workspaces, bindings, registry, policy)
        who2 = scope.principal_of(conn, {"sub": w.users[who].name, "role": Role.VIEWER})[1]
        return (op or catalog.tool_filter)(snap, who2, w.ws, keys)


def test_tools_page_verdicts_match_the_proxy_decision(w):
    for who in ("alice", "bob", "wsadm"):
        r = _call(w, who, "GET", f"/api/w/{w.ws}/tools")
        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) == {"tools", "policy", "policy_version"}
        assert body["policy"] == {"unregistered_tools": "allow"} and isinstance(body["policy_version"], int)
        rows = body["tools"]
        assert all(set(t) == TOOL_KEYS for t in rows)
        # only registrations reachable from the workspace (its bound catalogs): ticket_lookup is in Support
        assert [(t["name"], t["kind"]) for t in rows] == [("github", "mcp_server"), ("refund_payment", "tool")]
        assert {t["catalog_name"] for t in rows} == {"Finance"} and {t["namespace_name"] for t in rows} == {"Payments"}
        # a tool row is tool_filter's verdict on its name, an mcp_server row server_filter's (attached whole)
        expect = {}
        for op, key in ((catalog.server_filter, "github"), (catalog.tool_filter, "refund_payment")):
            direct = _decide_directly(w, who, [key], op)
            assert "error" not in direct
            expect.update({k: "allowed" for k in direct["allowed"]})
            expect.update({x["key"]: x["reason"] for x in direct["withheld"]})
        assert [t["verdict"] for t in rows] == [expect["github"], expect["refund_payment"]], who
    alice = {t["name"]: t["verdict"] for t in _call(w, "alice", "GET", f"/api/w/{w.ws}/tools").json()["tools"]}
    bob = {t["name"]: t["verdict"] for t in _call(w, "bob", "GET", f"/api/w/{w.ws}/tools").json()["tools"]}
    assert alice == {"github": "allowed", "refund_payment": "allowed"}
    assert bob == {"github": "no_grant", "refund_payment": "no_grant"}


def test_skipped_registration_is_shown_on_the_account_registry_only(w):
    _sql(w, """INSERT INTO cc_assets (asset_id, namespace_id, kind, name, description, created_by)
               VALUES ('asset_legacy00000000', %s, 'mcp_server', 'My Server', '', 'r1')""", (w.pay,), commit=True)
    body = _call(w, "admin", "GET", "/api/account/tools").json()
    assert body["skipped"] == ["asset_legacy00000000"]
    gov = {t["asset_id"]: t["governs"] for t in body["tools"]}
    assert gov == {"asset_legacy00000000": False, w.refund: True, w.github: True, w.ticket: True}
    reach = {t["name"]: [x["id"] for x in t["workspaces"]] for t in body["tools"]}
    assert w.ws in reach["refund_payment"] and w.ws not in reach["ticket_lookup"]
    names = [t["name"] for t in _call(w, "alice", "GET", f"/api/w/{w.ws}/tools").json()["tools"]]
    assert "My Server" not in names


def test_governs_is_rusts_registry_skipped(w, monkeypatch):
    """`governs` and `skipped` come from the snapshot (Rust's Registry::skipped), not a Python name rule."""
    real = catalog.skipped
    monkeypatch.setattr(catalog, "skipped", lambda snap: sorted(set(real(snap)) | {w.refund}))
    body = _call(w, "admin", "GET", "/api/account/tools").json()
    assert w.refund in body["skipped"]
    assert {t["asset_id"]: t["governs"] for t in body["tools"]}[w.refund] is False
    names = [t["name"] for t in _call(w, "alice", "GET", f"/api/w/{w.ws}/tools").json()["tools"]]
    assert "refund_payment" not in names and "github" in names


def test_an_mcp_server_row_is_server_filters_verdict(w, monkeypatch):
    """The row of an `mcp_server` asks server_filter for the server name (never a probe tool key)."""
    seen = []
    real = catalog.server_filter
    monkeypatch.setattr(catalog, "server_filter", lambda *a: seen.append(list(a[3])) or real(*a))
    monkeypatch.setattr(catalog, "tool_filter", lambda *a: seen.append(list(a[3])) or
                        {"allowed": list(a[3]), "withheld": [], "unregistered": []})
    rows = _call(w, "alice", "GET", f"/api/w/{w.ws}/tools").json()["tools"]
    assert sorted(seen) == [["github"], ["refund_payment"]]
    assert {t["name"]: t["verdict"] for t in rows} == {"github": "allowed", "refund_payment": "allowed"}
    # a failed server_filter withholds the row with its code (fail closed)
    monkeypatch.setattr(catalog, "server_filter", lambda *a: {
        "allowed": [], "withheld": [{"key": "github", "reason": "engine_error", "asset_id": None,
                                     "chain_failed": None}], "unregistered": [], "error": "engine_error"})
    rows = _call(w, "alice", "GET", f"/api/w/{w.ws}/tools").json()["tools"]
    assert {t["name"]: t["verdict"] for t in rows}["github"] == "engine_error"


def test_register_and_unregister_answer_ack_counts_and_audit(w):
    _replica(w)
    r = _call(w, "admin", "POST", "/api/account/tools",
              {"namespace_id": w.pay, "kind": "tool", "name": "wire_money", "description": "secret words"})
    assert r.status_code == 200, r.text
    aid = r.json()["asset_id"]
    assert r.json() == {"ok": True, "asset_id": aid, "replicas": {"acked": 1, "pending": 0}}
    rows = _sql(w, "SELECT actor, detail FROM cc_audit_log WHERE action = 'tool_register' AND resource_id = %s",
                (aid,))
    assert rows and rows[0][0] == w.users["admin"].name and "acked=1 pending=0" in rows[0][1]
    assert "secret words" not in rows[0][1]
    for bad in ({"namespace_id": w.pay, "kind": "tool", "name": "has space"},
                {"namespace_id": w.pay, "kind": "mcp_server", "name": "a.b"},
                {"namespace_id": w.pay, "kind": "dataset", "name": "x"},
                {"namespace_id": "ns_nope", "kind": "tool", "name": "x"}):
        assert _call(w, "admin", "POST", "/api/account/tools", bad).status_code == 400, bad
    # an unknown namespace is refused by the tenant role's RLS check before the FK: the same 400, nothing written
    r = _call(w, "admin", "POST", "/api/account/tools", {"namespace_id": "ns_nope", "kind": "tool", "name": "x"})
    assert (r.status_code, r.json()) == (400, {"error": "unknown namespace"}), r.text
    assert _sql(w, "SELECT 1 FROM cc_assets WHERE namespace_id = 'ns_nope'") == []
    r = _call(w, "admin", "DELETE", f"/api/account/tools/{aid}")
    assert r.json() == {"ok": True, "replicas": {"acked": 1, "pending": 0}}
    assert _sql(w, "SELECT detail FROM cc_audit_log WHERE action = 'tool_unregister' AND resource_id = %s",
                (aid,)) == [("acked=1 pending=0",)]
    assert _call(w, "admin", "DELETE", f"/api/account/tools/{aid}").status_code == 404


def test_a_foreign_asset_id_is_404_like_a_missing_one(w):
    other = store.add_asset  # an asset of another kind is not a tool registration
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        ds = other(conn, w.pay, "dataset", "ledger", "", "setup")
        conn.commit()
    missing = _call(w, "admin", "DELETE", "/api/account/tools/asset_" + "f" * 16)
    foreign = _call(w, "admin", "DELETE", f"/api/account/tools/{ds}")
    malformed = _call(w, "admin", "DELETE", "/api/account/tools/x'1")
    assert (foreign.status_code, foreign.json()) == (missing.status_code, missing.json()) == \
        (404, {"error": "no such tool registration"})
    assert (malformed.status_code, malformed.json()) == (missing.status_code, missing.json())
    assert _sql(w, "SELECT 1 FROM cc_assets WHERE asset_id = %s", (ds,)) == [(1,)]


def test_policy_put_to_withhold_acks(w):
    _replica(w)
    assert _call(w, "admin", "GET", "/api/account/tool-policy").json()["unregistered_tools"] == "allow"
    r = _call(w, "admin", "PUT", "/api/account/tool-policy", {"unregistered_tools": "withhold"}).json()
    assert r["unregistered_tools"] == "withhold" and r["changed"] is True
    assert r["replicas"] == {"acked": 1, "pending": 0} and r["updated_by"] == w.users["admin"].name
    same = _call(w, "admin", "PUT", "/api/account/tool-policy", {"unregistered_tools": "withhold"}).json()
    assert same["changed"] is False and "replicas" not in same
    back = _call(w, "admin", "PUT", "/api/account/tool-policy", {"unregistered_tools": "allow"}).json()
    assert back["changed"] is True and "replicas" not in back, "loosening bumps the version only"
    assert _call(w, "admin", "PUT", "/api/account/tool-policy", {"unregistered_tools": "deny"}).status_code == 400
    details = _sql(w, "SELECT detail FROM cc_audit_log WHERE action = 'tool_policy_update' ORDER BY id")
    assert details == [("unregistered_tools=withhold acked=1 pending=0",), ("unregistered_tools=allow",)]
    page = _call(w, "alice", "GET", f"/api/w/{w.ws}/tools").json()
    assert page["policy"] == {"unregistered_tools": "allow"}


def test_grant_revoke_answers_replicas(w):
    _replica(w)
    alice = w.users["alice"].name
    raised = _call(w, "admin", "PUT", "/api/admin/catalog/grants",
                   {"principal": alice, "scope": w.pay, "privilege": "content"}).json()
    assert raised == {"ok": True}, "raising a grant withdraws nothing"
    lowered = _call(w, "admin", "PUT", "/api/admin/catalog/grants",
                    {"principal": alice, "scope": w.pay, "privilege": "browse"}).json()
    assert lowered == {"ok": True, "replicas": {"acked": 1, "pending": 0}}
    verdicts = {t["name"]: t["verdict"] for t in _call(w, "alice", "GET", f"/api/w/{w.ws}/tools").json()["tools"]}
    assert verdicts == {"github": "browse_only", "refund_payment": "browse_only"}
    r = _call(w, "admin", "DELETE", f"/api/admin/catalog/grants?principal={alice}&scope={w.pay}").json()
    assert r == {"ok": True, "revoked": True, "replicas": {"acked": 1, "pending": 0}}
    again = _call(w, "admin", "DELETE", f"/api/admin/catalog/grants?principal={alice}&scope={w.pay}").json()
    assert again == {"ok": True, "revoked": False}
    actions = [a for (a,) in _sql(w, """SELECT action FROM cc_audit_log
                                        WHERE action LIKE 'catalog_grant_%%' ORDER BY id""")]
    # every change is audited: the raise, the lowering and the revoke
    assert actions == ["catalog_grant_set", "catalog_grant_lower", "catalog_grant_revoke"]
    added = _call(w, "admin", "POST", "/api/admin/catalog/assets",
                  {"namespace_id": w.pay, "kind": "tool", "name": "via_r1"}).json()
    assert added["ok"] is True and added["replicas"] == {"acked": 1, "pending": 0}


def _decisions(w, rows):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        tstore.insert_decisions(conn, rows)
        conn.commit()


def _row(w, who, tool, reason="no_grant"):
    return {"request_id": str(uuid.uuid4()), "workspace_id": w.ws, "principal_id": w.users[who].name,
            "chain": [w.users[who].name], "phase": "request", "tool": tool, "asset_id": w.refund,
            "outcome": "withheld", "reason": reason, "policy_version": 1}


def test_member_sees_own_rows_admin_sees_all(w):
    _decisions(w, [_row(w, "alice", "refund_payment"), _row(w, "bob", "refund_payment"),
                   _row(w, "bob", "mcp__github__x")])
    mine = _call(w, "bob", "GET", f"/api/w/{w.ws}/tool-access").json()
    assert mine["rows_scope"] == "own" and {r["principal_id"] for r in mine["rows"]} == {w.users["bob"].name}
    assert len(mine["rows"]) == 2
    alice = _call(w, "alice", "GET", f"/api/w/{w.ws}/tool-access").json()
    assert [r["principal_id"] for r in alice["rows"]] == [w.users["alice"].name]
    every = _call(w, "wsadm", "GET", f"/api/w/{w.ws}/tool-access").json()
    assert every["rows_scope"] == "all" and len(every["rows"]) == 3
    assert _call(w, "admin", "GET", f"/api/w/{w.ws}/tool-access").json()["rows_scope"] == "all"


def test_counts_equal_decision_rows(w):
    import time
    rows = [_row(w, "alice", "refund_payment"), _row(w, "bob", "refund_payment"), _row(w, "bob", "mcp__github__x")]
    _decisions(w, rows)
    now = int(time.time())
    counts = {}
    for r in rows:
        k = (now, w.ws, r["tool"], "withheld")
        counts[k] = counts.get(k, 0) + 1
    counts[(now, w.ws, "Bash", "unregistered")] = 4
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        tstore.upsert_minutes(conn, counts)
        conn.commit()
    page = _call(w, "wsadm", "GET", f"/api/w/{w.ws}/tool-access").json()
    withheld = {c["tool"]: c["count"] for c in page["counts"] if c["outcome"] == "withheld"}
    per_tool = {}
    for r in page["rows"]:
        per_tool[r["tool"]] = per_tool.get(r["tool"], 0) + 1
    assert withheld == per_tool == {"refund_payment": 2, "mcp__github__x": 1}
    acct = _call(w, "admin", "GET", "/api/account/tool-access").json()
    assert sum(c["count"] for c in acct["counts"] if c["outcome"] == "withheld") == len(rows)
    assert acct["unregistered"][0]["tool"] == "Bash" and acct["unregistered"][0]["count"] == 4
