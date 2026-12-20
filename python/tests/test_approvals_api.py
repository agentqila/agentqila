"""The approvals routes in the real app (shared mode, the in-memory fake backend): authorisation by the Rust decide
before the backend, audit before change, stale versions, two-key, environments and the honest not-connected state."""
from __future__ import annotations

import pytest

fastapi = pytest.importorskip("fastapi")

from context_compiler import approvals_backend as ab, capabilities, registry_authz as ra  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from _dash import auth, local_client, make_user  # noqa: E402
from test_dashboard_access import FakeDB  # noqa: E402

pytestmark = pytest.mark.skipif(not ra.core_supports_registry(), reason="core without the registry contract")

N = lambda i, p=None: {"id": i, "parent": p, "name": i}  # noqa: E731
NODES = [N("org_default"), N("cat_a", "org_default"), N("ns_a", "cat_a"), N("ns_b", "cat_a"),
         N("org_two"), N("cat_two", "org_two"), N("ns_two", "cat_two")]


class AuditDB(FakeDB):
    def __init__(self):
        self.rows: list = []
        self.fail = False

    @property
    def approval_rows(self):  # the access layer also logs every request: these are the rows the routes wrote
        return [r for r in self.rows if r["action"].startswith("approval_")]

    def log_audit(self, **kw):
        if self.fail:
            raise RuntimeError("down")
        self.rows.append(kw)


@pytest.fixture(autouse=True)
def _reset():
    capabilities.reset()
    yield
    capabilities.reset()


class Env:
    pass


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    db = AuditDB()
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    app = server.create_app("")
    e = Env()
    e.app, e.db, e.c = app, db, local_client(app)
    e.backend = ab.FakeApprovalsBackend()
    app.state.approvals_backend = e.backend
    e.users = {"admin": make_user(app, "admin"), "viewer": make_user(app, "viewer"), "appr": make_user(app, "operator"),
               "appr2": make_user(app, "operator"), "plain": make_user(app, "operator"), "sub": make_user(app, "operator"),
               "bob": make_user(app, "operator"), "stg": make_user(app, "operator")}
    n = {k: u.name for k, u in e.users.items()}
    grants = [{"holder": n["appr"], "action": ra.APPROVE, "scope": "cat_a"},
              {"holder": n["appr2"], "action": ra.APPROVE, "scope": "ns_b"},
              {"holder": n["bob"], "action": ra.APPROVE, "scope": "cat_two"},
              {"holder": n["stg"], "action": ra.APPROVE, "scope": "cat_a", "environments": ["staging"]},
              {"holder": n["sub"], "action": ra.SUBMIT, "scope": "cat_a"},
              {"holder": n["admin"], "action": ra.REVOKE, "scope": "org_default", "effect": "deny"}]
    extras = {n["bob"]: {"org": "org_two"}}
    app.state.registry_facts = ra.StaticFacts(ra.RegistryFacts(nodes=NODES, grants=grants), extras)
    e.n = n
    e.h = lambda who: auth(e.users[who].token)
    e.act = lambda who, rid, action, **body: e.c.post(f"/api/approvals/{rid}/{action}", headers=e.h(who), json=body)
    return e


def seed(e, **kw):
    kw.setdefault("name", "weather-agent")
    kw.setdefault("scope", "ns_a")
    kw.setdefault("submitter", e.n["sub"])
    return e.backend.seed(**kw)


def test_a_viewer_cannot_approve_and_nothing_is_written(env):
    r = seed(env)
    got = env.act("viewer", r["id"], "approve", reason="ok", expected_version=1)
    assert got.status_code == 403  # the role ceiling (`write`) refuses first; the engine would refuse too (below)
    shown = env.c.get(f"/api/approvals/{r['id']}", headers=env.h("viewer")).json()
    assert shown["can"]["approve"]["allowed"] is False and shown["can"]["approve"]["reason"] == "no_grant"
    assert env.backend.get_request(r["id"])["status"] == "pending_review" and env.db.approval_rows == []


def test_an_operator_without_the_grant_is_refused_by_the_engine_not_the_role(env):
    r = seed(env)
    got = env.act("plain", r["id"], "approve", reason="ok", expected_version=1)
    assert (got.status_code, got.json()["reason"]) == (403, "no_grant")


def test_an_approver_at_the_right_scope_can_and_the_audit_row_is_written_first(env):
    r = seed(env)
    got = env.act("appr", r["id"], "approve", reason="looks fine", expected_version=1)
    assert got.status_code == 200, got.text
    assert got.json()["request"]["status"] == "approved" and got.json()["request"]["version"] == 2
    assert [(x["action"], x["resource_id"], x["actor"]) for x in env.db.approval_rows] == [("approval_approve", r["id"], env.n["appr"])]
    assert "looks fine" in env.db.approval_rows[0]["detail"]


def test_a_grant_on_a_sibling_namespace_does_not_reach(env):
    r = seed(env, scope="ns_a")
    got = env.act("appr2", r["id"], "approve", reason="ok", expected_version=1)  # appr2 holds ns_b only
    assert (got.status_code, got.json()["reason"]) == (403, "no_grant")
    assert env.act("appr2", seed(env, scope="ns_b")["id"], "approve", reason="ok", expected_version=1).status_code == 200


def test_the_engines_own_rule_is_still_applied_after_the_decision(env):
    env.users["sub"]  # the submitter holds only the submit grant; make them an approver too
    env.app.state.registry_facts.facts().grants.append({"holder": env.n["sub"], "action": ra.APPROVE, "scope": "cat_a"})
    r = seed(env)
    got = env.act("sub", r["id"], "approve", reason="self", expected_version=1)
    assert (got.status_code, got.json()["error"]) == (409, "separation_of_duties")


def test_a_stale_expected_version_is_409_and_a_missing_reason_is_422(env):
    r = seed(env)
    assert env.act("appr", r["id"], "comment", reason="first", expected_version=1).status_code == 200  # version -> 2
    got = env.act("appr", r["id"], "approve", reason="late", expected_version=1)
    assert (got.status_code, got.json()["error"]) == (409, "stale_request")
    assert env.backend.get_request(r["id"])["status"] == "pending_review"
    assert env.act("appr", r["id"], "approve", reason="  ", expected_version=2).status_code == 422
    assert env.act("appr", r["id"], "approve", reason="ok").status_code == 422
    assert env.act("appr", r["id"], "approve", reason="ok", expected_version="2").status_code == 422
    assert env.act("appr", r["id"], "bogus", reason="ok", expected_version=2).status_code == 404


def test_cross_org_needs_both_keys(env):
    r = seed(env, org="org_default", partner_org="org_two", scope="ns_a", partner_scope="ns_two")
    # an administrator of org A cannot supply org B's key, and neither org's approver can supply both
    first = env.act("appr", r["id"], "approve", reason="org A key", expected_version=1)
    assert first.status_code == 200 and first.json()["request"]["status"] == "pending_review"
    assert first.json()["two_key"]["missing"] == ["org_two"]
    again = env.act("admin", r["id"], "approve", reason="second from the same org", expected_version=2)
    assert again.status_code == 409 and again.json()["error"] == "already_acted"
    got = env.c.get(f"/api/approvals/{r['id']}", headers=env.h("bob")).json()
    assert got["can"]["approve"]["allowed"] is True and got["two_key"]["missing"] == ["org_two"]
    second = env.act("bob", r["id"], "approve", reason="org B key", expected_version=2)
    assert second.status_code == 200 and second.json()["request"]["status"] == "approved"
    assert second.json()["two_key"]["missing"] == []


def test_an_actor_of_a_third_organization_or_a_single_org_asset_is_refused(env):
    single = seed(env, scope="ns_a")
    # bob is org_two's approver: a request of org_default is not visible to him at all
    assert env.act("bob", single["id"], "approve", reason="x", expected_version=1).status_code == 404
    two = seed(env, org="org_two", scope="ns_two", submitter="someone")
    # org_default's administrator acting for org_two's asset: not visible either
    assert env.act("admin", two["id"], "approve", reason="x", expected_version=1).status_code == 404
    both = seed(env, org="org_default", partner_org="org_two", scope="ns_a", partner_scope="ns_two")
    got = env.c.get(f"/api/approvals/{both['id']}", headers=env.h("plain")).json()
    assert got["can"]["approve"]["allowed"] is False and got["can"]["approve"]["reason"] == "no_grant"


def test_a_staging_approver_cannot_approve_a_prod_asset(env):
    prod, stg = seed(env, environment="prod"), seed(env, environment="staging")
    got = env.act("stg", prod["id"], "approve", reason="x", expected_version=1)
    assert (got.status_code, got.json()["reason"]) == (403, "environment_not_granted")
    assert env.act("stg", stg["id"], "approve", reason="x", expected_version=1).status_code == 200
    assert env.act("admin", prod["id"], "approve", reason="admin may", expected_version=1).status_code == 200


def test_deny_beats_the_admin_role(env):
    r = seed(env)
    assert env.act("admin", r["id"], "approve", reason="ok", expected_version=1).status_code == 200
    got = env.act("admin", r["id"], "revoke", reason="oops", expected_version=2)
    assert (got.status_code, got.json()["reason"]) == (403, "deny_grant")


def test_withdraw_is_the_submitters_and_comment_is_for_submitter_and_reviewers(env):
    r = seed(env)
    assert env.act("appr", r["id"], "withdraw", reason="x", expected_version=1).json()["reason"] == "not_submitter"
    assert env.act("plain", r["id"], "comment", reason="x", expected_version=1).status_code == 403
    assert env.act("sub", r["id"], "comment", reason="more detail", expected_version=1).status_code == 200
    assert env.act("sub", r["id"], "withdraw", reason="mistake", expected_version=2).status_code == 200
    assert env.act("appr", r["id"], "approve", reason="x", expected_version=3).json()["reason"] == "not_open"


def test_reject_request_changes_delegate_revoke(env):
    a, b, c = seed(env), seed(env), seed(env)
    assert env.act("appr", a["id"], "reject", reason="no", expected_version=1).json()["request"]["status"] == "rejected"
    assert env.act("appr", b["id"], "request-changes", reason="add owner", expected_version=1).json()["request"]["status"] == "changes_requested"
    d = env.act("appr", c["id"], "delegate", reason="on leave", expected_version=1, to="someone")
    assert d.status_code == 200 and d.json()["request"]["delegates"][0]["to"] == "someone"
    assert env.act("appr", c["id"], "delegate", reason="x", expected_version=2).status_code == 422
    assert env.act("appr", c["id"], "revoke", reason="x", expected_version=2).json()["reason"] == "not_open"
    assert [r["action"] for r in env.db.approval_rows][:2] == ["approval_reject", "approval_request_changes"]


def test_when_the_audit_cannot_be_written_nothing_changes(env):
    r = seed(env)
    env.db.fail = True
    got = env.act("appr", r["id"], "approve", reason="ok", expected_version=1)
    assert (got.status_code, got.json()["error"]) == (503, "audit_unavailable")
    assert env.backend.get_request(r["id"])["status"] == "pending_review"


def test_views_mine_pending_all_and_other_orgs_are_invisible(env):
    mine = seed(env, name="mine-agent")
    other = seed(env, name="b-agent", scope="ns_b", submitter="zed")
    seed(env, name="theirs", org="org_two", scope="ns_two", submitter="zed")
    done = seed(env, name="done", status="approved", submitter="zed")
    names = lambda who, **q: sorted(r["name"] for r in env.c.get("/api/approvals", headers=env.h(who), params=q).json()["requests"])  # noqa: E731
    assert names("sub", view="mine") == ["mine-agent"]
    assert names("appr", view="pending") == ["b-agent", "mine-agent"]  # waiting for me: open and approvable
    assert names("appr2", view="pending") == ["b-agent"]  # only ns_b
    assert names("plain", view="pending") == []
    assert names("appr", view="all") == ["b-agent", "done", "mine-agent"]  # never org_two's
    assert names("appr", view="all", status="approved") == ["done"]
    assert names("appr", view="all", q="mine") == ["mine-agent"]
    assert env.c.get("/api/approvals?view=zzz", headers=env.h("appr")).status_code == 422
    body = env.c.get("/api/approvals", headers=env.h("appr")).json()
    assert body["backend"]["connected"] is True and body["counts"]["pending_review"] == 2
    assert mine and other and done


def test_detail_carries_the_trail_the_explanation_and_why_each_button_is_off(env):
    r = seed(env)
    got = env.c.get(f"/api/approvals/{r['id']}", headers=env.h("plain")).json()
    assert got["request"]["explain"] and got["request"]["events"][0]["action"] == "submitted"
    assert got["can"]["approve"] == {"allowed": False, "reason": "no_grant", "text": got["can"]["approve"]["text"]}
    assert "permission" in got["can"]["approve"]["text"]
    assert env.c.get("/api/approvals/apr_nope", headers=env.h("plain")).status_code == 404


def test_without_a_backend_the_page_says_so_and_actions_are_503(env):
    env.app.state.approvals_backend = ab.RemoteCapMeshBackend()
    body = env.c.get("/api/approvals", headers=env.h("appr")).json()
    assert body["requests"] == [] and body["backend"] == {"connected": False, "name": "capmesh (not wired)",
                                                          "message": "No approvals backend connected"}
    got = env.act("appr", "apr_1", "approve", reason="x", expected_version=1)
    assert (got.status_code, got.json()["error"]) == (503, "approvals_unavailable")


def test_the_capability_switch_refuses_the_routes(env):
    capabilities.load('{"exclude": ["ui:approvals"]}', "org")
    assert env.c.get("/api/approvals", headers=env.h("appr")).status_code == 400


def test_the_body_cannot_claim_an_organization_or_groups(env):
    r = seed(env, org="org_two", scope="ns_two", submitter="zed")
    got = env.act("appr", r["id"], "approve", reason="x", expected_version=1, org="org_two", groups=["grp_x"], actor={"org": "org_two"})
    assert got.status_code == 404  # the actor is the session's: org_default sees no org_two request
