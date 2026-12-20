"""CapMesh registry consumption (phase 1): configuration per organization, the sync worker, and the facts the use list
reads. docs/capmesh-integration.md has the whole picture.

CapMesh discovers, approves and evaluates capabilities (skills, MCP servers, tools); AgentQila keeps authorizing
every call. This module is transport and persistence only. Every rule is Rust: `_core.capmesh_adapter` answers the
vendored CapMesh contract (`cc-capmesh`: asset ids `cm_...`, kinds, grant ids, verdicts, the change-feed rule) and the
host ops (`cc_catalog::capmesh_host`: configuration validation, which version is tracked, staleness, the breaker); the
verdict itself is applied inside the use-list decision (`cc_catalog::use_list`, `capabilities` facts: a suspension is a
hard deny in observe and enforce).

Tables (additive, idempotent; RLS class `org`; a workspace data erase keeps them: they are organization configuration):

- `cc_capmesh_registries`: one row per organization: URL, the token REFERENCE (`env:NAME` / `file:PATH`, never a
  value), interval, staleness limit, namespace mappings, version (optimistic writes), the CapMesh generation cursor, and
  the sync health (last success, failures, breaker, last error code).
- `cc_capmesh_assets`: CapMesh provenance of a catalog asset (`cc_assets` row with id `cm_...`): name, version, digest,
  state, governance status, generation, evaluation summary, last sync. A side table: the asset table keeps its shape.

The CapMesh token is read from its reference at call time only; it is never stored, returned, logged or audited. When
CapMesh cannot be reached the last good state stays in force; past the staleness limit the use list marks the
capabilities `stale` (enforce: `capmesh_unavailable`; observe: skipped), and a suspension recorded before the outage
stays a deny."""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional
from urllib.parse import quote, urlsplit

from context_compiler import _core, catalog, workspace_store

logger = logging.getLogger("context_compiler.capmesh_sync")

CONTRACT = 1
#: Sidecar deployments (CapMesh on loopback next to AgentQila, contract section f) set this to 1; otherwise a
#: shared-mode install refuses a loopback or private registry URL like every other outbound URL.
LOOPBACK_ENV = "CC_CAPMESH_ALLOW_LOOPBACK"
HTTP_TIMEOUT_S = 10.0
LONG_POLL_S = 20
MAX_VERSIONS = 5000
MAX_PAGES = 20
ORG = catalog.ORG_DEFAULT

SCHEMA = """
CREATE TABLE IF NOT EXISTS cc_capmesh_registries (
 registry_id VARCHAR(48) PRIMARY KEY,
 org_id VARCHAR(48) NOT NULL UNIQUE REFERENCES cc_organizations(org_id),
 url VARCHAR(512) NOT NULL,
 token_ref VARCHAR(600) NOT NULL CHECK (token_ref LIKE 'env:%' OR token_ref LIKE 'file:%'),
 capmesh_org VARCHAR(64) NOT NULL,
 interval_s INT NOT NULL DEFAULT 60,
 max_stale_s INT NOT NULL DEFAULT 900,
 enabled BOOLEAN NOT NULL DEFAULT FALSE,
 allow_degraded BOOLEAN NOT NULL DEFAULT FALSE,
 mappings JSONB NOT NULL DEFAULT '[]',
 version BIGINT NOT NULL DEFAULT 1,
 generation BIGINT NOT NULL DEFAULT 0,
 last_ok_at TIMESTAMPTZ,
 last_attempt_at TIMESTAMPTZ,
 next_at TIMESTAMPTZ,
 failures INT NOT NULL DEFAULT 0,
 breaker_open_until TIMESTAMPTZ,
 last_error VARCHAR(48) NOT NULL DEFAULT '',
 counts JSONB NOT NULL DEFAULT '{}',
 created_by VARCHAR(255) NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS cc_capmesh_assets (
 asset_id VARCHAR(48) PRIMARY KEY REFERENCES cc_assets(asset_id) ON DELETE CASCADE,
 org_id VARCHAR(48) NOT NULL REFERENCES cc_organizations(org_id),
 registry_id VARCHAR(48) NOT NULL,  -- cc_capmesh_registries.registry_id (no FK: one registry per org, rows keyed by org)
 department_id VARCHAR(48),
 capmesh_name VARCHAR(400) NOT NULL,
 grant_id VARCHAR(160) NOT NULL,
 kind VARCHAR(24) NOT NULL CHECK (kind IN ('skill', 'mcp_server', 'tool')),
 version VARCHAR(64) NOT NULL,
 digest VARCHAR(80) NOT NULL,
 protocol VARCHAR(16) NOT NULL DEFAULT '',
 manifest_kind VARCHAR(16) NOT NULL DEFAULT '',
 state VARCHAR(32) NOT NULL,
 governance_status VARCHAR(16) NOT NULL,
 generation BIGINT NOT NULL DEFAULT 0,
 evaluation JSONB,
 last_sync_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS cc_capmesh_assets_org ON cc_capmesh_assets(org_id, grant_id);
CREATE INDEX IF NOT EXISTS cc_capmesh_assets_dept ON cc_capmesh_assets(department_id);
"""


class CapmeshError(Exception):
    """A refused configuration or request: `code` is a fixed string (never input, never a secret)."""

    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code, self.status = code, status


class CapmeshConflict(CapmeshError):
    def __init__(self, code: str = "capmesh_version_conflict"):
        super().__init__(code, 409)


# --- Rust --------------------------------------------------------------------------------------------------------

def core(op: str, **fields: Any) -> dict:
    """One CapMesh op in Rust (`_core.capmesh_adapter`); a core without it fails closed."""
    fn = getattr(_core, "capmesh_adapter", None)
    if fn is None:
        raise CapmeshError("capmesh_core_unavailable", 503)
    out = json.loads(fn(json.dumps({"contract": CONTRACT, "op": op, **fields})))
    if out.get("ok") is not True:
        raise CapmeshError(str(out.get("error") or "capmesh_core_error"))
    return out


def host(op: str, value: Any = None) -> dict:
    return core("host_" + op, input=value)


def options() -> dict:
    out = host("options")
    out.pop("ok", None)
    return out


# --- configuration ---------------------------------------------------------------------------------------------

def registry_id(org: str) -> str:
    return "cmr_" + hashlib.sha256(org.encode("utf-8")).hexdigest()[:12]


_COLS = ("registry_id", "org_id", "url", "token_ref", "capmesh_org", "interval_s", "max_stale_s", "enabled",
         "allow_degraded", "mappings", "version", "generation", "last_ok_at", "last_attempt_at", "next_at", "failures",
         "breaker_open_until", "last_error", "counts", "created_by", "created_at", "updated_at")


def get(conn: Any, org: str = ORG, *, lock: bool = False) -> Optional[dict]:
    row = conn.execute(f"SELECT {', '.join(_COLS)} FROM cc_capmesh_registries WHERE org_id=%s"
                       + (" FOR UPDATE" if lock else ""), (org,)).fetchone()
    return dict(zip(_COLS, row)) if row else None


def _ts(v: Any) -> Optional[str]:
    return v.isoformat() if v is not None else None


def _epoch(v: Any) -> Optional[int]:
    return int(v.timestamp()) if v is not None else None


def view(row: Optional[dict]) -> Optional[dict]:
    """The configuration as the API shows it: the token only as its reference."""
    if row is None:
        return None
    keep = ("registry_id", "url", "token_ref", "capmesh_org", "interval_s", "max_stale_s", "enabled",
            "allow_degraded", "mappings", "version")
    return {k: row[k] for k in keep}


def check_url(url: str) -> None:
    """The outbound guard (outbound_url): http(s) only, never link-local or metadata; in shared mode no loopback or
    private address unless the sidecar opt-in is set (then loopback literals / localhost only)."""
    from context_compiler import outbound_url
    if os.environ.get(LOOPBACK_ENV, "").strip() == "1":
        parts = urlsplit(url)
        host_ = parts.hostname or ""
        if outbound_url.never_reachable_host(host_):
            raise CapmeshError("capmesh_url_refused")
        try:
            outbound_url.resolve_validated(host_, parts.port or (443 if parts.scheme == "https" else 80), loopback_ok=True)
            return
        except outbound_url.OutboundUrlError:
            raise CapmeshError("capmesh_url_refused") from None
        except OSError:
            return  # unresolvable now: nothing is reached; the sync records the failure
    if not outbound_url.outbound_allowed(url):
        raise CapmeshError("capmesh_url_refused")


def _namespaces_ok(conn: Any, org: str, mappings: list) -> None:
    for m in mappings:
        row = conn.execute("SELECT c.org_id FROM cc_namespaces n JOIN cc_catalogs c ON c.catalog_id=n.catalog_id "
                           "WHERE n.namespace_id=%s", (m["namespace_id"],)).fetchone()
        if row is None or row[0] != org:
            raise CapmeshError("unknown_namespace")
        if m.get("department_id"):
            d = conn.execute("SELECT org_id FROM cc_departments WHERE department_id=%s", (m["department_id"],)).fetchone()
            if d is None or d[0] != org:
                raise CapmeshError("unknown_department")


def put(conn: Any, body: Any, actor: str, org: str = ORG) -> tuple:
    """Create or replace the organization's registry configuration. `{expected_version?, url, token_ref, capmesh_org,
    interval_s?, max_stale_s?, enabled?, allow_degraded?, mappings?}`; `expected_version` is required once a
    configuration exists (409 on a stale one). Returns (view, changed field names)."""
    if not isinstance(body, dict):
        raise CapmeshError("invalid_capmesh_config")
    if any(k in body for k in ("token", "secret", "api_key", "password")):
        raise CapmeshError("token_must_be_reference")
    expected = body.get("expected_version")
    if expected is not None and type(expected) is not int:
        raise CapmeshError("expected_version_required")
    cfg = host("validate_config", {k: v for k, v in body.items() if k != "expected_version"})["config"]
    check_url(cfg["url"])
    _namespaces_ok(conn, org, cfg["mappings"])
    cur = get(conn, org, lock=True)
    if cur is not None and expected != int(cur["version"]):
        raise CapmeshConflict()
    if cur is None and expected not in (None, 0):
        raise CapmeshConflict()
    fields = ("url", "token_ref", "capmesh_org", "interval_s", "max_stale_s", "enabled", "allow_degraded", "mappings")
    changed = sorted(k for k in fields if cur is None or cur[k] != cfg[k])
    if cur is None:
        conn.execute("""INSERT INTO cc_capmesh_registries (registry_id, org_id, url, token_ref, capmesh_org, interval_s,
                        max_stale_s, enabled, allow_degraded, mappings, created_by)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)""",
                     (registry_id(org), org, cfg["url"], cfg["token_ref"], cfg["capmesh_org"], cfg["interval_s"],
                      cfg["max_stale_s"], cfg["enabled"], cfg["allow_degraded"], json.dumps(cfg["mappings"]), actor))
    else:
        # Mapping edits must reconcile the existing snapshot even if the registry has no new events.
        restart = any(cur[k] != cfg[k] for k in ("url", "capmesh_org", "mappings"))
        conn.execute("""UPDATE cc_capmesh_registries SET url=%s, token_ref=%s, capmesh_org=%s, interval_s=%s,
                        max_stale_s=%s, enabled=%s, allow_degraded=%s, mappings=%s::jsonb, version=version+1,
                        generation=CASE WHEN %s THEN 0 ELSE generation END, next_at=NULL, failures=0,
                        breaker_open_until=NULL, updated_at=NOW() WHERE org_id=%s""",
                     (cfg["url"], cfg["token_ref"], cfg["capmesh_org"], cfg["interval_s"], cfg["max_stale_s"],
                      cfg["enabled"], cfg["allow_degraded"], json.dumps(cfg["mappings"]), restart, org))
    if cur is not None and (cur["allow_degraded"] != cfg["allow_degraded"]):
        _bump_users(conn, [r[0] for r in conn.execute("SELECT asset_id FROM cc_capmesh_assets WHERE org_id=%s",
                                                       (org,)).fetchall()])
    return view(get(conn, org)), changed


def resolve_token(ref: str) -> str:
    """The token behind its reference, read now and never kept. A missing value is `token_unavailable`."""
    value = ""
    if ref.startswith("env:"):
        value = os.environ.get(ref[4:], "")
    elif ref.startswith("file:"):
        try:
            with open(ref[5:], "r", encoding="utf-8") as f:
                value = f.read(4096)
        except OSError:
            value = ""
    value = value.strip()
    if not value:
        raise CapmeshError("token_unavailable", 503)
    return value


# --- status and facts --------------------------------------------------------------------------------------------

def status(conn: Any, org: str = ORG) -> Optional[dict]:
    row = get(conn, org)
    if row is None:
        return None
    now = int(time.time())
    fr = host("freshness", {"now": now, "last_ok_at": _epoch(row["last_ok_at"]), "max_stale_s": row["max_stale_s"],
                            "breaker_open_until": _epoch(row["breaker_open_until"])})
    counts = dict(row["counts"] or {})
    by_state = conn.execute("SELECT state, COUNT(*) FROM cc_capmesh_assets WHERE registry_id=%s GROUP BY state",
                            (row["registry_id"],)).fetchall()
    counts["by_state"] = {s: int(n) for s, n in by_state}
    counts["assets"] = sum(counts["by_state"].values())
    return {"registry_id": row["registry_id"], "enabled": row["enabled"], "generation": int(row["generation"]),
            "last_sync_at": _ts(row["last_ok_at"]), "last_attempt_at": _ts(row["last_attempt_at"]),
            "next_at": _ts(row["next_at"]), "failures": int(row["failures"]),
            "breaker": fr["breaker"], "freshness": fr["freshness"], "last_error": row["last_error"] or None,
            "counts": counts}


def capability_facts(conn: Any, org: Optional[str]) -> dict:
    """`{grant_id: CapFact}` for the use list of an application in `org` (Rust: staleness, the stricter fact per
    grant id). Every CapMesh-managed resource of the organization is included, granted or not: a suspension is a kill
    switch for any key. Empty when the tables do not exist (a database before this feature)."""
    if not org or conn.execute("SELECT to_regclass('cc_capmesh_assets')").fetchone()[0] is None:
        return {}
    rows = conn.execute(
        """SELECT a.grant_id, a.state, a.generation, r.allow_degraded, r.last_ok_at, r.max_stale_s
           FROM cc_capmesh_assets a JOIN cc_capmesh_registries r ON r.registry_id = a.registry_id
           WHERE a.org_id = %s ORDER BY a.grant_id LIMIT 2000""", (org,)).fetchall()
    if not rows:
        return {}
    out = host("capabilities", {"now": int(time.time()), "rows": [
        {"grant_id": g, "state": s, "generation": int(gen), "allow_degraded": bool(ad), "last_ok_at": _epoch(ok),
         "max_stale_s": int(ms)} for g, s, gen, ad, ok, ms in rows]})
    return out["capabilities"]


def provenance(conn: Any, asset_ids: list) -> dict:
    """`{asset_id: {...}}` CapMesh provenance for the application use-list view (badges)."""
    if not asset_ids or conn.execute("SELECT to_regclass('cc_capmesh_assets')").fetchone()[0] is None:
        return {}
    rows = conn.execute("""SELECT asset_id, capmesh_name, version, digest, state, generation, evaluation, last_sync_at
                           FROM cc_capmesh_assets WHERE asset_id = ANY(%s)""", (list(asset_ids),)).fetchall()
    return {r[0]: {"capmesh_name": r[1], "version": r[2], "digest": r[3], "state": r[4], "generation": int(r[5]),
                   "evaluation": r[6], "last_sync_at": _ts(r[7])} for r in rows}


def capabilities(conn: Any, org: str = ORG, department: Optional[str] = None) -> list:
    """The capability table: status, evaluation, source registry and how many applications have it on their use list
    (an explicit use grant). `department`: only that department's namespaces (a department administrator's view)."""
    from context_compiler import use_list_store
    rows = conn.execute(
        """SELECT a.asset_id, x.name, a.kind, a.version, a.state, a.governance_status, a.generation, a.evaluation,
                  a.capmesh_name, a.registry_id, a.department_id, x.namespace_id, a.last_sync_at, a.digest,
                  (SELECT COUNT(DISTINCT p.application_id) FROM cc_applications p JOIN cc_catalog_grants g
                     ON g.principal = p.principal_id AND g.scope_id = a.asset_id AND g.privilege = ANY(%s))
           FROM cc_capmesh_assets a JOIN cc_assets x ON x.asset_id = a.asset_id
           WHERE a.org_id = %s AND (%s::text IS NULL OR a.department_id = %s::text)
           ORDER BY x.name, a.kind LIMIT 2000""",
        (list(use_list_store.USE_PRIVILEGES), org, department, department)).fetchall()
    keys = ("asset_id", "name", "kind", "version", "state", "governance_status", "generation", "evaluation",
            "capmesh_name", "registry_id", "department_id", "namespace_id", "last_sync_at", "digest", "used_by")
    out = []
    for r in rows:
        d = dict(zip(keys, r))
        d["last_sync_at"] = _ts(d["last_sync_at"])
        d["generation"], d["used_by"] = int(d["generation"]), int(d["used_by"])
        out.append(d)
    return out


def used_in(conn: Any, asset_id: str) -> list:
    """The applications whose use list has the asset: `[{workspace_id, application_id, name}]` (links to their tabs)."""
    from context_compiler import use_list_store
    rows = conn.execute("""SELECT p.workspace_id, p.application_id, p.name FROM cc_applications p
                           JOIN cc_catalog_grants g ON g.principal = p.principal_id
                           WHERE g.scope_id = %s AND g.privilege = ANY(%s) ORDER BY p.name LIMIT 200""",
                        (asset_id, list(use_list_store.USE_PRIVILEGES))).fetchall()
    return [{"workspace_id": r[0], "application_id": r[1], "name": r[2]} for r in rows]


def _bump_users(conn: Any, asset_ids: list) -> int:
    """Move the configuration generation of every application holding one of the assets (exactly like a use-list
    edit: use_list_version and version) and withdraw cached use lists on every replica."""
    if not asset_ids:
        return 0
    apps = [r[0] for r in conn.execute(
        """SELECT DISTINCT p.application_id FROM cc_applications p JOIN cc_catalog_grants g
           ON g.principal = p.principal_id WHERE g.scope_id = ANY(%s)""", (list(asset_ids),)).fetchall()]
    for a in apps:
        conn.execute("UPDATE cc_applications SET use_list_version=use_list_version+1, version=version+1, "
                     "updated_at=NOW() WHERE application_id=%s", (a,))
    workspace_store.withdraw(conn)  # every replica drops its cached use lists (a kill switch must not wait)
    return len(apps)


# --- HTTP --------------------------------------------------------------------------------------------------------

class _Http:
    """One CapMesh connection for a sync: the pinned opener of the outbound guard (address validated at connect time,
    no redirects, no environment proxy). Errors become fixed codes."""

    def __init__(self, base: str, token: str, *, timeout: float = HTTP_TIMEOUT_S, opener: Any = None):
        from context_compiler import outbound_url
        self.base, self._token, self.timeout = base.rstrip("/"), token, timeout
        loop = os.environ.get(LOOPBACK_ENV, "").strip() == "1"
        self.opener = opener or outbound_url.pinned_opener(follow_redirects=False, loopback_ok=loop)

    def get(self, path: str, timeout: Optional[float] = None) -> Any:
        req = urllib.request.Request(self.base + path, headers={"Authorization": "Bearer " + self._token,
                                                                "Accept": "application/json"})
        try:
            with self.opener.open(req, timeout=timeout or self.timeout) as r:
                raw = r.read(8 * 1024 * 1024 + 1)
        except urllib.error.HTTPError as e:
            code = e.code
            raise CapmeshError("capmesh_denied" if code in (401, 403) else "capmesh_not_found" if code == 404 else
                               "capmesh_rate_limited" if code == 429 else "capmesh_http_error", 502) from None
        except Exception:  # noqa: BLE001 - transport text can carry the URL; a fixed code only
            raise CapmeshError("capmesh_unreachable", 502) from None
        if len(raw) > 8 * 1024 * 1024:
            raise CapmeshError("capmesh_reply_too_large", 502)
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            raise CapmeshError("capmesh_bad_reply", 502) from None


def _cap_path(full: str, version: str, tail: str = "") -> str:
    org, ns, name = full.split("/", 2)
    return (f"/v1/capabilities/{quote(org, safe='')}/{quote(ns, safe='')}/{quote(name, safe='')}"
            f"/versions/{quote(version, safe='')}{tail}")


#: digest -> (manifest kind, protocol): a digest names immutable content, so it is never fetched twice.
_MANIFESTS: dict = {}
_MANIFESTS_MAX = 20_000


def _kind_protocol(http: _Http, full: str, version: str, digest: str) -> tuple:
    hit = _MANIFESTS.get(digest)
    if hit is not None:
        return hit
    body = http.get(_cap_path(full, version))
    m = (body or {}).get("manifest") or {}
    out = (str((m.get("metadata") or {}).get("kind") or ""), str((m.get("interface") or {}).get("protocol") or ""))
    if len(_MANIFESTS) < _MANIFESTS_MAX:
        _MANIFESTS[digest] = out
    return out


def _snapshot(http: _Http) -> tuple:
    """(generation, versions) of `GET /v1/snapshot`, every page; each version with its manifest kind and protocol."""
    versions, after, gen = [], None, None
    for _ in range(MAX_PAGES):
        q = "?limit=5000" + (f"&after={quote(after, safe='')}" if after else "")
        page = http.get("/v1/snapshot" + q)
        if gen is None:
            gen = int(page.get("generation") or 0)
        versions += list(page.get("versions") or [])
        after = page.get("next")
        if not after or len(versions) >= MAX_VERSIONS:
            break
    out = []
    for v in versions[:MAX_VERSIONS]:
        name, version, digest = str(v.get("name") or ""), str(v.get("version") or ""), str(v.get("digest") or "")
        if name.count("/") != 2:
            continue
        kind, protocol = _kind_protocol(http, name, version, digest)
        out.append({"name": name, "version": version, "digest": digest, "state": str(v.get("state") or ""),
                    "kind": kind, "protocol": protocol, "generation": int(gen or 0)})
    return int(gen or 0), out


def _evaluation(http: _Http, full: str, version: str) -> Any:
    try:
        return host("evaluation", http.get(_cap_path(full, version, "/health")))["evaluation"]
    except CapmeshError:
        return None


# --- the sync ----------------------------------------------------------------------------------------------------

_SINGLE_FLIGHT: dict = {}
_SF_GUARD = threading.Lock()


def _flight(registry: str) -> threading.Lock:
    with _SF_GUARD:
        return _SINGLE_FLIGHT.setdefault(registry, threading.Lock())


class _Superseded(Exception):
    """The registry configuration changed while a sync ran: its results are dropped, never written."""


@contextlib.contextmanager
def _cluster_flight(db: Any, registry: str):
    """Cross-process single flight: a session advisory lock on a stable hash of the registry id, held on a dedicated
    pool connection for the whole sync. Yields True when taken, False when another process (or thread) holds it.
    PostgreSQL drops the lock when the connection ends, so a dead process never leaks it; a normal exit unlocks, and a
    connection that cannot unlock is closed so the pool never reuses it with the lock still held."""
    key = "capmesh-sync:" + registry
    with db._pool.connection() as lconn:
        taken = False
        try:
            taken = bool(lconn.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0))", (key,)).fetchone()[0])
            lconn.commit()  # the session lock survives commits; no transaction stays open for the sync's duration
            yield taken
        finally:
            if taken:
                try:
                    lconn.rollback()
                    lconn.execute("SELECT pg_advisory_unlock(hashtextextended(%s,0))", (key,))
                    lconn.commit()
                except Exception:  # noqa: BLE001 - closing the connection releases the lock
                    with contextlib.suppress(Exception):
                        lconn.close()


def _write_assets(conn: Any, row: dict, mapped: list, evaluations: dict) -> dict:
    """Upsert the mapped capabilities as catalog assets (`cm_...`) with provenance; capabilities no longer in the
    snapshot become `unknown` (a hard deny). Returns counts and the assets whose verdict changed."""
    from context_compiler import catalog_store
    org, reg = row["org_id"], row["registry_id"]
    prev = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT asset_id, state, digest FROM cc_capmesh_assets WHERE registry_id=%s", (reg,)).fetchall()}
    seen, changed, inserted, refused = set(), [], 0, []
    relocated, relocation_refused = 0, 0
    for a in mapped:
        aid = a["asset_id"]
        exists = conn.execute("SELECT kind, name, namespace_id FROM cc_assets WHERE asset_id=%s", (aid,)).fetchone()
        if exists is None:
            try:
                if a["kind"] == "mcp_server":
                    from context_compiler import mcp_store
                    mcp_store.refuse_gateway_shadow(conn, a["name"])
                if a["kind"] in catalog_store.TOOL_KINDS and not catalog_store.TOOL_NAME_RE[a["kind"]].fullmatch(a["name"]):
                    raise catalog_store.CatalogWriteError("name")
                with conn.transaction():
                    conn.execute("""INSERT INTO cc_assets (asset_id, namespace_id, kind, name, description, created_by)
                                    VALUES (%s,%s,%s,%s,%s,%s)""",
                                 (aid, a["namespace_id"], a["kind"], a["name"], f"CapMesh {a['capmesh_name']}"[:500],
                                  "capmesh:" + reg))
                inserted += 1
            except Exception:  # noqa: BLE001 - a name clash or refused name is skipped and counted, never forced
                refused.append(a["capmesh_name"])
                continue
        elif exists[0] != a["kind"] or exists[1] != a["name"]:
            refused.append(a["capmesh_name"])
            continue
        elif exists[2] != a["namespace_id"]:
            if _relocate(conn, org, reg, aid, a["namespace_id"]) == "moved":
                relocated += 1
                changed.append(aid)  # the applications holding it take a new configuration generation
            else:
                relocation_refused += 1
        seen.add(aid)
        ev = evaluations.get(aid)
        conn.execute(
            """INSERT INTO cc_capmesh_assets (asset_id, org_id, registry_id, department_id, capmesh_name, grant_id, kind,
                   version, digest, protocol, manifest_kind, state, governance_status, generation, evaluation, last_sync_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,NOW())
               ON CONFLICT (asset_id) DO UPDATE SET department_id=EXCLUDED.department_id, version=EXCLUDED.version,
                   digest=EXCLUDED.digest, state=EXCLUDED.state, governance_status=EXCLUDED.governance_status,
                   generation=EXCLUDED.generation, protocol=EXCLUDED.protocol, manifest_kind=EXCLUDED.manifest_kind,
                   evaluation=COALESCE(EXCLUDED.evaluation, cc_capmesh_assets.evaluation), last_sync_at=NOW()""",
            (aid, org, reg, a.get("department_id"), a["capmesh_name"], a["grant_id"], a["kind"], a["version"],
             a["digest"], a.get("protocol", ""), a.get("manifest_kind", ""), a["state"], a["governance_status"],
             int(a["generation"]), json.dumps(ev) if ev is not None else None))
        if prev.get(aid) != (a["state"], a["digest"]):
            changed.append(aid)
    gone = [aid for aid in prev if aid not in seen and prev[aid][0] != "unknown"]
    for aid in gone:  # no longer served by CapMesh (or no longer mapped): never default-allow
        conn.execute("UPDATE cc_capmesh_assets SET state='unknown', governance_status='quarantined', last_sync_at=NOW() "
                     "WHERE asset_id=%s", (aid,))
    changed += gone
    if inserted or relocated:
        catalog_store._bump(conn)
    return {"mapped": len(seen), "inserted": inserted, "changed": changed, "unknown": len(gone), "refused": len(refused),
            "relocated": relocated, "relocation_refused": relocation_refused}


def _relocate(conn: Any, org: str, reg: str, asset_id: str, target: str) -> str:
    """Move a CapMesh-created catalog asset to the namespace its mapping now names. Returns `moved` or a fixed refusal
    code: `not_capmesh_owned` (created or adopted by hand: never forced), `target_unavailable` (no such namespace,
    another organization, or a connector-owned catalog), `name_clash`."""
    from context_compiler import catalog_store
    owner = conn.execute("SELECT created_by FROM cc_assets WHERE asset_id=%s", (asset_id,)).fetchone()
    if owner is None or owner[0] != "capmesh:" + reg:
        return "not_capmesh_owned"
    ns = conn.execute("SELECT c.org_id FROM cc_namespaces n JOIN cc_catalogs c ON c.catalog_id=n.catalog_id "
                      "WHERE n.namespace_id=%s", (target,)).fetchone()
    if ns is None or ns[0] != org:
        return "target_unavailable"
    try:
        catalog_store.refuse_connector_owned(conn, target)
    except catalog_store.ConnectorOwned:
        return "target_unavailable"
    try:
        with conn.transaction():
            conn.execute("UPDATE cc_assets SET namespace_id=%s WHERE asset_id=%s", (target, asset_id))
    except Exception:  # noqa: BLE001 - a unique (namespace, kind, name) clash: skipped and counted, never forced
        return "name_clash"
    return "moved"


def _full(conn_factory: Callable, row: dict, http: _Http) -> dict:
    gen, versions = _snapshot(http)
    m = host("map", {"org": row["capmesh_org"], "allow_degraded": bool(row["allow_degraded"]),
                     "mappings": row["mappings"], "versions": versions})
    by_key = {(v["name"], v["version"]): v for v in versions}
    evaluations = {}
    for a in m["assets"]:
        v = by_key.get((a["capmesh_name"], a["version"])) or {}
        a["protocol"], a["manifest_kind"] = v.get("protocol", ""), v.get("kind", "")
        evaluations[a["asset_id"]] = _evaluation(http, a["capmesh_name"], a["version"])
    with conn_factory() as conn:
        counts = _write_assets(conn, row, m["assets"], evaluations)
        bumped = _bump_users(conn, counts["changed"])
        _record_ok(conn, row, gen, {**{k: v for k, v in counts.items() if k != "changed"}, "skipped": len(m["skipped"]),
                                    "skipped_reasons": _reasons(m["skipped"])})
        conn.commit()
    return {"mode": "snapshot", "generation": gen, "changed": len(counts["changed"]), "applications_bumped": bumped,
            "skipped": len(m["skipped"]), **{k: counts[k] for k in ("mapped", "inserted", "unknown", "refused", "relocated",
                                                           "relocation_refused")}}


def _reasons(skipped: list) -> dict:
    out: dict = {}
    for s in skipped:
        out[s["reason"]] = out.get(s["reason"], 0) + 1
    return out


def _incremental(conn_factory: Callable, row: dict, http: _Http, wait: int) -> Optional[dict]:
    """Follow the change feed from the cursor. Status changes of tracked versions are applied with the contract's
    `feed_apply`; anything else (a new version, a resync, a hidden entry, an unknown capability) re-reads the snapshot.
    None means "re-read the snapshot"."""
    page = http.get(f"/v1/changes?since={int(row['generation'])}&limit=500&wait={int(wait)}",
                    timeout=HTTP_TIMEOUT_S + wait)
    if page.get("resync"):
        return None
    changes = list(page.get("changes") or [])
    gen = int(page.get("generation") or row["generation"])
    if not changes:
        with conn_factory() as conn:
            _record_ok(conn, row, max(gen, int(row["generation"])), None)
            conn.commit()
        return {"mode": "feed", "generation": max(gen, int(row["generation"])), "changed": 0, "applications_bumped": 0}
    with conn_factory() as conn:
        tracked = {(r[1], r[2]): {"asset_id": r[0], "name": r[1], "version": r[2], "digest": r[3], "state": r[4],
                                  "kind": r[5], "protocol": r[6], "generation": int(r[7])}
                   for r in conn.execute("""SELECT asset_id, capmesh_name, version, digest, state, manifest_kind, protocol,
                                            generation FROM cc_capmesh_assets WHERE registry_id=%s""",
                                         (row["registry_id"],)).fetchall()}
        conn.rollback()
    updates = []
    for ch in changes:
        kind = ch.get("kind")
        if kind in ("tagged", "untagged"):
            continue
        n = ch.get("name")
        full = f"{n.get('org')}/{n.get('namespace')}/{n.get('name')}" if isinstance(n, dict) else str(n or "")
        cur = tracked.get((full, ch.get("version")))
        if cur is None:
            return None  # a version we do not track (new publish, another version): re-read the snapshot
        status_ = {k: cur[k] for k in ("name", "version", "digest", "state", "kind", "protocol", "generation")}
        if row["allow_degraded"]:
            status_["allow_degraded"] = True
        act = host("feed_apply", {"current": status_, "change": ch})["action"]
        if act.get("type") == "resync":
            return None
        if act.get("type") == "update":
            nxt = act["status"]
            cur.update(state=nxt["state"], generation=int(nxt["generation"]))
            updates.append((cur["asset_id"], nxt["state"], act["governance_status"], int(nxt["generation"]),
                            full, cur["version"]))
    evals = {aid: _evaluation(http, full, ver) for aid, _s, _g, _n, full, ver in updates}
    with conn_factory() as conn:
        changed = []
        for aid, state, gov, g, _full_name, _v in updates:
            ev = evals.get(aid)
            r = conn.execute("""UPDATE cc_capmesh_assets SET state=%s, governance_status=%s, generation=%s,
                                evaluation=COALESCE(%s::jsonb, evaluation), last_sync_at=NOW()
                                WHERE asset_id=%s AND state IS DISTINCT FROM %s""",
                             (state, gov, g, json.dumps(ev) if ev is not None else None, aid, state))
            if r.rowcount:
                changed.append(aid)
        bumped = _bump_users(conn, changed)
        _record_ok(conn, row, gen, None)
        conn.commit()
    return {"mode": "feed", "generation": gen, "changed": len(changed), "applications_bumped": bumped}


def _record_ok(conn: Any, row: dict, gen: int, counts: Optional[dict]) -> None:
    """Move the cursor. Compares the configuration version the sync read: a configuration edit (which may restart the
    cursor) during the sync supersedes it, and nothing it did is committed (the caller's transaction is dropped)."""
    nxt = host("after_attempt", {"now": int(time.time()), "interval_s": int(row["interval_s"]),
                                 "failures": int(row["failures"]), "outcome": "ok"})
    cur = conn.execute("""UPDATE cc_capmesh_registries SET generation=%s, last_ok_at=NOW(), last_attempt_at=NOW(),
                    next_at=to_timestamp(%s), failures=0, breaker_open_until=NULL, last_error='',
                    counts=COALESCE(%s::jsonb, counts) WHERE registry_id=%s AND version=%s""",
                 (int(gen), nxt["next_at"], json.dumps(counts) if counts is not None else None, row["registry_id"],
                  int(row["version"])))
    if cur.rowcount != 1:
        conn.rollback()
        raise _Superseded()


def _record_error(conn: Any, row: dict, code: str) -> dict:
    nxt = host("after_attempt", {"now": int(time.time()), "interval_s": int(row["interval_s"]),
                                 "failures": int(row["failures"]), "outcome": "error"})
    conn.execute("""UPDATE cc_capmesh_registries SET last_attempt_at=NOW(), next_at=to_timestamp(%s), failures=%s,
                    breaker_open_until=CASE WHEN %s::bigint IS NULL THEN NULL ELSE to_timestamp(%s::bigint) END,
                    last_error=%s WHERE registry_id=%s""",
                 (nxt["next_at"], nxt["failures"], nxt["breaker_open_until"], nxt["breaker_open_until"], code[:48],
                  row["registry_id"]))
    return nxt


def _run(db: Any, row: dict, http: Optional[_Http], wait: int) -> dict:
    try:
        if http is None:
            check_url(row["url"])
            http = _Http(row["url"], resolve_token(row["token_ref"]))
        out = None
        if int(row["generation"]) > 0:
            out = _incremental(db._pool.connection, row, http, wait)
        if out is None:
            out = _full(db._pool.connection, row, http)
        return {"outcome": "ok", **out}
    except _Superseded:
        return {"outcome": "superseded"}
    except CapmeshError as e:
        with db._pool.connection() as conn:
            _record_error(conn, row, e.code)
            conn.commit()
        return {"outcome": "error", "error_code": e.code}
    except Exception as e:  # noqa: BLE001 - a fixed code; driver or transport text never leaves
        logger.warning("capmesh sync failed: %s", type(e).__name__)
        try:
            with db._pool.connection() as conn:
                _record_error(conn, row, "capmesh_sync_failed")
                conn.commit()
        except Exception:  # noqa: BLE001
            pass
        return {"outcome": "error", "error_code": "capmesh_sync_failed"}


def sync(db: Any, org: str = ORG, *, wait: int = 0, manual: bool = False, http: Optional[_Http] = None,
         audit: bool = True) -> dict:
    """One sync of the organization's registry: the change feed from the cursor (long-poll up to `wait` seconds),
    else the snapshot. Single-flight per registry (a second caller answers `busy`). Never raises for CapMesh
    failures: they are recorded (fixed error code, backoff, breaker) and the last good state stays in force."""
    if db is None or not hasattr(db, "_pool"):
        return {"outcome": "error", "error_code": "no_database"}
    with db._pool.connection() as conn:
        row = get(conn, org)
        conn.rollback()
    if row is None:
        return {"outcome": "not_configured"}
    if not row["enabled"] and not manual:
        return {"outcome": "disabled"}
    lock = _flight(row["registry_id"])  # in-process fast path; the advisory lock below is the cross-process one
    if not lock.acquire(blocking=False):
        return {"outcome": "busy"}
    started = time.time()
    try:
        with _cluster_flight(db, row["registry_id"]) as taken:
            if not taken:
                return {"outcome": "busy"}
            result = _run(db, row, http, wait)
    finally:
        lock.release()
    result["duration_ms"] = int((time.time() - started) * 1000)
    if audit and (manual or result["outcome"] != "ok" or result.get("changed")):
        _audit(db, "capmesh_sync", row["registry_id"], "system:capmesh" if not manual else None, result)
    return result


def _audit(db: Any, action: str, resource: str, actor: Optional[str], result: dict) -> None:
    """A content-free audit row: outcome, counts, generation, error code. Never a URL, token or capability name."""
    keys = ("outcome", "mode", "generation", "changed", "applications_bumped", "mapped", "inserted", "unknown",
            "refused", "relocated", "relocation_refused", "skipped", "error_code")
    detail = " ".join(f"{k}={result[k]}" for k in keys if result.get(k) is not None)
    try:
        if actor is not None:
            db.log_audit(action=action, resource_id=resource, ip_address="", user_agent="", actor=actor, detail=detail)
    except Exception as e:  # noqa: BLE001 - auditing never breaks a sync
        logger.warning("capmesh audit failed: %s", type(e).__name__)


# --- the worker --------------------------------------------------------------------------------------------------

class CapmeshWorker:
    """The background follower (shared mode, writable database only): one daemon thread. Each pass runs `sync` for
    the organization's registry when it is enabled and due (next_at, the breaker); the change feed is long-polled
    (`wait`), so a suspension arrives within one generation. Never raises; stops on `stop()`."""

    def __init__(self, get_db: Callable[[], Any], *, org: str = ORG, idle_s: float = 5.0, wait_s: int = LONG_POLL_S):
        self.get_db, self.org, self.idle_s, self.wait_s = get_db, org, idle_s, wait_s
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.last: Optional[dict] = None

    def due(self) -> bool:
        db = self.get_db()
        if db is None or getattr(db, "read_only", False) or not hasattr(db, "_pool"):
            return False
        with db._pool.connection() as conn:
            if conn.execute("SELECT to_regclass('cc_capmesh_registries')").fetchone()[0] is None:
                conn.rollback()
                return False
            r = conn.execute("""SELECT enabled, next_at IS NULL OR next_at <= NOW(),
                                breaker_open_until IS NULL OR breaker_open_until <= NOW(), generation > 0 AND failures = 0
                                FROM cc_capmesh_registries WHERE org_id=%s""", (self.org,)).fetchone()
            conn.rollback()
        # a healthy registry with a cursor is followed continuously (the long-poll paces it); the interval paces the
        # first snapshot and the retries after a failure (backoff, breaker)
        return bool(r and r[0] and r[2] and (r[1] or r[3]))

    def step(self) -> Optional[dict]:
        try:
            if not self.due():
                return None
            out = sync(self.get_db(), self.org, wait=self.wait_s)
            self.last = out
            return out
        except Exception as e:  # noqa: BLE001 - the loop never dies; only the type is logged
            logger.warning("capmesh worker step failed: %s", type(e).__name__)
            return None

    def _run(self) -> None:
        while not self._stop.is_set():
            out = self.step()
            if out is None or out.get("outcome") != "ok":
                self._stop.wait(self.idle_s)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="capmesh-sync", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        t, self._thread = self._thread, None
        if t is not None:
            t.join(timeout)
