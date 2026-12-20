"""The judge's model comes from MODEL CONNECTIONS, role `judge`, and from nowhere else (owner rule, 2026-11-22).

A judge definition no longer names a provider or a model (a body with provider `default` is the normal case). At run time this
module reads the stored bindings visible to the workspace, asks Rust (`models_op("resolve_role")`) which connection and model serves
the role (narrowest scope wins), and overlays the answer onto the settings-shaped `jvalues` the engine already understands, so the
one place a provider is reached (`default_client_factory`) is unchanged. When no binding is stored the Settings > Evaluation values
(the `settings:judge` instance binding that Model connections already shows) stay in force.

This module reads rows and maps fields. Which binding wins, the price and the fallback are Rust's. A credential is a REFERENCE
(`env:CC_MODEL_SECRET_<NAME>` or `file:<path inside CC_MODEL_SECRETS_DIR>`; `models_store.resolve_credential`): an env reference names the variable the client reads, a file reference is read here into a private
copy of the environment under a fixed name. No key is stored, logged or put in a judge body.
"""
from __future__ import annotations

import json
from typing import Any, Optional

from context_compiler import models_store as ms

#: The name a `file:` credential is carried under in the judge's private copy of the environment. It has the model-credential
#: prefix, so the judge builder's check of the key variable name accepts it.
KEY_ENV = "CC_MODEL_SECRET_JUDGE_BOUND_FILE"
#: What the key variable is set to when the bound connection's stored reference is refused: not a variable name at all
#: (so no prefix or operator listing can ever allow it), and the judge builder raises `credential_reference_not_allowed`.
REFUSED_KEY_ENV = "credential-reference-not-allowed"


def _bindings(c: Any, ws: str, org: str, dept: str) -> list:
    rows = c.execute(
        "SELECT " + ", ".join(ms.BIND_COLS) + " FROM cc_model_bindings WHERE role = 'judge' AND enabled AND "
        "((scope_kind = 'workspace' AND scope_id = %s) OR (scope_kind = 'org' AND scope_id = %s) OR (scope_kind = 'department' AND scope_id = %s) "
        "OR scope_kind = 'system')", (ws, org or "", dept or "")).fetchall()
    return [ms._row(ms.BIND_COLS, r) for r in rows]


def resolve(c: Any, ws: str, org: str = "", dept: str = "") -> dict:
    """What Rust says serves the judge role for this workspace: `{found: bool, ...}`; `found: false` means use Settings."""
    try:
        bs = _bindings(c, ws, org, dept)
        conns = {}
        for b in bs:
            for cid in (b["connection_id"], (b.get("fallback") or {}).get("connection_id")):
                if cid and cid not in conns:
                    row = ms.get_connection(c, cid)
                    if row:
                        conns[cid] = {**ms.to_rust(row), "connection_id": cid}
        c.commit()
    except Exception:
        c.rollback()
        return {"found": False, "code": "unreadable"}
    if not bs:
        return {"found": False, "code": "no_binding"}
    return ms.op("resolve_role", {"role": "judge", "bindings": [ms.binding_for_rust(b) | {"scope_kind": b["scope_kind"], "binding_id": b["binding_id"], "enabled": b["enabled"]} for b in bs],
                                  "connections": list(conns.values())})


def overlay(res: dict, jvalues: dict, environ: dict) -> tuple:
    """(jvalues, environ, jmodel) with the resolved binding applied. Unchanged values when nothing was found."""
    if not res.get("found"):
        return jvalues, environ, {"source": "settings", "found": False}
    jv, env = dict(jvalues), dict(environ)
    prov = "anthropic" if res["provider"] == "anthropic" else "openai_compatible"  # the Settings provider name (a bare "openai" has no price rule)
    jv.update({"judge_provider": prov, "judge_model": res["model"], "judge_base_url": res.get("endpoint") or "",
               "judge_price_in": "" if res.get("price_in") is None else str(res["price_in"]),
               "judge_price_out": "" if res.get("price_out") is None else str(res["price_out"])})
    # The stored reference is decided again by Rust's rule; this module never parses it. Whatever the outcome, the
    # Settings key variable is replaced: a key meant for the Settings judge is never sent to a connection's endpoint.
    ref = res.get("credential_ref") or ""
    try:
        plan = ms.credential_plan(ref) if isinstance(ref, str) else {"ok": False}
    except Exception:
        plan = {"ok": False}
    if not plan.get("ok"):
        jv["judge_key_env"] = REFUSED_KEY_ENV  # the judge builder refuses it with the code; nothing is read or sent
    elif plan.get("scheme") == "env":
        jv["judge_key_env"] = plan["name"]
    elif plan.get("scheme") == "file":
        env[KEY_ENV] = ms.resolve_credential(ref, env)
        jv["judge_key_env"] = KEY_ENV
    else:
        jv["judge_key_env"] = ""
    info = {"source": "binding", "found": True, "connection_id": res["connection_id"], "scope_kind": res.get("scope_kind"), "provider": res["provider"],
            "model": res["model"], "handling": res.get("handling"), "data_class": res.get("data_class"), "timeout_s": res.get("timeout_s"),
            "spend_cap_usd_day": res.get("spend_cap_usd_day"), "fallback": res.get("fallback")}
    return jv, env, info


def fallback_values(info: dict, jvalues: dict, environ: dict) -> Optional[tuple]:
    """(jvalues, environ) for the role's fallback model, or None when the binding names none."""
    fb = (info or {}).get("fallback")
    if not fb:
        return None
    jv, env, _ = overlay({"found": True, **fb}, jvalues, environ)
    return jv, env
