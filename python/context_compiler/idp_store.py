"""C3 R3 identity store: IdP settings, group and org-role mappings, membership recompute, IdP users, SCIM tokens,
service principals, device codes and break-glass accounts. Owns the `-- C3 R3 identity` tables of
catalog_store.CATALOG_SCHEMA_SQL. Decisions (which mappings apply, which role wins, secret checks) are made in Rust
through `context_compiler.idp`; this module only reads and writes rows. Secrets are stored as SHA-256 hashes only and
returned once, at creation. The caller commits."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlsplit

from context_compiler import _core, catalog, idp
from context_compiler.catalog_store import _bump
from context_compiler.workspace_store import (USERNAME_RE, WS_ROLES, WorkspaceWriteError, _kind, _name, is_demotion, norm_ws_role,
                                              _workspace_exists, add_group_member, delete_group,
                                              remove_group_member, reserved_name,
                                              revoke_principal_tokens, withdraw)

MAPPING_PREFIX = "mapping:"
ORG_ROLES = ("admin", "operator", "viewer")
DEVICE_TTL_SECONDS = 600
DEVICE_INTERVAL_SECONDS = 5
USER_CODE_ALPHABET = "BCDFGHJKLMNPQRSTVWXZ"
_USER_CODE_RE = re.compile(r"[BCDFGHJKLMNPQRSTVWXZ]{4}-[BCDFGHJKLMNPQRSTVWXZ]{4}")

SETTINGS = ("provider_name", "issuer", "client_id", "client_secret_ref", "scopes", "sso_enabled")
SECRETS_DIR_ENV = "CC_OIDC_SECRETS_DIR"
_SETTING_LIMITS = {"provider_name": 32, "issuer": 512, "client_id": 255, "client_secret_ref": 512, "scopes": 255}


# --- settings --------------------------------------------------------------------------------------------------------

def get_settings(conn: Any, org_id: str = catalog.ORG_DEFAULT) -> dict:
    """The IdP settings. `client_secret_ref` is a reference (env var name or key-file path), never the secret."""
    row = conn.execute(f"SELECT {', '.join(SETTINGS)}, updated_at, updated_by FROM cc_idp_settings WHERE org_id = %s",
                       (org_id,)).fetchone()
    if row is None:
        raise WorkspaceWriteError("the identity tables are not ready")
    out = dict(zip(SETTINGS, row[:len(SETTINGS)]))
    out["updated_at"], out["updated_by"] = row[-2].isoformat(), row[-1]
    return out


def issuer_allowed(issuer: str) -> bool:
    """An https URL with a host, or plain http only to a loopback host (127.0.0.0/8, ::1, localhost: a provider on
    this machine, such as the test mock). Empty means "not configured" and is allowed."""
    if issuer == "":
        return True
    try:
        parts = urlsplit(issuer)
        host = parts.hostname
    except ValueError:
        return False
    if not host:
        return False
    from context_compiler.outbound_url import never_reachable_host
    if never_reachable_host(host):  # F-01: no link-local / metadata issuer, even over https
        return False
    from context_compiler.outbound_url import host_resolves_refused
    if host_resolves_refused(host):  # F-07: nor a name that resolves to one (private ones too in shared mode)
        return False
    if parts.scheme == "https":
        return True
    if parts.scheme != "http":
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _secret_plan(ref: Any, env_prefix: str, dir_env: Optional[str]) -> Optional[dict]:
    """Rust's decision on one reference (`cc_safety::secret_ref`, the rule model credentials follow, reached through
    `models_op("secret_ref_plan")`): `{scheme: "env", name}` or `{scheme: "file", path}` when it is allowed, else None.
    The caller's own prefix and the VALUE of its own directory variable go in, so each kind of credential keeps its
    names. A core that cannot answer refuses."""
    if not isinstance(ref, str):
        return None
    try:
        plan = json.loads(_core.models_op("secret_ref_plan", json.dumps(
            {"ref": ref, "env_prefix": env_prefix, "secrets_dir": os.environ.get(dir_env, "") if dir_env else ""})))
    except Exception:  # noqa: BLE001 - an older core, or text Rust will not take: not allowed
        return None
    return plan if isinstance(plan, dict) and plan.get("ok") is True else None


def secret_ref_path(ref: Any, dir_env: str = SECRETS_DIR_ENV) -> Optional[str]:
    """For `file:PATH`: the real path (symlinks resolved) when it lies inside the directory named by the environment
    variable `dir_env` (CC_OIDC_SECRETS_DIR by default); None otherwise (also when that variable is unset). A relative
    PATH is taken from that directory. Shared by every secret reference (the OIDC client secret, connector secrets)."""
    plan = _secret_plan(ref, "", dir_env)
    return plan["path"] if plan is not None and plan.get("scheme") == "file" else None


def secret_env_name(ref: Any, env_prefix: str) -> Optional[str]:
    """For `env:<PREFIX><NAME>` (NAME is 1-64 of A-Z 0-9 _): the variable name; None for anything else."""
    plan = _secret_plan(ref, env_prefix, None)
    return plan["name"] if plan is not None and plan.get("scheme") == "env" else None


def secret_ref_valid(ref: Any, env_prefix: str, dir_env: str) -> bool:
    """`env:<PREFIX><NAME>`, or `file:PATH` inside the directory named by `dir_env`. Nothing else: a reference must
    never name an arbitrary environment variable or file."""
    return _secret_plan(ref, env_prefix, dir_env) is not None


def read_secret_ref(ref: Any, env_prefix: str, dir_env: str) -> Optional[str]:
    """The secret a reference names (checked again here, symlinks resolved: a stored reference is not trusted); None
    for an invalid reference, an unset variable, an unreadable or empty file."""
    plan = _secret_plan(ref, env_prefix, dir_env)
    if plan is None:
        return None
    if plan.get("scheme") == "env":
        return os.environ.get(plan["name"], "") or None
    try:
        with open(plan["path"], encoding="utf-8") as f:
            return f.read().strip() or None
    except (OSError, ValueError):
        return None


def secret_ref_allowed(ref: Any) -> bool:
    """`env:CC_OIDC_<NAME>`, or `file:PATH` inside CC_OIDC_SECRETS_DIR, or empty (not configured). Nothing else: the
    reference must never name an arbitrary environment variable or file."""
    return ref == "" or secret_ref_valid(ref, "CC_OIDC_", SECRETS_DIR_ENV)


def put_settings(conn: Any, changes: dict, actor: str, org_id: str = catalog.ORG_DEFAULT, *,
                 admins: Iterable[str] = ()) -> bool:
    """Change IdP settings (only the keys given). True when something changed. The first time `sso_enabled` turns
    on (no break-glass account exists yet), every name in `admins` (the dashboard's admin usernames) is marked
    break-glass, so the bootstrap admin keeps a way in when the provider is down. Turning SSO on still leaves no
    break-glass account: refused (`no_break_glass`)."""
    if not isinstance(changes, dict) or not changes or set(changes) - set(SETTINGS):
        raise WorkspaceWriteError("settings may only change: " + ", ".join(SETTINGS))
    conn.execute("SELECT 1 FROM cc_idp_settings WHERE org_id = %s FOR UPDATE", (org_id,))
    current = get_settings(conn, org_id)
    new = {k: current[k] for k in SETTINGS}
    new.update(changes)
    for k, limit in _SETTING_LIMITS.items():
        v = new[k]
        if not isinstance(v, str) or len(v) > limit or re.search(r"[\x00-\x1f\x7f]", v):
            raise WorkspaceWriteError(f"{k} must be at most {limit} printable characters")
    if not new["provider_name"].strip():
        raise WorkspaceWriteError("provider_name must not be empty")
    if not isinstance(new["sso_enabled"], bool):
        raise WorkspaceWriteError("sso_enabled must be true or false")
    if not issuer_allowed(new["issuer"]):
        raise WorkspaceWriteError("issuer must be an https URL (plain http only on a loopback host)")
    if "client_secret_ref" in changes and not secret_ref_allowed(new["client_secret_ref"]):
        raise WorkspaceWriteError("invalid client_secret_ref: use env:CC_OIDC_<NAME> or file:<path inside "
                                  f"{SECRETS_DIR_ENV}>")
    if new["sso_enabled"] and not (new["issuer"] and new["client_id"] and new["client_secret_ref"]):
        raise WorkspaceWriteError("sso_incomplete: SSO needs issuer, client_id and client_secret_ref")
    changed = [k for k in SETTINGS if new[k] != current[k]]
    if not changed:
        return False
    if {"provider_name", "issuer"} & set(changed) and conn.execute(
            "SELECT 1 FROM cc_principals WHERE source = %s LIMIT 1", (current["provider_name"],)).fetchone():
        raise WorkspaceWriteError("provider_in_use: principals from this provider exist; its name and issuer "
                                  "cannot change")
    if new["sso_enabled"] and not current["sso_enabled"]:
        # SSO may only turn on with a way in: a break-glass account that is an active dashboard admin.
        usable = {n for n in admins if isinstance(n, str) and USERNAME_RE.match(n)}
        if not {r[0] for r in conn.execute("SELECT username FROM cc_break_glass").fetchall()} & usable:
            for name in sorted(usable):
                set_break_glass(conn, name, True, actor)
        if not {r[0] for r in conn.execute("SELECT username FROM cc_break_glass").fetchall()} & usable:
            raise WorkspaceWriteError("no_break_glass: SSO cannot be turned on without a break-glass account that is "
                                      "an active dashboard admin")
    conn.execute(f"""UPDATE cc_idp_settings SET {', '.join(f'{k} = %s' for k in SETTINGS)}, updated_at = NOW(),
                     updated_by = %s WHERE org_id = %s""", (*[new[k] for k in SETTINGS], actor, org_id))
    return True


class LastBreakGlass(WorkspaceWriteError):
    """A change that would leave SSO on with no break-glass account that is an active dashboard admin."""


def guard_break_glass(conn: Any, username: str, admins_after: Iterable[str], org_id: str = catalog.ORG_DEFAULT) -> None:
    """Call before a change that may take `username` out of the break-glass way in (removing the account, deleting,
    disabling or demoting the user). Locks the settings row (serialised with settings and other guarded changes; hold
    the transaction until the change is done) and raises `LastBreakGlass` when SSO is on, `username` is a
    break-glass account, and no other break-glass account is in `admins_after` (the active dashboard admins after
    the change). A user who is not break-glass is never refused."""
    conn.execute("SELECT 1 FROM cc_idp_settings WHERE org_id = %s FOR UPDATE", (org_id,))
    if not get_settings(conn, org_id)["sso_enabled"]:
        return
    names = {r[0] for r in conn.execute("SELECT username FROM cc_break_glass").fetchall()}
    if username in names and not (names - {username}) & set(admins_after):
        raise LastBreakGlass("last_break_glass: SSO is on and this is the last break-glass account of an active "
                             "dashboard admin; add another first or turn SSO off")


# --- mappings --------------------------------------------------------------------------------------------------------

def set_group_mapping(conn: Any, group_id: str, workspace_id: str, ws_role: str, actor: str) -> None:
    """Map a group onto a workspace with a role (members of the group get that membership on recompute)."""
    ws_role = norm_ws_role(ws_role)
    if ws_role is None:
        raise WorkspaceWriteError("ws_role must be admin, operator or viewer")
    if _kind(conn, group_id) != "group":
        raise WorkspaceWriteError("unknown group")
    if not _workspace_exists(conn, workspace_id):
        raise WorkspaceWriteError("unknown workspace")
    conn.execute("""INSERT INTO cc_group_mappings (group_id, workspace_id, ws_role, created_by)
                    VALUES (%s, %s, %s, %s) ON CONFLICT (group_id, workspace_id) DO UPDATE
                    SET ws_role = EXCLUDED.ws_role""", (group_id, workspace_id, ws_role, actor))


def remove_group_mapping(conn: Any, group_id: str, workspace_id: str) -> bool:
    return bool(conn.execute("DELETE FROM cc_group_mappings WHERE group_id = %s AND workspace_id = %s",
                             (group_id, workspace_id)).rowcount)


def list_group_mappings(conn: Any) -> list:
    rows = conn.execute("""SELECT group_id, workspace_id, ws_role, created_at, created_by FROM cc_group_mappings
                           ORDER BY group_id, workspace_id""").fetchall()
    return [{"group": g, "workspace": w, "ws_role": r, "created_at": c.isoformat(), "created_by": b}
            for g, w, r, c, b in rows]


def set_org_role_mapping(conn: Any, group_id: str, role: str, actor: str) -> None:
    if role not in ORG_ROLES:
        raise WorkspaceWriteError("role must be admin, operator or viewer")
    if _kind(conn, group_id) != "group":
        raise WorkspaceWriteError("unknown group")
    conn.execute("""INSERT INTO cc_org_role_mappings (group_id, role, created_by) VALUES (%s, %s, %s)
                    ON CONFLICT (group_id) DO UPDATE SET role = EXCLUDED.role""", (group_id, role, actor))


def remove_org_role_mapping(conn: Any, group_id: str) -> bool:
    return bool(conn.execute("DELETE FROM cc_org_role_mappings WHERE group_id = %s", (group_id,)).rowcount)


def list_org_role_mappings(conn: Any) -> list:
    rows = conn.execute("SELECT group_id, role, created_at, created_by FROM cc_org_role_mappings ORDER BY group_id"
                        ).fetchall()
    return [{"group": g, "role": r, "created_at": c.isoformat(), "created_by": b} for g, r, c, b in rows]


# --- recompute -------------------------------------------------------------------------------------------------------

def recompute_principal(conn: Any, principal_id: str) -> dict:
    """Bring the principal's mapping-owned workspace memberships in line with its groups. Only rows whose `added_by`
    starts with `mapping:` are ever changed or removed; hand-added memberships are never touched, and a workspace the
    principal already belongs to by hand is left as it is. Returns `{added, removed, changed, role}`."""
    groups = [r[0] for r in conn.execute(
        """SELECT gm.group_id FROM cc_group_members gm JOIN cc_principals gp ON gp.principal_id = gm.group_id
           WHERE gm.member_id = %s AND gp.kind = 'group' AND gp.status = 'active' ORDER BY gm.group_id""",
        (principal_id,)).fetchall()]
    mappings = [{"group": g, "workspace": w, "ws_role": r} for g, w, r in conn.execute(
        "SELECT group_id, workspace_id, ws_role FROM cc_group_mappings").fetchall()]
    role_mappings = [{"group": g, "role": r} for g, r in conn.execute(
        "SELECT group_id, role FROM cc_org_role_mappings").fetchall()]
    mapped = idp.mapped_memberships_or_none(groups, mappings)
    if mapped is None:  # a core error is not "no memberships": write nothing
        raise WorkspaceWriteError("the identity core could not compute memberships")
    wanted = {m["workspace"]: m for m in mapped}
    have = {w: (r, by) for w, r, by in conn.execute(
        "SELECT workspace_id, ws_role, added_by FROM cc_workspace_members WHERE principal_id = %s",
        (principal_id,)).fetchall()}
    added = removed = changed = 0
    demoted = False
    for wid, m in wanted.items():
        owner = MAPPING_PREFIX + m["via"]
        if wid not in have:
            got = conn.execute("""INSERT INTO cc_workspace_members (workspace_id, principal_id, ws_role, added_by)
                                  VALUES (%s, %s, %s, %s) ON CONFLICT (workspace_id, principal_id) DO NOTHING
                                  RETURNING 1""", (wid, principal_id, m["ws_role"], owner)).fetchone()
            added += got is not None
        elif have[wid][1].startswith(MAPPING_PREFIX):
            role, by = have[wid]
            if role != m["ws_role"] or by != owner:
                n = conn.execute("""UPDATE cc_workspace_members SET ws_role = %s, added_by = %s
                                    WHERE workspace_id = %s AND principal_id = %s AND added_by LIKE 'mapping:%%'""",
                                 (m["ws_role"], owner, wid, principal_id)).rowcount
                if n and role != m["ws_role"]:
                    changed += 1
                    demoted = demoted or is_demotion(role, m["ws_role"])
    for wid, (_role, by) in have.items():
        if wid not in wanted and by.startswith(MAPPING_PREFIX):
            removed += conn.execute("""DELETE FROM cc_workspace_members WHERE workspace_id = %s AND principal_id = %s
                                       AND added_by LIKE 'mapping:%%'""", (wid, principal_id)).rowcount
    if added or removed or changed:
        _bump(conn)
    if removed or demoted:
        withdraw(conn)
    return {"added": added, "removed": removed, "changed": changed, "role": idp.org_role(groups, role_mappings)}


def recompute_group(conn: Any, group_id: str) -> dict:
    """Recompute every member of a group: `{principal_id: org role}` (the dashboard role each member's groups map
    to, for `sso_roles` / `apply_dashboard_roles`)."""
    return {member: recompute_principal(conn, member)["role"] for (member,) in conn.execute(
        "SELECT member_id FROM cc_group_members WHERE group_id = %s ORDER BY member_id", (group_id,)).fetchall()}


def idp_owned(conn: Any, group_id: Any) -> bool:
    """Whether a group came from the identity provider (`source` is not `local`): its members belong wholly to the
    provider and are never edited by hand."""
    return isinstance(group_id, str) and conn.execute(
        "SELECT 1 FROM cc_principals WHERE principal_id = %s AND kind = 'group' AND source <> 'local'",
        (group_id,)).fetchone() is not None


class IdpOwnedGroup(WorkspaceWriteError):
    """A hand edit of the members of a group the identity provider owns."""


def edit_group_member(conn: Any, group_id: str, principal_id: str, actor: str, *, add: bool) -> Optional[dict]:
    """Add (or remove) a member of a hand-made group and recompute that principal's mapped memberships and org role
    in the same transaction (a removal that takes access away withdraws it): `{principal_id: role}`, or None when a
    removal finds no such member. IdpOwnedGroup for a group the provider owns."""
    if idp_owned(conn, group_id):
        raise IdpOwnedGroup("idp_owned_group")
    if add:
        add_group_member(conn, group_id, principal_id, actor)
    elif not remove_group_member(conn, group_id, principal_id, actor):
        return None
    return {principal_id: recompute_principal(conn, principal_id)["role"]}


def sso_roles(conn: Any, roles: dict) -> dict:
    """The part of `{principal_id: role}` whose principal has a dashboard account SSO made for it (`is_sso_account`):
    only those accounts follow their groups' org role; any other account is never touched."""
    return {pid: role for pid, role in roles.items() if is_sso_account(conn, pid, pid)}


def apply_dashboard_roles(users: Any, roles: dict) -> None:
    """After commit: set each SSO-made dashboard account in `roles` (from `sso_roles`) to its computed role, as a
    sign-in would. Refused only for the last admin, who then stays admin. Best effort: a failure is logged."""
    import logging
    for pid, role in sorted(roles.items()):
        try:
            user = users.get_user(pid) if users is not None else None
            if user is not None and user.role != role:
                users.update_role(pid, role)
        except Exception as e:  # noqa: BLE001
            logging.getLogger("context_compiler.idp_store").warning(
                "could not update a dashboard role after a group change: %s", type(e).__name__)


# --- IdP users -------------------------------------------------------------------------------------------------------

_HINT_CHARS = re.compile(r"[^A-Za-z0-9_.@-]")


def username_hint(value: Any) -> str:
    """A valid, non-reserved principal id made from a name the provider sent (a userName, UPN, email or display
    name): characters outside USERNAME_RE become `_`, at most 64 characters, a reserved prefix gets `u_` in front.
    Only a hint: the person is keyed by (provider, external id)."""
    v = value.strip() if isinstance(value, str) else ""
    hint = _HINT_CHARS.sub("_", v)[:64]
    if not hint or set(hint) <= {"."}:
        hint = "user"
    if reserved_name(hint):
        hint = ("u_" + hint)[:64]
    return hint


def upsert_idp_user(conn: Any, provider: str, external_id: str, user_name: str, display_name: str,
                    email: Optional[str], active: bool, *, id_hint: Optional[str] = None,
                    taken: Optional[Callable[[str], bool]] = None, keep_attrs: bool = False) -> str:
    """The principal for an IdP identity, keyed by (provider, external id) and never by username or email.

    `user_name` is the provider's own userName (1-255 characters, any characters: an Entra UPN with `'`, `+` or
    non-ASCII letters is fine); it is kept in cc_idp_user_attrs (`set_user_attrs`) with the email. A new user's id
    comes from `username_hint(id_hint or user_name)`: the hint itself when free, else
    `<hint>.<first 8 lowercase alphanumerics of external_id>` (URL-safe, at most 64 characters, USERNAME_RE). A
    candidate for which `taken(name)` is true (a local dashboard account the principal table does not know yet) is
    skipped like an id in use. With `keep_attrs` (a sign-in) the userName and email are written only when none are
    stored: once SCIM has set them, SCIM owns them. A user going inactive loses its tokens and withdraws access."""
    if not (isinstance(provider, str) and provider and isinstance(external_id, str) and external_id
            and isinstance(user_name, str) and user_name.strip() and len(user_name) <= 255):
        raise WorkspaceWriteError("invalid identity")
    hint = username_hint(id_hint if id_hint is not None else user_name)
    shown = (display_name if isinstance(display_name, str) and display_name.strip() else user_name)[:128]
    row = conn.execute("SELECT principal_id, status FROM cc_principals WHERE source = %s AND external_id = %s "
                       "FOR UPDATE", (provider, external_id)).fetchone()
    if row is not None:
        pid = row[0]
        conn.execute("UPDATE cc_principals SET display_name = %s WHERE principal_id = %s", (shown, pid))
        want = "active" if active else "disabled"
        if row[1] != want:
            set_principal_active(conn, pid, bool(active), "idp")
        set_user_attrs(conn, pid, user_name, email, if_missing=keep_attrs)
        return pid
    suffix = re.sub(r"[^a-z0-9]", "", external_id.lower())[:8] or secrets.token_hex(4)
    base = hint[:64 - 1 - len(suffix)]
    candidates = [hint, f"{base}.{suffix}", f"{hint[:55]}.{secrets.token_hex(4)}"]
    for candidate in candidates:
        if taken is not None and taken(candidate):
            continue
        # Any conflict (the id taken, or a concurrent first sign-in of this very identity) does nothing.
        got = conn.execute("""INSERT INTO cc_principals (principal_id, kind, display_name, source, external_id,
                              status, created_by) VALUES (%s, 'user', %s, %s, %s, %s, 'idp')
                              ON CONFLICT DO NOTHING RETURNING principal_id""",
                           (candidate, shown, provider, external_id, "active" if active else "disabled")).fetchone()
        if got is not None:
            _bump(conn)
            set_user_attrs(conn, got[0], user_name, email)
            return got[0]
        same = conn.execute("SELECT principal_id FROM cc_principals WHERE source = %s AND external_id = %s",
                            (provider, external_id)).fetchone()
        if same is not None:  # a concurrent creator won: this identity already has its principal
            return same[0]
    raise WorkspaceWriteError("a principal for this identity could not be created")


def set_user_attrs(conn: Any, principal_id: str, user_name: str, email: Optional[str] = None, *,
                   if_missing: bool = False) -> None:
    """Keep the IdP's own userName and email for a principal. An email of None leaves the stored one as it is. With
    `if_missing` nothing changes when the principal already has them (a sign-in never overwrites SCIM's values)."""
    if not isinstance(user_name, str) or not user_name.strip() or len(user_name) > 255:
        raise WorkspaceWriteError("userName must be 1-255 characters")
    if email is not None and (not isinstance(email, str) or not email.strip() or len(email) > 320):
        raise WorkspaceWriteError("email must be 1-320 characters")
    if if_missing:
        conn.execute("""INSERT INTO cc_idp_user_attrs (principal_id, user_name, email) VALUES (%s, %s, %s)
                        ON CONFLICT (principal_id) DO NOTHING""", (principal_id, user_name, email))
        return
    conn.execute("""INSERT INTO cc_idp_user_attrs (principal_id, user_name, email) VALUES (%s, %s, %s)
                    ON CONFLICT (principal_id) DO UPDATE SET user_name = EXCLUDED.user_name,
                    email = COALESCE(EXCLUDED.email, cc_idp_user_attrs.email), updated_at = NOW()""",
                 (principal_id, user_name, email))


def clear_user_email(conn: Any, principal_id: str) -> None:
    conn.execute("UPDATE cc_idp_user_attrs SET email = NULL, updated_at = NOW() WHERE principal_id = %s",
                 (principal_id,))


def delete_idp_group(conn: Any, group_id: str, actor: str) -> dict:
    """Delete a group (an IdP group, or a hand-made one) with everything that points at it (mappings, org-role
    mapping, project membership) and recompute its former members: `{principal_id: role}`. The group's mapped
    workspace memberships go with it."""
    members = [m for (m,) in conn.execute("SELECT member_id FROM cc_group_members WHERE group_id = %s ORDER BY member_id",
                                          (group_id,)).fetchall()]
    conn.execute("DELETE FROM cc_group_mappings WHERE group_id = %s", (group_id,))
    conn.execute("DELETE FROM cc_org_role_mappings WHERE group_id = %s", (group_id,))
    conn.execute("DELETE FROM cc_project_members WHERE principal_id = %s", (group_id,))
    if not delete_group(conn, group_id, actor):
        raise WorkspaceWriteError("unknown group")
    return {m: recompute_principal(conn, m)["role"] for m in members}


def set_principal_active(conn: Any, principal_id: str, active: bool, actor: str) -> bool:
    """Enable or disable a principal. Disabling revokes every token it holds and withdraws access. False when
    unknown or unchanged."""
    status = "active" if active else "disabled"
    n = conn.execute("UPDATE cc_principals SET status = %s WHERE principal_id = %s AND status <> %s",
                     (status, principal_id, status)).rowcount
    if n and not active:
        revoke_principal_tokens(conn, [principal_id], actor)
        withdraw(conn)
    return bool(n)


# --- SCIM token ------------------------------------------------------------------------------------------------------

def create_scim_token(conn: Any, actor: str) -> str:
    """Mint the SCIM bearer token, revoking the previous one. The plaintext is returned only here."""
    # Serialise rotations: two concurrent ones must leave exactly one active token.
    conn.execute("SELECT 1 FROM cc_idp_settings WHERE org_id = %s FOR UPDATE", (catalog.ORG_DEFAULT,))
    conn.execute("UPDATE cc_scim_tokens SET revoked_at = NOW() WHERE revoked_at IS NULL")
    token = "scim_" + secrets.token_urlsafe(32)
    conn.execute("INSERT INTO cc_scim_tokens (token_id, token_hash, created_by) VALUES (%s, %s, %s)",
                 (secrets.token_hex(8), idp.secret_hash(token), actor))
    return token


def scim_token_ok(conn: Any, presented: Any) -> bool:
    if not isinstance(presented, str) or not presented:
        return False
    return any(idp.secret_check(presented, h) for (h,) in conn.execute(
        "SELECT token_hash FROM cc_scim_tokens WHERE revoked_at IS NULL").fetchall())


# --- service principals ----------------------------------------------------------------------------------------------

def create_service_principal(conn: Any, name: str, actor: str, owner: Any = None) -> dict:
    """A service principal with one credential: `{principal_id, client_id, client_secret}`; the secret is shown once.
    `owner` is the accountable user's principal id (optional; the Rust core decides who may be named)."""
    name = _name(name)
    from context_compiler import owners
    owner_id = owners.check(conn, "service_principal", owner)
    pid = "sp_" + secrets.token_hex(6)
    conn.execute("""INSERT INTO cc_principals (principal_id, kind, display_name, created_by, owner_principal_id)
                    VALUES (%s, 'service_principal', %s, %s, %s)""", (pid, name, actor, owner_id))
    cred = issue_client_credential(conn, pid, actor)
    _bump(conn)
    return {"principal_id": pid, **cred}


#: The principal kinds that hold OAuth client credentials (`grant_type=client_credentials`): service principals and,
#: since C3 R4 (AG5), registered agents enabled as callers (principal id = the agent's asset id).
CLIENT_CREDENTIAL_KINDS = ("service_principal", "agent")


def issue_client_credential(conn: Any, principal_id: str, actor: str) -> dict:
    """One new client credential of an existing service principal or agent principal: `{client_id, client_secret}`;
    the secret is shown once and only its hash is stored. The caller bumps / audits."""
    kind = _kind(conn, principal_id)
    if kind not in CLIENT_CREDENTIAL_KINDS:
        raise WorkspaceWriteError("only a service principal or an agent holds client credentials")
    client_id = "ccsp_" + secrets.token_hex(8)
    secret = secrets.token_urlsafe(32)
    conn.execute("""INSERT INTO cc_service_credentials (client_id, principal_id, secret_hash, created_by)
                    VALUES (%s, %s, %s, %s)""", (client_id, principal_id, idp.secret_hash(secret), actor))
    return {"client_id": client_id, "client_secret": secret}


def revoke_principal_credentials(conn: Any, principal_id: str, actor: str) -> int:
    """Revoke every client credential of a principal and its live access tokens (the caller withdraws). Returns how
    many credentials were revoked."""
    n = conn.execute("""UPDATE cc_service_credentials SET revoked_at = NOW() WHERE principal_id = %s
                        AND revoked_at IS NULL""", (principal_id,)).rowcount
    conn.execute("""UPDATE cc_workspace_tokens SET revoked_at = NOW(), revoked_by = %s, revoke_reason = 'revoked'
                    WHERE principal_id = %s AND revoked_at IS NULL""", (actor, principal_id))
    return n


def service_credential(conn: Any, client_id: Any) -> Optional[dict]:
    """The active credential `{client_id, principal_id, secret_hash}`; None when unknown or revoked."""
    if not isinstance(client_id, str):
        return None
    row = conn.execute("""SELECT client_id, principal_id, secret_hash FROM cc_service_credentials
                          WHERE client_id = %s AND revoked_at IS NULL""", (client_id,)).fetchone()
    return None if row is None else {"client_id": row[0], "principal_id": row[1], "secret_hash": row[2]}


def set_principal_owner(conn: Any, principal_id: str, owner: Any) -> Optional[dict]:
    """Name (or clear, with an empty `owner`) the accountable user of a service principal or agent principal. Returns the
    `{owner_principal_id}` now recorded, or None when there is no such principal. The Rust core decides who may be named."""
    row = conn.execute("SELECT kind FROM cc_principals WHERE principal_id = %s", (principal_id,)).fetchone()
    if row is None or row[0] not in ("service_principal", "agent"):
        return None
    from context_compiler import owners
    owner_id = owners.check(conn, row[0], owner)
    conn.execute("UPDATE cc_principals SET owner_principal_id = %s WHERE principal_id = %s", (owner_id, principal_id))
    return {"owner_principal_id": owner_id}


def list_service_principals(conn: Any) -> list:
    """Every service credential, newest first, with its principal's name and status (never a secret or hash), and the
    accountable owner chip (`owner_chip`, Rust's wording)."""
    rows = conn.execute("""SELECT c.client_id, c.principal_id, p.display_name, p.status, c.created_at, c.created_by,
                                  c.revoked_at, p.kind, p.owner_principal_id FROM cc_service_credentials c
                           JOIN cc_principals p ON p.principal_id = c.principal_id
                           ORDER BY c.created_at DESC, c.client_id""").fetchall()
    from context_compiler import owners
    named = owners.names(conn, [r[8] for r in rows])
    return [{"client_id": cid, "principal_id": pid, "name": name, "status": status, "created_at": cat.isoformat(),
             "created_by": by, "revoked_at": rev.isoformat() if rev is not None else None,
             "owner_principal_id": oid, "owner_chip": owners.chip(kind, oid, named.get(oid, ""))}
            for cid, pid, name, status, cat, by, rev, kind, oid in rows]


def revoke_service_credential(conn: Any, client_id: str, actor: str) -> bool:
    """Revoke a credential and the access tokens its principal holds (withdraws access)."""
    row = conn.execute("""UPDATE cc_service_credentials SET revoked_at = NOW()
                          WHERE client_id = %s AND revoked_at IS NULL RETURNING principal_id""",
                       (client_id if isinstance(client_id, str) else "",)).fetchone()
    if row is None:
        return False
    conn.execute("""UPDATE cc_workspace_tokens SET revoked_at = NOW(), revoked_by = %s, revoke_reason = 'revoked'
                    WHERE principal_id = %s AND revoked_at IS NULL""", (actor, row[0]))
    withdraw(conn)
    return True


# --- device codes ----------------------------------------------------------------------------------------------------

def create_device_code(conn: Any) -> dict:
    """A device code (kept as a hash) and a short user code for the verification page."""
    conn.execute("DELETE FROM cc_device_codes WHERE expires_at < clock_timestamp() - interval '1 hour'")
    device_code = secrets.token_urlsafe(32)
    for _ in range(20):
        user_code = "".join(secrets.choice(USER_CODE_ALPHABET) for _ in range(8))
        user_code = user_code[:4] + "-" + user_code[4:]
        got = conn.execute("""INSERT INTO cc_device_codes (device_code_hash, user_code, expires_at)
                              VALUES (%s, %s, clock_timestamp() + make_interval(secs => %s))
                              ON CONFLICT (user_code) DO NOTHING RETURNING 1""",
                           (idp.secret_hash(device_code), user_code, DEVICE_TTL_SECONDS)).fetchone()
        if got is not None:
            return {"device_code": device_code, "user_code": user_code, "expires_in": DEVICE_TTL_SECONDS,
                    "interval": DEVICE_INTERVAL_SECONDS}
    raise WorkspaceWriteError("a device code could not be created")


def _norm_user_code(user_code: Any) -> str:
    code = user_code.strip().upper() if isinstance(user_code, str) else ""
    return code if _USER_CODE_RE.fullmatch(code) else ""


def approve_device_code(conn: Any, user_code: str, principal_id: str, workspace_id: str) -> bool:
    """Approve a pending, unexpired code for a principal and workspace. False otherwise."""
    return bool(conn.execute(
        """UPDATE cc_device_codes SET status = 'approved', principal_id = %s, workspace_id = %s
           WHERE user_code = %s AND status = 'pending' AND expires_at > clock_timestamp()""",
        (principal_id, workspace_id, _norm_user_code(user_code))).rowcount)


def deny_device_code(conn: Any, user_code: str) -> bool:
    return bool(conn.execute("UPDATE cc_device_codes SET status = 'denied' WHERE user_code = %s AND status = 'pending'",
                             (_norm_user_code(user_code),)).rowcount)


def poll_device_code(conn: Any, device_code: Any) -> dict:
    """`{status}`: `invalid_grant` (unknown), `expired_token`, `slow_down` (polled within 5 s of the last poll),
    `pending`, `denied`, `used` (already redeemed), or `approved` with `principal_id` and `workspace_id` -- once only:
    the redemption is one atomic UPDATE, so a second poll gets `used`."""
    if not isinstance(device_code, str) or not device_code:
        return {"status": "invalid_grant"}
    h = idp.secret_hash(device_code)
    row = conn.execute("""SELECT status, expires_at <= clock_timestamp(),
                                 last_poll_at IS NOT NULL AND clock_timestamp() - last_poll_at < make_interval(secs => %s)
                          FROM cc_device_codes WHERE device_code_hash = %s FOR UPDATE""",
                       (DEVICE_INTERVAL_SECONDS, h)).fetchone()
    if row is None:
        return {"status": "invalid_grant"}
    status, expired, too_fast = row
    conn.execute("UPDATE cc_device_codes SET last_poll_at = clock_timestamp() WHERE device_code_hash = %s", (h,))
    if expired:
        return {"status": "expired_token"}
    if too_fast:
        return {"status": "slow_down"}
    if status == "approved":
        got = conn.execute("""UPDATE cc_device_codes SET status = 'used'
                              WHERE device_code_hash = %s AND status = 'approved'
                              RETURNING principal_id, workspace_id""", (h,)).fetchone()
        if got is None:
            return {"status": "used"}
        return {"status": "approved", "principal_id": got[0], "workspace_id": got[1]}
    return {"status": status}


# --- dashboard accounts made by SSO ----------------------------------------------------------------------------------

def mark_sso_account(conn: Any, username: str, principal_id: str) -> None:
    """Record that sign-in made the dashboard account `username` for this principal (before it creates it)."""
    conn.execute("""INSERT INTO cc_sso_accounts (username, principal_id) VALUES (%s, %s)
                    ON CONFLICT (username) DO NOTHING""", (username, principal_id))


def is_sso_account(conn: Any, username: Any, principal_id: Any) -> bool:
    """Whether the dashboard account `username` was made by SSO for exactly this principal. SCIM and sign-in touch
    no other account (a same-named local account is never re-activated or signed into)."""
    return isinstance(username, str) and conn.execute(
        "SELECT 1 FROM cc_sso_accounts WHERE username = %s AND principal_id = %s", (username, principal_id)
    ).fetchone() is not None


def sso_principal(conn: Any, username: Any) -> Optional[str]:
    """The principal SSO made the dashboard account `username` for; None when sign-in did not make it."""
    if not isinstance(username, str):
        return None
    row = conn.execute("SELECT principal_id FROM cc_sso_accounts WHERE username = %s", (username,)).fetchone()
    return row[0] if row else None


def unmark_sso_account(conn: Any, username: str, principal_id: str) -> None:
    conn.execute("DELETE FROM cc_sso_accounts WHERE username = %s AND principal_id = %s", (username, principal_id))


# --- break-glass -----------------------------------------------------------------------------------------------------

def is_break_glass(conn: Any, username: Any) -> bool:
    return isinstance(username, str) and conn.execute(
        "SELECT 1 FROM cc_break_glass WHERE username = %s", (username,)).fetchone() is not None


def set_break_glass(conn: Any, username: str, on: bool, actor: str) -> bool:
    """Allow or stop password sign-in for this user while SSO is on. True when something changed."""
    if on:
        return bool(conn.execute("""INSERT INTO cc_break_glass (username, created_by) VALUES (%s, %s)
                                    ON CONFLICT (username) DO NOTHING""", (username, actor)).rowcount)
    return bool(conn.execute("DELETE FROM cc_break_glass WHERE username = %s", (username,)).rowcount)


def list_break_glass(conn: Any) -> list:
    rows = conn.execute("SELECT username, created_at, created_by FROM cc_break_glass ORDER BY username").fetchall()
    return [{"username": u, "created_at": c.isoformat(), "created_by": b} for u, c, b in rows]


def scim_token_active(conn: Any) -> bool:
    """Whether a SCIM token is live (never the token or its hash)."""
    return conn.execute("SELECT 1 FROM cc_scim_tokens WHERE revoked_at IS NULL LIMIT 1").fetchone() is not None
