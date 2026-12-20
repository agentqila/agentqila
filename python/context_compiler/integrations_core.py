"""Host glue for the connector framework. Rust (`cc_integrations`, through `_core.integrations_op`) decides every verdict:
the schema, validation, secret-reference rules, the egress check, the envelope, the retry plan, buffer admission, dead
letters, health and the Test classification. This module only does what a host must: read the environment and files a
reference names, make the HTTP call (through the same pinned, no-redirect opener the alert channels use), keep time and
sleep. It never logs a secret, a URL or a response body.
"""
from __future__ import annotations

import json
import os
import socket
import smtplib
import ssl
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple, Optional

from context_compiler import _core
from context_compiler import instance_settings as _is
from context_compiler import rule_actions as _ra
from context_compiler.outbound_url import _shared

FLAG = "CC_CONNECTORS"
SECRET_MAX_BYTES = 65_536
POST_TIMEOUT_S = 10.0
#: kinds delivered through a Rust `wire` plan (E5); the E4 alert kinds keep their envelope path for Test.
WIRE_KINDS = frozenset({"siem_webhook", "siem_splunk_hec", "siem_file", "alert_pagerduty", "alert_opsgenie", "alert_email"})


def op(name: str, payload: Optional[dict] = None) -> Any:
    return json.loads(_core.integrations_op(name, json.dumps(payload or {}, default=str)))


def schema() -> dict:
    return op("schema")


def shared_mode() -> bool:
    return bool(_shared())


def flag_on(env: Optional[Mapping[str, str]] = None) -> bool:
    """The `connectors` flag: Rust decides (auto = on in a local install, off in a shared one)."""
    return bool(op("flag_on", {"setting": _is.effective(FLAG, env), "shared": shared_mode()}))


def resolve_secret(reference: str, env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The value a reference names, or None (unset, unreadable, too large, or not a reference). Never raises, never logs."""
    plan = op("resolve_ref", {"reference": reference})
    if not plan.get("ok"):
        return None
    try:
        if plan["scheme"] == "env":
            v = (os.environ if env is None else env).get(plan["name"])
            return v.strip() if v and v.strip() else None
        p = Path(plan["name"])
        if not p.is_file() or p.stat().st_size > SECRET_MAX_BYTES:
            return None
        v = p.read_text(encoding="utf-8").strip()
        return v or None
    except (OSError, UnicodeError):
        return None


def resolved_target(kind: str, config: dict, env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The URL a connector calls: its `url`/`endpoint`, or the value behind its `webhook_url` reference."""
    if kind.startswith("usage_pull_"):
        return str(op("pull_target", {"kind": kind, "config": config})) or None
    for f in ("url", "endpoint"):
        if config.get(f):
            return str(config[f])
    ref = config.get("webhook_url")
    return resolve_secret(ref, env) if ref else None


def resolved_headers(config: dict, env: Optional[Mapping[str, str]] = None) -> Optional[dict]:
    """Header name -> value from the references; None when any reference cannot be read (the call is then not made)."""
    out = {}
    for name, ref in (config.get("headers") or {}).items():
        v = resolve_secret(ref, env)
        if v is None or any(c in v for c in "\r\n"):
            return None
        out[name] = v
    return out


class Raw(NamedTuple):
    """A body that is not JSON (NDJSON, CEF, a Splunk HEC stream): bytes and their content type."""
    data: bytes
    content_type: str


def post_once(url: str, headers: dict, body: Any, timeout: float = POST_TIMEOUT_S) -> tuple:
    """One POST: (outcome, latency_ms) with outcome `ok`, `http:<status>`, `timeout`, `network` or `refused`. The egress
    check runs first and the opener never follows a redirect (a 30x is `http:30x`, not retryable), so every hop was checked."""
    t0 = time.monotonic()
    if not op("check_target", {"url": url, "shared": shared_mode()}).get("ok"):
        return "refused", 0
    try:
        data, ctype = (body.data, body.content_type) if isinstance(body, Raw) else (json.dumps(body).encode(), "application/json")
        req = urllib.request.Request(url, data=data, headers={"Content-Type": ctype, **headers}, method="POST")
        with _ra._OPENER.open(req, timeout=timeout) as r:
            r.read(1024)
            return ("ok" if 200 <= int(r.status) < 300 else f"http:{r.status}"), int((time.monotonic() - t0) * 1000)
    except urllib.error.HTTPError as e:
        return f"http:{e.code}", int((time.monotonic() - t0) * 1000)
    except (socket.timeout, TimeoutError):
        return "timeout", int((time.monotonic() - t0) * 1000)
    except urllib.error.URLError as e:
        return ("timeout" if isinstance(e.reason, (socket.timeout, TimeoutError)) else "network"), int((time.monotonic() - t0) * 1000)
    except Exception:
        return "network", int((time.monotonic() - t0) * 1000)


MAX_GET_BYTES = 16 * 1024 * 1024


class Got(NamedTuple):
    """One GET: the outcome in Rust's words, the time, the provider's Retry-After in seconds (or None) and the body text."""
    outcome: str
    ms: int
    retry_after_s: Optional[float]
    body: str


def _retry_after(h: Any) -> Optional[float]:
    """The Retry-After header as seconds (a number, or an HTTP date); None when absent or unreadable."""
    v = (h.get("Retry-After") if h is not None else None) or ""
    try:
        return max(0.0, float(v))
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        return max(0.0, parsedate_to_datetime(v).timestamp() - time.time())
    except Exception:
        return None


def get_once(url: str, headers: dict, timeout: float = 30.0) -> Got:
    """One GET with the same egress check and pinned, no-redirect opener as `post_once`. The body is read only for a 2xx (and
    at most MAX_GET_BYTES); an error answer is classified by its status and `Retry-After`, never read or logged."""
    t0 = time.monotonic()
    ms = lambda: int((time.monotonic() - t0) * 1000)  # noqa: E731
    if not op("check_target", {"url": url, "shared": shared_mode()}).get("ok"):
        return Got("refused", 0, None, "")
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json", **headers}, method="GET")
        with _ra._OPENER.open(req, timeout=timeout) as r:
            if not 200 <= int(r.status) < 300:
                return Got(f"http:{r.status}", ms(), _retry_after(r.headers), "")
            data = r.read(MAX_GET_BYTES + 1)
            if len(data) > MAX_GET_BYTES:
                return Got("network", ms(), None, "")
            return Got("ok", ms(), None, data.decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return Got(f"http:{e.code}", ms(), _retry_after(e.headers), "")
    except (socket.timeout, TimeoutError):
        return Got("timeout", ms(), None, "")
    except urllib.error.URLError as e:
        return Got("timeout" if isinstance(e.reason, (socket.timeout, TimeoutError)) else "network", ms(), None, "")
    except Exception:
        return Got("network", ms(), None, "")


def run_test(kind: str, config: dict, env: Optional[Mapping[str, str]] = None,
             post: Callable = post_once) -> dict:
    """The Test operation: one synthetic marker event, the status code back and nothing else. Answers
    `{ok, latency_bucket, error_class}`; content-free by construction (Rust classifies, the destination's reply is never read)."""
    if kind.startswith("usage_pull_"):
        from context_compiler import usage_pull
        return usage_pull.test_connection(kind, config, env)
    if kind in WIRE_KINDS:
        return run_test_wire(kind, config, env, post)
    plan = op("test_plan", {"kind": kind, "config": config, "shared": shared_mode()})
    if not plan.get("ok"):
        return {"ok": False, "latency_bucket": "lt_100ms", "error_class": plan.get("error_class", "unknown")}
    url = plan.get("url") or resolved_target(kind, config, env)
    headers = resolved_headers(config, env)
    if not url or headers is None:
        return {"ok": False, "latency_bucket": "lt_100ms", "error_class": "secret_unavailable"}
    body = plan["envelope"]["body"] if plan.get("mode") == "post" else {"resourceLogs": []}
    outcome, ms = post(url, headers, body)
    return op("test_result", {"outcome": outcome, "latency_ms": ms})


def deliver(kind: str, config: dict, event: dict, *, failure_mode: str = "fail_open", env: Optional[Mapping[str, str]] = None,
            post: Callable = post_once, sleep: Callable = time.sleep, now_ms: Callable = lambda: int(time.time() * 1000),
            jitter: Callable = lambda: int.from_bytes(os.urandom(4), "big"), connector_id: str = "") -> dict:
    """Deliver one event with Rust's retry plan. Returns `{delivered, attempts, error_class, dead_letter?}`; a dead letter is the
    metadata-only record Rust built (the caller stores it). Never raises."""
    env_ = op("envelope", {"kind": kind, "config": config, "event": event})
    url = resolved_target(kind, config, env)
    headers = resolved_headers(config, env)
    if url is None or headers is None:
        return _dead(connector_id, event, "refused", "refused", 0, now_ms())
    first, attempt = now_ms(), 0
    while True:
        attempt += 1
        outcome, _ms = post(url, headers, env_["body"])
        step = op("retry_plan", {"attempt": attempt, "outcome": outcome, "first_at_ms": first, "now_ms": now_ms(), "jitter_seed": jitter()})
        if step["next"] == "done":
            return {"delivered": True, "attempts": attempt, "error_class": ""}
        if step["next"] == "dead_letter":
            return _dead(connector_id, event, step["error_class"] or "unknown", step["reason"], attempt, now_ms())
        sleep(step["delay_ms"] / 1000.0)


def _dead(connector_id: str, event: dict, error_class: str, reason: str, attempts: int, at_ms: int) -> dict:
    letter = op("dead_letter", {"connector_id": connector_id or "unknown", "event_id": str(event.get("event_id") or event.get("run_id") or "unknown"),
                                "event_class": str(event.get("class") or "alert"), "error_class": error_class, "reason": reason,
                                "attempts": attempts, "at_ms": at_ms})
    return {"delivered": False, "attempts": attempts, "error_class": letter["error_class"], "dead_letter": letter}


# ── E5: executing a Rust `wire` plan (one attempt) ──

def _version() -> str:
    try:
        from context_compiler import __version__
        return str(__version__)
    except Exception:
        return "0"


def wire(kind: str, config: dict, *, rows: Optional[dict] = None, event: Optional[dict] = None, test: Optional[str] = None,
         now_ms: Optional[int] = None) -> dict:
    """What one delivery looks like (Rust): transport, target field, body, auth rule, signing rule, counts, cursor advance."""
    return op("wire", {"kind": kind, "config": config, "rows": rows, "event": event, "test": test, "version": _version(),
                       "now_ms": int(time.time() * 1000) if now_ms is None else now_ms})


def _target(plan: dict, config: dict, env: Any) -> Optional[str]:
    if plan.get("url"):
        return str(plan["url"])
    f = plan.get("url_field") or ""
    if f in ("url", "endpoint"):
        return str(config[f]) if config.get(f) else None
    ref = config.get(f)
    return resolve_secret(ref, env) if ref else None


def _write_file(path: str, text: str, max_bytes: int) -> str:
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() and p.stat().st_size + len(text.encode()) > max_bytes:
            os.replace(p, str(p) + ".1")
        with open(p, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        return "ok"
    except OSError:
        return "network"


def _send_smtp(plan: dict, config: dict, env: Any, timeout: float = POST_TIMEOUT_S) -> str:
    """One mail. The host is resolved and every answer checked by the outbound rules before connecting (no DNS rebinding);
    TLS is verified against the configured name."""
    from email.message import EmailMessage
    from context_compiler.outbound_url import OutboundUrlError, resolve_validated
    m = plan["smtp"]
    user = resolve_secret(config[m["user_field"]], env) if config.get(m["user_field"]) else None
    pw = resolve_secret(config[m["pass_field"]], env) if config.get(m["pass_field"]) else None
    if (config.get(m["user_field"]) and user is None) or (config.get(m["pass_field"]) and pw is None):
        return "refused"
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = m["from"], ", ".join(m["to"]), m["subject"]
    msg.set_content(m["text"])
    try:
        ip = resolve_validated(m["host"], int(m["port"]), loopback_ok=not shared_mode())
    except OutboundUrlError:
        return "refused"
    except OSError:
        return "network"
    try:
        ctx = ssl.create_default_context()
        if m["security"] == "ssl":
            srv: Any = smtplib.SMTP_SSL(timeout=timeout, context=ctx)
        else:
            srv = smtplib.SMTP(timeout=timeout)
        srv._host = m["host"]  # the name TLS verifies (connect goes to the validated address)
        with srv:
            srv.connect(ip, int(m["port"]))
            if m["security"] == "starttls":
                srv.starttls(context=ctx)
            if user and pw:
                srv.login(user, pw)
            srv.send_message(msg)
        return "ok"
    except smtplib.SMTPResponseException as e:
        return f"http:{500 if e.smtp_code >= 500 else 503}" if e.smtp_code >= 400 else "network"
    except (socket.timeout, TimeoutError):
        return "timeout"
    except Exception:
        return "network"


def run_wire(kind: str, config: dict, plan: dict, env: Optional[Mapping[str, str]] = None, post: Callable = post_once) -> tuple:
    """Execute one attempt of a wire plan: (outcome, latency_ms), outcome in Rust's words (`ok`, `http:<n>`, `timeout`,
    `network`, `refused`). A secret that cannot be read is `refused` (nothing is sent). Never raises, never logs a value."""
    t0 = time.monotonic()
    ms = lambda: int((time.monotonic() - t0) * 1000)  # noqa: E731
    try:
        if not plan.get("ok"):
            return "refused", 0
        tr = plan["transport"]
        if tr == "file":
            f = plan["file"]
            return (_write_file(f["path"], plan.get("text") or "", int(f["max_bytes"])) if plan.get("text") else "ok"), ms()
        if tr == "smtp":
            return _send_smtp(plan, config, env), ms()
        url = _target(plan, config, env)
        headers = resolved_headers({"headers": config.get(plan.get("headers_field") or "") or {}}, env) if plan.get("headers_field") else {}
        if url is None or headers is None:
            return "refused", 0
        a = plan.get("auth")
        if a:
            v = resolve_secret(config.get(a["field"], ""), env)
            if v is None:
                return "refused", 0
            headers[a["header"]] = a["prefix"] + v
        if plan.get("json") is not None:
            body: Any = json.loads(json.dumps(plan["json"]))
            for s in plan.get("set_in_body") or ():
                v = resolve_secret(config.get(s["field"], ""), env)
                if v is None:
                    return "refused", 0
                body[s["path"]] = v
        else:
            body = Raw((plan.get("text") or "").encode(), plan.get("content_type") or "text/plain")
            sg = plan.get("signing")
            if sg:
                secret = resolve_secret(config.get(sg["field"], ""), env)
                if secret is None:
                    return "refused", 0
                headers[sg["header"]] = op("sign", {"secret": secret, "body": plan.get("text") or ""})
        outcome, _ = post(url, headers, body)
        return outcome, ms()
    except Exception:
        return "network", ms()


def run_test_wire(kind: str, config: dict, env: Optional[Mapping[str, str]] = None, post: Callable = post_once) -> dict:
    """Test for the E5 kinds: one synthetic marker event down the real wire; `{ok, latency_bucket, error_class}` only."""
    plan = wire(kind, config, test="cc-test")
    outcome, ms = run_wire(kind, config, plan, env, post)
    return op("test_result", {"outcome": outcome, "latency_ms": ms})
