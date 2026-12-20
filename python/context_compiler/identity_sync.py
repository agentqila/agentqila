"""Automatic identity: reading the directory (Microsoft Graph), asking the Rust core for the plan, applying it.

Decisions are Rust's (`cc-identity::dirsync`: who is in scope, nesting, mappings, ceilings, the safety cap, the plan);
this module does I/O only: HTTP to the provider through an injectable client (tests pass a recorded stub; the default is
the pinned, redirect-free client of the connector framework), secret references (`env:CC_ENTRA_...` / `file:`, never a
value in a row, a log or a response), the plan call, and the row writes of an apply in ONE transaction with its audit
row. Nothing is ever written to the directory. Spec: docs/superpowers/specs/2026-11-23-automatic-identity.md."""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Callable, Optional
from urllib.parse import quote, urlencode

from context_compiler import catalog, idp, idp_store
from context_compiler import identity_sync_store as st
from context_compiler import workspace_store as ws

logger = logging.getLogger("context_compiler.identity_sync")

PROVIDER = "entra"
GRAPH = "https://graph.microsoft.com/v1.0"
LOGIN = "https://login.microsoftonline.com"
HTTP_TIMEOUT_S = 20.0
MAX_REQUESTS = 3000
MAX_ROWS = 250_000
MAX_RETRIES = 4
MAX_WAIT_S = 30.0
DEADLINE_S = 600.0
LOCK_KEY = 7270011
SELECT_MEMBER = "id,userPrincipalName,mail,displayName,accountEnabled,appId"
ROLE_ORDER = {"viewer": 0, "operator": 1, "admin": 2}
DELEGATED = {"admin": "department_admin", "viewer": "auditor"}


class SyncFailure(Exception):
    """A sync that writes nothing. The message is a code, never a secret or a URL."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# --- HTTP ------------------------------------------------------------------------------------------------------------

def default_http(method: str, url: str, headers: Optional[dict] = None, body: Optional[bytes] = None,
                 timeout: float = HTTP_TIMEOUT_S) -> tuple:
    """`(status, body)` through the connector framework's client: no redirects, address pinned after the outbound check."""
    from context_compiler.connector_sync import urllib_http
    return urllib_http(method, url, headers, body, timeout)


class GraphClient:
    """Microsoft Graph with client credentials. `http(method, url, headers, body, timeout)` returns `(status, body)` or
    `(status, body, headers)`; `sleep` and `clock` are injectable. Every URL (token and Graph, next links included) must
    be https on the provider's own two hosts (decided by the core) or the call is refused before it is made."""

    def __init__(self, http: Callable, tenant: str, client_id: str, secret: str, *, sleep: Callable = time.sleep,
                 clock: Callable = time.monotonic, deadline_s: float = DEADLINE_S):
        self.http, self.tenant, self.client_id, self._secret = http, tenant, client_id, secret
        self.sleep, self.clock = sleep, clock
        self.deadline = clock() + deadline_s
        self.requests = 0
        self.rows = 0
        self._token: Optional[str] = None

    def _send(self, method: str, url: str, headers: dict, body: Optional[bytes] = None) -> tuple:
        if not idp.dirsync_url_allowed(PROVIDER, url):
            raise SyncFailure("host_not_allowed")
        for attempt in range(MAX_RETRIES + 1):
            if self.clock() > self.deadline:
                raise SyncFailure("timeout")
            if self.requests >= MAX_REQUESTS:
                raise SyncFailure("too_large")
            self.requests += 1
            try:
                res = self.http(method, url, headers, body, max(1.0, min(HTTP_TIMEOUT_S, self.deadline - self.clock())))
            except TimeoutError:
                raise SyncFailure("timeout") from None
            except Exception:  # noqa: BLE001 - the client's text can name the URL; only the code leaves
                raise SyncFailure("network") from None
            if not isinstance(res, tuple) or len(res) < 2 or not isinstance(res[0], int) \
                    or not isinstance(res[1], (bytes, bytearray)):
                raise SyncFailure("network")
            status, raw = res[0], bytes(res[1])
            hdrs = {str(k).lower(): v for k, v in (res[2] if len(res) > 2 and isinstance(res[2], dict) else {}).items()}
            if status in (429, 503, 504) and attempt < MAX_RETRIES:
                try:
                    wait = float(hdrs.get("retry-after", 2 ** attempt))
                except (TypeError, ValueError):
                    wait = float(2 ** attempt)
                self.sleep(max(0.0, min(wait, MAX_WAIT_S)))
                continue
            if status in (429, 503, 504):
                raise SyncFailure("throttled")
            return status, raw
        raise SyncFailure("throttled")  # pragma: no cover - the loop returns or raises

    @staticmethod
    def _json(raw: bytes) -> dict:
        try:
            out = json.loads(raw)
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise SyncFailure("malformed") from None
        if not isinstance(out, dict):
            raise SyncFailure("malformed")
        return out

    def token(self) -> str:
        if self._token:
            return self._token
        if not self._secret:
            raise SyncFailure("secret_unavailable")
        body = urlencode({"grant_type": "client_credentials", "client_id": self.client_id, "client_secret": self._secret,
                          "scope": "https://graph.microsoft.com/.default"}).encode()
        status, raw = self._send("POST", f"{LOGIN}/{quote(self.tenant, safe='')}/oauth2/v2.0/token",
                                 {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}, body)
        if status in (400, 401, 403):
            raise SyncFailure("auth_failed")
        if status != 200:
            raise SyncFailure(f"token_http_{status}")
        tok = self._json(raw).get("access_token")
        if not isinstance(tok, str) or not tok or len(tok) > 16384 or re.search(r"[\x00-\x1f\x7f\s]", tok):
            raise SyncFailure("malformed")
        self._token = tok
        return tok

    def get(self, url: str) -> dict:
        status, raw = self._send("GET", url, {"Authorization": "Bearer " + self.token(), "Accept": "application/json",
                                              "ConsistencyLevel": "eventual"})
        if status == 401:
            self._token = None
            raise SyncFailure("auth_failed")
        if status == 403:
            raise SyncFailure("insufficient_permissions")
        if status == 404:
            raise SyncFailure("not_found")
        if status != 200:
            raise SyncFailure(f"graph_http_{status}")
        return self._json(raw)

    def pages(self, url: str) -> list:
        """Every `value` item of a paged collection (follows `@odata.nextLink`; the link is checked like any URL)."""
        out: list = []
        while url:
            page = self.get(url)
            value = page.get("value")
            if not isinstance(value, list):
                raise SyncFailure("malformed")
            self.rows += len(value)
            if self.rows > MAX_ROWS:
                raise SyncFailure("too_large")
            out.extend(v for v in value if isinstance(v, dict))
            nxt = page.get("@odata.nextLink")
            url = nxt if isinstance(nxt, str) else ""
        return out


def resolve_secret(ref: Any) -> Optional[str]:
    return idp_store.read_secret_ref(ref, st.SECRET_ENV_PREFIX, st.SECRETS_DIR_ENV)


def client_for(cfg: dict, http: Optional[Callable] = None, **kw: Any) -> GraphClient:
    if not st.configured(cfg):
        raise SyncFailure("not_configured")
    secret = resolve_secret(cfg["client_secret_ref"])
    if not secret:
        raise SyncFailure("secret_unavailable")
    return GraphClient(http or default_http, cfg["tenant_id"], cfg["client_id"], secret, **kw)


# --- reading the directory -------------------------------------------------------------------------------------------

def _graph(what: str, items: list) -> dict:
    out = idp.dirsync_graph(what, items)
    if out is None:
        raise SyncFailure("engine_error")
    return out


def read_directory(client: GraphClient, cfg: dict, mapped_groups: list) -> dict:
    """The snapshot the core plans from. Scope `mapped`: only the mapped groups and their transitive members are read.
    Scope `all`: every user, service principal and group (and every group's members)."""
    users: dict = {}
    sps: dict = {}
    groups: dict = {}
    sel = "$select=id,displayName&$top=999"
    if cfg["scope"] == "all":
        for it in _graph("users", client.pages(f"{GRAPH}/users?$select=id,userPrincipalName,mail,displayName,accountEnabled&$top=999"))["items"]:
            users[it["id"]] = it
        for it in _graph("service_principals", client.pages(f"{GRAPH}/servicePrincipals?$select=id,appId,displayName,accountEnabled&$top=999"))["items"]:
            sps[it["id"]] = it
        names = {g["id"]: g["display_name"] for g in _graph("groups", client.pages(f"{GRAPH}/groups?{sel}"))["items"]}
    else:
        names = {}
        for gid in sorted(set(mapped_groups)):
            try:
                one = client.get(f"{GRAPH}/groups/{quote(gid, safe='')}?$select=id,displayName")
            except SyncFailure as f:
                if f.code == "not_found":
                    continue  # the core notes a mapping whose group is gone
                raise
            got = _graph("groups", [one])["items"]
            if got:
                names[got[0]["id"]] = got[0]["display_name"]
    for gid, name in sorted(names.items()):
        page = _graph("members", client.pages(f"{GRAPH}/groups/{quote(gid, safe='')}/transitiveMembers?$select={SELECT_MEMBER}&$top=999"))
        for it in page["user_items"]:
            users.setdefault(it["id"], it)
        for it in page["sp_items"]:
            sps.setdefault(it["id"], it)
        groups[gid] = {"id": gid, "display_name": name,
                       "members": sorted(set(page["users"]) | set(page["service_principals"]) | set(page["groups"]))}
    return {"users": list(users.values()), "service_principals": list(sps.values()), "groups": list(groups.values())}


def list_groups(client: GraphClient, query: str = "", limit: int = 200) -> list:
    """Directory groups for the mapping picker (`[{id, display_name}]`, filtered by name here, capped)."""
    items = _graph("groups", client.pages(f"{GRAPH}/groups?$select=id,displayName&$top=999"))["items"]
    q = query.strip().lower()
    items = [g for g in items if not q or q in g["display_name"].lower() or q == g["id"].lower()]
    return sorted(items, key=lambda g: (g["display_name"].lower(), g["id"]))[:max(1, min(limit, 500))]


def test_connection(cfg: dict, http: Optional[Callable] = None, **kw: Any) -> dict:
    """Step by step: secret, token, users read, groups read. `{"ok", "steps": [{"step", "ok", "error"?}]}`. Reads one row each."""
    steps: list = []

    def step(name: str, fn: Callable) -> bool:
        try:
            fn()
            steps.append({"step": name, "ok": True})
            return True
        except SyncFailure as f:
            steps.append({"step": name, "ok": False, "error": f.code})
            return False

    holder: dict = {}
    if not step("configuration", lambda: (_ for _ in ()).throw(SyncFailure("not_configured")) if not st.configured(cfg) else None):
        return {"ok": False, "steps": steps}
    if not step("secret", lambda: holder.update(client=client_for(cfg, http, **kw))):
        return {"ok": False, "steps": steps}
    c: GraphClient = holder["client"]
    ok = step("token", c.token)
    ok = ok and step("read users", lambda: c.get(f"{GRAPH}/users?$top=1&$select=id"))
    ok = ok and step("read groups", lambda: c.get(f"{GRAPH}/groups?$top=1&$select=id"))
    return {"ok": bool(ok), "steps": steps}


# --- local state -----------------------------------------------------------------------------------------------------

def source_name(conn: Any) -> str:
    """The `source` the principals carry: the SSO provider's name when one is configured (so a sign-in and a sync find
    the same person), else `entra`."""
    try:
        name = idp_store.get_settings(conn).get("provider_name") or ""
    except Exception:  # noqa: BLE001 - tables not ready: the default
        name = ""
    return (name or PROVIDER)[:16]


def load_local(conn: Any, source: str, org: str = catalog.ORG_DEFAULT) -> dict:
    ids = []
    for pid, ext, kind, status, display, uname, email, owned in conn.execute(
            """SELECT p.principal_id, p.external_id, p.kind, p.status, p.display_name, a.user_name, a.email,
                      (o.principal_id IS NOT NULL) FROM cc_principals p
               LEFT JOIN cc_idp_user_attrs a ON a.principal_id = p.principal_id
               LEFT JOIN cc_identity_sync_owned o ON o.principal_id = p.principal_id
               WHERE p.source = %s AND p.external_id IS NOT NULL AND p.kind IN ('user', 'service_principal')
               ORDER BY p.principal_id""", (source,)).fetchall():
        ids.append({"external_id": ext, "principal_id": pid, "kind": kind, "active": status == "active",
                    "sync_managed": bool(owned), "user_name": uname or "", "display_name": display or "",
                    "email": email})
    by_pid = {i["principal_id"]: i["external_id"] for i in ids}
    groups = []
    for pid, ext, display, owned in conn.execute(
            """SELECT p.principal_id, p.external_id, p.display_name, (o.principal_id IS NOT NULL) FROM cc_principals p
               LEFT JOIN cc_identity_sync_owned o ON o.principal_id = p.principal_id
               WHERE p.source = %s AND p.external_id IS NOT NULL AND p.kind = 'group' ORDER BY p.principal_id""",
            (source,)).fetchall():
        members = [by_pid[m] for (m,) in conn.execute(
            "SELECT member_id FROM cc_group_members WHERE group_id = %s ORDER BY member_id", (pid,)).fetchall()
            if m in by_pid]
        groups.append({"external_id": ext, "principal_id": pid, "sync_managed": bool(owned),
                       "display_name": display or "", "members": members})
    grants = [{"external_id": by_pid[p], "level": lv, "target": t, "role": r} for p, lv, t, r in conn.execute(
        "SELECT principal_id, level, target_id, role FROM cc_identity_sync_grants WHERE org_id = %s "
        "ORDER BY principal_id, level, target_id", (org,)).fetchall() if p in by_pid]
    return {"identities": ids, "groups": groups, "grants": grants}


# --- applying a plan -------------------------------------------------------------------------------------------------

def _audit_row(conn: Any, action: str, resource: str, actor: str, detail: str) -> None:
    who = (actor or "system")[:255]
    from context_compiler import audit_chain
    audit_chain.append(conn, action=action[:50], resource_id=resource[:255], user_agent="identity-sync", detail=detail[:1000], actor=who)


def _unique_group_name(conn: Any, name: str, ext: str, except_id: Optional[str] = None) -> str:
    base = (name or ext)[:100] or ext[:100]
    if not ws._group_name_taken(conn, base, except_id):
        return base
    return f"{base} ({ext[:8]})"[:128]


def _new_service_principal(conn: Any, source: str, ext: str, name: str, active: bool) -> str:
    pid = "sp_" + (re.sub(r"[^a-z0-9]", "", ext.lower())[:20] or ws._new_id("x")[:12])
    got = conn.execute(
        """INSERT INTO cc_principals (principal_id, kind, display_name, source, external_id, status, created_by)
           VALUES (%s, 'service_principal', %s, %s, %s, %s, 'autosync') ON CONFLICT DO NOTHING RETURNING principal_id""",
        (pid, (name or ext)[:128], source, ext, "active" if active else "disabled")).fetchone()
    if got is None:
        row = conn.execute("SELECT principal_id FROM cc_principals WHERE source = %s AND external_id = %s",
                           (source, ext)).fetchone()
        if row is None:
            raise ws.WorkspaceWriteError("a principal for this identity could not be created")
        return row[0]
    return got[0]


def _own(conn: Any, pid: str, org: str, adopted: bool = False) -> None:
    conn.execute("INSERT INTO cc_identity_sync_owned (principal_id, org_id, adopted) VALUES (%s, %s, %s) "
                 "ON CONFLICT (principal_id) DO NOTHING", (pid, org, adopted))


def apply_plan(conn: Any, plan: dict, source: str, org: str, actor: str, *, taken: Optional[Callable] = None) -> dict:
    """Write one plan in the caller's transaction (the caller holds the lock, commits and waits for the replicas).
    Returns `{"counts", "deactivated": [pid], "roles": {pid: org role}, "issues": [..]}`; `issues` are lines the apply
    could not honour (a hand-made grant in the way, a target gone): they are reported, not failures."""
    from context_compiler import delegation_store
    ext_pid: dict = {r[0]: r[1] for r in conn.execute(
        "SELECT external_id, principal_id FROM cc_principals WHERE source = %s AND external_id IS NOT NULL", (source,))}
    issues: list = []
    deactivated: list = []
    touched: set = set()
    withdrawn = False
    ident, grp, grants = plan["identities"], plan["groups"], plan["grants"]
    for c in ident["create"]:
        if c["kind"] == "service_principal":
            pid = _new_service_principal(conn, source, c["external_id"], c["display_name"] or c["user_name"], True)
        else:
            pid = idp_store.upsert_idp_user(conn, source, c["external_id"], c["user_name"], c["display_name"],
                                            c.get("email"), True, taken=taken)
        ext_pid[c["external_id"]] = pid
        _own(conn, pid, org)
        touched.add(pid)
    for c in ident["adopt"]:
        pid = ext_pid[c["external_id"]]
        _own(conn, pid, org, adopted=True)
        touched.add(pid)
    for c in ident["update"] + ident["reactivate"]:
        pid = ext_pid[c["external_id"]]
        if c["kind"] == "service_principal":
            conn.execute("UPDATE cc_principals SET display_name = %s WHERE principal_id = %s",
                         ((c["display_name"] or c["external_id"])[:128], pid))
            if c in ident["reactivate"]:
                idp_store.set_principal_active(conn, pid, True, actor)
        else:
            idp_store.upsert_idp_user(conn, source, c["external_id"], c["user_name"], c["display_name"],
                                      c.get("email"), True)
        touched.add(pid)
    for c in ident["deactivate"]:
        pid = ext_pid[c["external_id"]]
        if idp_store.set_principal_active(conn, pid, False, actor):  # revokes workspace tokens and withdraws access
            withdrawn = True
        deactivated.append(pid)
        touched.add(pid)

    gid_of: dict = {r[0]: r[1] for r in conn.execute(
        "SELECT external_id, principal_id FROM cc_principals WHERE source = %s AND kind = 'group' "
        "AND external_id IS NOT NULL", (source,))}
    for g in grp["create"]:
        gid = ws._new_id("grp_")
        conn.execute("""INSERT INTO cc_principals (principal_id, kind, display_name, source, external_id, created_by)
                        VALUES (%s, 'group', %s, %s, %s, 'autosync')""",
                     (gid, _unique_group_name(conn, g["display_name"], g["external_id"]), source, g["external_id"]))
        _own(conn, gid, org)
        gid_of[g["external_id"]] = gid
    for g in grp["update"]:
        gid = gid_of[g["external_id"]]
        conn.execute("UPDATE cc_principals SET display_name = %s WHERE principal_id = %s AND kind = 'group'",
                     (_unique_group_name(conn, g["display_name"], g["external_id"], gid), gid))
    for m in grp["members_add"]:
        ws.add_group_member(conn, gid_of[m["group"]], ext_pid[m["member"]], actor)
        touched.add(ext_pid[m["member"]])
    for m in grp["members_remove"]:
        if ws.remove_group_member(conn, gid_of[m["group"]], ext_pid[m["member"]], actor):
            withdrawn = True
        touched.add(ext_pid[m["member"]])
    for g in grp["remove"]:
        idp_store.delete_idp_group(conn, gid_of[g["external_id"]], actor)
        withdrawn = True

    def drop_grant(pid: str, level: str, target: str) -> None:
        nonlocal withdrawn
        row = conn.execute("SELECT delegation_id FROM cc_identity_sync_grants WHERE principal_id = %s AND level = %s "
                           "AND target_id = %s", (pid, level, target)).fetchone()
        if row is None:
            return
        if level == "workspace":
            conn.execute("DELETE FROM cc_workspace_members WHERE workspace_id = %s AND principal_id = %s "
                         "AND added_by LIKE 'autosync:%%'", (target, pid))
        elif level == "department" and row[0]:
            delegation_store.revoke(conn, org, row[0], actor)
        conn.execute("DELETE FROM cc_identity_sync_grants WHERE principal_id = %s AND level = %s AND target_id = %s",
                     (pid, level, target))
        withdrawn = True
        touched.add(pid)

    for g in grants["remove"]:
        drop_grant(ext_pid[g["external_id"]], g["level"], g["target"])
    for g in grants["add"] + grants["change"]:
        pid, level, target, role, via = ext_pid[g["external_id"]], g["level"], g["target"], g["role"], g["via"]
        deleg = None
        if level == "workspace":
            if not ws._workspace_exists(conn, target):
                issues.append({"id": g["external_id"], "reason": "unknown_workspace"})
                continue
            have = conn.execute("SELECT ws_role, added_by FROM cc_workspace_members WHERE workspace_id = %s "
                                "AND principal_id = %s", (target, pid)).fetchone()
            if have is not None and not have[1].startswith("autosync:"):
                issues.append({"id": g["external_id"], "reason": "manual_grant_exists"})
                continue
            if have is None:
                conn.execute("INSERT INTO cc_workspace_members (workspace_id, principal_id, ws_role, added_by) "
                             "VALUES (%s, %s, %s, %s)", (target, pid, role, f"autosync:{via}"[:255]))
            else:
                conn.execute("UPDATE cc_workspace_members SET ws_role = %s, added_by = %s WHERE workspace_id = %s "
                             "AND principal_id = %s", (role, f"autosync:{via}"[:255], target, pid))
                withdrawn = withdrawn or ROLE_ORDER[role] < ROLE_ORDER.get(have[0], 0)
        elif level == "department":
            old = conn.execute("SELECT delegation_id FROM cc_identity_sync_grants WHERE principal_id = %s AND level = "
                               "'department' AND target_id = %s", (pid, target)).fetchone()
            if old and old[0]:
                delegation_store.revoke(conn, org, old[0], actor)
                withdrawn = True
            try:
                made = delegation_store.create(conn, org, {"principal_id": pid, "role": DELEGATED[role],
                                                           "scope_kind": "department", "scope_id": target}, actor, "org_admin")
            except Exception as e:  # noqa: BLE001 - a hand-made delegation in the way, a gone department, an inactive user
                issues.append({"id": g["external_id"], "reason": "delegation_" + type(e).__name__.lower()})
                continue
            deleg = made["delegation_id"]
        conn.execute(
            """INSERT INTO cc_identity_sync_grants (org_id, principal_id, level, target_id, role, via_group, delegation_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (principal_id, level, target_id)
               DO UPDATE SET role = EXCLUDED.role, via_group = EXCLUDED.via_group, delegation_id = EXCLUDED.delegation_id""",
            (org, pid, level, target, role, via, deleg))
        touched.add(pid)
    if touched or withdrawn:
        conn.execute("SELECT cc_bump_version()")
    if withdrawn:
        ws.withdraw(conn)
    roles: dict = {}
    for pid in sorted(touched):
        if pid in deactivated:
            continue
        base = idp_store.recompute_principal(conn, pid)["role"]
        sync = st.sync_org_role(conn, pid, org)
        roles[pid] = max((base, sync), key=lambda r: ROLE_ORDER.get(r or "", -1)) if sync else base
    return {"counts": dict(plan["summary"]), "deactivated": deactivated, "roles": roles, "issues": issues}


def after_commit(users: Any, conn_factory: Any, result: dict, sso_pids: set) -> None:
    """After the commit: the dashboard accounts SSO made follow (a deactivation ends their sessions, a role follows its
    groups); other accounts are never touched. Best effort, never raises."""
    if users is None:
        return
    for pid in result["deactivated"]:
        if pid in sso_pids:
            try:
                if users.get_user(pid) is not None:
                    users.set_active(pid, False)  # ends sessions (token_version)
            except Exception as e:  # noqa: BLE001 - the principal is disabled already: fail closed
                logger.warning("could not deactivate a dashboard account: %s", type(e).__name__)
    idp_store.apply_dashboard_roles(users, {p: r for p, r in result["roles"].items() if p in sso_pids})


# --- one run ---------------------------------------------------------------------------------------------------------

def _settings(cfg: dict, confirm: bool) -> dict:
    return {"scope": cfg["scope"], "ceiling": cfg["ceiling"], "allow_org_admin": cfg["allow_org_admin"],
            "adopt_existing": cfg["adopt_existing"], "max_remove_pct": cfg["max_remove_pct"],
            "max_remove_count": cfg["max_remove_count"], "confirm": bool(confirm)}


def _connection(db: Any):
    from context_compiler.connector_sync import _connection as c
    return c(db)


def _record(db: Any, org: str, **kw: Any) -> Optional[int]:
    try:
        with _connection(db) as (conn, _factory):
            rid = st.record_run(conn, org, **kw)
            conn.commit()
            return rid
    except Exception as e:  # noqa: BLE001 - history is best effort when the database itself is the problem
        logger.warning("identity sync: could not record a run: %s", type(e).__name__)
        return None


def run(db: Any, *, apply: bool, confirm: bool = False, trigger: str = "manual", actor: str = "system",
        http: Optional[Callable] = None, users: Any = None, org: str = catalog.ORG_DEFAULT,
        sleep: Callable = time.sleep, clock: Callable = time.monotonic) -> dict:
    """One sync: read the directory, plan, and (with `apply`) write. Never raises. The answer:
    `{"ok", "applied", "plan"?, "error"?, "run_id"?, "issues"?}`. A refused plan (over the cap, empty directory) is
    `ok: False, applied: False` with the plan so the page can show why."""
    mode = "apply" if apply else "preview"
    started = time.time()
    try:
        with _connection(db) as (conn, _factory):
            cfg = st.get_config(conn, org)
            mappings = st.engine_mappings(conn, org)
            conn.rollback()
        if not st.configured(cfg):
            return {"ok": False, "applied": False, "error": "not_configured"}
        client = client_for(cfg, http, sleep=sleep, clock=clock)
        snapshot = read_directory(client, cfg, [m["group"] for m in mappings])
    except SyncFailure as f:
        rid = _record(db, org, mode=mode, trigger=trigger, outcome="error", error_code=f.code, counts={}, actor=actor)
        return {"ok": False, "applied": False, "error": f.code, "run_id": rid}
    except Exception as e:  # noqa: BLE001
        logger.warning("identity sync: read failed: %s", type(e).__name__)
        rid = _record(db, org, mode=mode, trigger=trigger, outcome="error", error_code="read_failed", counts={}, actor=actor)
        return {"ok": False, "applied": False, "error": "read_failed", "run_id": rid}
    sso_pids: set = set()
    result: Optional[dict] = None
    try:
        with _connection(db) as (conn, factory):
            try:
                if apply:
                    if not conn.execute("SELECT pg_try_advisory_xact_lock(%s)", (LOCK_KEY,)).fetchone()[0]:
                        conn.rollback()
                        rid = _record(db, org, mode=mode, trigger=trigger, outcome="busy", error_code="busy", counts={}, actor=actor)
                        return {"ok": False, "applied": False, "error": "busy", "run_id": rid}
                source = source_name(conn)
                local = load_local(conn, source, org)
                plan = idp.dirsync_plan(snapshot, local, mappings, _settings(cfg, confirm))
                if plan.get("ok") is not True:
                    conn.rollback()
                    rid = _record(db, org, mode=mode, trigger=trigger, outcome="error", error_code="engine_error", counts={}, actor=actor)
                    return {"ok": False, "applied": False, "error": "engine_error", "run_id": rid}
                plan.pop("ok")
                counts = dict(plan["summary"])
                if not apply:
                    rid = st.record_run(conn, org, mode=mode, trigger=trigger, outcome="ok", error_code=None,
                                        counts=counts, actor=actor, started_at=_ts(started))
                    conn.commit()
                    return {"ok": True, "applied": False, "plan": plan, "run_id": rid}
                if not plan["applyable"]:
                    code = plan["cap"].get("blocked") or "cap_exceeded"
                    conn.rollback()
                    rid = _record(db, org, mode=mode, trigger=trigger, outcome="refused", error_code=code, counts=counts, actor=actor)
                    return {"ok": False, "applied": False, "error": code, "plan": plan, "run_id": rid}
                from context_compiler import identity
                before = ws.current_epoch(conn)
                users_store = users
                taken = (lambda n: users_store.get_user(n) is not None) if users_store is not None else None
                result = apply_plan(conn, plan, source, org, actor, taken=taken)
                for pid in set(result["roles"]) | set(result["deactivated"]):
                    if idp_store.is_sso_account(conn, pid, pid):
                        sso_pids.add(pid)
                after = ws.current_epoch(conn)
                counts["issues"] = len(result["issues"])
                rid = st.record_run(conn, org, mode=mode, trigger=trigger, outcome="ok", error_code=None,
                                    counts=counts, actor=actor, started_at=_ts(started))
                _audit_row(conn, "identity_sync_apply", f"run:{rid}", actor,
                           " ".join(f"{k}={v}" for k, v in counts.items() if v))
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        if after != before and hasattr(db, "_pool"):
            try:
                identity.wait_for_ack(db._pool.connection, after)
            except Exception as e:  # noqa: BLE001
                logger.warning("replica acknowledgement failed: %s", type(e).__name__)
        after_commit(users, None, result, sso_pids)
        return {"ok": True, "applied": True, "plan": plan, "run_id": rid, "issues": result["issues"]}
    except Exception as e:  # noqa: BLE001 - a fixed code; driver text can carry the DSN
        logger.warning("identity sync: apply failed: %s", type(e).__name__)
        rid = _record(db, org, mode=mode, trigger=trigger, outcome="error", error_code="apply_failed", counts={}, actor=actor)
        return {"ok": False, "applied": False, "error": "apply_failed", "run_id": rid}


def _ts(epoch: float) -> Any:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, timezone.utc)


# --- sign-in (JIT) ---------------------------------------------------------------------------------------------------

def _claim_groups(claims: dict) -> tuple:
    """`(group ids, overage)`: the token's `groups` list, or the overage flag when the directory says there are too many
    for the token (`_claim_names.groups`)."""
    g = claims.get("groups")
    if isinstance(g, list):
        return [x for x in g if isinstance(x, str)][:2000], False
    names = claims.get("_claim_names")
    return [], isinstance(names, dict) and "groups" in names


def jit_at_sign_in(conn: Any, source: str, pid: str, external_id: str, claims: dict, *,
                   http: Optional[Callable] = None, org: str = catalog.ORG_DEFAULT) -> Optional[str]:
    """At sign-in, in the sign-in transaction: when the org turned on "apply mappings at sign-in", give this person the
    grants the mapping table gives their groups and return the dashboard role sync gives (None: none). Switched off
    (no config row, or neither the schedule nor sign-in on) it returns None at once and changes nothing. A principal SCIM
    made is never claimed; a lookup that fails changes nothing. Never raises."""
    try:
        with conn.transaction():  # a savepoint: whatever fails here never poisons the sign-in's own transaction
            return _jit(conn, source, pid, external_id, claims, http, org)
    except Exception as e:  # noqa: BLE001 - a sign-in is never broken by this feature
        logger.warning("identity sync: sign-in provisioning skipped: %s", type(e).__name__)
        return None


def _jit(conn: Any, source: str, pid: str, external_id: str, claims: dict, http: Optional[Callable],
         org: str) -> Optional[str]:
    cfg = st.get_config(conn, org)
    if not (cfg["jit_enabled"] or cfg["schedule_enabled"]):
        return None
    if not cfg["jit_enabled"]:
        return st.sync_org_role(conn, pid, org)
    origin = conn.execute("SELECT kind, created_by FROM cc_principals WHERE principal_id = %s", (pid,)).fetchone()
    if origin is None or origin[0] != "user" or origin[1] == "scim":
        return st.sync_org_role(conn, pid, org)
    mappings = st.engine_mappings(conn, org)
    if not mappings:
        return st.sync_org_role(conn, pid, org)
    groups, overage = _claim_groups(claims)
    if overage:
        try:
            client = client_for(cfg, http)
            groups = [i["id"] for i in _graph("groups", client.pages(
                f"{GRAPH}/users/{quote(external_id, safe='')}/transitiveMemberOf/microsoft.graph.group?$select=id,displayName&$top=999"))["items"]]
        except SyncFailure:
            return st.sync_org_role(conn, pid, org)  # fail closed: change nothing
    mine = set(groups)
    snapshot = {"users": [{"id": external_id, "upn": "", "display_name": "", "active": True}],
                "groups": [{"id": m["group"], "display_name": m["group"], "members": [external_id] if m["group"] in mine else []}
                           for m in {m["group"]: m for m in mappings}.values()],
                "service_principals": []}
    local = load_local(conn, source, org)
    me = [i for i in local["identities"] if i["external_id"] == external_id]
    if not me:
        return st.sync_org_role(conn, pid, org)
    me[0] = dict(me[0], sync_managed=True, display_name=me[0]["display_name"], user_name=me[0]["user_name"])
    snapshot["users"][0].update(upn=me[0]["user_name"], display_name=me[0]["display_name"], email=me[0]["email"])
    local_one = {"identities": me, "groups": [], "grants": [g for g in local["grants"] if g["external_id"] == external_id]}
    settings = {**_settings(cfg, True), "scope": "mapped", "max_remove_pct": 100, "max_remove_count": 100000}
    plan = idp.dirsync_plan(snapshot, local_one, mappings, settings)
    if plan.get("ok") is not True:
        return st.sync_org_role(conn, pid, org)
    _own(conn, pid, org, adopted=origin[1] != "autosync")
    for sect in ("add", "change", "remove"):
        plan["grants"][sect] = [g for g in plan["grants"][sect] if g["external_id"] == external_id]
    for k in ("create", "update", "reactivate", "adopt", "deactivate"):
        plan["identities"][k] = []
    plan["groups"] = {k: [] for k in plan["groups"]}
    apply_plan(conn, plan, source, org, "sign-in")
    return st.sync_org_role(conn, pid, org)
