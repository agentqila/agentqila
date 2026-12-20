"""The workspace's Responses API policy on a scratch Postgres, shared mode (C3 R4 Task 8, RA12 / RA15).

- The store: strict validation, an audited write (switch values only), a snapshot bump (the `runtime` kind and the auth
  epoch), both-allow = nothing stored.
- The routes: `GET/PUT /api/w/{workspace}/responses-policy`: members read, workspace admins write (anyone else 403/404).
- The proxy reads the policy from its snapshot (`ResponsesPolicyCache`, the `runtime` kind).
- Embedded reads it from the bundle (an old bundle without the field means both allow) and a change reaches the next
  bundle; the runtime then refuses what the proxy refuses."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from _scratch_pg import requires_postgres

pytestmark = requires_postgres
pytest.importorskip("fastapi")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from context_compiler import scale  # noqa: E402
from context_compiler import workspace_store as ws  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.scope import ROUTE_SCOPES, WS_MANAGE, WS_MEMBER  # noqa: E402
from _dash import auth  # noqa: E402
import _embedded_pg as epg  # noqa: E402
from test_context_budgets_pg import b, _conn  # noqa: E402,F401  (the fixture and its helper)

REFUSE = {"server_history": "refuse", "store": "no_store"}
ALLOW = {"server_history": "allow", "store": "allow"}
PATH = "/api/w/{ws}/responses-policy"


def _put(b, who, body):
    return b.c.put(PATH.format(ws=b.ws), json=body, headers=auth(b.users[who].token))


def _get(b, who):
    return b.c.get(PATH.format(ws=b.ws), headers=auth(b.users[who].token))


def _set(b, policy):
    with _conn(b) as c:
        ws.put_responses_policy(c, b.ws, policy, "setup")
        c.commit()


# ---- the store ------------------------------------------------------------------------------------------------

def test_validation_is_strict():
    assert ws.validate_responses_policy({}) == ALLOW
    assert ws.validate_responses_policy({"store": "no_store"}) == {"server_history": "allow", "store": "no_store"}
    assert ws.validate_responses_policy(REFUSE) == REFUSE
    for bad in (None, [], "refuse", {"server_history": "deny"}, {"store": True}, {"store": "never"},
                {"server_history": None}, {"background": "allow"}, {"server_history": ["refuse"]}):
        with pytest.raises(ws.WorkspaceWriteError):
            ws.validate_responses_policy(bad)


def test_a_write_is_audited_and_bumps_the_snapshots(b):
    with _conn(b) as c:
        assert ws.get_responses_policy(c, b.ws) == {"policy": ALLOW, "updated_at": None, "updated_by": None}
        versions = scale.read_versions(c).get("runtime")
        epoch = ws.current_epoch(c)
        assert ws.put_responses_policy(c, b.ws, REFUSE, "alice") is True
        c.commit()
        got = ws.get_responses_policy(c, b.ws)
        assert got["policy"] == REFUSE and got["updated_by"] == "alice" and got["updated_at"]
        assert scale.read_versions(c).get("runtime") != versions  # the proxies' snapshot kind moved
        assert ws.current_epoch(c) == epoch + 1  # embedded hosts refetch their bundle
        assert ws.read_responses_policies(c) == {b.ws: REFUSE}
        assert ws.put_responses_policy(c, b.ws, dict(REFUSE), "alice") is False  # unchanged: nothing written
        assert ws.current_epoch(c) == epoch + 1
        rows = c.execute("SELECT actor, resource_id, detail FROM cc_audit_log WHERE action = 'responses_policy.set' "
                         "ORDER BY id").fetchall()
        assert len(rows) == 1 and rows[0][:2] == ("alice", b.ws)
        detail = rows[0][2] if isinstance(rows[0][2], dict) else json.loads(rows[0][2])
        assert detail == {"old": ALLOW, "new": REFUSE}
        assert ws.put_responses_policy(c, b.ws, ALLOW, "alice") is True  # both allow: nothing stays stored
        c.commit()
        assert ws.get_responses_policy(c, b.ws)["policy"] == ALLOW and ws.read_responses_policies(c) == {}
        stored = c.execute("SELECT responses_policy FROM cc_workspace_runtime WHERE workspace_id = %s",
                           (b.ws,)).fetchone()
        assert stored is None or stored[0] is None
        with pytest.raises(ws.WorkspaceWriteError, match="^workspace_not_found$"):
            ws.put_responses_policy(c, "ws_nope", REFUSE, "alice")


def test_the_budgets_and_the_policy_do_not_disturb_each_other(b):
    with _conn(b) as c:
        ws.put_context_budgets(c, b.ws, {"code": 900}, "setup")
        ws.put_responses_policy(c, b.ws, REFUSE, "setup")
        c.commit()
        assert ws.get_context_budgets(c, b.ws)["budgets"] == {"code": 900}
        ws.put_context_budgets(c, b.ws, {}, "setup")
        c.commit()
        assert ws.get_responses_policy(c, b.ws)["policy"] == REFUSE


# ---- the routes -----------------------------------------------------------------------------------------------

def test_the_routes_are_in_both_tables():
    get, put = ("GET", "/api/w/{workspace_id}/responses-policy"), ("PUT", "/api/w/{workspace_id}/responses-policy")
    assert ROUTE_SCOPES[get] == WS_MEMBER and ROUTE_SCOPES[put] == WS_MANAGE
    assert ROUTE_PERMISSIONS[get] == ROUTE_PERMISSIONS[put] == "read"


def test_members_read_and_workspace_admins_write(b):
    r = _get(b, "member")
    assert r.status_code == 200 and r.json()["policy"] == ALLOW
    assert r.json()["choices"] == {"server_history": ["allow", "refuse"], "store": ["allow", "no_store"]}
    assert _put(b, "member", REFUSE).status_code == 403  # a member who is not a workspace admin: fails closed
    assert _put(b, "other", REFUSE).status_code == 404  # not a member at all
    assert _get(b, "other").status_code == 404
    r = _put(b, "wsadm", REFUSE)
    assert r.status_code == 200 and r.json()["changed"] is True and r.json()["policy"] == REFUSE, r.text
    assert _get(b, "member").json()["policy"] == REFUSE
    assert _put(b, "wsadm", REFUSE).json()["changed"] is False
    assert _put(b, "admin", {}).status_code == 200  # an org admin manages every workspace; {} = both allow
    assert _get(b, "member").json()["policy"] == ALLOW
    with _conn(b) as c:
        audit = c.execute("SELECT count(*) FROM cc_audit_log WHERE action = 'responses_policy.set'").fetchone()[0]
    assert audit == 2


@pytest.mark.parametrize("bad", [{"server_history": "deny"}, {"store": True}, {"store": "never"}, {"x": "allow"},
                                 [], "x"])
def test_bad_bodies_are_a_400_and_change_nothing(b, bad):
    assert _put(b, "wsadm", bad).status_code == 400
    with _conn(b) as c:
        assert ws.get_responses_policy(c, b.ws)["policy"] == ALLOW


# ---- the proxy's snapshot -------------------------------------------------------------------------------------

def test_the_proxy_snapshot_follows_the_write_and_keeps_the_last_one(b):
    from psycopg_pool import ConnectionPool
    pool = ConnectionPool(b.dsn, min_size=1, max_size=3, open=True, timeout=2.0)
    try:
        cache = ws.ResponsesPolicyCache(pool, retry_s=0.1)
        assert cache.get(b.ws) is None and cache.status()["loaded"] is True  # loaded: both allow
        _set(b, REFUSE)
        cache.invalidate()
        assert cache.get(b.ws) == REFUSE
        assert cache.get("ws_other") is None
        _set(b, {"store": "no_store"})
        cache.invalidate()
        assert cache.get(b.ws) == {"server_history": "allow", "store": "no_store"}
        _set(b, {})
        cache.invalidate()
        assert cache.get(b.ws) is None
    finally:
        pool.close()


def test_a_cache_that_cannot_load_says_it_never_loaded(b):
    class Down:
        def connection(self, timeout=None):
            raise RuntimeError("down")
    cache = ws.ResponsesPolicyCache(Down(), retry_s=0.1)
    assert cache.get(b.ws) is None and cache.status()["loaded"] is False  # the proxy refuses on this (503)


# ---- the bundle -----------------------------------------------------------------------------------------------

def _facts(b):
    rt = epg.runtime_for(b.c, b.tok["token"], b.ws)
    epg.call(rt, project=b.prj)
    return rt, rt._held[""].facts


def test_an_old_bundle_without_the_field_means_both_allow(b):
    rt, facts = _facts(b)
    assert "responses" not in facts and b.ws == facts["workspace"]
    rt.close()
    _set(b, ALLOW)
    rt, facts = _facts(b)
    assert "responses" not in facts  # a workspace on allow / allow sends none
    rt.close()


def test_the_bundle_carries_the_policy_and_a_change_reaches_the_next_bundle(b):
    _set(b, REFUSE)
    rt, facts = _facts(b)
    assert facts["responses"] == REFUSE
    _set(b, {"store": "no_store"})
    rt2, facts2 = _facts(b)
    assert facts2["responses"] == {"store": "no_store"}  # only the switches that are on travel
    rt.close()
    rt2.close()


def test_the_embedded_runtime_refuses_what_the_workspace_refuses(b):
    _set(b, {"server_history": "refuse"})
    rt = epg.runtime_for(b.c, b.tok["token"], b.ws)
    headers = {"content-type": "application/json", "X-CC-Project": b.prj}
    held = {"model": "gpt-4o", "input": "hi", "previous_response_id": "resp_abc"}
    from context_compiler.embedded import Refused
    with pytest.raises(Refused) as e:
        rt.begin("/v1/responses", headers, json.dumps(held).encode())
    assert (e.value.status, e.value.code) == (400, "responses_server_history_refused")
    call = rt.begin("/v1/responses", headers, json.dumps({"model": "gpt-4o", "input": "hi"}).encode())
    call.close()
    rt.close()
