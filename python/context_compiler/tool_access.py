"""C3 R2 slice 2 host side of tool filtering (spec 6.2, 6.4, 6.6): the policy snapshot and principal-facts caches
tied to slice 1's `cc_auth` listener, the per-request gate factory and the per-minute counts. I/O only: every
decision about a tool is cc-catalog's (`catalog.tool_gate`, `catalog.tool_filter`).

Revocation (spec 6.4): a `cc_auth` notification (and a listener (re)connection or recovery) drops the snapshot and
the facts; while the listener is unhealthy the facts are never cached and the snapshot's version is checked against
`cc_catalog_meta.version` on every call. The snapshot is rebuilt from the hierarchy, the workspaces and bindings,
the registry and the policy read in ONE repeatable-read transaction, so a registration committed between two reads
can never pair with a hierarchy that lacks its schema (which would refuse the snapshot until the next rebuild).

C3 R3 (SO11, SO13): with the replica's `scale.SnapshotHub` the snapshot is also dropped when the `catalog`, `mcp` or
(C3 R4 A2A gateway) `a2a` snapshot moves (push, or the hub's 1 s version pull) and the facts when `catalog` moves; every `PolicyCache.get` asks
`cc_scale`'s freshness gate and does exactly what it answers (use, check the versions, rebuild, or deny with
PolicyUnavailable): no access decision uses a snapshot unconfirmed for more than 5 s.

Nothing here sees a tool's arguments, description or schema: records hold ids, the tool key and codes."""
from __future__ import annotations

import dataclasses
import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional

from context_compiler import (a2a_store, catalog, catalog_store, governance, mcp_store, scale, tool_access_store,
                              workspace_store)
from context_compiler.identity import DEFAULT_ROLE, _Flusher

logger = logging.getLogger(__name__)

SHAPES = frozenset(catalog.SHAPES)
#: How long a rebuild or a facts read may take, and how long to wait for a pooled connection (seconds).
READ_TIMEOUT_S = 1.0
FACTS_TTL_S = 60.0
FLUSH_S = 10.0
#: The longest tool name kept in memory or stored (cc_tool_access_* `tool VARCHAR(128)`).
TOOL_MAX = 128
_TIMEOUT_SQL = f"SET LOCAL statement_timeout = {int(READ_TIMEOUT_S * 1000)}"
#: Reason codes of cc_catalog::use_list (the application use list).
_USE_LIST_REASONS = frozenset(("use_list_empty", "not_in_use_list", "agent_narrowed", "cross_workspace", "cross_org",
                               "agent_required"))

_SHAPE_PATHS = (
    (re.compile(r"(^|/)v1/messages(/count_tokens)?$"), "anthropic_messages"),
    (re.compile(r"(^|/)v1/chat/completions$"), "openai_chat"),
    (re.compile(r"(^|/)v1/responses(/(input_tokens|compact))?$"), "openai_responses"),
)


def shape_for(path: Any) -> Optional[str]:
    """The provider shape whose tool fields the gate filters on `path` (spec 6.2), or None (batch endpoints and every
    other path: the proxy refuses those when they carry tool fields while filtering is in force)."""
    if not isinstance(path, str):
        return None
    p = path.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    for pattern, shape in _SHAPE_PATHS:
        if pattern.search(p):
            return shape
    return None


class PolicyUnavailable(Exception):
    """No usable policy snapshot or principal facts (database down, tables missing, a registry the core refuses).
    The proxy answers 503 `tool_policy_unavailable` when the request carries tools. The message is fixed."""

    def __init__(self, code: str = "tool_policy_unavailable"):
        super().__init__(code)
        self.code = code


def _healthy(listener: Any) -> bool:
    try:
        return listener is not None and bool(listener.healthy())
    except Exception:  # noqa: BLE001 - a listener that cannot say is not healthy
        return False


@dataclass(frozen=True)
class Policy:
    """One built snapshot: the `_core.CatalogSnapshot`, its `cc_catalog_meta.version`, the number of registrations,
    the `unregistered_tools` policy, when it was built (`clock()` seconds), and (shared mode) the MCP gateway rows
    (`mcp_store.read_servers`: status, approved digest and approved instructions, no snapshot bodies) read in the same
    transaction, and (shared mode, C3 R4) the A2A gateway's agent rows (`a2a_store.read_agents`: status, approved digest,
    limits, no card bodies)."""
    snapshot: Any
    version: int
    registered: int
    unregistered: str
    built_at: float
    gen: int
    mcp: tuple = ()
    #: The versions the snapshot was read at: (cc_catalog_meta.version, the `mcp` and `a2a` snapshot versions or 0).
    versions: tuple = ()
    a2a: tuple = ()


class PolicyCache:
    """One policy snapshot (nodes, workspaces, bindings, registry, policy and, shared mode, the MCP gateway rows)
    keyed by `(cc_catalog_meta.version, mcp snapshot version, a2a snapshot version)`. Every `get` asks `cc_scale`'s freshness gate
    (`scale.freshness`, SO13) and does what it answers: while the listener is healthy a snapshot with no invalidation
    since it was built or confirmed is used with no query; an invalidation (cc_auth, a `catalog` / `mcp` / `a2a` push or
    pull)
    sends it to check the versions (one query): unchanged -> used (and confirmed), moved -> rebuilt. Without a healthy
    listener the hub's version pull (`hub`, under 1 s old) confirms it, else every call checks. A failed check or
    rebuild denies: PolicyUnavailable (`tool_policy_unavailable`, 503)."""

    def __init__(self, pool: Any, listener: Any, clock: Callable[[], float] = time.time, *, mode: str = "shared",
                 hub: Any = None):
        self._pool, self._listener, self._clock, self.mode, self._hub = pool, listener, clock, mode, hub
        self._lock = threading.Lock()
        self._gen = 0
        self._policy: Optional[Policy] = None
        self.rebuilds = 0
        self.version_checks = 0
        self.denials = 0
        self.stale_answers = 0

    def invalidate(self) -> None:
        with self._lock:
            self._gen += 1

    def _read(self, gen: int) -> Policy:
        with self._pool.connection(timeout=READ_TIMEOUT_S) as conn:
            with conn.transaction():
                # One snapshot of every table the policy reads (slice 2 note on T6): a registration and the
                # hierarchy it names are always seen together.
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                conn.execute(_TIMEOUT_SQL)
                version, nodes = catalog_store.read_nodes(conn)
                workspaces, bindings = workspace_store.read_workspaces(conn)
                registry, unregistered, _ = tool_access_store.read_registry(conn)
                shared = self.mode == "shared" and catalog.core_supports_assets()
                assets = catalog_store.read_assets(conn, nodes) if shared else None
                mcp = mcp_store.read_servers(conn) if self.mode == "shared" else ()
                agents = a2a_store.read_agents(conn) if self.mode == "shared" else ()
                # capability governance G1: None in legacy / before the migration (decides exactly as before)
                gov = governance.snapshot_table(conn, self.mode) if self.mode == "shared" else None
                versions = self._versions_in(conn, int(version))
        snap = catalog.snapshot(self.mode, nodes, version, workspaces, bindings, registry, unregistered,
                                assets=assets, governance=gov)
        return Policy(snap, int(version), len(registry), unregistered, self._clock(), gen, mcp, versions, agents)

    def _versions_in(self, conn: Any, catalog_version: Optional[int] = None) -> tuple:
        """(catalog version, mcp version, a2a version) in the caller's transaction; local mode: (catalog version, 0, 0)."""
        if self.mode != "shared":
            v = catalog_version if catalog_version is not None else catalog_store.hierarchy_version(conn)
            return (int(v), 0, 0)
        v = scale.read_versions(conn)
        return (int(v["catalog"]) if catalog_version is None else catalog_version, int(v["mcp"]), int(v["a2a"]))

    def _version(self) -> tuple:
        with self._pool.connection(timeout=READ_TIMEOUT_S) as conn:
            with conn.transaction():
                conn.execute(_TIMEOUT_SQL)
                return self._versions_in(conn)

    def _gate_inputs(self) -> tuple:
        """(listener healthy, seconds since the hub's last successful version pull or None)."""
        hub = self._hub
        if hub is None:
            return _healthy(self._listener), None
        age = hub.confirm_age()  # read before the generation: a pull invalidates before it confirms
        return bool(hub.healthy()), age

    def get(self) -> Policy:
        """The current policy; raises PolicyUnavailable when it cannot be had (the gate denied)."""
        healthy, age = self._gate_inputs()
        with self._lock:
            gen, cur = self._gen, self._policy
        invalidated = cur is not None and cur.gen != gen
        check = "none"
        for _ in range(4):
            action, stale = scale.freshness(built=cur is not None, listener_healthy=healthy, invalidated=invalidated,
                                            confirm_age_s=age, check=check)
            if action == "use" and cur is not None:
                if stale:
                    with self._lock:
                        self.stale_answers += 1
                return cur
            if action not in ("check", "rebuild") or (action == "check" and cur is None):
                break
            try:
                if action == "check":
                    with self._lock:
                        self.version_checks += 1
                    if self._version() == cur.versions:
                        check = "match"
                        with self._lock:  # confirmed: no new check until the next invalidation
                            if self._policy is cur and self._gen == gen:
                                self._policy = cur = dataclasses.replace(cur, gen=gen)
                    else:
                        check, invalidated = "moved", True  # known out of date: no grace for it
                    continue
                policy = self._read(gen)
            except catalog.CatalogError as e:
                logger.warning("tool policy snapshot refused: %s", e.code)
                check = "failed"
                continue
            except Exception as e:  # noqa: BLE001 - the gate decides (fail closed); the type name only
                logger.warning("tool policy snapshot unavailable: %s", type(e).__name__)
                check = "failed"
                continue
            with self._lock:
                self.rebuilds += 1
                # Kept only if no invalidation came while reading (else the next call reads again). Used for this
                # call either way: it was read after the call began.
                if self._gen == gen:
                    self._policy = policy
            return policy
        with self._lock:
            self.denials += 1
        raise PolicyUnavailable()

    def snapshot(self) -> Any:
        return self.get().snapshot

    def peek(self) -> Optional[Policy]:
        """The last built policy, without any query (for status)."""
        with self._lock:
            return self._policy


class FactsCache:
    """`workspace_store.principal_facts` per principal id, kept at most `ttl` seconds, only while the listener is
    healthy, dropped on every invalidation. An unknown or inactive principal gets no grants and no memberships."""

    MAX_ENTRIES = 10000

    def __init__(self, pool: Any, listener: Any, clock: Callable[[], float] = time.time, *, ttl: float = FACTS_TTL_S):
        self._pool, self._listener, self._clock, self.ttl = pool, listener, clock, ttl
        self._lock = threading.Lock()
        self._gen = 0
        self._cache: dict = {}
        self.lookups = 0
        self.hits = 0

    def invalidate(self) -> None:
        with self._lock:
            self._cache.clear()
            self._gen += 1

    def facts(self, sub: str) -> dict:
        """`{"kind", "groups", "grants", "memberships"}`; raises PolicyUnavailable when the database cannot answer
        and no usable entry is cached."""
        now = self._clock()
        healthy = _healthy(self._listener)
        with self._lock:
            if healthy:
                hit = self._cache.get(sub)
                if hit is not None and 0 <= now - hit[1] < self.ttl:
                    self.hits += 1
                    return hit[0]
            gen = self._gen
            self.lookups += 1
        try:
            with self._pool.connection(timeout=READ_TIMEOUT_S) as conn:
                with conn.transaction():
                    conn.execute(_TIMEOUT_SQL)
                    raw = workspace_store.principal_facts(conn, sub)
        except Exception as e:  # noqa: BLE001 - fail closed; the type name only
            logger.warning("principal facts unavailable: %s", type(e).__name__)
            raise PolicyUnavailable() from None
        if raw is None or raw.get("status") != "active":
            facts = {"kind": (raw or {}).get("kind") or "user", "groups": [], "grants": [], "memberships": []}
        else:
            facts = {"kind": raw.get("kind") or "user", "groups": list(raw.get("groups") or ()),
                     "grants": list(raw.get("grants") or ()), "memberships": list(raw.get("memberships") or ())}
        with self._lock:
            if gen == self._gen and _healthy(self._listener):
                if sub not in self._cache and len(self._cache) >= self.MAX_ENTRIES:
                    self._cache = {k: v for k, v in self._cache.items() if 0 <= now - v[1] < self.ttl}
                if sub in self._cache or len(self._cache) < self.MAX_ENTRIES:
                    self._cache[sub] = (facts, now)
        return facts

    def size(self) -> int:
        with self._lock:
            return len(self._cache)


class UseListCache:
    """The application use list (use_list_store.load_for_principal) per origin principal, cached like the facts:
    at most `ttl` seconds, only while the listener is healthy, dropped on every invalidation (a use-list write
    withdraws, so its NOTIFY clears this). A principal that is not an application caches None."""

    MAX_ENTRIES = 10000

    def __init__(self, pool: Any, listener: Any, clock: Callable[[], float] = time.time, *, ttl: float = FACTS_TTL_S):
        self._pool, self._listener, self._clock, self.ttl = pool, listener, clock, ttl
        self._lock = threading.Lock()
        self._gen = 0
        self._cache: dict = {}
        self._last: dict = {}  # the last list read per principal, kept across invalidations (its mode)
        self.unavailable = 0
        self._logged_minute = -1

    def invalidate(self) -> None:
        with self._lock:
            self._cache.clear()
            self._gen += 1

    def get(self, sub: Optional[str]) -> Optional[dict]:
        if not sub:
            return None
        now, healthy = self._clock(), _healthy(self._listener)
        with self._lock:
            hit = self._cache.get(sub) if healthy else None
            if hit is not None and 0 <= now - hit[1] < self.ttl:
                return hit[0]
            gen = self._gen
        from context_compiler import use_list_store
        try:
            with self._pool.connection(timeout=READ_TIMEOUT_S) as conn:
                with conn.transaction():
                    conn.execute(_TIMEOUT_SQL)
                    if conn.execute("SELECT to_regclass('cc_application_use_minutes')").fetchone()[0] is None:
                        value = None  # schema not migrated yet: no application identity is known
                    else:
                        value = use_list_store.load_for_principal(conn, sub)
        except Exception as e:  # noqa: BLE001 - never raises: the decision on missing facts is Rust's
            return self._unavailable(sub, type(e).__name__)
        with self._lock:
            if gen == self._gen and _healthy(self._listener) and (sub in self._cache or len(self._cache) < self.MAX_ENTRIES):
                self._cache[sub] = (value, now)
            if sub in self._last or len(self._last) < self.MAX_ENTRIES:
                self._last[sub] = value
        return value

    def _unavailable(self, sub: str, error: str) -> Optional[dict]:
        """The list when its facts cannot be read. Only an application last known to be in `enforce` gets a list,
        marked `facts_unavailable` (Rust fails it closed, `use_list_unavailable`); otherwise (observe, or nothing
        known) None: the use list is skipped and outcomes are exactly as without it. Logged at most once a minute."""
        minute = int(self._clock() // 60)
        with self._lock:
            self.unavailable += 1
            last = self._last.get(sub)
            log = minute != self._logged_minute
            self._logged_minute = minute
        if log:
            logger.warning("use list unavailable (%s): observe skips it, enforce fails closed", error)
        if isinstance(last, dict) and last.get("mode") == "enforce":
            return {**last, "grants": [], "agents": {}, "facts_unavailable": True}
        return None


class GateHandle:
    """The tool gate of one request with the context its records need: `workspace`, `principal_id`, `chain` (ids,
    origin first; [] unattributed), `policy_version`, `shape`, and for an identified application its
    `application_id` / `agent` (None otherwise). Every method returns a dict and never raises: a binding error is the
    fail-closed answer of spec 5.4 (`catalog.ToolGate`)."""

    __slots__ = ("_gate", "workspace", "principal_id", "chain", "policy_version", "shape", "unattributed",
                 "application_id", "agent")

    def __init__(self, gate: catalog.ToolGate, *, workspace: str, principal_id: Optional[str], chain: list,
                 policy_version: int, shape: str, unattributed: bool, application_id: Optional[str] = None,
                 agent: Optional[str] = None):
        self._gate = gate
        self.workspace, self.principal_id, self.chain = workspace, principal_id, list(chain)
        self.policy_version, self.shape, self.unattributed = int(policy_version), shape, unattributed
        self.application_id, self.agent = application_id, agent

    @property
    def error(self) -> Optional[str]:
        return self._gate.error

    def filter(self, fields: Any) -> dict:
        return self._gate.filter_request(fields)

    def reply(self, body_text: Any) -> dict:
        return self._gate.reply(body_text)

    def event(self, payload_text: Any) -> dict:
        return self._gate.event(payload_text)

    def finish(self) -> dict:
        return self._gate.finish()

    def rows(self, phase: str, withheld: Iterable[dict], outcome: str = "withheld") -> list:
        """Decision rows (tool_access_store.DECISION_COLUMNS, without request and run ids) for the gate's
        `withheld` entries (`{"key" | "tool", "reason", "asset_id"?, "chain_failed"?}`)."""
        out = []
        for w in withheld or ():
            if not isinstance(w, dict):
                continue
            tool = w.get("key", w.get("tool"))
            out.append({"workspace_id": self.workspace, "principal_id": self.principal_id, "chain": list(self.chain),
                        "phase": phase, "tool": tool[:TOOL_MAX] if isinstance(tool, str) and tool else "-",
                        "asset_id": w.get("asset_id"), "outcome": outcome, "reason": str(w.get("reason") or "-"),
                        "chain_failed": w.get("chain_failed"), "policy_version": self.policy_version})
        return out


def _ident_parts(identity: Any) -> tuple:
    """(workspace, origin principal id or None, chain ids, role, unattributed) of an `identity.Identity` or the
    proxy's identity dict `{workspace, principal, role, chain, unattributed}`."""
    if isinstance(identity, dict):
        workspace, role = identity.get("workspace"), identity.get("role")
        chain, unattributed = identity.get("chain") or (), identity.get("unattributed") is True
    else:
        workspace, role = getattr(identity, "workspace", None), getattr(identity, "role", None)
        chain, unattributed = getattr(identity, "chain", None) or (), False
    chain = [] if unattributed else [str(p) for p in chain if isinstance(p, str) and p]
    if not isinstance(workspace, str) or not workspace:
        raise ValueError("identity without a workspace")
    return workspace, (chain[0] if chain else None), chain, role if isinstance(role, str) and role else DEFAULT_ROLE, \
        unattributed


class _Counts(_Flusher):
    """Per-minute `(minute, workspace, tool, outcome)` counts in memory, upserted into cc_tool_access_minutes every
    `flush_s` seconds off the request path. When `MAX_PENDING` keys are waiting, new keys are dropped (counted)."""

    MAX_PENDING = 50000

    def __init__(self, pool: Any, clock: Callable[[], float], flush_s: float = FLUSH_S):
        self._pool, self._clock = pool, clock
        self._pending: dict = {}
        self.totals: dict = {}
        self.dropped = 0
        super().__init__("cc-tool-access-counts", flush_s)

    def add(self, workspace: str, pairs: Iterable) -> None:
        minute = int(self._clock()) // 60 * 60
        with self._lock:
            for pair in pairs or ():
                try:
                    tool, outcome = pair
                except (TypeError, ValueError):
                    continue
                if outcome not in tool_access_store.MINUTE_OUTCOMES or not isinstance(tool, str) or not tool:
                    continue
                # Truncated as stored: a client-chosen name never makes a pending key larger than a row.
                key = (minute, workspace, tool[:TOOL_MAX], outcome)
                if key not in self._pending and len(self._pending) >= self.MAX_PENDING:
                    self.dropped += 1
                else:
                    self._pending[key] = self._pending.get(key, 0) + 1
                self.totals[outcome] = self.totals.get(outcome, 0) + 1

    def _flush(self) -> None:
        with self._lock:
            pending, self._pending = self._pending, {}
        if not pending:
            return
        try:
            with self._pool.connection(timeout=5.0) as conn:
                with conn.transaction():
                    tool_access_store.upsert_minutes(conn, pending)
        except Exception:
            with self._lock:  # kept for the next flush (bounded by MAX_PENDING)
                for k, n in pending.items():
                    if k in self._pending or len(self._pending) < self.MAX_PENDING:
                        self._pending[k] = self._pending.get(k, 0) + n
                    else:
                        self.dropped += n
            raise


class _UseCounts(_Counts):
    """Per-minute `(minute, workspace, application, tool, verdict, reason)` counts for the application use list,
    upserted into cc_application_use_minutes (content-free: ids, the tool key and codes)."""

    def add(self, workspace: str, pairs: Iterable, application: Optional[str] = None) -> None:  # type: ignore[override]
        if not application:
            return
        minute = int(self._clock()) // 60 * 60
        with self._lock:
            for tool, verdict, reason in pairs or ():
                key = (minute, workspace, application, tool[:TOOL_MAX], verdict, (reason or "")[:32])
                if key not in self._pending and len(self._pending) >= self.MAX_PENDING:
                    self.dropped += 1
                else:
                    self._pending[key] = self._pending.get(key, 0) + 1

    def _flush(self) -> None:
        from context_compiler import use_list_store
        with self._lock:
            pending, self._pending = self._pending, {}
        if not pending:
            return
        try:
            with self._pool.connection(timeout=5.0) as conn:
                with conn.transaction():
                    use_list_store.upsert_minutes(conn, pending)
        except Exception:
            self.dropped += sum(pending.values())
            raise


class ToolAccess:
    """The proxy's tool access: `gate(identity, shape)` per request, `in_force()` for the batch-path refusal,
    `record` and `count` for the records, `status()` for `/__cc_status.tool_access`. Shared mode only (`enabled()`);
    local mode builds no gate. `listener` is slice 1's `identity.AuthListener` (None: never healthy, so nothing is
    cached across a write)."""

    def __init__(self, pool: Any, listener: Any, *, mode: str, clock: Callable[[], float] = time.time,
                 flush_s: float = FLUSH_S, facts_ttl: float = FACTS_TTL_S, hub: Any = None):
        self.mode, self._clock, self.listener, self.hub = mode, clock, listener, hub
        self.policy = PolicyCache(pool, listener, clock, mode=mode, hub=hub if self.enabled() else None)
        self.facts = FactsCache(pool, listener, clock, ttl=facts_ttl)
        self._counts = _Counts(pool, clock, flush_s) if self.enabled() else None
        self.use_lists = UseListCache(pool, listener, clock, ttl=facts_ttl)
        self._use_counts = _UseCounts(pool, clock, flush_s) if self.enabled() else None
        # capability governance observe: one would_deny row per (workspace, tool, reason, policy version) per minute
        self._wd_lock = threading.Lock()
        self._wd_minute = -1
        self._wd_seen: set = set()
        self._wd_kept = 0
        self._wd_dropped = 0
        if listener is not None and self.enabled():
            listener.add_callback(self.invalidate)
        if hub is not None and self.enabled():
            hub.register("catalog", self.invalidate)  # the snapshot and the facts (grants, memberships, groups)
            hub.register("mcp", self.policy.invalidate)  # the MCP gateway rows in the snapshot
            hub.register("a2a", self.policy.invalidate)  # the A2A gateway's agent rows in the snapshot (C3 R4)

    def enabled(self) -> bool:
        return self.mode == "shared"

    def invalidate(self) -> None:
        """Drop the snapshot and the facts (the listener calls this on every notification and recovery)."""
        self.policy.invalidate()
        self.facts.invalidate()
        self.use_lists.invalidate()

    def use_list(self, principal_id: Optional[str]) -> Optional[dict]:
        """The origin's application use list, or None (no application identity: nothing changes)."""
        return self.use_lists.get(principal_id)

    def count_use(self, handle: Any, allowed: Iterable = (), withheld: Iterable = (), observed: Iterable = ()) -> None:
        """Count one decision's use-list verdicts for the handle's application (none: nothing). Never raises."""
        app = getattr(handle, "application_id", None)
        if self._use_counts is None or not app:
            return
        try:
            from context_compiler import use_list_store
            self._use_counts.add(handle.workspace, use_list_store.verdict_pairs(allowed, withheld, observed), app)
        except Exception as e:  # noqa: BLE001 - counting never fails a request
            logger.warning("use list count failed: %s", type(e).__name__)

    def _chain(self, chain: list, role: str) -> list:
        out = []
        for i, sub in enumerate(chain):
            f = self.facts.facts(sub)
            out.append(catalog.principal2(sub, role if i == 0 else DEFAULT_ROLE, f["kind"], f["groups"], f["grants"],
                                          f["memberships"]))
        return out

    def principals(self, chain: list, role: str) -> list:
        """The principal2 of each id in `chain` (origin first, the origin with `role`) from the facts cache, for the
        MCP gateway's gate. Raises PolicyUnavailable when the facts cannot be had."""
        return self._chain(list(chain), role)

    def gate(self, identity: Any, shape: str) -> GateHandle:
        """The gate of one request of `shape` for `identity` (an `identity.Identity` or the proxy's identity dict):
        its chain of principal2 from the facts cache; an empty chain for an unattributed request. Raises
        PolicyUnavailable when the identity names no workspace or the snapshot or the facts cannot be had; any other
        failure is a gate that answers fail-closed."""
        if not self.enabled():
            raise ValueError("tool access is off in local mode")
        try:
            workspace, principal_id, chain, role, unattributed = _ident_parts(identity)
        except ValueError:  # an identity without a workspace: no gate, so a request with tools is refused
            raise PolicyUnavailable() from None
        policy = self.policy.get()
        principals = self._chain(chain, role)
        cred = identity.get("credential_id") if isinstance(identity, dict) else getattr(identity, "credential_id", None)
        agent = identity.get("agent") if isinstance(identity, dict) else getattr(identity, "agent_id", None)
        use = None if unattributed else self.use_list(principal_id)
        extra = {"use_list": use, "agent": agent} if use is not None else {}
        gate = catalog.tool_gate(policy.snapshot, principals, workspace, shape, credential=cred, **extra)
        return GateHandle(gate, workspace=workspace, principal_id=principal_id, chain=chain,
                          policy_version=policy.version, shape=shape, unattributed=unattributed,
                          application_id=use["application"] if use else None,
                          agent=agent if use and isinstance(agent, str) else None)

    def in_force(self) -> bool:
        """Whether any tool is registered or unregistered tools are withheld. True when the policy cannot be had
        (fail closed: a path the gate cannot filter is refused)."""
        try:
            p = self.policy.get()
        except PolicyUnavailable:
            return True
        return p.registered > 0 or p.unregistered == "withhold"

    def record(self, trace: Any, rows: Iterable[dict]) -> int:
        """Append decision rows (from `GateHandle.rows`) to `trace.tool_access` with the trace's request and run
        ids; only tool_access_store.DECISION_COLUMNS are kept. The trace writer stores them off the request path.
        Returns the rows appended."""
        if trace is None:
            return 0
        acc = getattr(trace, "tool_access", None)
        if not isinstance(acc, list):
            acc = []
            trace.tool_access = acc
        n = 0
        for r in rows or ():
            if not isinstance(r, dict):
                continue
            if r.get("outcome") == "would_deny" and not self._first_would_deny(r):
                continue
            row = {k: r.get(k) for k in tool_access_store.DECISION_COLUMNS}
            row["request_id"] = getattr(trace, "request_id", None)
            row["run_id"] = r.get("run_id") or getattr(trace, "run_id", None)
            acc.append(row)
            n += 1
        return n

    def _first_would_deny(self, r: dict) -> bool:
        """Whether this observe row is the first of its (workspace, tool, reason, policy version) this minute; the
        set is cleared each minute, so it holds at most one minute of distinct keys."""
        minute = int(self._clock() // 60)
        key = (r.get("workspace_id"), r.get("tool"), r.get("reason"), r.get("policy_version"))
        if r.get("reason") in _USE_LIST_REASONS:  # an application use-list finding is per application
            key += (r.get("principal_id"),)
        with self._wd_lock:
            if minute != self._wd_minute:
                self._wd_minute, self._wd_seen = minute, set()
            if key in self._wd_seen:
                self._wd_dropped += 1
                return False
            self._wd_seen.add(key)
            self._wd_kept += 1
            return True

    def count(self, workspace: str, outcomes: Iterable) -> None:
        """Count `(tool, outcome)` pairs (outcome in tool_access_store.MINUTE_OUTCOMES) for `workspace` in this
        minute; flushed to cc_tool_access_minutes every `flush_s` seconds. Never raises."""
        if self._counts is None or not isinstance(workspace, str) or not workspace:
            return
        try:
            self._counts.add(workspace, outcomes)
        except Exception as e:  # noqa: BLE001 - counting never fails a request
            logger.warning("tool access count failed: %s", type(e).__name__)

    def flush(self) -> None:
        if self._counts is not None:
            self._counts.flush()
        if self._use_counts is not None:
            self._use_counts.flush()

    def status(self) -> dict:
        """`{enabled, policy_version, snapshot_age_s, registered, outcomes}` (spec 6.6), plus cache counters."""
        p = self.policy.peek()
        out: dict = {"enabled": self.enabled(), "policy_version": p.version if p else None,
                     "snapshot_age_s": round(max(0.0, self._clock() - p.built_at), 3) if p else None,
                     "registered": p.registered if p else None, "unregistered_tools": p.unregistered if p else None,
                     "outcomes": {}, "listener_ok": _healthy(self.listener), "rebuilds": self.policy.rebuilds,
                     "facts_cached": self.facts.size(), "version_checks": self.policy.version_checks,
                     "denials": self.policy.denials, "stale_answers": self.policy.stale_answers}
        with self._wd_lock:
            out["would_deny"] = {"kept": self._wd_kept, "dropped": self._wd_dropped}
        out["governance"] = governance.status()
        if self._counts is not None:
            with self._counts._lock:
                out["outcomes"] = dict(self._counts.totals)
                out["counts_dropped"] = self._counts.dropped
        return out

    def close(self) -> None:
        if self._counts is not None:
            self._counts.close()
        if self._use_counts is not None:
            self._use_counts.close()
        self.invalidate()
