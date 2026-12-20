"""Identity decisions (C3 R3) over the Rust core (`cc-identity`): a thin wrapper. ID-token validation, subject keys,
SCIM filters and patches, group mappings and secret checks are decided in Rust; this module builds the request, calls
`_core.identity_handle` and returns plain dicts. Every failure answers a refusal, never an exception and never a pass.

Contract 1 carries the identity ops (sent at version 1, answered exactly as before); contract 2 adds the Databricks
mirror's decisions (`uc_translate_grants`, `mirror_diff`), sent at MIRROR_CONTRACT. Contract 5 adds the A2A gateway's
identity artefacts (sent at DELEGATION_CONTRACT): delegation tickets (`ticket_new`, `ticket_hash`, `ticket_admit`),
pairwise ids, the signed delegation assertion (`assertion`, `verify_assertion`), the republished card's signature
(`card_sign`, `card_verify`) and the signing key's public JWK (`a2a_jwk`). Every contract 5 failure answers
`{"ok": False, "error", "reason", "refuse", "status"}`, so a caller that reads only `ok` refuses.

Handshake like `catalog._handshake`: a core that does not answer IDENTITY_CONTRACT denies everything
(`unsupported_core`); one that does not answer MIRROR_CONTRACT denies the mirror ops. Under CC_CORE_STRICT=1 a core
missing either raises ImportError at import."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from typing import Any, Optional

from context_compiler import _core

logger = logging.getLogger(__name__)

#: The cc-identity contract version the identity ops are sent at.
IDENTITY_CONTRACT = 1
#: The cc-identity contract version the Databricks mirror ops are sent at (the core answers [1, 2]).
MIRROR_CONTRACT = 2
#: The cc-identity contract version the A2A delegation ops are sent at (the core answers [1, 2, 3, 4, 5]).
DELEGATION_CONTRACT = 5
DELEGATION_OPS = ("ticket_new", "ticket_hash", "ticket_admit", "pairwise", "assertion", "verify_assertion",
                  "card_sign", "card_verify", "a2a_jwk")
UNSUPPORTED_CORE = "unsupported_core"


def _strict() -> bool:
    return os.environ.get("CC_CORE_STRICT", "").strip() == "1"


def _handshake(contract: int, what: str) -> bool:
    try:
        ok = contract in {int(v) for v in _core.identity_contracts()}
    except Exception:  # noqa: BLE001 - a core without the symbol, or an odd answer, does not speak the contract
        ok = False
    if not ok:
        msg = (f"context_compiler._core does not answer identity contract {contract}: {what} calls will "
               f"fail closed ({UNSUPPORTED_CORE}); rebuild it: cd python && python dev_build_core.py")
        if _strict():
            raise ImportError(msg + " [CC_CORE_STRICT=1]")
        logger.error(msg)
    return ok


_SUPPORTED = _handshake(IDENTITY_CONTRACT, "identity")
_SUPPORTED_MIRROR = _handshake(MIRROR_CONTRACT, "Databricks mirror")
_SUPPORTED_DELEGATION = _handshake(DELEGATION_CONTRACT, "A2A delegation")


def core_supports_contract() -> bool:
    """Whether the loaded core answers this module's contract (checked once at import)."""
    return _SUPPORTED


def handle(op: str, **fields: Any) -> dict:
    """One contract 1 request to the core. `{"ok": False, "error": ...}` on any failure (including
    `unsupported_core`)."""
    return _call(IDENTITY_CONTRACT, _SUPPORTED, op, fields)


def handle_mirror(op: str, **fields: Any) -> dict:
    """One contract 2 (Databricks mirror) request to the core; failures as `handle`."""
    return _call(MIRROR_CONTRACT, _SUPPORTED_MIRROR, op, fields)


def _call(contract: int, supported: bool, op: str, fields: dict) -> dict:
    if not supported:
        return {"ok": False, "error": UNSUPPORTED_CORE}
    try:
        out = json.loads(_core.identity_handle(json.dumps({**fields, "v": contract, "op": op})))
    except (TypeError, ValueError, OverflowError, RecursionError):
        return {"ok": False, "error": "invalid_request"}
    except Exception:  # noqa: BLE001 - fail closed on anything the binding raises
        return {"ok": False, "error": "engine_error"}
    return out if isinstance(out, dict) else {"ok": False, "error": "unreadable_answer"}


def jwt_validate(token: str, jwks: dict, issuer: str, audience: str, nonce: Optional[str] = None,
                 now: Optional[int] = None) -> dict:
    """`{"valid": True, "claims": {...}}` or `{"valid": False, "reason": ...}`."""
    fields: dict = {"token": token, "jwks": jwks, "issuer": issuer, "audience": audience,
                    "now": int(time.time()) if now is None else int(now)}
    if nonce is not None:
        fields["nonce"] = nonce
    out = handle("jwt_validate", **fields)
    if out.get("ok") and out.get("valid") is True and isinstance(out.get("claims"), dict):
        return {"valid": True, "claims": out["claims"]}
    return {"valid": False, "reason": str(out.get("reason") or out.get("error") or "invalid_token")}


def subject_key(claims: dict) -> Optional[str]:
    """The immutable external id (`oid` when present, else `sub`); None when neither is."""
    out = handle("subject_key", claims=claims)
    key = out.get("external_id")
    return key if out.get("ok") and isinstance(key, str) and key else None


def scim_filter(filter_str: str) -> dict:
    """`{"clauses": [{attr, value}]}` or `{"error": "invalid_filter"}`."""
    out = handle("scim_filter", filter=filter_str)
    if out.get("ok") and isinstance(out.get("clauses"), list):
        return {"clauses": out["clauses"]}
    return {"error": "invalid_filter"}


def scim_patch(resource: str, current: dict, operations: list) -> dict:
    """`{"next", "added_members", "removed_members"}` or `{"error": <code>}` (`invalid_patch`, `unsupported_path`)."""
    out = handle("scim_patch", resource=resource, current=current, operations=operations)
    if out.get("ok"):
        return {k: v for k, v in out.items() if k != "ok"}
    return {"error": str(out.get("error") or "invalid_patch")}


def mapped_memberships(groups: list, mappings: list) -> list:
    """`[{workspace, ws_role, via}]`; empty on any error."""
    out = handle("mapped_memberships", groups=groups, mappings=mappings)
    rows = out.get("memberships")
    return rows if out.get("ok") and isinstance(rows, list) else []


def mapped_memberships_or_none(groups: list, mappings: list) -> Optional[list]:
    """Like `mapped_memberships`, but None when the core errored (a caller can tell "no memberships" from "no answer")."""
    out = handle("mapped_memberships", groups=groups, mappings=mappings)
    rows = out.get("memberships")
    return rows if out.get("ok") and isinstance(rows, list) else None


def org_role(groups: list, role_mappings: list) -> str:
    """The highest role any group maps to; `viewer` on any error."""
    out = handle("org_role", groups=groups, role_mappings=role_mappings)
    role = out.get("role")
    return role if out.get("ok") and isinstance(role, str) and role else "viewer"


def secret_check(secret: str, hash_hex: str) -> bool:
    """Whether `secret` hashes to `hash_hex` (constant time, in Rust); False on any error."""
    out = handle("secret_check", secret=secret, hash=hash_hex)
    return out.get("ok") is True and out.get("matches") is True


def secret_hash(secret: str) -> str:
    """Lowercase SHA-256 hex of the secret (hashing is not a decision)."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def uc_translate_grants(securables: list, principals: dict) -> Optional[dict]:
    """The AQ grants, labels and unmatched principals Unity Catalog securables give (decided in Rust:
    `{"grants": [{principal, full_name, privilege}], "labels": [{full_name, label}], "unmatched": [{principal,
    grant_count}]}`; `privilege` is `browse` or `read`, never more; grants and labels only on 2- and 3-part full
    names, a catalog's landing on its schemas, and `read` only on 3-part ones; grants sorted by (full_name, principal), labels by (full_name, label),
    unmatched by principal). None on any error: the caller writes nothing."""
    out = handle_mirror("uc_translate_grants", securables=securables, principals=principals)
    keys = ("grants", "labels", "unmatched")
    if out.get("ok") is True and all(isinstance(out.get(k), list) for k in keys):
        return {k: out[k] for k in keys}
    return None


def mirror_diff(current: dict, desired: dict) -> Optional[dict]:
    """What turns a connector's current rows into the desired ones (decided in Rust: `{"add", "change", "remove"}`,
    each `{nodes, grants, labels}`, and `withdraw`; nodes keyed and sorted by source_full_name, grants by (full_name,
    principal), labels by (full_name, label)). None on any error: the caller writes nothing."""
    out = handle_mirror("mirror_diff", current=current, desired=desired)
    parts = ("add", "change", "remove")
    if (out.get("ok") is True and isinstance(out.get("withdraw"), bool)
            and all(isinstance(out.get(p), dict)
                    and all(isinstance(out[p].get(k), list) for k in ("nodes", "grants", "labels")) for p in parts)):
        return {k: out[k] for k in (*parts, "withdraw")}
    return None


# ---- contract 5: A2A delegation (AG8, AG9, AG16) ----

def _delegation_closed(code: str, status: int = 503) -> dict:
    return {"ok": False, "error": code, "reason": code, "refuse": code, "status": status}


def core_supports_delegation() -> bool:
    """Whether the loaded core answers identity contract 5 (checked once at import)."""
    return _SUPPORTED_DELEGATION


def handle_delegation(op: str, /, **fields: Any) -> dict:
    """One contract 5 request. Any failure (an unknown op, an old core, a binding error, the core's own refusal or
    error) answers with `ok` false; an error carries `reason`, `refuse` and `status` too."""
    if op not in DELEGATION_OPS:
        return _delegation_closed("unknown_op", 400)
    out = _call(DELEGATION_CONTRACT, _SUPPORTED_DELEGATION, op, fields)
    if out.get("ok") is not True and "error" in out:
        return _delegation_closed(str(out["error"]), 503 if out["error"] == UNSUPPORTED_CORE else 500)
    return out


def ticket_new() -> dict:
    """`{"ok": True, "ticket", "hash"}`: a fresh `cca2a_` ticket (only `hash` is stored)."""
    return handle_delegation("ticket_new")


def ticket_hash(ticket: Any) -> Optional[str]:
    """The stored form (SHA-256 hex) of a presented ticket; None when it is not a ticket's shape or on any error."""
    out = handle_delegation("ticket_hash", ticket=ticket)
    h = out.get("hash")
    return h if out.get("ok") is True and isinstance(h, str) else None


def ticket_admit(*, presented: Any, credential: dict, row: Optional[dict], epoch: int, now: int,
                 ancestors: Optional[list] = None) -> dict:
    """`{"ok": True, "chain", "depth", "task", "workspace"}` or `{"ok": False, "reason", "status"}` (AG8). `ancestors`:
    the rows of the row's lineage (`a2a_store.find_ticket`); a lineage ticket missing from them ends the ticket."""
    return handle_delegation("ticket_admit", presented=presented, credential=credential, row=row, epoch=epoch,
                             now=now, ancestors=list(ancestors or ()))


def pairwise(key_b64: str, agent: str, principal: str) -> Optional[str]:
    """The `ccp_` pairwise id of `principal` at `agent` under the install's pairwise key (`CC_A2A_PAIRWISE_KEY`, its
    own secret: ids survive a signing-key rotation); None on any error."""
    out = handle_delegation("pairwise", key=key_b64, agent=agent, principal=principal)
    i = out.get("id")
    return i if out.get("ok") is True and isinstance(i, str) else None


def assertion(**claims: Any) -> dict:
    """`{"ok": True, "assertion", "jti", "exp", "kid"}` (AG9): fields `seed` (the signing key), `pairwise_key`,
    `iss`, `agent`, `task`, `chain`, `subject`, `iat`, `ttl_s`, `jti?`."""
    return handle_delegation("assertion", **claims)


def verify_assertion(assertion_text: Any, keys: list, *, iss: str, aud: str, now: int) -> dict:
    """`{"ok": True, "claims", "chain", "ttl_s", "kid"}` or `{"ok": False, "refuse"}`."""
    return handle_delegation("verify_assertion", assertion=assertion_text, keys=keys,
                             expect={"iss": iss, "aud": aud, "now": now})


def card_sign(seed_b64: str, kid: str, card: Any) -> Optional[dict]:
    """The card with its signatures replaced by the install's (AG16); None on any error (serve no card)."""
    out = handle_delegation("card_sign", seed=seed_b64, kid=kid, card=card)
    c = out.get("card")
    return c if out.get("ok") is True and isinstance(c, dict) else None


def card_verify(card: Any, keys: list) -> dict:
    """`{"ok": True, "kid"}` or `{"ok": False, "refuse"}`."""
    return handle_delegation("card_verify", card=card, keys=keys)


def a2a_jwk(seed_b64: str) -> Optional[dict]:
    """The public JWK of the install's A2A signing key; None on any error."""
    out = handle_delegation("a2a_jwk", seed=seed_b64)
    j = out.get("jwk")
    return j if out.get("ok") is True and isinstance(j, dict) else None


# ---- contract 6: MFA, SAML 2.0 and workload identity (F-12, SAML SSO, AWS / OIDC workload tokens) ----

#: The cc-identity contract version the ops below are sent at (the core answers [1, 2, 3, 4, 5, 6]).
HARDENING_CONTRACT = 6
_SUPPORTED_HARDENING = _handshake(HARDENING_CONTRACT, "MFA, SAML and workload identity")


def core_supports_hardening() -> bool:
    """Whether the loaded core answers identity contract 6 (checked once at import)."""
    return _SUPPORTED_HARDENING


def handle6(op: str, **fields: Any) -> dict:
    """One contract 6 request; `{"ok": False, "error"}` on any failure (including `unsupported_core`)."""
    return _call(HARDENING_CONTRACT, _SUPPORTED_HARDENING, op, fields)


def _verdict(out: dict) -> dict:
    """`{"valid": True, ...}` or `{"valid": False, "reason"}`; any error is a refusal."""
    if out.get("ok") is True and out.get("valid") is True:
        return {k: v for k, v in out.items() if k != "ok"}
    return {"valid": False, "reason": str(out.get("reason") or out.get("error") or "invalid")}


def totp_new(issuer: str, account: str) -> Optional[dict]:
    """`{"secret" (base32), "uri" (otpauth)}`; None on any error."""
    out = handle6("totp_new", issuer=issuer, account=account)
    return {"secret": out["secret"], "uri": out["uri"]} if out.get("ok") is True and "secret" in out else None


def totp_verify(secret: str, code: str, now: Optional[int] = None, last_step: Optional[int] = None) -> dict:
    """`{"valid": True, "step"}` or `{"valid": False, "reason"}` (RFC 6238, window +-1, single use via `last_step`)."""
    fields: dict = {"secret": secret, "code": code, "now": int(time.time()) if now is None else int(now)}
    if last_step is not None:
        fields["last_step"] = int(last_step)
    return _verdict(handle6("totp_verify", **fields))


def recovery_new() -> Optional[dict]:
    """`{"codes", "hashes"}`: ten recovery codes (shown once) and their stored hashes; None on any error."""
    out = handle6("recovery_new")
    ok = out.get("ok") is True and isinstance(out.get("codes"), list) and isinstance(out.get("hashes"), list)
    return {"codes": out["codes"], "hashes": out["hashes"]} if ok else None


def recovery_check(code: str, hashes: list) -> Optional[int]:
    """The index of the stored hash `code` matches, else None (also on any error)."""
    out = handle6("recovery_check", code=code, hashes=list(hashes))
    i = out.get("index")
    return i if out.get("ok") is True and isinstance(i, int) and not isinstance(i, bool) else None


def mfa_asserted(amr: Optional[list] = None, acr: Optional[list] = None) -> bool:
    """Whether the identity provider asserted MFA (`amr` entries, `acr` / SAML context classes); False on any error."""
    out = handle6("mfa_asserted", amr=list(amr or ()), acr=list(acr or ()))
    return out.get("ok") is True and out.get("asserted") is True


def saml_id() -> Optional[str]:
    out = handle6("saml_id")
    return out["id"] if out.get("ok") is True and isinstance(out.get("id"), str) else None


def saml_request(id_: str, sp_entity_id: str, acs_url: str, destination: str, now: Optional[int] = None) -> Optional[str]:
    """The HTTP-Redirect `SAMLRequest` value (deflate + base64); None on any error."""
    out = handle6("saml_request", id=id_, sp_entity_id=sp_entity_id, acs_url=acs_url, destination=destination,
                  now=int(time.time()) if now is None else int(now))
    return out["saml_request"] if out.get("ok") is True and isinstance(out.get("saml_request"), str) else None


def saml_sp_metadata(sp_entity_id: str, acs_url: str) -> Optional[str]:
    out = handle6("saml_sp_metadata", sp_entity_id=sp_entity_id, acs_url=acs_url)
    return out["xml"] if out.get("ok") is True and isinstance(out.get("xml"), str) else None


def saml_idp_metadata(xml: str) -> dict:
    """`{"valid": True, entity_id, sso_url, certs, wants_signed_requests}` or `{"valid": False, "reason"}`."""
    return _verdict(handle6("saml_idp_metadata", xml=xml))


def saml_validate(response_b64: str, certs: list, *, sp_entity_id: str, acs_url: str, idp_entity_id: str,
                  in_response_to: str, now: Optional[int] = None) -> dict:
    """`{"valid": True, name_id, attributes, authn_context, assertion_id, not_on_or_after, ...}` or
    `{"valid": False, "reason"}`."""
    return _verdict(handle6("saml_validate", response=response_b64, certs=list(certs), sp_entity_id=sp_entity_id,
                            acs_url=acs_url, idp_entity_id=idp_entity_id, in_response_to=in_response_to,
                            now=int(time.time()) if now is None else int(now)))


def aws_check(method: str, url: str, body: str, headers: list, audience: str, now: Optional[int] = None) -> dict:
    """`{"valid": True, "replay": {url, headers, body, region, request_id}}` or `{"valid": False, "reason"}`."""
    return _verdict(handle6("aws_check", method=method, url=url, body=body, headers=[list(h) for h in headers],
                            audience=audience, now=int(time.time()) if now is None else int(now)))


def aws_identity(xml: str) -> dict:
    """`{"valid": True, "identity": {arn, account, kind, role_arn, session}}` or `{"valid": False, "reason"}`."""
    return _verdict(handle6("aws_identity", xml=xml))


def workload_check_mapping(mapping: dict) -> dict:
    """`{"valid": True}` or `{"valid": False, "reason"}` for an admin-supplied mapping row."""
    return _verdict(handle6("workload_check_mapping", mapping=mapping))


def workload_resolve(identity: dict, mappings: list) -> dict:
    """`{"valid": True, mapping_id, principal_id, workspace_id}` or `{"valid": False, "reason"}`."""
    return _verdict(handle6("workload_resolve", identity=identity, mappings=list(mappings)))


def saml_check_certs(certs: list) -> bool:
    """Whether at least one of the certificates (base64 DER) reads as an RSA key of 2048 bits or more."""
    out = handle6("saml_check_certs", certs=list(certs))
    n = out.get("usable")
    return out.get("ok") is True and isinstance(n, int) and not isinstance(n, bool) and n > 0


# ---- contract 7: automatic identity (directory sync, cc-identity::dirsync) ----

#: The cc-identity contract version the directory sync ops are sent at (the core answers [1, 2, 3, 4, 5, 6, 7]).
DIRSYNC_CONTRACT = 7
_SUPPORTED_DIRSYNC = _handshake(DIRSYNC_CONTRACT, "directory sync")


def core_supports_dirsync() -> bool:
    """Whether the loaded core answers identity contract 7 (checked once at import)."""
    return _SUPPORTED_DIRSYNC


def dirsync_plan(snapshot: dict, local: dict, mappings: list, settings: dict) -> dict:
    """The sync plan the core decides (`cc-identity::dirsync::plan`): `{"ok": True, "identities", "groups", "grants",
    "skipped", "notes", "summary", "cap", "applyable"}`, or `{"ok": False, "error"}` (never applied then)."""
    return _call(DIRSYNC_CONTRACT, _SUPPORTED_DIRSYNC, "dirsync_plan", {
        "snapshot": snapshot, "local": local, "mappings": mappings, "settings": settings})


def dirsync_graph(what: str, value: list) -> Optional[dict]:
    """One Microsoft Graph page's `value` normalised by the core; None on any error."""
    out = _call(DIRSYNC_CONTRACT, _SUPPORTED_DIRSYNC, "dirsync_graph", {"what": what, "value": value})
    return {k: v for k, v in out.items() if k != "ok"} if out.get("ok") is True else None


def dirsync_url_allowed(provider: str, url: str) -> bool:
    """Whether the core lets the sync call `url`: https on the provider's own hosts only. False on any error."""
    out = _call(DIRSYNC_CONTRACT, _SUPPORTED_DIRSYNC, "dirsync_url", {"provider": provider, "url": url})
    return out.get("ok") is True and out.get("allowed") is True

