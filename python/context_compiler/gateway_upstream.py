"""C3 R3 gateways, proxy outbound glue (plan 2026-10-22-c3-r3-gateways G1-G8, G15, G23, G26): AQ in front of a
LiteLLM or Portkey gateway. I/O and caching only; every decision is the Rust core's, through `gateway_core`:
`gateway_outbound` (which client headers go, which credentials are injected, the `cc_request_id` merge, the hop
marker), `gateway_reply_headers` (which reply headers reach the client), `reply_facts` (call / trace id,
provisional cost, cache status) and `gateway_hop_sign`.

- Shared mode only (G1): the proxy builds a `GatewayUpstream` in `main()` for a shared install with a database and
  never in local mode, where `CC_UPSTREAM` pointing at a gateway keeps today's pass-through.
- The profile (G3) is the one `outbound` gateway row whose `base_url` equals `CC_UPSTREAM` (scheme, host, port and
  path prefix normalised), read from `gateway_store.read_gateways` and kept 30 s, dropped on every `cc_auth`
  notification (a write that takes something away withdraws). No row matches: no profile, the proxy forwards to the
  provider exactly as before.
- Managed keys (G4) are secret references (`env:CC_GW_SECRET_<NAME>` / `file:`), resolved here and kept 30 s, dropped
  on `cc_auth`: the workspace's key (and Portkey virtual key) when it has one, else the gateway's default. A set
  reference that cannot be read refuses 503 `gateway_key_unavailable`; no key at all refuses 503
  `gateway_key_missing` (the core's answer). The deployment's own LiteLLM key header (`litellm_key_header_name`) is
  removed from the client's headers in managed mode before the core sees them (E1: the core cannot know its name).
- Replies (G8): a reply filter that does not answer (`invalid_request` on a malformed header, a core error) drops
  every gateway header (`x-litellm-*`, `x-portkey-*`, `x-ratelimit-*`): fail closed, never the raw reply.
- Records (G26): one `cc_request_gateways` row per forwarded request, queued and written off the request path in
  batches; `correlation` is `merged` when `cc_request_id` reached the gateway's metadata header, `unchanged` when the
  client's metadata header was forwarded as it was, `none` when no metadata header went. Provisional cost is null on
  streams (the gateway sends no cost header there).
- Relays (G15): when the outbound gateway is also registered `inbound` and a hop key is configured
  (`cc.config.json "hop_key": {"env": NAME} | {"file": PATH}`), the request carries `X-CC-Hop`. A hop that cannot be
  signed is left out (the inner proxy then charges: over-count, never under-count).
- Status (`/__cc_status.gateways`): the profile (kind, mode, keys resolvable yes/no), inbound gateways, refusals by
  reason, dropped headers, hop markers emitted. No secret values, header values or content.
- `decision_steps` builds the decision-summary input (`{component, action, detail?}` steps, cc-telemetry
  `decision_summary`) from a request's trace, through the core (cc-telemetry `decision_steps`)."""
from __future__ import annotations

import base64
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlsplit

from context_compiler import gateway_core, gateway_store
from context_compiler.identity import LOOKUP_POOL_TIMEOUT_S, _Flusher

logger = logging.getLogger(__name__)

#: How long a read profile and a resolved secret are kept (both also dropped on every cc_auth notification).
PROFILE_TTL_S = 30.0
SECRET_TTL_S = 30.0
#: Queued request records beyond this are dropped (counted) until the writer catches up.
MAX_PENDING_RECORDS = 10000
#: Client headers never handed to the core: framing and hop-by-hop headers the proxy sets itself.
_FRAMING = frozenset(("host", "content-length", "transfer-encoding", "connection", "keep-alive", "te", "trailer",
                      "upgrade", "proxy-connection", "accept-encoding"))
#: A reply filter that cannot answer drops these namespaces (fail closed).
_GATEWAY_REPLY_PREFIXES = ("x-litellm-", "x-portkey-", "x-ratelimit-")
_METADATA_HEADER = {"litellm": "x-litellm-spend-logs-metadata", "portkey": "x-portkey-metadata"}
_ROW_ID = re.compile(r"[A-Za-z0-9_.:/+=-]{1,128}")


class GatewayUnavailable(Exception):
    """The gateway registration could not be read (the caller refuses 503 attribution_unavailable)."""


class GatewayNotConfigured(Exception):
    """CC_UPSTREAM is the host of a registered gateway, but no outbound profile applies (outbound off, another org,
    a change not yet seen): the caller refuses 503 gateway_not_configured, never sending AQ's provider keys there."""


def normalise_url(url: Any) -> Optional[tuple]:
    """(scheme, host, port, path prefix) of a base URL, lowercased, default port filled in, trailing slashes dropped;
    None when it is not an http(s) URL with a host, or carries userinfo."""
    if not isinstance(url, str) or not url:
        return None
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower().rstrip(".")
    if scheme not in ("http", "https") or not host or "@" in parts.netloc:
        return None
    return scheme, host, port or (443 if scheme == "https" else 80), parts.path.rstrip("/").lower()


def host_key(url: Any) -> Optional[tuple]:
    """(scheme, host, port) of a URL (normalise_url without the path), the part the proxy routes on: it sends the
    client's own path to CC_UPSTREAM's host, so a gateway is matched on scheme, host and port only (G3 as amended)."""
    n = normalise_url(url)
    return None if n is None else n[:3]


def hop_key_value(cfg: Any, env: Optional[dict] = None) -> Optional[str]:
    """The hop key as the core takes it (base64 of the configured value's UTF-8 bytes) from cc.config.json
    `"hop_key": {"env": NAME} | {"file": PATH}`; None when not configured or unreadable. Never logged. The inner proxy
    (inbound) reads the same setting with this function, so both ends hold the same key."""
    import os
    env = os.environ if env is None else env
    if not isinstance(cfg, dict):
        return None
    raw = None
    if isinstance(cfg.get("env"), str):
        raw = env.get(cfg["env"], "")
    elif isinstance(cfg.get("file"), str):
        try:
            raw = Path(cfg["file"]).expanduser().read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            logger.warning("hop key file not readable: %s", type(e).__name__)
            raw = None
    raw = (raw or "").strip()
    return base64.b64encode(raw.encode("utf-8")).decode("ascii") if raw else None


class Refused:
    """A refusal the proxy answers in the client's shape (fixed code, never input)."""

    __slots__ = ("status", "reason")

    def __init__(self, status: int, reason: str):
        self.status, self.reason = status, reason

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Refused({self.status}, {self.reason!r})"


class Forward:
    """The outbound plan of one request: the headers to send to the gateway (in order, repeats kept) and what to
    record. `items()` gives the header pairs (the proxy's forward-headers protocol)."""

    __slots__ = ("gateway_id", "kind", "mode", "headers", "correlation", "dropped", "hop")

    def __init__(self, gateway_id: str, kind: str, mode: str, headers: list, correlation: str, dropped: list,
                 hop: bool):
        self.gateway_id, self.kind, self.mode = gateway_id, kind, mode
        self.headers, self.correlation, self.dropped, self.hop = headers, correlation, dropped, hop

    def items(self) -> list:
        return list(self.headers)


class _RecordWriter(_Flusher):
    """Writes queued `cc_request_gateways` rows in batches from a background thread (never on the request path)."""

    def __init__(self, pool: Any, flush_s: float = 1.0):
        self._pool = pool
        self._rows: list = []
        self.written = self.dropped = self.failed = 0
        super().__init__("cc-gateway-records", flush_s)

    def add(self, row: dict) -> None:
        with self._lock:
            if len(self._rows) >= MAX_PENDING_RECORDS:
                self.dropped += 1
                return
            self._rows.append(row)

    def _flush(self) -> None:
        with self._lock:
            rows, self._rows = self._rows, []
        if not rows:
            return
        try:
            with self._pool.connection(timeout=LOOKUP_POOL_TIMEOUT_S) as conn:
                n = gateway_store.record_request_gateways(conn, rows)
        except Exception:
            self.failed += len(rows)
            raise
        self.written += n
        self.dropped += len(rows) - n


class GatewayUpstream:
    """The outbound gateway profile of one proxy replica (see the module doc). `pool`: the proxy's database pool;
    `listener`: the identity AuthListener (its notifications drop the caches); `upstream`: CC_UPSTREAM; `hop_key`:
    `hop_key_value(...)` or None; `hub`: the replica's `scale.SnapshotHub` (C3 R3: a `gateway` snapshot move, pushed
    or pulled, drops the caches too)."""

    def __init__(self, pool: Any, upstream: str, listener: Any = None, hop_key: Optional[str] = None, *,
                 clock: Callable[[], float] = time.monotonic,
                 resolve: Callable[[Any], Optional[str]] = gateway_store.resolve_secret,
                 now: Callable[[], float] = time.time, flush_s: float = 1.0, writer: bool = True, hub: Any = None):
        self._pool, self._listener, self.hop_key = pool, listener, hop_key
        self._target = host_key(upstream)
        self._clock, self._resolve, self._now = clock, resolve, now
        self._lock = threading.Lock()
        self._snapshot: Optional[tuple] = None  # (profile or None, inbound ids, gateway host?, read at)
        self._secrets: dict = {}  # ref -> (value or None, read at)
        self._gen = 0
        self._counts = {"refusals": {}, "dropped_headers": 0, "reply_headers_dropped": 0, "reply_filter_closed": 0,
                        "hop_emitted": 0, "hop_errors": 0, "forwarded": 0}
        self._writer = _RecordWriter(pool, flush_s) if writer else None
        if listener is not None and hasattr(listener, "add_callback"):
            listener.add_callback(self.clear)
        if hub is not None:
            hub.register("gateway", self.clear)

    # -- caches --
    def clear(self) -> None:
        """Drop the profile and the resolved secrets (every cc_auth notification, reconnection and recovery)."""
        with self._lock:
            self._snapshot = None
            self._secrets = {}
            self._gen += 1

    def _cache_usable(self) -> bool:
        lst = self._listener
        return lst is None or not hasattr(lst, "healthy") or bool(lst.healthy())

    def _read(self) -> tuple:
        try:
            with self._pool.connection(timeout=LOOKUP_POOL_TIMEOUT_S) as conn:
                with conn.transaction():
                    snap = gateway_store.read_gateways(conn)
        except Exception as e:
            logger.warning("gateway registration not readable: %s", type(e).__name__)
            raise GatewayUnavailable() from None
        profile, inbound, gateway_host = None, [], False
        for g in snap.get("gateways") or ():
            if g.get("inbound"):
                inbound.append(g.get("gateway_id"))
            same_host = self._target is not None and host_key(g.get("base_url")) == self._target
            # every registered gateway on CC_UPSTREAM's host, any org or direction, outbound on or off: a host AQ's
            # provider keys must never be sent to
            gateway_host = gateway_host or same_host
            if g.get("outbound") and g.get("org_id") == "org_default" and same_host:
                profile = {"gateway_id": g["gateway_id"], "kind": g["kind"], "mode": g["outbound_credentials"],
                           "key_header": g.get("litellm_key_header_name"),
                           "default_key_ref": g.get("default_key_ref"),
                           "default_virtual_key_ref": g.get("default_virtual_key_ref"),
                           "config_id": g.get("portkey_config_id"), "inbound": bool(g.get("inbound")),
                           "workspace_keys": dict(g.get("workspace_keys") or {})}
        return profile, sorted(i for i in inbound if i), gateway_host

    def _snap(self) -> tuple:
        now = self._clock()
        with self._lock:
            snap, gen = self._snapshot, self._gen
        if snap is not None and now - snap[3] < PROFILE_TTL_S and self._cache_usable():
            return snap
        profile, inbound, gateway_host = self._read()
        snap = (profile, inbound, gateway_host, now)
        with self._lock:
            if gen == self._gen:  # a notification during the read: do not keep what it may have withdrawn
                self._snapshot = snap
        return snap

    def gateway_hosts(self) -> set:
        """(scheme, host, port) of every registered gateway (any org, direction or state): hosts an upstream
        allow-list row must never be (plan 2026-11-08 review), cached like the profile (PROFILE_TTL_S, dropped on
        every cc_auth notification). Raises GatewayUnavailable when unreadable (never cached)."""
        now = self._clock()
        with self._lock:
            hit, gen = getattr(self, "_hosts_cache", None), self._gen
        if hit is not None and hit[2] == gen and now - hit[1] < PROFILE_TTL_S and self._cache_usable():
            return set(hit[0])
        try:
            with self._pool.connection(timeout=LOOKUP_POOL_TIMEOUT_S) as conn:
                with conn.transaction():
                    snap = gateway_store.read_gateways(conn)
        except Exception as e:
            logger.warning("gateway registration not readable: %s", type(e).__name__)
            raise GatewayUnavailable() from None
        hosts = {k for k in (host_key(g.get("base_url")) for g in snap.get("gateways") or ()) if k is not None}
        with self._lock:
            if gen == self._gen:
                self._hosts_cache = (frozenset(hosts), now, gen)
        return hosts

    def profile(self) -> Optional[dict]:
        """The outbound profile, or None when CC_UPSTREAM is no registered gateway's host. Raises GatewayUnavailable
        when the registration cannot be read, GatewayNotConfigured when CC_UPSTREAM is a gateway host without an
        outbound profile.

        In flight: a request takes the snapshot once, at identify. A withdrawal that lands after that (the cc_auth
        notification drops the cache) is seen by the next request; the request already past identify forwards with
        the plan it has, so at most the requests in flight at that moment go out under the old profile and keys."""
        profile, _, gateway_host, _ = self._snap()
        if profile is None and gateway_host:
            raise GatewayNotConfigured()
        return profile

    def _secret(self, ref: str) -> Optional[str]:
        now = self._clock()
        with self._lock:
            hit, gen = self._secrets.get(ref), self._gen
        if hit is not None and now - hit[1] < SECRET_TTL_S and self._cache_usable():
            return hit[0]
        try:
            value = self._resolve(ref)
        except Exception as e:  # noqa: BLE001 - an unreadable reference is unavailable, never an exception upward
            logger.warning("gateway secret not readable: %s", type(e).__name__)
            value = None
        value = value.strip() if isinstance(value, str) and value.strip() else None
        with self._lock:
            if gen == self._gen:
                if len(self._secrets) > 1024:
                    self._secrets = {}
                self._secrets[ref] = (value, now)
        return value

    def _count_refusal(self, reason: str) -> None:
        with self._lock:
            r = self._counts["refusals"]
            r[reason] = r.get(reason, 0) + 1

    # -- the request --
    def _injected(self, p: dict, workspace: Optional[str]) -> Any:
        """The managed credentials for `workspace` (dict), None when no key is configured, or a Refused."""
        wk = p["workspace_keys"].get(workspace) if workspace else None
        key_ref, vk_ref = (wk.get("key_ref"), wk.get("virtual_key_ref")) if wk else (
            p["default_key_ref"], p["default_virtual_key_ref"])
        if not key_ref:
            return None
        key = self._secret(key_ref)
        if key is None:
            return Refused(503, "gateway_key_unavailable")
        out = {"key": key}
        if p["kind"] == "portkey":
            if vk_ref:
                vk = self._secret(vk_ref)
                if vk is None:
                    return Refused(503, "gateway_key_unavailable")
                out["virtual_key"] = vk
            if p["config_id"]:
                out["config_id"] = p["config_id"]
        return out

    def _hop(self, p: dict, request_id: str) -> Optional[str]:
        if not p["inbound"] or not self.hop_key:
            return None
        out = gateway_core.hop_sign(key=self.hop_key, request_id=request_id, iat=int(self._now()))
        if out.get("ok") and isinstance(out.get("hop"), str):
            return out["hop"]
        with self._lock:
            self._counts["hop_errors"] += 1
        return None

    def plan(self, headers: Iterable, family: str, workspace: Optional[str], request_id: str,
             profile: Optional[dict] = None, post: bool = True) -> Any:
        """The Forward for one request (client `headers` as (name, value) pairs), or a Refused. `profile`: the one
        `profile()` gave (read again when None). `post` False (GET, DELETE: no model call, no record): no hop marker
        and no `cc_request_id` merge; the client's own metadata header goes as it came."""
        p = profile if profile is not None else self.profile()
        if p is None:
            raise ValueError("no outbound profile")
        drop = set(_FRAMING)
        if p["mode"] == "managed" and p["key_header"]:
            drop.add(p["key_header"])
        pairs = [[k, v] for k, v in headers if isinstance(k, str) and isinstance(v, str) and k.lower() not in drop]
        fields = {"kind": p["kind"], "mode": p["mode"], "family": family, "headers": pairs, "request_id": request_id}
        if p["mode"] == "managed":
            inj = self._injected(p, workspace)
            if isinstance(inj, Refused):
                self._count_refusal(inj.reason)
                return inj
            if inj is not None:
                fields["injected"] = inj
        hop = self._hop(p, request_id) if post else None
        if hop is not None:
            fields["hop"] = hop
        out = gateway_core.outbound(**fields)
        if not out.get("ok"):
            if out.get("refuse"):
                r = Refused(int(out.get("status") or 503), str(out["refuse"]))
            else:  # the core's invalid_request: a header it cannot carry
                r = Refused(400, "invalid_request")
            self._count_refusal(r.reason)
            return r
        sent = [(str(k), str(v)) for k, v in out.get("headers") or ()]
        meta = _METADATA_HEADER[p["kind"]]
        if not post:
            # The core merges (or adds) the metadata header on every plan: put back the client's own values (which
            # the core checked and kept in place) and drop the one it added.
            client = [v for k, v in pairs if k.lower() == meta]
            kept = []
            for k, v in sent:
                if k.lower() == meta:
                    if not client:
                        continue
                    v = client.pop(0)
                kept.append((k, v))
            sent = kept
        if not post:
            correlation = "none"
        elif out.get("merged_metadata"):
            correlation = "merged"
        elif any(k.lower() == meta for k, _ in sent):
            correlation = "unchanged"
        else:
            correlation = "none"
        dropped = list(out.get("dropped") or ())
        with self._lock:
            self._counts["dropped_headers"] += len(dropped)
            self._counts["forwarded"] += 1
            if hop is not None:
                self._counts["hop_emitted"] += 1
        return Forward(p["gateway_id"], p["kind"], p["mode"], sent, correlation, dropped, hop is not None)

    def reply(self, fwd: Forward, headers: Iterable) -> list:
        """The reply headers the client may see (G8). Fails closed: when the core does not answer, every gateway
        header is dropped."""
        pairs = [[str(k), str(v)] for k, v in headers]
        out = gateway_core.reply_headers(kind=fwd.kind, mode=fwd.mode, headers=pairs)
        if out.get("ok") and isinstance(out.get("headers"), list):
            n = len(out.get("dropped") or ())
            if n:
                with self._lock:
                    self._counts["reply_headers_dropped"] += n
            return [(str(k), str(v)) for k, v in out["headers"]]
        kept = [(k, v) for k, v in pairs if not k.lower().startswith(_GATEWAY_REPLY_PREFIXES)]
        with self._lock:
            self._counts["reply_filter_closed"] += 1
            self._counts["reply_headers_dropped"] += len(pairs) - len(kept)
        return kept

    def record(self, fwd: Forward, request_id: str, headers: Iterable, stream: bool) -> dict:
        """Queue the request's `cc_request_gateways` row from the reply's headers (as the gateway sent them).
        Returns the row."""
        facts = gateway_core.reply_facts(fwd.kind, [[str(k), str(v)] for k, v in headers])
        call = facts.get("gateway_call_id")
        cost = facts.get("provisional_cost_micros")
        row = {"request_id": request_id, "gateway_id": fwd.gateway_id, "direction": "outbound",
               "gateway_call_id": call if isinstance(call, str) and _ROW_ID.fullmatch(call) else None,
               "correlation": fwd.correlation,
               "provisional_cost_micros": None if stream or not isinstance(cost, int) or cost < 0 else cost,
               "gateway_cache_hit": facts.get("gateway_cache_hit") is True, "relay_of": None}
        if self._writer is not None:
            self._writer.add(row)
        return row

    # -- status and lifecycle --
    def status(self) -> dict:
        """/__cc_status.gateways: content-free, no secret or header values."""
        out: dict = {"enabled": True}
        try:
            profile, inbound, gateway_host, _ = self._snap()
            out["gateway_host_without_profile"] = bool(gateway_host and profile is None)
        except GatewayUnavailable:
            profile, inbound, out["error"] = None, [], "unavailable"
        if profile is not None:
            refs = [r for r in [profile["default_key_ref"], profile["default_virtual_key_ref"]] if r]
            for wk in profile["workspace_keys"].values():
                refs += [r for r in (wk.get("key_ref"), wk.get("virtual_key_ref")) if r]
            out["outbound"] = {"gateway_id": profile["gateway_id"], "kind": profile["kind"],
                               "mode": profile["mode"],
                               "keys_resolvable": (all(self._secret(r) is not None for r in refs)
                                                   if profile["mode"] == "managed" else None),
                               "default_key": bool(profile["default_key_ref"]),
                               "workspace_keys": len(profile["workspace_keys"]),
                               "hop": bool(profile["inbound"] and self.hop_key),
                               "relays_counted_twice": bool(profile["inbound"] and not self.hop_key)}
        else:
            out["outbound"] = None
        out["inbound_gateways"] = inbound
        with self._lock:
            out.update({k: (dict(v) if isinstance(v, dict) else v) for k, v in self._counts.items()})
        w = self._writer
        out["records"] = ({"written": w.written, "dropped": w.dropped, "failed": w.failed} if w is not None else None)
        return out

    def flush(self) -> None:
        if self._writer is not None:
            self._writer.flush()

    def close(self) -> None:
        if self._writer is not None:
            self._writer.close()


# --- decision summary input (cc-telemetry decision_summary, G25) ------------------------------------------------------

def decision_steps(identity: Optional[dict], steps: Iterable) -> Optional[list]:
    """The decision-summary input of one request: `{component, action, detail?}` steps from the proxy's identity
    (ids only) and its trace steps `(component, action, decision, ..., detail)`, built by the core
    (cc-telemetry `decision_steps`, the one normaliser every placement uses). None when it cannot be had."""
    return gateway_core.decision_steps(identity, steps)


def decision_summary(identity: Optional[dict], steps: Iterable) -> Optional[str]:
    """The canonical decision JSON text of one request (None when it cannot be had)."""
    try:
        out = decision_steps(identity, steps)
        return None if out is None else gateway_core.decision_summary(out)
    except Exception:  # noqa: BLE001 - observability only
        return None

