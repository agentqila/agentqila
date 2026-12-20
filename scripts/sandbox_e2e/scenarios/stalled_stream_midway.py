"""stalled_stream_midway (plan H5, D5, D10): a stream that stops sending after message_start.

The proxy closes it after CC_UPSTREAM_IDLE_TIMEOUT (PLANNED, sandbox 2 s): the client stream ends (no invented
message_stop), and the call's usage row says completion=incomplete, termination=idle_timeout, usage_basis=partial
with the input tokens message_start reported. One upstream attempt."""
from . import _hardening as H

NAME = "stalled_stream_midway"
DESCRIPTION = "stream stalls after message_start -> client stream ends; row incomplete/idle_timeout/partial"
REQUIRES = "hardening Tasks 5, 7-8"
CAPABILITY = "completion"  # the /__cc_status section that task adds

INPUT = 40301
BUDGET_S = 10.0  # 2 s idle timeout + slack


def run(ctx):
    from ..harness import Reply
    ctx.proxy_env(H.SHORT_LIMITS)
    c = ctx.claude()
    mark = H.marker(ctx, "idle")
    ctx.fake.enqueue("messages", {"stall": "stream", "blocks": [{"type": "text", "text": "never arrives"}],
                                  "usage": {"input_tokens": INPUT, "output_tokens": 9}})
    done, out = ctx.in_thread(lambda: c.messages([{"role": "user", "content": mark}], raw=True), BUDGET_S)
    ctx.check(f"the client stream ends within {BUDGET_S:.0f} s (idle timeout 2 s)", done,
              f"stream still open after {BUDGET_S:.0f} s: the proxy waits on a silent upstream without a limit")
    ctx.fake.release()
    if not done:
        out = ctx.join_late(30)[0]
    rep = Reply.from_raw(out if isinstance(out, dict) else {})
    names = H.sse_names(rep.raw)
    ctx.eq("relayed status (headers were already sent)", rep.status, 200)
    if done:
        ctx.check("the proxy never invents message_stop", "message_stop" not in names, names[-5:])
        ctx.check("the stream is closed after the 2 s idle budget (>= 1 s), not at once",
                  (out.get("elapsed") or 0) >= 1.0, f"closed after {out.get('elapsed')} s")
    H.one_attempt(ctx, ctx, "messages", mark)

    rows = ctx.wait_rows("SELECT * FROM cc_llm_usage WHERE run_id=%s", (c.session_id,), timeout=15)
    ctx.eq("exactly one usage row for the stalled call (D10: incomplete streams keep a row)", len(rows), 1)
    row = rows[0] if rows else {}
    H.verify_completion(ctx, "stalled", row, completion="incomplete", termination="idle_timeout",
                        usage_basis="partial")
    ctx.eq("partial input tokens kept (from message_start)", row.get("input_tokens"), INPUT)
    H.recovered(ctx)
