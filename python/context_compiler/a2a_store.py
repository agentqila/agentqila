"""C3 R4 A2A gateway store: agent rows (`cc_a2a_agents`), observed cards (`cc_a2a_cards`), tasks, contexts, delegation
tickets and push configs, the `-- C3 R4 A2A gateway` tables of catalog_store.CATALOG_SCHEMA_SQL. Postgres I/O only: the
card snapshot, its digest and the diff are cc-a2a's (`a2a_core.handle`), the ticket text, its hash and its admission
are cc-identity's contract 5 (`idp`), and every access decision is cc-catalog's.

Each function takes the caller's connection and runs in the caller's transaction; the caller commits (and rolls back
on any exception). Refused writes raise A2aStoreError with a fixed message that never echoes the input.

- An agent row references a hand-registered `agent` asset (never a connector's); its name is the path `<agent>`
  (`[A-Za-z0-9_.-]{1,64}`, unique case-insensitively among agent rows).
- Upstream credentials are references only (`env:CC_A2A_SECRET_<NAME>` or `file:<path inside CC_A2A_SECRETS_DIR>`, the
  idp_store rule); a value is never stored, returned or logged. Caller push credentials arrive already encrypted with
  the vault key (Task 8) and are stored as that opaque blob; push tokens and tickets are stored as SHA-256 only.
- Card state (AG14, AG15): `pending` (never approved, or reset by a card URL / credential edit) -> `approved` (a manager
  approved the newest observed digest) -> `quarantined` (a probe saw another digest) -> `approved` again only by a new
  approval. `disabled` is set by an admin and left by a re-registration (back to `pending`: the approval is dropped).
- Every agent write bumps `cc_catalog_meta.version`; a write that takes something away (quarantine, delete, a card URL /
  credential edit, a disable, an approval replacing the approved card, a narrowed limit) also withdraws: `cc_auth_meta.epoch`
  bump and `NOTIFY cc_auth`. The agent rows notify the `a2a` snapshot kind by trigger (catalog_store.SNAPSHOT_TABLES).
- Ids the client could influence are keyed per workspace: tasks and contexts have the primary key (workspace_id, id), so a
  lookup always names its workspace and an id of another workspace is a missing row (AG18, scale-out Task 9b).
- Tickets (AG8): the row keeps the auth epoch it was issued in (`epoch`) and what the access re-check needs (`recheck`).
  An epoch change does NOT revoke a ticket by itself: `ticket_admit` still answers `ticket_revoked` for a row whose
  epoch is not the current one, and the host then re-runs the access decision for the ticket's chain on the current
  snapshot; only when access is gone does the refusal stand. When access holds the host calls `reaffirm` and admits again.
- Agent principals (AG5, C3 R4 Task 7): `enable_agent_principal` makes a registered agent a caller: a `cc_principals`
  row of kind `agent` whose id is the agent's asset id, its workspace memberships (the workspaces it may act in, each
  binding the asset's catalog) and an OAuth client credential issued by the service-principal path
  (`idp_store.issue_client_credential`; `oauth_api` grants `sp_access` tokens to it). Disabling the agent disables the
  principal; deleting it also revokes its credentials and tokens; both withdraw.
- Tickets are looked up by hash within the caller's workspace (`find_ticket(..., workspace_id=)`): a ticket of
  another workspace is a missing row, like every other id here (and the table is `direct` under RLS). A ticket issued
  to an agent that called under a ticket records that ticket's exact lineage (`recheck.lineage`: hashes, root first,
  the presented ticket last); `find_ticket` reads every ticket of it, and cc-identity `ticket_admit` admits only while
  each one is live and its task open.
- No message part, artifact, URL of a caller, ticket or token value is stored here (hashes and ids only)."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
import uuid
from typing import Any, Optional
from urllib.parse import urlsplit

from context_compiler import a2a_core, idp, idp_store, mcp_store, workspace_store
from context_compiler.catalog_store import ASSET_ID, CatalogWriteError, _bump
from context_compiler.workspace_store import withdraw

#: Credential variables are `CC_A2A_SECRET_<NAME>`: a prefix of their own, so a reference can never name one of the
#: gateway's configuration variables and read its value as a credential.
SECRET_ENV_PREFIX = "CC_A2A_SECRET_"
SECRETS_DIR_ENV = "CC_A2A_SECRETS_DIR"
#: Optional: comma-separated host suffixes (each starting with '.') an upstream host must end with.
ALLOWED_HOSTS_ENV = "CC_A2A_ALLOWED_HOSTS"
#: `1`: loopback upstreams (http or https) are allowed (tests, demo). Otherwise refused.
LOOPBACK_ENV = "CC_A2A_ALLOW_LOOPBACK_HTTP"
#: The install's pairwise-id secret (standard base64 of 32 bytes): its own, not the signing key's, so pairwise ids stay
#: stable across a signing-key rotation.
PAIRWISE_KEY_ENV = "CC_A2A_PAIRWISE_KEY"
#: The install's A2A signing key (AG9, AG16): one reference, `env:CC_A2A_KEY_<NAME>` or `file:<path inside
#: CC_A2A_SECRETS_DIR>`, to a standard-base64 32-byte Ed25519 seed. It signs delegation assertions and republished
#: cards; its public JWK is served at `/.well-known/cc-a2a-jwks.json`.
SIGNING_KEY_ENV = "CC_A2A_SIGNING_KEY"
KEY_ENV_PREFIX = "CC_A2A_KEY_"
#: The assertion issuer (`iss`): CC_A2A_ISSUER, else CC_A2A_PUBLIC_URL (the gateway's public base URL).
ISSUER_ENV = "CC_A2A_ISSUER"
PUBLIC_URL_ENV = "CC_A2A_PUBLIC_URL"
CARD_PATH = "/.well-known/agent-card.json"

STATUSES = ("pending", "approved", "quarantined", "disabled")
FORWARD_IDENTITY = ("none", "cc_jwt")
SUBJECTS = ("pairwise", "principal_id")
#: How many observed cards an agent keeps besides the approved one.
CARD_HISTORY = 20
CARD_MAX_BYTES = 1024 * 1024
#: The task budget defaults (AG19) and their bounds.
TASK_LIMIT_DEFAULTS = {"max_messages": 50, "max_bytes": 32 * 1024 * 1024, "max_wall_s": 900}
_TASK_LIMIT_RANGE = {"max_messages": (1, 100_000), "max_bytes": (1, 1024 * 1024 * 1024), "max_wall_s": (1, 86_400)}
TERMINAL_STATES = ("TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED", "TASK_STATE_REJECTED")
#: Most push configs of one task (the gate's MAX_CONFIGS).
MAX_PUSH_CONFIGS = 256

_AGENT_ID = re.compile(r"a2a_[0-9a-f]{16}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_TASK_ID = re.compile(r"a2at_[A-Za-z0-9_-]{22}")
_CONTEXT_ID = re.compile(r"a2ac_[A-Za-z0-9_-]{22}")
_CONFIG_ID = re.compile(r"a2ap_[A-Za-z0-9_-]{22}")
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_HEADER = re.compile(r"[A-Za-z0-9-]{1,64}")
_VISIBLE = re.compile(r"[\x21-\x7e]{1,1024}")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_UPDATABLE = ("card_url", "credential_ref", "credential_header", "probe_ttl_s", "max_depth", "delegation",
              "forward_identity", "subject", "task_limits", "caller_rpm", "caller_open_tasks", "allow_binary_parts",
              "upstream_auth")
#: Headers a credential may not be injected as: hop-by-hop, routing, cookies, body framing, A2A's own, and the ones the
#: gateway sets itself (AG28).
_HEADERS_REFUSED = frozenset((
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection", "te", "trailer",
    "trailers", "transfer-encoding", "upgrade", "host", "cookie", "set-cookie", "accept", "last-event-id", "forwarded",
    "via", "x-cc-delegation-assertion", "x-cc-delegation", "x-cc-run"))
_AGENT_COLUMNS = ("g.agent_id, g.asset_id, a.name, a.namespace_id, g.card_url, g.credential_ref, g.credential_header, "
                  "g.probe_ttl_s, g.status, g.approved_digest, g.approved_at, g.approved_by, g.max_depth, "
                  "g.delegation, g.forward_identity, g.subject, g.task_limits, g.caller_rpm, g.caller_open_tasks, "
                  "g.allow_binary_parts, g.upstream_auth, g.created_at, g.created_by")
_AGENT_KEYS = ("agent_id", "asset_id", "name", "namespace_id", "card_url", "credential_ref", "credential_header",
               "probe_ttl_s", "status", "approved_digest", "approved_at", "approved_by", "max_depth", "delegation",
               "forward_identity", "subject", "task_limits", "caller_rpm", "caller_open_tasks", "allow_binary_parts",
               "upstream_auth", "created_at", "created_by")


class A2aStoreError(CatalogWriteError):
    """A gateway write the store refuses; the message is fixed and safe to show (never the input, never a secret)."""


class A2aConfigError(RuntimeError):
    """The install's A2A configuration cannot be used (a fixed code, never a value)."""


class EndpointChanged(A2aStoreError):
    """The observation was probed against a card URL that is no longer the agent's (an edit raced the probe); nothing
    is written. The gateway drops the probe and probes the current URL."""

    def __init__(self) -> None:
        super().__init__("endpoint_changed")


class CardChanged(A2aStoreError):
    """The digest to approve is not the newest observation (answered 409 `card_changed`)."""

    def __init__(self) -> None:
        super().__init__("card_changed")


class TooManyOpenTasks(A2aStoreError):
    """The caller already has its limit of open tasks at the agent (answered `-32000 too_many_open_tasks`)."""

    def __init__(self) -> None:
        super().__init__("too_many_open_tasks")


# --- configuration -------------------------------------------------------------------------------------------------

def pairwise_key(shared: bool, env: Optional[dict] = None) -> Optional[str]:
    """The install's pairwise-id key (`CC_A2A_PAIRWISE_KEY`, standard base64 of 32 bytes), read from `env` (default
    os.environ) and checked by the Rust core (`idp.pairwise`). Shared mode with the variable unset, empty or malformed
    raises A2aConfigError (fail closed: no delegation assertion or pairwise id is ever made from another key); local
    mode, where the A2A gateway does not run, returns None."""
    if not shared:
        return None
    key = (os.environ if env is None else env).get(PAIRWISE_KEY_ENV, "").strip()
    if not key or idp.pairwise(key, "a2a_0000000000000000", "probe") is None:
        raise A2aConfigError("pairwise_key_missing")
    return key


class SigningKey:
    """The install's A2A signing key: `seed` (never logged), `kid`, `iss`, the public `jwk`; `error` (a fixed code)
    when it cannot be used, and then nothing is signed (a `cc_jwt` agent is refused, the JWKS is 503)."""

    __slots__ = ("error", "seed", "kid", "iss", "jwk")

    def __init__(self, error: Optional[str], seed: Optional[str] = None, kid: Optional[str] = None,
                 iss: Optional[str] = None, jwk: Optional[dict] = None):
        self.error, self.seed, self.kid, self.iss, self.jwk = error, seed, kid, iss, jwk

    @property
    def ready(self) -> bool:
        return self.error is None and bool(self.seed) and bool(self.kid) and bool(self.iss)

    def __repr__(self) -> str:  # never the seed
        return f"SigningKey(error={self.error!r}, kid={self.kid!r}, iss={self.iss!r})"


def load_signing_key(env: Optional[dict] = None) -> SigningKey:
    """The key CC_A2A_SIGNING_KEY names (see SIGNING_KEY_ENV) and the issuer; `error` `a2a_signing_unavailable` when
    unset, unreadable, not 32 bytes, weak (fewer than 16 distinct byte values) or the issuer is missing. Never logs a
    value."""
    import base64
    e = os.environ if env is None else env
    iss = (e.get(ISSUER_ENV) or "").strip() or (e.get(PUBLIC_URL_ENV) or "").strip().rstrip("/")
    ref = (e.get(SIGNING_KEY_ENV) or "").strip()
    if not ref or not iss or len(iss) > 512 or re.search(r"[\x00-\x20\x7f]", iss):
        return SigningKey("a2a_signing_unavailable", iss=iss or None)
    value = idp_store.read_secret_ref(ref, KEY_ENV_PREFIX, SECRETS_DIR_ENV)
    try:
        raw = base64.b64decode((value or "").strip(), validate=True)
    except (ValueError, TypeError):
        raw = b""
    if len(raw) != 32 or len(set(raw)) < 16:
        return SigningKey("a2a_signing_unavailable", iss=iss)
    seed = base64.b64encode(raw).decode()
    jwk = idp.a2a_jwk(seed)
    if not isinstance(jwk, dict) or not isinstance(jwk.get("kid"), str):
        return SigningKey("a2a_signing_unavailable", iss=iss)
    return SigningKey(None, seed, jwk["kid"], iss, jwk)


# --- validation ----------------------------------------------------------------------------------------------------

def secret_ref_allowed(ref: Any) -> bool:
    """`env:CC_A2A_SECRET_<NAME>` or `file:PATH` inside CC_A2A_SECRETS_DIR (the idp_store rule)."""
    return isinstance(ref, str) and len(ref) <= 512 and idp_store.secret_ref_valid(ref, SECRET_ENV_PREFIX,
                                                                                  SECRETS_DIR_ENV)


def resolve_secret(ref: Any) -> Optional[str]:
    """The secret a reference names (checked again, symlinks resolved); None when invalid, unset or unreadable. Never
    log, store or return the value to a client."""
    return idp_store.read_secret_ref(ref, SECRET_ENV_PREFIX, SECRETS_DIR_ENV)


def loopback_allowed() -> bool:
    return os.environ.get(LOOPBACK_ENV, "") == "1"


def host_allowed(hostname: str) -> bool:
    """ALLOWED_HOSTS_ENV (the connector rule): unset or empty allows any host; else the host must end with one of the
    `.suffix` entries (set with no valid entry: none)."""
    raw = os.environ.get(ALLOWED_HOSTS_ENV, "")
    if not raw.strip():
        return True
    suffixes = [e.strip().lower() for e in raw.split(",") if e.strip().startswith(".") and len(e.strip()) > 1]
    name = hostname.lower().rstrip(".")
    return any(name.endswith(s) for s in suffixes)


def address_public(address: Any) -> bool:
    """The connect-time address rule (AG12, Task 2): whether cc-a2a calls `address` public. Fail closed: anything the
    core cannot answer is not public."""
    out = a2a_core.handle({"v": 1, "op": "address_public", "address": str(address)})
    return out.get("ok") is True and out.get("public") is True


def address_allowed(address: Any) -> bool:
    """Whether the gateway may connect to `address`: a public address, or a loopback address with LOOPBACK_ENV=1. The
    loopback test is the core's (`cc_catalog::outbound`, through `_core.outbound_ip_facts`; an IPv4-mapped loopback is
    not loopback there and cc-a2a refuses it as an IPv4-embedding form); a core without it allows nothing."""
    from context_compiler import _core, outbound_url
    if not outbound_url._SUPPORTED:
        return False
    if _core.outbound_ip_facts(str(address))[0]:
        return loopback_allowed()
    return address_public(str(address))


def check_url(url: Any, *, card: bool = False) -> str:
    """AG12: `https://` with a host, no userinfo, query or fragment, at most 512 printable characters; the host in
    ALLOWED_HOSTS_ENV; the host normalised first (IPv4-mapped IPv6 checked as its IPv4 address, non-dotted-decimal numeric
    IPv4 forms refused); link-local, unspecified and multicast literals never; any other address literal must be public
    by cc-a2a's rule; loopback (and plain `http://`, loopback only) only with LOOPBACK_ENV=1. With `card`, the path ends
    with `/.well-known/agent-card.json`. Returns the URL; raises A2aStoreError (fixed message)."""
    bad = A2aStoreError("url must be an https:// URL with a host and no credentials, query or fragment")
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
    if card and not (parts.path or "").endswith(CARD_PATH):
        raise A2aStoreError(f"card_url must end with {CARD_PATH}")
    try:
        ip = mcp_store._host_ip(host)  # noqa: SLF001 - one normalisation rule for both gateways
    except ValueError:
        raise bad from None
    if mcp_store._link_local(ip):  # noqa: SLF001
        raise A2aStoreError("url host must not be link-local")
    loopback = mcp_store._loopback(host, ip)  # noqa: SLF001
    if loopback and not loopback_allowed():
        raise A2aStoreError(f"loopback urls need {LOOPBACK_ENV}=1")
    if parts.scheme == "http" and not loopback:
        raise bad
    if ip is not None and not loopback and not address_public(str(ip)):
        raise A2aStoreError("url address must be a public address")
    if not loopback and not host_allowed(host):
        raise A2aStoreError(f"url host is not in {ALLOWED_HOSTS_ENV}")
    return url


def _ref(ref: Any) -> Optional[str]:
    if ref is None:
        return None
    if not secret_ref_allowed(ref):
        raise A2aStoreError(f"invalid credential_ref: use env:{SECRET_ENV_PREFIX}<NAME> or file:<path inside "
                            f"{SECRETS_DIR_ENV}>")
    return ref


def _header(header: Any) -> Optional[str]:
    if header is None:
        return None
    if (not isinstance(header, str) or not _HEADER.fullmatch(header) or header.lower() in _HEADERS_REFUSED
            or header.lower().startswith(("content-", "a2a-", "proxy-", "sec-"))):
        raise A2aStoreError("credential_header must be 1-64 of A-Z a-z 0-9 - and not a reserved header")
    return header


def _int(value: Any, field: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise A2aStoreError(f"{field} must be {lo}-{hi}")
    return value


def _bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise A2aStoreError(f"{field} must be true or false")
    return value


def _choice(value: Any, field: str, allowed: tuple) -> str:
    if value not in allowed:
        raise A2aStoreError(f"{field} must be one of {', '.join(allowed)}")
    return value


def normalize_limits(limits: Any) -> dict:
    """AG19: `{max_messages, max_bytes, max_wall_s}` with the defaults filled, and `spend_usd` (a positive number) only
    when given. Anything else is refused."""
    if limits is None:
        limits = {}
    if not isinstance(limits, dict) or set(limits) - set(TASK_LIMIT_DEFAULTS) - {"spend_usd"}:
        raise A2aStoreError("task_limits may hold max_messages, max_bytes, max_wall_s and spend_usd")
    out = dict(TASK_LIMIT_DEFAULTS)
    for k, v in limits.items():
        if k == "spend_usd":
            if v is None:
                continue
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= 1e9 or v != v:
                raise A2aStoreError("spend_usd must be a positive number")
            out[k] = v
        else:
            lo, hi = _TASK_LIMIT_RANGE[k]
            out[k] = _int(v, k, lo, hi)
    return out


def _aid(agent_id: Any) -> bool:
    return isinstance(agent_id, str) and bool(_AGENT_ID.fullmatch(agent_id))


def _text(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value or len(value) > limit or re.search(r"[\x00-\x1f\x7f]", value):
        raise A2aStoreError(f"{field} must be 1-{limit} printable characters")
    return value


def _workspace(workspace_id: Any) -> str:
    return _text(workspace_id, "workspace_id", 48)


#: One transaction-scoped advisory lock serialises the name checks of agent registration, so two concurrent writes
#: cannot both pass a check the other would fail.
_NAMES_LOCK = "SELECT pg_advisory_xact_lock(hashtext('cc_a2a_agent_names'))"


def _check_asset(conn: Any, asset_id: Any) -> str:
    """The asset's name; the asset must be a hand-registered `agent` asset whose name is a valid path segment and
    unique (any case) among agent rows. Share-locks the asset."""
    if not isinstance(asset_id, str) or not ASSET_ID.match(asset_id):
        raise A2aStoreError("unknown agent asset")
    row = conn.execute("""SELECT a.name FROM cc_assets a WHERE a.asset_id = %s AND a.kind = 'agent'
                          AND NOT EXISTS (SELECT 1 FROM cc_connector_nodes cn WHERE cn.node_id = a.asset_id)
                          FOR SHARE""", (asset_id,)).fetchone()
    if row is None:
        raise A2aStoreError("unknown agent asset")
    name = row[0]
    if not _NAME.fullmatch(name):
        raise A2aStoreError("an A2A agent name must be 1-64 of A-Z a-z 0-9 _ . -")
    conn.execute(_NAMES_LOCK)
    if conn.execute("SELECT 1 FROM cc_a2a_agents WHERE asset_id = %s", (asset_id,)).fetchone():
        raise A2aStoreError("this agent asset already has a gateway row")
    clash = conn.execute("""SELECT 1 FROM cc_a2a_agents g JOIN cc_assets a ON a.asset_id = g.asset_id
                            WHERE lower(a.name) = lower(%s)""", (name,)).fetchone()
    if clash:
        raise A2aStoreError("another A2A agent has the same name")
    return name


def _row(r: tuple) -> dict:
    d = dict(zip(_AGENT_KEYS, r))
    for k in ("approved_at", "created_at"):
        d[k] = d[k].isoformat() if d[k] is not None else None
    return d


# --- agents --------------------------------------------------------------------------------------------------------

def create_agent(conn: Any, asset_id: str, card_url: str, *, credential_ref: Optional[str] = None,
                 credential_header: Optional[str] = None, probe_ttl_s: int = 60, max_depth: int = 3,
                 delegation: bool = False, forward_identity: str = "none", subject: str = "pairwise",
                 task_limits: Optional[dict] = None, caller_rpm: int = 60, caller_open_tasks: int = 8,
                 allow_binary_parts: bool = False, upstream_auth: str = "secret_ref", actor: str) -> str:
    """Create the gateway row of an `agent` asset (status `pending`); returns `a2a_<16 hex>`. `upstream_auth` accepts
    only `secret_ref` (`obo` and `peer_install` are reserved and refused `not_available`).
    Bumps the version (nothing is reachable until an approval, so nothing is withdrawn)."""
    card_url = check_url(card_url, card=True)
    credential_ref, credential_header = _ref(credential_ref), _header(credential_header)
    if credential_header is not None and credential_ref is None:
        raise A2aStoreError("credential_header needs a credential_ref")
    values = _settings(probe_ttl_s=probe_ttl_s, max_depth=max_depth, delegation=delegation,
                       forward_identity=forward_identity, subject=subject, task_limits=task_limits,
                       caller_rpm=caller_rpm, caller_open_tasks=caller_open_tasks,
                       allow_binary_parts=allow_binary_parts, upstream_auth=upstream_auth)
    _check_asset(conn, asset_id)
    aid = "a2a_" + secrets.token_hex(8)
    conn.execute("""INSERT INTO cc_a2a_agents (agent_id, asset_id, card_url, credential_ref, credential_header,
                    probe_ttl_s, max_depth, delegation, forward_identity, subject, task_limits, caller_rpm,
                    caller_open_tasks, allow_binary_parts, upstream_auth, created_by)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s)""",
                 (aid, asset_id, card_url, credential_ref, credential_header, values["probe_ttl_s"],
                  values["max_depth"], values["delegation"], values["forward_identity"], values["subject"],
                  json.dumps(values["task_limits"]), values["caller_rpm"], values["caller_open_tasks"],
                  values["allow_binary_parts"], values["upstream_auth"], str(actor)[:255]))
    _bump(conn)
    return aid


def _settings(**given: Any) -> dict:
    """The validated non-URL settings (AG11, AG7, AG19, AG21)."""
    if given["upstream_auth"] in ("obo", "peer_install"):
        raise A2aStoreError("not_available")
    return {
        "probe_ttl_s": _int(given["probe_ttl_s"], "probe_ttl_s", 15, 3600),
        "max_depth": _int(given["max_depth"], "max_depth", 1, 7),
        "delegation": _bool(given["delegation"], "delegation"),
        "forward_identity": _choice(given["forward_identity"], "forward_identity", FORWARD_IDENTITY),
        "subject": _choice(given["subject"], "subject", SUBJECTS),
        "task_limits": normalize_limits(given["task_limits"]),
        "caller_rpm": _int(given["caller_rpm"], "caller_rpm", 1, 100_000),
        "caller_open_tasks": _int(given["caller_open_tasks"], "caller_open_tasks", 1, 1000),
        "allow_binary_parts": _bool(given["allow_binary_parts"], "allow_binary_parts"),
        "upstream_auth": _choice(given["upstream_auth"], "upstream_auth", ("secret_ref",)),
    }


def get_agent(conn: Any, agent_id: str) -> Optional[dict]:
    if not _aid(agent_id):
        return None
    r = conn.execute(f"""SELECT {_AGENT_COLUMNS} FROM cc_a2a_agents g JOIN cc_assets a ON a.asset_id = g.asset_id
                         WHERE g.agent_id = %s""", (agent_id,)).fetchone()
    return None if r is None else _row(r)


def list_agents(conn: Any) -> list:
    """Every agent row with its newest observation: the agent fields plus `observed_digest`, `observed_at`."""
    out = []
    for r in conn.execute(f"""SELECT {_AGENT_COLUMNS}, o.digest, o.observed_at FROM cc_a2a_agents g
                              JOIN cc_assets a ON a.asset_id = g.asset_id
                              LEFT JOIN LATERAL (SELECT digest, observed_at FROM cc_a2a_cards x
                                                 WHERE x.agent_id = g.agent_id
                                                 ORDER BY observed_at DESC, digest LIMIT 1) o ON TRUE
                              ORDER BY a.name, g.agent_id""").fetchall():
        d = _row(r[:len(_AGENT_KEYS)])
        d["observed_digest"], d["observed_at"] = r[-2], r[-1].isoformat() if r[-1] else None
        out.append(d)
    return out


def update_agent(conn: Any, agent_id: str, changes: dict) -> bool:
    """Change any of `_UPDATABLE`. A change of the card URL, the credential or the upstream auth resets the agent to
    `pending` (approval and observations dropped) and withdraws; so does a change that takes something away (delegation
    off, a lower `max_depth`, binary parts off). False when there is no such agent."""
    if not isinstance(changes, dict) or set(changes) - set(_UPDATABLE):
        raise A2aStoreError("only " + ", ".join(_UPDATABLE) + " may change")
    if not _aid(agent_id):
        return False
    cur = conn.execute(f"""SELECT {', '.join(_UPDATABLE)} FROM cc_a2a_agents WHERE agent_id = %s FOR UPDATE""",
                       (agent_id,)).fetchone()
    if cur is None:
        return False
    old = dict(zip(_UPDATABLE, cur))
    new = dict(old)
    if "card_url" in changes:
        new["card_url"] = check_url(changes["card_url"], card=True)
    if "credential_ref" in changes:
        new["credential_ref"] = _ref(changes["credential_ref"])
    if "credential_header" in changes:
        new["credential_header"] = _header(changes["credential_header"])
    if new["credential_header"] is not None and new["credential_ref"] is None:
        raise A2aStoreError("credential_header needs a credential_ref")
    rest = _settings(**{k: changes.get(k, old[k]) for k in
                        ("probe_ttl_s", "max_depth", "delegation", "forward_identity", "subject", "task_limits",
                         "caller_rpm", "caller_open_tasks", "allow_binary_parts", "upstream_auth")})
    new.update(rest)
    if new == old:
        return True
    conn.execute("""UPDATE cc_a2a_agents SET card_url = %s, credential_ref = %s, credential_header = %s,
                    probe_ttl_s = %s, max_depth = %s, delegation = %s, forward_identity = %s, subject = %s,
                    task_limits = %s::jsonb, caller_rpm = %s, caller_open_tasks = %s, allow_binary_parts = %s,
                    upstream_auth = %s WHERE agent_id = %s""",
                 (new["card_url"], new["credential_ref"], new["credential_header"], new["probe_ttl_s"],
                  new["max_depth"], new["delegation"], new["forward_identity"], new["subject"],
                  json.dumps(new["task_limits"]), new["caller_rpm"], new["caller_open_tasks"],
                  new["allow_binary_parts"], new["upstream_auth"], agent_id))
    upstream_changed = any(new[k] != old[k] for k in ("card_url", "credential_ref", "credential_header",
                                                       "upstream_auth"))
    narrowed = ((old["delegation"] and not new["delegation"]) or new["max_depth"] < old["max_depth"]
                or (old["allow_binary_parts"] and not new["allow_binary_parts"]))
    if upstream_changed:
        conn.execute("""UPDATE cc_a2a_agents SET status = 'pending', approved_digest = NULL, approved_at = NULL,
                        approved_by = NULL WHERE agent_id = %s""", (agent_id,))
        conn.execute("DELETE FROM cc_a2a_cards WHERE agent_id = %s", (agent_id,))
    _bump(conn)
    if upstream_changed or narrowed:
        withdraw(conn)
    return True


def set_disabled(conn: Any, agent_id: str, disabled: bool, actor: str) -> bool:
    """Disable an agent (every method refused, withdrawn) or enable it again. Enabling returns it to `pending` with its
    approval dropped: a manager approves a card again. False when there is no such agent."""
    del actor  # recorded by the caller's audit row
    if not _aid(agent_id) or conn.execute("SELECT 1 FROM cc_a2a_agents WHERE agent_id = %s FOR UPDATE",
                                          (agent_id,)).fetchone() is None:
        return False
    if disabled:
        conn.execute("UPDATE cc_a2a_agents SET status = 'disabled' WHERE agent_id = %s", (agent_id,))
    else:
        conn.execute("""UPDATE cc_a2a_agents SET status = 'pending', approved_digest = NULL, approved_at = NULL,
                        approved_by = NULL WHERE agent_id = %s AND status = 'disabled'""", (agent_id,))
    # AG5: the agent's principal (when it is enabled as a caller) follows the agent.
    conn.execute("""UPDATE cc_principals SET status = %s WHERE kind = 'agent' AND principal_id =
                    (SELECT asset_id FROM cc_a2a_agents WHERE agent_id = %s)""",
                 ("disabled" if disabled else "active", agent_id))
    _bump(conn)
    withdraw(conn)
    return True


def _drop_principals(conn: Any, agent_ids: list) -> None:
    """AG5: the principals of agents about to be deleted are disabled, their credentials and tokens revoked."""
    for (asset,) in conn.execute("""SELECT g.asset_id FROM cc_a2a_agents g JOIN cc_principals p
                                    ON p.principal_id = g.asset_id AND p.kind = 'agent'
                                    WHERE g.agent_id = ANY(%s)""", (agent_ids,)).fetchall():
        conn.execute("UPDATE cc_principals SET status = 'disabled' WHERE principal_id = %s", (asset,))
        idp_store.revoke_principal_credentials(conn, asset, "a2a_gateway")


def _drop_rows(conn: Any, agent_ids: list) -> None:
    _drop_principals(conn, agent_ids)
    for table in ("cc_a2a_push_configs", "cc_a2a_tickets", "cc_a2a_contexts", "cc_a2a_tasks", "cc_a2a_cards"):
        conn.execute(f"DELETE FROM {table} WHERE agent_id = ANY(%s)", (agent_ids,))
    conn.execute("DELETE FROM cc_a2a_agents WHERE agent_id = ANY(%s)", (agent_ids,))


def delete_agent(conn: Any, agent_id: str) -> bool:
    """Delete an agent row with its cards, tasks, contexts, tickets and push configs; bumps the version and withdraws.
    False when none."""
    if not _aid(agent_id) or conn.execute("SELECT 1 FROM cc_a2a_agents WHERE agent_id = %s FOR UPDATE",
                                          (agent_id,)).fetchone() is None:
        return False
    _drop_rows(conn, [agent_id])
    _bump(conn)
    withdraw(conn)
    return True


def delete_for_asset(conn: Any, asset_id: str) -> int:
    """Remove the agent rows of an asset about to be deleted (the caller bumps and withdraws itself). Returns the rows
    removed."""
    ids = [r[0] for r in conn.execute("SELECT agent_id FROM cc_a2a_agents WHERE asset_id = %s FOR UPDATE",
                                      (asset_id,)).fetchall()]
    if ids:
        _drop_rows(conn, ids)
    return len(ids)


def enable_agent_principal(conn: Any, agent_id: str, workspaces: list, actor: str) -> dict:
    """AG5: make a registered agent a caller. The principal is the agent's asset id (kind `agent`, created or made
    active again), a member (`user`) of each workspace in `workspaces` (each must exist, be active and bind the agent
    asset's catalog), and gets one new OAuth client credential through the service-principal path:
    `{"principal_id", "client_id", "client_secret"}` (the secret is shown once). Grants on other assets are given to
    the principal like to any other. A2aStoreError (fixed) when the agent is unknown or disabled, an id is already a
    principal of another kind, or a workspace does not qualify."""
    if not _aid(agent_id):
        raise A2aStoreError("unknown agent")
    r = conn.execute("""SELECT g.asset_id, g.status, a.name, n.catalog_id FROM cc_a2a_agents g
                        JOIN cc_assets a ON a.asset_id = g.asset_id
                        LEFT JOIN cc_namespaces n ON n.namespace_id = a.namespace_id
                        WHERE g.agent_id = %s FOR UPDATE OF g""", (agent_id,)).fetchone()
    if r is None:
        raise A2aStoreError("unknown agent")
    asset, status, name, catalog_id = r
    if status == "disabled":
        raise A2aStoreError("the agent is disabled")
    if (not isinstance(workspaces, (list, tuple)) or not 1 <= len(workspaces) <= 64
            or len(set(workspaces)) != len(workspaces)):
        raise A2aStoreError("name 1 to 64 distinct workspaces")
    for ws in workspaces:
        _workspace(ws)
        ok = conn.execute("""SELECT 1 FROM cc_workspaces w JOIN cc_workspace_bindings b
                             ON b.workspace_id = w.workspace_id AND b.catalog_id = %s
                             WHERE w.workspace_id = %s AND w.status = 'active'""", (catalog_id, ws)).fetchone()
        if ok is None:
            raise A2aStoreError("a workspace must be active and bind the agent's catalog")
    kind = conn.execute("SELECT kind FROM cc_principals WHERE principal_id = %s FOR UPDATE", (asset,)).fetchone()
    if kind is not None and kind[0] != "agent":
        raise A2aStoreError("the agent's id is already a principal of another kind")
    if kind is None:
        conn.execute("""INSERT INTO cc_principals (principal_id, kind, display_name, created_by)
                        VALUES (%s, 'agent', %s, %s)""", (asset, (name or "")[:128], actor))
    else:
        conn.execute("UPDATE cc_principals SET status = 'active' WHERE principal_id = %s", (asset,))
    for ws in workspaces:
        conn.execute("""INSERT INTO cc_workspace_members (workspace_id, principal_id, ws_role, added_by)
                        VALUES (%s, %s, 'operator', %s) ON CONFLICT (workspace_id, principal_id) DO NOTHING""",
                     (ws, asset, actor))
    cred = idp_store.issue_client_credential(conn, asset, actor)
    _bump(conn)
    return {"principal_id": asset, **cred}


def read_agents(conn: Any) -> tuple:
    """For the policy snapshot (read in its transaction): every agent row `{"agent_id", "asset_id", "name",
    "namespace_id", "card_url", "credential_ref", "credential_header", "probe_ttl_s", "status", "approved_digest",
    "max_depth", "delegation", "forward_identity", "subject", "task_limits", "caller_rpm", "caller_open_tasks",
    "allow_binary_parts", "upstream_auth", "org_id"}` in name order. No card bodies. `org_id` (the asset's catalog's
    org, "" when not joined) keys the gateway's probe cache (C3 R3 SO24)."""
    keys = ("agent_id", "asset_id", "name", "namespace_id", "card_url", "credential_ref", "credential_header",
            "probe_ttl_s", "status", "approved_digest", "max_depth", "delegation", "forward_identity", "subject",
            "task_limits", "caller_rpm", "caller_open_tasks", "allow_binary_parts", "upstream_auth", "org_id")
    rows = conn.execute("""SELECT g.agent_id, g.asset_id, a.name, a.namespace_id, g.card_url, g.credential_ref,
                           g.credential_header, g.probe_ttl_s, g.status, g.approved_digest, g.max_depth, g.delegation,
                           g.forward_identity, g.subject, g.task_limits, g.caller_rpm, g.caller_open_tasks,
                           g.allow_binary_parts, g.upstream_auth, COALESCE(c.org_id, '')
                           FROM cc_a2a_agents g JOIN cc_assets a ON a.asset_id = g.asset_id
                           LEFT JOIN cc_namespaces n ON n.namespace_id = a.namespace_id
                           LEFT JOIN cc_catalogs c ON c.catalog_id = n.catalog_id
                           ORDER BY a.name, g.agent_id""").fetchall()
    return tuple(dict(zip(keys, r)) for r in rows)


# --- cards ---------------------------------------------------------------------------------------------------------

def _canonical(digest: Any, canonical: Any) -> str:
    """The canonical snapshot text when the core digests it to `digest` (a republish with the digest is the core's
    check); else A2aStoreError (fixed message). `canonical` is the text `card_snapshot` answered, or its object."""
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise A2aStoreError("card does not match its digest")
    if isinstance(canonical, dict):
        try:
            canonical = json.dumps(canonical, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError):
            raise A2aStoreError("card does not match its digest") from None
    if not isinstance(canonical, str):
        raise A2aStoreError("card does not match its digest")
    if len(canonical.encode("utf-8")) > CARD_MAX_BYTES:
        raise A2aStoreError("card is larger than 1 MiB")
    out = a2a_core.handle({"v": 1, "op": "card_republish", "snapshot": canonical, "digest": digest,
                           "gateway_url": "https://cc.invalid/a2a/w/a", "push_enabled": False, "delegation": False})
    if out.get("ok") is not True:
        raise A2aStoreError("card does not match its digest")
    return canonical


def observe(conn: Any, agent_id: str, digest: str, canonical: Any, replica: str, *, card_url: Optional[str],
            signed: bool = False) -> Optional[dict]:
    """Record a probe's card (`card_snapshot`'s `canonical` and `digest`; the digest is checked by the core) seen by
    `replica` probing `card_url`. When `card_url` is not the agent's current URL (it was edited while the probe ran)
    nothing is written: EndpointChanged. `pending`, `quarantined` and `disabled` stay as they are; `approved` with
    another digest than the approved one becomes `quarantined` (bump + withdraw). Keeps the approved card and the
    newest CARD_HISTORY observations.
    -> `{"status", "quarantined"}` (`quarantined`: this call quarantined), or None when there is no such agent."""
    text = _canonical(digest, canonical)
    if not isinstance(replica, str) or not replica or len(replica) > 48:
        raise A2aStoreError("replica must be 1-48 characters")
    if not _aid(agent_id):
        return None
    row = conn.execute("""SELECT status, approved_digest, card_url FROM cc_a2a_agents WHERE agent_id = %s FOR UPDATE""",
                       (agent_id,)).fetchone()
    if row is None:
        return None
    status, approved, current = row
    if not isinstance(card_url, str) or card_url != current:
        raise EndpointChanged()
    conn.execute("""INSERT INTO cc_a2a_cards (agent_id, digest, card, observed_by, signed)
                    VALUES (%s, %s, %s::jsonb, %s, %s)
                    ON CONFLICT (agent_id, digest) DO UPDATE SET observed_at = clock_timestamp(),
                    observed_by = EXCLUDED.observed_by, signed = EXCLUDED.signed""",
                 (agent_id, digest, text, replica, bool(signed)))
    conn.execute("""DELETE FROM cc_a2a_cards WHERE agent_id = %(g)s AND digest <> COALESCE(%(a)s, '')
                    AND digest NOT IN (SELECT digest FROM cc_a2a_cards WHERE agent_id = %(g)s
                                       ORDER BY observed_at DESC, digest LIMIT %(n)s)""",
                 {"g": agent_id, "a": approved, "n": CARD_HISTORY})
    if status == "approved" and digest != approved:
        conn.execute("UPDATE cc_a2a_agents SET status = 'quarantined' WHERE agent_id = %s", (agent_id,))
        _bump(conn)
        withdraw(conn)
        return {"status": "quarantined", "quarantined": True}
    return {"status": status, "quarantined": False}


def _newest(conn: Any, agent_id: str) -> Optional[tuple]:
    return conn.execute("""SELECT digest, card::text FROM cc_a2a_cards WHERE agent_id = %s
                           ORDER BY observed_at DESC, digest LIMIT 1""", (agent_id,)).fetchone()


def approve(conn: Any, agent_id: str, digest: str, actor: str) -> bool:
    """Approve `digest`, which must be the agent's newest observation (else CardChanged, also when nothing was
    observed). Bumps the version and withdraws (the previously approved card, and every replica's cached state, are
    replaced). False when there is no such agent or it is disabled; True otherwise (also when already approved)."""
    if not _aid(agent_id):
        return False
    row = conn.execute("SELECT status, approved_digest FROM cc_a2a_agents WHERE agent_id = %s FOR UPDATE",
                       (agent_id,)).fetchone()
    if row is None or row[0] == "disabled":
        return False
    newest = _newest(conn, agent_id)
    if newest is None or not isinstance(digest, str) or newest[0] != digest:
        raise CardChanged()
    if row == ("approved", digest):
        return True
    conn.execute("""UPDATE cc_a2a_agents SET status = 'approved', approved_digest = %s, approved_at = NOW(),
                    approved_by = %s WHERE agent_id = %s""", (digest, str(actor)[:255], agent_id))
    _bump(conn)
    withdraw(conn)
    return True


def diff(conn: Any, agent_id: str) -> Optional[dict]:
    """What the newest observation changes against the approved card: `{"approved_digest", "observed_digest", "diff"`
    (cc-a2a `card_diff`; against nothing when none is approved)`, "card"` (the newest observation's canonical text, for
    the reviewer)`, "approved_card"` (the approved canonical text, or None)`, "signed"}`, or None when there is no agent
    or no observation."""
    if not _aid(agent_id):
        return None
    row = conn.execute("SELECT approved_digest FROM cc_a2a_agents WHERE agent_id = %s", (agent_id,)).fetchone()
    newest = _newest(conn, agent_id) if row is not None else None
    if newest is None:
        return None
    approved = None
    if row[0] is not None:
        a = conn.execute("SELECT card::text FROM cc_a2a_cards WHERE agent_id = %s AND digest = %s",
                         (agent_id, row[0])).fetchone()
        approved = a[0] if a else None
    out = a2a_core.handle({"v": 1, "op": "card_diff", "old": approved, "new": newest[1]})
    if out.get("ok") is not True:
        return None
    out.pop("ok", None)
    signed = conn.execute("SELECT signed FROM cc_a2a_cards WHERE agent_id = %s AND digest = %s",
                          (agent_id, newest[0])).fetchone()
    return {"approved_digest": row[0], "observed_digest": newest[0], "diff": out, "card": newest[1],
            "approved_card": approved, "signed": bool(signed and signed[0])}


def approved_card(conn: Any, agent_id: str) -> Optional[str]:
    """The approved card's canonical text (for the republished card), or None when none is approved."""
    if not _aid(agent_id):
        return None
    r = conn.execute("""SELECT x.card::text FROM cc_a2a_agents g JOIN cc_a2a_cards x
                        ON x.agent_id = g.agent_id AND x.digest = g.approved_digest
                        WHERE g.agent_id = %s AND g.status = 'approved'""", (agent_id,)).fetchone()
    return None if r is None else r[0]


# --- tasks ---------------------------------------------------------------------------------------------------------

def chain_digest(chain: list) -> Optional[str]:
    """The binding's chain digest (cc-a2a `chain_digest`); None when the chain is not acceptable."""
    out = a2a_core.handle({"v": 1, "op": "chain_digest", "chain": chain})
    d = out.get("digest")
    return d if out.get("ok") is True and isinstance(d, str) else None


def _uuid(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not _UUID.fullmatch(value.lower()):
        raise A2aStoreError("run ids must be UUIDs")
    return value.lower()


def create_task(conn: Any, *, workspace_id: str, task_id: str, agent_id: str, origin_principal: str, chain: list,
                chain_digest: str, depth: int, limits: Optional[dict], open_limit: int,
                caller_run_id: Optional[str] = None, task_run_id: Optional[str] = None,
                upstream_task_id: Optional[str] = None, context_id: Optional[str] = None, messages: int = 0,
                byte_count: int = 0) -> None:
    """Create a task row (AG18, AG21): the caller's open tasks at the agent (rows of this workspace, not ended, not past
    their deadline) are counted in this transaction under an advisory lock on (workspace, agent, origin), so two
    concurrent creations cannot both pass the limit. TooManyOpenTasks when `open_limit` is reached. The deadline is
    `limits.max_wall_s` from now. `messages` / `byte_count`: the first message's counters, written with the row (the
    same as a `touch_task` after it, one statement fewer)."""
    _workspace(workspace_id)
    if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id) or not _aid(agent_id):
        raise A2aStoreError("invalid task or agent id")
    _text(origin_principal, "origin_principal", 255)
    if (not isinstance(chain, list) or not 1 <= len(chain) <= 8 or not all(isinstance(c, str) and c for c in chain)
            or not isinstance(chain_digest, str) or not _DIGEST.fullmatch(chain_digest)):
        raise A2aStoreError("invalid chain")
    depth = _int(depth, "depth", 0, 8)
    limits = normalize_limits(limits)
    open_limit = _int(open_limit, "open_limit", 1, 1000)
    messages = _int(messages, "messages", 0, 1_000_000)
    byte_count = _int(byte_count, "bytes", 0, 1 << 40)
    if upstream_task_id is not None and not _VISIBLE.fullmatch(upstream_task_id):
        raise A2aStoreError("invalid upstream id")
    if context_id is not None and not _CONTEXT_ID.fullmatch(context_id):
        raise A2aStoreError("invalid context id")
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("a2a_open:" + workspace_id + "/" + agent_id + "/"
                                                                 + origin_principal,))
    (open_now,) = conn.execute("""SELECT count(*) FROM cc_a2a_tasks WHERE workspace_id = %s AND agent_id = %s
                                   AND origin_principal = %s AND ended_at IS NULL AND deadline > NOW()
                                   AND state <> ALL(%s)""",
                               (workspace_id, agent_id, origin_principal, list(TERMINAL_STATES))).fetchone()
    if open_now >= open_limit:
        raise TooManyOpenTasks()
    try:
        conn.execute("""INSERT INTO cc_a2a_tasks (workspace_id, task_id, agent_id, origin_principal, chain,
                        chain_digest, depth, upstream_task_id, context_id, caller_run_id, task_run_id, limits,
                        deadline, messages, bytes)
                        VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s::jsonb,
                                NOW() + make_interval(secs => %s), %s, %s)""",
                     (workspace_id, task_id, agent_id, origin_principal, json.dumps(chain), chain_digest, depth,
                      upstream_task_id, context_id, _uuid(caller_run_id), _uuid(task_run_id), json.dumps(limits),
                      limits["max_wall_s"], messages, byte_count))
    except Exception as e:  # noqa: BLE001 - a duplicate task or upstream id: a fixed refusal, never the ids
        if getattr(e, "sqlstate", None) == "23505":
            raise A2aStoreError("task already exists") from None
        raise


def bind_upstream_task(conn: Any, workspace_id: str, task_id: str, upstream_task_id: str,
                       context_id: Optional[str] = None) -> bool:
    """Record the upstream's id for a task created before the upstream answered (the mapping the host stores before
    relaying). False when there is no such task, or it already has another upstream id."""
    if not _VISIBLE.fullmatch(upstream_task_id or ""):
        raise A2aStoreError("invalid upstream id")
    if context_id is not None and not _CONTEXT_ID.fullmatch(context_id):
        raise A2aStoreError("invalid context id")
    try:
        return conn.execute("""UPDATE cc_a2a_tasks SET upstream_task_id = %s, context_id = COALESCE(%s, context_id)
                               WHERE workspace_id = %s AND task_id = %s
                               AND (upstream_task_id IS NULL OR upstream_task_id = %s)""",
                            (upstream_task_id, context_id, workspace_id, task_id, upstream_task_id)).rowcount == 1
    except Exception as e:  # noqa: BLE001 - the upstream id already belongs to another task: a fixed refusal
        if getattr(e, "sqlstate", None) == "23505":
            raise A2aStoreError("upstream id already mapped") from None
        raise


def touch_task(conn: Any, workspace_id: str, task_id: str, *, messages: int = 0, byte_count: int = 0,
               state: Optional[str] = None, refusal: Optional[str] = None) -> Optional[dict]:
    """One `UPDATE ... RETURNING` per message, shared by replicas (AG19): add `messages` and `byte_count` to the task's
    counters, record the last `state` (a terminal state ends the task; a task that has ended keeps its state) and the
    last `refusal`. -> the budget facts `{"messages", "bytes", "age_s", "state", "ended", "expired", "limits",
    "task_run_id"}` (the gate's counters are the first three), or None when there is no such task."""
    _int(messages, "messages", 0, 1_000_000)
    _int(byte_count, "bytes", 0, 1 << 40)
    if state is not None and (not isinstance(state, str) or not re.fullmatch(r"[A-Z_]{1,40}", state)):
        raise A2aStoreError("invalid state")
    if refusal is not None and (not isinstance(refusal, str) or not re.fullmatch(r"[a-z0-9_]{1,64}", refusal)):
        raise A2aStoreError("invalid refusal")
    r = conn.execute("""UPDATE cc_a2a_tasks SET messages = messages + %(m)s, bytes = bytes + %(b)s,
                        state = CASE WHEN ended_at IS NOT NULL OR %(s)s::text IS NULL THEN state ELSE %(s)s END,
                        ended_at = CASE WHEN ended_at IS NULL AND %(s)s::text = ANY(%(t)s) THEN NOW() ELSE ended_at END,
                        last_refusal = COALESCE(%(r)s, last_refusal), updated_at = NOW()
                        WHERE workspace_id = %(w)s AND task_id = %(i)s
                        RETURNING messages, bytes, EXTRACT(EPOCH FROM (NOW() - created_at))::float8, state,
                                  ended_at IS NOT NULL, deadline <= NOW(), limits, task_run_id::text""",
                     {"m": messages, "b": byte_count, "s": state, "t": list(TERMINAL_STATES), "r": refusal,
                      "w": workspace_id, "i": task_id}).fetchone()
    if r is None:
        return None
    return {"messages": r[0], "bytes": r[1], "age_s": r[2], "state": r[3], "ended": r[4], "expired": r[5],
            "limits": r[6], "task_run_id": r[7]}


def _binding(workspace_id: str, origin: str, digest: str, agent_id: str) -> dict:
    return {"workspace": workspace_id, "origin": origin, "chain_digest": digest.strip(), "agent": agent_id}


def find_tasks(conn: Any, workspace_id: str, task_ids: list) -> dict:
    """`{task_id: row | None}` for the gate (`lookups.tasks`), in the gate's task row shape: `{"binding",
    "upstream_id", "state", "expired", "context_id", "context_upstream_id"}` (the task's context: its gateway id and
    the upstream's, both or neither; a context id with no mapping row is left out). `upstream_id` is None for a task
    whose first answer has not been mapped yet. Only this workspace's rows exist for the lookup; an id of another
    workspace is None."""
    ids = [t for t in task_ids if isinstance(t, str) and _TASK_ID.fullmatch(t)]
    out: dict = {t: None for t in task_ids if isinstance(t, str)}
    if not ids:
        return out
    for tid, agent, origin, digest, up, ctx, ctx_up, state, expired in conn.execute(
            """SELECT t.task_id, t.agent_id, t.origin_principal, t.chain_digest, t.upstream_task_id, c.context_id,
                      c.upstream_context_id, t.state, (t.ended_at IS NOT NULL OR t.deadline <= NOW())
               FROM cc_a2a_tasks t LEFT JOIN cc_a2a_contexts c
                 ON c.workspace_id = t.workspace_id AND c.context_id = t.context_id AND c.agent_id = t.agent_id
               WHERE t.workspace_id = %s AND t.task_id = ANY(%s)""", (workspace_id, ids)).fetchall():
        out[tid] = {"binding": _binding(workspace_id, origin, digest, agent), "upstream_id": up, "state": state,
                    "expired": bool(expired), "context_id": ctx if ctx_up is not None else None,
                    "context_upstream_id": ctx_up}
    return out


def end_task(conn: Any, workspace_id: str, task_id: str, state: str, refusal: Optional[str] = None) -> bool:
    """End a task that has not ended (AG19: a budget stop): `state` and `refusal` recorded, `ended_at` set. True only
    for the one call that ended it (a compare-and-set, so replicas racing on the same task cancel upstream once)."""
    if not isinstance(state, str) or state not in TERMINAL_STATES:
        raise A2aStoreError("invalid state")
    if refusal is not None and (not isinstance(refusal, str) or not re.fullmatch(r"[a-z0-9_]{1,64}", refusal)):
        raise A2aStoreError("invalid refusal")
    return conn.execute("""UPDATE cc_a2a_tasks SET state = %s, ended_at = NOW(), updated_at = NOW(),
                           last_refusal = COALESCE(%s, last_refusal)
                           WHERE workspace_id = %s AND task_id = %s AND ended_at IS NULL""",
                        (state, refusal, workspace_id, task_id)).rowcount == 1


#: The namespace of task run ids (AG20): `uuid5(NS_A2A, "<workspace>/<gateway task id>")` (task ids are unique per
#: workspace only, so the workspace is part of the name).
NS_A2A = uuid.uuid5(uuid.NAMESPACE_URL, "https://contextcompiler.dev/a2a/task-run")


def task_run_id(workspace_id: str, task_id: str) -> str:
    """The run id of a gateway task (AG20, AG22)."""
    return str(uuid.uuid5(NS_A2A, f"{workspace_id}/{task_id}"))


def ensure_task_run(conn: Any, *, workspace_id: str, task_id: str, parent_run_id: Optional[str], principal: str,
                    chain: list, credential: Optional[str] = None) -> str:
    """Create the task's run through the runs path the embedded ingest uses (AG20, AG22): a `cc_runs` row (client
    `a2a`, `parent_run_id` the caller's run when linked) attributed to the workspace (`cc_run_workspaces`). A run id
    already attributed to another workspace raises A2aStoreError (fixed message). -> the run id."""
    from context_compiler.metrics.postgres import _RUN_DEFAULTS, UPSERT_RUN_SQL
    run = task_run_id(_workspace(workspace_id), task_id)
    parent = _uuid(parent_run_id)
    # one round trip for both facts: the run's workspace (if attributed) and whether the run row exists
    owner, exists = conn.execute("""SELECT (SELECT workspace_id FROM cc_run_workspaces WHERE run_id = %s::uuid),
                                           EXISTS (SELECT 1 FROM cc_runs WHERE run_id = %s::uuid)""",
                                 (run, run)).fetchone()
    owner = (owner,) if owner is not None else None
    if owner is not None and owner[0] != workspace_id:
        raise A2aStoreError("run belongs to another workspace")
    if not exists:
        now = time.time()
        conn.execute(UPSERT_RUN_SQL, {**_RUN_DEFAULTS, "run_id": run, "parent_run_id": parent, "started_at": now,
                                      "ended_at": now, "client": "a2a", "requests": 0,
                                      "path": "gateway", "origin_reason": "no_prompt"})
    if owner is None:
        workspace_store.attribute_run(conn, {"run_id": run, "workspace": workspace_id, "principal": principal,
                                             "credential": credential, "chain": list(chain)})
    return run


def find_task_by_upstream(conn: Any, workspace_id: str, agent_id: str, upstream_task_id: str) -> Optional[str]:
    """The gateway task id of an upstream task id at an agent in a workspace, or None."""
    if not _aid(agent_id) or not _VISIBLE.fullmatch(upstream_task_id or ""):
        return None
    r = conn.execute("""SELECT task_id FROM cc_a2a_tasks WHERE workspace_id = %s AND agent_id = %s
                        AND upstream_task_id = %s""", (workspace_id, agent_id, upstream_task_id)).fetchone()
    return None if r is None else r[0]


def list_tasks(conn: Any, workspace_id: str, agent_id: str, origin_principal: str, digest: str,
               limit: int = 1000) -> list:
    """The caller's task rows at an agent for `ListTasks` (the gate's rows): `{"binding", "id", "state", "context",
    "created_at", "updated_at"}`, newest first. Only rows of the caller's binding."""
    limit = _int(limit, "limit", 1, 10_000)
    rows = conn.execute("""SELECT task_id, state, context_id, created_at, updated_at FROM cc_a2a_tasks
                           WHERE workspace_id = %s AND agent_id = %s AND origin_principal = %s AND chain_digest = %s
                           ORDER BY created_at DESC, task_id LIMIT %s""",
                        (workspace_id, agent_id, origin_principal, digest, limit)).fetchall()
    b = _binding(workspace_id, origin_principal, digest, agent_id)
    return [{"binding": b, "id": t, "state": s, "context": c, "created_at": ca.isoformat(),
             "updated_at": ua.isoformat()} for t, s, c, ca, ua in rows]


# --- contexts ------------------------------------------------------------------------------------------------------

def bind_context(conn: Any, workspace_id: str, context_id: str, agent_id: str, origin_principal: str, digest: str,
                 upstream_context_id: str) -> None:
    """Store the mapping of a gateway context id to the upstream's, before the answer is relayed (AG18). The upstream
    id is unique per (workspace, agent): a second gateway id for it is refused."""
    _workspace(workspace_id)
    if not isinstance(context_id, str) or not _CONTEXT_ID.fullmatch(context_id) or not _aid(agent_id):
        raise A2aStoreError("invalid context or agent id")
    _text(origin_principal, "origin_principal", 255)
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest) or not _VISIBLE.fullmatch(upstream_context_id or ""):
        raise A2aStoreError("invalid context binding")
    try:
        conn.execute("""INSERT INTO cc_a2a_contexts (workspace_id, context_id, agent_id, origin_principal,
                        chain_digest, upstream_context_id) VALUES (%s, %s, %s, %s, %s, %s)""",
                     (workspace_id, context_id, agent_id, origin_principal, digest, upstream_context_id))
    except Exception as e:  # noqa: BLE001 - a duplicate mapping: a fixed refusal, never the ids
        if getattr(e, "sqlstate", None) == "23505":
            raise A2aStoreError("context already mapped") from None
        raise


def find_contexts(conn: Any, workspace_id: str, context_ids: list) -> dict:
    """`{context_id: {"binding", "upstream_id"} | None}` for the gate (`lookups.contexts`), this workspace's rows only."""
    ids = [c for c in context_ids if isinstance(c, str) and _CONTEXT_ID.fullmatch(c)]
    out: dict = {c: None for c in context_ids if isinstance(c, str)}
    if not ids:
        return out
    for cid, agent, origin, digest, up in conn.execute(
            """SELECT context_id, agent_id, origin_principal, chain_digest, upstream_context_id FROM cc_a2a_contexts
               WHERE workspace_id = %s AND context_id = ANY(%s)""", (workspace_id, ids)).fetchall():
        out[cid] = {"binding": _binding(workspace_id, origin, digest, agent), "upstream_id": up}
    return out


def find_context_by_upstream(conn: Any, workspace_id: str, agent_id: str, upstream_context_id: str) -> Optional[str]:
    """The gateway context id of an upstream context id at an agent in a workspace, or None."""
    if not _aid(agent_id) or not _VISIBLE.fullmatch(upstream_context_id or ""):
        return None
    r = conn.execute("""SELECT context_id FROM cc_a2a_contexts WHERE workspace_id = %s AND agent_id = %s
                        AND upstream_context_id = %s""", (workspace_id, agent_id, upstream_context_id)).fetchone()
    return None if r is None else r[0]


# --- tickets -------------------------------------------------------------------------------------------------------

def issue_ticket(conn: Any, *, workspace_id: str, task_id: str, chain: list, audience: str, epoch: int,
                 recheck: dict, ticket: Optional[str] = None, federation: Optional[dict] = None) -> str:
    """Issue a delegation ticket (AG8) for an existing task: returns the `cca2a_` text (shown once; only its SHA-256 is
    stored). The chain (principal ids, origin first, the audience last) is 2 to 8 distinct ids; `depth` is the number
    of its links after the origin; `expires_at` is the task's deadline; `epoch` is the auth epoch now.
    `recheck` is what the access re-check needs when the epoch has moved (a change of epoch does not revoke a
    ticket, the host asks again): `{"asset_id": the audience agent's asset, "max_depth": its limit,
    "callers": the chain without the audience}`, which must agree with the chain, plus optionally `"lineage"`: the
    SHA-256 hex of every ticket this one descends from, root first, the ticket the caller presented last (its own
    lineage plus itself; at most 6, distinct, fewer than the chain's links after the origin). A ticket is live only
    while every ticket of its own lineage is live (cc-identity `ticket_admit`). `ticket`: a ticket minted earlier
    with `idp.ticket_new` (the gateway hands it to the gate before the task row exists); None mints one here."""
    _workspace(workspace_id)
    if federation is not None:
        from context_compiler.assurance import native
        federation = native("peer_lineage",lineage=federation)
    if (not isinstance(chain, list) or not 2 <= len(chain) <= 8 or len(set(chain)) != len(chain)
            or not all(isinstance(c, str) and 0 < len(c) <= 255 for c in chain) or chain[-1] != audience):
        raise A2aStoreError("invalid chain")
    _int(epoch, "epoch", 0, 1 << 62)
    lineage = recheck.get("lineage") if isinstance(recheck, dict) else None
    if (not isinstance(recheck, dict) or set(recheck) - {"lineage"} != {"asset_id", "max_depth", "callers"}
            or ("lineage" in recheck and (not isinstance(lineage, list) or not lineage
                                          or len(lineage) + 2 > len(chain) or len(set(lineage)) != len(lineage)
                                          or not all(isinstance(x, str) and _DIGEST.fullmatch(x) for x in lineage)))
            or not isinstance(recheck["asset_id"], str) or not ASSET_ID.match(recheck["asset_id"])
            or recheck["asset_id"] != audience or recheck["callers"] != chain[:-1]
            or not isinstance(recheck["max_depth"], int) or isinstance(recheck["max_depth"], bool)
            or not 1 <= recheck["max_depth"] <= 7):
        raise A2aStoreError("invalid recheck")
    task = conn.execute("""SELECT agent_id FROM cc_a2a_tasks WHERE workspace_id = %s AND task_id = %s
                           AND ended_at IS NULL AND deadline > NOW() FOR SHARE""", (workspace_id, task_id)).fetchone()
    if task is None:
        raise A2aStoreError("unknown task")
    if ticket is None:
        new = idp.ticket_new()
        if new.get("ok") is not True:
            raise A2aStoreError("tickets are unavailable")
    else:
        h = idp.ticket_hash(ticket)
        if h is None:
            raise A2aStoreError("invalid ticket")
        new = {"ticket": ticket, "hash": h}
    if new["hash"] in (lineage or ()):
        raise A2aStoreError("invalid recheck")
    conn.execute("""INSERT INTO cc_a2a_tickets (ticket_hash, workspace_id, task_id, agent_id, chain, depth, audience,
                    epoch, recheck, expires_at, federation)
                    SELECT %s, workspace_id, task_id, agent_id, %s::jsonb, %s, %s, %s, %s::jsonb, deadline, %s::jsonb
                    FROM cc_a2a_tasks WHERE workspace_id = %s AND task_id = %s""",
                 (new["hash"], json.dumps(chain), len(chain) - 1, audience, epoch, json.dumps(recheck),
                  json.dumps(federation), workspace_id, task_id))
    return new["ticket"]


def find_ticket(conn: Any, ticket: Any, workspace_id: Optional[str] = None) -> Optional[dict]:
    """The stored row of a presented ticket, or None (not a ticket's shape, or unknown; with `workspace_id`, also a
    ticket of another workspace: the lookup is keyed by workspace): `{"row"` (the form `idp.ticket_admit` takes:
    `ticket_hash, task_id, workspace_id, chain, depth, audience, expires_at, ended_at, epoch, lineage`, times in epoch
    seconds)`, "ancestors"` (the rows of its lineage as `ticket_admit` takes them: `ticket_hash, expires_at, ended_at,
    task_open`; a lineage ticket that is gone is simply absent, which ends the ticket)`, "ancestor_tasks"` (the
    lineage's task ids)`, "agent_id", "recheck", "task_run_id", "spend_usd"` (the task's AG20 budget, None when
    unset)`}`. A ticket whose own task has ended, passed its
    deadline or is gone reads as ended (`ended_at` now). The caller admits with `idp.ticket_admit`."""
    h = idp.ticket_hash(ticket)
    if h is None:
        return None
    where, args = "k.ticket_hash = %s", [h]
    if workspace_id is not None:
        where, args = where + " AND k.workspace_id = %s", [h, _workspace(workspace_id)]
    r = conn.execute(f"""SELECT k.ticket_hash, k.task_id, k.workspace_id, k.chain, k.depth, k.audience,
                         EXTRACT(EPOCH FROM k.expires_at)::bigint, EXTRACT(EPOCH FROM k.ended_at)::bigint, k.epoch,
                         k.agent_id, k.recheck, t.task_run_id::text, EXTRACT(EPOCH FROM NOW())::bigint,
                         (t.task_id IS NOT NULL AND t.ended_at IS NULL AND t.deadline > NOW()), t.limits, k.federation
                         FROM cc_a2a_tickets k LEFT JOIN cc_a2a_tasks t
                           ON t.workspace_id = k.workspace_id AND t.task_id = k.task_id
                         WHERE {where}""", args).fetchone()
    if r is None:
        return None
    keys = ("ticket_hash", "task_id", "workspace_id", "chain", "depth", "audience", "expires_at", "ended_at", "epoch")
    row = dict(zip(keys, r[:9]))
    recheck = r[10] if isinstance(r[10], dict) else {}
    lineage = recheck.get("lineage") if isinstance(recheck.get("lineage"), list) else []
    row["lineage"] = [str(x) for x in lineage]
    if row["ended_at"] is None and not r[13]:
        row["ended_at"] = int(r[12])  # its task is over (defence in depth: every ending path also ends its tickets)
    ancestors, tasks = [], []
    if row["lineage"]:
        for ah, at, aexp, aend, aopen in conn.execute(
                """SELECT k.ticket_hash, k.task_id, EXTRACT(EPOCH FROM k.expires_at)::bigint,
                          EXTRACT(EPOCH FROM k.ended_at)::bigint,
                          (t.task_id IS NOT NULL AND t.ended_at IS NULL AND t.deadline > NOW())
                   FROM cc_a2a_tickets k LEFT JOIN cc_a2a_tasks t
                     ON t.workspace_id = k.workspace_id AND t.task_id = k.task_id
                   WHERE k.workspace_id = %s AND k.ticket_hash = ANY(%s)""",
                (row["workspace_id"], row["lineage"])).fetchall():
            ancestors.append({"ticket_hash": ah, "expires_at": int(aexp), "ended_at": aend, "task_open": bool(aopen)})
            tasks.append(at)
    limits = r[14] if isinstance(r[14], dict) else {}
    spend = limits.get("spend_usd")
    spend = spend if isinstance(spend, (int, float)) and not isinstance(spend, bool) and spend > 0 else None
    return {"row": row, "ancestors": ancestors, "ancestor_tasks": tasks, "agent_id": r[9], "recheck": recheck,
            "task_run_id": r[11], "spend_usd": spend,"federation":r[15]}


def reaffirm_ticket(conn: Any, ticket_hash: str, from_epoch: int, to_epoch: int) -> bool:
    """After the host's access re-check found the ticket's chain still allowed on the current snapshot: move the ticket
    to the current epoch so `ticket_admit` stops answering `ticket_revoked` for it. Only forward from the epoch the
    host saw (a ticket another replica already moved is left as it is). True when this call moved it."""
    if not isinstance(ticket_hash, str) or not _DIGEST.fullmatch(ticket_hash):
        return False
    _int(from_epoch, "epoch", 0, 1 << 62)
    _int(to_epoch, "epoch", 0, 1 << 62)
    return conn.execute("""UPDATE cc_a2a_tickets SET epoch = %s WHERE ticket_hash = %s AND epoch = %s AND %s > %s
                           AND ended_at IS NULL""", (to_epoch, ticket_hash, from_epoch, to_epoch,
                                                     from_epoch)).rowcount == 1


def end_tickets_for_task(conn: Any, workspace_id: str, task_id: str) -> int:
    """End every open ticket of a task (a terminal state, a cancel, a budget stop, the deadline). Returns how many."""
    return conn.execute("""UPDATE cc_a2a_tickets SET ended_at = NOW() WHERE workspace_id = %s AND task_id = %s
                           AND ended_at IS NULL""", (workspace_id, task_id)).rowcount


def purge_expired_tickets(conn: Any, keep_s: int = 86_400) -> int:
    """Delete tickets that expired or ended more than `keep_s` seconds ago. Returns how many."""
    keep_s = _int(keep_s, "keep_s", 0, 365 * 86_400)
    return conn.execute("""DELETE FROM cc_a2a_tickets WHERE LEAST(expires_at, COALESCE(ended_at, expires_at))
                           < NOW() - make_interval(secs => %s)""", (keep_s,)).rowcount


# --- caller principals (AG5): the Agents API's reads and the disable write ------------------------------

def caller_states(conn: Any) -> dict:
    """{asset_id: {"enabled": principal active, "credentials": live client credentials, "owner_principal_id": the
    accountable user or None, "owner_chip": Rust's "Role / owner" chip}} of every agent principal."""
    out = {}
    rows = conn.execute("""SELECT p.principal_id, p.status,
                                  (SELECT count(*) FROM cc_service_credentials c
                                   WHERE c.principal_id = p.principal_id AND c.revoked_at IS NULL),
                                  p.owner_principal_id
                           FROM cc_principals p JOIN cc_a2a_agents g ON g.asset_id = p.principal_id
                           WHERE p.kind = 'agent'""").fetchall()
    from context_compiler import owners
    named = owners.names(conn, [r[3] for r in rows])
    for pid, status, n, oid in rows:
        out[pid] = {"enabled": status == "active", "credentials": int(n), "owner_principal_id": oid,
                    "owner_chip": owners.chip("agent", oid, named.get(oid, ""))}
    return out


def agent_assets(conn: Any, limit: int = 1000) -> list:
    """Every hand-registered `agent` asset (the ones a gateway row may reference): `{"asset_id", "name", "namespace",
    "catalog", "registered" (it has a gateway row), "workspaces": [{"id", "name"}]}` (the active workspaces binding its
    catalog: where it may be enabled as a caller)."""
    rows = conn.execute(
        """SELECT a.asset_id, a.name, n.name, c.name,
                  EXISTS (SELECT 1 FROM cc_a2a_agents g WHERE g.asset_id = a.asset_id),
                  COALESCE((SELECT json_agg(json_build_object('id', w.workspace_id, 'name', w.name)
                                            ORDER BY w.name, w.workspace_id)
                            FROM cc_workspace_bindings b JOIN cc_workspaces w ON w.workspace_id = b.workspace_id
                            WHERE b.catalog_id = c.catalog_id AND w.status = 'active'), '[]'::json)
           FROM cc_assets a JOIN cc_namespaces n ON n.namespace_id = a.namespace_id
           JOIN cc_catalogs c ON c.catalog_id = n.catalog_id
           WHERE a.kind = 'agent' AND NOT EXISTS (SELECT 1 FROM cc_connector_nodes cn WHERE cn.node_id = a.asset_id)
           ORDER BY a.name, a.asset_id LIMIT %s""", (int(limit),)).fetchall()
    return [{"asset_id": r[0], "name": r[1], "namespace": r[2], "catalog": r[3], "registered": bool(r[4]),
             "workspaces": r[5] if isinstance(r[5], list) else json.loads(r[5] or "[]")} for r in rows]


def disable_caller(conn: Any, agent_id: str, actor: str) -> Optional[int]:
    """AG5: the agent stops being a caller: its principal disabled, its client credentials and tokens revoked; bumps
    and withdraws. The number of credentials revoked; None when there is no such agent; 0 when it never was a caller
    (nothing written)."""
    r = conn.execute("""SELECT g.asset_id, p.principal_id FROM cc_a2a_agents g
                        LEFT JOIN cc_principals p ON p.principal_id = g.asset_id AND p.kind = 'agent'
                        WHERE g.agent_id = %s FOR UPDATE OF g""", (agent_id,)).fetchone()
    if r is None:
        return None
    if r[1] is None:
        return 0
    conn.execute("UPDATE cc_principals SET status = 'disabled' WHERE principal_id = %s AND kind = 'agent'", (r[0],))
    n = idp_store.revoke_principal_credentials(conn, r[0], actor)
    _bump(conn)
    withdraw(conn)
    return n


# --- push configs --------------------------------------------------------------------------------------------------

def token_hash(token: str) -> str:
    """The stored form of a AQ push token (SHA-256 hex)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_push_config(conn: Any, *, config_id: str, workspace_id: str, task_id: str, agent_id: str,
                       origin_principal: str, digest: str, url: str, token_digest: str,
                       auth_scheme: Optional[str] = None, auth_credential: Optional[bytes] = None,
                       upstream_config_id: Optional[str] = None, chain: Optional[list] = None) -> None:
    """Store a caller's push config (AG24). The caller's credential arrives already encrypted with the vault key
    (`auth_credential`, an opaque blob); the AQ token is stored as `token_digest` (SHA-256 hex) only. At most
    MAX_PUSH_CONFIGS per task. `chain` (C3 R4 Task 9): the caller's chain of principal ids (origin first), whose digest
    must be `digest`; stored so each delivery decides every hop again (`Gateway.push_access`)."""
    _workspace(workspace_id)
    if (not isinstance(chain, list) or not chain or chain[0] != origin_principal
            or chain_digest(list(chain)) != digest):
        raise A2aStoreError("invalid push config")
    if (not isinstance(config_id, str) or not _CONFIG_ID.fullmatch(config_id) or not _TASK_ID.fullmatch(task_id or "")
            or not _aid(agent_id) or not _DIGEST.fullmatch(digest or "") or not _DIGEST.fullmatch(token_digest or "")):
        raise A2aStoreError("invalid push config")
    _text(origin_principal, "origin_principal", 255)
    _text(url, "url", 2048)
    if auth_scheme is not None:
        _text(auth_scheme, "auth_scheme", 32)
    if auth_credential is not None and (not isinstance(auth_credential, (bytes, bytearray)) or not auth_credential
                                        or len(auth_credential) > 16 * 1024):
        raise A2aStoreError("invalid push credential")
    if upstream_config_id is not None and not _VISIBLE.fullmatch(upstream_config_id):
        raise A2aStoreError("invalid upstream id")
    (n,) = conn.execute("SELECT count(*) FROM cc_a2a_push_configs WHERE workspace_id = %s AND task_id = %s",
                        (workspace_id, task_id)).fetchone()
    if n >= MAX_PUSH_CONFIGS:
        raise A2aStoreError("too many push configs")
    conn.execute("""INSERT INTO cc_a2a_push_configs (config_id, workspace_id, task_id, agent_id, origin_principal,
                    chain_digest, url, auth_scheme, auth_credential, token_hash, upstream_config_id, chain)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)""",
                 (config_id, workspace_id, task_id, agent_id, origin_principal, digest, url, auth_scheme,
                  bytes(auth_credential) if auth_credential is not None else None, token_digest, upstream_config_id,
                  json.dumps([str(x) for x in chain])))


def find_push_configs(conn: Any, workspace_id: str, task_id: str, origin_principal: str, digest: str) -> list:
    """The caller's configs of a task for the gate (`lookups`): `{"config_id", "task", "url", "scheme"}`. The credential
    and the token are never in the answer."""
    return [{"config_id": c, "task": t, "url": u, "scheme": s} for c, t, u, s in conn.execute(
        """SELECT config_id, task_id, url, auth_scheme FROM cc_a2a_push_configs
           WHERE workspace_id = %s AND task_id = %s AND origin_principal = %s AND chain_digest = %s
           ORDER BY created_at, config_id""", (workspace_id, task_id, origin_principal, digest)).fetchall()]


def delete_push_config(conn: Any, workspace_id: str, config_id: str, origin_principal: str, digest: str) -> bool:
    """Delete the caller's own config. False when none matches (another caller's, or missing)."""
    return conn.execute("""DELETE FROM cc_a2a_push_configs WHERE workspace_id = %s AND config_id = %s
                           AND origin_principal = %s AND chain_digest = %s""",
                        (workspace_id, config_id, origin_principal, digest)).rowcount == 1


def push_delivery(conn: Any, config_id: str) -> Optional[dict]:
    """For the webhook relay (Task 8), by config id alone (the webhook carries no workspace): `{"workspace_id",
    "task_id", "agent_id", "origin_principal", "chain_digest", "url", "auth_scheme", "auth_credential" (the encrypted
    blob), "token_hash", "chain"}` (`chain`: the caller's principal ids, or None for a config stored before Task 9 or
    one whose chain is unreadable: such a config is never delivered), or None."""
    if not isinstance(config_id, str) or not _CONFIG_ID.fullmatch(config_id):
        return None
    r = conn.execute("""SELECT workspace_id, task_id, agent_id, origin_principal, chain_digest, url, auth_scheme,
                        auth_credential, token_hash, chain FROM cc_a2a_push_configs WHERE config_id = %s""",
                     (config_id,)).fetchone()
    if r is None:
        return None
    keys = ("workspace_id", "task_id", "agent_id", "origin_principal", "chain_digest", "url", "auth_scheme",
            "auth_credential", "token_hash", "chain")
    d = dict(zip(keys, r))
    d["auth_credential"] = bytes(d["auth_credential"]) if d["auth_credential"] is not None else None
    chain = d["chain"]
    if isinstance(chain, str):
        try:
            chain = json.loads(chain)
        except ValueError:
            chain = None
    d["chain"] = (list(chain) if isinstance(chain, list) and chain and all(isinstance(x, str) for x in chain)
                  else None)
    return d

