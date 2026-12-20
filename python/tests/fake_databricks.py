"""An in-memory fake of the Databricks endpoints the connector sync reads (tests only).

It is the injectable `http(method, url, headers, body, timeout) -> (status, body_bytes)` client of
`connector_sync`, serving from a model the test builds:

- `POST /oidc/v1/token` (OAuth M2M: Basic client id + secret, `grant_type=client_credentials&scope=all-apis`);
- SCIM `GET /api/2.0/preview/scim/v2/{Users,Groups,ServicePrincipals}` (`startIndex`/`count`, `totalResults`);
- Unity Catalog `GET /api/2.1/unity-catalog/{catalogs,schemas,tables,volumes,functions,models}` (`max_results`,
  `page_token` / `next_page_token`), `GET .../permissions/{type}/{full_name}` and
  `GET .../entity-tag-assignments/{catalogs|schemas|tables|volumes}/{full_name}/tags` (paged too).

Response shapes follow Databricks' documented ones. Every API call needs a bearer token the fake issued. Pages hold
`page_size` items (small, so tests page). `fail(...)` makes chosen requests answer an HTTP status, time out or
return malformed JSON. `requests` records every call as (method, path, query) so tests can check the sync is
read-only."""
from __future__ import annotations

import base64
import json
import secrets
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlsplit

SCIM = "/api/2.0/preview/scim/v2/"
UC = "/api/2.1/unity-catalog/"
#: The permissions API type for each securable type (a view is a table, a registered model a function).
PERMISSION_TYPE = {"catalog": "catalog", "schema": "schema", "table": "table", "view": "table", "volume": "volume",
                   "function": "function", "registered_model": "function"}
TAG_TYPE = {"catalog": "catalogs", "schema": "schemas", "table": "tables", "view": "tables", "volume": "volumes"}
LIST_KEY = {"catalogs": "catalogs", "schemas": "schemas", "tables": "tables", "volumes": "volumes",
            "functions": "functions", "models": "registered_models"}
LEAF_LIST = {"table": "tables", "view": "tables", "volume": "volumes", "function": "functions",
             "registered_model": "models"}


class FakeDatabricks:
    def __init__(self, host: str, client_id: str, client_secret: str, page_size: int = 2, token_ttl: int = 3600):
        self.host = host.rstrip("/")
        self.client_id, self.client_secret = client_id, client_secret
        self.page_size, self.token_ttl = page_size, token_ttl
        self.users: list = []
        self.groups: list = []
        self.service_principals: list = []
        #: full_name -> {"type", "owner", "comment"} (a table and a volume may share a full name: keyed with type)
        self.securables: dict = {}
        self.grants: dict = {}   # (type, full_name) -> {principal: [privileges]}
        self.tags: dict = {}     # (type, full_name) -> {key: value}
        self.tokens: set = set()  # the tokens valid now
        self.issued: list = []    # every token ever issued
        self.tokens_issued = 0
        self.requests: list = []
        self._failures: list = []
        #: called as on_request(method, path) before each request is answered (tests advance clocks, look at the db)
        self.on_request = None
        #: what the token endpoint answers a wrong client id or secret: (status, OAuth error code or None)
        self.bad_client: tuple = (401, "invalid_client")

    # --- the model -----------------------------------------------------------------------------------------------
    def add_user(self, user_name: str, external_id: Optional[str] = None, active: bool = True) -> None:
        u = {"id": secrets.token_hex(4), "userName": user_name, "active": active}
        if external_id is not None:
            u["externalId"] = external_id
        self.users.append(u)

    def add_group(self, display_name: str, external_id: Optional[str] = None) -> None:
        g = {"id": secrets.token_hex(4), "displayName": display_name}
        if external_id is not None:
            g["externalId"] = external_id
        self.groups.append(g)

    def add_service_principal(self, application_id: str, display_name: str = "", active: bool = True) -> None:
        self.service_principals.append({"id": secrets.token_hex(4), "applicationId": application_id,
                                        "displayName": display_name or application_id, "active": active})

    def add(self, typ: str, full_name: str, owner: str = "", comment: Optional[str] = None) -> None:
        """A securable: catalog, schema, table, view, volume, function or registered_model."""
        self.securables[(typ, full_name)] = {"owner": owner, "comment": comment}

    def drop(self, typ: str, full_name: str) -> None:
        self.securables.pop((typ, full_name), None)
        self.grants.pop((typ, full_name), None)
        self.tags.pop((typ, full_name), None)

    def grant(self, typ: str, full_name: str, principal: str, *privileges: str) -> None:
        held = self.grants.setdefault((typ, full_name), {}).setdefault(principal, [])
        held.extend(p for p in privileges if p not in held)

    def revoke(self, typ: str, full_name: str, principal: str, *privileges: str) -> None:
        held = self.grants.get((typ, full_name), {})
        if principal in held:
            held[principal] = [p for p in held[principal] if p not in privileges] if privileges else []
            if not held[principal]:
                del held[principal]

    def tag(self, typ: str, full_name: str, key: str, value: str = "") -> None:
        self.tags.setdefault((typ, full_name), {})[key] = value

    def fail(self, path_part: str, status: Any = 503, page: Optional[int] = None, times: Optional[int] = None) -> None:
        """Make requests whose path contains `path_part` (and, with `page`, ask for that 1-based page) answer
        `status`: an HTTP status code, "timeout" (raises TimeoutError) or "garbage" (200 with malformed JSON).
        `times` limits how often (None: always)."""
        self._failures.append({"part": path_part, "status": status, "page": page, "times": times})

    def clear_failures(self) -> None:
        self._failures = []

    # --- the client ----------------------------------------------------------------------------------------------
    def __call__(self, method: str, url: str, headers: Optional[dict] = None, body: Optional[bytes] = None,
                 timeout: float = 10.0) -> tuple:
        parts = urlsplit(url)
        assert f"{parts.scheme}://{parts.netloc}" == self.host, "request to another host"
        path, query = parts.path, {k: v[0] for k, v in parse_qs(parts.query).items()}
        self.requests.append((method, path, query))
        headers = {k.lower(): v for k, v in (headers or {}).items()}
        page = self._page(path, query)
        if self.on_request is not None:
            self.on_request(method, path)
        for f in self._failures:
            if f["part"] in path and (f["page"] is None or f["page"] == page) and f["times"] != 0:
                if f["times"] is not None:
                    f["times"] -= 1
                if f["status"] == "timeout":
                    raise TimeoutError("timed out")
                if f["status"] == "garbage":
                    return 200, b"{not json"
                return int(f["status"]), json.dumps({"error_code": "TEMPORARILY_UNAVAILABLE"}).encode()
        if path == "/oidc/v1/token":
            return self._token(method, headers, body)
        if method != "GET":
            return 405, b'{"error_code": "METHOD_NOT_ALLOWED"}'
        auth = headers.get("authorization", "")
        if not auth.startswith("Bearer ") or auth[7:] not in self.tokens:
            return 401, b'{"error_code": "UNAUTHENTICATED"}'
        if path.startswith(SCIM):
            return self._scim(path[len(SCIM):], query)
        if path.startswith(UC):
            return self._uc(path[len(UC):], query)
        return 404, b'{"error_code": "ENDPOINT_NOT_FOUND"}'

    def _page(self, path: str, query: dict) -> int:
        if path.startswith(SCIM):
            count = min(self.page_size, max(1, int(query.get("count", self.page_size))))
            return (int(query.get("startIndex", 1)) - 1) // count + 1
        token = query.get("page_token")
        return 1 if not token else int(token) // self.page_size + 1

    def _token(self, method: str, headers: dict, body: Optional[bytes]) -> tuple:
        if method != "POST":
            return 405, b"{}"
        want = "Basic " + base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        if headers.get("authorization") != want:
            status, error = self.bad_client
            return status, json.dumps({"error": error} if error else {}).encode()
        form = {k: v[0] for k, v in parse_qs((body or b"").decode()).items()}
        if form != {"grant_type": "client_credentials", "scope": "all-apis"}:
            return 400, b'{"error": "invalid_request"}'
        token = "dbx-token-" + secrets.token_hex(12)
        self.tokens.add(token)
        self.issued.append(token)
        self.tokens_issued += 1
        return 200, json.dumps({"access_token": token, "token_type": "Bearer",
                                "expires_in": self.token_ttl}).encode()

    def _scim(self, what: str, query: dict) -> tuple:
        rows = {"Users": self.users, "Groups": self.groups, "ServicePrincipals": self.service_principals}.get(what)
        if rows is None:
            return 404, b"{}"
        start = max(1, int(query.get("startIndex", 1)))
        count = min(self.page_size, max(1, int(query.get("count", self.page_size))))
        chunk = rows[start - 1:start - 1 + count]
        return 200, json.dumps({"schemas": ["urn:ietf:params:scim:api:messages:2.0:ListResponse"],
                                "totalResults": len(rows), "startIndex": start, "itemsPerPage": len(chunk),
                                "Resources": chunk}).encode()

    def _paged(self, key: str, items: list, query: dict) -> tuple:
        off = int(query.get("page_token") or 0)
        size = min(self.page_size, int(query.get("max_results", self.page_size)) or self.page_size)
        out: dict = {key: items[off:off + size]}
        if off + size < len(items):
            out["next_page_token"] = str(off + size)
        return 200, json.dumps(out).encode()

    def _info(self, typ: str, full: str) -> dict:
        s = self.securables[(typ, full)]
        parts = full.split(".")
        d: dict = {"name": parts[-1], "full_name": full, "owner": s["owner"]}
        if s["comment"] is not None:
            d["comment"] = s["comment"]
        if len(parts) >= 2:
            d["catalog_name"] = parts[0]
        if len(parts) == 3:
            d["schema_name"] = parts[1]
        if typ in ("table", "view"):
            d["table_type"] = "VIEW" if typ == "view" else "MANAGED"
        if typ == "volume":
            d["volume_type"] = "MANAGED"
        return d

    def _uc(self, rest: str, query: dict) -> tuple:
        if rest.startswith("permissions/"):
            typ, _, full = rest[len("permissions/"):].partition("/")
            full = unquote(full)
            hits = [k for k in self.securables if k[1] == full and PERMISSION_TYPE[k[0]] == typ]
            if len(hits) != 1:
                return 404, b'{"error_code": "NOT_FOUND"}'
            held = self.grants.get(hits[0], {})
            return self._paged("privilege_assignments", [
                {"principal": p, "privileges": list(v)} for p, v in sorted(held.items())], query)
        if rest.startswith("entity-tag-assignments/"):
            etype, _, tail = rest[len("entity-tag-assignments/"):].partition("/")
            if not tail.endswith("/tags"):
                return 404, b"{}"
            full = unquote(tail[:-len("/tags")])
            hits = [k for k in self.securables if k[1] == full and TAG_TYPE.get(k[0]) == etype]
            if len(hits) != 1:
                return 404, b'{"error_code": "NOT_FOUND"}'
            items = [{"entity_type": etype, "entity_name": full, "tag_key": k, **({"tag_value": v} if v else {})}
                     for k, v in sorted(self.tags.get(hits[0], {}).items())]
            return self._paged("tag_assignments", items, query)
        if rest not in LIST_KEY:
            return 404, b'{"error_code": "ENDPOINT_NOT_FOUND"}'
        cat, sch = query.get("catalog_name"), query.get("schema_name")
        if rest == "catalogs":
            keys = [k for k in self.securables if k[0] == "catalog"]
        elif rest == "schemas":
            if not cat:
                return 400, b"{}"
            keys = [k for k in self.securables if k[0] == "schema" and k[1].split(".")[0] == cat]
        else:
            if not (cat and sch):
                return 400, b"{}"
            keys = [k for k in self.securables if k[0] != "catalog" and k[0] != "schema"
                    and LEAF_LIST[k[0]] == rest and k[1].split(".")[:2] == [cat, sch]]
        items = [self._info(t, f) for t, f in sorted(keys, key=lambda k: k[1])]
        return self._paged(LIST_KEY[rest], items, query)
