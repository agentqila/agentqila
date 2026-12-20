"""The dashboard's door to the Rust access decision (`cc-catalog` `decide`): no rule lives here.

A route names a registered action id (access.ROUTE_PERMISSIONS values); whether a role may do it is answered by the
core (`_core.catalog_decide`), which also owns the action registry. This module only carries JSON across the binding,
and caches the answer per (role, action): both sets are small and closed, and the core is a pure function of them.
"""
from __future__ import annotations

import json
from functools import lru_cache
from typing import Any, Optional

from context_compiler import _core


def decide(subject: dict, action: str, *, resource: Optional[dict] = None, context: Optional[dict] = None,
           nodes: Optional[list] = None, op: str = "decide") -> dict:
    """The core's answer to `{op, subject, action, resource, context, nodes}` (`ok`, `allowed`, `reason`, `stages`...).
    A failure of the binding is a denial, never an exception."""
    request: dict[str, Any] = {"op": op, "subject": subject, "action": action}
    if resource is not None:
        request["resource"] = resource
    if context is not None:
        request["context"] = context
    if nodes is not None:
        request["nodes"] = nodes
    try:
        out = json.loads(_core.catalog_decide(json.dumps(request)))
    except Exception:  # noqa: BLE001 - fail closed
        return {"ok": False, "allowed": False, "reason": "engine_error", "stages": []}
    if out.get("ok") is not True:
        return {"ok": False, "allowed": False, "reason": out.get("error", "engine_error"), "stages": []}
    return out


@lru_cache(maxsize=2048)
def allowed(role: str, action: str) -> bool:
    """May an account with dashboard role `role` do `action` (the role ceiling; scopes are decided by the handlers)?"""
    return decide({"role": role}, action).get("allowed") is True


def org_admin(role: str) -> bool:
    """Is `role` an organization admin: it holds the Manage ceiling (`users`, held by admin only)? The core decides."""
    return allowed(role, "users")


@lru_cache(maxsize=256)
def permissions_for(role: str) -> frozenset:
    """Every registered action id the role holds (`effective_permissions` of the core, on the dashboard surface)."""
    out = decide({"role": role}, "", op="effective_permissions")
    return frozenset(out.get("permissions", ())) if out.get("ok") else frozenset()


def effective_permissions(subject: dict, *, resource: Optional[dict] = None, context: Optional[dict] = None,
                          nodes: Optional[list] = None) -> list:
    """The action ids `subject` may do, at `resource` (a node) or on the dashboard surface. The list the UI draws from."""
    out = decide(subject, "", resource=resource, context=context, nodes=nodes, op="effective_permissions")
    return list(out.get("permissions", ())) if out.get("ok") else []


@lru_cache(maxsize=1)
def registry() -> tuple:
    """The core's action registry: dicts `{id, kind, need, roles, tier, open, summary}`."""
    out = decide({}, "", op="actions")
    return tuple(out.get("actions", ())) if out.get("ok") else ()


def registered(action: str) -> bool:
    return any(a["id"] == action for a in registry())


def label(action: str) -> str:
    """The name a refusal message uses for `action` (the historic coarse permission); the id itself when unregistered."""
    for a in registry():
        if a["id"] == action:
            return a["label"]
    return action
