"""body_limits_and_admission (plan H2, H3, Task 3 "busy" variant): body cap and bounded admission.

CC_PROXY_MAX_BODY=102400 (PLANNED): a 300 KB body announced by Content-Length gets 413 `body_too_large` (D9 body)
before the proxy has read it (the client, trickling it, sees the answer while most of it is unsent) and no upstream
attempt. CC_PROXY_MAX_INFLIGHT=2 (PLANNED): with two requests in flight (their upstream stalls before headers), a
third gets 503 `proxy_busy` with a Retry-After and no upstream attempt; after the stalls are released both finish
and a fourth request succeeds (the slots were released)."""
import time

from . import _hardening as H

NAME = "body_limits_and_admission"
DESCRIPTION = "MAX_BODY 100 KB -> 413 body_too_large before reading; MAX_INFLIGHT 2 -> 3rd gets 503 proxy_busy"
REQUIRES = "hardening Task 3"
CAPABILITY = "timeouts"  # the /__cc_status section the limits are printed in (D4)

LIMITS = dict(H.SHORT_LIMITS, CC_PROXY_MAX_BODY="102400", CC_PROXY_MAX_INFLIGHT="2",
              CC_UPSTREAM_HEADER_TIMEOUT="60")  # the in-flight pair must stay stalled while the third arrives
BIG = 300 * 1024
TRICKLE = (60, 0.1)  # ~6 s to send all of it


def run(ctx):
    from ..harness import Reply
    ctx.proxy_env(LIMITS)

    # 1. a body over the cap, announced by Content-Length, trickled
    mark = H.marker(ctx, "big")
    out = ctx.claude().messages([{"role": "user", "content": f"{mark} {'b' * BIG}"}], stream=False,
                                slow_body=TRICKLE)
    rep = Reply.from_raw(out)
    H.verify_public_error(ctx, "over the cap", rep.status, rep.headers, rep.raw, expected_status=413,
                          code="body_too_large", port=ctx.cfg.upstream_port)
    ctx.check("over the cap: refused before the body was read (answered with < half of it sent)",
              out.get("body_sent", BIG) < BIG // 2, f"client had sent {out.get('body_sent')} of ~{BIG} bytes")
    H.one_attempt(ctx, ctx, "messages", mark, expected=0)

    # 2. admission: two in flight, the third is refused
    marks = [H.marker(ctx, f"slot{i}") for i in range(2)]
    for _m in marks:
        ctx.fake.enqueue("messages", {"stall": "headers", "blocks": [{"type": "text", "text": "slot done"}]})
    for m in marks:
        c = ctx.claude()
        ctx.in_thread(lambda c=c, m=m: c.messages([{"role": "user", "content": m}], stream=False), 0.01)
    deadline = time.time() + 10
    while time.time() < deadline and sum(len(H.attempts(ctx, "messages", m)) for m in marks) < 2:
        time.sleep(0.2)
    ctx.eq("two requests are in flight (stalled at the upstream)",
           sum(len(H.attempts(ctx, "messages", m)) for m in marks), 2)
    m3 = H.marker(ctx, "third")
    ctx.fake.enqueue("messages", {"blocks": [{"type": "text", "text": "third"}]})
    done, r3 = ctx.in_thread(lambda: ctx.claude().messages([{"role": "user", "content": m3}], stream=False,
                                                           raw=True), 10)
    ctx.check("third request answered at once (< 10 s), never a hang", done, "no answer after 10 s")
    ctx.fake.release()
    late = ctx.join_late(60)
    r3 = r3 if done else (late[-1] if late else {})
    rep3 = Reply.from_raw(r3 if isinstance(r3, dict) else {})
    H.verify_public_error(ctx, "third (busy)", rep3.status, rep3.headers, rep3.raw, expected_status=503,
                          code="proxy_busy", port=ctx.cfg.upstream_port)
    ctx.check("third (busy): Retry-After present", bool(rep3.headers.get("retry-after")), rep3.headers)
    H.one_attempt(ctx, ctx, "messages", m3, expected=0)
    statuses = [getattr(x, "status", None) for x in late[:2]] if not done else \
        [getattr(x, "status", None) for x in late]
    ctx.eq("the two in-flight requests finish 200 after the release", statuses, [200, 200])
    ctx.fake.rearm()
    H.recovered(ctx, "after-slots")  # the slots were released
