"""The admin Users view, one answer for the page (access plan, consolidated users). Registered by dashboard/server.py;
every route is in ROUTE_PERMISSIONS (`users`: admin only) and ROUTE_SCOPES (ORG).

- `GET /api/admin/users`: every local account and the non-person principals (service principals, agents) in one list,
  `{users: [{id, name, kind, role, source, managed, active, last_sign_in, mfa, credentials, reaches, created_at}],
  summary, instance, truncated}`. `kind` is person | service | agent; `source` is local | sso | scim | group-mapped (or the
  principal's own source); `reaches` is the number of namespaces the account reaches (the catalog's decision for its role
  and grants; null when it is not computed: shared mode, no database, a non-person). Both install modes.
- `GET /api/admin/users/{username}/access` (local mode): for every node of the catalog tree the level and its source for
  that account, exactly as `GET /api/catalog/nodes/{id}/people` labels it (Rust's `effective` on the account's role and
  grants), plus the credentials the account holds. Shared mode answers 404 (use `/api/account/users/{id}/access`).
- `GET /api/admin/users/{username}/history` (local mode): audit rows about the account (role changes, password resets,
  deactivation, MFA resets) and, separately flagged, rows it wrote, newest first, over a bounded window.

Nothing here decides policy: levels are `catalog.effective`, role facts are the user store's. Reads only; a secret, a hash
or a token prefix is never in an answer. Errors are fixed messages (driver text can carry the DSN)."""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import catalog
from context_compiler import catalog_store as store
from context_compiler.dashboard import permissions
from context_compiler.catalog_api import _bad, _ok

logger = logging.getLogger("context_compiler.admin_users")

MAX_USERS = 500
HISTORY_LIMIT = 50
HISTORY_DAYS = 400
USERNAME = re.compile(r"^[A-Za-z0-9_.@:-]{1,255}$")
ROUTES = (("GET", "/api/admin/users"), ("GET", "/api/admin/users/{username}/access"),
          ("GET", "/api/admin/users/{username}/history"))
KIND_OF = {"user": "person", "service_principal": "service", "agent": "agent"}
#: audit actions about an account: its creation and changes, a password or MFA reset (the strict row comes first)
ABOUT = ("user_create", "user_update", "user_delete", "user_password_reset", "mfa_reset", "mfa_enrolled")
SAFE_FIELDS = ("role", "active")


def _iso(v: Any) -> Optional[str]:
    return v.isoformat() if v is not None and hasattr(v, "isoformat") else None


def _epoch_iso(v: Any) -> Optional[str]:
    """An account's `last_login` / `created_at` (epoch seconds) as ISO; None when it never happened."""
    from datetime import datetime, timezone
    if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
        return datetime.fromtimestamp(float(v), tz=timezone.utc).isoformat()
    return None


def _optional(conn: Any, fn: Callable[[], Any], default: Any) -> Any:
    """Run an optional read in a savepoint: a table that does not exist yet leaves the caller's transaction usable."""
    try:
        with conn.transaction():
            return fn()
    except Exception as e:  # noqa: BLE001 - the page still answers; the type name only
        logger.info("optional read skipped: %s", type(e).__name__)
        return default


# --- the list ---------------------------------------------------------------------------------------------------------

def source_of(managed: bool, sso: bool, principal_source: str) -> str:
    """Where the account comes from: group-mapped (the IdP decides the role), sso (made by sign-in), the principal's own
    source (scim, ...) or local."""
    if managed:
        return "group-mapped"
    if sso:
        return principal_source if principal_source and principal_source != "local" else "sso"
    return principal_source or "local"


def account_row(u: dict, *, managed: bool, sso: bool, principal_source: str, name: str, last_login: Optional[str],
                credentials: int, reaches: Optional[int]) -> dict:
    return {"id": u["username"], "name": name or u["username"], "kind": "person", "role": str(u.get("role") or ""),
            "source": source_of(managed, sso, principal_source), "managed": managed, "active": bool(u.get("active")),
            "last_sign_in": last_login, "mfa": bool(u.get("mfa")), "credentials": credentials, "reaches": reaches,
            "created_at": _epoch_iso(u.get("created_at")), "local": True}


def principal_row(p: dict, credentials: int) -> dict:
    return {"id": p["id"], "name": p["name"] or p["id"], "kind": KIND_OF.get(p["kind"], p["kind"]), "role": "",
            "source": p["source"] or "local", "managed": False, "active": p["status"] == "active",
            "last_sign_in": None, "mfa": None, "credentials": credentials, "reaches": None,
            "created_at": p.get("created_at"), "local": False}


def summarize(rows: list) -> dict:
    """The strip on top of the page, over the people (service accounts and agents are counted apart)."""
    people = [r for r in rows if r["kind"] == "person"]
    local = [r for r in people if r["local"]]
    return {"total": len(rows), "people": len(people), "service": len(rows) - len(people),
            "active": sum(1 for r in people if r["active"]), "disabled": sum(1 for r in people if not r["active"]),
            "admins": sum(1 for r in people if permissions.org_admin(r["role"]) and r["active"]),
            "without_mfa": sum(1 for r in local if r["active"] and not r["mfa"]),
            "never_signed_in": sum(1 for r in local if not r["last_sign_in"]),
            "local_managed": sum(1 for r in people if not r["managed"] and r["source"] == "local"),
            "idp_managed": sum(1 for r in people if r["managed"] or r["source"] != "local")}


def _reaches(snap: Any, who: dict, active: bool) -> int:
    """Namespaces the principal reaches: the nodes of Rust's tree for it that carry a privilege."""
    if not active:
        return 0
    return sum(1 for n in catalog.tree(snap, who) if n.get("kind") == "namespace" and n.get("privilege"))


def grants_of(conn: Any, names: list) -> dict:
    out: dict = {}
    for principal, scope, privilege in conn.execute(
            "SELECT principal, scope_id, privilege FROM cc_catalog_grants WHERE principal = ANY(%s) ORDER BY scope_id",
            (names,)).fetchall():
        out.setdefault(principal, []).append({"scope": scope, "privilege": privilege})
    return out


def credential_counts(conn: Any, ids: list) -> dict:
    """`{id: n}`: live workspace tokens and gateway keys held by each id plus the service credentials it created or is."""
    out: dict = {}
    for pid, n in _optional(conn, lambda: conn.execute(
            "SELECT principal_id, COUNT(*) FROM cc_workspace_tokens WHERE principal_id = ANY(%s) AND revoked_at IS NULL "
            "AND kind <> 'sp_access' GROUP BY principal_id", (ids,)).fetchall(), []):
        out[pid] = out.get(pid, 0) + int(n)
    for pid, n in _optional(conn, lambda: conn.execute(
            "SELECT created_by, COUNT(*) FROM cc_service_credentials WHERE created_by = ANY(%s) AND revoked_at IS NULL "
            "GROUP BY created_by", (ids,)).fetchall(), []):
        out[pid] = out.get(pid, 0) + int(n)
    for pid, n in _optional(conn, lambda: conn.execute(
            "SELECT principal_id, COUNT(*) FROM cc_service_credentials WHERE principal_id = ANY(%s) "
            "AND revoked_at IS NULL GROUP BY principal_id", (ids,)).fetchall(), []):
        out[pid] = out.get(pid, 0) + int(n)
    return out


def last_logins(conn: Any) -> dict:
    """`{username: iso}` of the newest recorded sign-in per account: the user store keeps the last sign-in in memory only,
    so a restart forgets it; the audit log does not (bounded by the (action, timestamp) index)."""
    rows = _optional(conn, lambda: conn.execute(
        "SELECT actor, MAX(timestamp) FROM cc_audit_log WHERE action = 'login' "
        "AND timestamp >= NOW() - make_interval(days => %s) GROUP BY actor", (HISTORY_DAYS,)).fetchall(), [])
    return {a: _iso(t) for a, t in rows if a}


def instance_keys() -> dict:
    """Whether the instance-wide keys are configured (never their values): the dashboard API key and the push token."""
    return {"api_key": bool(os.environ.get("CC_DASHBOARD_API_KEY", "")), "push_token": bool(os.environ.get("CC_DASHBOARD_PUSH_TOKEN", ""))}


def list_rows(conn: Any, accounts: list, *, snap: Any = None) -> dict:
    """The page's list from the user store's `accounts` and the database (`conn`; None: the store alone)."""
    names = [a["username"] for a in accounts]
    principals: dict = {}
    sso: set = set()
    managed: dict = {}
    extra: list = []
    idp: list = []
    counts: dict = {}
    seen: dict = {}
    grants: dict = {}
    if conn is not None:
        rows = _optional(conn, lambda: conn.execute(
            "SELECT principal_id, kind, display_name, source, status, created_at FROM cc_principals "
            "WHERE kind <> 'group' ORDER BY principal_id LIMIT %s", (MAX_USERS * 4,)).fetchall(), [])
        for pid, kind, dn, src, status, created in rows:
            p = {"id": pid, "kind": kind, "name": dn or pid, "source": src or "local", "status": status,
                 "created_at": _iso(created)}
            if kind == "user" and pid in names:
                principals[pid] = p
            elif kind != "user":
                extra.append(p)
            else:  # a person the identity provider made: no local account
                idp.append(p)
        sso = _optional(conn, lambda: {r[0] for r in conn.execute(
            "SELECT username FROM cc_sso_accounts WHERE username = ANY(%s) AND principal_id = username", (names,)).fetchall()}, set())
        from context_compiler import access_view
        managed = _optional(conn, lambda: access_view.org_roles(
            conn, names + [p["id"] for p in idp], {a["username"]: a for a in accounts}), {})
        counts = credential_counts(conn, names + [p["id"] for p in extra + idp])
        seen = last_logins(conn)
        if snap is not None:
            grants = _optional(conn, lambda: grants_of(conn, names), {})
    out = []
    for a in accounts:
        n = a["username"]
        m = bool((managed.get(n) or {}).get("managed"))
        role = (managed.get(n) or {}).get("role") if m else a.get("role")
        who = catalog.principal(n, str(role or a.get("role") or ""), grants.get(n, ())) if snap is not None else None
        reach = _reaches(snap, who, bool(a.get("active"))) if who is not None else None
        stamp = _epoch_iso(a.get("last_login")) or seen.get(n)
        if a.get("last_login") and seen.get(n):
            stamp = max(stamp, seen[n])
        out.append(account_row({**a, "role": role}, managed=m, sso=n in sso,
                               principal_source=(principals.get(n) or {}).get("source", ""),
                               name=(principals.get(n) or {}).get("name", ""), last_login=stamp,
                               credentials=counts.get(n, 0), reaches=reach))
    for p in idp:
        m = managed.get(p["id"]) or {}
        out.append({**principal_row(p, counts.get(p["id"], 0)), "kind": "person", "role": str(m.get("role") or ""),
                    "managed": bool(m.get("managed")), "source": "group-mapped" if m.get("managed") else p["source"]})
    out.extend(principal_row(p, counts.get(p["id"], 0)) for p in extra)
    truncated = len(out) > MAX_USERS
    out = out[:MAX_USERS]
    return {"users": out, "summary": summarize(out), "instance": instance_keys(), "truncated": truncated}


# --- one account's access ---------------------------------------------------------------------------------------------

def _kind_of(node_id: str) -> str:
    """The hierarchy rows carry no kind; the id prefix says it (org_, cat_, ns_)."""
    return {"org": "org", "cat": "catalog", "ns": "namespace"}.get(node_id.split("_", 1)[0], "")


def level_rows(snap: Any, nodes: list, who: dict, *, active: bool, role: str) -> list:
    """Every node with the level and source Rust's `effective` gives `who`, labelled as the people route labels it:
    `[{id, kind, name, parent, level, source, capped}]`; level `none` for a node the account does not reach."""
    names = {n["id"]: n.get("name") or n["id"] for n in nodes}
    out = []
    for n in nodes:
        level, source, capped = "none", "", False
        if not active:
            source = "Account disabled"
        else:
            eff = catalog.effective(snap, who, n["id"])
            if eff and eff.get("privilege"):
                level, capped = eff["privilege"], bool(eff.get("capped"))
                src = eff.get("source") or {}
                if src.get("kind") == "grant":
                    source = "Granted here" if src.get("on") == n["id"] else f"Inherited from {names.get(src.get('on'), src.get('on'))}"
                else:  # local_mode or role_admin: the account's organization role
                    source = f"Org role {role}"
        out.append({"id": n["id"], "kind": n.get("kind") or _kind_of(n["id"]), "name": names[n["id"]], "parent": n.get("parent") or "",
                    "level": level, "source": source, "capped": capped})
    return out


def local_credentials(conn: Any, user: str) -> list:
    """The keys the account holds or owns, from whatever the database holds (workspace tokens, gateway keys, service
    credentials); `[]` before those tables exist. Never a secret, a hash or a token prefix."""
    from context_compiler import access_view
    return _optional(conn, lambda: access_view.credentials(conn, user), [])


def history_rows(conn: Any, user: str, limit: int = HISTORY_LIMIT) -> dict:
    """Audit rows about `user` (its resource) or by it (its actor), newest first, in the last HISTORY_DAYS days. The
    detail keeps only role and active."""
    from context_compiler.access_report import HISTORY_ACTIONS, parse_detail
    actions = sorted(set(HISTORY_ACTIONS) | set(ABOUT))
    rows = conn.execute(
        "SELECT id, timestamp, action, resource_id, actor, detail FROM cc_audit_log WHERE action = ANY(%s) "
        "AND timestamp >= NOW() - make_interval(days => %s) AND (resource_id = %s OR actor = %s) "
        "ORDER BY timestamp DESC, id DESC LIMIT %s", (actions, HISTORY_DAYS, user, user, limit + 1)).fetchall()
    out = []
    for rid, ts, action, resource, actor, detail in rows[:limit]:
        d = {k: v for k, v in parse_detail(detail or "").items() if k in SAFE_FIELDS}
        about = resource == user
        out.append({"id": rid, "when": _iso(ts), "actor": actor or "unknown", "action": action,
                    "stage": "requested" if action in ("user_password_reset",) else "done",
                    "direction": "about" if about else "by", "subject": resource or "", "detail": d})
    return {"rows": out, "limit": limit, "truncated": len(rows) > limit, "window_days": HISTORY_DAYS}


# --- routes -----------------------------------------------------------------------------------------------------------

def register_routes(app: Any, get_db: Callable[[], Any]) -> None:
    def mode() -> str:
        return getattr(app.state, "install_mode", "local")

    def cache() -> Any:
        c = getattr(app.state, "catalog_cache", None)
        if c is None or c.mode != mode():
            c = app.state.catalog_cache = store.SnapshotCache(mode())
        return c

    def accounts() -> list:
        return list(app.state.users.list_users())

    def with_conn(fn: Callable[[Any], Any]):
        """(fn(conn), None) or (None, error response); (fn(None), None) without a database when `fn` takes None."""
        db = get_db()
        if db is None or getattr(db, "_pool", None) is None:
            return fn(None), None
        try:
            with db._pool.connection() as conn:
                try:
                    return fn(conn), None
                finally:
                    conn.rollback()
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("admin users read failed: %s", type(e).__name__)
            return None, _bad(503, "users read failed")

    def list_answer(conn: Any) -> dict:
        snap = None
        if conn is not None and mode() != "shared":  # shared mode: the page asks the access answer per row, lazily
            try:
                snap = cache().get(conn)
            except Exception as e:  # noqa: BLE001 - the list still answers without reach counts
                logger.warning("catalog snapshot unavailable: %s", type(e).__name__)
        return list_rows(conn, accounts(), snap=snap)

    @app.get("/api/admin/users")
    async def admin_users_list():
        out, err = await run_in_threadpool(with_conn, list_answer)
        return err or _ok(out)

    def access_answer(username: str):
        acct = next((a for a in accounts() if a["username"] == username), None)
        if acct is None:
            return None

        def run(conn: Any) -> dict:
            snap = cache().get(conn)
            _version, nodes = store.read_nodes(conn)
            who = catalog.principal(username, str(acct["role"]), store.grants_for(conn, username))
            rows = level_rows(snap, nodes, who, active=bool(acct["active"]), role=str(acct["role"]))
            reached = [r for r in rows if r["level"] != "none"]
            return {"user": username, "kind": "person", "mode": mode(),
                    "org_role": {"role": str(acct["role"]), "source": "local account", "managed": False},
                    "status": "active" if acct["active"] else "disabled", "nodes": rows,
                    "reaches": sum(1 for r in reached if r["kind"] == "namespace"),
                    "credentials": local_credentials(conn, username), "instance": instance_keys(),
                    "mfa": bool(acct.get("mfa"))}
        return run

    @app.get("/api/admin/users/{username}/access")
    async def admin_user_access(username: str):
        if mode() == "shared":
            return _bad(404, "not found")
        if not USERNAME.match(username):
            return _bad(404, "no such user")
        run = access_answer(username)
        if run is None:
            return _bad(404, "no such user")
        db = get_db()
        if db is None or getattr(db, "_pool", None) is None:
            return _bad(503, "No database")
        out, err = await run_in_threadpool(with_conn, run)
        return err or _ok(out)

    @app.get("/api/admin/users/{username}/history")
    async def admin_user_history(username: str):
        if mode() == "shared":
            return _bad(404, "not found")
        if not USERNAME.match(username):
            return _bad(404, "no such user")
        if not any(a["username"] == username for a in accounts()):
            return _bad(404, "no such user")
        db = get_db()
        if db is None or getattr(db, "_pool", None) is None:
            return _bad(503, "No database")
        out, err = await run_in_threadpool(with_conn, lambda conn: history_rows(conn, username))
        return err or _ok(out)
