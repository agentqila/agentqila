"""Registry authorisation: who may submit, approve, revoke and manage rules for registrations (slice 8, part B).

A thin wrapper. Every decision is made by the Rust policy engine (`cc_catalog::registry`, through
`_core.catalog_registry`); this module builds the request from facts the host read and returns the answer. Nothing here
decides.

Identity-mapping rule: the actor's organization, role and groups come only from the authenticated session and the
server's own stores (`actor_for`), never from a request body, a header or a query. A caller cannot claim to be an
approver or to belong to another organization by sending it.

Fail closed: a core that does not carry `catalog_registry` (or answers a different action list) makes every call
answer `unsupported_core`; an engine error or an unreadable answer is `engine_error`; both are denials. Under
`CC_CORE_STRICT=1` an old core raises ImportError at import, like `catalog._handshake`.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol

from context_compiler import _core

logger = logging.getLogger("context_compiler.registry_authz")

VERSION = 1
SUBMIT, APPROVE, REVOKE, MANAGE_RULES = ("registry.submit", "registry.approve", "registry.revoke", "registry.manage_rules")
APPROVE_CROSS_ORG = "registry.approve_cross_org"
ACTIONS = (SUBMIT, APPROVE, REVOKE, MANAGE_RULES)
ENVIRONMENTS = ("dev", "staging", "prod")
ORG_DEFAULT = "org_default"

_DENY_UNSUPPORTED = {"allowed": False, "reason": "unsupported_core"}
_DENY_ENGINE = {"allowed": False, "reason": "engine_error"}


def _handshake() -> bool:
    """Whether the loaded core answers the registry actions we expect."""
    try:
        r = json.loads(_core.catalog_registry(json.dumps({"v": VERSION, "op": "actions"})))
        ok = r.get("ok") is True and tuple(r.get("actions") or ()) == ACTIONS and r.get("cross_org") == APPROVE_CROSS_ORG
    except Exception:  # noqa: BLE001 - a core without the symbol does not speak the contract
        ok = False
    if not ok:
        msg = ("context_compiler._core does not answer the registry authorisation contract: registry decisions will deny "
               "(unsupported_core); rebuild it: cd python && python dev_build_core.py")
        if os.environ.get("CC_CORE_STRICT", "").strip() == "1":
            raise ImportError(msg + " [CC_CORE_STRICT=1]")
        logger.error(msg)
    return ok


_SUPPORTED = _handshake()


def core_supports_registry() -> bool:
    return _SUPPORTED


@dataclass
class RegistryFacts:
    """What the Rust engine reads besides the actor: the hierarchy, the registry grants (holder, action, scope, effect,
    environments), the org admins and the group memberships."""
    nodes: list = field(default_factory=list)
    grants: list = field(default_factory=list)
    admins: list = field(default_factory=list)
    memberships: list = field(default_factory=list)
    asset_namespaces: dict = field(default_factory=dict)  # asset id -> namespace id


class FactsProvider(Protocol):
    """Where the host reads registry facts and session facts. The default reads the catalog tables (`DbFacts`); tests and
    embedders pass a `StaticFacts`."""

    def facts(self) -> RegistryFacts: ...

    def actor_extras(self, sub: str) -> dict:
        """`{"org": ..., "groups": [...]}` of a signed-in principal, from the server's own stores."""
        ...


class StaticFacts:
    """A fixed set of facts (tests, demos)."""

    def __init__(self, facts: Optional[RegistryFacts] = None, extras: Optional[dict] = None):
        self._facts = facts or RegistryFacts()
        self._extras = extras or {}

    def facts(self) -> RegistryFacts:
        return self._facts

    def actor_extras(self, sub: str) -> dict:
        return dict(self._extras.get(sub, {}))


class DbFacts:
    """Facts from the catalog tables of the dashboard database. Until slice 9 adds the registry grant tables there are
    no registry grants: only org admins hold the registry actions (the honest default)."""

    def __init__(self, get_db: Any):
        self._get_db = get_db

    def _conn(self):
        db = self._get_db()
        if db is None or not hasattr(db, "_pool"):
            raise RuntimeError("no database")
        return db._pool.connection()

    def facts(self) -> RegistryFacts:
        from context_compiler import catalog_store
        with self._conn() as conn:
            try:
                _, nodes = catalog_store.read_nodes(conn)
                assets = catalog_store.read_assets(conn, nodes)
            finally:
                conn.rollback()
        return RegistryFacts(nodes=nodes, asset_namespaces={a["id"]: a["namespace"] for a in assets})

    def actor_extras(self, sub: str) -> dict:
        from context_compiler import workspace_store
        with self._conn() as conn:
            try:
                f = workspace_store.principal_facts(conn, sub)
            finally:
                conn.rollback()
        if not f or f.get("status") != "active" or f.get("kind") != "user":
            return {"org": ORG_DEFAULT, "groups": []}
        # principals have no organization of their own yet: they are the default organization's
        return {"org": ORG_DEFAULT, "groups": [g for g in (f.get("groups") or ()) if isinstance(g, str)]}


def actor_for(user: Any, extras: Optional[dict] = None, environment: Optional[str] = None) -> dict:
    """The actor of a request: `user` is the authenticated principal (`request.state.user`), `extras` what the server's
    stores say about it. Nothing here is read from a request body."""
    u = user if isinstance(user, dict) else {}
    x = extras or {}
    a = {"sub": str(u.get("sub") or ""), "role": str(u.get("role") or ""), "org": str(x.get("org") or ORG_DEFAULT),
         "groups": [g for g in (x.get("groups") or ()) if isinstance(g, str)]}
    if environment:
        a["environment"] = environment
    return a


def _call(req: dict) -> dict:
    if not _SUPPORTED:
        return dict(_DENY_UNSUPPORTED, ok=False)
    try:
        out = json.loads(_core.catalog_registry(json.dumps({"v": VERSION, **req})))
    except Exception:  # noqa: BLE001 - never raise into a route: an unreadable answer is a denial
        return dict(_DENY_ENGINE, ok=False)
    if not isinstance(out, dict) or out.get("ok") is not True:
        err = out.get("error") if isinstance(out, dict) else None
        return dict(_DENY_ENGINE, ok=False, error=err, reason=err if isinstance(err, str) and err else "engine_error")
    return out


def _base(facts: RegistryFacts, mode: str) -> dict:
    return {"mode": mode, "nodes": facts.nodes, "grants": facts.grants}


def _may(action: str, actor: dict, scope: str, facts: RegistryFacts, environment: Optional[str], mode: str) -> dict:
    req = {**_base(facts, mode), "op": "may", "action": action, "actor": actor, "scope": scope}
    ns = facts.asset_namespaces.get(scope)
    if ns:
        req["asset_namespace"] = ns
    if environment:
        req["environment"] = environment
    out = _call(req)
    if out.get("ok") is False:
        return {"allowed": False, "reason": out.get("reason") or out.get("error") or "engine_error", "action": action}
    return {k: out.get(k) for k in ("allowed", "reason", "source_scope", "via", "action")}


def may_submit(actor: dict, scope: str, facts: RegistryFacts, environment: Optional[str] = None, mode: str = "shared") -> dict:
    return _may(SUBMIT, actor, scope, facts, environment, mode)


def may_approve(actor: dict, scope: str, facts: RegistryFacts, environment: Optional[str] = None, mode: str = "shared") -> dict:
    return _may(APPROVE, actor, scope, facts, environment, mode)


def may_revoke(actor: dict, scope: str, facts: RegistryFacts, environment: Optional[str] = None, mode: str = "shared") -> dict:
    return _may(REVOKE, actor, scope, facts, environment, mode)


def may_manage_rules(actor: dict, scope: str, facts: RegistryFacts, environment: Optional[str] = None, mode: str = "shared") -> dict:
    return _may(MANAGE_RULES, actor, scope, facts, environment, mode)


def may_approve_cross_org(keys: list, facts: RegistryFacts, environment: Optional[str] = None, mode: str = "shared") -> dict:
    """`keys`: `[{"org", "scope", "actor"}]`, one per organization. Allowed only when both organizations have a distinct
    approver; `missing` names the organizations whose key is absent."""
    out = _call({**_base(facts, mode), "op": "may_cross_org", "keys": keys, **({"environment": environment} if environment else {})})
    if out.get("ok") is False:
        return {"allowed": False, "reason": out.get("reason") or "engine_error", "action": APPROVE_CROSS_ORG, "missing": [], "keys": []}
    return {k: out.get(k) for k in ("allowed", "reason", "action", "missing", "keys")}


def approver_candidates(scope: str, facts: RegistryFacts, environment: Optional[str] = None, mode: str = "shared") -> dict:
    """Who holds `registry.approve` at `scope`, narrowest level first (`levels`), plus `groups`, `principals`, `admins`,
    `group_members` and `default_level`: the facts the approvals engine's approver groups are built from. On any
    failure: nobody (an empty list is never an approver)."""
    req = {**_base(facts, mode), "op": "approver_candidates", "scope": scope, "admins": facts.admins,
           "memberships": facts.memberships}
    ns = facts.asset_namespaces.get(scope)
    if ns:
        req["asset_namespace"] = ns
    if environment:
        req["environment"] = environment
    out = _call(req)
    if out.get("ok") is False:
        return {"org": "", "levels": [], "groups": [], "principals": [], "admins": [], "group_members": {},
                "default_level": None, "error": out.get("error") or out.get("reason") or "engine_error"}
    out.pop("ok", None)
    return out
