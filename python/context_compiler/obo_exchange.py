"""On-behalf-of token exchange for the MCP gateway ("act as the caller"): I/O and the cache only. Every decision about
the request and the answer is the Rust core's (`cc-identity::obo` through `_core.obo_build_request` /
`_core.obo_read_answer`); subject tokens are checked with `idp.jwt_validate` / `idp.subject_key`.

Fail closed everywhere: any failure is an `ExchangeRefused` with one of four fixed codes, never a fallback to the
server's static credential.

- The token POST goes through mcp_gateway's pinned machinery (`_resolve`: every resolved address checked by the M6
  rules, then a connection to the checked address), `mcp_store.check_endpoint` first (https; loopback http only with
  CC_MCP_ALLOW_LOOPBACK_HTTP=1). Redirects are never followed; answers are capped at MAX_ANSWER_BYTES; the whole
  exchange is bounded by TIMEOUT_S.
- The client secret is resolved at call time (`mcp_store.resolve_secret`) and never kept.
- The cache is in memory, per replica, keyed by (server, principal, SHA-256 of the subject token, the exchange
  settings): a token is never handed to another principal, another subject token or another server. An entry is kept
  until MARGIN_S before the token's own expiry and never longer than MAX_CACHE_S; at most MAX_ENTRIES entries. One
  exchange per key at a time (single flight). Refusals are not cached.
- Nothing here logs, records or persists a token, a subject token or a secret: logs carry exception type names.
- Revocation = the subject check re-reads the principal's status (cc_principals) on every request, so a disabled or
  removed user is refused at the next request even with a cached token; plus every `cc_auth` notification (a disable
  sends one through `withdraw`) clears the whole cache (`Gateway.invalidate` -> `purge_all`); plus the MAX_CACHE_S
  (300 s) cap on any entry. `purge_principal` / `purge_all` act on this process only (SCIM and the dashboard run in
  another process than the gateway)."""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import threading
import time
import weakref
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from context_compiler import mcp_store

logger = logging.getLogger(__name__)

SUBJECT_HEADER = "X-CC-Subject-Token"
SUBJECT_MISSING = "exchange_subject_missing"
SUBJECT_INVALID = "exchange_subject_invalid"
DENIED = "exchange_denied"
UNAVAILABLE = "exchange_unavailable"
#: HTTP status of each refusal code.
HTTP_STATUS = {SUBJECT_MISSING: 400, SUBJECT_INVALID: 403, DENIED: 403, UNAVAILABLE: 502}

TIMEOUT_S = 10.0
MAX_ANSWER_BYTES = 64 * 1024
MAX_ENTRIES = 1024
MARGIN_S = 30
MAX_CACHE_S = 300
MAX_SUBJECT_BYTES = 16 * 1024
#: The cache owner of the gateway's own (probe) token: no principal id can equal it (it holds a control character).
_GATEWAY_CLIENT = "\x00gateway-client"


class ExchangeRefused(Exception):
    """An exchange refused with a fixed `code` (never a token, a secret or provider text)."""

    def __init__(self, code: str):
        if code not in HTTP_STATUS:
            code = UNAVAILABLE
        super().__init__(code)
        self.code = code

    @property
    def status(self) -> int:
        return HTTP_STATUS[self.code]


def fingerprint(token: str) -> str:
    """A short, non-reversible id of an exchanged token for audit records: the first 12 hex chars of its SHA-256."""
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()[:12]


def _settings(row: dict) -> tuple:
    return (row.get("exchange_style"), row.get("token_endpoint"), row.get("exchange_audience"),
            row.get("exchange_client_id"), row.get("exchange_secret_ref"), bool(row.get("allow_opaque_token")))


def _check_subject(subject_token: Any) -> str:
    if not isinstance(subject_token, str) or not subject_token:
        raise ExchangeRefused(SUBJECT_MISSING)
    if len(subject_token) > MAX_SUBJECT_BYTES or any(ord(c) <= 0x20 or ord(c) >= 0x7f for c in subject_token):
        raise ExchangeRefused(SUBJECT_INVALID)
    return subject_token


# --- the registry (revocation reaches every exchanger of this process) ---------------------------------------------

_LIVE: "weakref.WeakSet[Exchanger]" = weakref.WeakSet()
_LIVE_LOCK = threading.Lock()


def purge_principal(principal_id: str) -> None:
    """Drop every cached token of `principal_id` in every live Exchanger of this process. Never raises."""
    with _LIVE_LOCK:
        live = list(_LIVE)
    for ex in live:
        try:
            ex.purge_principal(principal_id)
        except Exception as e:  # noqa: BLE001 - a purge never breaks the caller
            logger.warning("obo purge failed: %s", type(e).__name__)


def purge_all() -> None:
    with _LIVE_LOCK:
        live = list(_LIVE)
    for ex in live:
        try:
            ex.purge_all()
        except Exception as e:  # noqa: BLE001
            logger.warning("obo purge failed: %s", type(e).__name__)


class _Flight:
    __slots__ = ("done", "token", "code")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.token: Optional[str] = None
        self.code: Optional[str] = None


class Exchanger:
    """Exchanges a caller's subject token for an upstream token (Entra OBO or RFC 8693), cached per (server,
    principal, subject token). `token_for` raises ExchangeRefused."""

    def __init__(self, store_secret: Callable[[Any], Optional[str]] = mcp_store.resolve_secret,
                 clock: Callable[[], float] = time.time, *, timeout: float = TIMEOUT_S,
                 max_entries: int = MAX_ENTRIES, margin_s: float = MARGIN_S, max_cache_s: float = MAX_CACHE_S):
        self._secret, self._clock, self._timeout = store_secret, clock, timeout
        self._max, self._margin, self._cap = max_entries, margin_s, max_cache_s
        self._lock = threading.Lock()
        self._cache: dict = {}  # key -> (token, keep_until)
        self._flights: dict = {}
        self._gen = 0
        self.calls = 0
        with _LIVE_LOCK:
            _LIVE.add(self)

    # --- cache -----------------------------------------------------------------------------------------------------
    def size(self) -> int:
        with self._lock:
            return len(self._cache)

    def purge_principal(self, principal_id: str) -> None:
        with self._lock:
            for k in [k for k in self._cache if k[1] == principal_id]:
                del self._cache[k]
            self._gen += 1

    def purge_all(self) -> None:
        with self._lock:
            self._cache.clear()
            self._gen += 1

    def _store(self, key: tuple, token: str, expires_at: float, gen: int) -> None:
        now = self._clock()
        keep = min(expires_at - self._margin, now + self._cap)
        if keep <= now:
            return
        with self._lock:
            if gen != self._gen:  # purged while this exchange ran: not cached
                return
            if key not in self._cache and len(self._cache) >= self._max:
                for k in [k for k, v in self._cache.items() if v[1] <= now]:
                    del self._cache[k]
                while len(self._cache) >= self._max:
                    del self._cache[next(iter(self._cache))]
            self._cache[key] = (token, keep)

    # --- entry -----------------------------------------------------------------------------------------------------
    def token_for(self, row: dict, principal_id: str, subject_token: Any) -> str:
        subject = _check_subject(subject_token)
        if not isinstance(row, dict) or row.get("credential_mode") != "exchange" or not row.get("server_id") \
                or not isinstance(principal_id, str) or not principal_id:
            raise ExchangeRefused(UNAVAILABLE)
        key = (row["server_id"], principal_id, hashlib.sha256(subject.encode()).hexdigest(), _settings(row))
        return self._cached(key, lambda: self._exchange(row, subject))

    def probe_token_for(self, row: dict) -> Optional[str]:
        """The gateway's own token for probing an `exchange` server (OAuth client-credentials grant with the row's
        `exchange_client_id` and `exchange_secret_ref`, same token endpoint and audience). None when the row has no
        client id or secret reference (no probe identity); raises ExchangeRefused when the provider refuses or cannot
        answer. Cached in this replica under a key no principal can have (so never handed to a caller's request and
        never mixed with a caller's exchanged token), margin and cap as for any exchanged token, and cleared by
        `purge_all`. Request shape: `scope=<audience>` for Entra; for `rfc8693` style the client-credentials request
        carries `audience=<audience>`, a provider extension (not in RFC 6749): an IdP that ignores it issues a token
        for another audience and the answer check refuses it closed as `exchange_denied`. The token is for the prober only: it is never logged, recorded or shown."""
        if not isinstance(row, dict) or row.get("credential_mode") != "exchange" or not row.get("server_id"):
            raise ExchangeRefused(UNAVAILABLE)
        if not row.get("exchange_client_id") or not row.get("exchange_secret_ref"):
            return None
        key = (row["server_id"], _GATEWAY_CLIENT, "", _settings(row))
        return self._cached(key, lambda: self._client_credentials(row))

    def _cached(self, key: tuple, produce: Callable[[], tuple]) -> str:
        leader = False
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None:
                if hit[1] > self._clock():
                    return hit[0]
                del self._cache[key]
            flight = self._flights.get(key)
            if flight is None:
                flight, leader = _Flight(), True
                self._flights[key] = flight
            gen = self._gen
        if not leader:
            if not flight.done.wait(self._timeout + 5.0):
                raise ExchangeRefused(UNAVAILABLE)
            if flight.token is None:
                raise ExchangeRefused(flight.code or UNAVAILABLE)
            return flight.token
        try:
            token, expires_at = produce()
            self._store(key, token, expires_at, gen)
            flight.token = token
            return token
        except ExchangeRefused as e:
            flight.code = e.code
            raise
        except Exception as e:  # noqa: BLE001 - fail closed; the type name only
            logger.warning("obo exchange failed: %s", type(e).__name__)
            flight.code = UNAVAILABLE
            raise ExchangeRefused(UNAVAILABLE) from None
        finally:
            with self._lock:
                self._flights.pop(key, None)
            flight.done.set()

    # --- one exchange ----------------------------------------------------------------------------------------------
    def _config(self, row: dict) -> str:
        from context_compiler.mcp_gateway import loopback_allowed
        return json.dumps({"style": row.get("exchange_style"), "token_endpoint": row.get("token_endpoint"),
                           "client_id": row.get("exchange_client_id"), "audience": row.get("exchange_audience"),
                           "allow_loopback_http": loopback_allowed(),
                           "allow_opaque_token": bool(row.get("allow_opaque_token"))})

    def _exchange(self, row: dict, subject: str) -> tuple:
        from context_compiler import _core
        return self._run(row, lambda config, secret: _core.obo_build_request(config, subject, secret))

    def _client_credentials(self, row: dict) -> tuple:
        from context_compiler import _core
        return self._run(row, _core.obo_build_client_credentials_request)

    def _run(self, row: dict, build: Callable[[str, str], str]) -> tuple:
        """Resolve the client secret (now, never kept), build the request in the core, POST it, validate the answer."""
        from context_compiler import _core
        ref = row.get("exchange_secret_ref")
        try:
            secret = self._secret(ref) if ref else None
        except Exception as e:  # noqa: BLE001
            logger.warning("obo client secret unreadable: %s", type(e).__name__)
            secret = None
        if not secret:
            raise ExchangeRefused(UNAVAILABLE)
        config = self._config(row)
        req = json.loads(build(config, secret))
        del secret
        if req.get("ok") is not True:
            raise ExchangeRefused(str(req.get("code") or UNAVAILABLE))
        self.calls += 1
        status, body = self._post(req["url"], req["content_type"], req["body"])
        out = json.loads(_core.obo_read_answer(config, status, body, int(self._clock())))
        if out.get("ok") is not True:
            raise ExchangeRefused(str(out.get("code") or UNAVAILABLE))
        token, expires_at = out.get("access_token"), out.get("expires_at")
        if not isinstance(token, str) or not token or not isinstance(expires_at, int):
            raise ExchangeRefused(UNAVAILABLE)
        return token, float(expires_at)

    def _post(self, url: str, content_type: str, body: str) -> tuple:
        """`(status, text)` of one POST through the pinned client; ExchangeRefused(UNAVAILABLE) on anything else."""
        from context_compiler import mcp_gateway as gw
        try:
            whole = urlsplit(url)
            # check_endpoint refuses a query; the token endpoint may carry one (kept on the POST), checked without it
            mcp_store.check_endpoint(whole._replace(query="").geturl() if whole.query else url)
        except (mcp_store.McpStoreError, ValueError):
            raise ExchangeRefused(UNAVAILABLE) from None
        parts = whole
        host, tls = parts.hostname or "", parts.scheme == "https"
        port = parts.port or (443 if tls else 80)
        deadline = time.monotonic() + self._timeout
        conn = None
        watchdog = None
        try:
            addrs = gw._resolve(host, port, min(gw.CONNECT_TIMEOUT_S, self._timeout))
            left = deadline - time.monotonic()
            if left <= 0:
                raise ExchangeRefused(UNAVAILABLE)
            conn = (gw._TlsConn if tls else gw._Conn)(host, port, addrs, min(gw.CONNECT_TIMEOUT_S, left))
            watchdog = threading.Timer(left, gw._shutdown, (conn,))
            watchdog.daemon = True
            watchdog.start()
            target = (parts.path or "/") + ("?" + parts.query if parts.query else "")
            conn.request("POST", target, body=body.encode("utf-8"),
                         headers={"Content-Type": content_type, "Accept": "application/json"})
            if conn.sock is not None:
                conn.sock.settimeout(max(0.001, deadline - time.monotonic()))
            resp = conn.getresponse()
            if 300 <= resp.status < 400:  # never followed
                raise ExchangeRefused(UNAVAILABLE)
            raw = resp.read(MAX_ANSWER_BYTES + 1)
            if len(raw) > MAX_ANSWER_BYTES or time.monotonic() > deadline:
                raise ExchangeRefused(UNAVAILABLE)
            return resp.status, raw.decode("utf-8")
        except ExchangeRefused:
            raise
        except (gw.UpstreamUnavailable, OSError, http.client.HTTPException, ValueError) as e:
            logger.warning("obo token endpoint failed: %s", type(e).__name__)
            raise ExchangeRefused(UNAVAILABLE) from None
        finally:
            if watchdog is not None:
                watchdog.cancel()
            if conn is not None:
                conn.close()


# --- the subject check -----------------------------------------------------------------------------------------------

class SubjectVerifier:
    """Checks a caller's subject token before any exchange: a JWT signed by the org's configured OIDC provider
    (`issuer` of cc_idp_settings, keys from its discovery JWKS), for the gateway client (`aud` = the row's
    `exchange_client_id`), not expired; its `idp.subject_key` (`oid`, else `sub`) must be the external id linked to
    the authenticated principal (cc_principals `source` = the provider name, `external_id`), and that principal must
    be an active user or service principal. Anything else is `exchange_subject_invalid`; a provider or database that
    cannot answer is `exchange_unavailable`.

    `settings()` returns the IdP settings (or None); `lookup(source, external_id)` returns (principal_id, kind,
    status) or None. `from_pool` builds both over a psycopg pool.

    Audience: the subject token's `aud` must be exactly the row's `exchange_client_id` (an Entra v2 access token for
    the gateway app carries its client id GUID). A v1 / App ID URI audience (`api://...`) and tokens from any issuer
    other than the configured one (multi-tenant `common` / `organizations` issuers included) are refused: fail
    closed."""

    def __init__(self, settings: Callable[[], Optional[dict]], lookup: Callable[[str, str], Optional[tuple]],
                 providers: Any = None):
        self._settings, self._lookup, self._providers = settings, lookup, providers

    @classmethod
    def from_pool(cls, pool: Any, timeout: float = 2.0) -> "SubjectVerifier":
        def settings() -> Optional[dict]:
            from context_compiler import idp_store
            with pool.connection(timeout=timeout) as conn:
                try:
                    return idp_store.get_settings(conn)
                finally:
                    conn.rollback()

        def lookup(source: str, external_id: str) -> Optional[tuple]:
            with pool.connection(timeout=timeout) as conn:
                try:
                    row = conn.execute("SELECT principal_id, kind, status FROM cc_principals "
                                       "WHERE source = %s AND external_id = %s", (source, external_id)).fetchone()
                    return tuple(row) if row is not None else None
                finally:
                    conn.rollback()
        return cls(settings, lookup)

    def _cache(self) -> Any:
        if self._providers is None:
            from context_compiler.oidc_api import ProviderCache
            self._providers = ProviderCache()
        return self._providers

    def verify(self, row: dict, principal_id: str, subject_token: Any) -> None:
        from context_compiler import idp
        token = _check_subject(subject_token)
        audience = row.get("exchange_client_id") if isinstance(row, dict) else None
        try:
            s = self._settings()
        except Exception as e:  # noqa: BLE001
            logger.warning("obo subject settings unreadable: %s", type(e).__name__)
            raise ExchangeRefused(UNAVAILABLE) from None
        if not (s and s.get("sso_enabled") and s.get("issuer") and s.get("provider_name")) \
                or not isinstance(audience, str) or not audience:
            raise ExchangeRefused(SUBJECT_INVALID)
        issuer = s["issuer"]
        try:
            cache = self._cache()
            doc = cache.discovery(issuer)
            jwks = cache.jwks(doc["jwks_uri"])
        except Exception as e:  # noqa: BLE001 - discovery / JWKS failures: the provider cannot be used
            logger.warning("obo subject keys unavailable: %s", type(e).__name__)
            raise ExchangeRefused(UNAVAILABLE) from None
        out = idp.jwt_validate(token, jwks, issuer, audience)
        if not out["valid"] and out.get("reason") == "unknown_kid":
            try:
                fresh = cache.jwks(doc["jwks_uri"], refresh=True)
            except Exception:  # noqa: BLE001
                fresh = None
            if fresh is not None:
                out = idp.jwt_validate(token, fresh, issuer, audience)
        if not out["valid"]:
            raise ExchangeRefused(SUBJECT_INVALID)
        external_id = idp.subject_key(out["claims"])
        if not external_id:
            raise ExchangeRefused(SUBJECT_INVALID)
        try:
            linked = self._lookup(s["provider_name"], external_id)
        except Exception as e:  # noqa: BLE001
            logger.warning("obo subject lookup failed: %s", type(e).__name__)
            raise ExchangeRefused(UNAVAILABLE) from None
        if (linked is None or linked[0] != principal_id or linked[1] not in ("user", "service_principal")
                or linked[2] != "active"):
            raise ExchangeRefused(SUBJECT_INVALID)

    __call__ = verify
