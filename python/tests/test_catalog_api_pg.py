"""The Catalog (read) and Admin (write) routes on a scratch Postgres database (never ccdb): the tree shows names for
`browse` and counts only for `read`, effective privileges name their source, admin routes write and only admins
may call them."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from _c3_world import _get, world  # noqa: E402,F401
from _dash import auth, remote_client  # noqa: E402


def test_the_catalog_tree_shows_names_for_browse_and_counts_only_for_read(world):
    w = world
    names = {n["name"] for n in _get(w, "aud", "/api/catalog/tree").json()["nodes"]}
    assert {"Finance", "Payroll", "Support", "Tier 1"} <= names
    node = _get(w, "aud", f"/api/catalog/nodes/{w.fin_ns}").json()
    assert node["readable"] is False and node["summary"] is None and node["assets"] is None
    assert [p["name"] for p in node["path"]] == ["Organization", "Finance", "Payroll"]
    own = _get(w, "fin", f"/api/catalog/nodes/{w.fin_ns}").json()
    assert own["readable"] is True and own["summary"]["runs"] == 3
    assert _get(w, "sup", f"/api/catalog/nodes/{w.fin_ns}").status_code == 404
    eff = _get(w, "fin", f"/api/catalog/effective/{w.fin_ns}").json()["effective"]
    assert eff["privilege"] == "content" and eff["source"] == {"kind": "grant", "on": w.fin_cat, "granted": "content"}


def test_admin_routes_write_and_only_admins_may_call_them(world):
    w = world
    c = remote_client(w.app)
    admin = auth(w.users["admin"].token)
    cat = c.post("/api/admin/catalog/catalogs", json={"name": "Legal"}, headers=admin).json()["id"]
    ns = c.post("/api/admin/catalog/namespaces", json={"catalog_id": cat, "name": "Contracts"}, headers=admin).json()
    assert ns["ok"] and ns["id"].startswith("ns_")
    assert c.post("/api/admin/catalog/catalogs", json={"name": "Legal"}, headers=admin).status_code == 400
    assert c.put("/api/admin/catalog/grants", json={"principal": w.users["sup"].name, "scope": cat,
                                                     "privilege": "read"}, headers=admin).json() == {"ok": True}
    eff = c.get("/api/admin/catalog/effective", params={"user": w.users["sup"].name, "node": ns["id"]},
                headers=admin).json()
    assert eff["effective"]["privilege"] == "read"
    assert c.put(f"/api/admin/catalog/namespaces/{ns['id']}/budget", json={"monthly_usd": 250},
                 headers=admin).json() == {"ok": True}
    assert c.post("/api/admin/catalog/assets", json={"namespace_id": ns["id"], "kind": "agent", "name": "redliner"},
                  headers=admin).json()["ok"] is True
    for who in ("fin", "sup"):
        h = auth(w.users[who].token)
        assert c.post("/api/admin/catalog/catalogs", json={"name": "X"}, headers=h).status_code == 403
        assert c.get("/api/admin/catalog/grants", headers=h).status_code == 403


def test_assigning_a_non_uuid_run_id_is_a_400_and_a_valid_one_is_assigned(world):
    w = world
    c = remote_client(w.app)
    admin = auth(w.users["admin"].token)
    url = f"/api/admin/catalog/namespaces/{w.fin_ns}/runs"
    r = c.post(url, json={"run_ids": ["not-a-uuid"]}, headers=admin)
    assert r.status_code == 400 and "psycopg" not in r.text
    assert c.post(url, json={"run_ids": w.legacy}, headers=admin).json() == {"ok": True, "assigned": 2}


def test_admin_writes_ask_rust_for_manage_and_unknown_targets_are_refused(world):
    import psycopg
    w = world
    c = remote_client(w.app)
    admin = auth(w.users["admin"].token)
    sup = w.users["sup"].name
    r = c.put("/api/admin/catalog/grants", json={"principal": sup, "scope": "cat_nonexistent", "privilege": "read"},
              headers=admin)
    assert r.status_code == 404 and r.json() == {"error": "no such node"}
    with psycopg.connect(w.dsn) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cc_catalog_grants WHERE scope_id = 'cat_nonexistent'").fetchone()[0] == 0
    assert c.delete("/api/admin/catalog/grants", params={"principal": sup, "scope": "cat_nonexistent"},
                    headers=admin).status_code == 404
    assert c.put("/api/admin/catalog/nodes/ns_nonexistent/name", json={"name": "x"}, headers=admin).status_code == 404
    assert c.post("/api/admin/catalog/namespaces", json={"catalog_id": "cat_nonexistent", "name": "x"},
                  headers=admin).status_code == 404
    assert c.post("/api/admin/catalog/namespaces/ns_nonexistent/runs", json={"run_ids": w.legacy},
                  headers=admin).status_code == 404
    assert c.put("/api/admin/catalog/namespaces/ns_nonexistent/budget", json={"monthly_usd": 1},
                 headers=admin).status_code == 404
    assert c.post("/api/admin/catalog/assets", json={"namespace_id": "ns_nonexistent", "kind": "agent", "name": "a"},
                  headers=admin).status_code == 404
    assert c.post("/api/admin/catalog/catalogs", json={"name": "Ops"}, headers=admin).status_code == 200


def test_grant_delete_rename_clash_principal_check_and_body_guards(world):
    w = world
    c = remote_client(w.app)
    admin = auth(w.users["admin"].token)
    sup = w.users["sup"].name
    scope = next(g["scope"] for g in c.get("/api/admin/catalog/grants", headers=admin).json()["grants"]
                 if g["principal"] == sup)
    assert c.delete("/api/admin/catalog/grants", params={"principal": "bad principal!", "scope": scope},
                    headers=admin).status_code == 400
    revoked = c.delete("/api/admin/catalog/grants", params={"principal": sup, "scope": scope}, headers=admin).json()
    assert revoked == {"ok": True, "revoked": True, "replicas": {"acked": 0, "pending": 0}}  # slice 2: it withdrew
    other = c.post("/api/admin/catalog/namespaces", json={"catalog_id": scope, "name": "Tier 3"}, headers=admin).json()["id"]
    assert c.put(f"/api/admin/catalog/nodes/{other}/name", json={"name": "Tier 1"}, headers=admin).status_code == 400
    assert c.put(f"/api/admin/catalog/nodes/{other}/name", json={"name": "Tier 4"}, headers=admin).json() == {"ok": True}
    assert c.post("/api/admin/catalog/catalogs", content=b"{}", headers={**admin, "Content-Type": "text/plain"}
                  ).status_code == 415
    assert c.post("/api/admin/catalog/catalogs", content=b'{"name":"' + b"x" * 20000 + b'"}',
                  headers={**admin, "Content-Type": "application/json"}).status_code == 413


# ── C3 R2 slice 3 (Task 2): asset detail, search, node permissions, additive node fields ──

from types import SimpleNamespace  # noqa: E402

from context_compiler import catalog  # noqa: E402
from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import tool_access_api  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import scope, server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.scope import CATALOG, ROUTE_SCOPES  # noqa: E402
from _dash import local_client, make_user  # noqa: E402
from _scratch_pg import scratch_dsn  # noqa: E402

NEW_ROUTES = (("GET", "/api/catalog/assets/{asset_id}"), ("GET", "/api/catalog/search"),
              ("GET", "/api/catalog/nodes/{node_id}/grants"))
MISSING = "asset_0123456789abcdef"


@pytest.fixture
def ex(monkeypatch):
    """Explorer world (shared mode). Catalogs: Finance (Payments, Payroll), Support (Tickets), Legal (Contracts),
    Archive (Old; bound nowhere). ws_a binds Finance read_write and Support read_only; ws_b binds Support and Legal
    read_write. 12 assets (tools and MCP servers among them). alice (operator, member of both): content on Finance,
    content on Support, browse on Legal, read on Archive; bob (operator, member of ws_a): read on Payments; admin (org
    admin, member of neither)."""
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_explorer") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            fin = store.create_catalog(conn, "Finance", "setup")
            sup = store.create_catalog(conn, "Support", "setup")
            leg = store.create_catalog(conn, "Legal", "setup")
            arc = store.create_catalog(conn, "Archive", "setup")
            pay = store.create_namespace(conn, fin, "Payments", "setup")
            prl = store.create_namespace(conn, fin, "Payroll", "setup")
            tic = store.create_namespace(conn, sup, "Tickets", "setup")
            con = store.create_namespace(conn, leg, "Contracts", "setup")
            old = store.create_namespace(conn, arc, "Old", "setup")
            spec = [(pay, "tool", "refund_payment", "pays money back"), (pay, "mcp_server", "github", ""),
                    (pay, "agent", "payments_agent", "refund helper"), (prl, "prompt", "payroll_prompt", ""),
                    (prl, "dataset", "salaries", "100% literal_name"), (tic, "tool", "ticket_lookup", "refund lookup"),
                    (tic, "skill", "triage", ""), (tic, "context_pack", "kb_pack", ""),
                    (con, "policy", "nda_policy", "refund terms"), (con, "a2ui_catalog", "forms", ""),
                    (old, "agent", "refund_bot", ""), (old, "tool", "legacy_refund", "")]
            assets = {name: store.add_asset(conn, ns, kind, name, desc, "setup") for ns, kind, name, desc in spec}
            conn.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        roles = {"alice": Role.OPERATOR, "bob": Role.OPERATOR, "admin": Role.ADMIN}
        users = {n: make_user(app, r) for n, r in roles.items()}
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(users[n].name, r, True) for n, r in roles.items()], complete=False)
            a, b = users["alice"].name, users["bob"].name
            ws_a = wstore.create_workspace(conn, "Team A", "", [{"catalog": fin, "access": "read_write"},
                                                                 {"catalog": sup, "access": "read_only"}],
                                           None, [a, b], [], False, "setup")
            ws_b = wstore.create_workspace(conn, "Team B", "", [{"catalog": sup, "access": "read_write"},
                                                                 {"catalog": leg, "access": "read_write"}],
                                           None, [a], [], False, "setup")
            for scope_id, priv in ((fin, "content"), (sup, "content"), (leg, "browse"), (arc, "read")):
                store.set_grant(conn, a, scope_id, priv, "setup")
            store.set_grant(conn, b, pay, "read", "setup")
            conn.commit()
        yield SimpleNamespace(app=app, dsn=dsn, users=users, roles=roles, ws_a=ws_a, ws_b=ws_b, fin=fin, sup=sup,
                              leg=leg, arc=arc, pay=pay, prl=prl, tic=tic, con=con, old=old, assets=assets,
                              kinds={name: kind for _, kind, name, _ in spec}, c=remote_client(app))


def _ex(x, who, path, ws=None, **params):
    h = auth(x.users[who].token)
    if ws:
        h["X-CC-Workspace"] = ws
    return x.c.get(path, headers=h, params=params or None)


def _rust(x, who):
    """(snapshot, contract 3 snapshot, principal2) as the server builds them, for the test's own Rust answers."""
    import psycopg
    with psycopg.connect(x.dsn) as conn:
        snap = store.SnapshotCache("shared").get(conn)
        tsnap = tool_access_api._ToolSnapshotCache("shared").get(conn)[0]
        who2 = scope.principal_of(conn, {"sub": x.users[who].name, "role": x.roles[who]})[1]
    return snap, tsnap, who2


def test_new_routes_are_in_both_tables():
    for key in NEW_ROUTES:
        assert ROUTE_PERMISSIONS[key] == "read" and ROUTE_SCOPES[key] == CATALOG


def test_asset_access_equals_rust(ex):
    import psycopg
    x, n200, n404, tools = ex, 0, 0, 0
    for who in ("alice", "bob", "admin"):
        snap, tsnap, who2 = _rust(x, who)
        for ws in (x.ws_a, x.ws_b):
            browse = set(catalog.ws_visible(snap, who2, ws, None, "browse")["namespaces"])
            for name, aid in x.assets.items():
                r = _ex(x, who, f"/api/catalog/assets/{aid}", ws)
                ns = r.json()["asset"]["namespace_id"] if r.status_code == 200 else None
                with psycopg.connect(x.dsn) as conn:
                    ns = ns or store.asset_get(conn, aid)["namespace_id"]
                read = catalog.ws_decide(snap, who2, ws, ns, "read")
                assert r.status_code == (200 if ns in browse and read["allowed"] else 404), (who, ws, name)
                if r.status_code == 404:
                    n404 += 1
                    continue
                n200 += 1
                body = r.json()
                assert body["access"] == {"allowed": read["allowed"], "reason": read["reason"]}
                eff = catalog.ws_decide(snap, who2, ws, ns, "browse")["effective"]
                assert body["effective"] == {k: eff[k] for k in ("privilege", "source", "capped")}
                # the route's own question (contract 5): with no asset grant it answers as the schema
                own = catalog.asset_decide(snap, who2, ws, aid, "read")
                assert body["access"] == {"allowed": own["allowed"], "reason": own["reason"]}
                assert body["effective"] == {k: own["effective"][k] for k in ("privilege", "source", "capped")}
                assert body["can_manage"] == catalog.ws_decide(snap, who2, ws, ns, "manage")["allowed"]
                kind = x.kinds[name]
                if kind in ("tool", "mcp_server"):
                    tools += 1
                    fn = catalog.tool_filter if kind == "tool" else catalog.server_filter
                    out = fn(tsnap, who2, ws, [name])
                    want = "allowed" if name in out["allowed"] else next(
                        w["reason"] for w in out["withheld"] if w["key"] == name)
                    assert body["tool_access"]["verdict"] == want
                    assert body["governs"] == (name if kind == "tool" else f"mcp__{name}__*")
                else:
                    assert body["tool_access"] is None and body["governs"] is None
    assert n200 + n404 == 72 and n200 >= 10 and n404 >= 10 and tools >= 3


def test_asset_404_is_identical_for_missing_foreign_unbound_and_browse_only(ex):
    x = ex
    missing = _ex(x, "bob", f"/api/catalog/assets/{MISSING}", x.ws_a)
    foreign = _ex(x, "bob", f"/api/catalog/assets/{x.assets['nda_policy']}", x.ws_a)  # Legal: ws_b only
    unbound = _ex(x, "alice", f"/api/catalog/assets/{x.assets['refund_bot']}", x.ws_a)  # Archive: no binding
    browse_only = _ex(x, "alice", f"/api/catalog/assets/{x.assets['forms']}", x.ws_b)  # Legal: browse grant
    for r in (missing, foreign, unbound, browse_only):
        assert (r.status_code, r.content) == (missing.status_code, missing.content)
    assert missing.status_code == 404 and missing.json() == {"error": "no such asset, or it is not visible to you"}
    assert _ex(x, "bob", "/api/catalog/assets/asset_XYZ", x.ws_a).status_code == 400
    ok = _ex(x, "alice", f"/api/catalog/assets/{x.assets['refund_payment']}", x.ws_a).json()
    assert [p["name"] for p in ok["path"]] == ["Organization", "Finance", "Payments"]
    assert set(ok["asset"]) == {"id", "kind", "name", "description", "namespace_id", "created_at", "created_by"}


def test_asset_where_shows_members_their_own_workspace_and_admins_every_binding(ex):
    x = ex
    sup_asset = x.assets["ticket_lookup"]  # Support: bound to ws_a (read_only) and ws_b (read_write)
    alice_a = _ex(x, "alice", f"/api/catalog/assets/{sup_asset}", x.ws_a).json()["where"]
    assert [(w["workspace_id"], w["name"], w["access"]) for w in alice_a] == [(x.ws_a, "Team A", "read_only")]
    assert set(alice_a[0]) == {"workspace_id", "name", "status", "access", "bound_by", "bound_at"}
    assert alice_a[0]["bound_by"] == "setup" and alice_a[0]["bound_at"]
    # alice is a member of ws_b too, but asked from ws_a: no other workspace leaks into the answer
    assert x.ws_b not in _ex(x, "alice", f"/api/catalog/assets/{sup_asset}", x.ws_a).text
    bob = _ex(x, "bob", f"/api/catalog/assets/{x.assets['refund_payment']}", x.ws_a).json()["where"]
    assert [w["workspace_id"] for w in bob] == [x.ws_a]
    admin = _ex(x, "admin", f"/api/catalog/assets/{sup_asset}", x.ws_a).json()["where"]
    import psycopg
    with psycopg.connect(x.dsn) as conn:  # every binding of Support (the setup's default workspace binds it too)
        rows = conn.execute("SELECT workspace_id, access FROM cc_workspace_bindings WHERE catalog_id = %s",
                            (x.sup,)).fetchall()
    assert sorted((w["workspace_id"], w["access"]) for w in admin) == sorted(rows)
    assert {(x.ws_a, "read_only"), (x.ws_b, "read_write")} <= set(rows)


def test_search_never_returns_an_unreadable_schema(ex):
    x = ex
    for who in ("alice", "bob", "admin"):
        snap, _, who2 = _rust(x, who)
        for ws in (x.ws_a, x.ws_b):
            readable = set(catalog.ws_visible(snap, who2, ws, None, "read")["namespaces"])
            body = _ex(x, who, "/api/catalog/search", ws, q="refund", limit=50).json()
            assert all(a["namespace_id"] in readable for a in body["assets"])
            tree = {n["id"] for n in _ex(x, who, "/api/catalog/tree", ws).json()["nodes"]}
            assert all(n["id"] in tree for n in body["nodes"])
    alice_a = _ex(x, "alice", "/api/catalog/search", x.ws_a, q="refund", limit=50).json()
    assert {a["name"] for a in alice_a["assets"]} == {"refund_payment", "payments_agent", "ticket_lookup"}
    assert next(a for a in alice_a["assets"] if a["name"] == "refund_payment")["path"] == "Finance › Payments"
    assert alice_a["assets"][0]["name"] == "refund_payment" or alice_a["assets"][0]["name"] < "refund_payment"
    exact = _ex(x, "alice", "/api/catalog/search", x.ws_a, q="TRIAGE").json()["assets"]
    assert [a["name"] for a in exact] == ["triage"]
    bob = _ex(x, "bob", "/api/catalog/search", x.ws_a, q="refund", limit=50).json()
    assert {a["name"] for a in bob["assets"]} == {"refund_payment", "payments_agent"}
    assert _ex(x, "alice", "/api/catalog/search", x.ws_b, q="nda").json()["assets"] == []  # browse only
    lit = _ex(x, "alice", "/api/catalog/search", x.ws_a, q="100%").json()["assets"]
    assert [a["name"] for a in lit] == ["salaries"]
    assert _ex(x, "alice", "/api/catalog/search", x.ws_a, q="0%l").json()["assets"] == []  # % is literal
    nodes = _ex(x, "alice", "/api/catalog/search", x.ws_a, q="pay").json()["nodes"]
    assert {n["name"] for n in nodes} == {"Payments", "Payroll"}
    one = _ex(x, "alice", "/api/catalog/search", x.ws_a, q="refund", limit=1).json()
    assert len(one["assets"]) == 1 and one["truncated"] is True
    tools = _ex(x, "alice", "/api/catalog/search", x.ws_a, q="refund", kind="tool").json()
    assert {a["kind"] for a in tools["assets"]} == {"tool"} and tools["nodes"] == []


def test_search_rejects_short_query_and_unknown_kind(ex):
    x = ex
    for params in ({"q": " a "}, {"q": "x" * 65}, {"q": "secretword", "kind": "rocket"},
                   {"q": "secretword", "limit": 0}, {"q": "secretword", "limit": 51},
                   {"q": "secretword", "limit": "secretlimit"}, {"q": "secretword", "limit": "1.5"}):
        r = _ex(x, "alice", "/api/catalog/search", x.ws_a, **params)
        assert r.status_code == 400 and "secretword" not in r.text and "rocket" not in r.text
        assert "secretlimit" not in r.text


def test_node_grants_rows_equal_the_table(ex):
    import psycopg
    x = ex
    body = _ex(x, "admin", f"/api/catalog/nodes/{x.pay}/grants", x.ws_a).json()
    with psycopg.connect(x.dsn) as conn:
        want = {(p, s, v) for p, s, v in conn.execute(
            "SELECT principal, scope_id, privilege FROM cc_catalog_grants WHERE scope_id = ANY(%s)",
            ([x.pay, x.fin, catalog.ORG_DEFAULT],)).fetchall()}
    assert {(g["principal"], g["scope"], g["privilege"]) for g in body["grants"]} == want and want
    for g in body["grants"]:
        assert g["inherited"] == (g["scope"] != x.pay) and g["principal_kind"] == "user"
        assert g["scope_kind"] in ("organization", "catalog", "namespace") and g["scope_name"]
        assert set(g) == {"principal", "principal_kind", "scope", "scope_name", "scope_kind", "privilege",
                          "granted_by", "granted_at", "inherited"}
    alice_fin = _ex(x, "alice", f"/api/catalog/nodes/{x.fin}/grants", x.ws_a)
    assert alice_fin.status_code == 403  # content is not manage


def test_node_grants_403_without_manage_404_when_invisible(ex):
    x = ex
    r = _ex(x, "bob", f"/api/catalog/nodes/{x.pay}/grants", x.ws_a)
    assert r.status_code == 403 and r.json() == {"error": "manage privilege required"}
    node404 = _ex(x, "bob", f"/api/catalog/nodes/{x.con}", x.ws_a)
    r = _ex(x, "bob", f"/api/catalog/nodes/{x.con}/grants", x.ws_a)
    assert (r.status_code, r.content) == (node404.status_code, node404.content) and r.status_code == 404
    assert _ex(x, "admin", f"/api/catalog/nodes/{x.old}/grants", x.ws_a).status_code == 404  # unbound in ws_a
    assert _ex(x, "admin", f"/api/catalog/nodes/{x.con}/grants", x.ws_b).status_code == 200


def test_catalog_node_has_child_summaries_and_can_manage(ex):
    x = ex
    snap, _, who2 = _rust(x, "alice")
    body = _ex(x, "alice", f"/api/catalog/nodes/{x.fin}", x.ws_a).json()
    assert set(body["child_summaries"]) == {x.pay, x.prl}
    assert body["child_summaries"][x.pay] == {"assets": 3, "runs": 0, "month_usd": 0.0}
    assert body["can_manage"] == catalog.ws_decide(snap, who2, x.ws_a, x.fin, "manage")["allowed"]
    browse = catalog.ws_decide(snap, who2, x.ws_a, x.fin, "browse")
    assert body["access"] == {"allowed": browse["allowed"], "reason": browse["reason"]}
    org = _ex(x, "bob", f"/api/catalog/nodes/{catalog.ORG_DEFAULT}", x.ws_a).json()
    assert org["readable"] is False and org["summary"] is None  # the organization is not bound: R1's summary stays off
    assert set(org["child_summaries"]) == {x.pay}  # bob reads Payments only
    org = _ex(x, "admin", f"/api/catalog/nodes/{catalog.ORG_DEFAULT}", x.ws_a).json()
    assert set(org["child_summaries"]) == {x.pay, x.prl, x.tic}  # ws_a's bound schemas
    assert org["access"] == {"allowed": False, "reason": "not_bound"} and org["can_manage"] is False
    ns = _ex(x, "alice", f"/api/catalog/nodes/{x.pay}", x.ws_a).json()
    assert ns["child_summaries"] is None and ns["access"]["allowed"] is True
    admin = _ex(x, "admin", f"/api/catalog/nodes/{x.fin}", x.ws_a).json()
    assert admin["can_manage"] is True and admin["access"]["reason"] == "org_admin"


def test_effective_is_capped_by_a_read_only_binding_in_a_workspace(ex):
    x = ex
    snap, _, who2 = _rust(x, "admin")
    in_a = _ex(x, "admin", f"/api/catalog/nodes/{x.tic}", x.ws_a).json()  # Support: read_only in ws_a
    in_b = _ex(x, "admin", f"/api/catalog/nodes/{x.tic}", x.ws_b).json()  # Support: read_write in ws_b
    want = catalog.ws_decide(snap, who2, x.ws_a, x.tic, "browse")["effective"]
    assert in_a["effective"] == {k: want[k] for k in ("privilege", "source", "capped")}
    assert in_a["effective"]["privilege"] == "content" and in_a["effective"]["capped"] is True  # capped at content
    assert in_b["effective"]["privilege"] == "manage"
    assert in_a["can_manage"] is False and in_b["can_manage"] is True


def test_local_mode_existing_node_fields_unchanged(ex, monkeypatch):
    import psycopg
    x = ex
    monkeypatch.setenv("CC_INSTALL_MODE", "local")
    app = server.create_app(x.dsn)
    assert app.state.install_mode == "local"
    c = local_client(app)
    h = auth(x.users["admin"].token)
    pay = c.get(f"/api/catalog/nodes/{x.pay}", headers=h).json()
    # the answer slice 2's code gave for every existing field (saved fixture; timestamps and ids from the world)
    with psycopg.connect(x.dsn) as conn:
        assets = store.assets_in(conn, x.pay)
    local_eff = {"privilege": "manage", "source": {"kind": "local_mode"}, "capped": False}
    assert {k: pay[k] for k in ("node", "path", "children", "readable", "effective", "summary", "assets")} == {
        "node": {"id": x.pay, "kind": "namespace", "name": "Payments", "parent": x.fin, "privilege": "manage"},
        "path": [{"id": catalog.ORG_DEFAULT, "name": "Organization", "kind": "org"},
                 {"id": x.fin, "name": "Finance", "kind": "catalog"}, {"id": x.pay, "name": "Payments",
                                                                         "kind": "namespace"}],
        "children": [], "readable": True, "effective": local_eff,
        "summary": {"assets": {"agent": 1, "mcp_server": 1, "tool": 1}, "runs": 0, "month_usd": 0.0,
                    "budget_usd": None},
        "assets": assets}
    assert set(pay) == {"node", "path", "children", "readable", "effective", "summary", "assets", "can_manage",
                        "access", "child_summaries", "mirror", "asset_mirrors", "created", "last_change"}
    assert pay["access"] == {"allowed": True, "reason": "local_mode"} and pay["child_summaries"] is None
    fin = c.get(f"/api/catalog/nodes/{x.fin}", headers=h).json()
    assert fin["summary"] == {"namespaces": 2, "runs": 0, "month_usd": 0.0} and fin["effective"] == local_eff
    assert set(fin["child_summaries"]) == {x.pay, x.prl}
    a = c.get(f"/api/catalog/assets/{x.assets['refund_bot']}", headers=h).json()
    assert a["access"]["reason"] == "local_mode" and a["tool_access"] is None
    s = c.get("/api/catalog/search", headers=h, params={"q": "refund", "limit": 50}).json()
    assert {r["name"] for r in s["assets"]} == {"refund_payment", "payments_agent", "ticket_lookup", "nda_policy",
                                                "refund_bot", "legacy_refund"}


def test_browse_only_nodes_show_no_numbers_from_unreadable_schemas(ex):
    x = ex
    leg = _ex(x, "alice", f"/api/catalog/nodes/{x.leg}", x.ws_b).json()  # Legal: browse grant only
    assert leg["readable"] is False and leg["summary"] is None and leg["child_summaries"] == {}
    org = _ex(x, "alice", f"/api/catalog/nodes/{catalog.ORG_DEFAULT}", x.ws_b).json()
    assert set(org["child_summaries"]) == {x.tic}  # Contracts (browse only) is not counted
    old = _ex(x, "alice", "/api/catalog/search", x.ws_a, q="old").json()  # Archive is bound nowhere
    assert old == {"nodes": [], "assets": [], "truncated": False}


# ── C3 R3 asset-scoped grants (contract 5) ──

def _admin_view(x):
    """Everything the org admin's explorer answers in both workspaces (to compare before and after)."""
    out = []
    for ws in (x.ws_a, x.ws_b):
        out.append(_ex(x, "admin", "/api/catalog/tree", ws).json())
        for node in (catalog.ORG_DEFAULT, x.fin, x.pay, x.prl, x.tic, x.con, x.old):
            out.append(_ex(x, "admin", f"/api/catalog/nodes/{node}", ws).json())
        for aid in x.assets.values():
            out.append(_ex(x, "admin", f"/api/catalog/assets/{aid}", ws).json())
        out.append(_ex(x, "admin", "/api/catalog/search", ws, q="refund", limit=50).json())
    return out


def _carol(x):
    """carol: an operator, member of ws_a only, with no grant on any node."""
    import psycopg
    u = x.users["carol"] = make_user(x.app, Role.OPERATOR)
    x.roles["carol"] = Role.OPERATOR
    with psycopg.connect(x.dsn) as conn:
        wstore.mirror_users(conn, [(u.name, Role.OPERATOR, True)], complete=False)
        wstore.set_member(conn, x.ws_a, u.name, "user", "setup")
        conn.commit()
    return u.name


def _grant(x, principal, scope, privilege="read"):
    return x.c.put("/api/admin/catalog/grants", json={"principal": principal, "scope": scope, "privilege": privilege},
                   headers=auth(x.users["admin"].token))


def test_the_grant_routes_take_an_asset_scope(ex):
    import psycopg
    x = ex
    carol = _carol(x)
    pay = x.assets["refund_payment"]
    assert _grant(x, carol, pay).json() == {"ok": True}
    assert _grant(x, carol, MISSING).status_code == 404  # well formed, no such asset: nothing written
    assert _grant(x, carol, "asset_XYZ").status_code == 400
    assert x.c.get("/api/admin/catalog/grants", params={"scope": pay},
                   headers=auth(x.users["admin"].token)).json()["grants"][0]["principal"] == carol
    with psycopg.connect(x.dsn) as conn:
        assert conn.execute("SELECT privilege FROM cc_catalog_grants WHERE principal = %s", (carol,)).fetchall() == \
            [("read",)]
        with pytest.raises(store.CatalogWriteError):
            store.set_grant(conn, carol, MISSING, "read", "t")  # the store refuses it too
    h = auth(x.users["admin"].token)
    assert x.c.delete("/api/admin/catalog/grants", params={"principal": carol, "scope": MISSING},
                      headers=h).status_code == 404
    out = x.c.delete("/api/admin/catalog/grants", params={"principal": carol, "scope": pay}, headers=h).json()
    assert out["ok"] is True and out["revoked"] is True
    assert x.c.put("/api/admin/catalog/grants", json={"principal": carol, "scope": pay, "privilege": "read"},
                   headers=auth(x.users["alice"].token)).status_code == 403  # admin-only, as for a node


def test_an_asset_grant_opens_that_asset_and_its_schema_name_only(ex):
    x = ex
    carol = _carol(x)
    pay, sibling = x.assets["refund_payment"], x.assets["payments_agent"]
    before = [_ex(x, "carol", f"/api/catalog/assets/{pay}", x.ws_a).status_code,
              _ex(x, "carol", "/api/catalog/tree", x.ws_a).json()["nodes"]]
    assert before == [404, [n for n in before[1] if n["kind"] == "org"]]  # nothing but the organization
    assert _grant(x, carol, pay).json() == {"ok": True}

    a = _ex(x, "carol", f"/api/catalog/assets/{pay}", x.ws_a)
    assert a.status_code == 200, a.text
    body = a.json()
    assert [p["name"] for p in body["path"]] == ["Organization", "Finance", "Payments"]
    assert body["access"] == {"allowed": True, "reason": "grant"}
    assert body["effective"] == {"privilege": "read", "source": {"kind": "grant", "on": pay, "granted": "read"},
                                 "capped": False}
    assert body["can_manage"] is False
    # the dashboard's tool verdict is the proxy gate's (contract 5): the asset grant lets carol use this tool
    snap, tsnap, who2 = _rust(x, "carol")
    assert body["tool_access"] == {"verdict": "allowed", "chain_failed": None}
    assert catalog.tool_filter(tsnap, who2, x.ws_a, ["refund_payment"])["allowed"] == ["refund_payment"]
    gate = catalog.tool_gate(tsnap, who2, x.ws_a, "anthropic_messages").filter_request(
        {"tools": [{"name": "refund_payment"}, {"name": "ticket_lookup"}]})
    assert gate["ok"] is True and [w["key"] for w in gate["report"]["withheld"]] == ["ticket_lookup"]
    tools = {t["name"]: t["verdict"] for t in _ex(x, "carol", f"/api/w/{x.ws_a}/tools").json()["tools"]}
    assert tools["refund_payment"] == "allowed" and tools["ticket_lookup"] != "allowed"

    # every sibling stays closed, whether in the same schema or another
    for name, aid in x.assets.items():
        if aid != pay:
            assert _ex(x, "carol", f"/api/catalog/assets/{aid}", x.ws_a).status_code == 404, name
    # the tree: the schema and its catalog by name, nothing else
    tree = _ex(x, "carol", "/api/catalog/tree", x.ws_a).json()["nodes"]
    assert {(n["kind"], n["name"]) for n in tree if n["kind"] != "org"} == {("catalog", "Finance"),
                                                                             ("namespace", "Payments")}
    assert next(n for n in tree if n["id"] == x.pay)["privilege"] == "browse"
    node = _ex(x, "carol", f"/api/catalog/nodes/{x.pay}", x.ws_a).json()
    assert node["readable"] is False and node["summary"] is None
    assert [a["id"] for a in node["assets"]] == [pay]  # assets_visible(read): its own asset only
    assert node["access"]["allowed"] is False  # the schema itself is not opened (A2)
    assert _ex(x, "carol", f"/api/catalog/nodes/{x.prl}", x.ws_a).status_code == 404
    fin = _ex(x, "carol", f"/api/catalog/nodes/{x.fin}", x.ws_a).json()
    assert [c["id"] for c in fin["children"]] == [x.pay] and fin["readable"] is False
    assert fin["child_summaries"] == {}
    # Rust agrees: the namespace decision is unchanged, the asset decision opens one asset
    assert catalog.ws_decide(snap, who2, x.ws_a, x.pay, "read")["allowed"] is False
    assert catalog.asset_decide(snap, who2, x.ws_a, sibling, "read")["allowed"] is False
    # search: that asset only (by name or description), and the two names on its path
    s = _ex(x, "carol", "/api/catalog/search", x.ws_a, q="refund", limit=50).json()
    assert [a["id"] for a in s["assets"]] == [pay] and s["assets"][0]["path"] == "Finance › Payments"
    assert _ex(x, "carol", "/api/catalog/search", x.ws_a, q="pays money").json()["assets"][0]["id"] == pay
    assert _ex(x, "carol", "/api/catalog/search", x.ws_a, q="payments_agent").json()["assets"] == []
    assert {n["name"] for n in _ex(x, "carol", "/api/catalog/search", x.ws_a, q="pay").json()["nodes"]} == \
        {"Payments"}


def test_an_asset_grant_in_a_catalog_not_bound_to_the_workspace_gives_nothing(ex):
    x = ex
    carol = _carol(x)
    old, nda = x.assets["legacy_refund"], x.assets["nda_policy"]  # Archive: bound nowhere; Legal: ws_b only
    for aid in (old, nda):
        assert _grant(x, carol, aid, "content").json() == {"ok": True}
    for aid in (old, nda):
        assert _ex(x, "carol", f"/api/catalog/assets/{aid}", x.ws_a).status_code == 404
    assert all(n["kind"] == "org" for n in _ex(x, "carol", "/api/catalog/tree", x.ws_a).json()["nodes"])
    for node in (x.old, x.con, x.arc, x.leg):
        assert _ex(x, "carol", f"/api/catalog/nodes/{node}", x.ws_a).status_code == 404
    assert _ex(x, "carol", "/api/catalog/search", x.ws_a, q="refund").json() == \
        {"nodes": [], "assets": [], "truncated": False}
    tools = {t["name"]: t["verdict"] for t in _ex(x, "carol", f"/api/w/{x.ws_a}/tools").json()["tools"]}
    assert tools.get("legacy_refund", "not listed") != "allowed"


def test_an_org_admins_view_is_unchanged_by_asset_grants(ex):
    x = ex
    carol = _carol(x)
    before = _admin_view(x)
    for aid in x.assets.values():  # every asset, for the admin itself and for a member
        assert _grant(x, x.users["admin"].name, aid, "manage").json() == {"ok": True}
        assert _grant(x, carol, aid).json() == {"ok": True}
    assert _admin_view(x) == before
    # and a member's grant on an asset in a schema it already reads changes nothing either
    alice = [_ex(x, "alice", f"/api/catalog/assets/{aid}", x.ws_a).json() for aid in x.assets.values()]
    assert _grant(x, x.users["alice"].name, x.assets["salaries"]).json() == {"ok": True}
    assert [_ex(x, "alice", f"/api/catalog/assets/{aid}", x.ws_a).json() for aid in x.assets.values()] == alice


def test_a_schema_only_manager_cannot_bind_a_duplicated_name(world):
    # capgov G2: binding disables same-named registrations in other schemas, so it needs manage on the organization
    w = world
    c = remote_client(w.app)
    admin = auth(w.users["admin"].token)
    cat = c.post("/api/admin/catalog/catalogs", json={"name": "Bindings"}, headers=admin).json()["id"]
    ns = c.post("/api/admin/catalog/namespaces", json={"catalog_id": cat, "name": "Tools"}, headers=admin).json()["id"]
    assert c.put("/api/admin/catalog/grants", json={"principal": w.users["fin"].name, "scope": ns,
                                                     "privilege": "manage"}, headers=admin).json() == {"ok": True}
    r = c.put("/api/admin/catalog/tool-bindings", json={"kind": "tool", "name": "search", "asset_id": "asset_x",
                                                         "reason": "mine"}, headers=auth(w.users["fin"].token))
    assert r.status_code == 403
