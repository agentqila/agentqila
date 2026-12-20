"""Host glue for extensions. Rust (`cc_ext`, through `_core.ext_op`) decides every verdict: manifest validation, permission
risk, hashes and signatures, the lifecycle, the signed call, the response schema, the egress check, what a failure does, the
conformance cases and their grading. This module only does what a host must: read the environment and the files, make the HTTP
call (the same pinned, no-redirect opener the alert channels use), keep time. It never logs a secret or a response body."""
from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping, Optional

from context_compiler import _core
from context_compiler import rule_actions as _ra
from context_compiler.outbound_url import _shared

MAX_READ = 65_537


def op(name: str, payload: Optional[dict] = None) -> Any:
    return json.loads(_core.ext_op(name, json.dumps(payload or {}, default=str)))


def schema() -> dict:
    return op("schema")


def shared_mode() -> bool:
    return bool(_shared())


def flags(env: Optional[Mapping[str, str]] = None, shared: Optional[bool] = None) -> dict:
    """The two feature flags, decided by the Feature Map (the same answer the Admin Features page shows)."""
    from context_compiler import features
    sh = shared_mode() if shared is None else bool(shared)
    st = {r["id"]: r["enabled"] for r in features.states(features.state_input(sh, env, ["CC_EXTENSIONS", "CC_EXTENSIONS_REMOTE"]))
          if r["id"] in ("extensions", "extensions_remote")}
    return {"extensions": bool(st.get("extensions")), "extensions_remote": bool(st.get("extensions_remote"))}


def http_call(method: str, url: str, headers: dict, body: str, timeout_s: float, max_bytes: int = MAX_READ) -> tuple:
    """(status, body_text, elapsed_ms); status 0 when nothing answered; a timeout is (0, "timeout", ms). The opener never
    follows a redirect, so a 30x is returned as is and no hop escapes the egress check."""
    t0 = time.monotonic()
    ms = lambda: int((time.monotonic() - t0) * 1000)  # noqa: E731
    try:
        data = body.encode() if method == "POST" else None
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", **headers}, method=method)
        with _ra._OPENER.open(req, timeout=timeout_s) as r:
            return int(r.status), r.read(max_bytes).decode("utf-8", "replace"), ms()
    except urllib.error.HTTPError as e:
        try:
            return int(e.code), e.read(MAX_READ).decode("utf-8", "replace"), ms()
        except Exception:
            return int(e.code), "", ms()
    except (socket.timeout, TimeoutError):
        return 0, "timeout", ms()
    except urllib.error.URLError as e:
        return 0, ("timeout" if isinstance(e.reason, (socket.timeout, TimeoutError)) else "network"), ms()
    except Exception:
        return 0, "network", ms()


def resolve_secret(reference: str, env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    from context_compiler import integrations_core as ic
    return ic.resolve_secret(reference, env)


def run_conformance(kind: str, endpoint: str, secret: str, ext_id: str, timeout_ms: int = 2000, call: Callable = http_call) -> dict:
    """Run the conformance suite against a live server: Rust lists the (signed) calls and grades each answer."""
    base = endpoint.rstrip("/")
    results = []
    for c in op("conformance_plan", {"kind": kind, "secret": secret, "extension": ext_id, "now": int(time.time())}):
        status, body, ms = call(c["method"], base + c["path"], c["headers"], c["body"], timeout_ms / 1000.0)
        results.append(op("conformance_grade", {"kind": kind, "extension": ext_id, "case": c["name"], "status": status, "body": body,
                                                "elapsed_ms": ms, "timeout_ms": timeout_ms}))
    return op("conformance_report", {"results": results})


def invoke(manifest: dict, group: str, data: dict, *, env: Optional[Mapping[str, str]] = None, shared: Optional[bool] = None,
           call: Callable = http_call, now: Optional[int] = None, call_id: str = "", attempt: int = 1) -> dict:
    """One governed call to an out-of-process extension. Returns `{outcome, action, result?, error_class}` where `action` is what the
    request path does: `proceed` (use `result`), `skip` (carry on without it), `retry`, `dead_letter` or `block` (audit sink fail-closed
    only). Never raises, never blocks longer than the manifest timeout."""
    sh = shared_mode() if shared is None else bool(shared)
    kind = manifest["kind"]
    remote = manifest.get("remote") or {}
    fm = "closed" if remote.get("failure_mode") == "closed" else "open"

    def fail(outcome: str) -> dict:
        step = op("remote_failure", {"kind": kind, "failure_mode": fm, "outcome": outcome, "attempt": attempt,
                                     "first_at_ms": 0, "now_ms": 0, "jitter_seed": 0})
        return {"outcome": outcome, **step}

    hosts = [p.split(":", 1)[1] for p in manifest.get("permissions", []) if p.startswith("egress:")]
    ts = int(time.time()) if now is None else now
    cid = call_id or f"call-{ts}-{os.urandom(4).hex()}"
    prep = op("remote_prepare", {"kind": kind, "extension": manifest["id"], "call_id": cid, "ts": ts, "group": group, "data": data,
                                 "permissions": manifest.get("permissions", []), "content_allowed": False})
    if not prep.get("ok"):
        return {"outcome": "refused", "action": "skip", "reason": prep.get("code", "refused"), "error_class": "refused"}
    path = {"connector": "/v1/event", "judge": "/v1/judge", "enrichment": "/v1/enrich"}[kind]
    url = remote["endpoint"].rstrip("/") + path
    if not op("remote_egress", {"hosts": hosts, "url": url, "shared": sh}).get("ok"):
        return fail("refused")
    secret = resolve_secret(remote.get("secret_ref", ""), env)
    if not secret:
        return fail("refused")
    body = json.dumps(prep["body"], separators=(",", ":"))
    hdr = op("remote_headers", {"secret": secret, "ts": ts, "call_id": cid, "body": body})
    status, text, _ms = call("POST", url, hdr, body, int(remote.get("timeout_ms", 2000)) / 1000.0)
    if status == 0:
        return fail("timeout" if text == "timeout" else "network")
    verdict = op("remote_response", {"kind": kind, "status": status, "body": text, "extension": manifest["id"]})
    if verdict["ok"]:
        return {"outcome": "ok", "action": "proceed", "result": verdict["result"], "error_class": ""}
    return fail(f"http:{status}" if not (200 <= status < 300) else "bad_response")
