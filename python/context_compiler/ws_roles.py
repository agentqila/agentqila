"""Workspace roles and lifecycle rules (access plan, phase B): carries the facts to the Rust deciders
(`cc_catalog::ws_roles`, through `_core.catalog_effective_access`) and returns their answers. No rule lives here.

Every function returns the core's answer dict, or raises RuntimeError when the core cannot answer (the caller refuses;
a failed decision is never an allow)."""
from __future__ import annotations

import json
from typing import Any, Optional

from context_compiler import _core


def _call(request: dict) -> dict:
    try:
        out = json.loads(_core.catalog_effective_access(json.dumps(request)))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("the access core could not answer") from e
    if out.get("ok") is not True:
        raise RuntimeError("the access core refused the request: " + str(out.get("error")))
    return out


def role_set(org_role: Optional[str], ws_role: str) -> dict:
    """`{allowed, ws_role (normalized), cap, reason?, capped_to?}`: may a person with `org_role` (None: a group or a
    service principal, uncapped) hold `ws_role`."""
    return _call({"op": "ws_role_set", "org_role": org_role, "ws_role": ws_role})


def member_change(admins: list, target: str, new_role: Optional[str]) -> dict:
    """`{allowed, reason?}`: removing (`new_role` None) or changing `target`, given the ids that hold an admin row."""
    return _call({"op": "ws_member_change", "admins": list(admins), "target": target, "new_role": new_role})


def transfer(admins: list, actor: str, actor_org_role: Optional[str], target: str,
             target_org_role: Optional[str]) -> dict:
    """`{allowed, reason?, promote, demote}`: who becomes admin and who gives the role up."""
    return _call({"op": "ws_transfer", "admins": list(admins), "actor": actor, "actor_org_role": actor_org_role,
                  "target": target, "target_org_role": target_org_role})


def delete_check(workspace: str, name: str, status: str, confirm: Any, blockers: dict) -> dict:
    """`{allowed, reason?}`: archived, not the default, the typed name, no applications or delegations."""
    return _call({"op": "ws_delete_check", "workspace": workspace, "name": name, "status": status,
                  "confirm": confirm if isinstance(confirm, str) else "",
                  "applications": int(blockers.get("applications", 0)),
                  "delegations": int(blockers.get("delegations", 0))})


def members_view(admins: list, members: list) -> dict:
    """`{members: [{principal, ws_role, effective_role, capped, cap, options, locked}]}` for `[{principal, org_role,
    ws_role}]`."""
    return _call({"op": "ws_members_view", "admins": list(admins), "members": members})
