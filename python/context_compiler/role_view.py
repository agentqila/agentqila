"""The role view of a signed-in person (role-based views, phase P2 and P5): the door to the Rust `view_resolve` and
`view_gate` ops (`cc-catalog` `view`). Nothing is decided here. This module loads the FACTS the core takes (the org role,
the delegated scopes, the custom-role assignments with their stored definitions, the workspace-admin fact, the role to
preview), carries the JSON across the binding and hands the answer back.

Where it is used:

- `GET /api/me/view` (`role_view_api`): the experience profile, navigation and landing, for the person or, under a
  preview, for the previewed role.
- `dashboard.scope.ScopeGuard`: for a *restricted* view (a non-admin who holds a custom role, flag on) or an honoured
  preview, the route's action must be one the view holds (403 `capability_required` + the capability id), a totals-only
  view is treated as aggregate-only (403 `aggregate_only`, same list as a private workspace) and writes under a preview
  are refused (403 `preview_read_only`). A view that is not restricted is never consulted: today's behaviour.
- `widgets_api`: a widget's metric needs its capability.

The flag `CC_ROLE_VIEWS` (instance setting, default off) gates ALL of it. With it off nothing here runs on a request
and `/api/me/view` answers the presets' view (today's navigation). Access control is the same either way: this only ever
narrows on top of the org-role ceiling and the scope guard.

Preview header, `X-CC-Preview-Role: <role id | preset id>[;<node id>]`, read on any request of a holder of `roles.manage`
(the core says who); anyone else's is ignored and audited (`role_denied`). A preview start is audited once (`role_preview`).
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any, Callable, Optional

from context_compiler import _core, catalog

logger = logging.getLogger("context_compiler.role_view")

FLAG = "CC_ROLE_VIEWS"
PREVIEW_HEADER = "x-cc-preview-role"
EPOCH_HEADER = "X-CC-Epoch"
_REF = re.compile(r"^(crole_[0-9a-f]{16}|[a-z][a-z_]{1,31})$")
_NODE = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
#: a preview that has been quiet this long (seconds) is a new start for the audit trail
PREVIEW_QUIET_S = 300.0
#: a refused preview header is audited at most once per (person, role) in this window (seconds)
DENIED_WINDOW_S = 60.0
EPOCH_TTL_S = 2.0


class PreviewRefused(Exception):
    """A preview header the request cannot be answered with: `status` and a fixed `code`."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status, self.code = status, code


def enabled() -> bool:
    """Whether `CC_ROLE_VIEWS` is on (the instance setting; the environment only supplies its default)."""
    from context_compiler import instance_settings
    try:
        return bool(instance_settings.flag_on(FLAG))
    except Exception:  # noqa: BLE001 - an unreadable setting is off
        return False


def _call(request: dict) -> dict:
    """The core's answer, whole (`ok` false carries `error`). A binding failure is a refusal, never an exception."""
    try:
        return json.loads(_core.catalog_effective_access(json.dumps(request)))
    except Exception as e:  # noqa: BLE001 - fail closed
        logger.warning("role view core failed: %s", type(e).__name__)
        return {"ok": False, "error": "engine_error"}


def parse_preview(raw: str) -> tuple:
    """`(role ref, node)` of a preview header value; PreviewRefused(400) when malformed."""
    ref, _, node = (raw or "").strip().partition(";")
    ref, node = ref.strip(), node.strip()
    if not _REF.match(ref) or (node and not _NODE.match(node)):
        raise PreviewRefused(400, "invalid_preview_role")
    return ref, node


def _department_of(conn: Any, workspace: str) -> str:
    try:
        row = conn.execute("SELECT department_id FROM cc_workspace_departments WHERE workspace_id = %s",
                           (workspace,)).fetchone()
        return str(row[0]) if row and row[0] else ""
    except Exception as e:  # noqa: BLE001 - no department: the assignment on it simply does not apply
        logger.warning("role view department unreadable: %s", type(e).__name__)
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return ""


def _request(conn: Any, principal: dict, workspace: str, ws_admin: Callable[[str], bool]) -> dict:
    """The core's `view_resolve` request for `principal` working in `workspace` (the facts, no decisions)."""
    from context_compiler import custom_role_access, delegation
    sub = str(principal.get("sub") or "")
    scopes = delegation.delegated_scopes(conn, sub)
    admin_of = [workspace] if workspace and ws_admin(workspace) else []
    on = enabled()
    return {
        "op": "view_resolve", "org_role": str(principal.get("role") or ""), "role_views": on,
        "scopes": {**scopes, "workspace_admin": admin_of},
        "scope": {"org": catalog.ORG_DEFAULT, "workspace": workspace, "department": _department_of(conn, workspace) if workspace else ""},
        "custom": custom_role_access.view_assignments_for(conn, principal) if on else [],
    }


def _preview_spec(conn: Any, ref: str, node: str) -> dict:
    """The `preview` field for role `ref` (a preset id, or a custom role of this organization)."""
    spec: dict = {"node": node}
    if ref.startswith("crole_"):
        from context_compiler import custom_role_store as store
        role = store.get_role(conn, catalog.ORG_DEFAULT, ref)
        if role is None:  # another organization's role is not found either
            raise PreviewRefused(404, "preview_role_not_found")
        spec["custom"] = {"id": role["id"], "name": role["name"], "capabilities": role["capabilities"],
                          "legacy_actions": role["legacy_actions"], "profile": role["profile"]}
    else:
        spec["preset"] = ref
    return spec


def resolve(conn: Any, principal: dict, workspace: str, ws_admin: Callable[[str], bool], *,
            preview: Optional[str] = None) -> dict:
    """The person's view (the core's `view_resolve`), or the previewed role's when `preview` (a header value) names one
    and the person holds `roles.manage`. Adds `preview` (`null`, or `{role, name, honoured, ...}`) and `epoch`. Raises
    PreviewRefused for a malformed or unknown preview role, RuntimeError when the core cannot answer."""
    req = _request(conn, principal, workspace, ws_admin)
    out = _call(req)
    if out.get("ok") is not True:
        raise RuntimeError("the role view could not be resolved: " + str(out.get("error")))
    if preview and req["role_views"]:
        ref, node = parse_preview(preview)
        if "roles.manage" in (out.get("capabilities") or []):
            got = _call({**req, "preview": _preview_spec(conn, ref, node)})
            if got.get("error") == "unknown_preview_role":
                raise PreviewRefused(404, "preview_role_not_found")
            if got.get("ok") is not True:
                raise RuntimeError("the role view could not be resolved: " + str(got.get("error")))
            out = got
        else:
            out = {**out, "preview": {"role": ref, "honoured": False, "reason": "roles_manage_required"}}
    out.pop("ok", None)
    out["role_views"] = req["role_views"]
    out["sub"] = str(principal.get("sub") or "")
    out["workspace"] = workspace
    out["epoch"] = _epoch(conn)
    return out


def preview_honoured(view: Optional[dict]) -> bool:
    return bool(view) and bool((view.get("preview") or {}).get("honoured"))


def gate(view: dict, *, method: str, route: str, action: str = "", metric: str = "") -> dict:
    """`{allowed, reason?, capability?}`: whether the view reaches this route or widget metric (the core's `view_gate`;
    `capability` is the id a refusal names, `""` when no capability gives it). An engine failure is a refusal."""
    out = _call({"op": "view_gate", "method": method.upper(), "route": route, "action": action, "metric": metric,
                 "restricted": bool(view.get("restricted")), "preview": preview_honoured(view),
                 "capabilities": view.get("capabilities") or [], "actions": view.get("actions") or []})
    if out.get("ok") is not True:
        return {"allowed": False, "reason": "capability_required", "capability": ""}
    return out


def refusal_body(g: dict) -> dict:
    """The one body a view refusal answers with: `{error}` (+ `capability` for `capability_required`)."""
    reason = str(g.get("reason") or "capability_required")
    return {"error": reason, "capability": str(g.get("capability") or "")} if reason == "capability_required" else {"error": reason}


# --- epoch -----------------------------------------------------------------------------------------------------------

_epoch_lock = threading.Lock()
_epoch_seen: dict = {"v": None, "t": 0.0}


def _epoch(conn: Any) -> Optional[int]:
    """`cc_auth_meta.epoch` as this connection sees it (None before the workspace tables exist); refreshes the cache."""
    from context_compiler import workspace_store
    try:
        tx = getattr(conn, "transaction", None)
        if callable(tx):
            with tx():
                v = workspace_store.current_epoch(conn)
        else:
            v = workspace_store.current_epoch(conn)
    except Exception:  # noqa: BLE001
        return None
    with _epoch_lock:
        _epoch_seen.update(v=v, t=time.monotonic())
    return v


def epoch_fresh() -> Optional[int]:
    """The cached epoch while it is younger than EPOCH_TTL_S, else None (the caller refreshes with `epoch_of`)."""
    with _epoch_lock:
        if _epoch_seen["v"] is not None and time.monotonic() - _epoch_seen["t"] < EPOCH_TTL_S:
            return _epoch_seen["v"]
    return None


def epoch_of(db: Any) -> Optional[int]:
    """The auth epoch for the `X-CC-Epoch` header: cached for EPOCH_TTL_S, else one read. None when unreadable."""
    hit = epoch_fresh()
    if hit is not None:
        return hit
    try:
        with db._pool.connection() as conn:
            v = _epoch(conn)
            conn.rollback()
            return v
    except Exception:  # noqa: BLE001
        return None


def forget_epoch() -> None:
    with _epoch_lock:
        _epoch_seen.update(v=None, t=0.0)


# --- audit of previews -----------------------------------------------------------------------------------------------

_audit_lock = threading.Lock()
_last_preview: dict = {}
_last_denied: dict = {}
_MAX_KEYS = 2048


def _bound(d: dict) -> None:
    if len(d) >= _MAX_KEYS:
        d.clear()


def preview_start(actor: str, ref: str, *, clock: Callable[[], float] = time.monotonic) -> bool:
    """True when this request starts a preview (none by this person for this role in the last PREVIEW_QUIET_S): the
    caller writes `role_preview` once. Every request of a running preview keeps it running."""
    now, key = clock(), (actor, ref)
    with _audit_lock:
        last = _last_preview.get(key)
        _bound(_last_preview)
        _last_preview[key] = now
    return last is None or now - last > PREVIEW_QUIET_S


def denied_due(actor: str, ref: str, *, clock: Callable[[], float] = time.monotonic) -> bool:
    """True when a refused preview header is to be audited now (once per person and role per DENIED_WINDOW_S)."""
    now, key = clock(), (actor, ref)
    with _audit_lock:
        last = _last_denied.get(key)
        if last is not None and now - last < DENIED_WINDOW_S:
            return False
        _bound(_last_denied)
        _last_denied[key] = now
    return True


def reset_audit_state() -> None:
    with _audit_lock:
        _last_preview.clear()
        _last_denied.clear()
