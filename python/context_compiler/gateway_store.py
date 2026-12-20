"""C3 R3 gateway store (Portkey / LiteLLM, plan 2026-10-22-c3-r3-gateways G2-G26): gateway rows (`cc_gateways`),
per-workspace managed keys (`cc_gateway_workspace_keys`), the gateway-key links (`cc_gateway_keys`, token kind
`gateway_key` in cc_workspace_tokens), per-request records (`cc_request_gateways`), gateway-reported costs
(`cc_gateway_costs`) and reconciliation runs (`cc_gateway_reconciliations`): the `-- C3 R3 gateways` tables of
catalog_store.CATALOG_SCHEMA_SQL. Postgres I/O only: every gateway decision is cc-identity's (contract 3,
`gateway_core`), log parsing and matching are cc-rules' (`reconcile`).

Each function takes the caller's connection and runs in the caller's transaction; the caller commits (and rolls back on
any exception). Refused writes raise GatewayStoreError with a fixed message that never echoes the input.

- Org admins register gateways (the caller checks the role). `base_url` and `admin_url` follow G24: `https://` with a
  host, no userinfo, query or fragment; the host in CC_GATEWAY_ALLOWED_HOSTS; no private, link-local or other
  non-public address literal; loopback (and plain `http://`, loopback only) only with CC_GATEWAY_ALLOW_LOOPBACK_HTTP=1.
- Credentials are references only: `env:CC_GW_SECRET_<NAME>` (a prefix of their own, so a reference can never name a
  configuration variable such as CC_GATEWAY_SECRETS_DIR) or `file:<path inside CC_GATEWAY_SECRETS_DIR>` (the idp_store
  rule). A value is never stored, returned or logged; `resolve_secret` reads one for the host.
- One `outbound` row per install, in `org_default` only (G3; a partial unique index backs the check). `asserted`
  inbound identity is LiteLLM-only and needs an assertion secret; an inbound gateway needs a service principal (G9-G11).
  `litellm_key_header_name` is the deployment's own LiteLLM key header (an HTTP token name, stored lowercase), which
  the host strips like the standard credential headers (E1).
- Every gateway write bumps `cc_catalog_meta.version`; a write that takes something away also withdraws
  (`cc_auth_meta.epoch` bump and `NOTIFY cc_auth`): disabling inbound or outbound, a change of mode
  (`outbound_credentials`, `inbound_identity`), CIDR narrowing, a URL, credential-reference, principal or key-header
  change, a replaced or removed workspace key, a revoked gateway key, a delete. A principal change or a delete also
  revokes the gateway's live keys.
- Records (G26): `correlation` is `merged` only where AQ merged `cc_request_id` into the gateway's metadata header;
  reconciliation trusts a gateway row's `cc_request_id` only for those requests (`merged_metadata`).
- Retention: request records and gateway costs are purged after 90 days, reconciliation runs after 90 days
  (metrics.postgres.RETENTION_FIXED_DAYS), whatever the general retention."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets
from datetime import datetime, timezone
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

from context_compiler import idp_store, workspace_store as ws
from context_compiler.catalog_store import NAME_RE, CatalogWriteError, _bump
from context_compiler.mcp_store import _host_ip, _link_local, _loopback, address_allowed

SECRET_ENV_PREFIX = "CC_GW_SECRET_"
SECRETS_DIR_ENV = "CC_GATEWAY_SECRETS_DIR"
#: Optional: comma-separated host suffixes (each starting with '.') a gateway URL host must end with.
ALLOWED_HOSTS_ENV = "CC_GATEWAY_ALLOWED_HOSTS"
#: `1`: loopback gateway URLs (http or https) are allowed (tests, demo). Otherwise refused.
LOOPBACK_ENV = "CC_GATEWAY_ALLOW_LOOPBACK_HTTP"
KINDS = ("litellm", "portkey")
OUTBOUND_MODES = ("managed", "client")
INBOUND_MODES = ("gateway_only", "user_token", "asserted")
DIRECTIONS = ("outbound", "inbound")
CORRELATIONS = ("merged", "unchanged", "none")
VERDICTS = ("ok", "drift", "unknown")
#: The `unknown` codes the same input always gets (a deterministic core refusal, a window that cannot be split under a
#: row limit): such a window is settled (the runner moves on) instead of pulled again forever. A transient failure
#: (timeouts, 5xx, a missing credential, ...) is not settled.
SETTLED_ERRORS = ("pull_too_many_rows", "export_too_large", "too_many_rows", "invalid_cc_rows", "invalid_gw_rows",
                  "invalid_prices", "invalid_params", "duplicate_request_id", "duplicate_gateway_id")
#: Discrepancy classes of a matched pair (G21), and `outside_cc` for an unmatched gateway row made with a key that is not
#: AQ's (traffic that never went through AQ).
CLASSES = ("gateway_cache_hit", "unpriced", "model_mismatch", "token_mismatch", "price_mismatch", "outside_cc")
ROW_ERRORS = ("invalid_cost", "currency")
PORTKEY_ADMIN_URL = "https://api.portkey.ai/v1"
MAX_CIDRS = 32
DISCREPANCIES_MAX_BYTES = 256 * 1024
_FIELDS = ("name", "kind", "base_url", "admin_url", "log_credential_ref", "outbound", "outbound_credentials",
           "default_key_ref", "default_virtual_key_ref", "portkey_config_id", "litellm_key_header_name", "inbound",
           "inbound_identity", "principal_id", "assertion_secret_ref", "source_cidrs")
_REFS = ("log_credential_ref", "default_key_ref", "default_virtual_key_ref", "assertion_secret_ref")
#: Changes that never take anything away: a rename, and the log-pull settings (report-only, G18).
_NON_WITHDRAWING = ("name", "admin_url", "log_credential_ref")
_COLUMNS = ("gateway_id", "org_id") + _FIELDS + ("created_at", "created_by", "updated_at", "updated_by")
_GATEWAY_ID = re.compile(r"gw_[0-9a-f]{16}")
_RECORD_ID = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_ROW_ID = re.compile(r"[A-Za-z0-9_.:/+=-]{1,128}")
_CONFIG_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_MODEL = re.compile(r"[^\x00-\x1f\x7f]{0,128}")
#: RFC 9110 token characters: an HTTP field name.
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}")
#: Header names a key header may not be: hop-by-hop, routing, framing, cookies, AQ's own, and provider headers AQ sets.
_HEADERS_REFUSED = frozenset((
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection", "te", "trailer",
    "trailers", "transfer-encoding", "upgrade", "host", "cookie", "set-cookie", "accept", "accept-encoding",
    "forwarded", "via", "user-agent", "anthropic-version", "anthropic-beta"))
_CIDR = re.compile(r"[0-9A-Fa-f:.]{2,45}(/[0-9]{1,3})?")
_MAX_INT = 2 ** 62


class GatewayStoreError(CatalogWriteError):
    """A gateway write the store refuses; the message is fixed and safe to show (never the input, never a secret)."""


# --- validation ----------------------------------------------------------------------------------------------------

def secret_ref_allowed(ref: Any) -> bool:
    """`env:CC_GW_SECRET_<NAME>` or `file:PATH` inside CC_GATEWAY_SECRETS_DIR (the idp_store rule)."""
    return isinstance(ref, str) and len(ref) <= 512 and idp_store.secret_ref_valid(ref, SECRET_ENV_PREFIX,
                                                                                  SECRETS_DIR_ENV)


def resolve_secret(ref: Any) -> Optional[str]:
    """The secret a reference names (checked again, symlinks resolved); None when invalid, unset or unreadable. Never
    log, store or return the value to a client."""
    return idp_store.read_secret_ref(ref, SECRET_ENV_PREFIX, SECRETS_DIR_ENV)


def host_allowed(hostname: str) -> bool:
    """ALLOWED_HOSTS_ENV: unset or empty allows any host; else the host must end with one of the `.suffix` entries (set
    with no valid entry: none)."""
    raw = os.environ.get(ALLOWED_HOSTS_ENV, "")
    if not raw.strip():
        return True
    suffixes = [e.strip().lower() for e in raw.split(",") if e.strip().startswith(".") and len(e.strip()) > 1]
    name = hostname.lower().rstrip(".")
    return any(name.endswith(s) for s in suffixes)


def check_url(url: Any) -> str:
    """G24 for `base_url` and `admin_url` (the M6 rule with the gateway's own switches): `https://` with a host, no
    userinfo, query or fragment, at most 512 printable characters; the host normalised first (IPv4-mapped IPv6 checked
    as IPv4, non-dotted-decimal numeric IPv4 refused); link-local, unspecified and multicast never; any other address
    literal must be public; loopback (and plain `http://`, loopback only) only with LOOPBACK_ENV=1; the host in
    ALLOWED_HOSTS_ENV. Returns the URL; raises GatewayStoreError (fixed message)."""
    bad = GatewayStoreError("gateway URLs must be https:// with a host and no credentials, query or fragment")
    if not isinstance(url, str) or not url or len(url) > 512 or re.search(r"[\x00-\x20\x7f]", url):
        raise bad
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError on a bad port
        host = parts.hostname or ""
    except ValueError:
        raise bad from None
    if (parts.scheme not in ("https", "http") or not host or "@" in parts.netloc or parts.query or parts.fragment
            or "?" in url or "#" in url):
        raise bad
    try:
        ip = _host_ip(host)
    except ValueError:
        raise bad from None
    if _link_local(ip):
        raise GatewayStoreError("gateway URL hosts must not be link-local")
    loopback = _loopback(host, ip)
    if loopback and os.environ.get(LOOPBACK_ENV, "") != "1":
        raise GatewayStoreError(f"loopback gateway URLs need {LOOPBACK_ENV}=1")
    if parts.scheme == "http" and not loopback:
        raise bad
    if ip is not None and not loopback and not address_allowed(ip, False):
        raise GatewayStoreError("gateway URL addresses must be public addresses")
    if not loopback and not host_allowed(host):
        raise GatewayStoreError(f"gateway URL host is not in {ALLOWED_HOSTS_ENV}")
    return url


def _ref(ref: Any) -> Optional[str]:
    if ref is None:
        return None
    if not secret_ref_allowed(ref):
        raise GatewayStoreError(f"invalid credential reference: use env:{SECRET_ENV_PREFIX}<NAME> or file:<path "
                                f"inside {SECRETS_DIR_ENV}>")
    return ref


def _bool(v: Any, field: str) -> bool:
    if not isinstance(v, bool):
        raise GatewayStoreError(f"{field} must be true or false")
    return v


def _one_of(v: Any, allowed: tuple, field: str) -> str:
    if v not in allowed:
        raise GatewayStoreError(f"{field} must be one of: " + ", ".join(allowed))
    return v


def _key_header(v: Any) -> Optional[str]:
    if v is None:
        return None
    if not isinstance(v, str) or not _HEADER_NAME.fullmatch(v):
        raise GatewayStoreError("litellm_key_header_name must be an HTTP header name of 1-64 characters")
    low = v.lower()
    if low in _HEADERS_REFUSED or low.startswith(("x-cc-", "content-", "proxy-", "sec-")):
        raise GatewayStoreError("litellm_key_header_name must not be a reserved header")
    return low


def _cidrs(v: Any) -> list:
    """Each entry a CIDR or bare address (stored normalised: the network address and its prefix length); at most 32."""
    msg = f"source_cidrs must be a list of at most {MAX_CIDRS} CIDRs or addresses"
    if not isinstance(v, list) or len(v) > MAX_CIDRS:
        raise GatewayStoreError(msg)
    out = []
    for c in v:
        if not isinstance(c, str) or not _CIDR.fullmatch(c):
            raise GatewayStoreError(msg)
        try:
            net = ipaddress.ip_network(c, strict=False)
        except ValueError:
            raise GatewayStoreError(msg) from None
        mapped = getattr(net.network_address, "ipv4_mapped", None)
        if mapped is not None and net.prefixlen >= 96:
            # As cc-identity's source_allowed: a mapped network is the IPv4 network it maps (a mapped source is the
            # IPv4 address it maps), so narrowing compares like with like.
            net = ipaddress.ip_network(f"{mapped}/{net.prefixlen - 96}")
        s = str(net)
        if s not in out:
            out.append(s)
    return out


def _narrowed(old: list, new: list) -> bool:
    """Whether `new` admits less than `old` (empty = any source): some old network is not inside a new one."""
    if not new:
        return False
    if not old:
        return True
    nets = [ipaddress.ip_network(n) for n in new]

    def covered(o: Any) -> bool:
        return any(o.version == n.version and o.subnet_of(n) for n in nets)
    return not all(covered(ipaddress.ip_network(o)) for o in old)


def _principal(conn: Any, pid: Any) -> Optional[str]:
    if pid is None:
        return None
    row = conn.execute("SELECT kind FROM cc_principals WHERE principal_id = %s",
                       (pid if isinstance(pid, str) else "",)).fetchone()
    if row is None or row[0] != "service_principal":
        raise GatewayStoreError("principal_id must be a service principal")
    return pid


def _validate(conn: Any, g: dict, given: Iterable = _FIELDS) -> dict:
    """Normalise and check a full gateway definition `g` (every _FIELDS key present). The environment-dependent checks
    (the URL rule, the secret-reference rule) apply only to the fields in `given` (on an update: the fields being
    set), so a tightened environment never blocks an edit that leaves those fields alone, above all a withdrawal; the
    structural checks always cover the whole row. An absent `admin_url` takes the kind's default (Portkey's log API,
    else the base URL), which follows the URLs already checked."""
    given = set(given)
    if not isinstance(g["name"], str) or not NAME_RE.match(g["name"]) or not g["name"].strip():
        raise GatewayStoreError("name must be 1-128 printable characters")
    g["name"] = g["name"].strip()
    _one_of(g["kind"], KINDS, "kind")
    if "base_url" in given:
        g["base_url"] = check_url(g["base_url"])
    if g["admin_url"] is None:
        g["admin_url"] = PORTKEY_ADMIN_URL if g["kind"] == "portkey" else g["base_url"]
    elif "admin_url" in given:
        g["admin_url"] = check_url(g["admin_url"])
    for k in _REFS:
        if k in given:
            g[k] = _ref(g[k])
    for k in ("outbound", "inbound"):
        _bool(g[k], k)
    _one_of(g["outbound_credentials"], OUTBOUND_MODES, "outbound_credentials")
    _one_of(g["inbound_identity"], INBOUND_MODES, "inbound_identity")
    if g["portkey_config_id"] is not None and (not isinstance(g["portkey_config_id"], str)
                                               or not _CONFIG_ID.fullmatch(g["portkey_config_id"])):
        raise GatewayStoreError("portkey_config_id must be 1-128 of A-Z a-z 0-9 _ . : -")
    g["litellm_key_header_name"] = _key_header(g["litellm_key_header_name"])
    if g["kind"] != "portkey" and (g["portkey_config_id"] is not None or g["default_virtual_key_ref"] is not None):
        raise GatewayStoreError("portkey_config_id and default_virtual_key_ref are for portkey gateways only")
    if g["kind"] != "litellm" and g["litellm_key_header_name"] is not None:
        raise GatewayStoreError("litellm_key_header_name is for litellm gateways only")
    g["source_cidrs"] = _cidrs(g["source_cidrs"])
    g["principal_id"] = _principal(conn, g["principal_id"])
    if g["inbound"] and g["principal_id"] is None:
        raise GatewayStoreError("an inbound gateway needs a service principal")
    if g["inbound_identity"] == "asserted":
        if g["kind"] == "portkey":
            raise GatewayStoreError("asserted identity is refused for portkey gateways (they cannot sign)")
        if g["assertion_secret_ref"] is None:
            raise GatewayStoreError("asserted identity needs an assertion_secret_ref")
    return g


def _gid(gateway_id: Any) -> bool:
    return isinstance(gateway_id, str) and bool(_GATEWAY_ID.fullmatch(gateway_id))


def _iso(v: Any) -> Any:
    return v.isoformat() if isinstance(v, datetime) else v


def _row(r: tuple) -> dict:
    d = dict(zip(_COLUMNS, r))
    d["source_cidrs"] = list(d["source_cidrs"] or [])
    for k in ("created_at", "updated_at"):
        d[k] = _iso(d[k])
    return d


def _outbound_free(conn: Any, gateway_id: str) -> None:
    """At most one outbound row per install (G3); the partial unique index is the backstop."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('cc_gateways_outbound'))")
    if conn.execute("SELECT 1 FROM cc_gateways WHERE outbound AND gateway_id <> %s", (gateway_id,)).fetchone():
        raise GatewayStoreError("another gateway is already the outbound gateway (one per install)")


def _write(conn: Any, sql: str, params: Any) -> None:
    """Run one row write in a savepoint, turning a constraint violation into a fixed message."""
    import psycopg
    try:
        with conn.transaction():
            conn.execute(sql, params)
    except psycopg.errors.UniqueViolation:
        raise GatewayStoreError("a gateway with this name already exists, or another gateway is outbound") from None
    except psycopg.errors.IntegrityError:
        raise GatewayStoreError("the gateway definition is inconsistent") from None


# --- gateways ------------------------------------------------------------------------------------------------------

def create_gateway(conn: Any, org_id: str, fields: dict, actor: str) -> str:
    """Register a gateway in `org_id`; returns `gw_<16 hex>`. Bumps the version (a new gateway takes nothing away)."""
    if not isinstance(fields, dict) or set(fields) - set(_FIELDS):
        raise GatewayStoreError("unknown gateway field")
    if not isinstance(org_id, str) or conn.execute("SELECT 1 FROM cc_organizations WHERE org_id = %s",
                                                   (org_id,)).fetchone() is None:
        raise GatewayStoreError("unknown organization")
    g = {"name": None, "kind": None, "base_url": None, "admin_url": None, "log_credential_ref": None,
         "outbound": False, "outbound_credentials": "managed", "default_key_ref": None,
         "default_virtual_key_ref": None, "portkey_config_id": None, "litellm_key_header_name": None,
         "inbound": False, "inbound_identity": "gateway_only", "principal_id": None, "assertion_secret_ref": None,
         "source_cidrs": [], **fields}
    g = _validate(conn, g)
    gid = "gw_" + secrets.token_hex(8)
    if g["outbound"]:
        if org_id != "org_default":
            raise GatewayStoreError("the outbound gateway must belong to the default organization")
        _outbound_free(conn, gid)
    who = str(actor)[:255]
    _write(conn, f"""INSERT INTO cc_gateways (gateway_id, org_id, {', '.join(_FIELDS)}, created_by, updated_by)
                     VALUES (%s, %s, {', '.join(['%s'] * len(_FIELDS))}, %s, %s)""",
           (gid, org_id, *[g[k] for k in _FIELDS], who, who))
    _bump(conn)
    return gid


def get_gateway(conn: Any, gateway_id: Any) -> Optional[dict]:
    if not _gid(gateway_id):
        return None
    r = conn.execute(f"SELECT {', '.join(_COLUMNS)} FROM cc_gateways WHERE gateway_id = %s", (gateway_id,)).fetchone()
    return None if r is None else _row(r)


def list_gateways(conn: Any, org_id: Optional[str] = None) -> list:
    """Every gateway (of one org, when given), by name: references only, never a secret value."""
    rows = conn.execute(f"""SELECT {', '.join(_COLUMNS)} FROM cc_gateways
                            WHERE (%(o)s::text IS NULL OR org_id = %(o)s::text) ORDER BY org_id, name, gateway_id""",
                        {"o": org_id}).fetchall()
    return [_row(r) for r in rows]


def _revoke_keys(conn: Any, gateway_id: str, actor: str, reason: str) -> int:
    return conn.execute("""UPDATE cc_workspace_tokens SET revoked_at = NOW(), revoked_by = %s, revoke_reason = %s
                           WHERE revoked_at IS NULL AND token_id IN
                                 (SELECT token_id FROM cc_gateway_keys WHERE gateway_id = %s)""",
                        (str(actor)[:255], reason, gateway_id)).rowcount


def update_gateway(conn: Any, gateway_id: str, changes: dict, actor: str) -> bool:
    """Change any of the gateway's fields (not its id or org). True when something changed; False when there is no
    such gateway or nothing changed. Withdraws unless only the name, `admin_url` or `log_credential_ref` changed or
    the change only widens (enables inbound or outbound, widens the CIDRs); a principal change revokes the live keys."""
    if not isinstance(changes, dict) or not changes or set(changes) - set(_FIELDS):
        raise GatewayStoreError("only the gateway's fields may change: " + ", ".join(_FIELDS))
    if not _gid(gateway_id):
        return False
    r = conn.execute(f"SELECT {', '.join(_COLUMNS)} FROM cc_gateways WHERE gateway_id = %s FOR UPDATE",
                     (gateway_id,)).fetchone()
    if r is None:
        return False
    cur = _row(r)
    old = {k: cur[k] for k in _FIELDS}
    new = {**old, **changes}
    if "kind" in changes and changes["kind"] != old["kind"] and "admin_url" not in changes:
        new["admin_url"] = None  # a kind change takes the new kind's default log API unless it sets one
    new = _validate(conn, new, changes)
    changed = [k for k in _FIELDS if new[k] != old[k]]
    if not changed:
        return False
    if new["outbound"]:
        if cur["org_id"] != "org_default":
            raise GatewayStoreError("the outbound gateway must belong to the default organization")
        _outbound_free(conn, gateway_id)
    _write(conn, f"""UPDATE cc_gateways SET {', '.join(f'{k} = %s' for k in _FIELDS)}, updated_at = NOW(),
                     updated_by = %s WHERE gateway_id = %s""",
           (*[new[k] for k in _FIELDS], str(actor)[:255], gateway_id))
    widening = {"inbound": not old["inbound"] and new["inbound"],
                "outbound": not old["outbound"] and new["outbound"],
                "source_cidrs": not _narrowed(old["source_cidrs"], new["source_cidrs"])}
    withdrawing = [k for k in changed if k not in _NON_WITHDRAWING and not widening.get(k, False)]
    if "principal_id" in changed:
        _revoke_keys(conn, gateway_id, actor, "gateway_principal_changed")
    _bump(conn)
    if withdrawing:
        ws.withdraw(conn)
    return True


def delete_gateway(conn: Any, gateway_id: str, actor: str) -> bool:
    """Delete a gateway: its live keys are revoked, its workspace keys, key links, costs and reconciliation runs
    removed (request records age out). Bumps the version and withdraws. False when there is no such gateway."""
    if not _gid(gateway_id) or conn.execute("SELECT 1 FROM cc_gateways WHERE gateway_id = %s FOR UPDATE",
                                            (gateway_id,)).fetchone() is None:
        return False
    _revoke_keys(conn, gateway_id, actor, "gateway_deleted")
    for t in ("cc_gateway_keys", "cc_gateway_workspace_keys", "cc_gateway_costs", "cc_gateway_reconciliations",
              "cc_gateways"):
        conn.execute(f"DELETE FROM {t} WHERE gateway_id = %s", (gateway_id,))
    _bump(conn)
    ws.withdraw(conn)
    return True


def read_gateways(conn: Any) -> dict:
    """For the proxy snapshot (read in its transaction): `{"gateways": [<gateway row> + "workspace_keys":
    {workspace_id: {"key_ref", "virtual_key_ref"}}]}`, by org and name. References only, never a secret value."""
    keys: dict = {}
    for g, w, k, v in conn.execute("""SELECT gateway_id, workspace_id, key_ref, virtual_key_ref
                                      FROM cc_gateway_workspace_keys ORDER BY 1, 2""").fetchall():
        keys.setdefault(g, {})[w] = {"key_ref": k, "virtual_key_ref": v}
    out = []
    for g in list_gateways(conn):
        g["workspace_keys"] = keys.get(g["gateway_id"], {})
        out.append(g)
    return {"gateways": out}


# --- workspace keys (managed mode) -----------------------------------------------------------------------------------

def _gateway_for_update(conn: Any, gateway_id: Any) -> tuple:
    row = conn.execute("SELECT org_id, kind, principal_id FROM cc_gateways WHERE gateway_id = %s FOR UPDATE",
                       (gateway_id if _gid(gateway_id) else "",)).fetchone()
    if row is None:
        raise GatewayStoreError("unknown gateway")
    return row


def _workspace_in(conn: Any, workspace_id: Any, org_id: str) -> None:
    row = conn.execute("SELECT org_id FROM cc_workspaces WHERE workspace_id = %s",
                       (workspace_id if isinstance(workspace_id, str) else "",)).fetchone()
    if row is None or row[0] != org_id:
        raise GatewayStoreError("unknown workspace in the gateway's organization")


def set_workspace_key(conn: Any, gateway_id: str, workspace_id: str, key_ref: str, virtual_key_ref: Optional[str],
                      actor: str) -> None:
    """The managed gateway key (and, Portkey only, virtual key) a workspace's requests carry (G4). A new key bumps the
    version; a replaced one also withdraws."""
    org_id, kind, _ = _gateway_for_update(conn, gateway_id)
    _workspace_in(conn, workspace_id, org_id)
    if key_ref is None:
        raise GatewayStoreError("a workspace key needs a key_ref")
    key_ref, virtual_key_ref = _ref(key_ref), _ref(virtual_key_ref)
    if virtual_key_ref is not None and kind != "portkey":
        raise GatewayStoreError("virtual keys are for portkey gateways only")
    old = conn.execute("""SELECT key_ref, virtual_key_ref FROM cc_gateway_workspace_keys
                          WHERE gateway_id = %s AND workspace_id = %s""", (gateway_id, workspace_id)).fetchone()
    if old is not None and tuple(old) == (key_ref, virtual_key_ref):
        return
    conn.execute("""INSERT INTO cc_gateway_workspace_keys (gateway_id, workspace_id, key_ref, virtual_key_ref,
                    updated_by) VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (gateway_id, workspace_id) DO UPDATE SET key_ref = EXCLUDED.key_ref,
                    virtual_key_ref = EXCLUDED.virtual_key_ref, updated_at = NOW(), updated_by = EXCLUDED.updated_by""",
                 (gateway_id, workspace_id, key_ref, virtual_key_ref, str(actor)[:255]))
    _bump(conn)
    if old is not None:
        ws.withdraw(conn)


def remove_workspace_key(conn: Any, gateway_id: str, workspace_id: str, actor: str) -> bool:
    """Remove a workspace's managed key (withdraws). False when there is none."""
    if not _gid(gateway_id) or not isinstance(workspace_id, str):
        return False
    n = conn.execute("DELETE FROM cc_gateway_workspace_keys WHERE gateway_id = %s AND workspace_id = %s",
                     (gateway_id, workspace_id)).rowcount
    if n:
        _bump(conn)
        ws.withdraw(conn)
    return bool(n)


def list_workspace_keys(conn: Any, gateway_id: str) -> list:
    rows = conn.execute("""SELECT gateway_id, workspace_id, key_ref, virtual_key_ref FROM cc_gateway_workspace_keys
                           WHERE gateway_id = %s ORDER BY workspace_id""",
                        (gateway_id if _gid(gateway_id) else "",)).fetchall()
    return [{"gateway_id": g, "workspace_id": w, "key_ref": k, "virtual_key_ref": v} for g, w, k, v in rows]


# --- gateway keys (token kind gateway_key, G9) -----------------------------------------------------------------------

def issue_gateway_key(conn: Any, gateway_id: str, workspace_id: str, name: str, actor: str, *,
                      expires_days: Optional[int] = None) -> dict:
    """Mint a `gateway_key` for the gateway's service principal in `workspace_id` (of the gateway's org, where the
    principal is a member): `{"token", "token_id", "prefix", "expires_at"}`, the token shown only here. At most 90 days
    (default 30) and 2 live keys per gateway (workspace_store.create_token)."""
    org_id, _, principal = _gateway_for_update(conn, gateway_id)
    if principal is None:
        raise GatewayStoreError("the gateway has no service principal")
    _workspace_in(conn, workspace_id, org_id)
    member = conn.execute("""SELECT 1 FROM cc_workspace_members m WHERE m.workspace_id = %(w)s
                             AND (m.principal_id = %(p)s OR m.principal_id IN (
                                 SELECT gm.group_id FROM cc_group_members gm JOIN cc_principals gp
                                 ON gp.principal_id = gm.group_id
                                 WHERE gm.member_id = %(p)s AND gp.kind = 'group' AND gp.status = 'active'))""",
                          {"w": workspace_id, "p": principal}).fetchone()
    if member is None:
        raise GatewayStoreError("the gateway's service principal is not a member of this workspace")
    try:
        return ws.create_token(conn, workspace_id, principal, name, expires_days, actor=actor, kind="gateway_key",
                               gateway_id=gateway_id)
    except ws.TokenCapError:
        raise GatewayStoreError("at most 2 live keys per gateway") from None
    except ws.WorkspaceWriteError as e:
        raise GatewayStoreError(str(e)) from None


def revoke_gateway_key(conn: Any, gateway_id: str, token_id: str, actor: str) -> bool:
    """Revoke one of the gateway's keys (withdraws). False when it is not a live key of this gateway."""
    if not _gid(gateway_id) or not isinstance(token_id, str):
        return False
    if conn.execute("SELECT 1 FROM cc_gateway_keys WHERE token_id = %s AND gateway_id = %s",
                    (token_id, gateway_id)).fetchone() is None:
        return False
    return ws.revoke_token(conn, token_id, actor, "gateway_key_revoked")


def list_gateway_keys(conn: Any, gateway_id: str) -> list:
    """The gateway's keys, newest first: metadata only (never a secret or hash)."""
    rows = conn.execute("""SELECT t.token_id, t.prefix, t.name, t.workspace_id, t.created_at, t.created_by,
                                  t.expires_at, t.last_used_at, t.revoked_at,
                                  CASE WHEN t.revoked_at IS NOT NULL THEN 'revoked'
                                       WHEN t.expires_at <= NOW() THEN 'expired' ELSE 'active' END
                           FROM cc_gateway_keys gk JOIN cc_workspace_tokens t ON t.token_id = gk.token_id
                           WHERE gk.gateway_id = %s ORDER BY t.created_at DESC, t.token_id""",
                        (gateway_id if _gid(gateway_id) else "",)).fetchall()
    keys = ("token_id", "prefix", "name", "workspace_id", "created_at", "created_by", "expires_at", "last_used_at",
            "revoked_at", "status")
    return [{k: _iso(v) for k, v in zip(keys, r)} for r in rows]


def inbound_principal(conn: Any, principal_id: Any) -> Optional[dict]:
    """For the inbound gateway path (G10-G12): `{"kind", "status", "groups", "memberships", "member_of"}` of a
    principal (the gateway service principal, or an asserted person), None when unknown. `memberships` (with `via`,
    own and through active groups) and `member_of` (sorted workspace ids) cover **active** workspaces only, so an
    archived workspace is never one a gateway call can act in. One read, no secret."""
    if not isinstance(principal_id, str) or not principal_id:
        return None
    facts = ws.principal_facts(conn, principal_id)
    if facts is None:
        return None
    ids = sorted({m.get("workspace") for m in facts["memberships"] if isinstance(m, dict) and m.get("workspace")})
    active = {r[0] for r in conn.execute("SELECT workspace_id FROM cc_workspaces WHERE workspace_id = ANY(%s) "
                                         "AND status = 'active'", (ids,)).fetchall()} if ids else set()
    memberships = [m for m in facts["memberships"] if isinstance(m, dict) and m.get("workspace") in active]
    return {"kind": facts["kind"], "status": facts["status"], "groups": list(facts["groups"]),
            "memberships": memberships, "member_of": sorted(active)}


# --- request records (G26) ------------------------------------------------------------------------------------------

def _rid(v: Any) -> bool:
    return isinstance(v, str) and bool(_RECORD_ID.fullmatch(v))


def _count(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 <= v < _MAX_INT


def record_request_gateways(conn: Any, rows: Iterable) -> int:
    """Insert per-request gateway records `{request_id, gateway_id, direction, gateway_call_id?, correlation?
    ('merged' | 'unchanged' | 'none', default 'none'), provisional_cost_micros?, gateway_cache_hit?, relay_of?}`
    (written off the request path, in batches). A malformed row is dropped (never stored half-valid); a request
    already recorded is kept as first written. Returns the rows inserted."""
    good = []
    for r in rows or ():
        if not isinstance(r, dict):
            continue
        call, corr = r.get("gateway_call_id"), r.get("correlation", "none")
        cost, hit, relay = r.get("provisional_cost_micros"), r.get("gateway_cache_hit", False), r.get("relay_of")
        if (not _rid(r.get("request_id")) or not _gid(r.get("gateway_id")) or r.get("direction") not in DIRECTIONS
                or corr not in CORRELATIONS or not isinstance(hit, bool)
                or (call is not None and not (isinstance(call, str) and _ROW_ID.fullmatch(call)))
                or (cost is not None and not _count(cost)) or (relay is not None and not _rid(relay))):
            continue
        good.append((r["request_id"], r["gateway_id"], r["direction"], call, corr, cost, hit, relay))
    n = 0
    for g in good:
        n += conn.execute("""INSERT INTO cc_request_gateways (request_id, gateway_id, direction, gateway_call_id,
                             correlation, provisional_cost_micros, gateway_cache_hit, relay_of)
                             VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (request_id) DO NOTHING""",
                          g).rowcount
    return n


def read_request_gateways(conn: Any, gateway_id: str, start: Optional[datetime] = None,
                          end: Optional[datetime] = None) -> list:
    """The gateway's request records in `[start, end)` (None: open), oldest first. `merged_metadata` is true only where
    AQ merged `cc_request_id` into the gateway's metadata header (the only rows whose gateway-side id is trusted)."""
    rows = conn.execute("""SELECT request_id, direction, gateway_call_id, correlation, provisional_cost_micros,
                                  gateway_cache_hit, relay_of, created_at FROM cc_request_gateways
                           WHERE gateway_id = %(g)s AND (%(s)s::timestamptz IS NULL OR created_at >= %(s)s)
                             AND (%(e)s::timestamptz IS NULL OR created_at < %(e)s)
                           ORDER BY created_at, request_id""",
                        {"g": gateway_id if _gid(gateway_id) else "", "s": start, "e": end}).fetchall()
    keys = ("request_id", "direction", "gateway_call_id", "correlation", "provisional_cost_micros",
            "gateway_cache_hit", "relay_of", "created_at")
    out = []
    for r in rows:
        d = {k: _iso(v) for k, v in zip(keys, r)}
        d["merged_metadata"] = d["correlation"] == "merged"
        out.append(d)
    return out


# --- gateway costs and reconciliations -------------------------------------------------------------------------------

def _cost_row(r: Any) -> Optional[tuple]:
    """A `reconcile.parse_logs` row (GwRow shape) as column values; None when malformed."""
    if not isinstance(r, dict):
        return None
    gw_id, call, req, model = r.get("gw_id"), r.get("call_id"), r.get("cc_request_id"), r.get("model", "")
    toks = [r.get(k) for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens")]
    cost, err, hit, at = r.get("cost_micros"), r.get("error"), r.get("cache_hit"), r.get("at_ms")
    if (not isinstance(gw_id, str) or not _ROW_ID.fullmatch(gw_id)
            or (call is not None and not (isinstance(call, str) and _ROW_ID.fullmatch(call)))
            or (req is not None and not _rid(req)) or not isinstance(model, str) or not _MODEL.fullmatch(model)
            or not all(_count(t) for t in toks) or not isinstance(hit, bool) or not _count(at)
            or (cost is None) == (err is None) or (cost is not None and not _count(cost))
            or (err is not None and err not in ROW_ERRORS)):
        return None
    when = datetime.fromtimestamp(at / 1000, timezone.utc)
    return (gw_id, call, req, model, *toks, cost, "USD" if err != "currency" else "", err, hit, when)


def upsert_gateway_costs(conn: Any, gateway_id: str, rows: Iterable) -> int:
    """Store gateway log rows (allow-listed fields only, `reconcile.parse_logs` output) for a gateway; a row seen again
    replaces its figures (match results kept). A malformed row is dropped. Returns the rows written."""
    if not _gid(gateway_id):
        raise GatewayStoreError("unknown gateway")
    n = 0
    for r in rows or ():
        v = _cost_row(r)
        if v is None:
            continue
        n += conn.execute("""INSERT INTO cc_gateway_costs (gateway_id, gw_row_id, call_id, cc_request_id, model, input,
                             cache_read, cache_write, output, cost_micros, currency, error, cache_hit, at)
                             VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                             ON CONFLICT (gateway_id, gw_row_id) DO UPDATE SET call_id = EXCLUDED.call_id,
                             cc_request_id = EXCLUDED.cc_request_id, model = EXCLUDED.model, input = EXCLUDED.input,
                             cache_read = EXCLUDED.cache_read, cache_write = EXCLUDED.cache_write,
                             output = EXCLUDED.output, cost_micros = EXCLUDED.cost_micros,
                             currency = EXCLUDED.currency, error = EXCLUDED.error, cache_hit = EXCLUDED.cache_hit,
                             at = EXCLUDED.at""", (gateway_id, *v)).rowcount
    return n


def set_cost_matches(conn: Any, gateway_id: str, matches: Iterable) -> int:
    """Record reconciliation results per gateway row `{gw_id, matched_request_id (None: unmatched), class (None or one
    of CLASSES)}`. Returns the rows updated."""
    vals = []
    for m in matches or ():
        if not isinstance(m, dict) or not isinstance(m.get("gw_id"), str) or not _ROW_ID.fullmatch(m["gw_id"]):
            raise GatewayStoreError("each match needs a gateway row id")
        req, cls = m.get("matched_request_id"), m.get("class")
        if (req is not None and not _rid(req)) or (cls is not None and cls not in CLASSES):
            raise GatewayStoreError("a match names a request id and a known class")
        vals.append((req, cls, gateway_id, m["gw_id"]))
    n = 0
    for v in vals:
        n += conn.execute("""UPDATE cc_gateway_costs SET matched_request_id = %s, class = %s
                             WHERE gateway_id = %s AND gw_row_id = %s""", v).rowcount
    return n


def read_gateway_costs(conn: Any, gateway_id: str, start: Optional[datetime] = None, end: Optional[datetime] = None,
                       *, unmatched_only: bool = False) -> list:
    """The gateway's cost rows with `at` in `[start, end)`, oldest first, in GwRow shape plus `matched_request_id` and
    `class`; `unmatched_only` keeps rows with no matched request."""
    rows = conn.execute("""SELECT gw_row_id, call_id, cc_request_id, model, input, cache_read, cache_write, output,
                                  cost_micros, error, cache_hit, at, matched_request_id, class
                           FROM cc_gateway_costs WHERE gateway_id = %(g)s
                             AND (%(s)s::timestamptz IS NULL OR at >= %(s)s)
                             AND (%(e)s::timestamptz IS NULL OR at < %(e)s)
                             AND (NOT %(u)s OR matched_request_id IS NULL)
                           ORDER BY at, gw_row_id""",
                        {"g": gateway_id if _gid(gateway_id) else "", "s": start, "e": end,
                         "u": bool(unmatched_only)}).fetchall()
    out = []
    for (gw, call, req, model, i, cr, cw, o, cost, err, hit, at, matched, cls) in rows:
        out.append({"gw_id": gw, "call_id": call, "cc_request_id": req, "model": model, "input_tokens": i,
                    "cache_read_tokens": cr, "cache_write_tokens": cw, "output_tokens": o, "cost_micros": cost,
                    "error": err, "cache_hit": hit, "at_ms": int(at.timestamp() * 1000),
                    "matched_request_id": matched, "class": cls})
    return out


def _aware(v: Any) -> bool:
    return isinstance(v, datetime) and v.tzinfo is not None


def record_reconciliation(conn: Any, gateway_id: str, direction: str, window_start: datetime, window_end: datetime,
                          totals: Any, classes: Any, discrepancies: Any, verdict: str, error: Optional[str]) -> str:
    """Store one reconciliation run (G21); returns `gr_<16 hex>`. `discrepancies` at most 256 KiB of JSON (the job
    trims the list first); `error` a fixed code for an `unknown` verdict."""
    if not _gid(gateway_id):
        raise GatewayStoreError("unknown gateway")
    _one_of(direction, DIRECTIONS, "direction")
    _one_of(verdict, VERDICTS, "verdict")
    if not _aware(window_start) or not _aware(window_end) or window_end < window_start:
        raise GatewayStoreError("the window must be two aware timestamps, start before end")
    if error is not None and not (isinstance(error, str) and re.fullmatch(r"[a-z_]{1,64}", error)):
        raise GatewayStoreError("error must be a fixed code")
    if not isinstance(totals, dict) or not isinstance(classes, dict) or not isinstance(discrepancies, list):
        raise GatewayStoreError("totals and classes are objects, discrepancies a list")
    try:
        t, c, d = (json.dumps(x, sort_keys=True, allow_nan=False) for x in (totals, classes, discrepancies))
    except (TypeError, ValueError):
        raise GatewayStoreError("totals, classes and discrepancies must be plain JSON") from None
    if len(d.encode("utf-8")) > DISCREPANCIES_MAX_BYTES:
        raise GatewayStoreError("discrepancies must be at most 256 KiB")
    run_id = "gr_" + secrets.token_hex(8)
    conn.execute("""INSERT INTO cc_gateway_reconciliations (run_id, gateway_id, direction, window_start, window_end,
                    totals, classes, discrepancies, verdict, error)
                    VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s)""",
                 (run_id, gateway_id, direction, window_start, window_end, t, c, d, verdict, error))
    return run_id


def list_reconciliations(conn: Any, gateway_id: str, limit: int = 50) -> list:
    """The gateway's newest reconciliation runs first (at most `limit`, 1-500)."""
    limit = limit if isinstance(limit, int) and not isinstance(limit, bool) and 1 <= limit <= 500 else 50
    rows = conn.execute("""SELECT run_id, direction, window_start, window_end, totals, classes, discrepancies,
                                  verdict, error, created_at FROM cc_gateway_reconciliations WHERE gateway_id = %s
                           ORDER BY created_at DESC, run_id LIMIT %s""",
                        (gateway_id if _gid(gateway_id) else "", limit)).fetchall()
    keys = ("run_id", "direction", "window_start", "window_end", "totals", "classes", "discrepancies", "verdict",
            "error", "created_at")
    return [{k: _iso(v) for k, v in zip(keys, r)} for r in rows]


def reconciliations_since(conn: Any, gateway_id: str, since: Optional[datetime], *, limit: int,
                          discrepancies: bool = False) -> tuple:
    """The gateway's runs whose window ends at or after `since` (None: all), newest window first, at most `limit`
    (1-10000): `(rows, truncated)`, `truncated` when more runs are in the window. The window and the cap are applied
    in SQL; the discrepancies column is read only with `discrepancies`."""
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 10000:
        raise GatewayStoreError("limit must be 1-10000")
    if since is not None and not _aware(since):
        raise GatewayStoreError("since must be an aware timestamp")
    keys = ("run_id", "direction", "window_start", "window_end", "totals", "classes", "verdict", "error",
            "created_at") + (("discrepancies",) if discrepancies else ())
    rows = conn.execute(f"""SELECT {', '.join(keys)} FROM cc_gateway_reconciliations
                            WHERE gateway_id = %s AND (%s::timestamptz IS NULL OR window_end >= %s::timestamptz)
                            ORDER BY window_end DESC, run_id LIMIT %s""",
                        (gateway_id if _gid(gateway_id) else "", since, since, limit + 1)).fetchall()
    return [{k: _iso(v) for k, v in zip(keys, r)} for r in rows[:limit]], len(rows) > limit


def last_window_end(conn: Any, gateway_id: str, direction: str, *, settled_only: bool = False) -> Optional[datetime]:
    """The end of the gateway's newest reconciled window in `direction` (None: never run). With `settled_only`, runs
    whose verdict is `unknown` (the log pull failed) are left out: the next run starts there, so a failed window is
    pulled again. An `unknown` run with a code in SETTLED_ERRORS is settled (pulling it again gives the same)."""
    row = conn.execute("""SELECT MAX(window_end) FROM cc_gateway_reconciliations
                          WHERE gateway_id = %s AND direction = %s
                            AND (NOT %s OR verdict <> 'unknown' OR error = ANY(%s))""",
                       (gateway_id if _gid(gateway_id) else "", direction, bool(settled_only),
                        list(SETTLED_ERRORS))).fetchone()
    return row[0] if row else None


def last_window(conn: Any, gateway_id: str, direction: str, *, settled_only: bool = False) -> Optional[tuple]:
    """`(window_start, window_end)` of the gateway's newest reconciled window in `direction` (the one ending last;
    None: never run). `settled_only` leaves out `unknown` runs, as last_window_end."""
    row = conn.execute("""SELECT window_start, window_end FROM cc_gateway_reconciliations
                          WHERE gateway_id = %s AND direction = %s
                            AND (NOT %s OR verdict <> 'unknown' OR error = ANY(%s))
                          ORDER BY window_end DESC, window_start LIMIT 1""",
                       (gateway_id if _gid(gateway_id) else "", direction, bool(settled_only),
                        list(SETTLED_ERRORS))).fetchone()
    return (row[0], row[1]) if row else None


def known_cost_rows(conn: Any, gateway_id: str, gw_row_ids: Iterable) -> set:
    """Which of these gateway row ids are already stored for the gateway."""
    ids = [i for i in gw_row_ids or () if isinstance(i, str)]
    if not ids or not _gid(gateway_id):
        return set()
    return {r[0] for r in conn.execute("""SELECT gw_row_id FROM cc_gateway_costs
                                          WHERE gateway_id = %s AND gw_row_id = ANY(%s)""", (gateway_id, ids))}


#: AQ's side of a reconciliation: one row per recorded gateway request with its usage (summed over the request's
#: usage rows), in cc_rules::reconcile::CcRow order. Ids, model and counts only. The time is the request's arrival
#: (the usage row is written when the reply's usage arrives, a stream's end: created_at - latency_ms), the time a
#: gateway logs as the call's start. The window still selects on created_at.
_CC_ROWS_SQL = """
SELECT g.request_id, g.direction, g.gateway_call_id, g.correlation, g.gateway_cache_hit, g.relay_of,
       (ARRAY_AGG(COALESCE(u.model, '') ORDER BY u.id))[1], SUM(u.input_tokens)::bigint,
       SUM(u.cache_read_tokens)::bigint, SUM(u.cache_write_tokens)::bigint,
       SUM(COALESCE(u.cache_write_1h_tokens, 0))::bigint, SUM(u.output_tokens)::bigint,
       MIN(u.created_at - make_interval(secs => COALESCE(u.latency_ms, 0) / 1000.0))
FROM cc_request_gateways g JOIN cc_llm_usage u ON u.request_id::text = g.request_id
WHERE g.gateway_id = %(g)s AND u.created_at >= %(s)s AND u.created_at < %(e)s
  AND (NOT %(u)s OR NOT EXISTS (SELECT 1 FROM cc_gateway_costs c WHERE c.gateway_id = g.gateway_id
                                                                   AND c.matched_request_id = g.request_id))
GROUP BY g.request_id, g.direction, g.gateway_call_id, g.correlation, g.gateway_cache_hit, g.relay_of
ORDER BY 13, 1"""


def read_cc_rows(conn: Any, gateway_id: str, start: datetime, end: datetime, *, unmatched_only: bool = False) -> list:
    """AQ's requests through the gateway whose usage was recorded in `[start, end)`, oldest first: the
    `reconcile` CcRow fields plus `direction`. `merged_metadata` is true only for correlation `merged` (the only
    requests whose gateway-side `cc_request_id` is trusted); `gateway_cache_hit` is AQ's record of the reply header
    (Portkey's export has no cache status); `relay_of` set marks a relay (left out of the comparison, G15).
    `unmatched_only` keeps requests no stored gateway row is matched to yet (the 24 h re-examination)."""
    if not _gid(gateway_id) or not _aware(start) or not _aware(end):
        return []
    rows = conn.execute(_CC_ROWS_SQL, {"g": gateway_id, "s": start, "e": end, "u": bool(unmatched_only)}).fetchall()
    out = []
    for (rid, direction, call, corr, hit, relay, model, i, cr, cw, cw1h, o, at) in rows:
        out.append({"request_id": rid, "direction": direction, "model": model or "", "input_tokens": int(i or 0),
                    "cache_read_tokens": int(cr or 0), "cache_write_tokens": int(cw or 0),
                    "cache_write_1h_tokens": int(cw1h or 0), "output_tokens": int(o or 0),
                    "at_ms": int(at.timestamp() * 1000), "gateway_call_id": call,
                    "merged_metadata": corr == "merged", "gateway_cache_hit": bool(hit), "relay_of": relay})
    return out
