"""upstream_error: 429 / 500 from upstream reach the client unchanged, are recorded, and the proxy keeps serving."""
NAME = "upstream_error"
DESCRIPTION = "429 (Retry-After) and 500, streamed and not: propagated, recorded, proxy keeps serving"

#: The Claude session's forward steps, in request order: 429, 500, 429, then the successful call.
EXPECTED_FORWARD = [("warned", 429), ("warned", 500), ("warned", 429), ("passed", 200)]


def verify_forward_steps(ck, steps):
    """Pure: this run's `forward` trace steps are exactly EXPECTED_FORWARD (one per request, in order)."""
    got = [(s.get("action"), _status(s)) for s in steps]
    ck.eq("run's forward steps (action, status) in order", got, EXPECTED_FORWARD)


def _status(step):
    try:
        return int((step.get("detail") or {}).get("status"))
    except (TypeError, ValueError):
        return None


def run(ctx):
    c = ctx.claude()
    msgs = [{"role": "user", "content": f"this will hit an upstream error {ctx.nonce}"}]
    ctx.fake.enqueue("messages", {"status": 429, "retry_after": 7}, {"status": 500}, {"status": 429},
                     {"blocks": [{"type": "text", "text": "recovered"}],
                      "usage": {"input_tokens": 131, "output_tokens": 3}})
    r429 = c.messages(msgs, stream=True)
    ctx.eq("429 propagates (stream request)", r429.status, 429)
    hdrs = {k.lower(): v for k, v in r429.headers.items()}
    ctx.eq("Retry-After passed through", hdrs.get("retry-after"), "7")
    ctx.check("429 body is the API error", "rate_limit_error" in r429.text, r429.text[:200])
    r500 = c.messages(msgs, stream=False)
    ctx.eq("500 propagates (non-stream request)", r500.status, 500)
    rc = ctx.codex()
    ctx.fake.enqueue("responses", {"status": 500})
    rr = rc.responses([{"type": "message", "role": "user",
                        "content": [{"type": "input_text", "text": f"codex error {ctx.nonce}"}]}])
    ctx.eq("Responses 500 propagates", rr.status, 500)
    r3 = c.messages(msgs, stream=False)
    ctx.eq("second 429 propagates", r3.status, 429)
    ok = c.messages(msgs + [{"role": "assistant", "content": "?"}, {"role": "user", "content": "again"}])
    ctx.eq("next call succeeds after errors", ok.status, 200)
    ctx.proxy_alive()

    rid = c.session_id  # a Claude Code run's id is its session id
    ctx.expect_rows("run recorded (failed calls count as requests)", "SELECT * FROM cc_runs WHERE run_id=%s",
                    (rid,), where=lambda r: r["requests"] == 4)
    # The proxy records an upstream failure as a warned `forward` trace step carrying the HTTP status.
    ctx.wait_rows("SELECT 1 FROM cc_trace_steps t JOIN cc_spans s ON s.span_id=t.span_id "
                  "WHERE s.run_id=%s AND t.component='forward'", (rid,), min_rows=4)
    verify_forward_steps(ctx, ctx.run_steps(rid, "forward"))
    # Codex requests carry no span: its 500 is found by client and this scenario's time window.
    ctx.expect_rows("codex 500 recorded as a warned forward step",
                    "SELECT f.request_id FROM cc_trace_steps f WHERE f.component='forward' AND f.action='warned' "
                    "AND f.detail->>'status'='500' AND f.created_at >= %s AND f.request_id IN ("
                    "SELECT p.request_id FROM cc_trace_steps p WHERE p.component='provider_policy' "
                    "AND p.detail->>'client'='codex' AND p.created_at >= %s)", (ctx.db_t0, ctx.db_t0))
    ctx.expect_rows("only the successful call has a usage row in this run",
                    "SELECT input_tokens FROM cc_llm_usage WHERE run_id=%s", (rid,),
                    where=lambda u: u["input_tokens"] == 131)
    rows = ctx.sql("SELECT input_tokens, output_tokens FROM cc_llm_usage WHERE run_id=%s", (rid,))
    ctx.eq("run's usage rows", [(u["input_tokens"], u["output_tokens"]) for u in rows], [(131, 3)])
