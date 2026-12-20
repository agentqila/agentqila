"""client_disconnect_midstream (plan H6, D5): the client resets the connection after 3 stream events.

The proxy stops reading the upstream and closes it: the fake upstream sees its connection closed within 2 s of the
client's reset (it is still streaming: 60 deltas, 0.2 s apart). The usage row says termination=client_disconnect.
One upstream attempt."""
from . import _hardening as H

NAME = "client_disconnect_midstream"
DESCRIPTION = "client resets after 3 events -> upstream closed within 2 s; row termination=client_disconnect"
REQUIRES = "hardening Tasks 6-8"
CAPABILITY = "completion"  # the /__cc_status section that task adds

INPUT = 40701
CLOSE_WITHIN_S = 2.0


def verify_upstream_closed(ck, rec, t_client_gone, stream_s):
    """Pure: the fake saw the proxy close the upstream within CLOSE_WITHIN_S of the client's reset."""
    pc = (rec or {}).get("peer_closed")
    ended = (rec or {}).get("ended")
    ck.check(f"upstream connection closed within {CLOSE_WITHIN_S:.0f} s of the client's disconnect",
             pc is not None and pc - t_client_gone <= CLOSE_WITHIN_S,
             "the fake never saw the proxy close it: it streamed to the end "
             f"({(ended - t_client_gone) if ended else 'n/a'} s after the disconnect; full stream ~{stream_s:.0f} s)"
             if pc is None else f"closed {pc - t_client_gone:.1f} s after the client's disconnect")


def run(ctx):
    import time
    ctx.proxy_env(H.SHORT_LIMITS)
    c = ctx.claude()
    mark = H.marker(ctx, "disconnect")
    n, gap = 60, 0.2
    ctx.fake.enqueue("messages", {"blocks": [{"type": "text", "text": "z" * (n * 4), "chunks": n, "chunk_delay": gap}],
                                  "usage": {"input_tokens": INPUT, "output_tokens": 60}})
    out = c.messages([{"role": "user", "content": mark}], disconnect_after_events=3)
    ctx.eq("the stream started (200)", out.get("status"), 200)
    got = H.one_attempt(ctx, ctx, "messages", mark)
    rec = got[0] if got else {}
    deadline = time.time() + n * gap + 5
    while time.time() < deadline and rec.get("peer_closed") is None and rec.get("ended") is None:
        time.sleep(0.2)
    verify_upstream_closed(ctx, rec, out.get("t_end") or time.time(), n * gap)

    rows = ctx.wait_rows("SELECT * FROM cc_llm_usage WHERE run_id=%s", (c.session_id,), timeout=15)
    ctx.eq("exactly one usage row for the cancelled call", len(rows), 1)
    row = rows[0] if rows else {}
    # D5: client_gone / client_disconnect; message_start was seen, so the usage is partial (D10)
    H.verify_completion(ctx, "disconnect", row, completion="client_gone", termination="client_disconnect",
                        usage_basis="partial")
    ctx.eq("partial input tokens kept (from message_start)", row.get("input_tokens"), INPUT)
    H.recovered(ctx)
