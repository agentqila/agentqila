"""SCIM 2.0 server (C3 R3, Task 4) on a scratch Postgres database (never ccdb), driven with Entra-shaped request
fixtures (tests/fixtures/scim_entra/*.json, bodies from Microsoft's provisioning documentation) through the FastAPI
test client in shared mode: bearer SCIM token, RFC 7644 response shapes and errors, one transaction per request, a
disabled user's workspace token refused on the next proxy request, local mode answering 404."""
from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from context_compiler import catalog, catalog_store as store  # noqa: E402
from context_compiler import identity, idp_store as ids  # noqa: E402
from context_compiler import workspace_store as ws  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from _dash import local_client, remote_client  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "scim_entra"
SCIM = "application/scim+json"
ERR = "urn:ietf:params:scim:api:messages:2.0:Error"
LIST = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
PATCH_OP = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
USERS = [("alice", "admin", True), ("bob", "operator", True)]
ENTRA_USER = "Test_User_00aa00aa-bb11-cc22-dd33-44ee44ee44ee"


def _prepare(dsn):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        token = ids.create_scim_token(c, "alice")
        c.commit()
    return token


@pytest.fixture
def s(monkeypatch):
    with scratch_dsn("cc_scim") as dsn:
        token = _prepare(dsn)
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        yield SimpleNamespace(app=app, dsn=dsn, token=token, c=remote_client(app))


def _db(s, sql, params=()):
    import psycopg
    with psycopg.connect(s.dsn) as c:
        cur = c.execute(sql, params)
        rows = cur.fetchall() if cur.description else None
        c.commit()
        return rows


def _fixture(name, **subst):
    raw = (FIXTURES / f"{name}.json").read_text(encoding="utf-8")
    for k, v in subst.items():
        raw = raw.replace("{" + k + "}", v)
    return json.loads(raw)


def _send(s, req, token="default"):
    """Replay one fixture request: `(response, json body or None)`."""
    headers = {"Content-Type": SCIM}
    tok = s.token if token == "default" else token
    if tok is not None:
        headers["Authorization"] = "Bearer " + tok
    kw = {"headers": headers}
    if req.get("query"):
        kw["params"] = req["query"]
    if req.get("body") is not None:
        kw["content"] = json.dumps(req["body"])
    r = s.c.request(req["method"], req["path"], **kw)
    return r, (r.json() if r.content else None)


def _call(s, method, path, body=None, params=None, token="default"):
    return _send(s, {"method": method, "path": path, "body": body, "query": params}, token)


def _user(s, name, ext, **extra):
    r, b = _call(s, "POST", "/scim/v2/Users", {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
                                               "userName": name, "externalId": ext, **extra})
    assert r.status_code == 201, b
    return b["id"]


def _group(s, name, ext):
    r, b = _call(s, "POST", "/scim/v2/Groups", {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"],
                                                "displayName": name, "externalId": ext})
    assert r.status_code == 201, b
    return b["id"]


def _principal(s, pid):
    rows = _db(s, "SELECT kind, source, external_id, status, display_name FROM cc_principals WHERE principal_id=%s",
               (pid,))
    return rows[0] if rows else None


def _memberships(s, pid):
    return {w: (role, by) for w, role, by in _db(
        s, "SELECT workspace_id, ws_role, added_by FROM cc_workspace_members WHERE principal_id=%s", (pid,))}


# ── replaying the Entra fixtures in order ───────────────────────────────────────────────────────────────────────

def test_entra_user_and_group_lifecycle(s):
    # create user
    r, b = _send(s, _fixture("create_user"))
    assert r.status_code == 201 and r.headers["content-type"].startswith(SCIM)
    uid = b["id"]
    assert b["schemas"] == ["urn:ietf:params:scim:schemas:core:2.0:User"]
    assert b["userName"] == ENTRA_USER and b["externalId"] == "0a21f0f2-8d2a-4f8e-bf98-7363c4aed4ef"
    assert b["active"] is True and b["meta"]["resourceType"] == "User"
    assert r.headers["location"].endswith("/scim/v2/Users/" + uid)
    assert re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", uid)
    assert _principal(s, uid) == ("user", "entra", "0a21f0f2-8d2a-4f8e-bf98-7363c4aed4ef", "active", "givenName familyName")
    assert b["emails"][0]["value"] == _fixture("create_user")["body"]["emails"][0]["value"]
    assert _db(s, "SELECT user_name FROM cc_idp_user_attrs WHERE principal_id=%s", (uid,)) == [(ENTRA_USER,)]

    # the same externalId again: 409 uniqueness, nothing new
    n = _db(s, "SELECT COUNT(*) FROM cc_principals")[0][0]
    r, b = _send(s, _fixture("create_user"))
    assert r.status_code == 409 and b["scimType"] == "uniqueness" and b["status"] == "409" and b["schemas"] == [ERR]
    assert _db(s, "SELECT COUNT(*) FROM cc_principals")[0][0] == n

    # get by filter userName eq
    r, b = _send(s, _fixture("get_user_by_filter"))
    assert r.status_code == 200 and b["schemas"] == [LIST]
    assert b["totalResults"] == 1 and b["startIndex"] == 1 and b["itemsPerPage"] == 1
    assert [x["id"] for x in b["Resources"]] == [uid]
    r, b = _call(s, "GET", "/scim/v2/Users", params={"filter": 'userName eq "nobody"'})
    assert r.status_code == 200 and b["totalResults"] == 0 and b["Resources"] == []

    # patch replace multiple attributes
    r, b = _send(s, _fixture("patch_user_replace_multiple", id=uid))  # Microsoft's verbatim body, name.familyName too
    assert r.status_code == 200 and b["id"] == uid
    assert b["emails"] == [{"value": "updatedEmail@microsoft.com", "type": "work", "primary": True}]
    assert _db(s, "SELECT email FROM cc_idp_user_attrs WHERE principal_id=%s", (uid,)) == [("updatedEmail@microsoft.com",)]

    # create group, patch add member
    r, g = _send(s, _fixture("create_group"))
    assert r.status_code == 201 and g["displayName"] == "displayName" and g["members"] == []
    assert g["externalId"] == "8aa1a0c0-c4c3-4bc0-b4a5-2ef676900159"
    gid = g["id"]
    assert _principal(s, gid)[:3] == ("group", "entra", "8aa1a0c0-c4c3-4bc0-b4a5-2ef676900159")
    r, _ = _send(s, _fixture("patch_group_add_member", id=gid, member=uid))
    assert r.status_code == 204 and r.content == b""
    assert _db(s, "SELECT member_id FROM cc_group_members WHERE group_id=%s", (gid,)) == [(uid,)]
    r, b = _call(s, "GET", "/scim/v2/Groups/" + gid)
    assert r.status_code == 200 and [m["value"] for m in b["members"]] == [uid]
    r, b = _call(s, "GET", "/scim/v2/Groups/" + gid, params={"excludedAttributes": "members"})
    assert "members" not in b

    # patch remove member
    r, _ = _send(s, _fixture("patch_group_remove_member", id=gid, member=uid))
    assert r.status_code == 204
    assert _db(s, "SELECT COUNT(*) FROM cc_group_members WHERE group_id=%s", (gid,))[0][0] == 0

    # patch active false, then delete (idempotent): the row is never deleted
    r, b = _send(s, _fixture("patch_user_active_false", id=uid))
    assert r.status_code == 200 and b["active"] is False
    assert _principal(s, uid)[3] == "disabled"
    r, _ = _send(s, _fixture("delete_user", id=uid))
    assert r.status_code == 204 and r.content == b""
    assert _principal(s, uid)[3] == "disabled"
    r, b = _call(s, "GET", "/scim/v2/Users/" + uid)
    assert r.status_code == 200 and b["active"] is False


def test_delete_user_disables_and_keeps_the_row(s):
    uid = _user(s, "dora", "oid-dora")
    r, _ = _call(s, "DELETE", "/scim/v2/Users/" + uid)
    assert r.status_code == 204
    assert _principal(s, uid)[3] == "disabled"
    r, b = _call(s, "DELETE", "/scim/v2/Users/nobody")
    assert r.status_code == 404 and b["schemas"] == [ERR] and b["status"] == "404"


def test_unstored_standard_attributes_are_ignored_and_unknown_paths_refused(s):
    uid = _user(s, "erin", "oid-erin", displayName="Erin")
    ops = {"schemas": [PATCH_OP], "Operations": [
        {"op": "Replace", "path": "name.givenName", "value": "E"},
        {"op": "Replace", "path": "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User:department",
         "value": "d"},
        {"op": "Replace", "value": {"title": "Dr", "displayName": "Erin B"}}]}
    r, b = _call(s, "PATCH", "/scim/v2/Users/" + uid, ops)
    assert r.status_code == 200 and b["displayName"] == "Erin B"
    r, b = _call(s, "PATCH", "/scim/v2/Users/" + uid, {"schemas": [PATCH_OP], "Operations": [
        {"op": "Replace", "path": "foo", "value": "x"}]})
    assert r.status_code == 400 and b["scimType"] == "invalidPath"
    assert _principal(s, uid)[4] == "Erin B"


def test_bad_patch_bodies(s):
    uid = _user(s, "fred", "oid-fred")
    for body in ({"schemas": [PATCH_OP]},
                 {"schemas": [PATCH_OP], "Operations": []},
                 {"schemas": [PATCH_OP], "Operations": [{"op": "frobnicate", "path": "active", "value": False}]},
                 {"schemas": [PATCH_OP], "Operations": [{"op": "replace", "path": "active", "value": "maybe"}]},
                 {"schemas": ["x"], "Operations": [{"op": "replace", "path": "active", "value": False}]}):
        r, b = _call(s, "PATCH", "/scim/v2/Users/" + uid, body)
        assert r.status_code == 400 and b["schemas"] == [ERR] and b["scimType"] in ("invalidSyntax", "invalidValue")
    assert _principal(s, uid)[3] == "active"


def test_user_name_change_is_stored_and_external_id_is_fixed(s):
    uid = _user(s, "gail", "oid-gail")
    ops = {"schemas": [PATCH_OP], "Operations": [{"op": "Replace", "path": "userName", "value": "gail2@x.org"}]}
    r, b = _call(s, "PATCH", "/scim/v2/Users/" + uid, ops)
    assert r.status_code == 200 and b["userName"] == "gail2@x.org" and b["id"] == uid
    assert _db(s, "SELECT user_name FROM cc_idp_user_attrs WHERE principal_id=%s", (uid,)) == [("gail2@x.org",)]
    r, b = _call(s, "GET", "/scim/v2/Users", params={"filter": 'userName eq "' + "gail2@x.org".upper() + '"'})
    assert [x["id"] for x in b["Resources"]] == [uid]
    assert _call(s, "GET", "/scim/v2/Users", params={"filter": 'userName eq "gail"'})[1]["totalResults"] == 0
    ops = {"schemas": [PATCH_OP], "Operations": [{"op": "Replace", "path": "externalId", "value": "other"}]}
    r, b = _call(s, "PATCH", "/scim/v2/Users/" + uid, ops)
    assert r.status_code == 400 and b["scimType"] == "mutability"
    assert _principal(s, uid)[2] == "oid-gail"


def test_a_leaver_and_a_new_person_with_the_same_upn(s):
    old = _user(s, "kim", "11111111-aaaa")
    assert _call(s, "DELETE", "/scim/v2/Users/" + old)[0].status_code == 204
    new = _user(s, "kim", "22222222-bbbb")
    assert (old, new) == ("kim", "kim.22222222")
    # both still carry the userName kim: both are returned, and nothing selects by userName alone
    r, b = _call(s, "GET", "/scim/v2/Users", params={"filter": 'userName eq "kim"'})
    assert {x["id"]: x["active"] for x in b["Resources"]} == {old: False, new: True}
    assert all(x["userName"] == "kim" for x in b["Resources"])
    r, b = _call(s, "GET", "/scim/v2/Users", params={"filter": 'externalId eq "22222222-bbbb"'})
    assert [x["id"] for x in b["Resources"]] == [new]
    ops = {"schemas": [PATCH_OP], "Operations": [{"op": "Replace", "path": "displayName", "value": "New Kim"}]}
    assert _call(s, "PATCH", "/scim/v2/Users/" + new, ops)[0].status_code == 200
    assert _principal(s, old)[3:] == ("disabled", "kim") and _principal(s, new)[3:] == ("active", "New Kim")
    # Entra renames the leaver: the lookup then finds only the new person
    ops = {"schemas": [PATCH_OP], "Operations": [{"op": "Replace", "path": "userName", "value": "kim.left"}]}
    assert _call(s, "PATCH", "/scim/v2/Users/" + old, ops)[0].status_code == 200
    r, b = _call(s, "GET", "/scim/v2/Users", params={"filter": 'userName eq "kim"'})
    assert [x["id"] for x in b["Resources"]] == [new]


def test_group_members_must_be_scim_users(s):
    gid = _group(s, "Staff", "oid-staff")
    mine = _user(s, "pat", "oid-pat")
    add = _fixture("patch_group_add_member", id=gid, member="alice")
    r, b = _send(s, add)
    assert r.status_code == 400 and b["scimType"] == "invalidValue"
    for bad in ("alice", gid, "nobody"):
        r, b = _call(s, "POST", "/scim/v2/Groups", {"schemas": [], "displayName": "G" + bad[:4], "externalId": "e" + bad[:4],
                                                    "members": [{"value": mine}, {"value": bad}]})
        assert r.status_code == 400 and b["scimType"] == "invalidValue", bad
        r, b = _call(s, "PUT", "/scim/v2/Groups/" + gid, {"schemas": [], "displayName": "Staff",
                                                         "members": [{"value": mine}, {"value": bad}]})
        assert r.status_code == 400, bad
    assert _db(s, "SELECT COUNT(*) FROM cc_group_members")[0][0] == 0
    assert _db(s, "SELECT COUNT(*) FROM cc_principals WHERE kind='group'")[0][0] == 1
    # a user of another provider is refused too
    _db(s, "INSERT INTO cc_principals (principal_id, kind, source, external_id) VALUES ('okta_u', 'user', 'okta', 'z')")
    assert _send(s, _fixture("patch_group_add_member", id=gid, member="okta_u"))[0].status_code == 400
    assert _send(s, _fixture("patch_group_add_member", id=gid, member=mine))[0].status_code == 204


def test_group_lookup_the_way_entra_asks(s):
    gid = _group(s, "Finance Team", "oid-fin")
    _group(s, "Other", "oid-other")
    r, b = _call(s, "GET", "/scim/v2/Groups", params={"excludedAttributes": "members",
                                                      "filter": 'displayName eq "Finance Team"'})
    assert r.status_code == 200 and b["totalResults"] == 1
    assert b["Resources"][0]["id"] == gid and "members" not in b["Resources"][0]


def test_huge_start_index_and_oversize_body(s):
    _user(s, "quinn", "oid-quinn")
    r, b = _call(s, "GET", "/scim/v2/Users", params={"startIndex": 10 ** 30})
    assert r.status_code == 200 and b["Resources"] == [] and b["totalResults"] == 1
    r = s.c.post("/scim/v2/Users", content=b"x" * (1024 * 1024 + 10),
                 headers={"Authorization": "Bearer " + s.token, "Content-Type": SCIM})
    assert r.status_code == 413 and "scimType" not in r.json()


def test_failed_bearer_attempts_are_limited_per_address_and_audited(s):
    epoch = _db(s, "SELECT epoch FROM cc_auth_meta")[0][0]
    codes = [_call(s, "GET", "/scim/v2/Users", token="scim_wrong" + str(i))[0].status_code for i in range(21)]
    assert codes[:20] == [401] * 20 and codes[20] == 429
    # blocked now, yet the right token is always accepted (behind a reverse proxy everyone shares one address)
    r, b = _call(s, "GET", "/scim/v2/Users")
    assert r.status_code == 200
    r, b = _call(s, "GET", "/scim/v2/Users", token="scim_wrong-again")
    assert r.status_code == 429 and b["schemas"] == [ERR] and b["status"] == "429"
    assert _db(s, "SELECT epoch FROM cc_auth_meta")[0][0] == epoch
    # audit rows are folded: the first 5 per (peer, minute) are written, the rest only counted
    rows = _db(s, "SELECT action, detail FROM cc_audit_log WHERE action='scim_auth_failed'")
    assert len(rows) == 5 and all("scim_wrong" not in (d or "") for _, d in rows)


def test_put_user_and_group(s):
    uid = _user(s, "hugo", "oid-hugo", displayName="Hugo")
    r, b = _call(s, "PUT", "/scim/v2/Users/" + uid, {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
                                                     "userName": "hugo", "externalId": "oid-hugo",
                                                     "displayName": "Hugo H", "active": False})
    assert r.status_code == 200 and b["displayName"] == "Hugo H" and b["active"] is False
    assert _principal(s, uid)[3:] == ("disabled", "Hugo H")
    gid = _group(s, "Team", "oid-team")
    other = _user(s, "ivy", "oid-ivy")
    r, b = _call(s, "PUT", "/scim/v2/Groups/" + gid, {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"],
                                                      "displayName": "Team 2", "externalId": "oid-team",
                                                      "members": [{"value": uid}, {"value": other}]})
    assert r.status_code == 200 and b["displayName"] == "Team 2" and len(b["members"]) == 2
    r, b = _call(s, "PUT", "/scim/v2/Groups/" + gid, {"schemas": [], "displayName": "Team 2", "externalId": "oid-team",
                                                      "members": [{"value": other}]})
    assert [m["value"] for m in b["members"]] == [other]


def test_group_create_with_members_delete_and_clashes(s):
    u1 = _user(s, "jon", "oid-jon")
    r, b = _call(s, "POST", "/scim/v2/Groups", {"schemas": [], "displayName": "G1", "externalId": "oid-g1",
                                                "members": [{"value": u1}]})
    assert r.status_code == 201 and [m["value"] for m in b["members"]] == [u1]
    gid = b["id"]
    r, b = _call(s, "POST", "/scim/v2/Groups", {"schemas": [], "displayName": "G1", "externalId": "oid-other"})
    assert r.status_code == 409 and b["scimType"] == "uniqueness"
    r, b = _call(s, "POST", "/scim/v2/Groups", {"schemas": [], "displayName": "G3", "externalId": "oid-g1"})
    assert r.status_code == 409 and b["scimType"] == "uniqueness"
    r, b = _call(s, "POST", "/scim/v2/Groups", {"schemas": [], "displayName": "G4", "externalId": "x",
                                                "members": [{"value": "ghost"}]})
    assert r.status_code == 400 and b["scimType"] == "invalidValue"
    assert _db(s, "SELECT COUNT(*) FROM cc_principals WHERE external_id='x'")[0][0] == 0
    r, _ = _call(s, "DELETE", "/scim/v2/Groups/" + gid)
    assert r.status_code == 204 and _principal(s, gid) is None
    assert _principal(s, u1)[3] == "active"
    assert _call(s, "GET", "/scim/v2/Groups/" + gid)[0].status_code == 404


def test_listing_filters_and_paging(s):
    made = [_user(s, f"user{i}", f"oid-{i}") for i in range(5)]
    r, b = _call(s, "GET", "/scim/v2/Users", params={"startIndex": 2, "count": 2})
    assert b["totalResults"] == 5 and b["startIndex"] == 2 and b["itemsPerPage"] == 2
    assert [x["id"] for x in b["Resources"]] == made[1:3]
    r, b = _call(s, "GET", "/scim/v2/Users", params={"count": 0})
    assert b["totalResults"] == 5 and b["Resources"] == []
    r, b = _call(s, "GET", "/scim/v2/Users", params={"filter": 'externalId eq "oid-3" and userName eq "user3"'})
    assert [x["id"] for x in b["Resources"]] == [made[3]]
    r, b = _call(s, "GET", "/scim/v2/Users", params={"filter": 'externalId eq "oid-3" and userName eq "user4"'})
    assert b["totalResults"] == 0
    # local accounts are never SCIM resources
    assert _call(s, "GET", "/scim/v2/Users/alice")[0].status_code == 404
    r, b = _call(s, "GET", "/scim/v2/Users", params={"filter": 'userName eq "alice"'})
    assert b["totalResults"] == 0


def test_a_taken_username_gets_a_url_safe_id(s):
    first = _user(s, "kim", "11111111-aaaa")
    second = _user(s, "kim", "22222222-bbbb")
    assert first == "kim" and second == "kim.22222222"
    r, b = _call(s, "GET", "/scim/v2/Users/" + second)
    assert r.status_code == 200 and b["id"] == second


def test_malformed_filter_is_invalid_filter_and_writes_nothing(s):
    def counts():
        return (_db(s, "SELECT COUNT(*) FROM cc_principals")[0][0], _db(s, "SELECT epoch FROM cc_auth_meta")[0][0])
    before = counts()
    for f in ('userName co "x"', "userName eq", 'userName eq "a" or userName eq "b"', 'emails[type eq "work"] eq "x"',
              'userName eq "unterminated'):
        for path in ("/scim/v2/Users", "/scim/v2/Groups"):
            r, b = _call(s, "GET", path, params={"filter": f})
            assert r.status_code == 400 and b["scimType"] == "invalidFilter" and b["schemas"] == [ERR], (path, f)
            assert b["status"] == "400" and r.headers["content-type"].startswith(SCIM)
    assert _call(s, "GET", "/scim/v2/Groups", params={"filter": 'userName eq "x"'})[0].status_code == 400
    assert counts() == before


def test_invalid_user_bodies(s):
    for body in ({"userName": "x"},  # no externalId
                 {"externalId": "e1"},  # no userName
                 {"userName": "x" * 256, "externalId": "e2"},  # any characters, but at most 255
                 {"userName": "ok", "externalId": 5},
                 {"userName": "ok", "externalId": "e3", "active": "yes"}):
        r, b = _call(s, "POST", "/scim/v2/Users", {"schemas": [], **body})
        assert r.status_code == 400 and b["scimType"] in ("invalidValue", "invalidSyntax"), body
    r = s.c.post("/scim/v2/Users", content="not json", headers={"Authorization": "Bearer " + s.token,
                                                                 "Content-Type": SCIM})
    assert r.status_code == 400 and r.json()["scimType"] == "invalidSyntax"
    assert _db(s, "SELECT COUNT(*) FROM cc_principals WHERE source='entra'")[0][0] == 0


# ── authentication, discovery, modes ────────────────────────────────────────────────────────────────────────────

ROUTES = [("GET", "/scim/v2/Users"), ("POST", "/scim/v2/Users"), ("GET", "/scim/v2/Users/x"),
          ("PUT", "/scim/v2/Users/x"), ("PATCH", "/scim/v2/Users/x"), ("DELETE", "/scim/v2/Users/x"),
          ("GET", "/scim/v2/Groups"), ("POST", "/scim/v2/Groups"), ("GET", "/scim/v2/Groups/x"),
          ("PUT", "/scim/v2/Groups/x"), ("PATCH", "/scim/v2/Groups/x"), ("DELETE", "/scim/v2/Groups/x"),
          ("GET", "/scim/v2/ServiceProviderConfig"), ("GET", "/scim/v2/ResourceTypes"), ("GET", "/scim/v2/Schemas")]


def test_missing_wrong_and_revoked_tokens_are_401(s):
    old = s.token
    epoch = _db(s, "SELECT epoch FROM cc_auth_meta")[0][0]
    for token in (None, "", "scim_wrong", old[:-1] + ("A" if old[-1] != "A" else "B"),
                  "ccwt_" + "0" * 16 + "_" + "a" * 43):
        s.app.state.scim_limiter = catalog.FailureLimiter()  # 15 failures a round stay under the limit
        for m, p in ROUTES:
            r, b = _call(s, m, p, {"schemas": []} if m in ("POST", "PUT", "PATCH") else None, token=token)
            assert r.status_code == 401 and b["schemas"] == [ERR] and b["status"] == "401", (m, p, token)
            assert r.headers["content-type"].startswith(SCIM)
    r = s.c.get("/scim/v2/Users", headers={"Authorization": old})  # no Bearer scheme
    assert r.status_code == 401
    # a rotated token: the old one stops working
    import psycopg
    with psycopg.connect(s.dsn) as c:
        new = ids.create_scim_token(c, "alice")
        c.commit()
    s.app.state.scim_limiter = catalog.FailureLimiter()
    assert _call(s, "GET", "/scim/v2/Users", token=old)[0].status_code == 401
    assert _call(s, "GET", "/scim/v2/Users", token=new)[0].status_code == 200
    assert _db(s, "SELECT COUNT(*) FROM cc_principals WHERE source='entra'")[0][0] == 0
    assert _db(s, "SELECT epoch FROM cc_auth_meta")[0][0] == epoch


def test_discovery_endpoints(s):
    r, b = _call(s, "GET", "/scim/v2/ServiceProviderConfig")
    assert r.status_code == 200 and r.headers["content-type"].startswith(SCIM)
    assert b["schemas"] == ["urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"]
    assert b["patch"]["supported"] is True and b["filter"]["supported"] is True
    assert b["bulk"]["supported"] is False and b["authenticationSchemes"][0]["type"] == "oauthbearertoken"
    r, b = _call(s, "GET", "/scim/v2/ResourceTypes")
    assert b["schemas"] == [LIST] and {x["name"] for x in b["Resources"]} == {"User", "Group"}
    r, b = _call(s, "GET", "/scim/v2/Schemas")
    assert b["schemas"] == [LIST] and {x["id"] for x in b["Resources"]} == {
        "urn:ietf:params:scim:schemas:core:2.0:User", "urn:ietf:params:scim:schemas:core:2.0:Group"}


def test_local_mode_answers_404_for_every_scim_route(monkeypatch):
    with scratch_dsn("cc_scim") as dsn:
        token = _prepare(dsn)
        monkeypatch.setenv("CC_INSTALL_MODE", "local")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        c = local_client(app)
        for m, p in ROUTES:
            r = c.request(m, p, headers={"Authorization": "Bearer " + token, "Content-Type": SCIM},
                          content=json.dumps({"schemas": []}))
            assert r.status_code == 404, (m, p)
            assert "<html" not in r.text.lower()
        import psycopg
        with psycopg.connect(dsn) as conn:
            assert conn.execute("SELECT COUNT(*) FROM cc_principals WHERE source='entra'").fetchone()[0] == 0


# ── effects on access ───────────────────────────────────────────────────────────────────────────────────────────

def test_a_disabled_users_workspace_token_is_refused_by_the_proxy_after_the_ack(s):
    import psycopg
    from test_proxy_workspace_tokens import _identifier, _write
    uid = _user(s, "lena", "oid-lena")
    tok = _write(s.dsn, lambda c: (ws.set_member(c, "ws_default", uid, "user", "alice"),
                                   ws.create_token(c, "ws_default", uid, "t", 30, None, actor=uid))[1])["token"]
    headers = {"x-api-key": tok}
    with _identifier(s.dsn) as ident:
        for _ in range(2):  # warm the cache: the second request is a cache hit
            assert isinstance(ident.resolve(headers, "127.0.0.1"), identity.Identity)
        assert ident.resolvers[0].status()["cache_hits"] >= 1
        r, b = _call(s, "PATCH", "/scim/v2/Users/" + uid, _fixture("patch_user_active_false")["body"])
        assert r.status_code == 200 and b["active"] is False
        epoch = _db(s, "SELECT epoch FROM cc_auth_meta")[0][0]
        got = identity.wait_for_ack(lambda: psycopg.connect(s.dsn, autocommit=True), epoch, timeout=5.0)
        assert got["pending"] == 0, got
        out = ident.resolve(headers, "127.0.0.1")
        # disabling revokes the user's tokens first, so the refusal names the revoked token
        assert isinstance(out, identity.Refusal) and (out.status, out.reason) == (401, "token_revoked")
        # enabling again does not bring the revoked token back
        ops = {"schemas": [PATCH_OP], "Operations": [{"op": "Replace", "path": "active", "value": True}]}
        assert _call(s, "PATCH", "/scim/v2/Users/" + uid, ops)[0].status_code == 200
        out = ident.resolve(headers, "127.0.0.1")
        assert isinstance(out, identity.Refusal) and out.reason == "token_revoked"


def test_group_changes_recompute_mapped_memberships_and_keep_hand_added_ones(s):
    import psycopg
    with psycopg.connect(s.dsn) as c:
        wa = ws.create_workspace(c, "Alpha", "", [], None, [], [], False, "alice")
        wb = ws.create_workspace(c, "Beta", "", [], None, [], [], False, "alice")
        c.commit()
    uid = _user(s, "mona", "oid-mona")
    gid = _group(s, "Eng", "oid-eng")
    with psycopg.connect(s.dsn) as c:
        ids.set_group_mapping(c, gid, wa, "user", "alice")
        ids.set_group_mapping(c, gid, wb, "user", "alice")
        ws.set_member(c, wb, uid, "admin", "alice")  # added by hand before the group
        c.commit()
    add = _fixture("patch_group_add_member", id=gid, member=uid)
    remove = _fixture("patch_group_remove_member", id=gid, member=uid)
    assert _send(s, add)[0].status_code == 204
    rows = _memberships(s, uid)
    assert rows[wa] == ("operator", "mapping:" + gid)  # `user` is the legacy role name, stored as operator and rows[wb] == ("admin", "alice")
    assert _send(s, remove)[0].status_code == 204
    rows = _memberships(s, uid)
    assert wa not in rows and rows[wb] == ("admin", "alice")  # the hand-added membership survives
    # deleting the group (mappings and all) removes what it granted
    assert _send(s, add)[0].status_code == 204 and wa in _memberships(s, uid)
    assert _call(s, "DELETE", "/scim/v2/Groups/" + gid)[0].status_code == 204
    left = _memberships(s, uid)
    assert wa not in left and wb in left


def test_scim_writes_are_audited_without_secrets(s):
    _user(s, "nina", "oid-nina")
    rows = _db(s, "SELECT action, actor, detail FROM cc_audit_log")
    assert any(a.startswith("scim.") for a, _, _ in rows)
    assert all(s.token not in (d or "") and s.token not in (a or "") for a, _, d in rows)


# ── final fix wave ──────────────────────────────────────────────────────────────────────────────────────────────

def test_locations_use_the_public_url(s, monkeypatch):
    monkeypatch.setenv("CC_DASHBOARD_PUBLIC_URL", "https://cc.public.example")
    p = SimpleNamespace(app=server.create_app(s.dsn), dsn=s.dsn, token=s.token)
    p.c = remote_client(p.app)
    r, b = _call(p, "POST", "/scim/v2/Users", {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
                                               "userName": "loc@x.example", "externalId": "oid-loc"})
    assert r.status_code == 201, b
    assert r.headers["location"] == "https://cc.public.example/scim/v2/Users/" + b["id"]
    assert b["meta"]["location"] == "https://cc.public.example/scim/v2/Users/" + b["id"]
    r, b = _call(p, "GET", "/scim/v2/Users")
    assert all(x["meta"]["location"].startswith("https://cc.public.example/scim/v2/Users/") for x in b["Resources"])


@pytest.mark.parametrize("upn", ["o'brien+test@contoso.com", "a" * 88 + "@contoso.com", "zoë@contoso.com"])
def test_real_entra_user_names_provision(s, upn):
    uid = _user(s, upn, "oid-" + str(len(upn)) + upn[:3].encode().hex())
    assert re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", uid)
    r, b = _call(s, "GET", "/scim/v2/Users", params={"filter": f'userName eq "{upn}"'})
    assert r.status_code == 200 and [x["id"] for x in b["Resources"]] == [uid] and b["Resources"][0]["userName"] == upn
    r, b = _call(s, "PUT", f"/scim/v2/Users/{uid}", {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
                                                     "userName": upn, "active": True})
    assert r.status_code == 200, b


def test_a_local_dashboard_name_is_never_given_to_a_scim_user(s):
    s.app.state.users.create_user("noor", "a-long-local-password-7", "operator")  # not mirrored
    uid = _user(s, "noor", "77777777-ab")
    assert uid == "noor.77777777"
