"""C3 R3 MCP gateway store: gateway rows (`cc_mcp_servers`), observed snapshots (`cc_mcp_snapshots`) and gateway
sessions (`cc_mcp_sessions`), the `-- C3 R3 mcp gateway` tables of catalog_store.CATALOG_SCHEMA_SQL. Postgres I/O
only: the snapshot's canonical form and digest, the diff and every gateway decision are cc-catalog's (contract 6,
`catalog.mcp_snapshot`, `catalog.mcp_probe`, `catalog.mcp_diff`, `catalog.mcp_gate`).

Each function takes the caller's connection and runs in the caller's transaction; the caller commits (and rolls back
on any exception). Refused writes raise McpStoreError with a fixed message that never echoes the input.

- A gateway row references a hand-registered `mcp_server` asset (never a connector's); its name is the path
  `<server>`. Names with `__`, and names one of which could shadow another registered server's keys
  (`mcp__a__b` vs `mcp__a_` ...), compared case-insensitively, are refused.
- Upstream credentials are references only (`env:CC_MCP_SECRET_<NAME>` or `file:<path inside CC_MCP_SECRETS_DIR>`, the
  idp_store rule); a value is never stored, returned or logged.
- State (M10, M11): `pending` (never approved, or reset by an endpoint/credential edit) -> `approved` (a manager
  approved the newest observed digest) -> `quarantined` (a probe saw another digest) -> `approved` again only by a new
  approval. The approved snapshot row holds the approved instructions; `read_servers` loads the digest and the
  instructions together.
- Every server write bumps `cc_catalog_meta.version`; a write that takes something away (quarantine, delete, an
  endpoint/credential edit, an approval replacing the approved definitions) also withdraws: `cc_auth_meta.epoch` bump
  and `NOTIFY cc_auth`, so every replica drops its policy, facts and session caches.
- Sessions (M16): the client holds 32 random bytes (base64url); only its SHA-256 is stored, bound to server,
  workspace, principal and credential. The upstream session id is stored for the gateway and never returned by a
  lookup that does not match every binding."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import secrets
from typing import Any, Optional
from urllib.parse import urlsplit

from context_compiler import catalog, idp_store
from context_compiler.catalog_store import CatalogWriteError, _bump
from context_compiler.workspace_store import withdraw

#: Credential variables are `CC_MCP_SECRET_<NAME>`: a prefix of their own, so a reference can never name one of the
#: gateway's configuration variables (CC_MCP_SECRETS_DIR, CC_MCP_ALLOWED_HOSTS, CC_MCP_ALLOW_LOOPBACK_HTTP,
#: CC_MCP_ALLOWED_ORIGINS, or any CC_MCP_* setting added later) and read its value as a credential.
SECRET_ENV_PREFIX = "CC_MCP_SECRET_"
SECRETS_DIR_ENV = "CC_MCP_SECRETS_DIR"
#: Optional: comma-separated host suffixes (each starting with '.') an upstream endpoint host must end with.
ALLOWED_HOSTS_ENV = "CC_MCP_ALLOWED_HOSTS"
#: `1`: loopback upstreams (http or https) are allowed (tests, demo). Otherwise refused.
LOOPBACK_ENV = "CC_MCP_ALLOW_LOOPBACK_HTTP"
STATUSES = ("pending", "approved", "quarantined")
#: How many observed snapshots a server keeps besides the approved one.
SNAPSHOT_HISTORY = 20
SNAPSHOT_MAX_BYTES = 1024 * 1024
SESSION_IDLE_S = 3600
SESSION_MAX_S = 24 * 3600
#: The exchange settings (a server's `credential_mode = 'exchange'`), column name -> key of the `exchange` dict.
_EXCHANGE_COLS = {"exchange_style": "style", "token_endpoint": "token_endpoint", "exchange_audience": "audience",
                  "exchange_client_id": "client_id", "exchange_secret_ref": "secret_ref"}
EXCHANGE_STYLES = ("entra_obo", "rfc8693")
CREDENTIAL_MODES = ("static", "exchange")
_UPDATABLE = ("endpoint", "credential_ref", "credential_header", "probe_ttl_s", "credential_mode",
              *_EXCHANGE_COLS, "allow_opaque_token")
#: A change to any of these is a change of what the upstream is given: re-probe and re-approve.
_UPSTREAM = ("endpoint", "credential_ref", "credential_header", "credential_mode", *_EXCHANGE_COLS,
             "allow_opaque_token")
_SERVER_ID = re.compile(r"mcp_[0-9a-f]{16}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_SESSION = re.compile(r"[A-Za-z0-9_-]{43}")
_HEADER = re.compile(r"[A-Za-z0-9-]{1,64}")
#: Headers a credential may not be injected as: hop-by-hop, routing, cookies, body framing, MCP's own, and the ones
#: the gateway forwards from the caller (M7).
_HEADERS_REFUSED = frozenset((
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection", "te", "trailer",
    "trailers", "transfer-encoding", "upgrade", "host", "cookie", "set-cookie", "accept", "last-event-id", "forwarded",
    "via"))
_SERVER_COLUMNS = ("s.server_id, s.asset_id, a.name, a.namespace_id, s.endpoint, s.credential_ref, "
                   "s.credential_header, s.probe_ttl_s, s.status, s.approved_digest, s.approved_at, s.approved_by, "
                   "s.created_at, s.created_by, s.credential_mode, s.exchange_style, s.token_endpoint, "
                   "s.exchange_audience, s.exchange_client_id, s.exchange_secret_ref, s.allow_opaque_token")
_SERVER_KEYS = ("server_id", "asset_id", "name", "namespace_id", "endpoint", "credential_ref", "credential_header",
                "probe_ttl_s", "status", "approved_digest", "approved_at", "approved_by", "created_at", "created_by",
                "credential_mode", "exchange_style", "token_endpoint", "exchange_audience", "exchange_client_id",
                "exchange_secret_ref", "allow_opaque_token")


class McpStoreError(CatalogWriteError):
    """A gateway write the store refuses; the message is fixed and safe to show (never the input, never a secret)."""


class EndpointChanged(McpStoreError):
    """The observation was probed against an endpoint that is no longer the server's (an edit raced the probe);
    nothing is written. The gateway drops the probe and probes the current endpoint."""

    def __init__(self) -> None:
        super().__init__("endpoint_changed")


class SnapshotChanged(McpStoreError):
    """The digest to approve is not the newest observation (answered 409 `snapshot_changed`)."""

    def __init__(self) -> None:
        super().__init__("snapshot_changed")


# --- validation ----------------------------------------------------------------------------------------------------

def secret_ref_allowed(ref: Any) -> bool:
    """`env:CC_MCP_SECRET_<NAME>` or `file:PATH` inside CC_MCP_SECRETS_DIR (the idp_store rule)."""
    return isinstance(ref, str) and len(ref) <= 512 and idp_store.secret_ref_valid(ref, SECRET_ENV_PREFIX,
                                                                                  SECRETS_DIR_ENV)


def resolve_secret(ref: Any) -> Optional[str]:
    """The secret a reference names (checked again, symlinks resolved); None when invalid, unset or unreadable. Never
    log, store or return the value to a client."""
    return idp_store.read_secret_ref(ref, SECRET_ENV_PREFIX, SECRETS_DIR_ENV)


def host_allowed(hostname: str) -> bool:
    """ALLOWED_HOSTS_ENV (the connector rule): unset or empty allows any host; else the host must end with one of the
    `.suffix` entries (set with no valid entry: none)."""
    raw = os.environ.get(ALLOWED_HOSTS_ENV, "")
    if not raw.strip():
        return True
    suffixes = [e.strip().lower() for e in raw.split(",") if e.strip().startswith(".") and len(e.strip()) > 1]
    name = hostname.lower().rstrip(".")
    return any(name.endswith(s) for s in suffixes)


def _supported() -> bool:
    """Whether the loaded core answers the outbound contract; without it every address decision refuses (fail closed)."""
    from context_compiler import outbound_url
    return bool(outbound_url._SUPPORTED)


def _host_ip(host: str) -> Any:
    """The host normalised for the address checks (the core's: `cc_catalog::outbound::host_ip`): None for a DNS name,
    else the IP address, with an IPv4-mapped IPv6 literal replaced by its IPv4 address. Raises ValueError for the
    numeric IPv4 forms that resolvers accept but that are not strict dotted-decimal (`2130706433`, `127.1`, `0x7f.1`,
    leading zeros) and for a malformed literal: those are refused outright. A core without the outbound contract
    refuses everything."""
    from context_compiler import _core
    if not _supported():
        raise ValueError("outbound contract missing")
    kind, value = _core.outbound_host_ip(host)
    if kind == "bad":
        raise ValueError("not dotted-decimal")
    return None if kind == "name" else ipaddress.ip_address(value)


def address_allowed(addr: Any, loopback: bool) -> bool:
    """Whether the gateway may connect to the address `addr` (M6; checked at registration for an address literal and
    at connect time for every resolved address): a global unicast address; a loopback address only when `loopback`;
    never private, shared (100.64/10), ULA, link-local, unspecified, multicast, reserved, IPv4-mapped /
    IPv4-compatible IPv6, NAT64 or 6to4 / Teredo, nor anything that does not parse. The rule is the core's
    (`cc_catalog::outbound::address_allowed`); a core without the contract allows nothing."""
    from context_compiler import _core
    return _supported() and bool(_core.outbound_address_allowed(str(addr), bool(loopback)))


def _loopback(host: str, ip: Any) -> bool:
    from context_compiler import _core
    name = host.lower().rstrip(".")
    return name == "localhost" or name.endswith(".localhost") or (ip is not None and _core.outbound_ip_facts(str(ip))[0])


def _link_local(ip: Any) -> bool:
    from context_compiler import _core
    return ip is not None and _core.outbound_ip_facts(str(ip))[1]


def check_endpoint(endpoint: Any) -> str:
    """M6: `https://` with a host, no userinfo, query or fragment, at most 512 printable characters; the host in
    ALLOWED_HOSTS_ENV; the host normalised first (`_host_ip`: IPv4-mapped IPv6 checked as its IPv4 address,
    non-dotted-decimal numeric IPv4 forms refused); link-local, unspecified and multicast literals never; any other
    address literal must pass the connect-time rule (`address_allowed`: no private, shared, ULA, reserved or
    IPv4-embedding forms; internal-network servers are not supported); loopback (and plain `http://`, loopback only)
    only with LOOPBACK_ENV=1. Returns the endpoint; raises McpStoreError (fixed message)."""
    bad = McpStoreError("endpoint must be an https:// URL with a host and no credentials, query or fragment")
    if (not isinstance(endpoint, str) or not endpoint or len(endpoint) > 512
            or re.search(r"[\x00-\x20\x7f]", endpoint)):
        raise bad
    try:
        parts = urlsplit(endpoint)
        parts.port  # noqa: B018 - raises ValueError on a bad port
        host = parts.hostname or ""
    except ValueError:
        raise bad from None
    if (parts.scheme not in ("https", "http") or not host or "@" in parts.netloc or parts.query or parts.fragment
            or "?" in endpoint or "#" in endpoint):
        raise bad
    try:
        ip = _host_ip(host)
    except ValueError:
        raise bad from None
    if _link_local(ip):
        raise McpStoreError("endpoint host must not be link-local")
    loopback = _loopback(host, ip)
    if loopback and os.environ.get(LOOPBACK_ENV, "") != "1":
        raise McpStoreError(f"loopback endpoints need {LOOPBACK_ENV}=1")
    if parts.scheme == "http" and not loopback:
        raise bad
    if ip is not None and not loopback and not address_allowed(ip, False):
        raise McpStoreError("endpoint address must be a public address")  # the connect-time rule (M6)
    if not loopback and not host_allowed(host):
        raise McpStoreError(f"endpoint host is not in {ALLOWED_HOSTS_ENV}")
    return endpoint


def _ref(ref: Any) -> Optional[str]:
    if ref is None:
        return None
    if not secret_ref_allowed(ref):
        raise McpStoreError(f"invalid credential_ref: use env:{SECRET_ENV_PREFIX}<NAME> or file:<path inside "
                            f"{SECRETS_DIR_ENV}>")
    return ref


_NO_STATIC = "credential_ref and credential_header are not used with credential_mode exchange"


def _exchange(mode: Any, exchange: Optional[dict], allow_opaque: Any = False, *, check_token: bool = True) -> dict:
    """The exchange columns for `mode` (a dict column -> value): all five present and valid for `exchange`, all None
    for `static`. The token endpoint follows the endpoint rule (https; loopback http only under LOOPBACK_ENV=1; the
    secret reference through `_ref`)."""
    if mode not in CREDENTIAL_MODES:
        raise McpStoreError("credential_mode must be static or exchange")
    if not isinstance(allow_opaque, bool):
        raise McpStoreError("allow_opaque_token must be true or false")
    if mode == "static":
        if allow_opaque:
            raise McpStoreError("allow_opaque_token needs credential_mode exchange")
        if exchange:
            raise McpStoreError("exchange settings need credential_mode exchange")
        return {c: None for c in _EXCHANGE_COLS}
    if not isinstance(exchange, dict) or set(exchange) - set(_EXCHANGE_COLS.values()):
        raise McpStoreError("exchange needs style, token_endpoint, audience, client_id and secret_ref")
    out = {c: exchange.get(k) for c, k in _EXCHANGE_COLS.items()}
    for c, v in out.items():
        if not isinstance(v, str) or not v.strip():
            raise McpStoreError("exchange needs style, token_endpoint, audience, client_id and secret_ref")
    if out["exchange_style"] not in EXCHANGE_STYLES:
        raise McpStoreError("exchange style must be entra_obo or rfc8693")
    if len(out["exchange_audience"]) > 512 or len(out["exchange_client_id"]) > 255 or re.search(
            r"[\x00-\x1f\x7f]", out["exchange_audience"] + out["exchange_client_id"]):
        raise McpStoreError("exchange audience or client_id is too long or has control characters")
    try:
        if check_token:  # a stored token endpoint is not re-checked by an unrelated edit
            check_endpoint(out["token_endpoint"])
    except McpStoreError:
        raise McpStoreError("token_endpoint must be an https:// URL with a host and no credentials, query or "
                            "fragment (loopback http only with " + LOOPBACK_ENV + "=1); its host must also be "
                            "allowed when " + ALLOWED_HOSTS_ENV + " is set") from None
    out["exchange_secret_ref"] = _ref(out["exchange_secret_ref"])
    return out


def _header(header: Any) -> Optional[str]:
    if header is None:
        return None
    if (not isinstance(header, str) or not _HEADER.fullmatch(header) or header.lower() in _HEADERS_REFUSED
            or header.lower().startswith(("content-", "mcp-", "proxy-", "sec-"))):
        raise McpStoreError("credential_header must be 1-64 of A-Z a-z 0-9 - and not a reserved header")
    return header


def _ttl(ttl: Any) -> int:
    if isinstance(ttl, bool) or not isinstance(ttl, int) or not 15 <= ttl <= 3600:
        raise McpStoreError("probe_ttl_s must be 15-3600")
    return ttl


def _shadows(a: str, b: str) -> bool:
    """Whether a key `mcp__<a>__<tool>` could also be one of `b`'s (or the same server name): case-insensitive."""
    a, b = a.lower() + "__", b.lower() + "__"
    return a.startswith(b) or b.startswith(a)


#: One transaction-scoped advisory lock serialises the name checks of gateway registration and `mcp_server` asset
#: registration, so two concurrent writes cannot both pass a check the other would fail.
_NAMES_LOCK = "SELECT pg_advisory_xact_lock(hashtext('cc_mcp_server_names'))"


def refuse_gateway_shadow(conn: Any, name: str) -> None:
    """For a new `mcp_server` asset named `name` (any schema, any org): McpStoreError (fixed message) when a gateway
    server has the same name (any case) or one that shadows it or is shadowed by it (`_shadows`)."""
    conn.execute(_NAMES_LOCK)
    rows = conn.execute("SELECT a.name FROM cc_mcp_servers s JOIN cc_assets a ON a.asset_id = s.asset_id").fetchall()
    if any(_shadows(name, o) for (o,) in rows):
        raise McpStoreError("an MCP gateway server has the same name or one that shadows it")


def _check_asset(conn: Any, asset_id: Any) -> str:
    """The asset's name; the asset must be a hand-registered `mcp_server` whose name has no `__` and shadows no other
    registered server. Share-locks the asset."""
    if not isinstance(asset_id, str) or not re.fullmatch(r"asset_[0-9a-f]{16}", asset_id):
        raise McpStoreError("unknown mcp_server asset")
    row = conn.execute("""SELECT a.name FROM cc_assets a WHERE a.asset_id = %s AND a.kind = 'mcp_server'
                          AND NOT EXISTS (SELECT 1 FROM cc_connector_nodes cn WHERE cn.node_id = a.asset_id)
                          FOR SHARE""", (asset_id,)).fetchone()
    if row is None:
        raise McpStoreError("unknown mcp_server asset")
    name = row[0]
    conn.execute(_NAMES_LOCK)
    if "__" in name:
        raise McpStoreError("an MCP gateway server name must not contain '__'")
    if conn.execute("SELECT 1 FROM cc_mcp_servers WHERE asset_id = %s", (asset_id,)).fetchone():
        raise McpStoreError("this mcp_server asset already has a gateway server")
    others = conn.execute("SELECT name FROM cc_assets WHERE kind = 'mcp_server' AND asset_id <> %s",
                          (asset_id,)).fetchall()
    if any(_shadows(name, o) for (o,) in others):
        raise McpStoreError("another registered MCP server has the same name or one that shadows it")
    return name


def _row(r: tuple) -> dict:
    d = dict(zip(_SERVER_KEYS, r))
    for k in ("approved_at", "created_at"):
        d[k] = d[k].isoformat() if d[k] is not None else None
    return d


def _sid(server_id: Any) -> bool:
    return isinstance(server_id, str) and bool(_SERVER_ID.fullmatch(server_id))


# --- servers -------------------------------------------------------------------------------------------------------

def create_server(conn: Any, asset_id: str, endpoint: str, *, credential_ref: Optional[str] = None,
                  credential_header: Optional[str] = None, probe_ttl_s: int = 60, actor: str,
                  credential_mode: str = "static", exchange: Optional[dict] = None,
                  allow_opaque_token: bool = False) -> str:
    """Create the gateway row of an `mcp_server` asset (status `pending`); returns `mcp_<16 hex>`. Bumps the version
    (nothing is reachable until an approval, so nothing is withdrawn)."""
    endpoint = check_endpoint(endpoint)
    credential_ref, credential_header = _ref(credential_ref), _header(credential_header)
    if credential_header is not None and credential_ref is None:
        raise McpStoreError("credential_header needs a credential_ref")
    probe_ttl_s = _ttl(probe_ttl_s)
    ex = _exchange(credential_mode, exchange, allow_opaque_token)
    if credential_mode == "exchange" and (credential_ref is not None or credential_header is not None):
        raise McpStoreError(_NO_STATIC)
    _check_asset(conn, asset_id)
    sid = "mcp_" + secrets.token_hex(8)
    conn.execute("""INSERT INTO cc_mcp_servers (server_id, asset_id, endpoint, credential_ref, credential_header,
                    probe_ttl_s, created_by, credential_mode, exchange_style, token_endpoint, exchange_audience,
                    exchange_client_id, exchange_secret_ref, allow_opaque_token)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                 (sid, asset_id, endpoint, credential_ref, credential_header, probe_ttl_s, str(actor)[:255],
                  credential_mode, *ex.values(), allow_opaque_token))
    _bump(conn)
    return sid


def get_server(conn: Any, server_id: str) -> Optional[dict]:
    if not _sid(server_id):
        return None
    r = conn.execute(f"""SELECT {_SERVER_COLUMNS} FROM cc_mcp_servers s JOIN cc_assets a ON a.asset_id = s.asset_id
                         WHERE s.server_id = %s""", (server_id,)).fetchone()
    return None if r is None else _row(r)


def list_servers(conn: Any) -> list:
    """Every gateway row with its newest observation: the server fields plus `observed_digest`, `observed_at`."""
    out = []
    for r in conn.execute(f"""SELECT {_SERVER_COLUMNS}, o.digest, o.observed_at
                              FROM cc_mcp_servers s JOIN cc_assets a ON a.asset_id = s.asset_id
                              LEFT JOIN LATERAL (SELECT digest, observed_at FROM cc_mcp_snapshots x
                                                 WHERE x.server_id = s.server_id
                                                 ORDER BY observed_at DESC, digest LIMIT 1) o ON TRUE
                              ORDER BY a.name, s.server_id""").fetchall():
        d = _row(r[:len(_SERVER_KEYS)])
        d["observed_digest"], d["observed_at"] = r[-2], r[-1].isoformat() if r[-1] else None
        out.append(d)
    return out


def update_server(conn: Any, server_id: str, changes: dict) -> bool:
    """Change `endpoint`, `credential_ref`, `credential_header`, `probe_ttl_s`, `credential_mode`, the exchange
    settings (as columns, or whole as `exchange`: a dict, or None to clear) and `allow_opaque_token`. A change of the
    endpoint, the credential or the exchange resets the server to `pending` (approval and observations dropped,
    sessions ended) and withdraws. An exchange server has no `credential_ref` / `credential_header`: switching to
    exchange must clear them in the same write. False when there is no such server."""
    if not isinstance(changes, dict) or set(changes) - set(_UPDATABLE) - {"exchange"}:
        raise McpStoreError("only endpoint, credential_ref, credential_header, probe_ttl_s, credential_mode, the "
                            "exchange settings and allow_opaque_token may change")
    if not _sid(server_id):
        return False
    cur = conn.execute(f"""SELECT {", ".join(_UPDATABLE)} FROM cc_mcp_servers
                           WHERE server_id = %s FOR UPDATE""", (server_id,)).fetchone()
    if cur is None:
        return False
    new = dict(zip(_UPDATABLE, cur))
    if "endpoint" in changes:
        new["endpoint"] = check_endpoint(changes["endpoint"])
    if "credential_ref" in changes:
        new["credential_ref"] = _ref(changes["credential_ref"])
    if "credential_header" in changes:
        new["credential_header"] = _header(changes["credential_header"])
    if "probe_ttl_s" in changes:
        new["probe_ttl_s"] = _ttl(changes["probe_ttl_s"])
    if new["credential_header"] is not None and new["credential_ref"] is None:
        raise McpStoreError("credential_header needs a credential_ref")
    old = dict(zip(_UPDATABLE, cur))
    for k in ("credential_mode", "allow_opaque_token"):
        if k in changes:
            new[k] = changes[k]
    if "exchange" in changes or any(k in changes for k in ("credential_mode", "allow_opaque_token", *_EXCHANGE_COLS)):
        if "exchange" in changes:  # the whole dict (or None) replaces the stored settings
            given = changes["exchange"]
        else:  # column-wise edits; the stored settings carry over only in exchange mode (static clears them)
            given = ({k: new[c] for c, k in _EXCHANGE_COLS.items() if new[c] is not None}
                     if new["credential_mode"] == "exchange" else {})
            given.update({k: changes[c] for c, k in _EXCHANGE_COLS.items() if c in changes})
        recheck = old["credential_mode"] != "exchange" or (
            isinstance(given, dict) and given.get("token_endpoint") != old["token_endpoint"])
        new.update(_exchange(new["credential_mode"], given, new["allow_opaque_token"], check_token=recheck))
    if new["credential_mode"] == "exchange" and (new["credential_ref"] is not None
                                                 or new["credential_header"] is not None):
        raise McpStoreError(_NO_STATIC)
    if new == old:
        return True
    upstream_changed = any(new[k] != old[k] for k in _UPSTREAM)
    sets = ", ".join(f"{k} = %s" for k in _UPDATABLE)
    conn.execute(f"UPDATE cc_mcp_servers SET {sets} WHERE server_id = %s",
                 (*(new[k] for k in _UPDATABLE), server_id))
    if upstream_changed:
        conn.execute("""UPDATE cc_mcp_servers SET status = 'pending', approved_digest = NULL, approved_at = NULL,
                        approved_by = NULL WHERE server_id = %s""", (server_id,))
        conn.execute("DELETE FROM cc_mcp_snapshots WHERE server_id = %s", (server_id,))
        conn.execute("DELETE FROM cc_mcp_sessions WHERE server_id = %s", (server_id,))
    _bump(conn)
    if upstream_changed:
        withdraw(conn)
    return True


def _drop_rows(conn: Any, server_ids: list) -> None:
    conn.execute("DELETE FROM cc_mcp_sessions WHERE server_id = ANY(%s)", (server_ids,))
    conn.execute("DELETE FROM cc_mcp_snapshots WHERE server_id = ANY(%s)", (server_ids,))
    conn.execute("DELETE FROM cc_mcp_servers WHERE server_id = ANY(%s)", (server_ids,))


def delete_server(conn: Any, server_id: str) -> bool:
    """Delete a gateway row with its snapshots and sessions; bumps the version and withdraws. False when none."""
    if not _sid(server_id) or conn.execute("SELECT 1 FROM cc_mcp_servers WHERE server_id = %s FOR UPDATE",
                                           (server_id,)).fetchone() is None:
        return False
    _drop_rows(conn, [server_id])
    _bump(conn)
    withdraw(conn)
    return True


def delete_for_asset(conn: Any, asset_id: str) -> int:
    """Remove the gateway row of an asset about to be deleted (tool_access_store.unregister_tool, which bumps and
    withdraws itself). Returns the rows removed."""
    ids = [r[0] for r in conn.execute("SELECT server_id FROM cc_mcp_servers WHERE asset_id = %s FOR UPDATE",
                                      (asset_id,)).fetchall()]
    if ids:
        _drop_rows(conn, ids)
    return len(ids)


def read_servers(conn: Any) -> tuple:
    """For the policy snapshot (read in its transaction): every gateway row `{"server_id", "asset_id", "name",
    "namespace_id", "endpoint", "credential_ref", "credential_header", "probe_ttl_s", "status", "approved_digest",
    "approved_instructions", "org_id", "credential_mode", "exchange_style", "token_endpoint", "exchange_audience",
    "exchange_client_id", "exchange_secret_ref", "allow_opaque_token"}` in name order (the exchange keys are names and
    settings, never a resolved secret). No snapshot bodies: only the approved snapshot's instructions,
    loaded from the same row as its digest. `org_id` (the asset's catalog's org, "" when not joined) keys the gateway's
    probe cache (C3 R3 SO24)."""
    rows = conn.execute("""SELECT s.server_id, s.asset_id, a.name, a.namespace_id, s.endpoint, s.credential_ref,
                                  s.credential_header, s.probe_ttl_s, s.status, s.approved_digest,
                                  COALESCE(c.org_id, ''), s.credential_mode, s.exchange_style, s.token_endpoint,
                                  s.exchange_audience, s.exchange_client_id, s.exchange_secret_ref,
                                  s.allow_opaque_token, x.snapshot -> 'instructions'
                           FROM cc_mcp_servers s JOIN cc_assets a ON a.asset_id = s.asset_id
                           LEFT JOIN cc_namespaces n ON n.namespace_id = a.namespace_id
                           LEFT JOIN cc_catalogs c ON c.catalog_id = n.catalog_id
                           LEFT JOIN cc_mcp_snapshots x ON x.server_id = s.server_id AND x.digest = s.approved_digest
                           ORDER BY a.name, s.server_id""").fetchall()
    keys = ("server_id", "asset_id", "name", "namespace_id", "endpoint", "credential_ref", "credential_header",
            "probe_ttl_s", "status", "approved_digest", "org_id", "credential_mode", "exchange_style",
            "token_endpoint", "exchange_audience", "exchange_client_id", "exchange_secret_ref", "allow_opaque_token")
    out = []
    for r in rows:
        d = dict(zip(keys, r[:len(keys)]))
        d["approved_instructions"] = r[-1] if isinstance(r[-1], str) else None
        out.append(d)
    return tuple(out)


# --- snapshots -----------------------------------------------------------------------------------------------------

def _canonical(digest: Any, snapshot: Any) -> str:
    """The snapshot's JSON text when the core digests it to `digest`; else McpStoreError (fixed message)."""
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest) or not isinstance(snapshot, dict):
        raise McpStoreError("snapshot does not match its digest")
    try:
        text = json.dumps(snapshot, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        raise McpStoreError("snapshot does not match its digest") from None
    if len(text.encode("utf-8")) > SNAPSHOT_MAX_BYTES:
        raise McpStoreError("snapshot is larger than 1 MiB")
    if catalog.mcp_probe(text).digest != digest:
        raise McpStoreError("snapshot does not match its digest")
    return text


def observe(conn: Any, server_id: str, digest: str, snapshot: dict, replica: str, *,
            endpoint: Optional[str]) -> Optional[dict]:
    """Record a probe's snapshot (`catalog.mcp_snapshot`'s `snapshot` and `digest`; the digest is checked by the
    core) seen by `replica` probing `endpoint`. When `endpoint` is not the server's current endpoint (it was edited
    while the probe ran) nothing is written: EndpointChanged. `pending` and `quarantined` stay as they are; `approved` with another digest than the
    approved one becomes `quarantined` (bump + withdraw). Keeps the approved snapshot and the newest
    SNAPSHOT_HISTORY observations. -> `{"status", "quarantined"}` (`quarantined`: this call quarantined), or None
    when there is no such server."""
    text = _canonical(digest, snapshot)
    if not isinstance(replica, str) or not replica or len(replica) > 48:
        raise McpStoreError("replica must be 1-48 characters")
    if not _sid(server_id):
        return None
    row = conn.execute("""SELECT status, approved_digest, endpoint FROM cc_mcp_servers WHERE server_id = %s
                          FOR UPDATE""", (server_id,)).fetchone()
    if row is None:
        return None
    status, approved, current = row
    if not isinstance(endpoint, str) or endpoint != current:
        raise EndpointChanged()
    conn.execute("""INSERT INTO cc_mcp_snapshots (server_id, digest, snapshot, observed_by)
                    VALUES (%s, %s, %s::jsonb, %s)
                    ON CONFLICT (server_id, digest) DO UPDATE SET observed_at = clock_timestamp(),
                    observed_by = EXCLUDED.observed_by""", (server_id, digest, text, replica))
    conn.execute("""DELETE FROM cc_mcp_snapshots WHERE server_id = %(s)s AND digest <> COALESCE(%(a)s, '')
                    AND digest NOT IN (SELECT digest FROM cc_mcp_snapshots WHERE server_id = %(s)s
                                       ORDER BY observed_at DESC, digest LIMIT %(n)s)""",
                 {"s": server_id, "a": approved, "n": SNAPSHOT_HISTORY})
    if status == "approved" and digest != approved:
        conn.execute("UPDATE cc_mcp_servers SET status = 'quarantined' WHERE server_id = %s", (server_id,))
        _bump(conn)
        withdraw(conn)
        return {"status": "quarantined", "quarantined": True}
    return {"status": status, "quarantined": False}


def _newest(conn: Any, server_id: str) -> Optional[tuple]:
    return conn.execute("""SELECT digest, snapshot FROM cc_mcp_snapshots WHERE server_id = %s
                           ORDER BY observed_at DESC, digest LIMIT 1""", (server_id,)).fetchone()


def approve(conn: Any, server_id: str, digest: str, actor: str) -> bool:
    """Approve `digest`, which must be the server's newest observation (else SnapshotChanged, also when nothing was
    observed). Bumps the version and withdraws (the previously approved definitions, and every replica's cached
    state, are replaced). False when there is no such server; True otherwise (also when already approved)."""
    if not _sid(server_id):
        return False
    row = conn.execute("SELECT status, approved_digest FROM cc_mcp_servers WHERE server_id = %s FOR UPDATE",
                       (server_id,)).fetchone()
    if row is None:
        return False
    newest = _newest(conn, server_id)
    if newest is None or not isinstance(digest, str) or newest[0] != digest:
        raise SnapshotChanged()
    if row == ("approved", digest):
        return True
    conn.execute("""UPDATE cc_mcp_servers SET status = 'approved', approved_digest = %s, approved_at = NOW(),
                    approved_by = %s WHERE server_id = %s""", (digest, str(actor)[:255], server_id))
    _bump(conn)
    withdraw(conn)
    return True


def diff(conn: Any, server_id: str) -> Optional[dict]:
    """What the newest observation changes against the approved snapshot: `{"approved_digest", "observed_digest",
    "diff"` (catalog.mcp_diff; against nothing when none is approved)`, "snapshot"` (the newest observation, for the
    reviewer)`, "approved_snapshot"` (the approved definitions, or None)`}`, or None when there is no server or no
    observation."""
    if not _sid(server_id):
        return None
    row = conn.execute("SELECT approved_digest FROM cc_mcp_servers WHERE server_id = %s", (server_id,)).fetchone()
    newest = _newest(conn, server_id) if row is not None else None
    if newest is None:
        return None
    approved = None
    if row[0] is not None:
        a = conn.execute("SELECT snapshot FROM cc_mcp_snapshots WHERE server_id = %s AND digest = %s",
                         (server_id, row[0])).fetchone()
        approved = a[0] if a else None
    return {"approved_digest": row[0], "observed_digest": newest[0], "diff": catalog.mcp_diff(approved, newest[1]),
            "snapshot": newest[1], "approved_snapshot": approved}


def approved_tools(conn: Any) -> dict:
    """`{server_id: [tool names]}` of every approved server's approved snapshot (what a client may be shown)."""
    rows = conn.execute("""SELECT s.server_id, jsonb_path_query_array(x.snapshot, '$.tools[*].name')
                           FROM cc_mcp_servers s JOIN cc_mcp_snapshots x
                             ON x.server_id = s.server_id AND x.digest = s.approved_digest
                           WHERE s.status = 'approved'""").fetchall()
    return {sid: [n for n in names if isinstance(n, str)] for sid, names in rows if isinstance(names, list)}


# --- sessions ------------------------------------------------------------------------------------------------------

def _hash(session_id: Any) -> Optional[str]:
    if not isinstance(session_id, str) or not _SESSION.fullmatch(session_id):
        return None
    return hashlib.sha256(session_id.encode("ascii")).hexdigest()


def _text(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value or len(value) > limit or re.search(r"[\x00-\x1f\x7f]", value):
        raise McpStoreError(f"{field} must be 1-{limit} printable characters")
    return value


_BOUND = ("session_hash = %s AND server_id = %s AND workspace_id = %s AND principal_id = %s AND credential_id = %s "
          "AND expires_at > NOW()")


def open_session(conn: Any, server_id: str, workspace_id: str, principal_id: str, credential_id: str,
                 upstream_session: Optional[str]) -> str:
    """Start a gateway session bound to server, workspace, principal and credential; returns the client's session id
    (32 random bytes, base64url). Idle expiry SESSION_IDLE_S, never past SESSION_MAX_S."""
    _text(workspace_id, "workspace_id", 48)
    _text(principal_id, "principal_id", 255)
    _text(credential_id, "credential_id", 48)
    if upstream_session is not None and (not isinstance(upstream_session, str)
                                         or not re.fullmatch(r"[\x21-\x7e]{1,256}", upstream_session)):
        raise McpStoreError("upstream session id must be 1-256 visible ASCII characters")
    if not _sid(server_id) or conn.execute("SELECT 1 FROM cc_mcp_servers WHERE server_id = %s",
                                           (server_id,)).fetchone() is None:
        raise McpStoreError("unknown server")
    session_id = secrets.token_urlsafe(32)
    conn.execute("""INSERT INTO cc_mcp_sessions (session_hash, server_id, workspace_id, principal_id, credential_id,
                    upstream_session, expires_at) VALUES (%s, %s, %s, %s, %s, %s, NOW() + make_interval(secs => %s))""",
                 (_hash(session_id), server_id, workspace_id, principal_id, credential_id, upstream_session,
                  SESSION_IDLE_S))
    return session_id


def find_session(conn: Any, session_id: Any, server_id: str, workspace_id: str, principal_id: str,
                 credential_id: str) -> Optional[dict]:
    """`{"upstream_session"}` for a live session matching every binding; None otherwise (unknown, expired, or bound
    to another server, workspace, principal or credential: the gateway answers 404)."""
    h = _hash(session_id)
    if h is None:
        return None
    r = conn.execute(f"SELECT upstream_session FROM cc_mcp_sessions WHERE {_BOUND}",
                     (h, server_id, workspace_id, principal_id, credential_id)).fetchone()
    return None if r is None else {"upstream_session": r[0]}


def touch_session(conn: Any, session_id: Any, server_id: str, workspace_id: str, principal_id: str,
                  credential_id: str) -> bool:
    """Extend a live, matching session's idle expiry (never past created_at + SESSION_MAX_S). False when none."""
    h = _hash(session_id)
    if h is None:
        return False
    return conn.execute(f"""UPDATE cc_mcp_sessions SET last_seen_at = NOW(),
                            expires_at = LEAST(NOW() + make_interval(secs => %s),
                                               created_at + make_interval(secs => %s))
                            WHERE {_BOUND}""", (SESSION_IDLE_S, SESSION_MAX_S, h, server_id, workspace_id,
                                                principal_id, credential_id)).rowcount == 1


def close_session(conn: Any, session_id: Any, server_id: str, workspace_id: str, principal_id: str,
                  credential_id: str) -> Optional[dict]:
    """End a live, matching session: `{"upstream_session"}` (for the gateway's upstream DELETE), or None."""
    h = _hash(session_id)
    if h is None:
        return None
    r = conn.execute(f"DELETE FROM cc_mcp_sessions WHERE {_BOUND} RETURNING upstream_session",
                     (h, server_id, workspace_id, principal_id, credential_id)).fetchone()
    return None if r is None else {"upstream_session": r[0]}


def purge_expired(conn: Any) -> int:
    """Delete expired sessions; returns how many."""
    return conn.execute("DELETE FROM cc_mcp_sessions WHERE expires_at <= NOW()").rowcount
