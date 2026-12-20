"""Capability governance rollout modes (plan G1, spec 2026-11-08 section 6.5).

A thin wrapper: every decision is made in Rust (`cc_catalog::governance`, through `_core.catalog_governance`). This
module only builds requests from facts the host read from its own store and returns the answer.

Identity rule: the caller's environment comes from the credential row (cc_workspace_tokens.environment) or, without
one, the principal row (cc_principals.environment). No function here takes request headers or a body: a caller cannot
claim an environment by sending one.

Fail closed: a core without `catalog_governance`, an engine error or an unreadable answer is refused
(`unsupported_core` / `engine_error`) in every mode, `legacy` included.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from typing import Any, Optional, Sequence

from context_compiler import _core

logger = logging.getLogger("context_compiler.governance")

VERSION = 1
_lock = threading.Lock()
_status: dict = {"mode": None, "warning": None, "migrated": None, "dropped_labels": 0}
_logged: set = set()


def _reset_status() -> None:
    """Tests only."""
    with _lock:
        _status.update(mode=None, warning=None, migrated=None, dropped_labels=0)
        _logged.clear()


def _once(key: str, msg: str, *args: Any) -> None:
    with _lock:
        if key in _logged:
            return
        _logged.add(key)
    logger.warning(msg, *args)


def status() -> dict:
    """`{mode, warning, migrated, dropped_labels}` as of the last policy snapshot build (for /__cc_status)."""
    with _lock:
        return dict(_status)
MODES = ("legacy", "observe", "enforce")
_DENY = {"allowed": False, "reason": "engine_error", "would_deny": None}


def _call(req: dict) -> Optional[dict]:
    fn = getattr(_core, "catalog_governance", None)
    if fn is None:
        return None
    try:
        out = json.loads(fn(json.dumps({"v": VERSION, **req})))
    except Exception:  # noqa: BLE001 - an unreadable answer is a denial
        return {"ok": False, "error": "engine_error"}
    return out if isinstance(out, dict) else {"ok": False, "error": "engine_error"}


def resolve_mode(install_mode: str, value: Optional[str] = None) -> tuple[str, Optional[str]]:
    """(mode, warning) for `CC_GOVERNANCE_MODE` (read from the environment when `value` is None). A core that cannot
    answer resolves to `enforce`."""
    if value is None:
        value = os.environ.get("CC_GOVERNANCE_MODE")
    out = _call({"op": "mode", "value": value, "install": install_mode})
    if not out or out.get("ok") is not True:
        return "enforce", "unsupported_core" if out is None else str(out.get("error"))
    return out["mode"], out.get("warning")


def snapshot_table(conn: Any, install_mode: str) -> Optional[dict]:
    """The governance table to build a policy snapshot with, or None (decide exactly as before G1): None in `legacy`,
    on a core without G1, or before the G1 migration ran (catalog_store.read_governance)."""
    from context_compiler import catalog_store
    mode, warning = resolve_mode(install_mode)
    with _lock:
        _status.update(mode=mode, warning=warning)
    if warning:
        _once("warn:" + str(warning), "CC_GOVERNANCE_MODE=%r is not legacy/observe/enforce: running %s (%s)",
              os.environ.get("CC_GOVERNANCE_MODE"), mode, warning)
    if mode == "legacy" or getattr(_core, "catalog_governance", None) is None:
        with _lock:
            _status["migrated"] = None
        return None
    table = catalog_store.read_governance(conn, mode)
    with _lock:
        _status["migrated"] = table is not None
    if table is None:
        _once("unmigrated", "capability governance is %s but the database is not migrated "
              "(catalog_store.apply_governance_migration): deciding as before G1", mode)
    return table


def check(snapshot: Any, assets: Sequence[str], chain: Sequence[str], credential: Optional[str] = None) -> dict:
    """`{"on", "allowed", "reason", "would_deny"}` for one use governed by `assets` (asset ids; [] unregistered) by
    `chain` (principal ids, origin first), from the snapshot's own governance facts (`CatalogSnapshot.
    governance_decide`). `on` False (allowed, nothing to record) for a snapshot without governance or a core
    without G1."""
    fn = getattr(snapshot, "governance_decide", None)
    if fn is None:
        return {"on": False, "allowed": True, "reason": None, "would_deny": None}
    try:
        out = json.loads(fn(json.dumps([a for a in assets if isinstance(a, str)]),
                            json.dumps([c for c in chain if isinstance(c, str)]), credential))
    except Exception:  # noqa: BLE001 - an engine error refuses
        return {"on": True, "allowed": False, "reason": "engine_error", "would_deny": None}
    if not isinstance(out, dict):
        return {"on": True, "allowed": False, "reason": "engine_error", "would_deny": None}
    return out


def edit(current: dict, change: dict) -> dict:
    """Rust's answer to one governance edit (`{"allowed", "reason"?, "changes": [{"field", "old", "new"}]}`);
    `current` is catalog_store.asset_governance's row, `change` the request body's edit fields plus `reason`. Unknown
    fields are refused by the core (`invalid_request`)."""
    out = _call({"op": "edit", "current": current, "edit": change})
    if out is None:
        return {"allowed": False, "reason": "unsupported_core", "changes": []}
    if out.get("ok") is not True:
        return {"allowed": False, "reason": str(out.get("error") or "engine_error"), "changes": []}
    return out


def bind(candidates: Sequence[str], chosen: str, reason: str) -> dict:
    """Rust's answer to binding a duplicated name to `chosen` among `candidates` (G2): `{"allowed", "reason"}`."""
    out = _call({"op": "bind", "candidates": list(candidates), "chosen": chosen, "reason": reason})
    if out is None:
        return {"allowed": False, "reason": "unsupported_core"}
    if out.get("ok") is not True:
        return {"allowed": False, "reason": str(out.get("error") or "engine_error")}
    return out


def listed(visibility: Optional[str], can_manage: bool) -> bool:
    """Whether discovery lists an asset (Rust `discoverable`): hidden only to managers. Fails closed to not listed."""
    out = _call({"op": "discover", "visibility": visibility or "listed", "can_manage": bool(can_manage)})
    return bool(out and out.get("ok") is True and out.get("listed") is True)


def caller_environment(credential_env: Optional[str], principal_env: Optional[str]) -> Optional[str]:
    """The caller's environment from the store rows: the credential's label, else the principal's; None = unknown."""
    out = _call({"op": "caller_environment", "credential": credential_env, "principal": principal_env})
    if not out or out.get("ok") is not True:
        return None  # unknown: refused for restricted assets in enforce
    return out.get("environment")


def decide(mode: str, status: Optional[str], asset_environment: Optional[str],
           chain_environments: Sequence[Optional[str]]) -> dict:
    """{"allowed", "reason", "would_deny"} for one use. `status` None = unregistered; `asset_environment` None = unset,
    "*" = unrestricted; `chain_environments` one entry per chain link, origin first (None = unknown)."""
    out = _call({"op": "decide", "mode": mode, "status": status, "asset_environment": asset_environment,
                 "chain": list(chain_environments)})
    if out is None:
        return {"allowed": False, "reason": "unsupported_core", "would_deny": None}
    if out.get("ok") is not True:
        return dict(_DENY, reason=str(out.get("error") or "engine_error"))
    return {"allowed": out["allowed"] is True, "reason": out.get("reason"), "would_deny": out.get("would_deny")}
