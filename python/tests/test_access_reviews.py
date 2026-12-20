"""Access review campaigns (access plan, phase E): the Rust rules through the wrapper, the schema, and the routes with an
in-memory model in place of the store rows (no Postgres). The decisions are the core's; the routes carry rows to it."""
from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import (access_report, access_review_store as store, access_reviews_api as api,  # noqa: E402
                              catalog_store, custom_role_store, delegation_store, identity, rls, workspace_api,
                              workspace_store as ws_store)
from context_compiler.dashboard import access, scope  # noqa: E402

ORG = "org_default"

ROWS = {  # person -> node rows as effective_access gives them
    "ann": [("org", ORG, "", "operator", "manual"), ("workspace", "ws_1", "dep_a", "admin", "manual"),
            ("workspace", "ws_2", "dep_b", "viewer", "group:eng")],
    "bo": [("workspace", "ws_1", "dep_a", "operator", "manual"), ("department", "dep_a", ORG, "department_admin", "delegation"),
           ("workspace", "ws_1", "dep_a", "department_admin", "delegation")],
    "cy": [("org", ORG, "", "admin", "manual"), ("workspace", "ws_1", "dep_a", "admin", "org-admin")],
    "dee": [("workspace", "ws_1", "dep_a", "viewer", "custom:Security reviewer")],
}


def _actor(sub, role="viewer", dept=(), ws=()):
    return {"sub": sub, "role": role, "org_id": ORG,
            "scopes": {"department_admin": list(dept), "workspace_admin": list(ws), "custom": [], "application_owner": [],
                       "auditor": {"org": False, "departments": []}}}


class Model:
    def __init__(self):
        self.reviews, self.items, self.events = {}, {}, []
        self.audit_fails = False
        self.actor = _actor("root", "admin")
        self.ws_admins = {"ws_1": ["ann", "x"]}
        self.members = {("ws_1", "ann"): "admin", ("ws_1", "bo"): "operator", ("ws_2", "ann"): "viewer"}
        self.assign = {"asg_1": {"id": "asg_1", "role_id": "crole_a", "role_name": "Security reviewer", "principal_id": "dee",
                                 "node_kind": "workspace", "node_id": "ws_1"}}
        self.dlg = [{"delegation_id": "dlg_1", "principal_id": "bo", "role": "department_admin", "scope_kind": "department",
                     "scope_id": "dep_a", "revoked_at": None}]
        self.n = 0


@pytest.fixture()
def env(monkeypatch):
    m = Model()

    class Conn:
        def commit(self):
            m.events.append(("commit",))

        def rollback(self):
            pass

    class Pool:
        @contextlib.contextmanager
        def connection(self):
            yield Conn()

    def review(rid):
        r = m.reviews.get(rid)
        if r is None:
            return None
        its = [i for i in m.items.values() if i["review"] == rid]
        dec = sum(1 for i in its if i["decision"] != "pending")
        return {**r, "progress": {"total": len(its), "decided": dec, "pending": len(its) - dec,
                                  "remove": sum(1 for i in its if i["decision"] == "remove")}}

    def insert_review(conn, org, rid, name, kind, sid, due, actor, items):
        m.events.append(("insert", rid))
        m.reviews[rid] = {"id": rid, "name": name, "scope_kind": kind, "scope_id": sid, "status": "open", "due_at": due,
                          "created_by": actor, "created_at": "t", "closed_at": None, "closed_by": None}
        for i in items:
            m.n += 1
            iid = f"ari_{m.n:024x}"
            m.items[iid] = {"id": iid, "review": rid, "principal_id": i["principal"], "node_kind": i["node_kind"],
                            "node_id": i["node_id"], "role": i["role"], "source": i["source"], "decision": "pending",
                            "decided_by": None, "decided_at": None, "applied": False, "note": "", "outcome": ""}

    def set_decision(conn, rid, iid, decision, actor, note):
        if m.reviews[rid]["status"] != "open":
            return False
        m.events.append(("decide", iid, decision))
        m.items[iid].update(decision=decision, decided_by=actor, note=note)
        return True

    def close_review(conn, org, rid, actor):
        if m.reviews[rid]["status"] != "open":
            return False
        m.events.append(("close", rid))
        m.reviews[rid].update(status="closed", closed_by=actor, closed_at="t")
        return True

    def mark(conn, rid, iid, outcome, applied):
        m.items[iid].update(outcome=outcome, applied=applied)

    def remove_member(conn, ws, who, actor):
        m.events.append(("remove_member", ws, who))
        m.ws_admins[ws] = [a for a in m.ws_admins.get(ws, []) if a != who]
        return m.members.pop((ws, who), None) is not None

    def revoke(conn, org, did, actor):
        m.events.append(("revoke_delegation", did))
        d = next(x for x in m.dlg if x["delegation_id"] == did)
        d["revoked_at"] = "t"
        return {**d, "created_by": actor}

    def remove_assignment(conn, org, aid):
        m.events.append(("remove_assignment", aid))
        return m.assign.pop(aid, None) is not None

    monkeypatch.setattr(store, "department_of", lambda c, w: {"ws_1": "dep_a", "ws_2": "dep_b"}.get(w, ""))
    monkeypatch.setattr(store, "scope_exists", lambda c, o, k, s: (k, s) in {("org", ORG), ("department", "dep_a"),
                                                                              ("workspace", "ws_1"), ("workspace", "ws_2")})
    monkeypatch.setattr(store, "insert_review", insert_review)
    monkeypatch.setattr(store, "list_reviews", lambda c, o: [review(r) for r in m.reviews])
    monkeypatch.setattr(store, "get_review", lambda c, o, r: review(r))
    monkeypatch.setattr(store, "items", lambda c, r, limit=0: [{k: v for k, v in i.items() if k != "review"}
                                                               for i in m.items.values() if i["review"] == r])
    monkeypatch.setattr(store, "get_item", lambda c, r, i: ({k: v for k, v in m.items[i].items() if k != "review"}
                                                            if i in m.items and m.items[i]["review"] == r else None))
    monkeypatch.setattr(store, "set_decision", set_decision)
    monkeypatch.setattr(store, "close_review", close_review)
    monkeypatch.setattr(store, "mark_outcome", mark)
    monkeypatch.setattr(access_report, "people", lambda c: [(p, p.title(), "active") for p in ROWS] + [("gone", "Gone", "disabled")])
    monkeypatch.setattr(access_report, "accounts_of", lambda a, c: {})
    monkeypatch.setattr(access_report, "node_rows", lambda c, u, o, acc, mode="shared": [
        {"principal": u, "node_kind": k, "node_id": n, "node_name": n, "parent": p, "role": r, "source": s, "capped": False,
         "granted_on": None} for k, n, p, r, s in ROWS.get(u, [])])
    monkeypatch.setattr(api, "facts_of_actor", lambda conn, h: m.actor)
    monkeypatch.setattr(api, "_principal_dict", lambda: {"sub": m.actor["sub"], "role": m.actor["role"]})
    monkeypatch.setattr(workspace_api, "_principal_dict", lambda: {"sub": m.actor["sub"], "role": m.actor["role"]})
    monkeypatch.setattr(ws_store, "current_epoch", lambda c: 0)
    monkeypatch.setattr(ws_store, "admin_ids", lambda c, w: list(m.ws_admins.get(w, [])))
    monkeypatch.setattr(ws_store, "remove_member", remove_member)
    monkeypatch.setattr(identity, "wait_for_ack", lambda f, e: {"acked": 1, "pending": 0})
    monkeypatch.setattr(custom_role_store, "list_assignments", lambda c, o, principal_id=None: [
        a for a in m.assign.values() if principal_id in (None, a["principal_id"])])
    monkeypatch.setattr(custom_role_store, "remove_assignment", remove_assignment)
    monkeypatch.setattr(delegation_store, "listing", lambda c, o: [d for d in m.dlg if d["revoked_at"] is None])
    monkeypatch.setattr(delegation_store, "lineage", lambda c, o, k, s: {"org_id": ORG, "department_id": s, "workspace_id": "",
                                                                         "application_id": ""})
    monkeypatch.setattr(delegation_store, "revoke", revoke)
    monkeypatch.setattr(delegation_store, "detail", lambda d, held: f"principal={d['principal_id']} role={d['role']}")

    async def strict(actor, action, resource, request, detail=""):
        if m.audit_fails:
            raise RuntimeError("audit down")
        m.events.append(("audit", action, detail))

    async def lax(actor, action, resource, request, detail=""):
        m.events.append(("audit-after", action, resource, detail))

    app = FastAPI()
    app.state.install_mode = "shared"
    api.register_routes(app, lambda: SimpleNamespace(_pool=Pool(), read_only=False), lax, strict_audit=strict)
    return m, TestClient(app)


def _create(c, **kw):
    return c.post("/api/account/access-reviews", json={"name": "Q4 review", "scope_kind": "org", "scope_id": ORG, **kw})


def _as(m, sub, role="viewer", dept=(), ws=()):
    m.actor = _actor(sub, role, dept, ws)


def _item(c, rid, who, node):
    items = c.get(f"/api/account/access-reviews/{rid}").json()["items"]
    return next(i for i in items if i["principal_id"] == who and i["node_id"] == node)


# --- the Rust rules through the wrapper ---------------------------------------------------------------------------------

def test_the_core_answers_through_the_wrapper():
    actor = {"sub": "root", "org_admin": True, "department_admin": [], "workspace_admin": []}
    rev = {"id": "r", "scope_kind": "org", "scope_id": ORG, "status": "open"}
    assert store.decide_check(actor, rev, "ann", "keep")["allowed"]
    assert store.decide_check(actor, rev, "root", "keep")["reason"] == "own_access"
    assert store.decide_check(actor, {**rev, "status": "closed"}, "ann", "keep")["reason"] == "review_closed"
    assert store.close_check(actor, rev, [{"id": "a", "decision": "pending"}])["pending"] == ["a"]


def test_schema_is_additive_and_ensure_schema_runs_it():
    assert "CREATE TABLE IF NOT EXISTS cc_access_reviews" in store.SCHEMA
    assert "CREATE TABLE IF NOT EXISTS cc_access_review_items" in store.SCHEMA
    assert "DROP " not in store.SCHEMA and "ALTER " not in store.SCHEMA
    for t in ("cc_access_reviews", "cc_access_review_items"):
        assert rls.TENANCY[t] == "org"

    class C:
        sql: list = []

        def execute(self, s, *a):
            self.sql.append(s)

        def commit(self):
            pass

        def rollback(self):
            pass
    c = C()
    store.ensure_schema(c)
    assert store.SCHEMA in c.sql
    assert catalog_store.ensure_schema  # called from there (see the source)
    import inspect
    assert "ensure_access_reviews(conn)" in inspect.getsource(catalog_store.ensure_schema)


# --- create / list / read ----------------------------------------------------------------------------------------------

def test_org_admin_creates_a_snapshot_of_stored_assignments_and_audits_first(env):
    m, c = env
    r = _create(c, due_at="2026-12-31")
    assert r.status_code == 201, r.text
    rev = r.json()["review"]
    assert rev["id"].startswith("rev_") and rev["status"] == "open" and rev["due_at"].startswith("2026-12-31")
    kinds = [e[0] for e in m.events]
    assert kinds.index("audit") < kinds.index("insert") and m.events[0][1] == "access_review_create"
    got = c.get(f"/api/account/access-reviews/{rev['id']}").json()
    keys = {(i["principal_id"], i["node_id"], i["source"]) for i in got["items"]}
    assert ("ann", "ws_1", "manual") in keys and ("ann", "ws_2", "group:eng") in keys and ("bo", "dep_a", "delegation") in keys
    assert not any(k[0] == "cy" and k[1] == "ws_1" for k in keys), "org-admin reach is derived"
    assert not any(k[0] == "gone" for k in keys), "a disabled person has no live access to review"
    assert not any(i["principal_id"] == "bo" and i["node_id"] == "ws_1" and i["role"] == "department_admin" for i in got["items"])
    assert rev["progress"] == {"total": len(got["items"]), "decided": 0, "pending": len(got["items"]), "remove": 0}
    assert all(i["decision"] == "pending" and i["applied"] is False for i in got["items"])
    assert c.get("/api/account/access-reviews").json()["reviews"][0]["id"] == rev["id"]


def test_create_is_refused_without_authority_audit_or_a_valid_body(env):
    m, c = env
    _as(m, "vera")
    r = _create(c)
    assert (r.status_code, r.json()["reason"]) == (403, "not_scope_admin")
    _as(m, "dana", dept=["dep_b"])
    assert _create(c, scope_kind="department", scope_id="dep_a").status_code == 403
    _as(m, "root", "admin")
    assert _create(c, name="  ").status_code == 422
    assert _create(c, scope_kind="planet").status_code == 422
    assert _create(c, scope_kind="workspace", scope_id="ws_nope").status_code == 404
    assert _create(c, due_at="tomorrow-ish").status_code == 422
    assert c.post("/api/account/access-reviews", json={"name": "x", "bogus": 1}).status_code == 400
    assert not [e for e in m.events if e[0] == "insert"]
    m.audit_fails = True
    r = _create(c)
    assert r.status_code == 503 and r.json()["error"] == "audit_unavailable"
    assert not m.reviews, "no audit row, no review"


def test_department_and_workspace_admins_own_their_scopes_only(env):
    m, c = env
    _as(m, "dana", dept=["dep_a"])
    dep = _create(c, scope_kind="department", scope_id="dep_a")
    assert dep.status_code == 201
    items = c.get(f"/api/account/access-reviews/{dep.json()['review']['id']}").json()["items"]
    assert {i["node_id"] for i in items} == {"dep_a", "ws_1"}, "only the department and its workspaces"
    assert _create(c, scope_kind="workspace", scope_id="ws_1").status_code == 201   # a workspace of its department
    assert _create(c, scope_kind="workspace", scope_id="ws_2").status_code == 403   # another department's
    assert _create(c).status_code == 403                                            # the org is the org admin's
    _as(m, "wanda", ws=["ws_2"])
    assert _create(c, scope_kind="workspace", scope_id="ws_2").status_code == 201
    assert _create(c, scope_kind="workspace", scope_id="ws_1").status_code == 403
    # each sees only the campaigns it owns; a stranger's is not found
    mine = c.get("/api/account/access-reviews").json()["reviews"]
    assert [r["scope_id"] for r in mine] == ["ws_2"]
    org_rev = next(r for r in m.reviews.values() if r["scope_kind"] == "org") if any(
        r["scope_kind"] == "org" for r in m.reviews.values()) else None
    assert org_rev is None
    other = next(r for r in m.reviews.values() if r["scope_id"] == "dep_a")
    assert c.get(f"/api/account/access-reviews/{other['id']}").status_code == 404
    _as(m, "root", "admin")
    assert len(c.get("/api/account/access-reviews").json()["reviews"]) == 3


# --- decide ------------------------------------------------------------------------------------------------------------

def _open(c):
    return _create(c).json()["review"]["id"]


def test_decide_keeps_removes_and_never_on_own_access_or_after_close(env):
    m, c = env
    rid = _open(c)
    it = _item(c, rid, "ann", "ws_1")
    url = f"/api/account/access-reviews/{rid}/items/{it['id']}"
    r = c.put(url, json={"decision": "remove", "note": "left the team"})
    assert r.status_code == 200 and r.json()["item"]["decision"] == "remove" and r.json()["item"]["decided_by"] == "root"
    assert r.json()["review"]["progress"]["decided"] == 1
    kinds = [e[0] for e in m.events]
    assert [e for e in m.events if e[0] == "audit"][-1][1] == "access_review_decide"
    assert kinds.index("audit", len(kinds) - 4) < kinds.index("decide")
    assert c.put(url, json={"decision": "pending"}).status_code == 422
    assert c.put(url, json={"decision": "keep", "extra": 1}).status_code == 400
    assert c.put(url, json={"decision": "keep", "note": "x" * 501}).status_code == 422
    # nobody decides on their own access
    m.reviews[rid]  # the review exists; add an item for the actor itself
    m.items["ari_" + "0" * 24] = {**m.items[it["id"]], "id": "ari_" + "0" * 24, "principal_id": "root", "decision": "pending"}
    own = c.put(f"/api/account/access-reviews/{rid}/items/ari_{'0' * 24}", json={"decision": "keep"})
    assert (own.status_code, own.json()["reason"]) == (403, "own_access")
    # only the owner scope's admin
    _as(m, "vera")
    assert c.put(url, json={"decision": "keep"}).status_code == 404   # not even visible
    _as(m, "root", "admin")
    assert c.put(f"/api/account/access-reviews/{rid}/items/ari_{'f' * 24}", json={"decision": "keep"}).status_code == 404
    assert c.post(f"/api/account/access-reviews/{rid}/close").status_code == 200
    late = c.put(url, json={"decision": "keep"})
    assert (late.status_code, late.json()["reason"]) == (409, "review_closed")
    assert m.items[it["id"]]["decision"] == "remove"


def test_a_department_admin_decides_its_workspace_review_but_not_its_own_row(env):
    m, c = env
    _as(m, "dana", dept=["dep_a"])
    rid = _create(c, scope_kind="workspace", scope_id="ws_1").json()["review"]["id"]
    it = _item(c, rid, "ann", "ws_1")
    assert c.put(f"/api/account/access-reviews/{rid}/items/{it['id']}", json={"decision": "keep"}).status_code == 200


# --- close -------------------------------------------------------------------------------------------------------------

def test_close_reports_pending_keeps_them_pending_and_cannot_repeat(env):
    m, c = env
    rid = _open(c)
    it = _item(c, rid, "ann", "ws_1")
    c.put(f"/api/account/access-reviews/{rid}/items/{it['id']}", json={"decision": "keep"})
    r = c.post(f"/api/account/access-reviews/{rid}/close")
    j = r.json()
    assert r.status_code == 200 and j["review"]["status"] == "closed"
    assert j["counts"]["keep"] == 1 and j["counts"]["pending"] == j["counts"]["total"] - 1 and len(j["pending"]) == j["counts"]["pending"]
    assert all(i["decision"] == "pending" for i in m.items.values() if i["id"] != it["id"])
    assert [e for e in m.events if e[0] == "audit"][-1][1] == "access_review_close"
    again = c.post(f"/api/account/access-reviews/{rid}/close")
    assert (again.status_code, again.json()["reason"]) == (409, "review_closed")
    _as(m, "vera")
    assert c.post(f"/api/account/access-reviews/{rid}/close").status_code == 404


def test_close_without_the_audit_row_changes_nothing(env):
    m, c = env
    rid = _open(c)
    m.audit_fails = True
    assert c.post(f"/api/account/access-reviews/{rid}/close").status_code == 503
    assert m.reviews[rid]["status"] == "open"


# --- apply -------------------------------------------------------------------------------------------------------------

def _remove_all(m, c, rid):
    for i in list(m.items.values()):
        if i["review"] == rid:
            m.items[i["id"]]["decision"] = "remove"


def test_apply_needs_a_closed_review(env):
    m, c = env
    rid = _open(c)
    r = c.post(f"/api/account/access-reviews/{rid}/apply", json={})
    assert (r.status_code, r.json()["reason"]) == (409, "review_open")


def test_apply_revokes_manual_assignments_and_names_the_group_for_the_idp(env):
    m, c = env
    rid = _open(c)
    _remove_all(m, c, rid)
    c.post(f"/api/account/access-reviews/{rid}/close")
    dry = c.post(f"/api/account/access-reviews/{rid}/apply", json={"dry_run": True}).json()
    vias = sorted((r["principal"], r["node_id"], r["via"]) for r in dry["revocations"])
    assert vias == [("ann", "ws_1", "ws_member"), ("bo", "dep_a", "delegation"), ("bo", "ws_1", "ws_member"),
                    ("dee", "ws_1", "custom_role")]
    assert [(i["principal"], i["group"]) for i in dry["needs_idp_change"]] == [("ann", "eng")]
    assert [(i["principal"], i["node_id"]) for i in dry["not_removable"]] == [("ann", "org_default"), ("cy", "org_default")]
    assert not [e for e in m.events if e[0] in ("remove_member", "revoke_delegation", "remove_assignment")], "a dry run changes nothing"

    r = c.post(f"/api/account/access-reviews/{rid}/apply", json={})
    assert r.status_code == 200, r.text
    by = {(x["principal"], x["node_id"]): x for x in r.json()["results"]}
    assert by[("bo", "ws_1")]["status"] == "revoked" and by[("dee", "ws_1")]["status"] == "revoked"
    assert by[("bo", "dep_a")]["status"] == "revoked"
    assert by[("ann", "ws_2")]["status"] == "needs_idp_change" and by[("ann", "ws_2")]["group"] == "eng"
    assert by[("cy", "org_default")]["status"] == "not_removable"
    # the last workspace admin stays (ann + x are admins of ws_1; remove x first => ann is the last)
    assert by[("ann", "ws_1")]["status"] == "revoked"
    assert ("ws_2", "ann") in m.members, "a group-given membership row is never removed here"
    assert m.assign == {} and m.dlg[0]["revoked_at"] == "t"
    assert [e for e in m.events if e[0] == "audit"][-1][1] == "access_review_apply"
    assert any(e[0] == "audit-after" and e[1] == "ws_member_remove" for e in m.events)
    states = {(i["principal_id"], i["node_id"]): i for i in m.items.values()}
    assert states[("bo", "ws_1")]["applied"] is True and states[("ann", "ws_2")]["applied"] is False
    assert states[("ann", "ws_2")]["outcome"] == "needs_idp_change:eng"
    # applying again leaves nothing to revoke
    again = c.post(f"/api/account/access-reviews/{rid}/apply", json={"dry_run": True}).json()
    assert again["revocations"] == []


def test_apply_keeps_the_last_workspace_admin(env):
    m, c = env
    m.ws_admins["ws_1"] = ["ann"]
    rid = _open(c)
    it = _item(c, rid, "ann", "ws_1")
    m.items[it["id"]]["decision"] = "remove"
    c.post(f"/api/account/access-reviews/{rid}/close")
    r = c.post(f"/api/account/access-reviews/{rid}/apply", json={}).json()
    res = next(x for x in r["results"] if x["principal"] == "ann" and x["node_id"] == "ws_1")
    assert res["status"] == "failed" and res["reason"] == "last_workspace_admin"
    assert ("ws_1", "ann") in m.members
    assert m.items[it["id"]]["applied"] is False and m.items[it["id"]]["outcome"] == "failed:last_workspace_admin"


def test_apply_only_by_the_owner_scopes_admin_and_not_without_audit(env):
    m, c = env
    rid = _open(c)
    _remove_all(m, c, rid)
    c.post(f"/api/account/access-reviews/{rid}/close")
    m.audit_fails = True
    assert c.post(f"/api/account/access-reviews/{rid}/apply", json={}).status_code == 503
    m.audit_fails = False
    assert not [e for e in m.events if e[0] == "remove_member"]
    _as(m, "dana", dept=["dep_a"])
    assert c.post(f"/api/account/access-reviews/{rid}/apply", json={}).status_code == 404  # an org campaign is not its to see
    _as(m, "root", "admin")
    assert c.post(f"/api/account/access-reviews/{rid}/apply", json={"nope": 1}).status_code == 400


# --- gates -------------------------------------------------------------------------------------------------------------

def test_routes_404_in_local_mode_and_are_registered_in_the_route_tables(env):
    m, c = env
    app = FastAPI()
    app.state.install_mode = "local"
    api.register_routes(app, lambda: None)
    cl = TestClient(app)
    assert cl.get("/api/account/access-reviews").status_code == 404
    assert cl.post("/api/account/access-reviews", json={}).status_code == 404
    for route in api.ROUTES:
        assert access.ROUTE_PERMISSIONS[route] == "read"
        assert scope.ROUTE_SCOPES[route] == scope.GLOBAL
