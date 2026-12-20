"""codex: an OpenAI Responses (Codex) streamed call is relayed and recorded with client `codex`."""
NAME = "codex"
DESCRIPTION = "Responses stream with function_call / shell_call / update_plan: recorded with client codex"

INPUT, OUTPUT = 777, 44


def verify_codex(ck, usage_rows, run):
    """Pure: exactly one usage row for this call, attributed to a codex run that counts it."""
    ck.eq("exactly one usage row for this request", len(usage_rows), 1)
    if usage_rows:
        u = usage_rows[0]
        ck.eq("usage tokens", (u.get("input_tokens"), u.get("output_tokens")), (INPUT, OUTPUT))
        if "harness" in u:
            ck.eq("usage harness is codex", u.get("harness"), "codex")
    ck.eq("run client is codex", (run or {}).get("client"), "codex")
    ck.eq("run counts this one request", (run or {}).get("requests"), 1)
    ck.eq("run input tokens = the call's", (run or {}).get("input_tokens"), INPUT)


def run(ctx):
    c = ctx.codex()
    plan = {"plan": [{"step": "inspect", "status": "completed"}, {"step": "patch", "status": "in_progress"},
                     {"step": "test", "status": "pending"}]}
    ctx.fake.enqueue("responses", {
        "blocks": [{"type": "reasoning", "text": "thinking about it"},
                   {"type": "function_call", "name": "update_plan", "arguments": plan},
                   {"type": "function_call", "name": "shell", "arguments": {"command": ["bash", "-lc", "ls -la"]}},
                   {"type": "shell_call", "command": ["bash", "-lc", "cargo test"]},
                   {"type": "message", "text": "Done."}],
        "usage": {"input_tokens": INPUT, "output_tokens": OUTPUT, "cached_tokens": 0}})
    r = c.responses([{"type": "message", "role": "user",
                      "content": [{"type": "input_text", "text": f"sandbox codex prompt {ctx.nonce}"}]}])
    ctx.eq("proxy relays 200", r.status, 200)
    evs = [e.get("type") for e in r.sse_events()]
    ctx.check("response.completed reaches the client", "response.completed" in evs, evs[-5:])
    ctx.check("rich stream events relayed (in_progress, content_part, argument deltas)",
              {"response.in_progress", "response.content_part.done", "response.function_call_arguments.delta",
               "response.reasoning_summary_text.delta", "response.output_text.done"} <= set(evs), sorted(set(evs)))
    ctx.eq("upstream got the Responses call", len(ctx.fake.requests_for("responses")), 1)
    # Scope: this scenario's codex requests (provider_policy client=codex since the scenario started) -> their
    # usage rows (request_id) -> the run those rows name.
    usage = ctx.wait_rows(
        "SELECT * FROM cc_llm_usage WHERE created_at >= %s AND request_id IN (SELECT request_id FROM cc_trace_steps "
        "WHERE component='provider_policy' AND detail->>'client'='codex' AND created_at >= %s)",
        (ctx.db_t0, ctx.db_t0))
    run_row = None
    if usage and usage[0].get("run_id"):
        rows = ctx.wait_rows("SELECT * FROM cc_runs WHERE run_id=%s", (usage[0]["run_id"],),
                             where=lambda r_: r_["requests"] >= 1)
        run_row = rows[0] if rows else None
    verify_codex(ctx, usage, run_row)
    if run_row:
        ctx.expect_dash("dashboard sees the codex run", f"/api/runs/{run_row['run_id']}",
                        lambda b: "codex" in str(b))
    ctx.proxy_alive()
