"""Rows for SAML 2.0 sign-in and the SSO MFA-claim policy (tables `cc_saml_settings`, `cc_sso_policy`; both per org,
classified `org` in rls.TENANCY). Validation of the assertion is Rust's (`idp.saml_validate`); this module keeps the
admin's settings, the replay cache (the shared single-use table) and the claims shape handed to the shared
principal provisioning. Certificates are public pins: nothing here is a secret."""
from __future__ import annotations

import base64
import hashlib
import json
import re
from typing import Any, Iterable, Optional

from context_compiler import catalog, idp, idp_store
from context_compiler.workspace_store import WorkspaceWriteError

SAML_FIELDS = ("saml_enabled", "provider_name", "idp_entity_id", "sso_url", "idp_certs", "sp_entity_id", "subject_attr")
_LIMITS = {"provider_name": 32, "idp_entity_id": 512, "sso_url": 1024, "sp_entity_id": 512, "subject_attr": 512}
MAX_CERTS = 4
#: Replay cache lifetime past the assertion's own expiry (the validator allows 60 s of skew).
REPLAY_SLACK_S = 120

#: Attribute names IdPs use, in the order tried.
EMAIL_ATTRS = ("http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress", "email", "mail",
               "urn:oid:0.9.2342.19200300.100.1.3")
NAME_ATTRS = ("http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name", "displayName", "name",
              "http://schemas.microsoft.com/identity/claims/displayname", "urn:oid:2.16.840.1.113730.3.1.241")
UPN_ATTRS = ("http://schemas.xmlsoap.org/ws/2005/05/identity/claims/upn", "upn", "preferred_username")
#: Where Entra reports how the person signed in (a value of `multipleauthn` means MFA).
AMR_ATTRS = ("http://schemas.microsoft.com/claims/authnmethodsreferences", "amr")


def _defaults() -> dict:
    return {"saml_enabled": False, "provider_name": "entra", "idp_entity_id": "", "sso_url": "", "idp_certs": [],
            "sp_entity_id": "", "subject_attr": "", "updated_at": None, "updated_by": "system"}


def get_saml(conn: Any, org_id: str = catalog.ORG_DEFAULT) -> dict:
    """The SAML settings (defaults when the org has no row yet)."""
    row = conn.execute(f"SELECT {', '.join(SAML_FIELDS)}, updated_at, updated_by FROM cc_saml_settings "
                       "WHERE org_id = %s", (org_id,)).fetchone()
    if row is None:
        return _defaults()
    out = dict(zip(SAML_FIELDS, row[:len(SAML_FIELDS)]))
    try:
        certs = json.loads(out["idp_certs"] or "[]")
    except ValueError:
        certs = []
    out["idp_certs"] = [c for c in certs if isinstance(c, str)]
    out["updated_at"] = row[-2].isoformat() if row[-2] is not None else None
    out["updated_by"] = row[-1]
    return out


def saml_enabled(conn: Any, org_id: str = catalog.ORG_DEFAULT) -> bool:
    row = conn.execute("SELECT saml_enabled FROM cc_saml_settings WHERE org_id = %s", (org_id,)).fetchone()
    return bool(row and row[0])


def complete(settings: dict) -> bool:
    """Whether the settings can sign anyone in (what `GET /auth/saml/start` needs)."""
    return bool(settings.get("saml_enabled") and settings.get("idp_entity_id") and settings.get("sso_url")
                and settings.get("idp_certs"))


def _clean_cert(c: Any) -> Optional[str]:
    if not isinstance(c, str):
        return None
    c = re.sub(r"-----(BEGIN|END) CERTIFICATE-----", "", c)
    c = re.sub(r"\s+", "", c)
    try:
        der = base64.b64decode(c, validate=True)
    except ValueError:
        return None
    return c if 256 <= len(der) <= 8192 else None


def put_saml(conn: Any, changes: dict, actor: str, org_id: str = catalog.ORG_DEFAULT, *,
             admins: Iterable[str] = ()) -> bool:
    """Change SAML settings (only the keys given). True when something changed. Turning SAML on needs the IdP's
    entity id, SSO URL and at least one signing certificate that reads as an RSA key, and a break-glass account that is
    an active dashboard admin (the first time, every name in `admins` is marked break-glass), as for OIDC."""
    if not isinstance(changes, dict) or not changes or set(changes) - set(SAML_FIELDS):
        raise WorkspaceWriteError("SAML settings may only change: " + ", ".join(SAML_FIELDS))
    conn.execute("INSERT INTO cc_saml_settings (org_id) VALUES (%s) ON CONFLICT (org_id) DO NOTHING", (org_id,))
    conn.execute("SELECT 1 FROM cc_saml_settings WHERE org_id = %s FOR UPDATE", (org_id,))
    current = get_saml(conn, org_id)
    new = {k: current[k] for k in SAML_FIELDS}
    new.update(changes)
    for k, limit in _LIMITS.items():
        v = new[k]
        if not isinstance(v, str) or len(v) > limit or re.search(r"[\x00-\x1f\x7f]", v):
            raise WorkspaceWriteError(f"{k} must be at most {limit} printable characters")
    if not new["provider_name"].strip():
        raise WorkspaceWriteError("provider_name must not be empty")
    if not isinstance(new["saml_enabled"], bool):
        raise WorkspaceWriteError("saml_enabled must be true or false")
    certs = new["idp_certs"]
    if not isinstance(certs, list) or len(certs) > MAX_CERTS:
        raise WorkspaceWriteError(f"idp_certs must be a list of at most {MAX_CERTS} certificates")
    cleaned = [_clean_cert(c) for c in certs]
    if any(c is None for c in cleaned):
        raise WorkspaceWriteError("idp_certs: each entry must be a base64 DER X.509 certificate")
    new["idp_certs"] = list(dict.fromkeys(cleaned))
    if new["sso_url"] and not (new["sso_url"].startswith("https://") and idp_store.issuer_allowed(new["sso_url"])):
        raise WorkspaceWriteError("sso_url must be an https URL")
    if new["sp_entity_id"] and not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", new["sp_entity_id"]):
        raise WorkspaceWriteError("sp_entity_id must be a URI")
    if new["saml_enabled"]:
        if not (new["idp_entity_id"] and new["sso_url"] and new["idp_certs"]):
            raise WorkspaceWriteError("saml_incomplete: SAML needs idp_entity_id, sso_url and a signing certificate")
        if not idp.saml_check_certs(new["idp_certs"]):
            raise WorkspaceWriteError("idp_certs: no certificate reads as an RSA key of 2048 bits or more")
    changed = [k for k in SAML_FIELDS if new[k] != current[k]]
    if not changed:
        return False
    if "provider_name" in changed and conn.execute(
            "SELECT 1 FROM cc_principals WHERE source = %s LIMIT 1", (current["provider_name"],)).fetchone():
        raise WorkspaceWriteError("provider_in_use: principals from this provider exist; its name cannot change")
    if new["saml_enabled"] and not current["saml_enabled"]:
        usable = {n for n in admins if isinstance(n, str) and idp_store.USERNAME_RE.match(n)}
        have = lambda: {r[0] for r in conn.execute("SELECT username FROM cc_break_glass").fetchall()} & usable  # noqa: E731
        if not have():
            for name in sorted(usable):
                idp_store.set_break_glass(conn, name, True, actor)
        if not have():
            raise WorkspaceWriteError("no_break_glass: SAML cannot be turned on without a break-glass account that "
                                      "is an active dashboard admin")
    stored = {**new, "idp_certs": json.dumps(new["idp_certs"])}
    conn.execute(f"""UPDATE cc_saml_settings SET {', '.join(f'{k} = %s' for k in SAML_FIELDS)}, updated_at = NOW(),
                     updated_by = %s WHERE org_id = %s""", (*[stored[k] for k in SAML_FIELDS], actor, org_id))
    return True


def get_policy(conn: Any, org_id: str = catalog.ORG_DEFAULT) -> dict:
    row = conn.execute("SELECT require_mfa_claim, updated_at, updated_by FROM cc_sso_policy WHERE org_id = %s",
                       (org_id,)).fetchone()
    if row is None:
        return {"require_mfa_claim": False, "updated_at": None, "updated_by": "system"}
    return {"require_mfa_claim": bool(row[0]), "updated_at": row[1].isoformat(), "updated_by": row[2]}


def put_policy(conn: Any, require_mfa_claim: Any, actor: str, org_id: str = catalog.ORG_DEFAULT) -> bool:
    if not isinstance(require_mfa_claim, bool):
        raise WorkspaceWriteError("require_mfa_claim must be true or false")
    conn.execute("""INSERT INTO cc_sso_policy (org_id, require_mfa_claim, updated_by) VALUES (%s, %s, %s)
                    ON CONFLICT (org_id) DO UPDATE SET require_mfa_claim = EXCLUDED.require_mfa_claim,
                    updated_at = NOW(), updated_by = EXCLUDED.updated_by
                    WHERE cc_sso_policy.require_mfa_claim IS DISTINCT FROM EXCLUDED.require_mfa_claim""",
                 (org_id, require_mfa_claim, actor))
    return True


def claim_once(conn: Any, namespace: str, value: str, expires_epoch: int) -> bool:
    """Record `value` in the shared single-use table (`cc_single_use`, kind `nonce`, digest domain `namespace`) until
    `expires_epoch` (+ slack). True only for the call that inserted it: a replay (any replica) is False. An expired,
    not yet swept row counts as absent. The caller commits."""
    digest = hashlib.sha256(f"cc-single-use:{namespace}\0{value}".encode()).digest()[:16]
    row = conn.execute(
        """INSERT INTO cc_single_use (kind, value_digest, expires_at)
           VALUES ('nonce', %s, to_timestamp(%s))
           ON CONFLICT (kind, value_digest) DO UPDATE SET expires_at = EXCLUDED.expires_at
           WHERE cc_single_use.expires_at < NOW() RETURNING 1""",
        (digest, int(expires_epoch) + REPLAY_SLACK_S)).fetchone()
    return row is not None


def _first(attrs: dict, names: Iterable[str]) -> Optional[str]:
    for n in names:
        vals = attrs.get(n)
        if isinstance(vals, list) and vals and isinstance(vals[0], str) and vals[0].strip():
            return vals[0].strip()
    return None


def claims_of(validated: dict, settings: dict) -> dict:
    """The OIDC-shaped claims the shared provisioning takes: `sub` = NameID, `oid` = the configured subject attribute
    (so a SAML user links to the SCIM-provisioned principal with the same object id), email, name, username."""
    attrs = validated.get("attributes") or {}
    claims: dict = {"sub": validated["name_id"]}
    if settings.get("subject_attr"):
        oid = _first(attrs, [settings["subject_attr"]])
        if oid:
            claims["oid"] = oid
    for key, names in (("email", EMAIL_ATTRS), ("name", NAME_ATTRS), ("preferred_username", UPN_ATTRS)):
        v = _first(attrs, names)
        if v:
            claims[key] = v
    return claims


def amr_values(validated: dict) -> list:
    out: list = []
    for n in AMR_ATTRS:
        for v in (validated.get("attributes") or {}).get(n, []):
            out.append("mfa" if v == "multipleauthn" else v)
    return out
