"""thinking_timing: a streamed reply's thinking / text / tool_use blocks are timed at the proxy (time analytics T11).

The fake upstream streams a thinking block in 3 deltas 0.4 s apart (first-to-last about 0.8 s), a text block (0.1 s
apart) and a tool_use (0.05 s apart). The call's cc_llm_usage row must carry measured times within tolerance and
`output_timing_basis = 'measured'`, and /api/llm-usage/calls must report basis 'measured' for it. A non-streamed call
in the same session must leave the four columns NULL (the dashboard then estimates it, never 'measured').
"""
NAME = "thinking_timing"
DESCRIPTION = "streamed thinking/text/tool blocks timed at the proxy: measured; a JSON reply stays NULL/estimated"

IN_STREAM, IN_JSON, OUT = 4111, 4112, 60
THINK_GAP, TEXT_GAP, TOOL_GAP = 0.4, 0.1, 0.05
THINK_REAL_MS = 2 * THINK_GAP * 1000  # 3 deltas: two gaps between first and last


def verify_measured(ck, row):
    """Pure: the streamed call's row has measured times within tolerance."""
    ck.eq("streamed row basis is measured", row.get("output_timing_basis"), "measured")
    th, an, tl = row.get("thinking_ms"), row.get("answer_ms"), row.get("tool_request_ms")
    ck.check("thinking_ms close to the scripted 800 ms (>= 700)", isinstance(th, int) and th >= THINK_REAL_MS - 100, th)
    lat = row.get("latency_ms")
    ck.check("thinking_ms <= real thinking + 400 ms slack and < latency_ms",
             isinstance(th, int) and th <= THINK_REAL_MS + 400 and (lat is None or th < lat), (th, lat))
    ck.check("answer_ms ~ 200 ms (100..600)", isinstance(an, int) and 100 <= an <= 600, an)
    ck.check("tool_request_ms ~ 100 ms (40..500)", isinstance(tl, int) and 40 <= tl <= 500, tl)
    ck.check("time to first token not in thinking (thinking < 0.8 s + slack)", isinstance(th, int) and th < 1200, th)


def verify_unmeasured(ck, row):
    """Pure: the non-streamed call's row leaves the four columns NULL (not 0)."""
    for k in ("thinking_ms", "answer_ms", "tool_request_ms", "output_timing_basis"):
        ck.check(f"JSON reply {k} is NULL", row.get(k) is None, row.get(k))


def _blocks():
    return [{"type": "thinking", "thinking": "Let me think about the files first.", "chunk_delay": THINK_GAP},
            {"type": "text", "text": "I will list the directory now.", "chunk_delay": TEXT_GAP},
            {"type": "tool_use", "id": "toolu_tt1", "name": "Bash", "input": {"command": "ls -la"},
             "chunk_delay": TOOL_GAP}]


def run(ctx):
    from ..harness import CLAUDE_TOOLS
    if not ctx.has_column("cc_llm_usage", "output_timing_basis"):
        ctx.skip("output timing columns not in this worktree")
    c = ctx.claude()
    ctx.fake.enqueue("messages", {"blocks": _blocks(), "usage": {"input_tokens": IN_STREAM, "output_tokens": OUT}})
    r = c.messages([{"role": "user", "content": f"timing stream {ctx.nonce}"}], tools=CLAUDE_TOOLS)
    ctx.eq("streamed call relays 200", r.status, 200)
    kinds = [e.get("delta", {}).get("type") for e in r.sse_events() if e.get("type") == "content_block_delta"]
    ctx.check("thinking, text and tool deltas reach the client", {"thinking_delta", "text_delta", "input_json_delta"}
              <= set(kinds), kinds)
    ctx.fake.enqueue("messages", {"blocks": _blocks(), "usage": {"input_tokens": IN_JSON, "output_tokens": OUT}})
    r2 = c.messages([{"role": "user", "content": f"timing json {ctx.nonce}"}], tools=CLAUDE_TOOLS, stream=False)
    ctx.eq("JSON call relays 200", r2.status, 200)

    q = "SELECT * FROM cc_llm_usage WHERE run_id = %s AND input_tokens = %s"
    s = ctx.expect_rows("streamed call's usage row", q, (c.session_id, IN_STREAM))
    j = ctx.expect_rows("JSON call's usage row", q, (c.session_id, IN_JSON))
    if s:
        ctx.eq("exactly one streamed row", len(s), 1)
        verify_measured(ctx, s[0])
    if j:
        ctx.eq("exactly one JSON row", len(j), 1)
        verify_unmeasured(ctx, j[0])
    span = (s or j or [{}])[0].get("span_id")
    if not span:
        ctx.skip_check("/api/llm-usage/calls", "the usage rows carry no span_id")
    else:
        def basis(body, n):
            for call in (body or {}).get("calls") or ():
                if call.get("input_tokens") == n:
                    return (call.get("output_timing") or {}).get("basis")
            return None
        body = ctx.expect_dash("/api/llm-usage/calls answers with timing", f"/api/llm-usage/calls?span_id={span}",
                               lambda b: basis(b, IN_STREAM) is not None)
        ctx.eq("dashboard: streamed call basis measured", basis(body, IN_STREAM), "measured")
        jspan = (j or [{}])[0].get("span_id") or span  # each request has its own span: look the JSON call up by its own
        jbody = ctx.expect_dash("/api/llm-usage/calls lists the JSON call", f"/api/llm-usage/calls?span_id={jspan}",
                                lambda b: basis(b, IN_JSON) is not None)
        ctx.check("dashboard: JSON call is not 'measured'", basis(jbody, IN_JSON) in ("estimated", "none"),
                  basis(jbody, IN_JSON))
    ctx.proxy_alive()
