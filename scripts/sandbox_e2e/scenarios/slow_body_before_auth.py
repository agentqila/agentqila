"""slow_body_before_auth (plan H1, H2, D1): the caller is identified from headers before the body is read.

A wrong proxy credential with a trickled body is refused 401 within 1 s, before the proxy has read the body (the
client sees the answer while it has sent at most the first chunk). The right credential with a body that stalls
longer than CC_PROXY_BODY_READ_TIMEOUT (PLANNED, sandbox 2 s) gets 408 `body_timeout`. Other clients are served
meanwhile, and nothing reaches the upstream for either refused request."""
from . import _hardening as H

NAME = "slow_body_before_auth"
DESCRIPTION = "bad key + trickled body -> 401 < 1 s, ~0 body bytes read; good key + stalled body -> 408"
REQUIRES = "hardening Tasks 2-3"
CAPABILITY = "timeouts"  # the /__cc_status section that task adds

BAD_KEY = "ccwt_0123456789abcdef_sandboxwrongkey"  # token-shaped (a proxy credential), unknown to the sandbox
PAD = 2 * 1024 * 1024  # a 2 MB body (H1 says 10 MB at 1 byte/s; scaled to keep the run at ~12 s)
TRICKLE = (200, 0.06)  # ~10 KB chunks, ~12 s to send it all
STALL = (5, 3.0)  # 3 s gaps > the 2 s body-read timeout


def verify_refused_early(ck, out, chunk_bytes):
    """Pure: answered 401 within 1 s while the client had sent at most one chunk of the body."""
    ck.eq("bad key: 401", out.get("status"), 401)
    fb = out.get("first_byte")
    ck.check("bad key: answered within 1 s (auth before body)", fb is not None and fb < 1.0,
             f"first response byte after {fb if fb is None else round(fb, 2)} s (whole call {out.get('elapsed', 0):.1f} s)")
    ck.check("bad key: proxy read ~0 body bytes (answered after at most the first chunk)",
             out.get("body_sent", 0) <= chunk_bytes,
             f"client had sent {out.get('body_sent')} of the body bytes before the answer (chunk {chunk_bytes})")


def run(ctx):
    from ..harness import Reply
    ctx.proxy_env(H.SHORT_LIMITS)
    c = ctx.claude()
    m_bad, m_ok, m_stall = H.marker(ctx, "badkey"), H.marker(ctx, "concurrent"), H.marker(ctx, "stall")
    pad = "x" * PAD

    # 1. wrong credential, trickled body; a normal call is made meanwhile and must not wait for it
    ctx.fake.enqueue("messages", {"blocks": [{"type": "text", "text": "concurrent ok"}],
                                  "usage": {"input_tokens": 12, "output_tokens": 2}})

    def bad():
        return c.messages([{"role": "user", "content": f"{m_bad} {pad}"}], stream=False,
                          extra_headers={"x-api-key": BAD_KEY}, slow_body=TRICKLE)
    import time
    import threading
    box = {}
    th = threading.Thread(target=lambda: box.update(out=bad()), daemon=True)
    th.start()
    time.sleep(0.3)  # the trickled request is in progress
    t0 = time.time()
    other = ctx.claude().messages([{"role": "user", "content": m_ok}], stream=False)
    ctx.eq("concurrent normal call: 200", other.status, 200)
    ctx.check("concurrent normal call is served meanwhile (< 5 s)", time.time() - t0 < 5.0,
              f"took {time.time() - t0:.1f} s")
    th.join(60)
    out = box.get("out") or {}
    body_len = len(f'"{m_bad} {pad}"') + 300
    verify_refused_early(ctx, out, -(-body_len // TRICKLE[0]) + 512)
    H.one_attempt(ctx, ctx, "messages", m_bad, expected=0)
    H.one_attempt(ctx, ctx, "messages", m_ok)

    # 2. right credential (local mode: the client's own key), body stalls longer than the body-read timeout
    ctx.fake.enqueue("messages", {"blocks": [{"type": "text", "text": "should not be reached"}]})
    out2 = c.messages([{"role": "user", "content": f"{m_stall} {'y' * 4096}"}], stream=False, slow_body=STALL)
    rep = Reply.from_raw(out2)
    ctx.check("stalled body: refused after the body timeout (2 s <= elapsed < 6 s)",
              2.0 <= (out2.get("first_byte") or 99) < 6.0,
              f"status {out2.get('status')} after {out2.get('first_byte')} s (whole call {out2.get('elapsed', 0):.1f} s)")
    H.verify_public_error(ctx, "stalled body", rep.status, rep.headers, rep.raw, expected_status=408,
                          code="body_timeout")
    H.one_attempt(ctx, ctx, "messages", m_stall, expected=0)
    H.recovered(ctx)
