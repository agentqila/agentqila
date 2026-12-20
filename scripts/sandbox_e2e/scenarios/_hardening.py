"""Shared pieces of the proxy-hardening scenarios (docs/superpowers/plans/2026-11-07-proxy-hardening.md).

Not a scenario itself (the leading underscore keeps it out of discovery)."""
from __future__ import annotations

import json
import re

#: Short limits for the sandbox proxy (plan D4 names; sandbox values from H4/H5). PLANNED: no proxy reads them yet
#: (Tasks 3 and 5 add them); today's proxy ignores the unknown names, so the scenarios fail for the real gap.
SHORT_LIMITS = {
    "CC_UPSTREAM_CONNECT_TIMEOUT": "2",   # PLANNED (D4 "upstream connect 10 s")
    "CC_UPSTREAM_HEADER_TIMEOUT": "2",    # PLANNED (H4)
    "CC_UPSTREAM_IDLE_TIMEOUT": "2",      # PLANNED (H5)
    "CC_UPSTREAM_DEADLINE": "60",         # PLANNED (D4)
    "CC_PROXY_BODY_READ_TIMEOUT": "2",    # PLANNED (H2)
}

#: Completion columns on cc_llm_usage (plan Task 7, D5/D10/D13).
COMPLETION_COLS = ("completion", "termination", "usage_basis")

#: What a proxy-written error body must never hold (H9): exception text, class names, frames, the upstream address.
LEAK_PATTERNS = [r"Errno", r"WinError", r"Traceback", r"File \"", r"\b[A-Z][A-Za-z]*(Error|Exception)\b",
                 r"\bsocket\b", r"127\.0\.0\.1", r"localhost"]


def marker(ctx, label: str) -> str:
    """A string unique to this request of this scenario (put it in the prompt; find the upstream attempt by it)."""
    return f"sbx-{ctx.nonce}-{label}~"  # the terminator keeps `db1` from matching `db10`


def attempts(ctx, kind: str, mark: str) -> list:
    """The fake upstream's records of the requests that carry `mark`."""
    return [r for r in ctx.fake.requests_for(kind) if mark in json.dumps(r.get("body"))]


def one_attempt(ck, ctx, kind: str, mark: str, expected: int = 1):
    """H12 / D6: exactly `expected` provider attempt(s) for this client request (1, or 0 when refused first)."""
    got = attempts(ctx, kind, mark)
    tag = mark.rsplit("-", 1)[-1].rstrip("~")
    ck.eq(f"one upstream attempt ({tag})" if expected == 1 else f"no upstream attempt ({tag})", len(got), expected)
    return got


def verify_public_error(ck, label, status, headers, raw: bytes, *, expected_status, code, port=None):
    """Pure (D9 / H9): the proxy's own error reply has the public shape, the header id, and leaks nothing."""
    ck.eq(f"{label}: status", status, expected_status)
    text = (raw or b"").decode("utf-8", "replace")
    try:
        body = json.loads(text)
    except Exception:
        body = None
    err = body.get("error") if isinstance(body, dict) else None
    ck.check(f"{label}: body is {{error:{{...}}}} (D9)", isinstance(err, dict), text[:300])
    err = err if isinstance(err, dict) else {}
    ck.eq(f"{label}: error.type", err.get("type"), "proxy_error")
    ck.eq(f"{label}: error.code", err.get("code"), code)
    ck.check(f"{label}: error.message is fixed text", isinstance(err.get("message"), str) and err.get("message"),
             err.get("message"))
    rid = err.get("request_id")
    ck.check(f"{label}: error.request_id present", isinstance(rid, str) and rid, text[:300])
    hdr = {k.lower(): v for k, v in (headers or {}).items()}.get("x-cc-request-id")
    ck.check(f"{label}: x-cc-request-id header = body request_id", rid and hdr == rid,
             f"header {hdr!r}, body {rid!r}")
    scan = text.replace(rid, "<request_id>") if isinstance(rid, str) and rid else text  # its digits are not a port
    pats = LEAK_PATTERNS + ([rf"(?<![\w-]){re.escape(str(port))}(?![\w-])"] if port else [])
    leaks = [p for p in pats if re.search(p, scan)]
    ck.check(f"{label}: body leaks no exception text, class, frame, host or port (H9)", not leaks,
             f"matched {leaks} in {text[:300]!r}")


def verify_completion(ck, label, row, *, completion, termination, usage_basis=None):
    """Pure (D5 / D10 / D14): the usage row's completion columns; `usage_basis` may be a tuple of allowed values.
    response_ok is not a stored column: D13/D14 make completion=='complete' the stored stream success, so a
    completion other than 'complete' is the stored response_ok=false."""
    row = row or {}
    missing = [c for c in COMPLETION_COLS if c not in row]
    ck.check(f"{label}: cc_llm_usage has {', '.join(COMPLETION_COLS)} (plan Task 7)", not missing,
             f"missing columns {missing}")
    ck.check(f"{label}: response_ok=false (stored as completion != 'complete', D14)",
             "completion" in row and row.get("completion") != "complete", f"completion={row.get('completion')!r}")
    ck.eq(f"{label}: completion", row.get("completion"), completion)
    ck.eq(f"{label}: termination", row.get("termination"), termination)
    if usage_basis is not None:
        allowed = usage_basis if isinstance(usage_basis, tuple) else (usage_basis,)
        ck.check(f"{label}: usage_basis in {allowed}", row.get("usage_basis") in allowed,
                 f"usage_basis={row.get('usage_basis')!r}")


def sse_names(body: bytes) -> list:
    """Event names (Anthropic `event:` lines or the `type` of each data JSON) of a relayed stream body."""
    out = []
    for chunk in body.decode("utf-8", "replace").replace("\r\n", "\n").split("\n\n"):
        for line in chunk.splitlines():
            if line.startswith("data:"):
                d = line[5:].strip()
                if d == "[DONE]":
                    out.append("[DONE]")
                    continue
                try:
                    j = json.loads(d)
                    out.append(j.get("type") or j.get("object") or "?")
                except Exception:
                    out.append("?")
    return out


def recovered(ctx, label="recovery"):
    """The proxy is alive and a normal call succeeds afterwards."""
    ctx.proxy_alive()
    mark = marker(ctx, label)
    ctx.fake.enqueue("messages", {"blocks": [{"type": "text", "text": "back to normal"}],
                                  "usage": {"input_tokens": 11, "output_tokens": 2}})
    r = ctx.claude().messages([{"role": "user", "content": mark}], stream=False)
    ctx.eq("a normal call succeeds afterwards", r.status, 200)
