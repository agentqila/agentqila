"""SCIM 2.0 server (RFC 7643/7644, `/scim/v2/*`) that Microsoft Entra's provisioning service drives (C3 R3, spec 5).
Registered by dashboard/server.py; the routes are `public` + `GLOBAL` in the route tables because they authenticate
themselves with the SCIM bearer token (`idp_store.scim_token_ok`, hashes only). Shared mode only: in local mode every
route answers 404 before looking at the credential.

Resources: the SCIM `id` of a User or Group is its `cc_principals.principal_id`. Only principals whose `source` is the
configured provider are SCIM resources (local accounts and hand-made groups are invisible and untouchable here).
`userName` and the work email are the IdP's own values, kept in `cc_idp_user_attrs` (the principal id is only the
SCIM `id` and can carry a collision suffix); `externalId` is the immutable provider object id
(`cc_principals.external_id`), fixed after creation (a change is `mutability`). A user is never deleted: DELETE and `active:false` disable it
(`idp_store.set_principal_active`: tokens revoked, access withdrawn). Filters and PATCH are decided in Rust
(`idp.scim_filter`, `idp.scim_patch`; the `userName eq` filter matches the stored userName, case-insensitively); this module maps rows to and from the stored view. After a group changes,
mapped workspace memberships are recomputed (`idp_store.recompute_*`: only `mapping:` rows are ever touched).

Every request is one transaction. A write that moved the auth epoch waits for the proxy replicas to acknowledge it
before answering (identity.wait_for_ack), so a disabled user's token is refused on the next request everywhere.
Failed bearer attempts are counted per client address (catalog.FailureLimiter, the proxy's limits): a blocked address
gets 429, every failure writes a `scim_auth_failed` audit row (never the token). Group members must be users the
provider itself provisioned. Errors are RFC 7644 bodies with fixed messages (no driver text); secrets are never
logged or echoed."""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response

from context_compiler import catalog, idp, idp_store
from context_compiler.dashboard.security import client_ip
from context_compiler.catalog_store import _bump
from context_compiler import workspace_store as ws_store

logger = logging.getLogger("context_compiler.scim_api")

SCIM_MEDIA = "application/scim+json"
USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
ERROR_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:Error"
PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
CONFIG_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"
RESOURCE_TYPE_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:ResourceType"
SCHEMA_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Schema"

MAX_BODY = 1024 * 1024
DEFAULT_COUNT = 100
MAX_COUNT = 200
MAX_START = 10 ** 9
USER_ID = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
GROUP_ID = re.compile(r"^grp_[0-9a-f]{16}$")
_BEARER = re.compile(r"^\s*bearer\s+(\S+)\s*$", re.IGNORECASE)
_USER_FILTER = {"id": "p.principal_id", "userName": "a.user_name", "externalId": "p.external_id",
                "displayName": "p.display_name"}
_GROUP_FILTER = {"id": "p.principal_id", "externalId": "p.external_id", "displayName": "p.display_name"}


class ScimError(Exception):
    """A request refused with this status, RFC 7644 `scimType` (or None) and a fixed detail (rolled back)."""

    def __init__(self, status: int, detail: str, scim_type: Optional[str] = None):
        super().__init__(detail)
        self.status, self.detail, self.scim_type = status, detail, scim_type


def error_body(status: int, detail: str, scim_type: Optional[str] = None) -> dict:
    out: dict = {"schemas": [ERROR_SCHEMA], "status": str(status)}
    if scim_type:
        out["scimType"] = scim_type
    out["detail"] = detail
    return out


def _response(status: int, body: Any = None, headers: Optional[dict] = None) -> Response:
    if status == 204 or body is None:
        return Response(status_code=status, headers=headers)
    return Response(content=json.dumps(body), status_code=status, media_type=SCIM_MEDIA, headers=headers)


def _error(e: ScimError, headers: Optional[dict] = None) -> Response:
    return _response(e.status, error_body(e.status, e.detail, e.scim_type), headers)


def _iso(v: Any) -> Optional[str]:
    return v.isoformat() if v is not None else None


# --- discovery (static) ----------------------------------------------------------------------------------------------

def _listing(resources: list) -> dict:
    return {"schemas": [LIST_SCHEMA], "totalResults": len(resources), "startIndex": 1,
            "itemsPerPage": len(resources), "Resources": resources}


SERVICE_PROVIDER_CONFIG = {
    "schemas": [CONFIG_SCHEMA],
    "patch": {"supported": True},
    "bulk": {"supported": False, "maxOperations": 0, "maxPayloadSize": 0},
    "filter": {"supported": True, "maxResults": MAX_COUNT},
    "changePassword": {"supported": False},
    "sort": {"supported": False},
    "etag": {"supported": False},
    "authenticationSchemes": [{"type": "oauthbearertoken", "name": "Bearer token",
                               "description": "Authentication with the SCIM bearer token",
                               "specUri": "https://www.rfc-editor.org/info/rfc6750", "primary": True}],
    "meta": {"resourceType": "ServiceProviderConfig", "location": "/scim/v2/ServiceProviderConfig"},
}
RESOURCE_TYPES = [
    {"schemas": [RESOURCE_TYPE_SCHEMA], "id": "User", "name": "User", "endpoint": "/Users", "schema": USER_SCHEMA,
     "description": "User account", "meta": {"resourceType": "ResourceType", "location": "/scim/v2/ResourceTypes/User"}},
    {"schemas": [RESOURCE_TYPE_SCHEMA], "id": "Group", "name": "Group", "endpoint": "/Groups", "schema": GROUP_SCHEMA,
     "description": "Group", "meta": {"resourceType": "ResourceType", "location": "/scim/v2/ResourceTypes/Group"}},
]


def _attr(name: str, typ: str = "string", **kw: Any) -> dict:
    return {"name": name, "type": typ, "multiValued": False, "required": False, "mutability": "readWrite",
            "returned": "default", "uniqueness": "none", **kw}


SCHEMAS = [
    {"schemas": [SCHEMA_SCHEMA], "id": USER_SCHEMA, "name": "User", "description": "User account",
     "attributes": [_attr("userName", required=True, mutability="immutable", uniqueness="server"),
                    _attr("externalId", mutability="immutable"), _attr("displayName"),
                    _attr("active", "boolean")],
     "meta": {"resourceType": "Schema", "location": "/scim/v2/Schemas/" + USER_SCHEMA}},
    {"schemas": [SCHEMA_SCHEMA], "id": GROUP_SCHEMA, "name": "Group", "description": "Group",
     "attributes": [_attr("displayName", required=True, uniqueness="server"), _attr("externalId"),
                    _attr("members", "complex", multiValued=True)],
     "meta": {"resourceType": "Schema", "location": "/scim/v2/Schemas/" + GROUP_SCHEMA}},
]


# --- body and query parsing ------------------------------------------------------------------------------------------

def _parse_body(raw: bytes) -> dict:
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        raise ScimError(400, "The request body is not valid JSON", "invalidSyntax") from None
    if not isinstance(body, dict):
        raise ScimError(400, "The request body must be a JSON object", "invalidSyntax")
    return body


def _int_param(request: Request, name: str, default: int) -> int:
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        raise ScimError(400, f"{name} must be an integer", "invalidValue") from None


def _paging(request: Request) -> tuple:
    start = min(MAX_START, max(1, _int_param(request, "startIndex", 1)))
    count = min(MAX_COUNT, max(0, _int_param(request, "count", DEFAULT_COUNT)))
    return start, count


def _clauses(request: Request, allowed: dict) -> list:
    """The filter's `(column, attr, value)` triples; no filter is no clause; anything else `invalidFilter`."""
    raw = request.query_params.get("filter")
    if raw is None or not raw.strip():
        return []
    out = idp.scim_filter(raw)
    if "clauses" not in out:
        raise ScimError(400, "The filter is not supported", "invalidFilter")
    triples = []
    for c in out["clauses"]:
        attr, value = c.get("attr"), c.get("value")
        if attr not in allowed or not isinstance(value, str):
            raise ScimError(400, "The filter is not supported", "invalidFilter")
        triples.append((allowed[attr], attr, value))
    return triples


def _where(kind: str, provider: str, triples: list) -> tuple:
    sql, params = ["p.kind = %s", "p.source = %s"], [kind, provider]
    for col, attr, value in triples:
        if attr == "userName":  # SCIM userName is case-insensitive
            sql.append(f"lower({col}) = lower(%s)")
        else:
            sql.append(f"{col} = %s")
        params.append(value)
    return " AND ".join(sql), params


def _patch_ops(body: dict) -> list:
    schemas = body.get("schemas")
    if not isinstance(schemas, list) or not any(isinstance(x, str) and x.lower() == PATCH_SCHEMA.lower()
                                                for x in schemas):
        raise ScimError(400, "A PATCH body must carry the PatchOp schema", "invalidSyntax")
    ops = body.get("Operations", body.get("operations"))
    if not isinstance(ops, list) or not ops:
        raise ScimError(400, "A PATCH body needs a non-empty Operations list", "invalidSyntax")
    return ops


def _patch(resource: str, current: dict, ops: list) -> dict:
    out = idp.scim_patch(resource, current, ops)
    code = out.get("error")
    if code is None:
        return out
    if code == "unsupported_path":
        raise ScimError(400, "The patch path is not supported", "invalidPath")
    if code in ("invalid_patch", "invalid_request"):
        raise ScimError(400, "The patch operation is not valid", "invalidSyntax")
    raise ScimError(503, "The identity core is not available")


# --- rows <-> resources ----------------------------------------------------------------------------------------------

def _provider(conn: Any) -> str:
    return idp_store.get_settings(conn)["provider_name"]


def _user_resource(row: tuple) -> dict:
    pid, display, ext, status, created, user_name, email = row
    out: dict = {"schemas": [USER_SCHEMA], "id": pid}
    if ext:
        out["externalId"] = ext
    out.update({"userName": user_name or pid, "displayName": display, "active": status == "active"})
    if email:
        out["emails"] = [{"value": email, "type": "work", "primary": True}]
    out["meta"] = {"resourceType": "User", "created": _iso(created), "lastModified": _iso(created),
                   "location": "/scim/v2/Users/" + pid}
    return out


def _group_resource(conn: Any, row: tuple, members: bool = True) -> dict:
    gid, display, ext, _status, created = row[:5]
    out: dict = {"schemas": [GROUP_SCHEMA], "id": gid}
    if ext:
        out["externalId"] = ext
    out["displayName"] = display
    if members:
        out["members"] = [{"value": m, "display": d, "type": "User", "$ref": "/scim/v2/Users/" + m}
                          for m, d in conn.execute(
                              """SELECT gm.member_id, p.display_name FROM cc_group_members gm
                                 JOIN cc_principals p ON p.principal_id = gm.member_id
                                 WHERE gm.group_id = %s ORDER BY gm.member_id""", (gid,)).fetchall()]
    out["meta"] = {"resourceType": "Group", "created": _iso(created), "lastModified": _iso(created),
                   "location": "/scim/v2/Groups/" + gid}
    return out


_COLS = "p.principal_id, p.display_name, p.external_id, p.status, p.created_at, a.user_name, a.email"
_FROM = "cc_principals p LEFT JOIN cc_idp_user_attrs a ON a.principal_id = p.principal_id"


def _load(conn: Any, kind: str, provider: str, pid: str, lock: bool = False) -> tuple:
    row = conn.execute(f"SELECT {_COLS} FROM {_FROM} WHERE p.principal_id = %s AND p.kind = %s AND p.source = %s"
                       + (" FOR UPDATE OF p" if lock else ""), (pid, kind, provider)).fetchone()
    if row is None:
        raise ScimError(404, "Resource not found")
    return row


def _external_taken(conn: Any, provider: str, ext: str) -> bool:
    return conn.execute("SELECT 1 FROM cc_principals WHERE source = %s AND external_id = %s",
                        (provider, ext)).fetchone() is not None


def _text(body: dict, key: str, required: bool = False, limit: int = 255) -> Optional[str]:
    v = body.get(key)
    if v is None:
        if required:
            raise ScimError(400, f"{key} is required", "invalidValue")
        return None
    if not isinstance(v, str) or not v.strip() or len(v) > limit:
        raise ScimError(400, f"{key} must be a non-empty string of at most {limit} characters", "invalidValue")
    return v


def _active(body: dict) -> Optional[bool]:
    v = body.get("active")
    if v is None:
        return None
    if not isinstance(v, bool):
        raise ScimError(400, "active must be true or false", "invalidValue")
    return v


def _store_error(e: ws_store.WorkspaceWriteError) -> ScimError:
    msg = str(e)
    if "identity core" in msg or "not ready" in msg:
        return ScimError(503, "The identity service is not available")
    return ScimError(400, msg, "invalidValue")


# --- users -----------------------------------------------------------------------------------------------------------

def _email_of(body: dict) -> Optional[str]:
    """The primary (else the first work, else the first) email value of a User body; None when it has none."""
    emails = body.get("emails")
    if not isinstance(emails, list):
        return None
    items = [e for e in emails if isinstance(e, dict) and isinstance(e.get("value"), str) and e["value"].strip()]
    pick = (next((e for e in items if e.get("primary") is True), None)
            or next((e for e in items if e.get("type") == "work"), None) or (items[0] if items else None))
    return pick["value"][:320] if pick else None


def _user_view(row: tuple) -> dict:
    pid, display, ext, status, _created, user_name, email = row
    return {"userName": user_name or pid, "externalId": ext, "displayName": display, "email": email,
            "active": status == "active"}


def _apply_user(conn: Any, row: tuple, nxt: dict) -> Optional[bool]:
    """Write the next stored view of a user. `externalId` may only be repeated; a new userName or email is stored
    (the principal id never changes). Returns the new `active` when it changed, else None."""
    pid, display, ext = row[0], row[1], row[2]
    name = nxt.get("userName")
    if not isinstance(name, str) or not name.strip() or len(name) > 255:
        raise ScimError(400, "userName must be 1-255 characters", "invalidValue")
    if (nxt.get("externalId") or None) != (ext or None):
        raise ScimError(400, "externalId cannot be changed", "mutability")
    shown = nxt.get("displayName") or pid
    if not isinstance(shown, str) or len(shown) > 128:
        raise ScimError(400, "displayName must be at most 128 characters", "invalidValue")
    if shown != display:
        conn.execute("UPDATE cc_principals SET display_name = %s WHERE principal_id = %s", (shown, pid))
    want = bool(nxt.get("active"))
    flipped = None
    if want != (row[3] == "active"):
        idp_store.set_principal_active(conn, pid, want, "scim")
        flipped = want
    email = nxt.get("email") or None
    try:
        if name != (row[5] or pid) or (email and email != row[6]):
            idp_store.set_user_attrs(conn, pid, name, email)
        if not email and row[6]:
            idp_store.clear_user_email(conn, pid)
    except ws_store.WorkspaceWriteError as e:
        raise _store_error(e) from None
    return flipped


def _users_list(conn: Any, request: Request, _body: Any, _id: Any) -> dict:
    provider = _provider(conn)
    triples = _clauses(request, _USER_FILTER)
    start, count = _paging(request)
    where, params = _where("user", provider, triples)
    total = conn.execute(f"SELECT COUNT(*) FROM {_FROM} WHERE {where}", params).fetchone()[0]
    rows = conn.execute(f"SELECT {_COLS} FROM {_FROM} WHERE {where} ORDER BY p.created_at, p.principal_id "
                        f"LIMIT %s OFFSET %s", (*params, count, start - 1)).fetchall() if count else []
    res = [_user_resource(r) for r in rows]
    return {"body": {"schemas": [LIST_SCHEMA], "totalResults": total, "startIndex": start,
                     "itemsPerPage": len(res), "Resources": res}}


def _users_create(conn: Any, request: Request, body: dict, _id: Any) -> dict:
    provider = _provider(conn)
    name = _text(body, "userName", required=True)  # up to 255 characters, any characters (an Entra UPN)
    ext = _text(body, "externalId", required=True)
    active = _active(body)
    display = _text(body, "displayName", limit=128)
    if display is None and isinstance(body.get("name"), dict):
        formatted = body["name"].get("formatted")
        display = formatted[:128] if isinstance(formatted, str) and formatted.strip() else None
    if _external_taken(conn, provider, ext):
        raise ScimError(409, "A resource with this externalId exists", "uniqueness")
    try:
        users = getattr(request.app.state, "users", None)  # this runs in the threadpool, off the event loop
        pid = idp_store.upsert_idp_user(conn, provider, ext, name, display or name, _email_of(body),
                                        True if active is None else active,
                                        taken=(lambda n: users.get_user(n) is not None) if users is not None else None)
    except ws_store.WorkspaceWriteError as e:
        raise _store_error(e) from None
    res = _user_resource(_load(conn, "user", provider, pid))
    return {"status": 201, "body": res, "headers": {"Location": res["meta"]["location"]},
            "audit": ("scim.user.create", pid, "")}


def _users_get(conn: Any, request: Request, _body: Any, uid: str) -> dict:
    return {"body": _user_resource(_load(conn, "user", _provider(conn), uid))}


def _users_patch(conn: Any, request: Request, body: dict, uid: str) -> dict:
    provider = _provider(conn)
    row = _load(conn, "user", provider, uid, lock=True)
    out = _patch("User", _user_view(row), _patch_ops(body))
    flipped = _apply_user(conn, row, out["next"])
    return {"body": _user_resource(_load(conn, "user", provider, uid)), "audit": ("scim.user.patch", uid, ""),
            "user_active": None if flipped is None else (uid, flipped)}


def _users_put(conn: Any, request: Request, body: dict, uid: str) -> dict:
    provider = _provider(conn)
    row = _load(conn, "user", provider, uid, lock=True)
    nxt = _user_view(row)
    nxt["userName"] = _text(body, "userName", required=True)
    if "externalId" in body:
        nxt["externalId"] = _text(body, "externalId")
    if "displayName" in body:
        nxt["displayName"] = _text(body, "displayName", limit=128)
    if "emails" in body:
        nxt["email"] = _email_of(body)
    active = _active(body)
    if active is not None:
        nxt["active"] = active
    flipped = _apply_user(conn, row, nxt)
    return {"body": _user_resource(_load(conn, "user", provider, uid)), "audit": ("scim.user.put", uid, ""),
            "user_active": None if flipped is None else (uid, flipped)}


def _users_delete(conn: Any, request: Request, _body: Any, uid: str) -> dict:
    provider = _provider(conn)
    _load(conn, "user", provider, uid, lock=True)
    idp_store.set_principal_active(conn, uid, False, "scim")  # never a row delete
    return {"status": 204, "audit": ("scim.user.disable", uid, ""), "user_active": (uid, False)}


# --- groups ----------------------------------------------------------------------------------------------------------

def _member_ids(conn: Any, gid: str) -> list:
    return [m for (m,) in conn.execute("SELECT member_id FROM cc_group_members WHERE group_id = %s ORDER BY member_id",
                                       (gid,)).fetchall()]


def _group_name(conn: Any, name: str, except_id: Optional[str] = None) -> str:
    try:
        clean = ws_store._name(name)
    except ws_store.WorkspaceWriteError as e:
        raise _store_error(e) from None
    if ws_store._group_name_taken(conn, clean, except_id):
        raise ScimError(409, "A group with this displayName exists", "uniqueness")
    return clean


def _require_scim_users(conn: Any, provider: str, members: list) -> None:
    """Every member must be a user the provider itself provisioned (not a local account, service principal, group
    or another provider's user)."""
    for m in members:
        if conn.execute("SELECT 1 FROM cc_principals WHERE principal_id = %s AND kind = 'user' AND source = %s",
                        (m, provider)).fetchone() is None:
            raise ScimError(400, "members must be users provisioned by the identity provider", "invalidValue")


def _member_values(conn: Any, provider: str, value: Any) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ScimError(400, "members must be a list", "invalidValue")
    out = []
    for m in value:
        v = m.get("value") if isinstance(m, dict) else None
        if not isinstance(v, str) or not v.strip():
            raise ScimError(400, "each member needs a value", "invalidValue")
        out.append(v)
    _require_scim_users(conn, provider, out)
    return out


def _change_members(conn: Any, provider: str, gid: str, added: list, removed: list) -> dict:
    """Apply the member changes and bring the mapped memberships of everyone affected in line with the groups:
    `{principal_id: org role}` of everyone recomputed."""
    _require_scim_users(conn, provider, added)
    roles: dict = {}
    try:
        for m in added:
            ws_store.add_group_member(conn, gid, m, "scim")
        for m in removed:
            ws_store.remove_group_member(conn, gid, m, "scim")
        for m in removed:
            if conn.execute("SELECT 1 FROM cc_principals WHERE principal_id = %s", (m,)).fetchone():
                roles[m] = idp_store.recompute_principal(conn, m)["role"]
        roles.update(idp_store.recompute_group(conn, gid))
        return roles
    except ws_store.WorkspaceWriteError as e:
        raise (ScimError(400, "unknown member", "invalidValue") if str(e) in ("unknown principal", "unknown group")
               else ScimError(400, "A group cannot contain a group", "invalidValue")
               if "group cannot contain" in str(e) else _store_error(e)) from None


def _apply_group(conn: Any, provider: str, row: tuple, nxt_name: Optional[str], added: list,
                 removed: list) -> dict:
    gid, display = row[0], row[1]
    if nxt_name is not None and nxt_name != display:
        conn.execute("UPDATE cc_principals SET display_name = %s WHERE principal_id = %s AND kind = 'group'",
                     (_group_name(conn, nxt_name, gid), gid))
        _bump(conn)
    return _change_members(conn, provider, gid, added, removed)


def _groups_list(conn: Any, request: Request, _body: Any, _id: Any) -> dict:
    provider = _provider(conn)
    triples = _clauses(request, _GROUP_FILTER)
    start, count = _paging(request)
    members = "members" not in {x.strip().lower() for x in request.query_params.get("excludedAttributes", "").split(",")}
    where, params = _where("group", provider, triples)
    total = conn.execute(f"SELECT COUNT(*) FROM {_FROM} WHERE {where}", params).fetchone()[0]
    rows = conn.execute(f"SELECT {_COLS} FROM {_FROM} WHERE {where} ORDER BY p.created_at, p.principal_id "
                        f"LIMIT %s OFFSET %s", (*params, count, start - 1)).fetchall() if count else []
    res = [_group_resource(conn, r, members) for r in rows]
    return {"body": {"schemas": [LIST_SCHEMA], "totalResults": total, "startIndex": start,
                     "itemsPerPage": len(res), "Resources": res}}


def _groups_create(conn: Any, request: Request, body: dict, _id: Any) -> dict:
    provider = _provider(conn)
    name = _group_name(conn, _text(body, "displayName", required=True, limit=128))
    ext = _text(body, "externalId")
    members = _member_values(conn, provider, body.get("members"))
    if ext is not None and _external_taken(conn, provider, ext):
        raise ScimError(409, "A resource with this externalId exists", "uniqueness")
    gid = ws_store._new_id("grp_")
    conn.execute("""INSERT INTO cc_principals (principal_id, kind, display_name, source, external_id, created_by)
                    VALUES (%s, 'group', %s, %s, %s, 'scim')""", (gid, name, provider, ext))
    _bump(conn)
    roles = _change_members(conn, provider, gid, list(dict.fromkeys(members)), [])
    res = _group_resource(conn, _load(conn, "group", provider, gid))
    return {"status": 201, "body": res, "headers": {"Location": res["meta"]["location"]},
            "audit": ("scim.group.create", gid, ""), "roles": roles}


def _groups_get(conn: Any, request: Request, _body: Any, gid: str) -> dict:
    members = "members" not in {x.strip().lower() for x in request.query_params.get("excludedAttributes", "").split(",")}
    return {"body": _group_resource(conn, _load(conn, "group", _provider(conn), gid), members)}


def _groups_patch(conn: Any, request: Request, body: dict, gid: str) -> dict:
    provider = _provider(conn)
    row = _load(conn, "group", provider, gid, lock=True)
    view = {"displayName": row[1], "members": _member_ids(conn, gid)}
    out = _patch("Group", view, _patch_ops(body))
    roles = _apply_group(conn, provider, row, out["next"].get("displayName"), out.get("added_members", []),
                         out.get("removed_members", []))
    return {"status": 204, "audit": ("scim.group.patch", gid, ""), "roles": roles}


def _groups_put(conn: Any, request: Request, body: dict, gid: str) -> dict:
    provider = _provider(conn)
    row = _load(conn, "group", provider, gid, lock=True)
    name = _text(body, "displayName", required=True, limit=128)
    if "externalId" in body and (_text(body, "externalId") or None) != (row[2] or None):
        raise ScimError(400, "externalId cannot be changed", "mutability")
    wanted = list(dict.fromkeys(_member_values(conn, provider, body.get("members"))))
    have = _member_ids(conn, gid)
    roles = _apply_group(conn, provider, row, name, [m for m in wanted if m not in have],
                         [m for m in have if m not in wanted])
    return {"body": _group_resource(conn, _load(conn, "group", provider, gid)), "audit": ("scim.group.put", gid, ""),
            "roles": roles}


def _groups_delete(conn: Any, request: Request, _body: Any, gid: str) -> dict:
    _load(conn, "group", _provider(conn), gid, lock=True)
    try:
        roles = idp_store.delete_idp_group(conn, gid, "scim")
    except ws_store.WorkspaceWriteError as e:
        raise _store_error(e) from None
    return {"status": 204, "audit": ("scim.group.delete", gid, ""), "roles": roles}


def _static(body: Any) -> Callable:
    return lambda conn, request, _body, _id: {"body": body}


# --- routes ----------------------------------------------------------------------------------------------------------

def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Callable] = None) -> None:
    from context_compiler.dashboard.access import RefusalAggregator
    app.state.scim_refusals = RefusalAggregator()
    app.state.scim_limiter = catalog.FailureLimiter()  # failed bearer attempts per client address (proxy limits)

    def mode() -> str:
        return getattr(app.state, "install_mode", "local")

    def bearer(request: Request) -> Optional[str]:
        m = _BEARER.match(request.headers.get("authorization", ""))
        return m.group(1) if m else None

    def execute(request: Request, token: Optional[str], raw: Optional[bytes], handler: Callable, ident: Any,
                write: bool) -> tuple:
        """Auth, parse and run one request in one transaction: `(Response, audit tuple or None)`."""
        from context_compiler import identity
        db = get_db()
        if db is None:
            return _error(ScimError(503, "No database")), None
        limiter = app.state.scim_limiter
        addr = client_ip(request)
        now = int(time.time())
        replicas = None
        try:
            with db._pool.connection() as conn:
                if token is None or not idp_store.scim_token_ok(conn, token):
                    conn.rollback()
                    # A valid token is always accepted (callers behind a proxy share one address); only a bad one
                    # from a blocked address is turned away without being counted again.
                    if limiter.blocked(addr, now):
                        return _error(ScimError(429, "Too many failed attempts")), None
                    limiter.fail(addr, now)
                    if limiter.blocked(addr, now):  # this failure tipped it over
                        return _error(ScimError(429, "Too many failed attempts")), None
                    return (_error(ScimError(401, "Unauthorized"), {"WWW-Authenticate": 'Bearer realm="scim"'}),
                            ("scim_auth_failed", addr, "status=401"))
                if write and getattr(db, "read_only", False):
                    conn.rollback()
                    return _error(ScimError(403, "The service is read-only")), None
                body = _parse_body(raw) if raw is not None else None
                before = ws_store.current_epoch(conn)
                out = handler(conn, request, body, ident)
                after = ws_store.current_epoch(conn)
                if out.get("user_active") and not idp_store.is_sso_account(conn, out["user_active"][0],
                                                                         out["user_active"][0]):
                    out = {**out, "user_active": None}  # a same-named account SSO did not make: left alone
                if out.get("roles"):  # only the accounts SSO made follow their groups' org role
                    out = {**out, "roles": idp_store.sso_roles(conn, out["roles"])}
                if write:
                    conn.commit()
                else:
                    conn.rollback()
        except ScimError as e:
            return _error(e), None
        except ws_store.WorkspaceWriteError as e:
            return _error(_store_error(e)), None
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("scim request failed: %s", type(e).__name__)
            return _error(ScimError(503, "The request could not be completed")), None
        if write and out.get("user_active"):
            _sync_dashboard_user(request, *out["user_active"])
        if write and out.get("roles"):  # after commit: the dashboard role follows the group change at once
            idp_store.apply_dashboard_roles(getattr(request.app.state, "users", None), out["roles"])
        if write and after != before:
            try:
                replicas = identity.wait_for_ack(db._pool.connection, after)
            except Exception as e:  # noqa: BLE001
                logger.warning("replica acknowledgement failed: %s", type(e).__name__)
                replicas = {"acked": 0, "pending": -1}
        trail = out.get("audit")
        if trail and replicas is not None:
            trail = (trail[0], trail[1], f"acked={replicas['acked']} pending={replicas['pending']}")
        from context_compiler.dashboard.access import public_base
        base = public_base(request)  # CC_DASHBOARD_PUBLIC_URL when set, else the request's base URL
        headers = dict(out.get("headers") or {})
        if "Location" in headers:
            headers["Location"] = base + headers["Location"]
        body = out.get("body")
        if getattr(request.app.state, "public_url", None) and isinstance(body, dict):
            body = _absolute_locations(body, base)
        return _response(out.get("status", 200), body, headers or None), trail

    async def serve(request: Request, handler: Callable, ident: Any = None, *, write: bool = False,
                    has_body: bool = False):
        if mode() != "shared":
            return _error(ScimError(404, "Not found"))
        token = bearer(request)
        raw: Optional[bytes] = None
        if has_body:
            buf = bytearray()
            async for chunk in request.stream():
                buf += chunk
                if len(buf) > MAX_BODY:
                    return _error(ScimError(413, "The request body is too large"))
            raw = bytes(buf)
        response, trail = await run_in_threadpool(execute, request, token, raw, handler, ident, write)
        if trail and audit is not None:
            rows = [(trail[0], trail[1], request, trail[2])]
            if trail[0] == "scim_auth_failed":  # anonymous noise: the first 5 per (peer, minute), the rest counted
                rows = app.state.scim_refusals.offer(trail[1], trail[0], "/scim/v2", request, trail[2], budget=5)
            for act, resource, req, detail in rows:
                try:
                    await audit("scim", act, resource, req, detail)
                except Exception:  # noqa: BLE001 - auditing never breaks a request
                    pass
        return response

    def valid(pattern: re.Pattern, value: str) -> bool:
        return bool(pattern.match(value or ""))

    # ── Users ──

    @app.get("/scim/v2/Users")
    async def users_list(request: Request):
        return await serve(request, _users_list)

    @app.post("/scim/v2/Users")
    async def users_create(request: Request):
        return await serve(request, _users_create, write=True, has_body=True)

    @app.get("/scim/v2/Users/{user_id}")
    async def users_get(request: Request, user_id: str):
        return await serve(request, _users_get if valid(USER_ID, user_id) else _gone, user_id)

    @app.put("/scim/v2/Users/{user_id}")
    async def users_put(request: Request, user_id: str):
        return await serve(request, _users_put if valid(USER_ID, user_id) else _gone, user_id, write=True,
                           has_body=True)

    @app.patch("/scim/v2/Users/{user_id}")
    async def users_patch(request: Request, user_id: str):
        return await serve(request, _users_patch if valid(USER_ID, user_id) else _gone, user_id, write=True,
                           has_body=True)

    @app.delete("/scim/v2/Users/{user_id}")
    async def users_delete(request: Request, user_id: str):
        return await serve(request, _users_delete if valid(USER_ID, user_id) else _gone, user_id, write=True)

    # ── Groups ──

    @app.get("/scim/v2/Groups")
    async def groups_list(request: Request):
        return await serve(request, _groups_list)

    @app.post("/scim/v2/Groups")
    async def groups_create(request: Request):
        return await serve(request, _groups_create, write=True, has_body=True)

    @app.get("/scim/v2/Groups/{group_id}")
    async def groups_get(request: Request, group_id: str):
        return await serve(request, _groups_get if valid(GROUP_ID, group_id) else _gone, group_id)

    @app.put("/scim/v2/Groups/{group_id}")
    async def groups_put(request: Request, group_id: str):
        return await serve(request, _groups_put if valid(GROUP_ID, group_id) else _gone, group_id, write=True,
                           has_body=True)

    @app.patch("/scim/v2/Groups/{group_id}")
    async def groups_patch(request: Request, group_id: str):
        return await serve(request, _groups_patch if valid(GROUP_ID, group_id) else _gone, group_id, write=True,
                           has_body=True)

    @app.delete("/scim/v2/Groups/{group_id}")
    async def groups_delete(request: Request, group_id: str):
        return await serve(request, _groups_delete if valid(GROUP_ID, group_id) else _gone, group_id, write=True)

    # ── Discovery ──

    @app.get("/scim/v2/ServiceProviderConfig")
    async def service_provider_config(request: Request):
        return await serve(request, _static(SERVICE_PROVIDER_CONFIG))

    @app.get("/scim/v2/ResourceTypes")
    async def resource_types(request: Request):
        return await serve(request, _static(_listing(RESOURCE_TYPES)))

    @app.get("/scim/v2/Schemas")
    async def schemas(request: Request):
        return await serve(request, _static(_listing(SCHEMAS)))


def _absolute_locations(body: dict, base: str) -> dict:
    """A copy of a response body whose `meta.location` (of the resource, or of each listed resource) is absolute
    under `base` (the configured public URL)."""
    def one(res: Any) -> Any:
        meta = res.get("meta") if isinstance(res, dict) else None
        if isinstance(meta, dict) and isinstance(meta.get("location"), str) and meta["location"].startswith("/"):
            return {**res, "meta": {**meta, "location": base + meta["location"]}}
        return res
    out = one(body)
    if isinstance(out.get("Resources"), list):
        out = {**out, "Resources": [one(r) for r in out["Resources"]]}
    return out


def _sync_dashboard_user(request: Request, pid: str, active: bool) -> None:
    """Belt and braces after a committed SCIM enable/disable: the dashboard account SSO made for this principal
    (`idp_store.is_sso_account`, checked in the transaction) follows; any other account is never touched. The principal's status is what access checks; this keeps the user store from disagreeing."""
    users = getattr(request.app.state, "users", None)
    try:
        if users is not None and users.get_user(pid) is not None:
            users.set_active(pid, active)
    except Exception as e:  # noqa: BLE001 - the principal is already disabled: fail closed
        logger.warning("could not update the dashboard account after SCIM: %s", type(e).__name__)


def _gone(conn: Any, request: Request, _body: Any, _id: Any) -> dict:
    """A malformed id: authenticated like any other request, then 404."""
    raise ScimError(404, "Resource not found")
