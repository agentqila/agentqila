"""stalled_upstream_header (plan H4, D9, D6): an upstream that accepts the call but never sends headers.

The client gets 504 `upstream_header_timeout` (D9 body + x-cc-request-id) after CC_UPSTREAM_HEADER_TIMEOUT
(PLANNED, sandbox 2 s), not a hang; the proxy made exactly one attempt (no retry of a generation)."""
from . import _hardening as H

NAME = "stalled_upstream_header"
DESCRIPTION = "upstream never sends headers -> 504 upstream_header_timeout (D9 body), one attempt"
REQUIRES = "hardening Tasks 5, 9"
CAPABILITY = "timeouts"  # the /__cc_status section that task adds

BUDGET_S = 10.0  # 2 s header timeout + slack


def run(ctx):
    from ..harness import Reply
    ctx.proxy_env(H.SHORT_LIMITS)
    for stream in (True, False):
        label = "stream" if stream else "json"
        mark = H.marker(ctx, f"hdr-{label}")
        ctx.fake.enqueue("messages", {"stall": "headers", "blocks": [{"type": "text", "text": "late"}]})
        c = ctx.claude()
        done, out = ctx.in_thread(lambda: c.messages([{"role": "user", "content": mark}], stream=stream, raw=True),
                                  BUDGET_S)
        ctx.check(f"{label}: the client is answered within {BUDGET_S:.0f} s (header timeout 2 s)", done,
                  f"no answer after {BUDGET_S:.0f} s: the proxy waits for the upstream headers without a limit")
        ctx.fake.release()
        if not done:
            out = ctx.join_late(30)[0]
        out = out if isinstance(out, dict) else {}
        if done:
            fb = out.get("first_byte")
            ctx.check(f"{label}: the 504 waits for the 2 s header budget (>= 1 s, not an instant refusal)",
                      fb is not None and fb >= 1.0, f"answered after {fb} s")
        rep = Reply.from_raw(out)
        H.verify_public_error(ctx, label, rep.status, rep.headers, rep.raw, expected_status=504,
                              code="upstream_header_timeout", port=ctx.cfg.upstream_port)
        H.one_attempt(ctx, ctx, "messages", mark)
        ctx.fake.rearm()
    H.recovered(ctx)
