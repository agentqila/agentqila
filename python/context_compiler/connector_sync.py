"""C3 R3: one sync of a Databricks connector (spec 2026-10-21-c3-r3-databricks-mirror, section 4).

`sync(db, connector_id)` takes a session advisory lock on the connector (`pg_try_advisory_lock`, released in a
`finally`; held elsewhere: `{"outcome": "busy"}`), then, outside any database transaction, takes an OAuth
machine-to-machine token (`POST {host}/oidc/v1/token`, cached until 60 s before it expires) and reads SCIM users,
groups and service principals and every Unity Catalog catalog, schema, table, view, volume, function and registered
model with its permissions and (for catalogs, schemas, tables, views and volumes) its tags, all paged. Then one short
transaction: Rust decides (`idp.uc_translate_grants`, `idp.mirror_diff`), `connector_store.apply_diff` writes the
answer, the unmatched list is replaced, the run recorded and the status set.

Read-only toward Databricks: GET requests to SCIM and Unity Catalog plus the token POST; no table data, no SQL.

Identity: a Databricks principal (a user by `userName`, a group by `displayName`, a service principal by
`applicationId`) matches only the one AQ principal whose `external_id` is its SCIM `externalId` (a service principal:
its `applicationId`), whose `source` is the configured identity provider (`cc_idp_settings.provider_name` of the
connector catalog's organization), of the same kind and active; never by name or email. Anything else is unmatched
(no grant, listed with a reason): `inactive` (SCIM `active` is not true for a user or service principal),
`no_external_id`, `ambiguous` (one name of two kinds, or one external id on two Databricks principals of a kind, or
two AQ principals), `no_cc_principal`, `other_source`, `kind_mismatch`, `disabled`, `not_in_scim`.

Fail closed: any HTTP error, timeout (HTTP_TIMEOUT_S per call, in total, not only per socket read), redirect,
malformed answer, a whole-sync budget exceeded (MAX_SECURABLES listed securables, MAX_PRINCIPALS SCIM resources,
MAX_REQUESTS requests, MAX_HELD privilege assignments and tag rows, the connector's `sync_deadline_s` of wall clock),
a core that cannot decide, or any unexpected exception (`internal`) writes no mirrored row; the connector becomes
`stale` (`error` when the token endpoint rejects the client or the secret reference does not resolve) and the run is
recorded with the error code. Two things do not fail the sync and are counted on the run instead: a securable that
cannot become a AQ node (a name AQ cannot hold, two securables with one full name) is left out (leaving one out can only hide access), and a 404 from the tag-assignments endpoint means
that securable's tags are unavailable (`tags_unavailable`: no labels on it).

The client secret and access tokens are never logged, stored, returned or put in an exception."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from context_compiler.outbound_url import pinned_opener
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Optional
from urllib.parse import quote, urlencode

from context_compiler import catalog_store as cs
from context_compiler import connector_store as cn
from context_compiler import idp

logger = logging.getLogger(__name__)

#: The longest one HTTP call may take, in total (connect, wait and read).
HTTP_TIMEOUT_S = 10.0
#: Unity Catalog `max_results` and SCIM `count` per page.
PAGE_SIZE = 1000
#: Catalogs, schemas and leaf securables one sync reads at most (more: `too_large`, nothing written).
MAX_SECURABLES = 100_000
#: SCIM users, groups and service principals one sync reads at most (more: `too_large`).
MAX_PRINCIPALS = 100_000
#: HTTP requests one sync makes at most (more: `too_large`).
MAX_REQUESTS = 250_000
#: Privilege assignments and tag rows one sync holds at most (more: `too_large`).
MAX_HELD = 2_000_000
#: The wall-clock limit of one sync is the connector's `sync_deadline_s` (default 1800), never more than this.
MAX_DEADLINE_S = 7200
MAX_RESPONSE = 16 * 1024 * 1024
#: How much of an error response (4xx/5xx) is read: enough for an OAuth error code, never logged or stored.
MAX_ERROR_BODY = 4096
#: A cached token is used until this many seconds before it expires.
TOKEN_MARGIN_S = 60
TRY_LOCK_SQL = "SELECT pg_try_advisory_lock(hashtext('cc_connector_sync'), hashtext(%s))"
UNLOCK_SQL = "SELECT pg_advisory_unlock(hashtext('cc_connector_sync'), hashtext(%s))"

SCIM = "/api/2.0/preview/scim/v2/"
UC = "/api/2.1/unity-catalog/"
#: Leaf list endpoint, its answer key, and the source type of its items.
LEAF_LISTS = (("tables", "tables", "table"), ("volumes", "volumes", "volume"), ("functions", "functions", "function"),
              ("models", "registered_models", "registered_model"))
VIEW_TABLE_TYPES = ("VIEW", "MATERIALIZED_VIEW", "METRIC_VIEW")
#: The permissions API type of each source type (a view is a table, a registered model a function).
PERMISSION_TYPE = {"catalog": "catalog", "schema": "schema", "table": "table", "view": "table", "volume": "volume",
                   "function": "function", "registered_model": "function"}
#: Source types whose tags Unity Catalog's entity tag assignments return; functions and models get no labels.
TAG_ENTITY = {"catalog": "catalogs", "schema": "schemas", "table": "tables", "view": "tables", "volume": "volumes"}
#: SCIM kind -> the AQ principal kind it may match.
CC_KIND = {"user": "user", "group": "group", "service_principal": "service_principal"}
#: OAuth error codes with which a token endpoint rejects the client (status `error`, like a 401/403).
REJECTED_CLIENT = ("invalid_client", "unauthorized_client")
MODEL_LABEL = "model"
#: The label on a mirrored Unity Catalog function: it is a `dataset` asset, never an LLM tool registration.
FUNCTION_LABEL = "uc:function"
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
#: The monotonic clock budgets are measured with (tests replace it).
_clock = time.monotonic


class SyncFailure(Exception):
    """A sync that must write nothing. The message is the error code only (never a secret)."""

    def __init__(self, code: str, status: str = "stale"):
        super().__init__(code)
        self.code, self.status = code, status


# --- HTTP -----------------------------------------------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an error: following it would send the bearer token to wherever it points."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = pinned_opener(follow_redirects=False)  # F-08: connect-time validation and pin


def urllib_http(method: str, url: str, headers: Optional[dict] = None, body: Optional[bytes] = None,
                timeout: float = HTTP_TIMEOUT_S) -> tuple:
    """The default client: `(status, body)`; raises TimeoutError past `timeout` in total (`timeout` is also the socket
    timeout, so it bounds connecting and the headers; the body is read in chunks against the deadline) and on a
    network failure. Redirects are not followed (the 3xx is the answer). Of an error response (4xx/5xx) at most
    MAX_ERROR_BODY bytes are read (for an OAuth error code), then it is closed."""
    end = time.monotonic() + timeout
    req = urllib.request.Request(url, data=body, headers=dict(headers or {}), method=method)
    try:
        with _OPENER.open(req, timeout=timeout) as r:  # noqa: S310 - the host is a validated https URL
            chunks, size = [], 0
            while size <= MAX_RESPONSE:
                if time.monotonic() > end:
                    raise TimeoutError("read past the deadline")
                chunk = r.read(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
            return r.status, b"".join(chunks)
    except urllib.error.HTTPError as e:
        try:
            raw = e.read(MAX_ERROR_BODY) or b""
        except Exception:  # noqa: BLE001 - an unreadable error body is an empty one
            raw = b""
        finally:
            e.close()
        if time.monotonic() > end:
            raise TimeoutError("read past the deadline") from None
        return e.code, raw[:MAX_ERROR_BODY]


class _Budget:
    """The whole sync's limits: requests, held rows and the wall-clock deadline."""

    def __init__(self, deadline_s: float):
        self.deadline = _clock() + deadline_s
        self.requests = 0
        self.held = 0

    def hold(self, n: int) -> None:
        self.held += n
        if self.held > MAX_HELD:
            raise SyncFailure("too_large")


def _send(http: Callable, budget: _Budget, method: str, url: str, headers: dict,
          body: Optional[bytes] = None) -> tuple:
    if _clock() > budget.deadline:
        raise SyncFailure("timeout")
    if budget.requests >= MAX_REQUESTS:
        raise SyncFailure("too_large")
    budget.requests += 1
    started = _clock()
    # the call's own limit, never past the sync's deadline (bounds connecting and the headers too)
    timeout = max(0.001, min(HTTP_TIMEOUT_S, budget.deadline - started))
    try:
        status, raw = http(method, url, headers, body, timeout)
    except TimeoutError:
        raise SyncFailure("timeout") from None
    except urllib.error.URLError as e:
        raise SyncFailure("timeout" if isinstance(e.reason, TimeoutError) else "network") from None
    except Exception:  # noqa: BLE001 - any client failure is a failed fetch; its text may name the URL only
        raise SyncFailure("network") from None
    if _clock() - started > HTTP_TIMEOUT_S:
        raise SyncFailure("timeout")
    if not isinstance(status, int) or not isinstance(raw, (bytes, bytearray)):
        raise SyncFailure("network")
    return status, bytes(raw)


def _json(raw: bytes) -> dict:
    if len(raw) > MAX_RESPONSE:
        raise SyncFailure("malformed")
    try:
        out = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise SyncFailure("malformed") from None
    if not isinstance(out, dict):
        raise SyncFailure("malformed")
    return out


# --- the OAuth token, cached ----------------------------------------------------------------------------------------

_TOKENS: dict = {}
_TOKENS_LOCK = threading.Lock()


def clear_token_cache() -> None:
    with _TOKENS_LOCK:
        _TOKENS.clear()


def _token_key(connector: dict, secret: str) -> str:
    """The cache key: the connector, host, client id and a hash of the secret (a rotated secret takes a new token)."""
    raw = "\0".join((connector["connector_id"], connector["host"], connector["client_id"], secret))
    return hashlib.sha256(raw.encode()).hexdigest()


def _oauth_error(raw: bytes) -> str:
    try:
        err = json.loads(raw[:4096]).get("error") if raw else None
    except (ValueError, UnicodeDecodeError, AttributeError, RecursionError):
        return ""
    return err if isinstance(err, str) else ""


def _token(http: Callable, budget: _Budget, connector: dict, secret: str, now: float) -> tuple:
    """`(token, cache key)`: a cached token until TOKEN_MARGIN_S before it expires, else a new one."""
    key = _token_key(connector, secret)
    with _TOKENS_LOCK:
        hit = _TOKENS.get(key)
    if hit is not None and now < hit[1]:
        return hit[0], key
    basic = base64.b64encode(f"{connector['client_id']}:{secret}".encode()).decode()
    status, raw = _send(http, budget, "POST", connector["host"] + "/oidc/v1/token",
                        {"Authorization": "Basic " + basic, "Accept": "application/json",
                         "Content-Type": "application/x-www-form-urlencoded"},
                        urlencode({"grant_type": "client_credentials", "scope": "all-apis"}).encode())
    if status in (401, 403) or (status == 400 and _oauth_error(raw) in REJECTED_CLIENT):
        raise SyncFailure("auth_failed", "error")
    if status != 200:
        raise SyncFailure(f"token_http_{status}")
    body = _json(raw)
    token, ttl = body.get("access_token"), body.get("expires_in")
    if not isinstance(token, str) or not token or len(token) > 8192 or _CONTROL.search(token):
        raise SyncFailure("malformed")
    if isinstance(ttl, (int, float)) and not isinstance(ttl, bool) and ttl > TOKEN_MARGIN_S:
        with _TOKENS_LOCK:
            _TOKENS[key] = (token, now + ttl - TOKEN_MARGIN_S)
    return token, key


def _forget_token(key: str) -> None:
    with _TOKENS_LOCK:
        _TOKENS.pop(key, None)


# --- reading Databricks ---------------------------------------------------------------------------------------------

class _Missing(Exception):
    """A 404 where the caller accepts one (tags unavailable)."""


class _Reader:
    """GETs against one workspace with one token; a 401 drops the cached token (it was revoked)."""

    def __init__(self, http: Callable, budget: _Budget, connector: dict, token: str, token_key: str):
        self._http, self._budget = http, budget
        self._host, self._cid = connector["host"], connector["connector_id"]
        self._token, self._key = token, token_key
        self.securables = 0

    def get(self, path: str, params: Optional[dict] = None, missing_ok: bool = False) -> dict:
        logger.debug("connector %s: GET %s", self._cid, path)
        url = self._host + path + ("?" + urlencode(params) if params else "")
        status, raw = _send(self._http, self._budget, "GET", url, {"Authorization": "Bearer " + self._token,
                                                                   "Accept": "application/json"})
        if status == 401:
            _forget_token(self._key)
        if status == 404 and missing_ok:
            raise _Missing()
        if status != 200:
            raise SyncFailure(f"http_{status}")
        return _json(raw)

    def pages(self, path: str, key: str, params: dict, counts: bool = False, held: bool = False,
              missing_ok: bool = False) -> list:
        """Every item of a paged Unity Catalog list (`page_token` / `next_page_token`). `counts`: the items are
        securables (MAX_SECURABLES); `held`: they are assignments or tag rows (MAX_HELD); `missing_ok`: a 404 raises
        _Missing."""
        items: list = []
        token: Optional[str] = None
        seen: set = set()
        while True:
            page = self.get(path, {**params, "max_results": PAGE_SIZE, **({"page_token": token} if token else {})},
                            missing_ok)
            chunk = page.get(key, [])
            if not isinstance(chunk, list) or not all(isinstance(i, dict) for i in chunk):
                raise SyncFailure("malformed")
            items.extend(chunk)
            if counts:
                self.securables += len(chunk)
                if self.securables > MAX_SECURABLES:
                    raise SyncFailure("too_large")
            if held:
                self._budget.hold(len(chunk))
            token = page.get("next_page_token")
            if token in (None, ""):
                return items
            if not isinstance(token, str) or token in seen:
                raise SyncFailure("malformed")
            seen.add(token)

    def scim(self, what: str, attributes: str) -> list:
        """Every SCIM resource of a kind (`startIndex` / `count`, until `totalResults`)."""
        out: list = []
        start = 1
        while True:
            page = self.get(SCIM + what, {"startIndex": start, "count": PAGE_SIZE, "attributes": attributes})
            res, total = page.get("Resources", []), page.get("totalResults")
            if (not isinstance(res, list) or not all(isinstance(r, dict) for r in res)
                    or not isinstance(total, int) or isinstance(total, bool)):
                raise SyncFailure("malformed")
            out.extend(res)
            if len(out) > MAX_PRINCIPALS:
                raise SyncFailure("too_large")
            if not res or len(out) >= total:
                return out
            start += len(res)


def _text(item: dict, key: str) -> str:
    """An optional string field ('' when absent or not a string; NUL removed, Postgres cannot store it)."""
    v = item.get(key)
    return v.replace("\x00", "") if isinstance(v, str) else ""


def _name(item: dict) -> str:
    v = item.get("name")
    if not isinstance(v, str):
        raise SyncFailure("malformed")
    return v


def _part_ok(part: str) -> bool:
    """One full-name part Unity Catalog and AQ can both hold: non-empty, no dot, no control character, 255 bytes."""
    return bool(part) and "." not in part and not _CONTROL.search(part) and len(part.encode()) <= 255


def _cc_name_ok(name: str) -> bool:
    return bool(cs.NAME_RE.match(name)) and name == name.strip()


def _unique(items: list, skipped: Counter) -> list:
    """Items whose full name occurs once; every item of a repeated full name is skipped (`duplicate_name`)."""
    seen = Counter(i[1] for i in items)
    for i in items:
        if seen[i[1]] > 1:
            skipped["duplicate_name"] += 1
    return [i for i in items if seen[i[1]] == 1]


def _securables(r: _Reader, skipped: Counter) -> list:
    """`[(source_type, full_name, item)]` for every catalog (not a node) and every schema and leaf that can be a AQ
    node; the rest are counted in `skipped` by reason."""
    out: list = []
    catalogs = []
    for c in r.pages(UC + "catalogs", "catalogs", {}, counts=True):
        name = _name(c)
        if _part_ok(name):
            catalogs.append(("catalog", name, c))
        else:
            skipped["invalid_name"] += 1
    for cat in _unique(catalogs, skipped):
        out.append(cat)
        schemas = []
        for s in r.pages(UC + "schemas", "schemas", {"catalog_name": cat[1]}, counts=True):
            name = _name(s)
            full = f"{cat[1]}.{name}"
            if _part_ok(name) and _cc_name_ok(full) and len(full) <= 512:
                schemas.append(("schema", full, s))
            else:
                skipped["invalid_name"] += 1
        for sch in _unique(schemas, skipped):
            out.append(sch)
            leaves = []
            params = {"catalog_name": cat[1], "schema_name": sch[1].split(".", 1)[1]}
            for path, key, typ in LEAF_LISTS:
                for item in r.pages(UC + path, key, params, counts=True):
                    name = _name(item)
                    kind = "view" if typ == "table" and item.get("table_type") in VIEW_TABLE_TYPES else typ
                    full = f"{sch[1]}.{name}"
                    if not (_part_ok(name) and _cc_name_ok(name) and len(full) <= 512):
                        skipped["invalid_name"] += 1
                    else:
                        leaves.append((kind, full, item))
            out.extend(_unique(leaves, skipped))
    return out


def _grants(r: _Reader, typ: str, full: str) -> list:
    items = r.pages(f"{UC}permissions/{PERMISSION_TYPE[typ]}/{quote(full, safe='')}", "privilege_assignments", {},
                    held=True)
    out = []
    for a in items:
        p, privs = a.get("principal"), a.get("privileges", [])
        if not isinstance(p, str) or not isinstance(privs, list) or not all(isinstance(x, str) for x in privs):
            raise SyncFailure("malformed")
        out.append({"principal": p, "privileges": privs})
    return out


def _tags(r: _Reader, typ: str, full: str, notes: Counter) -> list:
    """The securable's tags; [] for a type with none, or (noted `tags_unavailable`) when the endpoint answers 404."""
    if typ not in TAG_ENTITY:
        return []
    try:
        items = r.pages(f"{UC}entity-tag-assignments/{TAG_ENTITY[typ]}/{quote(full, safe='')}/tags",
                        "tag_assignments", {}, held=True, missing_ok=True)
    except _Missing:
        notes["tags_unavailable"] += 1
        return []
    out = []
    for t in items:
        k, v = t.get("tag_key"), t.get("tag_value")
        if not isinstance(k, str) or not (v is None or isinstance(v, str)):
            raise SyncFailure("malformed")
        out.append({"key": k, **({"value": v} if v else {})})
    return out


def _principals(r: _Reader) -> dict:
    """Databricks principal name -> the list of (kind, external id, active) SCIM gives it (more than one: ambiguous).
    Groups are always active; a user or service principal is active only when SCIM says `active: true`."""
    named: dict = {}
    for kind, what, attrs, name_key, id_key in (
            ("user", "Users", "userName,externalId,active", "userName", "externalId"),
            ("group", "Groups", "displayName,externalId", "displayName", "externalId"),
            ("service_principal", "ServicePrincipals", "applicationId,displayName,active", "applicationId",
             "applicationId")):
        for res in r.scim(what, attrs):
            name, ext = res.get(name_key), res.get(id_key)
            active = kind == "group" or res.get("active") is True
            if isinstance(name, str) and name:
                named.setdefault(name, []).append((kind, ext if isinstance(ext, str) else "", active))
    return named


def fetch(http: Callable, connector: dict, secret: str, now: float) -> dict:
    """Everything one sync reads from Databricks: `{"named", "securables": [(type, full_name, item, grants, tags)],
    "skipped", "notes"}`. Raises SyncFailure on any failure (nothing is written then)."""
    budget = _Budget(min(int(connector.get("sync_deadline_s") or 1800), MAX_DEADLINE_S))
    token, key = _token(http, budget, connector, secret, now)
    r = _Reader(http, budget, connector, token, key)
    named = _principals(r)
    skipped: Counter = Counter()
    notes: Counter = Counter()
    found = [(t, f, i, _grants(r, t, f), _tags(r, t, f, notes)) for t, f, i in _securables(r, skipped)]
    return {"named": named, "securables": found, "skipped": dict(skipped), "notes": dict(notes)}


# --- deciding and writing -------------------------------------------------------------------------------------------

def _provider(conn: Any, connector: dict) -> Optional[str]:
    """The identity provider name of the connector catalog's organization (cc_idp_settings), or None."""
    row = conn.execute("""SELECT s.provider_name FROM cc_catalogs c JOIN cc_idp_settings s ON s.org_id = c.org_id
                          WHERE c.catalog_id = %s""", (connector["catalog_id"],)).fetchone()
    return row[0] if row and row[0] else None


def _match(conn: Any, named: dict, provider: Optional[str]) -> tuple:
    """`({databricks name: cc principal id}, {databricks name: kind}, {databricks name: unmatched reason})`."""
    ids = sorted({ext for v in named.values() for _, ext, _ in v if ext})
    by_ext: dict = {}
    if ids:
        for ext, pid, kind, status, source in conn.execute(
                """SELECT external_id, principal_id, kind, status, source FROM cc_principals
                   WHERE external_id = ANY(%s)""", (ids,)):
            by_ext.setdefault(ext, []).append((pid, kind, status, source))
    claims = Counter((kind, ext) for v in named.values() for kind, ext, _ in v if ext)
    matched, kinds, reasons = {}, {}, {}
    for name, entries in named.items():
        if len(entries) != 1:
            reasons[name] = "ambiguous"
            continue
        kind, ext, active = entries[0]
        kinds[name] = kind
        hits = [h for h in by_ext.get(ext, []) if provider is not None and h[3] == provider]
        if not active:
            reasons[name] = "inactive"
        elif not ext:
            reasons[name] = "no_external_id"
        elif claims[(kind, ext)] > 1 or len(hits) > 1:
            reasons[name] = "ambiguous"
        elif not hits:
            reasons[name] = "other_source" if by_ext.get(ext) else "no_cc_principal"
        elif hits[0][1] != CC_KIND[kind]:
            reasons[name] = "kind_mismatch"
        elif hits[0][2] != "active":
            reasons[name] = "disabled"
        else:
            matched[name] = hits[0][0]
    return matched, kinds, reasons


def _guess_kind(name: str) -> str:
    """For display only (the unmatched list), a principal SCIM did not name: an e-mail-like name is a user, a UUID a
    service principal, anything else a group."""
    if re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", name):
        return "service_principal"
    return "user" if "@" in name else "group"


def desired_state(securables: list, translation: dict) -> dict:
    """The connector's desired rows: a node per schema and leaf (built with `connector_store.node_shape`), the
    translated grants and labels on those nodes, a `model` label on each registered model and a `uc:function` label
    on each function."""
    nodes = [cn.node_shape(f, t, _text(i, "owner"), _text(i, "comment"))
             for t, f, i, _, _ in securables if t != "catalog"]
    names = {n["source_full_name"] for n in nodes}
    grants = [{"principal": g["principal"], "full_name": g["full_name"], "privilege": g["privilege"]}
              for g in translation["grants"]
              if g.get("full_name") in names and g.get("privilege") in ("browse", "read")]
    labels = {(lab["full_name"], lab["label"]) for lab in translation["labels"] if lab.get("full_name") in names}
    labels |= {(f, MODEL_LABEL) for t, f, _, _, _ in securables if t == "registered_model"}
    labels |= {(f, FUNCTION_LABEL) for t, f, _, _, _ in securables if t == "function"}
    return {"nodes": sorted(nodes, key=lambda n: n["source_full_name"]),
            "grants": sorted(grants, key=lambda g: (g["full_name"], g["principal"])),
            "labels": [{"full_name": f, "label": lab} for f, lab in sorted(labels)]}


def _unmatched(translation: dict, kinds: dict, reasons: dict, notes: Counter) -> list:
    """The unmatched list to store: SCIM's kind (else a guess) and the reason; a name with a control character is
    dropped (noted `unmatched_name_dropped`), a long one is cut by the store."""
    out = []
    for u in translation["unmatched"]:
        name = u.get("principal")
        if not isinstance(name, str) or not name or _CONTROL.search(name):
            notes["unmatched_name_dropped"] += 1
            continue
        count = u.get("grant_count")
        out.append({"principal": name, "grant_count": count if isinstance(count, int) else 0,
                    "kind": kinds.get(name) or _guess_kind(name), "reason": reasons.get(name, "not_in_scim")})
    return out


def _counts(diff: dict) -> dict:
    return {f"{part}_{verb}": len(diff[side][part])
            for side, verb in (("add", "added"), ("change", "changed"), ("remove", "removed"))
            for part in ("nodes", "grants", "labels")}


@contextlib.contextmanager
def _connection(db: Any) -> Iterator[tuple]:
    """`(connection, factory)` for a DSN string or a store with a psycopg pool (`db._pool`)."""
    if isinstance(db, str):
        import psycopg
        with psycopg.connect(db) as conn:
            yield conn, (lambda: psycopg.connect(db))
    elif hasattr(db, "_pool"):
        with db._pool.connection() as conn:
            yield conn, db._pool.connection
    else:
        raise TypeError("db must be a DSN or a store with a connection pool")


def _epoch(conn: Any) -> Optional[int]:
    row = conn.execute("SELECT epoch FROM cc_auth_meta WHERE id = 1").fetchone()
    return None if row is None else int(row[0])


def sync(db: Any, connector_id: str, *, http: Optional[Callable] = None, now: Optional[float] = None) -> dict:
    """One sync of a connector. `http(method, url, headers, body, timeout) -> (status, body)` is the client
    (default: urllib, no redirects); `now` (epoch seconds) is the clock for the token cache and the run start.

    Returns `{"outcome": "busy"}` while another sync holds the connector, `{"outcome": "not_found"}` for no such
    connector, else `{"outcome": "ok" | "stale" | "error", "error_code", "run_id", ...}`; an `ok` sync adds `counts`,
    `skipped` ({reason: count}), `notes` ({note: count}), `unmatched` (how many), `withdrew` and, when it withdrew,
    `replicas` (the proxy replicas' acknowledgement of the new auth epoch)."""
    http = http or urllib_http
    now = time.time() if now is None else float(now)
    with _connection(db) as (conn, factory):
        got = conn.execute(TRY_LOCK_SQL, (connector_id,)).fetchone()[0]
        conn.commit()
        if not got:
            return {"outcome": "busy"}
        try:
            return _locked(conn, factory, connector_id, http, now)
        finally:
            _unlock(conn, connector_id)


def _unlock(conn: Any, connector_id: str) -> None:
    """Release the session lock; when that fails or reports no lock held, close the connection (ending the session
    ends the lock) so a pool never hands out a connection that may still hold it."""
    released = False
    try:
        conn.rollback()
        released = conn.execute(UNLOCK_SQL, (connector_id,)).fetchone()[0] is True
        conn.commit()
    except Exception as e:  # noqa: BLE001 - discarded below
        logger.warning("connector %s: releasing the sync lock failed: %s", connector_id, type(e).__name__)
    if not released:
        logger.warning("connector %s: the sync lock was not released; discarding the connection", connector_id)
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - closing is best effort; the server ends the session either way
            pass


def _locked(conn: Any, factory: Callable, cid: str, http: Callable, now: float) -> dict:
    """The sync under the lock: read Databricks with no transaction open, then one short transaction to write."""
    started = datetime.fromtimestamp(now, timezone.utc)
    connector = cn.get_connector(conn, cid)
    provider = _provider(conn, connector) if connector else None
    conn.commit()
    if connector is None:
        return {"outcome": "not_found"}
    try:
        secret = cn.resolve_secret(connector["client_secret_ref"])
        if not secret:
            raise SyncFailure("no_secret", "error")
        got = fetch(http, connector, secret, now)
        del secret
        notes = Counter(got["notes"])
        with conn.transaction():
            before = _epoch(conn)
            matched, kinds, reasons = _match(conn, got["named"], provider)
            request = [{"full_name": f, "type": t, **({"owner": _text(i, "owner")} if _text(i, "owner") else {}),
                        "grants": g, "tags": tags} for t, f, i, g, tags in got["securables"]]
            translation = idp.uc_translate_grants(request, matched)
            if translation is None:
                raise SyncFailure("translate_failed")
            desired = desired_state(got["securables"], translation)
            diff = idp.mirror_diff(cn.current_mirror(conn, cid), desired)
            if diff is None:
                raise SyncFailure("diff_failed")
            unmatched = _unmatched(translation, kinds, reasons, notes)
            try:
                with conn.transaction():
                    withdrew = cn.apply_diff(conn, cid, diff)
                    n_unmatched = cn.replace_unmatched(conn, cid, unmatched)
            except Exception as e:  # noqa: BLE001 - the savepoint rolled the write back; record why, never the text
                logger.warning("connector %s: applying the mirror failed: %s", cid, type(e).__name__)
                raise SyncFailure("apply_failed") from None
            counts = _counts(diff)
            run_id = cn.record_run(conn, cid, started, "ok", counts=counts, skip_reasons=got["skipped"],
                                   notes=dict(notes))
            cn.set_status(conn, cid, "ok")
            after = _epoch(conn)
    except SyncFailure as f:
        return _failed(conn, cid, started, f)
    except Exception as e:  # noqa: BLE001 - anything unexpected: no mirror write, recorded; only the type is logged
        logger.warning("connector %s: sync failed unexpectedly: %s", cid, type(e).__name__)
        return _failed(conn, cid, started, SyncFailure("internal"))
    logger.info("connector %s sync ok: %s, skipped %s, notes %s, withdrew %s", cid,
                ", ".join(f"{k}={v}" for k, v in counts.items() if v) or "no change", got["skipped"] or 0,
                dict(notes) or 0, withdrew)
    out = {"outcome": "ok", "error_code": None, "run_id": run_id, "counts": counts, "skipped": got["skipped"],
           "notes": dict(notes), "unmatched": n_unmatched, "withdrew": bool(withdrew)}
    if withdrew and after is not None and after != before:
        from context_compiler import identity
        try:
            out["replicas"] = identity.wait_for_ack(factory, after)
        except Exception as e:  # noqa: BLE001 - the write is committed; only the wait failed
            logger.warning("connector %s: replica acknowledgement failed: %s", cid, type(e).__name__)
            out["replicas"] = {"acked": 0, "pending": -1}
    return out


def _failed(conn: Any, cid: str, started: datetime, f: SyncFailure) -> dict:
    """Record a failed run and the status in their own short transaction; no mirrored row was written. A connector
    that no longer exists (its rows removed while the sync ran) answers `not_found` and records nothing."""
    conn.rollback()
    with conn.transaction():
        if conn.execute("SELECT 1 FROM cc_connectors WHERE connector_id = %s FOR SHARE", (cid,)).fetchone() is None:
            logger.warning("connector %s sync %s: %s; the connector no longer exists", cid, f.status, f.code)
            return {"outcome": "not_found"}
        run_id = cn.record_run(conn, cid, started, "error" if f.status == "error" else "stale", f.code)
        cn.set_status(conn, cid, f.status, f.code)
    logger.warning("connector %s sync %s: %s", cid, f.status, f.code)
    return {"outcome": f.status, "error_code": f.code, "run_id": run_id}
