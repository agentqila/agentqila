"""C3 catalog: the install mode and scope decisions, made in Rust (crates/cc-catalog). This module only builds the
JSON requests and reads the answers; it decides nothing.

Every failure is a denial: an error response, an engine error or an unreadable answer gives `allowed: False` (and an
empty namespace list), never an exception the caller could mistake for "no check ran".

Contract 2 (R2): workspaces, the delegation chain and workspace access tokens. Contract 3 (R2 slice 2): the tool
registry, `tool_filter`, `server_filter`, `skipped` and the tool gate (`tool_gate`), which rewrites a request's tool
fields, a reply's tool calls and a stream's tool-call events. At import the loaded core must answer contract 3 (`_core.catalog_contracts()`);
otherwise, under CC_CORE_STRICT=1 the import fails, and without it every contract 2 and 3 call answers a denial with
reason `unsupported_core` (a gate refuses, withholds and drops). The R1 helpers (`resolve_mode`, `decide`, `visible`,
`effective`, `tree`) keep sending contract 1 requests, so they answer exactly as R1 on any core.

Contract 7 (R4, A2A gateway): `agent_decide` and `namespace_read_for`; on a core without it they answer closed
(`unsupported_core`, see `core_supports_a2a`)."""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Iterable, Optional

from context_compiler import _core

logger = logging.getLogger("context_compiler.catalog")

MODE_ENV = "CC_INSTALL_MODE"
#: The contract version the loaded core must answer (tool filtering and the gate; contract 3 = contract 2 + tools).
CONTRACT_VERSION = 3
#: The contract version of the workspace and token requests (answered alike by contract 2 and 3 cores).
WS_CONTRACT = 2
#: The contract version of the project requests (prj_enter, prj_decide, projects_of).
PRJ_CONTRACT = 4
#: The contract version of the asset requests (asset_decide, assets_visible) and of the proxy tool gate's verdicts.
ASSET_CONTRACT = 5
#: The contract version of the R1 helpers (answered exactly as R1 by every core that answers contract 2).
R1_CONTRACT = 1
UNSUPPORTED_CORE = "unsupported_core"
PRIVILEGES = ("browse", "read", "content", "manage")
#: Dashboard permission -> the privilege a scoped route needs.
NEED_FOR_PERMISSION = {"read": "read", "content": "content", "restore": "content", "write": "manage",
                       "config": "manage", "delete": "manage", "export": "content"}
ORG_DEFAULT, CAT_DEFAULT, NS_DEFAULT = "org_default", "cat_default", "ns_default"
CAT_LEGACY, NS_UNASSIGNED = "cat_legacy", "ns_unassigned"


class CatalogError(ValueError):
    """A catalog request Rust refused; `code` is the stable error code (`local_mode_off_loopback`, ...)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _strict() -> bool:
    return os.environ.get("CC_CORE_STRICT", "").strip() == "1"


def _handshake() -> bool:
    """Whether the loaded core answers CONTRACT_VERSION. Under CC_CORE_STRICT=1 a core that does not raises
    ImportError; otherwise it is logged and every contract 2 and 3 call denies (`unsupported_core`)."""
    try:
        answered = {int(v) for v in _core.catalog_contracts()}
        ok = CONTRACT_VERSION in answered and PRJ_CONTRACT in answered
    except Exception:  # noqa: BLE001 - a core without the symbol, or an odd answer, does not speak the contract
        ok = False
    if not ok:
        msg = (f"context_compiler._core does not answer catalog contract {CONTRACT_VERSION} and {PRJ_CONTRACT}: workspace, token and "
               f"tool calls will deny (unsupported_core); rebuild it: cd python && python dev_build_core.py")
        if _strict():
            raise ImportError(msg + " [CC_CORE_STRICT=1]")
        logger.error(msg)
    return ok


_SUPPORTED = _handshake()


def _asset_handshake() -> bool:
    """Whether the loaded core answers ASSET_CONTRACT (asset-scoped grants). Under CC_CORE_STRICT=1 a core that does
    not raises ImportError; otherwise it is logged and the asset calls deny (`unsupported_core`)."""
    try:
        ok = ASSET_CONTRACT in {int(v) for v in _core.catalog_contracts()}
    except Exception:  # noqa: BLE001 - a core without the symbol, or an odd answer, does not speak the contract
        ok = False
    if not ok:
        msg = (f"context_compiler._core does not answer catalog contract {ASSET_CONTRACT}: asset grant calls will deny "
               f"(unsupported_core); rebuild it: cd python && python dev_build_core.py")
        if _strict():
            raise ImportError(msg + " [CC_CORE_STRICT=1]")
        logger.error(msg)
    return ok


_ASSETS_SUPPORTED = _asset_handshake()


def core_supports_assets() -> bool:
    """Whether the loaded core answers the asset contract (checked once at import)."""
    return _ASSETS_SUPPORTED


def core_supports_contract() -> bool:
    """Whether the loaded core answers this module's contract (checked once at import)."""
    return _SUPPORTED


def _answer(raw: str) -> dict:
    try:
        out = json.loads(raw)
    except (ValueError, TypeError):
        return {"ok": False, "error": "unreadable_answer"}
    return out if isinstance(out, dict) else {"ok": False, "error": "unreadable_answer"}


def resolve_mode(loopback: bool, value: Optional[str] = None) -> str:
    """`local` or `shared` for this install, from CC_INSTALL_MODE (or `value`) and whether the server binds a
    loopback address. Raises CatalogError(`local_mode_off_loopback`) for local mode on a non-loopback bind."""
    raw = os.environ.get(MODE_ENV) if value is None else value
    try:
        out = _answer(_core.catalog_handle(json.dumps({"v": R1_CONTRACT, "op": "mode", "value": raw,
                                                       "loopback": bool(loopback)})))
        if not out.get("ok"):
            raise CatalogError(str(out.get("error", "invalid_request")))
        mode = str(out["mode"])
    except CatalogError:
        raise
    except (OverflowError, TypeError, KeyError, ValueError):
        raise CatalogError("invalid_request") from None
    if out.get("warning"):
        logger.warning("%s=%r is not 'local' or 'shared': running as shared", MODE_ENV, raw)
    return mode


LOCAL_WORKSPACES_ENV = "CC_LOCAL_WORKSPACES"


def resolve_capabilities(loopback: bool, value: Optional[str] = None, workspaces: Optional[str] = None) -> dict:
    """`{"mode", "workspaces_enabled"}` for this install, both decided by Rust (cc-catalog `mode` op): the mode as in
    `resolve_mode`, and whether the workspace hierarchy is on (a shared install always; a local one unless
    CC_LOCAL_WORKSPACES, or `workspaces`, is off/0/false/no/disabled). A core that does not answer the second fact
    (older than this module) reads as off: the single implicit workspace. Raises CatalogError like `resolve_mode`."""
    raw = os.environ.get(MODE_ENV) if value is None else value
    ws_raw = (os.environ.get(LOCAL_WORKSPACES_ENV) if workspaces is None else workspaces) or ""  # always sent: it asks
    try:
        out = _answer(_core.catalog_handle(json.dumps({"v": R1_CONTRACT, "op": "mode", "value": raw,
                                                       "loopback": bool(loopback), "workspaces": ws_raw})))
        if out.get("error") == "invalid_request":  # a core from before the workspace flag: the mode alone, workspaces off
            return {"mode": resolve_mode(loopback, value), "workspaces_enabled": False}
        if not out.get("ok"):
            raise CatalogError(str(out.get("error", "invalid_request")))
        mode = str(out["mode"])
    except CatalogError:
        raise
    except (OverflowError, TypeError, KeyError, ValueError):
        raise CatalogError("invalid_request") from None
    if out.get("warning"):
        logger.warning("%s=%r is not 'local' or 'shared': running as shared", MODE_ENV, raw)
    return {"mode": mode, "workspaces_enabled": out.get("workspaces_enabled") is True}


def principal(sub: str, role: str, grants: Iterable[dict] = ()) -> dict:
    """The principal JSON Rust expects: `{"sub", "role", "grants": [{"scope", "privilege"}]}`."""
    return {"sub": sub, "role": role, "grants": [{"scope": g["scope"], "privilege": g["privilege"]} for g in grants]}


def principal2(sub: str, role: str, kind: str = "user", groups: Iterable[str] = (), grants: Iterable[dict] = (),
               memberships: Iterable[dict] = ()) -> dict:
    """The contract 2 principal JSON: `{"sub", "kind", "role", "groups", "grants": [{"scope", "privilege", "via"}],
    "memberships": [{"workspace", "ws_role", "via"}]}`. `via` names the group a grant or membership comes from."""
    return {"sub": sub, "kind": kind, "role": role, "groups": list(groups),
            "grants": [{"scope": g["scope"], "privilege": g["privilege"], "via": g.get("via")} for g in grants],
            "memberships": [{"workspace": m["workspace"], "ws_role": m.get("ws_role", "operator"), "via": m.get("via")}
                            for m in memberships]}


def snapshot(mode: str, nodes: list, version: int, workspaces: Optional[list] = None,
             bindings: Optional[list] = None, registry: Optional[list] = None, unregistered: str = "allow",
             projects: Optional[list] = None, assets: Optional[list] = None,
             governance: Optional[dict] = None) -> Any:
    """A `_core.CatalogSnapshot` of the hierarchy rows `[{"id", "parent", "name"}]`; for contract 2 the workspaces
    `[{"id", "name", "status"}]` and bindings `[{"workspace", "catalog", "access"}]`; for contract 3 the tool
    registry `[{"asset_id", "kind": "tool" | "mcp_server", "name", "namespace"}]` and the policy for unregistered
    tools (`allow` | `withhold`). Raises CatalogError with the Rust code when the rows do not form a hierarchy
    (`invalid_workspaces` for bad workspace rows, `invalid_registry` for a bad registry, `unsupported_core` for
    workspaces or tools on a core without contract 3); for contract 4 the projects `[{"id", "workspace", "name",
    "kind", "members", "catalogs"}]` (`invalid_projects` for bad rows); for contract 5 the assets `[{"id",
    "namespace"}]` (`invalid_assets` for bad rows, or a registry asset listed under another namespace;
    `unsupported_core` on a core without contract 5)."""
    try:
        tools = registry is not None or unregistered != "allow"
        if workspaces is None and bindings is None and not tools and projects is None and assets is None:
            return _core.CatalogSnapshot(mode, json.dumps(nodes), int(version))
        if not _SUPPORTED or (assets is not None and not _ASSETS_SUPPORTED):
            raise CatalogError(UNSUPPORTED_CORE)
        parts = json.dumps({"workspaces": list(workspaces or ()), "bindings": list(bindings or ())})
        if not tools and projects is None and assets is None:
            return _core.CatalogSnapshot(mode, json.dumps(nodes), int(version), parts)
        reg = json.dumps({"registry": list(registry or ()), "unregistered": unregistered}) if tools else None
        prj = None if projects is None else json.dumps({"projects": list(projects)})
        if assets is None and governance is None:
            return _core.CatalogSnapshot(mode, json.dumps(nodes), int(version), parts, reg, prj)
        ast = None if assets is None else json.dumps({"assets": list(assets)})
        if governance is None:
            return _core.CatalogSnapshot(mode, json.dumps(nodes), int(version), parts, reg, prj, ast)
        # capability governance G1 (`governance.table`): only ever passed when on (observe / enforce)
        return _core.CatalogSnapshot(mode, json.dumps(nodes), int(version), parts, reg, prj, ast, json.dumps(governance))
    except CatalogError:
        raise
    except ValueError as e:
        raise CatalogError(str(e)) from None
    except (OverflowError, TypeError, KeyError):
        raise CatalogError("invalid_request") from None


def _ask(snap: Any, op: str, who: dict, **extra: Any) -> dict:
    """One R1 request; any failure at all (bad snapshot object, unserializable input, odd answer) is an error
    answer."""
    try:
        return _answer(snap.handle(json.dumps({"v": R1_CONTRACT, "op": op, "principal": who, **extra})))
    except Exception as e:  # noqa: BLE001 - fail closed; the type name only, never values
        logger.warning("catalog %s failed: %s", op, type(e).__name__)
        return {"ok": False, "error": "engine_error"}


def decide(snap: Any, who: dict, scope: str, need: str) -> dict:
    """`{"allowed", "reason", "effective"}`. Any error is `{"allowed": False, "reason": <error code>}`."""
    out = _ask(snap, "decide", who, scope=scope, need=need)
    if not out.get("ok"):
        return {"allowed": False, "reason": str(out.get("error", "invalid_request")), "effective": None}
    return {"allowed": out.get("allowed") is True, "reason": out.get("reason"), "effective": out.get("effective")}


def visible(snap: Any, who: dict, within: str, need: str) -> dict:
    """`{"all": bool, "namespaces": [ids]}`: the namespaces at or below `within` the principal may `need`. Any error
    is `{"all": False, "namespaces": [], "error": <code>}` (nothing visible; `error` is present only then)."""
    out = _ask(snap, "visible", who, scope=within, need=need)
    if not out.get("ok"):
        return {"all": False, "namespaces": [], "error": str(out.get("error", "invalid_request"))}
    return {"all": out.get("all") is True, "namespaces": list(out.get("namespaces") or [])}


def effective(snap: Any, who: dict, scope: str) -> Optional[dict]:
    """The effective privilege on one node `{"privilege", "source", "capped"}`; None on any error."""
    out = _ask(snap, "effective", who, scope=scope)
    return {k: out.get(k) for k in ("privilege", "source", "capped")} if out.get("ok") else None


def tree(snap: Any, who: dict) -> list:
    """The explorer nodes the principal may see (`[{"id", "kind", "name", "parent", "privilege"}]`); [] on error."""
    out = _ask(snap, "tree", who)
    return list(out.get("nodes") or []) if out.get("ok") else []


# --- contract 2 ---------------------------------------------------------------------------------------------------

def _ask2(snap: Any, op: str, chain: Any, **extra: Any) -> dict:
    """One contract 2 request for a principal (a dict) or a chain (a list, origin first). `unsupported_core` on a
    core without contract 2; any other failure is an error answer, as `_ask`."""
    if not _SUPPORTED:
        return {"ok": False, "error": UNSUPPORTED_CORE}
    try:
        who = {"principal": chain} if isinstance(chain, dict) else {"chain": list(chain)}
        req = {"v": WS_CONTRACT, "op": op, **who, **{k: v for k, v in extra.items() if v is not None}}
        return _answer(snap.handle(json.dumps(req)))
    except Exception as e:  # noqa: BLE001 - fail closed; the type name only, never values
        logger.warning("catalog %s failed: %s", op, type(e).__name__)
        return {"ok": False, "error": "engine_error"}


def ws_decide(snap: Any, chain: Any, workspace: str, scope: str, need: str) -> dict:
    """May `chain` (a principal2, or a list of them, origin first) do `need` on `scope` in `workspace`?
    `{"allowed", "reason", "effective", "chain_failed"}`; any error is `{"allowed": False, "reason": <code>}`."""
    out = _ask2(snap, "ws_decide", chain, workspace=workspace, scope=scope, need=need)
    if not out.get("ok"):
        return {"allowed": False, "reason": str(out.get("error", "invalid_request")), "effective": None,
                "chain_failed": None}
    return {"allowed": out.get("allowed") is True, "reason": out.get("reason"), "effective": out.get("effective"),
            "chain_failed": out.get("chain_failed")}


def ws_visible(snap: Any, chain: Any, workspace: str, within: Optional[str], need: str) -> dict:
    """`{"all": bool, "namespaces": [ids]}`: the namespaces at or below `within` (None: every catalog bound to the
    workspace) where every link of `chain` may `need` in `workspace`. Any error is `{"all": False, "namespaces": [],
    "error": <code>}`."""
    out = _ask2(snap, "ws_visible", chain, workspace=workspace, scope=within, need=need)
    if not out.get("ok"):
        return {"all": False, "namespaces": [], "error": str(out.get("error", "invalid_request"))}
    ns = out.get("namespaces")
    return {"all": out.get("all") is True, "namespaces": list(ns) if isinstance(ns, list) else []}


def workspaces(snap: Any, who: dict) -> list:
    """The active workspaces `who` may work in, `[{"id", "name", "ws_role"}]` by name; [] on any error."""
    out = _ask2(snap, "workspaces", who)
    ws = out.get("workspaces") if out.get("ok") else None
    return list(ws) if isinstance(ws, list) else []


def ws_admin(snap: Any, who: dict, workspace: str) -> bool:
    """Whether `who` manages `workspace`; False on any error."""
    out = _ask2(snap, "ws_admin", who, workspace=workspace)
    return out.get("ok") is True and out.get("admin") is True


def catalog_where(snap: Any, who: dict, workspace: str, catalog_id: str) -> list:
    """The workspaces `catalog_id` is bound to that `who`, asking from `workspace`, may see (Rust `catalog_where`:
    every binding for an org admin, at most the request's own workspace for anyone else),
    `[{"workspace", "name", "status", "access"}]` by name; [] on any error."""
    out = _ask2(snap, "catalog_where", who, workspace=workspace, scope=catalog_id)
    rows = out.get("where") if out.get("ok") else None
    return [dict(r) for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def token_mint() -> dict:
    """A new workspace access token `{"token", "token_id", "prefix", "hash"}`: store `prefix` and `hash`, show
    `token` once, never store or log it. Raises CatalogError (`unsupported_core`, `rng_unavailable`,
    `engine_error`) when no token could be minted."""
    if not _SUPPORTED:
        raise CatalogError(UNSUPPORTED_CORE)
    try:
        return dict(_core.token_mint())
    except ValueError as e:
        raise CatalogError(str(e)) from None


def token_parse(token: Any) -> Optional[str]:
    """The token id of a well-formed token, else None. Never echoes the input."""
    if not _SUPPORTED or not isinstance(token, str):
        return None
    try:
        return _core.token_parse(token)
    except Exception as e:  # noqa: BLE001 - fail closed; the type name only, never the token
        logger.warning("token_parse failed: %s", type(e).__name__)
        return None


def token_hash(token: str) -> str:
    """SHA-256 hex of the whole token (the only form ever stored). Raises CatalogError on a non-string or an engine
    error."""
    if not _SUPPORTED:
        raise CatalogError(UNSUPPORTED_CORE)
    if not isinstance(token, str):
        raise CatalogError("invalid_request")
    try:
        return _core.token_hash(token)
    except ValueError:
        raise CatalogError("engine_error") from None


def token_check(token: Any, facts: Optional[dict], now: int) -> dict:
    """Check `token` against the `facts` the host read for its id (None when unknown) at `now` (unix seconds):
    `{"allowed", "reason", "token_id"}`. Malformed, unknown and wrong secret all answer `invalid_credential`; any
    error is a denial with its code. Never echoes the token."""
    if not _SUPPORTED:
        return {"allowed": False, "reason": UNSUPPORTED_CORE, "token_id": None}
    if not isinstance(token, str):
        return {"allowed": False, "reason": "invalid_credential", "token_id": None}
    try:
        out = _answer(_core.token_check(token, None if facts is None else json.dumps(facts), int(now)))
    except Exception as e:  # noqa: BLE001 - fail closed; the type name only, never the token
        logger.warning("token_check failed: %s", type(e).__name__)
        out = {"ok": False, "error": "engine_error"}
    if not out.get("ok"):
        return {"allowed": False, "reason": str(out.get("error", "invalid_request")), "token_id": None}
    tid = out.get("token_id")
    return {"allowed": out.get("allowed") is True, "reason": out.get("reason"),
            "token_id": tid if isinstance(tid, str) else None}


class FailureLimiter:
    """Authentication failures per client address (`_core.FailureLimiter`; one per proxy replica, thread-safe):
    more than `per_minute` failures in a minute refuse the address for `block_s` seconds. Fails closed: any error,
    or a core without contract 2, answers `blocked`."""

    __slots__ = ("_inner",)

    def __init__(self, per_minute: int = 20, block_s: int = 60, capacity: int = 65536):
        self._inner = _core.FailureLimiter(per_minute, block_s, capacity) if _SUPPORTED else None

    def blocked(self, addr: str, now: int) -> bool:
        """Whether `addr` is refused at `now` (unix seconds)."""
        try:
            return self._inner is None or self._inner.blocked(addr, int(now)) is True
        except Exception as e:  # noqa: BLE001 - fail closed
            logger.warning("failure limiter failed: %s", type(e).__name__)
            return True

    def fail(self, addr: str, now: int) -> None:
        """Record one authentication failure of `addr` at `now` (unix seconds)."""
        try:
            if self._inner is not None:
                self._inner.fail(addr, int(now))
        except Exception as e:  # noqa: BLE001 - a failure to record is logged, never raised into the request path
            logger.warning("failure limiter failed: %s", type(e).__name__)


class TrustedProxies:
    """`CC_TRUSTED_PROXIES` (`_core.TrustedProxies`): which direct peers may vouch for an `X-Forwarded-For` /
    `Forwarded` header. Empty: always the peer. A non-empty list needs a core that has it (ValueError otherwise, so
    the start is refused instead of silently trusting nothing or everything); a failure per request answers the peer."""

    __slots__ = ("_inner",)

    def __init__(self, cidrs: str = ""):
        self._inner = None
        if cidrs.strip():
            if not hasattr(_core, "TrustedProxies"):
                raise ValueError("this core cannot parse a trusted proxy list; rebuild it")
            self._inner = _core.TrustedProxies(cidrs)

    def __bool__(self) -> bool:
        return self._inner is not None

    def client_address(self, peer: str, xff: Optional[str] = None, forwarded: Optional[str] = None) -> str:
        if self._inner is None:
            return peer
        try:
            return str(self._inner.client_address(peer, xff, forwarded))
        except Exception as e:  # noqa: BLE001 - the peer is the safe answer
            logger.warning("trusted proxies failed: %s", type(e).__name__)
            return peer


# --- contract 3: tools ----------------------------------------------------------------------------------------------

#: The provider request shapes the gate rewrites.
SHAPES = ("anthropic_messages", "openai_chat", "openai_responses")


def _chain_list(chain: Any) -> list:
    """A principal2 (dict) or a chain (list, origin first; [] for an unattributed request) as a list."""
    return [chain] if isinstance(chain, dict) else list(chain)


def _filter(op: str, field: str, snap: Any, chain: Any, workspace: str, keys: Any) -> dict:
    """One `tool_filter` / `server_filter` request over `keys`; fail closed (every key withheld with the code)."""
    try:
        keys = list(keys) if not isinstance(keys, str) else [keys]
    except TypeError:
        keys = []
    out: dict = {"ok": False, "error": UNSUPPORTED_CORE}
    if _SUPPORTED and _ASSETS_SUPPORTED:
        try:
            # Contract 5 verdicts, as the proxy's tool gate decides (an asset grant on a registration counts, A5).
            req = {"v": ASSET_CONTRACT, "op": op, "chain": _chain_list(chain), "workspace": workspace, field: keys}
            out = _answer(snap.handle(json.dumps(req)))
        except Exception as e:  # noqa: BLE001 - fail closed; the type name only, never values
            logger.warning("catalog %s failed: %s", op, type(e).__name__)
            out = {"ok": False, "error": "engine_error"}
    allowed, withheld, unreg = out.get("allowed"), out.get("withheld"), out.get("unregistered")
    if out.get("ok") is True and isinstance(allowed, list) and isinstance(withheld, list) and isinstance(unreg, list):
        return {"allowed": allowed, "withheld": withheld, "unregistered": unreg}
    code = str(out.get("error", "unreadable_answer")) if out.get("ok") is not True else "unreadable_answer"
    seen: dict = {}
    for k in keys:
        seen.setdefault(k if isinstance(k, str) else "-", None)
    return {"allowed": [], "withheld": [{"key": k, "reason": code, "asset_id": None, "chain_failed": None}
                                        for k in seen], "unregistered": [], "error": code}


def tool_filter(snap: Any, chain: Any, workspace: str, keys: Iterable[str]) -> dict:
    """Which tool `keys` the delegation `chain` (a principal2, or a list of them origin first; [] for an unattributed
    request) may use in `workspace`: `{"allowed": [key], "withheld": [{"key", "reason", "asset_id", "chain_failed"}],
    "unregistered": [key]}`, with contract 5's verdicts (those of the proxy's tool gate: a link's grant on a
    registration's asset counts for it). Any error, or a core without contract 5, withholds every key with the error
    code as the reason (and adds `error`)."""
    return _filter("tool_filter", "tools", snap, chain, workspace, keys)


def server_filter(snap: Any, chain: Any, workspace: str, servers: Iterable[str]) -> dict:
    """As `tool_filter`, for MCP servers attached whole (no tool list), keyed by server name: a server is allowed iff
    every tool it could serve would be. Any error withholds every server with the error code as the reason."""
    return _filter("server_filter", "servers", snap, chain, workspace, servers)


def skipped(snap: Any) -> list:
    """The asset ids of the registrations the snapshot's registry left out because their name is invalid for their
    kind (Rust's `Registry::skipped`): they govern nothing. Raises CatalogError when it cannot be read."""
    if not _SUPPORTED:
        raise CatalogError(UNSUPPORTED_CORE)
    try:
        out = snap.skipped()
    except Exception as e:  # noqa: BLE001 - the type name only
        logger.warning("catalog skipped failed: %s", type(e).__name__)
        raise CatalogError("engine_error") from None
    if not isinstance(out, list) or not all(isinstance(a, str) for a in out):
        raise CatalogError("unreadable_answer")
    return out


def _closed(method: str, code: str) -> dict:
    """The fail-closed answer of a gate method: refuse the request, forward no reply, drop the event."""
    if method == "filter_request":
        return {"ok": False, "error": code, "changed": False, "set": {}, "remove": [], "refuse": "gate_error",
                "report": {"allowed": 0, "withheld": [], "unregistered": []}}
    if method == "reply":
        # changed: True as the core's own gate_error answer: "unchanged, forward yours" must never be read here.
        return {"ok": False, "error": code, "changed": True, "body": None, "withheld": []}
    if method == "event":
        return {"ok": False, "error": code, "action": "drop", "events": [], "withheld": []}
    return {"ok": False, "error": code, "withheld": [], "replaced": 0}


def _text(x: Any) -> str:
    if isinstance(x, (bytes, bytearray, memoryview)):
        return bytes(x).decode("utf-8")
    if isinstance(x, str):
        return x
    return json.dumps(x)


def _well_formed(method: str, out: dict) -> bool:
    """Whether a core answer has the fields its method promises (a structural check only; the core decided)."""
    if method == "finish":
        return isinstance(out.get("withheld"), list) and isinstance(out.get("replaced"), int)
    if out.get("ok") is not True:
        return False
    if method == "filter_request":
        refuse = out.get("refuse")
        return (isinstance(out.get("changed"), bool) and isinstance(out.get("set"), dict)
                and isinstance(out.get("remove"), list) and (refuse is None or isinstance(refuse, str))
                and isinstance(out.get("report"), dict))
    if method == "reply":
        changed, body = out.get("changed"), out.get("body")
        return (isinstance(changed, bool) and isinstance(out.get("withheld"), list)
                and (isinstance(body, str) if changed else body is None))
    return (out.get("action") in ("pass", "replace", "drop") and isinstance(out.get("events"), list)
            and isinstance(out.get("withheld"), list))


class ToolGate:
    """The tool gate of one request (`_core.ToolGate`): every method returns a dict (spec 5.4) and never raises.

    ALWAYS CHECK `ok` FIRST. `ok: False` means forward NOTHING for that step: not the original bytes, not `body`
    (which is None). A gate that could not be built (`error` set), a core without contract 3, an engine error, a
    panic or an unreadable answer gives the fail-closed answer: `filter_request` refuses (`refuse: "gate_error"`),
    `reply` has `body: None` (send an error to the client, never the upstream reply), `event` drops, `finish`
    reports nothing; each with `ok: False` and `error`. With `ok: True` a `refuse` that is not None still means
    forward nothing. The `body` and `events[].data` of an answer stay JSON text (the bytes the host sends)."""

    __slots__ = ("_inner", "error")

    def __init__(self, inner: Any, error: Optional[str] = None):
        self._inner = inner
        self.error = error if inner is not None or error else "engine_error"

    def _call(self, method: str, *args: Any) -> dict:
        if self.error is not None:
            return _closed(method, self.error)
        try:
            out = _answer(getattr(self._inner, method)(*[_text(a) for a in args]))
        except Exception as e:  # noqa: BLE001 - fail closed; the type name only, never values
            logger.warning("tool gate %s failed: %s", method, type(e).__name__)
            return _closed(method, "engine_error")
        if _well_formed(method, out):
            return out
        return _closed(method, str(out.get("error", "unreadable_answer")) if "error" in out else "unreadable_answer")

    def filter_request(self, fields: Any) -> dict:
        """The request's tool fields (a dict, or its JSON text) -> `{"ok", "changed", "set", "remove", "refuse",
        "report"}`. Check `ok` and `refuse` first: `ok: False` or a `refuse` code forwards nothing; otherwise
        `changed: False` forwards the body unchanged and `changed: True` applies `set` and `remove`."""
        return self._call("filter_request", fields)

    def reply(self, body: Any) -> dict:
        """A non-streamed reply body (JSON text or bytes) -> `{"ok", "changed", "body", "withheld"}`.

        - `ok: False`: forward NOTHING (`body` is None; the reply may carry a withheld tool call).
        - `ok: True, changed: False`: forward the original reply bytes unchanged (`body` is None).
        - `ok: True, changed: True`: forward `body` (JSON text) instead of the original.
        Never forward `body` when it is None, and never fall back to the original unless `ok` is True."""
        return self._call("reply", body)

    def event(self, payload: Any) -> dict:
        """One SSE event's data (JSON text or bytes) -> `{"ok", "action", "events", "withheld"}`. `pass`: send the
        event as is; `replace`: send `events` instead; `drop` (always when `ok` is False): send nothing."""
        return self._call("event", payload)

    def finish(self) -> dict:
        """The end of the request or stream -> `{"withheld", "replaced"}`."""
        return self._call("finish")


def _cred(snap: Any, credential: Any) -> dict:
    """The `credential` keyword for a gate: only when governance can use it (a core with G1 wiring), so an older core
    is called exactly as before."""
    if isinstance(credential, str) and credential and hasattr(snap, "governance_decide"):
        return {"credential": credential}
    return {}


def _use(use_list: Any, agent: Any) -> dict:
    """The use-list keywords for a gate: only for an identified application (`use_list` a dict), so a call without
    application identity is built exactly as before."""
    if not isinstance(use_list, dict):
        return {}
    out = {"use_list_json": json.dumps(use_list)}
    if isinstance(agent, str) and agent:
        out["agent"] = agent
    return out


def tool_gate(snap: Any, chain: Any, workspace: str, shape: str, credential: Optional[str] = None,
              use_list: Optional[dict] = None, agent: Optional[str] = None) -> ToolGate:
    """A gate for one request of `shape` (`SHAPES`) deciding by `snap`'s registry for `chain` (a principal2, or a
    list origin first; [] unattributed) in `workspace`. `use_list` (use_list_store.load_for_principal) narrows it for
    an identified application (cc_catalog::use_list). Never raises: a gate that cannot be built answers fail-closed
    (its `error` names why: `unsupported_core`, `invalid_chain`, `invalid_shape`, `invalid_use_list`, `engine_error`)."""
    if not _SUPPORTED:
        return ToolGate(None, UNSUPPORTED_CORE)
    try:
        return ToolGate(_core.ToolGate(snap, workspace, json.dumps(_chain_list(chain)), shape,
                                       **_cred(snap, credential), **_use(use_list, agent)))
    except ValueError as e:
        code = str(e)
        return ToolGate(None, code if code in ("invalid_chain", "invalid_shape", "invalid_use_list") else "engine_error")
    except Exception as e:  # noqa: BLE001 - fail closed; the type name only, never values
        logger.warning("tool gate build failed: %s", type(e).__name__)
        return ToolGate(None, "engine_error")


# --- contract 4: projects -------------------------------------------------------------------------------------------

def _ask4(snap: Any, op: str, chain: Any, **extra: Any) -> dict:
    """One contract 4 request for a principal (a dict) or a chain (a list, origin first), like `_ask2`."""
    if not _SUPPORTED:
        return {"ok": False, "error": UNSUPPORTED_CORE}
    try:
        who = {"principal": chain} if isinstance(chain, dict) else {"chain": list(chain)}
        req = {"v": PRJ_CONTRACT, "op": op, **who, **{k: v for k, v in extra.items() if v is not None}}
        return _answer(snap.handle(json.dumps(req)))
    except Exception as e:  # noqa: BLE001 - fail closed; the type name only, never values
        logger.warning("catalog %s failed: %s", op, type(e).__name__)
        return {"ok": False, "error": "engine_error"}


def prj_enter(snap: Any, chain: Any, project: str, within: Optional[str] = None) -> dict:
    """May `chain` work inside `project`? `{"allowed", "reason", "chain_failed"}`; any error is a denial with its
    code as the reason. `within` (a workspace id) makes a project of any other workspace answer `unknown_project`."""
    out = _ask4(snap, "prj_enter", chain, project=project, within=within)
    if not out.get("ok"):
        return {"allowed": False, "reason": str(out.get("error", "invalid_request")), "chain_failed": None}
    return {"allowed": out.get("allowed") is True, "reason": out.get("reason"), "chain_failed": out.get("chain_failed")}


def prj_decide(snap: Any, chain: Any, project: str, scope: str, need: str, within: Optional[str] = None) -> dict:
    """prj_enter, the workspace decision and the project's catalog bindings for `need` on `scope`:
    `{"allowed", "reason", "effective", "chain_failed"}`; any error is a denial with its code as the reason."""
    out = _ask4(snap, "prj_decide", chain, project=project, within=within, scope=scope, need=need)
    if not out.get("ok"):
        return {"allowed": False, "reason": str(out.get("error", "invalid_request")), "effective": None,
                "chain_failed": None}
    return {"allowed": out.get("allowed") is True, "reason": out.get("reason"), "effective": out.get("effective"),
            "chain_failed": out.get("chain_failed")}


def projects_of(snap: Any, who: dict) -> list:
    """The projects `who` may enter, `[{"id", "name", "kind", "workspace"}]`; [] on any error."""
    out = _ask4(snap, "projects_of", who)
    prj = out.get("projects") if out.get("ok") else None
    return list(prj) if isinstance(prj, list) else []


# --- contract 5: asset-scoped grants --------------------------------------------------------------------------------

def _ask5(snap: Any, op: str, chain: Any, **extra: Any) -> dict:
    """One contract 5 request for a principal (a dict) or a chain (a list, origin first), like `_ask2`.
    `unsupported_core` on a core without contract 5."""
    if not _ASSETS_SUPPORTED:
        return {"ok": False, "error": UNSUPPORTED_CORE}
    try:
        who = {"principal": chain} if isinstance(chain, dict) else {"chain": list(chain)}
        req = {"v": ASSET_CONTRACT, "op": op, **who, **{k: v for k, v in extra.items() if v is not None}}
        return _answer(snap.handle(json.dumps(req)))
    except Exception as e:  # noqa: BLE001 - fail closed; the type name only, never values
        logger.warning("catalog %s failed: %s", op, type(e).__name__)
        return {"ok": False, "error": "engine_error"}


def asset_decide(snap: Any, chain: Any, workspace: str, asset: str, need: str) -> dict:
    """May `chain` do `need` on `asset` in `workspace`? A grant on the asset itself counts, never beyond that asset.
    `{"allowed", "reason", "effective", "chain_failed"}`; any error (an unknown asset, a core without contract 5, a
    bad snapshot) is a denial with its code as the reason."""
    out = _ask5(snap, "asset_decide", chain, workspace=workspace, asset=asset, need=need)
    if not out.get("ok"):
        return {"allowed": False, "reason": str(out.get("error", "invalid_request")), "effective": None,
                "chain_failed": None}
    return {"allowed": out.get("allowed") is True, "reason": out.get("reason"), "effective": out.get("effective"),
            "chain_failed": out.get("chain_failed")}


def assets_visible(snap: Any, chain: Any, workspace: str, namespace: str, need: str) -> dict:
    """`{"all": bool, "assets": [ids]}`: the assets of `namespace` where every link of `chain` may `need` in
    `workspace` (`all`: the namespace itself allows it, so every asset). Any error is `{"all": False, "assets": [],
    "error": <code>}` (nothing visible)."""
    out = _ask5(snap, "assets_visible", chain, workspace=workspace, scope=namespace, need=need)
    if not out.get("ok"):
        return {"all": False, "assets": [], "error": str(out.get("error", "invalid_request"))}
    ids = out.get("assets")
    return {"all": out.get("all") is True, "assets": list(ids) if isinstance(ids, list) else []}


def ws_visible_v5(snap: Any, chain: Any, workspace: str, within: Optional[str], need: str) -> dict:
    """`ws_visible` at contract 5: at `browse` a namespace holding an asset every link has a grant on is visible too
    (names only, A3); any other `need` answers as `ws_visible`. Any error is `{"all": False, "namespaces": [],
    "error": <code>}`."""
    out = _ask5(snap, "ws_visible", chain, workspace=workspace, scope=within, need=need)
    if not out.get("ok"):
        return {"all": False, "namespaces": [], "error": str(out.get("error", "invalid_request"))}
    ns = out.get("namespaces")
    return {"all": out.get("all") is True, "namespaces": list(ns) if isinstance(ns, list) else []}


def tree_v5(snap: Any, who: dict) -> list:
    """`tree` at contract 5 for one principal2: also the namespaces holding an asset it has a grant on (at `browse`)
    and the path to them (`privilege` None, A3). [] on any error."""
    out = _ask5(snap, "tree", who)
    nodes = out.get("nodes") if out.get("ok") else None
    return list(nodes) if isinstance(nodes, list) else []


# --- contract 6: the MCP gateway --------------------------------------------------------------------------------------

#: The contract version of the MCP gateway decisions (`mcp_gate`, `mcp_snapshot`, `mcp_diff`).
MCP_CONTRACT = 6


def _mcp_handshake() -> bool:
    """Whether the loaded core answers MCP_CONTRACT. Never raises (a core without it makes every MCP call answer the
    closed shape, `unsupported_core`); the gateway is off, not the catalog."""
    try:
        ok = MCP_CONTRACT in {int(v) for v in _core.catalog_contracts()}
    except Exception:  # noqa: BLE001 - a core without the symbol, or an odd answer, does not speak the contract
        ok = False
    if not ok:
        logger.warning("context_compiler._core does not answer catalog contract %s: the MCP gateway will refuse "
                       "everything (unsupported_core); rebuild it: cd python && python dev_build_core.py", MCP_CONTRACT)
    return ok


_MCP_SUPPORTED = _mcp_handshake()


def core_supports_mcp() -> bool:
    """Whether the loaded core answers the MCP contract (checked once at import)."""
    return _MCP_SUPPORTED


def _rpc_refusal(code: str) -> str:
    """A JSON-RPC refusal for a message the wrapper could not hand to the core (id null: the wrapper reads no ids)."""
    return json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32003, "message": code}})


def _mcp_closed(method: str, code: str) -> dict:
    """The fail-closed answer of an MCP gate method: answer the client with a refusal (nothing reaches the upstream),
    drop what the server sent."""
    if method == "client":
        return {"ok": False, "error": code, "action": "answer", "message": None, "answer": _rpc_refusal(code),
                "method": None, "id": None, "records": [], "allowed": None}
    if method in ("list", "list_probe"):
        return {"ok": False, "error": code, "answer": _rpc_refusal(code), "records": [], "quarantine": None}
    return {"ok": False, "error": code, "action": "drop", "message": None, "reprobe": False, "reason": code}


def _mcp_well_formed(method: str, out: dict) -> bool:
    """Whether a core answer has the fields its method promises (a structural check only; the core decided)."""
    if out.get("ok") is not True:
        return False
    if method == "client":
        return (out.get("action") in ("forward", "answer", "list", "drop") and isinstance(out.get("records"), list)
                and isinstance(out.get("message"), (str, type(None))) and isinstance(out.get("answer"), (str, type(None)))
                and (out.get("action") != "forward" or isinstance(out.get("message"), str))
                and (out.get("action") != "answer" or isinstance(out.get("answer"), str)))
    if method in ("list", "list_probe"):
        return isinstance(out.get("answer"), str) and isinstance(out.get("records"), list)
    return (out.get("action") in ("pass", "drop") and isinstance(out.get("reprobe"), bool)
            and isinstance(out.get("message"), (str, type(None)))
            and (out.get("action") != "pass" or isinstance(out.get("message"), str)))


class McpProbe:
    """A probe's canonical snapshot, parsed and digested once (`_core.McpProbe`), for `McpGate.list`: answering many
    client `tools/list` calls of one probe then does not parse the probe again. `error` is set (and `digest` None)
    when the snapshot could not be built: `invalid_snapshot`, `snapshot_too_large`, `unsupported_core`,
    `engine_error`."""

    __slots__ = ("_inner", "error")

    def __init__(self, inner: Any, error: Optional[str] = None):
        self._inner = inner
        self.error = error if inner is not None or error else "engine_error"

    @property
    def digest(self) -> Optional[str]:
        return None if self._inner is None else self._inner.digest


def mcp_probe(snapshot: Any) -> McpProbe:
    """Parse `snapshot` (a snapshot object `{"instructions", "tools", "prompts"}` as `mcp_snapshot` returns it, or its
    JSON text) once. Never raises."""
    if not _MCP_SUPPORTED:
        return McpProbe(None, UNSUPPORTED_CORE)
    try:
        return McpProbe(_core.McpProbe(_text(snapshot)))
    except ValueError as e:
        code = str(e)
        return McpProbe(None, code if code in ("invalid_snapshot", "snapshot_too_large") else "engine_error")
    except Exception as e:  # noqa: BLE001 - fail closed; the type name only, never values
        logger.warning("mcp probe build failed: %s", type(e).__name__)
        return McpProbe(None, "engine_error")


class McpGate:
    """The MCP gate of one gateway HTTP request (`_core.McpGate`): every method returns a dict and never raises.

    ALWAYS CHECK `ok` FIRST. `ok: False` means nothing reaches the upstream and nothing reaches the client from the
    upstream: `client` and `list` carry an `answer` (JSON text, a JSON-RPC error) to send to the client; `server`
    drops. A gate that could not be built (`error` set), a core without contract 6, an engine error, a panic or an
    unreadable answer gives that closed shape with `error`. With `ok: True`, `action` says what to do: `client`:
    `forward` (send `message` upstream), `answer` (send `answer` to the client), `list` (answer with `list` from the
    probe) or `drop`; `server`: `pass` (send `message` to the client) or `drop`. `message`, `answer` and the
    answers' `message` stay JSON text (the bytes the host sends)."""

    __slots__ = ("_inner", "error")

    def __init__(self, inner: Any, error: Optional[str] = None):
        self._inner = inner
        self.error = error if inner is not None or error else "engine_error"

    def _call(self, method: str, *args: Any) -> dict:
        if self.error is not None:
            return _mcp_closed(method, self.error)
        try:
            out = _answer(getattr(self._inner, method)(*args))
        except Exception as e:  # noqa: BLE001 - fail closed; the type name only, never values
            logger.warning("mcp gate %s failed: %s", method, type(e).__name__)
            return _mcp_closed(method, "engine_error")
        if _mcp_well_formed(method, out):
            return out
        return _mcp_closed(method, str(out["error"]) if isinstance(out.get("error"), str) else "unreadable_answer")

    def client(self, message: Any) -> dict:
        """One client->server message (JSON text or bytes) -> `{"ok", "action", "message", "answer", "method", "id",
        "records", "allowed"}`. See the class docs for `action`."""
        return self._call("client", _text(message))

    def list(self, request_id: Any, method: str, snapshot: Any) -> dict:
        """Answer the client's `tools/list` or `prompts/list` (`method`, JSON-RPC id `request_id`) from the probe:
        `snapshot` is a `McpProbe` (parsed once, preferred) or a snapshot object / its JSON text (parsed on this
        call). -> `{"ok", "answer", "records", "quarantine"}`: send `answer`; a `quarantine` `{"digest"}` means the
        probe differs from the approved snapshot, which the host records."""
        if isinstance(snapshot, McpProbe):
            if snapshot._inner is None:
                return _mcp_closed("list", snapshot.error or "engine_error")
            return self._call("list_probe", json.dumps(request_id), str(method), snapshot._inner)
        return self._call("list", json.dumps(request_id), str(method), _text(snapshot))

    def server(self, message: Any) -> dict:
        """One server->client message (JSON text or bytes) -> `{"ok", "action", "message", "reprobe", "reason"}`."""
        return self._call("server", _text(message))


def mcp_gate(snap: Any, chain: Any, workspace: str, server: str, state: Any,
             credential: Optional[str] = None, use_list: Optional[dict] = None,
             agent: Optional[str] = None) -> McpGate:
    """A gate for one request to the MCP server `server`, in `state` (`{"status", "approved", "observed_digest"}`, a
    dict or its JSON text), deciding by `snap`'s registry for `chain` in `workspace`. Never raises: a gate that
    cannot be built answers fail-closed (its `error`: `unsupported_core`, `invalid_chain`, `invalid_server`,
    `invalid_state`, `engine_error`)."""
    if not _MCP_SUPPORTED:
        return McpGate(None, UNSUPPORTED_CORE)
    try:
        return McpGate(_core.McpGate(snap, workspace, json.dumps(_chain_list(chain)), server, _text(state),
                                     **_cred(snap, credential), **_use(use_list, agent)))
    except ValueError as e:
        code = str(e)
        return McpGate(None, code if code in ("invalid_chain", "invalid_server", "invalid_state", "invalid_use_list")
                       else "engine_error")
    except Exception as e:  # noqa: BLE001 - fail closed; the type name only, never values
        logger.warning("mcp gate build failed: %s", type(e).__name__)
        return McpGate(None, "engine_error")


def _ask6(op: str, **fields: Any) -> dict:
    if not _MCP_SUPPORTED:
        return {"ok": False, "error": UNSUPPORTED_CORE}
    try:
        return _answer(_core.catalog_handle(json.dumps({"v": MCP_CONTRACT, "op": op, **fields})))
    except Exception as e:  # noqa: BLE001 - fail closed; the type name only, never values
        logger.warning("catalog %s failed: %s", op, type(e).__name__)
        return {"ok": False, "error": "engine_error"}


def mcp_snapshot(instructions: Optional[str], tools: Any, prompts: Any) -> dict:
    """Canonicalise a probe (the server's instructions, tools and prompts) and digest it: `{"ok", "digest",
    "snapshot", "tools", "prompts"}` (the names, sorted), or `{"ok": False, "error"}` (`invalid_snapshot`,
    `snapshot_too_large`, `unsupported_core`, `engine_error`). Key order and top-level `_meta` never change the
    digest."""
    return _ask6("mcp_snapshot", instructions=instructions, tools=list(tools or ()), prompts=list(prompts or ()))


def mcp_diff(old: Optional[dict], new: dict) -> dict:
    """What changed from `old` (None: the first observation) to `new` (snapshot objects), by name only: `{"ok",
    "tools": {added, removed, changed}, "prompts": {...}, "instructions_changed"}`, or `{"ok": False, "error"}`."""
    return _ask6("mcp_diff", old=old, new=new)


# --- contract 7: the A2A gateway's access decision -------------------------------------------------------------------

#: The contract version of the A2A gateway decisions (`agent_decide`, `namespace_read_for`, `chain_decide`).
A2A_CONTRACT = 7


def _a2a_handshake() -> bool:
    """Whether the loaded core answers A2A_CONTRACT. Never raises (a core without it makes every A2A decision a closed
    answer, `unsupported_core`); the A2A gateway is off, not the catalog."""
    try:
        ok = A2A_CONTRACT in {int(v) for v in _core.catalog_contracts()}
    except Exception:  # noqa: BLE001 - a core without the symbol, or an odd answer, does not speak the contract
        ok = False
    if not ok:
        logger.warning("context_compiler._core does not answer catalog contract %s: the A2A gateway will refuse "
                       "everything (unsupported_core); rebuild it: cd python && python dev_build_core.py", A2A_CONTRACT)
    return ok


_A2A_SUPPORTED = _a2a_handshake()


def core_supports_a2a() -> bool:
    """Whether the loaded core answers the A2A contract (checked once at import)."""
    return _A2A_SUPPORTED


def _ask7(snap: Any, op: str, chain: Any, **fields: Any) -> dict:
    """One contract 7 request against `snap` for a principal (a dict) or a chain (a list, origin first)."""
    if not _A2A_SUPPORTED:
        return {"ok": False, "error": UNSUPPORTED_CORE}
    try:
        who = {"principal": chain} if isinstance(chain, dict) else {"chain": list(chain)}
        return _answer(snap.handle(json.dumps({"v": A2A_CONTRACT, "op": op, **who, **fields})))
    except Exception as e:  # noqa: BLE001 - fail closed; the type name only, never values
        logger.warning("catalog %s failed: %s", op, type(e).__name__)
        return {"ok": False, "error": "engine_error"}


def agent_decide(snap: Any, chain: Any, workspace: str, agent_state: Any) -> dict:
    """May `chain` (a principal2 dict, or a list of them, origin first and the caller last) call the registered agent
    described by `agent_state` (`{"asset": "<agent asset id>", "status": "pending" | "approved" | "quarantined" |
    "disabled", "max_depth": 1-7, default 3}`) in `workspace`? Every link needs `read` on the agent asset; then the
    delegation cycle, depth and status rules apply (AG6, AG7). -> `{"allowed", "reason", "chain_failed", "depth",
    "effective"}`. Never raises: any error (a bad state, a core without contract 7, an engine error) is the closed
    answer `{"allowed": False, "reason": <code>, "chain_failed": None, "depth": 0, "effective": None}`."""
    def closed(code: str) -> dict:
        return {"allowed": False, "reason": code, "chain_failed": None, "depth": 0, "effective": None}

    if not _A2A_SUPPORTED:
        return closed(UNSUPPORTED_CORE)
    if not isinstance(agent_state, dict):
        return closed("invalid_agent_state")
    asset = agent_state.get("asset")
    if not isinstance(asset, str):
        return closed("missing_asset")
    state = {k: v for k, v in agent_state.items() if k != "asset"}
    out = _ask7(snap, "agent_decide", chain, workspace=workspace, asset=asset, agent_state=state)
    if not out.get("ok"):
        return closed(str(out.get("error", "invalid_request")))
    depth = out.get("depth")
    return {"allowed": out.get("allowed") is True, "reason": out.get("reason"), "chain_failed": out.get("chain_failed"),
            "depth": depth if isinstance(depth, int) else 0, "effective": out.get("effective")}


def chain_decide(snap: Any, chain: list, workspace: str, agents: list) -> dict:
    """Decide every hop of a delegated chain again (C3 R4 Task 7, AG8: a ticket's chain after the auth epoch moved):
    `chain` is the principal2 of every link (origin first, the audience last), `agents` one entry per link: the
    link's gateway state `{"status", "max_depth"}` when it is a registered agent, None otherwise (always None for the
    origin). -> `{"allowed", "reason", "chain_failed", "depth", "effective", "hop"}` (`hop`: the link the decided hop
    calls). Never raises: any error is the closed answer with its code as the reason."""
    def closed(code: str) -> dict:
        return {"allowed": False, "reason": code, "chain_failed": None, "depth": 0, "effective": None, "hop": None}

    if not _A2A_SUPPORTED:
        return closed(UNSUPPORTED_CORE)
    if not isinstance(chain, (list, tuple)) or not isinstance(agents, (list, tuple)):
        return closed("invalid_request")
    out = _ask7(snap, "chain_decide", list(chain), workspace=workspace, agents=list(agents))
    if not out.get("ok"):
        return closed(str(out.get("error", "invalid_request")))
    depth, hop = out.get("depth"), out.get("hop")
    return {"allowed": out.get("allowed") is True, "reason": out.get("reason"), "chain_failed": out.get("chain_failed"),
            "depth": depth if isinstance(depth, int) else 0, "effective": out.get("effective"),
            "hop": hop if isinstance(hop, int) else None}


def namespace_read_for(snap: Any, agent: Any, workspace: str, namespace: str) -> dict:
    """May the `agent` principal (a principal2 dict of kind `agent`) `read` `namespace` in `workspace` (AG25: the
    target of a governed handoff package must read the package's source namespace)? Asset grants never count.
    -> `{"allowed", "reason", "effective", "chain_failed"}`; any error is a denial with its code as the reason."""
    out = _ask7(snap, "namespace_read_for", agent, workspace=workspace, scope=namespace)
    if not out.get("ok"):
        return {"allowed": False, "reason": str(out.get("error", "invalid_request")), "effective": None,
                "chain_failed": None}
    return {"allowed": out.get("allowed") is True, "reason": out.get("reason"), "effective": out.get("effective"),
            "chain_failed": out.get("chain_failed")}


# --- contract 8: the prompt registry ------------------------------------------------------------------------------------

#: The contract version of the prompt registry ops (`prompt_version`, `prompt_label`, `prompt_rollback`,
#: `prompt_resolve`, `prompt_render`). The logic is Rust (`cc_catalog::prompts`); callers send them through
#: `_core.catalog_handle` with `"v": PROMPT_CONTRACT`.
PROMPT_CONTRACT = 8


def _prompt_handshake() -> bool:
    """Whether the loaded core answers PROMPT_CONTRACT. Under CC_CORE_STRICT=1 a core that does not raises ImportError
    (like the other probes); otherwise a loud warning is logged and the prompt registry is refused
    (`core_supports_prompts()` is False: the routes answer 503 and a gateway request that opts in to a prompt is
    refused 503 `prompt_registry_unavailable`), the rest of the catalog is unaffected."""
    try:
        ok = PROMPT_CONTRACT in {int(v) for v in _core.catalog_contracts()}
    except Exception:  # noqa: BLE001 - a core without the symbol, or an odd answer, does not speak the contract
        ok = False
    if not ok:
        msg = (f"context_compiler._core does not answer catalog contract {PROMPT_CONTRACT}: the prompt registry is "
               f"unavailable; rebuild it: cd python && python dev_build_core.py")
        if _strict():
            raise ImportError(msg + " [CC_CORE_STRICT=1]")
        logger.warning(msg)
    return ok


_PROMPTS_SUPPORTED = _prompt_handshake()


def core_supports_prompts() -> bool:
    """Whether the loaded core answers the prompt registry contract (checked once at import)."""
    return _PROMPTS_SUPPORTED
