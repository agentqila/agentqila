"""smoke: one Claude Code style streamed call is relayed, recorded (usage row + run) and seen by the dashboard."""
NAME = "smoke"
DESCRIPTION = "one Claude-style call: relayed, usage row + run recorded, dashboard sees it"

INPUT, OUTPUT = 321, 17


def verify_run(ck, run, session_id):
    """Pure: the run row is this session's Claude Code run with this call counted."""
    ck.eq("run is the session's run", str(run.get("run_id")), session_id)
    ck.eq("run client is claude_code", run.get("client"), "claude_code")
    ck.eq("run counts exactly the one request", run.get("requests"), 1)
    ck.eq("run input tokens = the call's", run.get("input_tokens"), INPUT)
    ck.eq("run output tokens = the call's", run.get("output_tokens"), OUTPUT)


def verify_usage_payload(ck, body):
    """Pure: /api/llm-usage scoped to the run reports exactly this call."""
    totals = (body or {}).get("totals") or {} if isinstance(body, dict) else {}
    ck.eq("run-scoped /api/llm-usage requests", totals.get("requests"), 1)
    ck.eq("run-scoped /api/llm-usage input_tokens", totals.get("input_tokens"), INPUT)
    ck.eq("run-scoped /api/llm-usage output_tokens", totals.get("output_tokens"), OUTPUT)


def run(ctx):
    ctx.fake.enqueue("messages", {"blocks": [{"type": "text", "text": "Hello from the sandbox upstream."}],
                                  "usage": {"input_tokens": INPUT, "output_tokens": OUTPUT}})
    c = ctx.claude()
    prompt = f"sandbox smoke prompt {ctx.nonce}"
    r = c.messages([{"role": "user", "content": prompt}], tools=[])
    ctx.eq("proxy relays 200", r.status, 200)
    text = "".join(e.get("delta", {}).get("text", "") for e in r.sse_events() if e.get("type") == "content_block_delta")
    ctx.eq("streamed text reaches the client", text, "Hello from the sandbox upstream.")
    got = ctx.fake.requests_for("messages")
    ctx.eq("upstream got exactly one request", len(got), 1)
    if got:
        ctx.check("upstream request carries the prompt", prompt in str(got[0]["body"]["messages"]), got[0]["body"])

    runs = ctx.expect_rows("cc_runs row for the session", "SELECT * FROM cc_runs WHERE session_id = %s",
                           (c.session_id,), where=lambda r_: r_["requests"] >= 1)
    if not runs:
        return
    verify_run(ctx, runs[0], c.session_id)
    rid = str(runs[0]["run_id"])
    ctx.expect_rows("cc_llm_usage row of this run", "SELECT * FROM cc_llm_usage WHERE run_id = %s AND "
                    "input_tokens = %s AND output_tokens = %s", (rid, INPUT, OUTPUT))
    ctx.expect_dash("dashboard /api/runs/{id} sees the run", f"/api/runs/{rid}", lambda b: rid in str(b))
    ctx.expect_dash("dashboard /api/runs lists the run", "/api/runs?hours=24", lambda b: rid in str(b))
    body = ctx.expect_dash("dashboard /api/llm-usage?run= answers", f"/api/llm-usage?run={rid}",
                           lambda b: (b.get("totals") or {}).get("requests") == 1)
    verify_usage_payload(ctx, body)
    st, _ = ctx.dash("/api/clients")
    if st == 404:
        ctx.skip_check("dashboard /api/clients", "no /api/clients route in this worktree")
    else:
        ctx.expect_dash("dashboard /api/clients lists claude_code", "/api/clients", lambda b: "claude_code" in str(b))
    st, _ = ctx.dash("/api/proxy-ops?range=24h")
    if st == 404:
        ctx.skip_check("dashboard /api/proxy-ops", "no /api/proxy-ops route in this worktree")
    else:
        ctx.expect_dash("dashboard /api/proxy-ops reachable and has its sections", "/api/proxy-ops?range=24h",
                        lambda b: all(k in b for k in ("provider", "stream", "policy", "usage")))
    ctx.proxy_alive()
