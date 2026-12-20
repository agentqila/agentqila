"""Storage and calls of model connections and role bindings (master plan 4A, track E16).

Rust decides (`_core.models_op`, crate `cc-models`): what a valid connection is, what a model may be sent, whether a role
may be bound, what a call costs, which path serves a request, whether a small model is worth keeping. This module reads
and writes rows, resolves a credential REFERENCE at call time and makes the one content-free Test request. It never
stores a key, never logs one, and never sends any text but the synthetic word "ping".

A reference is `env:CC_MODEL_SECRET_<NAME>` (or a variable the operator listed in CC_MODEL_ENV_ALLOW) or `file:<path
inside CC_MODEL_SECRETS_DIR>`: the rule the OIDC, MCP, A2A and gateway references follow, decided in Rust
(`cc_safety::secret_ref`, reached through `models_op("credential_plan")`). It is checked when a connection is saved AND
again each time a stored reference is read; a refused one resolves to nothing, with the code
`credential_reference_not_allowed`. Test and Discover go out through the outbound URL guard (`outbound_url`: pinned
address, no redirects, no environment proxies) under the model-endpoint rule Rust decides (`cc_models::endpoint`,
`endpoint_address` below): the guard's rule, plus the loopback and private hosts or ranges the OPERATOR listed in
CC_MODEL_ENDPOINT_ALLOW for a shared install. The judge's own call (`eval_judge.HttpJudge`) honours the same list.

Stored bindings are not yet read by the judges, the proxy or the compressor: those keep following their existing
settings, which `effective()` shows as the role bindings in force (tracks E16b to E16d move them onto roles).
"""
from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from context_compiler import _core

CONN_COLS = ("connection_id", "name", "provider", "endpoint", "credential_ref", "data_class", "content_allowed", "models", "cost_table",
             "settings", "enabled", "last_test", "scope_kind", "scope_id", "org_id", "workspace_id", "rev", "created_at", "created_by",
             "updated_at", "updated_by")
BIND_COLS = ("binding_id", "role", "connection_id", "model", "fallback", "handling", "spend_cap_usd_day", "timeout_s", "enabled", "scope_kind",
             "scope_id", "org_id", "workspace_id", "rev", "created_at", "created_by", "updated_at", "updated_by")
EXTRA = ("region", "project", "api_version", "timeout_s")  # connection fields kept in `settings`


class ModelsError(Exception):
    """A refusal with a stable code, an HTTP status and optional field errors (content-free)."""

    def __init__(self, code: str, status: int = 422, errors: Optional[list] = None, message: str = ""):
        super().__init__(message or code)
        self.code, self.status, self.errors = code, status, errors or []


def op(name: str, payload: dict) -> Any:
    return json.loads(_core.models_op(name, json.dumps(payload, default=str)))


def schema() -> dict:
    return op("schema", {})


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


def _row(cols: tuple, r: Any) -> dict:
    d = dict(zip(cols, r))
    for k, v in list(d.items()):
        if hasattr(v, "isoformat"):
            d[k] = v.isoformat()
    return d


# ------------------------------------------------------------------------------------------------ connection <-> row

def to_rust(row: dict) -> dict:
    """A stored row as the connection object Rust validates (settings flattened)."""
    c = {"name": row["name"], "provider": row["provider"], "endpoint": row["endpoint"], "credential": row["credential_ref"],
         "data_class": row["data_class"], "content_allowed": row["content_allowed"], "models": row["models"], "cost_table": row["cost_table"],
         "enabled": row["enabled"]}
    c.update(row.get("settings") or {})
    return c


def _normalize(body: dict) -> dict:
    """Validate with Rust; raise ModelsError(field errors) or return the normalised connection."""
    r = op("validate_connection", {"connection": body})
    if not r["valid"]:
        raise ModelsError("invalid_connection", 422, r["errors"])
    return r["normalized"]


def _cols_from(n: dict) -> dict:
    return {"name": n["name"], "provider": n["provider"], "endpoint": n["endpoint"], "credential_ref": n["credential"], "data_class": n["data_class"],
            "content_allowed": n["content_allowed"], "models": json.dumps(n["models"]), "cost_table": json.dumps(n["cost_table"]),
            "settings": json.dumps({k: n[k] for k in EXTRA if k in n}), "enabled": n["enabled"]}


def get_connection(c: Any, connection_id: str) -> Optional[dict]:
    r = c.execute(f"SELECT {', '.join(CONN_COLS)} FROM cc_model_connections WHERE connection_id = %s", (connection_id,)).fetchone()
    return _row(CONN_COLS, r) if r else None


def list_connections(c: Any, viewer: dict) -> list:
    rows = [_row(CONN_COLS, r) for r in c.execute(f"SELECT {', '.join(CONN_COLS)} FROM cc_model_connections ORDER BY created_at, name").fetchall()]
    return [r for r in rows if op_visible(r, viewer)]


def op_visible(obj: dict, viewer: dict) -> bool:
    return bool(json.loads(_core.judge_op("scope_visible", json.dumps({"object": obj, "viewer": viewer})))["visible"])


def public(row: dict) -> dict:
    """A row for the API: the credential reference is shown (it is a name), and whether it resolves; never a value."""
    out = dict(row)
    out["credential_resolves"] = credential_resolves(row["credential_ref"])
    out["credential_error"] = credential_refusal(row["credential_ref"]) or None  # a stored reference the rule now refuses
    return out


def create_connection(c: Any, body: dict, *, scope: dict, actor: str) -> dict:
    n = _normalize(body)
    cols = _cols_from(n)
    cid = new_id("mc")
    try:
        c.execute("INSERT INTO cc_model_connections (connection_id, name, provider, endpoint, credential_ref, data_class, content_allowed, models, cost_table, "
                  "settings, enabled, scope_kind, scope_id, org_id, workspace_id, created_by, updated_by) "
                  "VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s,%s,%s,%s,%s,%s,%s)",
                  (cid, cols["name"], cols["provider"], cols["endpoint"], cols["credential_ref"], cols["data_class"], cols["content_allowed"], cols["models"],
                   cols["cost_table"], cols["settings"], cols["enabled"], scope["scope_kind"], scope["scope_id"], scope["org_id"], scope["workspace_id"], actor, actor))
    except Exception as e:
        if type(e).__name__ == "UniqueViolation":
            raise ModelsError("name_taken", 409, message="a connection with that name already exists here") from e
        raise
    return get_connection(c, cid)


def patch_connection(c: Any, connection_id: str, rev: int, body: dict, *, actor: str) -> dict:
    cur = get_connection(c, connection_id)
    if cur is None:
        raise ModelsError("not_found", 404)
    if int(cur["rev"]) != int(rev):
        raise ModelsError("rev_conflict", 409, message="the connection changed since you loaded it")
    merged = to_rust(cur)
    merged.update({k: v for k, v in body.items() if k in ("name", "provider", "endpoint", "credential", "data_class", "content_allowed", "models", "cost_table", "enabled", *EXTRA)})
    cols = _cols_from(_normalize(merged))
    c.execute("UPDATE cc_model_connections SET name=%s, provider=%s, endpoint=%s, credential_ref=%s, data_class=%s, content_allowed=%s, models=%s::jsonb, "
              "cost_table=%s::jsonb, settings=%s::jsonb, enabled=%s, rev=rev+1, updated_at=NOW(), updated_by=%s WHERE connection_id=%s",
              (cols["name"], cols["provider"], cols["endpoint"], cols["credential_ref"], cols["data_class"], cols["content_allowed"], cols["models"],
               cols["cost_table"], cols["settings"], cols["enabled"], actor, connection_id))
    return get_connection(c, connection_id)


def delete_connection(c: Any, connection_id: str) -> None:
    if c.execute("SELECT 1 FROM cc_model_bindings WHERE connection_id = %s LIMIT 1", (connection_id,)).fetchone():
        raise ModelsError("in_use", 409, message="a role is bound to this connection; unbind it first")
    c.execute("DELETE FROM cc_model_connections WHERE connection_id = %s", (connection_id,))


def record_test(c: Any, connection_id: str, result: dict) -> None:
    keep = {k: result[k] for k in ("ok", "error_class", "latency_bucket", "message") if k in result}
    keep["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    c.execute("UPDATE cc_model_connections SET last_test = %s::jsonb WHERE connection_id = %s", (json.dumps(keep), connection_id))


# ------------------------------------------------------------------------------------------------ bindings

def get_binding(c: Any, scope_kind: str, scope_id: str, role: str) -> Optional[dict]:
    r = c.execute(f"SELECT {', '.join(BIND_COLS)} FROM cc_model_bindings WHERE scope_kind = %s AND scope_id = %s AND role = %s", (scope_kind, scope_id, role)).fetchone()
    return _row(BIND_COLS, r) if r else None


def list_bindings(c: Any, viewer: dict) -> list:
    rows = [_row(BIND_COLS, r) for r in c.execute(f"SELECT {', '.join(BIND_COLS)} FROM cc_model_bindings ORDER BY role, scope_kind").fetchall()]
    return [r for r in rows if op_visible(r, viewer)]


def binding_for_rust(b: dict) -> dict:
    return {"role": b["role"], "connection_id": b["connection_id"], "model": b["model"], "fallback": b.get("fallback"), "handling": b["handling"],
            "spend_cap_usd_day": b.get("spend_cap_usd_day"), "timeout_s": b.get("timeout_s")}


def bind_verdict(c: Any, body: dict, policy: dict) -> dict:
    """Ask Rust whether this role may be bound; the connection rows are read here, the decision is Rust's."""
    cid = str(body.get("connection_id", ""))
    conn = get_connection(c, cid)
    if conn is None:
        raise ModelsError("connection_not_found", 404)
    fb = body.get("fallback") or None
    fconn = None
    if fb:
        fconn = get_connection(c, str(fb.get("connection_id", "")))
        if fconn is None:
            raise ModelsError("fallback_connection_not_found", 404)
    binding = {k: body.get(k) for k in ("role", "connection_id", "model", "handling", "spend_cap_usd_day", "timeout_s") if body.get(k) not in (None, "")}
    binding["fallback"] = fb
    v = op("role_bind", {"binding": binding, "connection": to_rust(conn), "fallback_connection": to_rust(fconn) if fconn else None, "policy": policy})
    return {"verdict": v, "binding": binding}


def set_binding(c: Any, body: dict, verdict: dict, *, scope: dict, actor: str) -> dict:
    b = verdict["binding"]
    handling = verdict["verdict"].get("handling") or "metadata_only"
    role = b["role"]
    cur = get_binding(c, scope["scope_kind"], scope["scope_id"], role)
    vals = (b["connection_id"], b.get("model", ""), json.dumps(b["fallback"]) if b.get("fallback") else None, handling, b.get("spend_cap_usd_day"),
            b.get("timeout_s"), bool(body.get("enabled", True)), actor)
    if cur is None:
        c.execute("INSERT INTO cc_model_bindings (binding_id, role, connection_id, model, fallback, handling, spend_cap_usd_day, timeout_s, enabled, scope_kind, "
                  "scope_id, org_id, workspace_id, created_by, updated_by) VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                  (new_id("mb"), role, vals[0], vals[1], vals[2], vals[3], vals[4], vals[5], vals[6], scope["scope_kind"], scope["scope_id"], scope["org_id"],
                   scope["workspace_id"], actor, actor))
    else:
        if "rev" in body and int(body["rev"]) != int(cur["rev"]):
            raise ModelsError("rev_conflict", 409, message="the binding changed since you loaded it")
        c.execute("UPDATE cc_model_bindings SET connection_id=%s, model=%s, fallback=%s::jsonb, handling=%s, spend_cap_usd_day=%s, timeout_s=%s, enabled=%s, "
                  "rev=rev+1, updated_at=NOW(), updated_by=%s WHERE binding_id=%s", (*vals, cur["binding_id"]))
    return get_binding(c, scope["scope_kind"], scope["scope_id"], role)


def delete_binding(c: Any, scope: dict, role: str) -> bool:
    return bool(c.execute("DELETE FROM cc_model_bindings WHERE scope_kind = %s AND scope_id = %s AND role = %s", (scope["scope_kind"], scope["scope_id"], role)).rowcount)


def bump_use(c: Any, workspace_id: str, role: str, connection_id: str, *, spent_usd: float = 0.0, fallback: bool = False, fail_open: bool = False) -> None:
    """Count one use (and money spent) for today; fallbacks and fail-open events are counted so they can be shown."""
    c.execute("INSERT INTO cc_model_use_day (workspace_id, day, role, connection_id, calls, spent_usd, fallbacks, fail_open) VALUES (%s, CURRENT_DATE, %s, %s, 1, %s, %s, %s) "
              "ON CONFLICT (workspace_id, day, role, connection_id) DO UPDATE SET calls = cc_model_use_day.calls + 1, "
              "spent_usd = cc_model_use_day.spent_usd + EXCLUDED.spent_usd, fallbacks = cc_model_use_day.fallbacks + EXCLUDED.fallbacks, "
              "fail_open = cc_model_use_day.fail_open + EXCLUDED.fail_open", (workspace_id, role, connection_id, max(0.0, spent_usd), int(fallback), int(fail_open)))


def use_today(c: Any, workspace_id: str) -> list:
    rows = c.execute("SELECT role, connection_id, calls, spent_usd, fallbacks, fail_open FROM cc_model_use_day WHERE workspace_id = %s AND day = CURRENT_DATE ORDER BY role",
                     (workspace_id,)).fetchall()
    return [dict(zip(("role", "connection_id", "calls", "spent_usd", "fallbacks", "fail_open"), r)) for r in rows]


# ------------------------------------------------------------------------------------------------ credentials and calls

def credential_plan(ref: Any) -> dict:
    """Rust's decision on one reference: `{ok, scheme: none|env|file, name|path}` or `{ok: False, code, message}`."""
    return op("credential_plan", {"ref": ref if isinstance(ref, str) else ""})


def credential_refusal(ref: Any) -> str:
    """The fixed code a reference is refused with (`credential_reference_not_allowed`, ...), or "" when it is allowed."""
    plan = credential_plan(ref)
    return "" if plan.get("ok") else str(plan.get("code") or "credential_reference_not_allowed")


def resolve_credential(ref: str, environ: Optional[dict] = None) -> str:
    """The value a reference points at, for one request. Never stored, logged or returned by any route. Rust decides
    what may be read (checked again here: a stored reference is not trusted); a refused reference reads nothing."""
    env = os.environ if environ is None else environ
    plan = credential_plan(ref)
    if not plan.get("ok"):
        return ""
    if plan.get("scheme") == "env":
        return (env.get(plan["name"]) or "").strip()
    if plan.get("scheme") == "file":
        try:
            with open(plan["path"], encoding="utf-8") as f:  # the resolved path inside CC_MODEL_SECRETS_DIR
                return f.read(8192).strip()
        except (OSError, ValueError):
            return ""
    return ""


def credential_resolves(ref: str) -> Optional[bool]:
    """None when there is no credential to resolve; else whether the reference currently points at a non-empty value."""
    return bool(resolve_credential(ref)) if ref else None


#: Operator variable (never a dashboard setting): the loopback or private hosts and CIDR ranges a model connection may
#: reach on a shared install. Read and decided in Rust (`cc_models::endpoint`).
ENDPOINT_ALLOW_ENV = "CC_MODEL_ENDPOINT_ALLOW"


def _endpoint_refused() -> Exception:
    from context_compiler import outbound_url
    return outbound_url.OutboundUrlError(outbound_url.REFUSED)


def endpoint_address(host: str, port: int) -> str:
    """The address to connect to for a model endpoint's host, decided in Rust (`models_op("endpoint_plan")` /
    `"endpoint_pick"`): the outbound URL guard's rule (link-local, unspecified, multicast and metadata never; on a
    shared install no loopback or private address) widened only by the operator's CC_MODEL_ENDPOINT_ALLOW. A literal is
    judged as it stands; a name is resolved here and EVERY answer must pass, then the first is used (the pin). Raises
    OutboundUrlError when refused (also when the core cannot answer) and OSError when the name does not resolve."""
    from context_compiler import outbound_url
    if not outbound_url._SUPPORTED:
        raise _endpoint_refused()
    shared = outbound_url._shared()
    try:
        plan = op("endpoint_plan", {"host": host or "", "shared": shared})
    except Exception:  # noqa: BLE001 - a core without the op decides nothing: refuse
        raise _endpoint_refused() from None
    if plan.get("plan") == "connect":
        return str(plan["address"])
    if plan.get("plan") != "resolve":
        raise _endpoint_refused()
    name = (host or "").lower().rstrip(".")
    answers = [info[4][0] for info in socket.getaddrinfo(name, port, type=socket.SOCK_STREAM)]
    try:
        got = op("endpoint_pick", {"host": host, "answers": answers, "shared": shared})
    except Exception:  # noqa: BLE001
        raise _endpoint_refused() from None
    if got.get("pick") == "address":
        return str(got["address"])
    if got.get("pick") == "none":
        raise OSError("no address")
    raise _endpoint_refused()


def endpoint_pin(url: Any) -> Optional[str]:
    """Check a model endpoint URL before it is called: http or https, a host, no user info, and a host the model-endpoint
    rule allows (`endpoint_address`). Returns the validated address, or None for a name that does not resolve now (the
    call itself then fails and reaches nothing). Raises OutboundUrlError when refused."""
    from context_compiler import outbound_url
    if not outbound_url._SUPPORTED or not isinstance(url, str):
        raise _endpoint_refused()
    text = _core.outbound_url_precheck(url)
    if text is None:
        raise _endpoint_refused()
    try:
        parts = urllib.parse.urlsplit(text)
        port, host = parts.port, parts.hostname or ""
        creds = bool(parts.username or parts.password)
    except ValueError:
        raise _endpoint_refused() from None
    try:
        plan = op("endpoint_plan", {"host": host, "shared": outbound_url._shared(), "scheme": parts.scheme, "has_credentials": creds})
    except Exception:  # noqa: BLE001
        raise _endpoint_refused() from None
    if plan.get("plan") not in ("connect", "resolve"):
        raise _endpoint_refused()
    try:
        return endpoint_address(host, port or (443 if parts.scheme == "https" else 80))
    except OSError:
        return None


def http_call(method: str, url: str, headers: dict, body: Optional[bytes], timeout: float) -> tuple:
    """(status, bytes) or raises _CallError with a short class name in `.kind`. No redirects. The call goes through the
    outbound URL guard (audit M8) under the model-endpoint rule (`endpoint_address`): the address is validated before
    and again at connect time (pinned), environment proxies are not used, and a refused address is `url_refused` with
    nothing sent."""
    from context_compiler import outbound_url
    try:
        endpoint_pin(url)
    except outbound_url.OutboundUrlError:
        raise _CallError("url_refused") from None
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    # a model endpoint answers where it is asked: no redirect is followed; each connection is pinned by the same rule
    opener = outbound_url.pinned_opener(follow_redirects=False, resolver=endpoint_address)
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.read(1 << 20)
    except outbound_url.OutboundUrlError:
        raise _CallError("url_refused") from None
    except urllib.error.HTTPError as e:
        return e.code, e.read(1 << 16)
    except TimeoutError as e:
        raise _CallError("timeout") from e
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", None)
        kind = "timeout" if isinstance(reason, TimeoutError) else "refused" if isinstance(reason, ConnectionRefusedError) else "network"
        raise _CallError(kind) from e
    except OSError as e:
        raise _CallError("timeout" if "timed out" in str(e) else "network") from e


class _CallError(Exception):
    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


def _auth_headers(plan: dict, environ: Optional[dict]) -> tuple:
    """(headers, missing_credential). The credential is resolved here, put in one header and goes nowhere else."""
    headers = dict(plan.get("headers") or {})
    auth = plan.get("auth") or {}
    if auth.get("scheme") == "none" or not auth.get("header"):
        return headers, False
    secret = resolve_credential(plan.get("credential", ""), environ)
    if not secret:
        return headers, True
    headers[auth["header"]] = f"Bearer {secret}" if auth["scheme"] == "bearer" else secret
    return headers, False


def run_test(conn_row: dict, model: str, *, environ: Optional[dict] = None, http: Callable = http_call) -> dict:
    """The content-free Test: one synthetic request to the connection's own endpoint. The answer is an error class and a latency
    bucket, never the reply text, and never the key."""
    plan = op("test_plan", {"connection": to_rust(conn_row), "model": model})
    if not plan.get("supported") and plan.get("reason") == "connection_invalid" and plan.get("errors"):
        first = plan["errors"][0]  # for example a stored credential reference the rule now refuses: nothing is read or sent
        return {"ok": False, "error_class": first.get("code", "connection_invalid"), "latency_bucket": "", "message": first.get("message", ""),
                "reason": "connection_invalid"}
    if not plan.get("supported"):
        return {"ok": False, "error_class": "not_testable", "latency_bucket": "", "message": plan.get("note") or "This connection cannot be tested here.",
                "reason": plan.get("reason", "")}
    headers, missing = _auth_headers(plan, environ)
    if missing:
        return {"ok": False, "error_class": "credential_missing", "latency_bucket": "",
                "message": f"The credential reference {plan.get('credential')} does not point at a value on this server."}
    t0 = time.monotonic()
    status, err = None, ""
    try:
        status, _ = http(plan["method"], plan["url"], headers, json.dumps(plan["body"]).encode(), float(plan.get("timeout_s", 20)))
    except _CallError as e:
        err = e.kind
    ms = (time.monotonic() - t0) * 1000
    return op("classify_test", {"status": status, "error": err, "latency_ms": ms})


def discover(conn_row: dict, *, environ: Optional[dict] = None, http: Callable = http_call) -> dict:
    """List the models a connection offers (Ollama /api/tags, OpenAI-compatible /v1/models). Local and private endpoints only
    ever answer for their own connection; nothing is scanned."""
    n = op("validate_connection", {"connection": to_rust(conn_row)})
    if not n["valid"]:
        raise ModelsError("invalid_connection", 422, n["errors"])
    kind = next((p["discovery"] for p in schema()["providers"] if p["id"] == conn_row["provider"]), "none")
    if kind == "none":
        return {"models": [], "supported": False}
    ep = n["effective_endpoint"]
    path = "/api/tags" if kind == "ollama_tags" else "/v1/models"
    headers = {}
    if conn_row["credential_ref"] and kind == "openai_models":
        secret = resolve_credential(conn_row["credential_ref"], environ)
        if secret:
            headers["authorization"] = f"Bearer {secret}"
    try:
        status, raw = http("GET", ep + path, headers, None, 10.0)
    except _CallError as e:
        return {"models": [], "supported": True,
                "error_class": "timeout" if e.kind == "timeout" else "endpoint_refused" if e.kind == "url_refused" else "unreachable"}
    if status != 200:
        return {"models": [], "supported": True, "error_class": op("classify_test", {"status": status, "latency_ms": 0})["error_class"]}
    try:
        body = json.loads(raw)
    except ValueError:
        return {"models": [], "supported": True, "error_class": "bad_response"}
    return {"models": op("parse_discovery", {"kind": kind, "body": body})["models"], "supported": True}


def probe_local_ollama(http: Callable = http_call) -> dict:
    """Is an Ollama listening on this machine? Loopback only, one fixed address, never a network scan."""
    stub = {"name": "local", "provider": "ollama", "endpoint": "http://localhost:11434", "credential_ref": "", "data_class": "local", "content_allowed": "none",
            "models": [], "cost_table": {}, "settings": {}, "enabled": True}
    return discover(stub, http=http)


# ------------------------------------------------------------------------------------------------ serving a request

class CallFailure(Exception):
    """Raised by a role's call when the model could not be used. `status` is one of timeout, error, unhealthy, over_budget, guard_denied."""

    def __init__(self, status: str = "error"):
        super().__init__(status)
        self.status = status


def run_with_fallback(role: str, primary: Callable[[], Any], fallback: Optional[Callable[[], Any]] = None, *, count: Optional[Callable[..., None]] = None) -> dict:
    """Serve one request for a role: the primary model, else the fallback, else the role's own failure path (Rust decides which:
    the deterministic path for Compressor, Classifier, Router and Embedder, skip for the Judge, the error for Upstream). A model
    failure never raises out of here for a role that fails open. `count(kind)` is told `fallback` or `fail_open` for the
    counters. Returns {"action", "value", "reason"}; `value` is None unless a model answered."""
    def attempt(fn: Callable[[], Any]) -> tuple:
        try:
            return "ok", fn()
        except CallFailure as e:
            return e.status if e.status in ("timeout", "error", "unhealthy", "over_budget", "guard_denied") else "error", None
        except TimeoutError:
            return "timeout", None
        except Exception:
            return "error", None

    p_status, p_val = attempt(primary)
    if p_status == "ok":
        return {"action": "use_primary", "value": p_val, "reason": "ok"}
    f_status, f_val = attempt(fallback) if fallback is not None else ("none", None)
    d = op("resolve_attempt", {"role": role, "primary": p_status, "fallback": f_status})
    if count is not None and d.get("counted"):
        count("fallback" if d["action"] == "use_fallback" else "fail_open")
    return {"action": d["action"], "value": f_val if d["action"] == "use_fallback" else None, "reason": d["reason"]}


# ------------------------------------------------------------------------------------------------ the settings, as roles

def effective(values: dict, sources: dict, policy: Optional[dict] = None) -> dict:
    """The role bindings in force today, derived from the existing settings (which stay the inputs and keep winning)."""
    payload: dict = {"values": values, "sources": sources}
    if policy is not None:
        payload["policy"] = policy
    return op("effective_bindings", payload)


def settings_values(environ: Optional[dict] = None, stored_judging: Optional[dict] = None, ceiling: str = "content") -> tuple:
    """(values, sources) of every setting the wrapper reads, resolved by their owners: the evaluation-judging registry
    (`eval_judging.resolve`), the instance settings (`instance_settings.effective`) and CC_UPSTREAM."""
    from context_compiler import eval_judging as ejs, instance_settings as iset
    env = os.environ if environ is None else environ
    resolved = ejs.resolve(stored_judging or {}, env, ceiling)
    values = ejs.values_of(resolved)
    sources = {r["name"]: {"env var": "env", "ui": "stored"}.get(r.get("source", ""), "default") for r in resolved}
    for name in ("CC_CLARITY_JUDGE_URL", "CC_CLARITY_JUDGE_MODEL", "CC_CLARITY_JUDGE_TIMEOUT_S"):
        values[name] = iset.effective(name, env)
        sources[name] = "env" if (env.get(name) or "").strip() else "default"
    up = (env.get("CC_UPSTREAM") or "").strip()
    values["CC_UPSTREAM"] = up or "https://api.anthropic.com"
    sources["CC_UPSTREAM"] = "env" if up else "default"
    return values, sources
