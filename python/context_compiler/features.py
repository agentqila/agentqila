"""Account > Features: the switchboard view. The catalog (what each switch does, costs, and which setting or page owns
it) and the plain-language environment notes are Rust (`_core.feature_catalog`, `_core.feature_env_note`); editable
values, validation, env lock and audit are `instance_settings` and its routes. This module only merges them."""
from __future__ import annotations

import json
from typing import Any, Iterable, Mapping, Optional

from context_compiler import _core


def view(instance_items: list, env: Mapping[str, str], shared: bool,
         linked: Optional[Mapping[str, Mapping[str, Any]]] = None) -> dict:
    """{"features": [...]} in catalog order. `instance_items` is `instance_settings.view(...)["items"]`; `linked` maps a
    feature id to {"state": "on"|"off"|None, "detail": str|None} for switches owned by another page."""
    by_name = {i["name"]: i for i in instance_items}
    linked = linked or {}
    out = []
    for f in _core.feature_catalog():
        row = {k: f[k] for k in ("id", "group", "title", "on", "off", "cost", "link", "shared_only")}
        row["available"] = shared or not f["shared_only"]
        item = by_name.get(f["setting"]) if f["setting"] else None
        if item is not None:
            env_set = bool((env.get(item["name"]) or "").strip())
            row.update({"editable": True, "setting": item, "state": item["value"], "source": item["source"],
                        "locked": item["locked"], "applies": item["applies"], "pending_restart": item["pending_restart"],
                        "env_var": item["name"], "env_role": item["env_role"], "env_set": env_set,
                        "env_note": _core.feature_env_note(item["name"], item["locked"]),
                        "changed_by": item["updated_by"], "changed_at": item["updated_at"]})
        else:
            lk = linked.get(f["id"]) or {}
            row.update({"editable": False, "setting": None, "state": lk.get("state") if row["available"] else None,
                        "detail": lk.get("detail") if row["available"] else "Needs a shared (hosted) install.",
                        "source": None, "locked": False, "applies": None, "pending_restart": False, "env_var": None,
                        "env_role": None, "env_set": False, "env_note": None, "changed_by": None, "changed_at": None})
        out.append(row)
    return {"features": out}


# ---- the Feature Map (cc-policy::features, Rust). Everything below only gathers inputs and calls the core. ----

def feature_map() -> dict:
    """The table: {"editions", "nav_keys", "features": [row, ...]} (Rust `feature_map_json`)."""
    return json.loads(_core.feature_map_json())


def state_input(shared: bool, env: Optional[Mapping[str, str]] = None, settings: Optional[Iterable[str]] = None,
                linked: Optional[Mapping[str, Mapping[str, Any]]] = None, permissions: Optional[Iterable[str]] = None,
                edition: str = "community") -> dict:
    """The input of `feature_state`: the resolved value of each registry setting named in `settings` (default: all of
    them), the on/off state link-only rows read from their own page, and the caller's permissions (None: not asked)."""
    from context_compiler import instance_settings as iset
    names = list(settings) if settings is not None else list(iset.defs())
    out: dict = {"edition": edition, "enforce_edition": False, "shared": bool(shared),
                 "settings": {n: iset.effective(n, env) for n in names},
                 "linked": {k: v["state"] for k, v in (linked or {}).items() if v.get("state") in ("on", "off")}}
    if permissions is not None:
        out["permissions"] = sorted(permissions)
    return out


def states(inp: Mapping[str, Any], feature_id: Optional[str] = None) -> list:
    """`feature_state` for every row (or one) as a list of {id, edition, available, enabled, allowed, reason}."""
    return json.loads(_core.feature_state_json(json.dumps(dict(inp)), feature_id))["states"]


def explain(feature_id: str, inp: Mapping[str, Any]) -> dict:
    return json.loads(_core.feature_explain_json(feature_id, json.dumps(dict(inp))))


def flag_on(feature_id: str, shared: bool = False, env: Optional[Mapping[str, str]] = None) -> bool:
    """The value a dashboard flag has always had (the row's own setting, nothing else), decided by the Rust Feature Map:
    only the row's flag setting is passed, so a kill switch or a policy never changes a flag the UI already shows."""
    row = next((r for r in feature_map()["features"] if r["id"] == feature_id), None)
    if row is None or not row.get("flag"):
        return False
    st = states(state_input(shared, env, [row["flag"][0]]), feature_id)
    return bool(st and st[0]["enabled"])


# ---- admin switches (cc-policy::feature_control, Rust): the plan, the per-row controls, separation of duties ----

def state_input_with(shared: bool, env: Optional[Mapping[str, str]] = None, scope_off: Optional[Mapping[str, str]] = None,
                     linked: Optional[Mapping[str, Mapping[str, Any]]] = None, permissions: Optional[Iterable[str]] = None,
                     override_at: Optional[Mapping[str, str]] = None) -> dict:
    """`state_input` plus the admin narrowings in force (`scope_off`: feature id -> highest level that switched it off) and how far
    down the organization lets each feature be overridden (`override_at`: feature id -> `department` | `workspace`)."""
    inp = state_input(shared, env, None, linked, permissions)
    inp["scope_off"] = dict(scope_off or {})
    inp["override_at"] = dict(override_at or {})
    return inp


def plan(feature_id: str, desired: str, scope: str, state: Mapping[str, Any], env: Optional[Mapping[str, str]] = None,
         kill: bool = False) -> dict:
    """`feature_plan`: what switching `feature_id` to `desired` ("on"/"off") at `scope` ("instance"/"org"/"workspace") would do:
    {ok, blocks, cascades, writes, risky, needs_approval, ...}. Rust decides; nothing is written."""
    req = {"id": feature_id, "desired": desired, "scope": scope, "kill": bool(kill), "state": dict(state),
           "env": {k: v for k, v in (env or {}).items() if k.startswith("CC_")}}
    return json.loads(_core.feature_plan_json(json.dumps(req)))


def controls(state: Mapping[str, Any], env: Optional[Mapping[str, str]] = None) -> dict:
    """How each row is switched here, by id: {kind, scopes, locked, locked_by, kill, kill_setting, owner_link, narrowed_by}."""
    req = {"state": dict(state), "env": {k: v for k, v in (env or {}).items() if k.startswith("CC_")}}
    return {c["id"]: c for c in json.loads(_core.feature_controls_json(json.dumps(req)))["controls"]}


def approval(needs_approval: bool, shared: bool, requester: str, approver: Optional[str] = None,
             solo_optin: bool = False, active_admins: int = 0) -> dict:
    """Separation of duties for a risky switch: {allowed, code, marker}."""
    return json.loads(_core.feature_approval_json(json.dumps({
        "needs_approval": needs_approval, "shared": shared, "requester": requester, "approver": approver,
        "solo_optin": solo_optin, "active_admins": active_admins})))
