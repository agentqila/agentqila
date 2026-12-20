"""retry_after_passthrough (plan H12, D6): 429 and 503 from upstream pass through unchanged, one attempt each.

Documents the conservative behaviour hardening must preserve: the proxy never retries a generation; status,
`Retry-After: 7` and the provider's error body reach the client as they were. Messages streamed and not, and
Responses. Expected to PASS on today's proxy."""
from . import _hardening as H

NAME = "retry_after_passthrough"
DESCRIPTION = "429 / 503 with Retry-After: 7 pass through unchanged; exactly one upstream attempt each"


def _fake_body(kind, status):
    """The exact bytes fake_upstream._error sends for this status (a fixed body)."""
    import json
    etype = {429: "rate_limit_error"}.get(status, "api_error")
    if kind == "messages":
        return json.dumps({"type": "error", "error": {"type": etype, "message": f"fake {status}"}}).encode()
    return json.dumps({"error": {"type": etype, "code": etype, "message": f"fake {status}"}}).encode()


def run(ctx):
    ctx.proxy_env(H.SHORT_LIMITS)
    for status in (429, 503):
        for kind, stream in (("messages", True), ("messages", False), ("responses", True)):
            label = f"{status} {kind} {'stream' if stream else 'json'}"
            mark = H.marker(ctx, label.replace(" ", "_"))
            ctx.fake.enqueue(kind, {"status": status, "retry_after": 7})
            if kind == "messages":
                r = ctx.claude().messages([{"role": "user", "content": mark}], stream=stream)
            else:
                r = ctx.codex().responses([{"type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": mark}]}], stream=stream)
            ctx.eq(f"{label}: status passes through", r.status, status)
            hdrs = {k.lower(): v for k, v in r.headers.items()}
            ctx.eq(f"{label}: Retry-After: 7 passes through", hdrs.get("retry-after"), "7")
            ctx.eq(f"{label}: provider error body passes through byte for byte", r.raw, _fake_body(kind, status))
            H.one_attempt(ctx, ctx, kind, mark)
    H.recovered(ctx)
