"""dual_upstream: one proxy, two providers (plan 2026-11-08 S4, M1 M2). With an allow-list of two upstreams a streamed
Claude Code call reaches only the anthropic upstream and a streamed Codex call only the openai one, in the same proxy
process; both are recorded, each with its own client and token counts."""
NAME = "dual_upstream"
DESCRIPTION = "Claude Code + Codex through one proxy, each to its own upstream; both in Runs with the right client"

CLAUDE_IN, CLAUDE_OUT = 321, 21
CODEX_IN, CODEX_OUT = 654, 43


def verify(ck, client, usage_rows, run, tokens):
    """Pure: one usage row for this client's call, attributed to a run of that client counting it."""
    ck.eq(f"{client}: exactly one usage row", len(usage_rows), 1)
    if usage_rows:
        u = usage_rows[0]
        ck.eq(f"{client}: usage tokens", (u.get("input_tokens"), u.get("output_tokens")), tokens)
    ck.eq(f"{client}: run client", (run or {}).get("client"), client)
    ck.ge(f"{client}: run counts the request", (run or {}).get("requests"), 1)


def _recorded(ctx, client):
    usage = ctx.wait_rows(
        "SELECT * FROM cc_llm_usage WHERE created_at >= %s AND request_id IN (SELECT request_id FROM cc_trace_steps "
        "WHERE component='provider_policy' AND detail->>'client'=%s AND created_at >= %s)",
        (ctx.db_t0, client, ctx.db_t0))
    run_row = None
    if usage and usage[0].get("run_id"):
        rows = ctx.wait_rows("SELECT * FROM cc_runs WHERE run_id=%s", (usage[0]["run_id"],),
                             where=lambda r_: r_["requests"] >= 1)
        run_row = rows[0] if rows else None
    return usage, run_row


def run(ctx):
    ctx.proxy_env({"CC_SANDBOX_UPSTREAMS": "dual"})
    pid = ctx.sb.proxy.pid
    ctx.fake.enqueue("messages", {"blocks": [{"type": "text", "text": "claude side done"}],
                                  "usage": {"input_tokens": CLAUDE_IN, "output_tokens": CLAUDE_OUT}})
    ctx.fake.enqueue("responses", {"blocks": [{"type": "message", "text": "codex side done"}],
                                   "usage": {"input_tokens": CODEX_IN, "output_tokens": CODEX_OUT, "cached_tokens": 0}})
    r1 = ctx.claude().messages([{"role": "user", "content": f"sandbox dual claude {ctx.nonce}"}])
    ctx.eq("claude stream relayed 200", r1.status, 200)
    ctx.check("claude stream completes (message_stop)", "message_stop" in [e.get("type") for e in r1.sse_events()])
    r2 = ctx.codex().responses([{"type": "message", "role": "user",
                                 "content": [{"type": "input_text", "text": f"sandbox dual codex {ctx.nonce}"}]}])
    ctx.eq("codex stream relayed 200", r2.status, 200)
    ctx.check("codex stream completes (response.completed)",
              "response.completed" in [e.get("type") for e in r2.sse_events()])
    ctx.eq("same proxy process served both", ctx.sb.proxy.pid, pid)
    ctx.eq("anthropic upstream saw only the Messages call", [r["kind"] for r in ctx.fake.seen_by("anthropic")],
           ["messages"])
    ctx.eq("openai upstream saw only the Responses call", [r["kind"] for r in ctx.fake.seen_by("openai")],
           ["responses"])
    ctx.eq("nothing reached the legacy upstream root", len(ctx.fake.seen_by("default")), 0)
    for client, tokens in (("claude_code", (CLAUDE_IN, CLAUDE_OUT)), ("codex", (CODEX_IN, CODEX_OUT))):
        usage, run_row = _recorded(ctx, client)
        verify(ctx, client, usage, run_row, tokens)
        if run_row:
            ctx.expect_dash(f"dashboard shows the {client} run", f"/api/runs/{run_row['run_id']}",
                            lambda b, c=client: c in str(b))
    st = ctx.proxy_status()
    ids = {u.get("id") for u in (st.get("upstreams") or {}).get("upstreams", [])}
    ctx.check("status reports both upstreams", ids == {"anthropic", "openai"}, str(st.get("upstreams"))[:300])
    ctx.proxy_alive()
