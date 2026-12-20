"""C3 R3 gateways, proxy inbound glue (plan 2026-10-22-c3-r3-gateways G9-G13, G15, G26): AQ behind a LiteLLM or
Portkey gateway, which calls AQ as its provider with a `gateway_key`. I/O, caching and replay memory only; every
decision is the Rust core's, through `gateway_core`: `gateway_inbound` (mode, source CIDR, forwarded identity, replay,
membership -> the chain `[person, gateway SP]` or a fixed refusal), `gateway_assert_verify` (to learn the assertion's
subject and nonce before the decision) and `gateway_hop_verify` (relays).

- Shared mode only (G1): the proxy builds a `GatewayInbound` in `main()` and hands it to its token resolver
  (`WorkspaceTokenResolver.set_inbound`); a resolver without one (local mode) refuses every gateway key
  `gateway_not_inbound`.
- Snapshot: the registered gateways (`gateway_store.read_gateways`) and the principals' active memberships
  (`gateway_store.inbound_principal`), each kept 30 s and only while the identity listener is healthy, dropped on every
  `cc_auth` notification (a revoked key, an inbound switch-off, a CIDR narrowing, a mode change, a membership removal
  each withdraw, so the next request on every replica sees it).
- Secrets: the assertion secret is a reference (`env:CC_GW_SECRET_<NAME>` / `file:`); its UTF-8 value must be at least
  32 bytes (G11) or it is treated as unavailable (the core refuses 503 `attribution_unavailable`: fail closed).
- Nonces (G11): an assertion whose MAC, gateway and time verify has its nonce inserted into this replica's store
  **before** the decision, atomically (insert-if-absent); `seen_nonce` is "not inserted". So a refused request burns
  its nonce and two concurrent copies of one assertion admit at most one. The store keeps a nonce 120 s and holds at
  most 100k; when full of unexpired nonces the request is refused 503 `attribution_unavailable` (an unexpired nonce
  is never evicted). C3 R3 (SO15): in shared mode the value's keyed digest is then inserted into `cc_single_use`, so a
  value is admitted at most once across every replica; a store error or timeout (250 ms) refuses 503
  `attribution_unavailable` (counted `single_use_unavailable`), never admits.
- Hop markers (G15, `hop()`): see its doc. A missing, forged, stale, repeated or reused marker means "charge".
- Refusals: the core's fixed code and status only, and only for a code in CLIENT_REFUSALS. `invalid_assertion`'s `reason` is counted here (status), never put
  in a response. A core `invalid_request` (e.g. a malformed stored CIDR) or any core error refuses 503
  `attribution_unavailable`: never "skip the check".
- Records (G26): one `cc_request_gateways` row (`direction` inbound, `relay_of`, and the gateway's call id from
  `X-CC-Gateway-Call-Id` when valid: `call_id_of`) per forwarded inbound request, queued and written off the request
  path."""
from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Optional, Union

from context_compiler import _core, catalog, gateway_core, gateway_store
from context_compiler.gateway_upstream import _RecordWriter
from context_compiler.identity import (CREDENTIAL_FAILURES, GATEWAY_CALL_ID, GATEWAY_CALL_ID_HEADER, GATEWAY_KEY_KIND,
                                       GATEWAY_OUTCOMES, LOOKUP_POOL_TIMEOUT_S, TOKEN_PREFIX, Identity, Refusal,
                                       _items, forwarded_counts, forwarded_value)

logger = logging.getLogger(__name__)

SNAPSHOT_TTL_S = 30.0
SECRET_TTL_S = 30.0
#: G11: an assertion nonce is single-use per replica for this long; the store holds at most NONCE_MAX.
NONCE_TTL_S = 120.0
NONCE_MAX = 100_000
MIN_SECRET_BYTES = gateway_core.MIN_SECRET_BYTES
secret_b64 = gateway_core.secret_b64
_UNAVAILABLE = Refusal(503, "attribution_unavailable")
#: The core refusals answered to the client as they are: the inbound gateway outcomes (G13), a user token's own
#: credential refusal, and attribution_unavailable. Anything else (engine_error, invalid_request, unsupported_core
#: from gateway_core's closed answer, an unknown code) is 503 attribution_unavailable: fixed codes only.
CLIENT_REFUSALS = frozenset(GATEWAY_OUTCOMES) | CREDENTIAL_FAILURES | {"attribution_unavailable"}


def call_id_of(headers: Any) -> Optional[str]:
    """The gateway's call id an admitted inbound call carries in `X-CC-Gateway-Call-Id` (the LiteLLM hook sends
    LiteLLM's), when it is exactly one header of 1-128 `A-Z a-z 0-9 _ . : -` holding no AQ token; else None (the
    request then matches its log row by fingerprint). Never a refusal: the id only correlates, it grants nothing."""
    values = [v for k, v in _items(headers) if k.lower() == GATEWAY_CALL_ID_HEADER]
    if len(values) != 1 or not isinstance(values[0], str):
        return None
    v = values[0]
    return v if GATEWAY_CALL_ID.fullmatch(v) and TOKEN_PREFIX not in v.lower() else None


class SingleUse:
    """The single-use values (assertion nonces, relayed request ids) of one replica: a bounded, expiring local set
    and, in shared mode (C3 R3 SO15), the shared store every replica writes (`scale.PostgresSingleUse`).

    `insert(value)` is atomic per value: True when the value is first used (now recorded), False when it was seen (a
    replay), `SingleUse.FULL` (None) when the local set holds `max_items` unexpired values, `SingleUse.UNAVAILABLE`
    when the shared store could not say (error, timeout, no key). The local set is checked first: a local replay
    never reaches the database. Otherwise the value is recorded locally, then inserted into the shared store, and the
    outcome is `cc_scale::single_use::decide`'s (only a row this call inserted admits; a conflict is a replay; an error
    or a timeout is unavailable). Without a shared store the core is told "skipped" (the local set decides, as before
    C3 R3). An unexpired value is never evicted to make room (that would let it be used again); only expired ones are
    dropped. The caller fails closed on FULL and UNAVAILABLE."""

    FULL = None
    UNAVAILABLE = "unavailable"

    def __init__(self, ttl_s: float = NONCE_TTL_S, max_items: int = NONCE_MAX,
                 clock: Callable[[], float] = time.monotonic, *, shared: Any = None, kind: str = "nonce"):
        self.ttl_s, self.max_items, self._clock = ttl_s, max_items, clock
        self.shared, self.kind = shared, kind
        self._seen: OrderedDict = OrderedDict()  # value -> inserted at, oldest first
        self._lock = threading.Lock()

    def _local(self, value: str) -> Optional[bool]:
        now = self._clock()
        with self._lock:
            while self._seen:  # drop the expired, oldest first
                oldest, at = next(iter(self._seen.items()))
                if now - at < self.ttl_s:
                    break
                del self._seen[oldest]
            at = self._seen.get(value)
            if at is not None and now - at < self.ttl_s:
                return False
            if len(self._seen) >= self.max_items:
                return self.FULL
            self._seen[value] = now
            return True

    def insert(self, value: str) -> Union[bool, None, str]:
        local = self._local(value)
        if local is self.FULL:
            return self.FULL
        if local is False:
            shared = "skipped"  # a local replay: the database is never asked
        elif self.shared is None:
            shared = "skipped"
        else:
            try:
                shared = str(self.shared.insert(self.kind, value))
            except Exception as e:  # noqa: BLE001 - fail closed
                logger.warning("single-use store failed: %s", type(e).__name__)
                shared = "error"
        try:
            outcome = _core.scale_single_use_decide(local is False, shared)
        except Exception:  # noqa: BLE001 - an outcome the core does not know: never admit
            return self.UNAVAILABLE
        if outcome == "admit":
            return True
        if outcome == "replay":
            return False
        return self.UNAVAILABLE

    def __len__(self) -> int:
        with self._lock:
            return len(self._seen)


class GatewayInbound:
    """The inbound gateway path of one proxy replica (see the module doc). `pool`: the proxy's database pool;
    `listener`: the identity AuthListener (its notifications drop the caches); `hop_key`:
    `gateway_upstream.hop_key_value(...)` or None (no relay is recognised: every inner request is charged); `hub`: the
    replica's `scale.SnapshotHub` (C3 R3: a `gateway` or `catalog` snapshot move, pushed or pulled, drops the caches
    too: the registrations, and the principals' facts)."""

    def __init__(self, pool: Any, listener: Any = None, hop_key: Optional[str] = None, *,
                 clock: Callable[[], float] = time.monotonic, now: Callable[[], float] = time.time,
                 resolve: Callable[[Any], Optional[str]] = gateway_store.resolve_secret, flush_s: float = 1.0,
                 writer: bool = True, nonces: Optional[SingleUse] = None, hops: Optional[SingleUse] = None,
                 hub: Any = None):
        self._pool, self._listener, self.hop_key = pool, listener, hop_key
        self._clock, self._now, self._resolve = clock, now, resolve
        self._lock = threading.Lock()
        self._gen = 0
        self._gateways: Optional[tuple] = None  # ({gateway_id: row}, read at)
        self._principals: dict = {}  # principal id -> (facts or None, read at)
        self._secrets: dict = {}  # ref -> (base64 or None, read at)
        self.nonces = nonces if nonces is not None else SingleUse(clock=clock)
        self.hops = hops if hops is not None else SingleUse(clock=clock)
        self._counts = {"allowed": {}, "refusals": {}, "assertion_reasons": {}, "hop_verified": 0, "hop_rejected": 0,
                        "hop_reused": 0, "hop_store_full": 0, "nonce_store_full": 0,
                        "single_use_unavailable": 0, "core_errors": 0}
        self._writer = _RecordWriter(pool, flush_s) if writer else None
        if listener is not None and hasattr(listener, "add_callback"):
            listener.add_callback(self.clear)
        if hub is not None:
            hub.register("gateway", self.clear)
            hub.register("catalog", self.clear)

    # -- caches --
    def clear(self) -> None:
        """Drop the snapshot, the principals and the secrets (every cc_auth notification, reconnection, recovery)."""
        with self._lock:
            self._gateways = None
            self._principals = {}
            self._secrets = {}
            self._gen += 1

    def _cache_usable(self) -> bool:
        lst = self._listener
        return lst is None or not hasattr(lst, "healthy") or bool(lst.healthy())

    def _read(self, fn: Callable[[Any], Any]) -> Any:
        with self._pool.connection(timeout=LOOKUP_POOL_TIMEOUT_S) as conn:
            with conn.transaction():
                return fn(conn)

    def gateways(self) -> dict:
        """{gateway_id: row} of every registered gateway; raises when the registration cannot be read."""
        now = self._clock()
        with self._lock:
            snap, gen = self._gateways, self._gen
        if snap is not None and now - snap[1] < SNAPSHOT_TTL_S and self._cache_usable():
            return snap[0]
        rows = self._read(gateway_store.read_gateways)
        out = {g["gateway_id"]: g for g in rows.get("gateways") or () if isinstance(g, dict)}
        with self._lock:
            if gen == self._gen and self._cache_usable():
                self._gateways = (out, now)
        return out

    def principal(self, principal_id: str) -> Optional[dict]:
        """`gateway_store.inbound_principal` of a principal (None when unknown); raises when it cannot be read."""
        now = self._clock()
        with self._lock:
            hit, gen = self._principals.get(principal_id), self._gen
        if hit is not None and now - hit[1] < SNAPSHOT_TTL_S and self._cache_usable():
            return hit[0]
        facts = self._read(lambda c: gateway_store.inbound_principal(c, principal_id))
        with self._lock:
            if gen == self._gen and self._cache_usable():
                if len(self._principals) > 10000:
                    self._principals = {}
                self._principals[principal_id] = (facts, now)
        return facts

    def secret(self, ref: Any) -> Optional[str]:
        """The assertion secret a reference names, as the core takes it; None when unset, unreadable or weak."""
        if not ref:
            return None
        now = self._clock()
        with self._lock:
            hit, gen = self._secrets.get(ref), self._gen
        if hit is not None and now - hit[1] < SECRET_TTL_S and self._cache_usable():
            return hit[0]
        try:
            value = secret_b64(self._resolve(ref))
        except Exception as e:  # noqa: BLE001 - an unreadable reference is unavailable, never an exception upward
            logger.warning("assertion secret not readable: %s", type(e).__name__)
            value = None
        with self._lock:
            if gen == self._gen:
                if len(self._secrets) > 1024:
                    self._secrets = {}
                self._secrets[ref] = (value, now)
        return value

    def _bump(self, group: str, key: str) -> None:
        with self._lock:
            d = self._counts[group]
            d[key] = d.get(key, 0) + 1

    def _refuse(self, status: int, code: str, reason: Any = None) -> Refusal:
        self._bump("refusals", code)
        if code == "invalid_assertion" and isinstance(reason, str) and reason.replace("_", "").isalnum():
            self._bump("assertion_reasons", reason)  # the reason is counted, never answered (G13)
        return Refusal(status, code)

    # -- the decision --
    def decide(self, resolver: Any, entry: Any, token_id: str, headers: Any, source_ip: str) -> Union[Identity,
                                                                                                    Refusal]:
        """The inbound decision for a request whose (checked, allowed) credential is `entry`: a `gateway_key`, or any
        other credential that came with a forwarded identity header (refused forwarded_identity_not_permitted by the
        core). `resolver`: the WorkspaceTokenResolver (the user token is resolved through it). Identity or Refusal."""
        counts = forwarded_counts(headers)
        presented = {"user_token": counts["user_token"], "assertion": counts["assertion"]}
        now = int(self._now())
        is_key = entry.token_kind == GATEWAY_KEY_KIND
        try:
            gw = self.gateways().get(entry.gateway_id) if is_key else None
            if is_key and gw is None:  # a key whose gateway is gone (its keys are revoked with it)
                return self._refuse(403, "gateway_not_inbound")
            sp = self.principal(entry.principal) if is_key else None
        except Exception as e:  # noqa: BLE001 - fail closed: never decided without the registration
            logger.warning("inbound gateway snapshot not readable: %s", type(e).__name__)
            return self._refuse(_UNAVAILABLE.status, _UNAVAILABLE.reason)
        workspace = entry.facts.get("workspace")
        key = {"kind": entry.token_kind, "principal": entry.principal, "workspace": workspace,
               "member_of": list((sp or {}).get("member_of") or ())}
        fields: dict = {"gateway": None, "key": key, "presented": presented, "now": now,
                        "source_ip": source_ip if isinstance(source_ip, str) else "", "seen_nonce": False}
        person: Any = None  # (kind, data) of the resolved person, for the identity
        if gw is not None:
            fields["gateway"] = {"id": gw["gateway_id"], "inbound": bool(gw.get("inbound")),
                                 "mode": gw.get("inbound_identity") or "gateway_only",
                                 "source_cidrs": list(gw.get("source_cidrs") or ()), "kind": gw.get("kind")}
            mode = fields["gateway"]["mode"]
            ambiguous = presented["user_token"] > 1 or presented["assertion"] > 1 or (
                presented["user_token"] and presented["assertion"])
            if presented["user_token"] == 1 and not ambiguous:
                if mode == "user_token":
                    res = resolver.resolve_person(forwarded_value(headers, "x-cc-user-token"))
                    if isinstance(res, Refusal):
                        fields["user"] = {"refuse": res.reason, "status": res.status}
                    else:
                        u, _ = res
                        fields["user"] = {"principal": u.principal, "workspace": u.facts.get("workspace"),
                                          "member_of": [u.facts.get("workspace")]}
                        person = ("token", u)
                else:  # the core refuses a user token this mode does not take before it reads the person
                    fields["user"] = {"refuse": "forwarded_identity_not_permitted", "status": 403}
            if presented["assertion"] == 1 and not ambiguous:
                assertion = forwarded_value(headers, "x-cc-assertion")
                fields["assertion"] = assertion
                if mode == "asserted":
                    secret = self.secret(gw.get("assertion_secret_ref"))
                    fields["secret"] = secret
                    if secret is not None:
                        v = gateway_core.assert_verify(assertion=assertion, secret=secret, gw=gw["gateway_id"],
                                                       now=now)
                        claims = v.get("claims") if v.get("ok") and v.get("valid") else None
                        if isinstance(claims, dict):
                            # Insert-if-absent BEFORE the decision: a refused request burns its nonce.
                            inserted = self.nonces.insert(str(claims.get("nonce")))
                            if inserted is SingleUse.FULL or inserted == SingleUse.UNAVAILABLE:
                                # never evict an unexpired nonce, never admit what the shared store did not insert
                                with self._lock:
                                    self._counts["nonce_store_full" if inserted is SingleUse.FULL
                                                 else "single_use_unavailable"] += 1
                                return self._refuse(_UNAVAILABLE.status, _UNAVAILABLE.reason)
                            fields["seen_nonce"] = not inserted
                            try:
                                facts = self.principal(str(claims.get("sub")))
                            except Exception as e:  # noqa: BLE001
                                logger.warning("asserted subject not readable: %s", type(e).__name__)
                                facts = False
                            if facts is False:
                                fields["user"] = {"refuse": _UNAVAILABLE.reason, "status": _UNAVAILABLE.status}
                            elif facts and facts.get("kind") == "user" and facts.get("status") == "active":
                                fields["user"] = {"principal": str(claims["sub"]), "workspace": None,
                                                  "member_of": list(facts.get("member_of") or ())}
                                person = ("asserted", facts)
        out = gateway_core.inbound(**fields)
        if not out.get("ok"):
            status = out.get("status")
            if (out.get("refuse") in CLIENT_REFUSALS and isinstance(status, int) and not isinstance(status, bool)
                    and 400 <= status <= 599):
                return self._refuse(status, str(out["refuse"]), out.get("reason"))
            with self._lock:
                self._counts["core_errors"] += 1
            logger.warning("inbound gateway decision failed: %s", out.get("error"))
            return self._refuse(_UNAVAILABLE.status, _UNAVAILABLE.reason)
        chain, ws_id, attributed = list(out.get("chain") or ()), out.get("workspace"), out.get("attributed")
        if gw is None or not chain or not isinstance(ws_id, str):  # never expected: an allowed call has all three
            return self._refuse(_UNAVAILABLE.status, _UNAVAILABLE.reason)
        origin = chain[0]
        if attributed == "gateway":
            memberships = [m for m in (sp or {}).get("memberships") or () if m.get("workspace") == ws_id]
            principal = catalog.principal2(origin, resolver.role(origin), entry.kind,
                                           list((sp or {}).get("groups") or ()), (), memberships)
        elif attributed == "user_token" and person and person[0] == "token":
            u = person[1]
            ms = u.facts.get("memberships") or []
            principal = catalog.principal2(origin, resolver.role(origin), u.kind,
                                           sorted({m["via"] for m in ms if m.get("via")}), (), ms)
        elif attributed == "asserted" and person and person[0] == "asserted":
            facts = person[1]
            memberships = [m for m in facts.get("memberships") or () if m.get("workspace") == ws_id]
            principal = catalog.principal2(origin, resolver.role(origin), "user", list(facts.get("groups") or ()),
                                           (), memberships)
        else:
            return self._refuse(_UNAVAILABLE.status, _UNAVAILABLE.reason)
        relay_of = self.hop(headers)
        self._bump("allowed", str(attributed))
        return Identity(org=gw.get("org_id") or catalog.ORG_DEFAULT, workspace=ws_id, principal=principal,
                        chain=tuple(chain), credential_id=token_id, kind=GATEWAY_KEY_KIND,
                        role=principal.get("role") or "viewer",
                        gateway={"gateway_id": gw["gateway_id"], "mode": fields["gateway"]["mode"],
                                 "attributed": attributed, "relay_of": relay_of, "call_id": call_id_of(headers)})

    def hop(self, headers: Any) -> Optional[str]:
        """The outer request id of a relayed call (AQ -> gateway -> this AQ, G15), or None: charge it.

        A relay is recognised only when this replica has a hop key, the call carries exactly one `X-CC-Hop` (any
        case), the core verifies it (HMAC with the hop key, |now - iat| <= 60 s) and its `relay_of` was not used
        before: each marker is single-use (the same kind of store as nonces; across replicas in shared mode). A
        missing, forged, stale, repeated or reused marker, or one the store cannot vouch for, is answered None, so the
        request is charged again: over-count, never under-count. Only called for a call already admitted through a gateway key."""
        counts = forwarded_counts(headers)
        if counts["hop"] == 0:
            return None
        if counts["hop"] > 1 or not self.hop_key:
            with self._lock:
                self._counts["hop_rejected"] += 1
            return None
        v = gateway_core.hop_verify(key=self.hop_key, hop=forwarded_value(headers, "x-cc-hop"), now=int(self._now()))
        relay_of = v.get("relay_of") if v.get("ok") and v.get("valid") else None
        if not isinstance(relay_of, str) or not relay_of:
            with self._lock:
                self._counts["hop_rejected"] += 1
            return None
        inserted = self.hops.insert(relay_of)
        if inserted is not True:  # reused, the store full or unavailable: charged (over-count, never under-count)
            with self._lock:
                self._counts["hop_rejected"] += 1
                self._counts["hop_reused" if inserted is False else "hop_store_full" if inserted is SingleUse.FULL
                             else "single_use_unavailable"] += 1
            return None
        with self._lock:
            self._counts["hop_verified"] += 1
        return relay_of

    # -- records, status, lifecycle --
    def record(self, request_id: str, gateway: dict) -> Optional[dict]:
        """Queue the `cc_request_gateways` row of one forwarded inbound request (off the request path)."""
        if not isinstance(gateway, dict) or not gateway.get("gateway_id"):
            return None
        call_id = gateway.get("call_id")
        row = {"request_id": request_id, "gateway_id": gateway["gateway_id"], "direction": "inbound",
               "gateway_call_id": call_id if isinstance(call_id, str) and GATEWAY_CALL_ID.fullmatch(call_id) else None,
               "correlation": "none", "provisional_cost_micros": None,
               "gateway_cache_hit": False, "relay_of": gateway.get("relay_of")}
        if self._writer is not None:
            self._writer.add(row)
        return row

    def status(self) -> dict:
        """/__cc_status.gateways.inbound: counts only (no secret, header or assertion values)."""
        with self._lock:
            out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in self._counts.items()}
        out["nonces_held"] = len(self.nonces)
        shared = getattr(self.nonces, "shared", None)
        out["single_use_shared"] = shared is not None
        out["hop_key"] = bool(self.hop_key)
        w = self._writer
        out["records"] = ({"written": w.written, "dropped": w.dropped, "failed": w.failed} if w is not None else None)
        return out

    def flush(self) -> None:
        if self._writer is not None:
            self._writer.flush()

    def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
