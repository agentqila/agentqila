"""cache_ttl: prompt cache usage incl. 1-hour writes is recorded per call and per run."""
NAME = "cache_ttl"
DESCRIPTION = "cache_read / cache_creation with 5m + 1h split: 1h write flags recorded (usage row and run)"


def run(ctx):
    c = ctx.claude()
    usage = {"input_tokens": 55, "output_tokens": 8, "cache_read_input_tokens": 2000,
             "cache_creation_input_tokens": 1000,
             "cache_creation": {"ephemeral_5m_input_tokens": 400, "ephemeral_1h_input_tokens": 600}}
    usage2 = dict(usage, input_tokens=56,
                  cache_creation={"ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 0})
    ctx.fake.enqueue("messages", {"blocks": [{"type": "text", "text": "cached"}], "usage": usage},
                     {"blocks": [{"type": "text", "text": "cached again"}], "usage": usage2})
    system = [{"type": "text", "text": "You are a sandbox agent. " * 50,
               "cache_control": {"type": "ephemeral", "ttl": "1h"}}]
    r1 = c.messages([{"role": "user", "content": "cache me"}], system=system, stream=True)
    ctx.eq("streamed call relayed", r1.status, 200)
    r2 = c.messages([{"role": "user", "content": "cache me"}, {"role": "assistant", "content": "cached"},
                     {"role": "user", "content": "again"}], system=system, stream=False)
    ctx.eq("non-streamed call relayed", r2.status, 200)
    rows = ctx.expect_rows("1h call usage row", "SELECT * FROM cc_llm_usage WHERE run_id=%s AND input_tokens=55",
                           (c.session_id,))
    if rows:
        u = rows[0]
        ctx.eq("cache_read_tokens", u["cache_read_tokens"], 2000)
        ctx.eq("cache_write_tokens", u["cache_write_tokens"], 1000)
        if "cache_write_1h_tokens" in u:
            ctx.eq("cache_write_1h_tokens (1h write flag)", u["cache_write_1h_tokens"], 600)
        else:
            ctx.skip_check("cache_write_1h_tokens", "column absent in this worktree")
    rows = ctx.expect_rows("5m-only call usage row", "SELECT * FROM cc_llm_usage WHERE run_id=%s AND input_tokens=56",
                           (c.session_id,))
    if rows and "cache_write_1h_tokens" in rows[0]:
        ctx.eq("5m-only call has no 1h write", rows[0]["cache_write_1h_tokens"], 0)
    runs = ctx.wait_rows("SELECT * FROM cc_runs WHERE session_id=%s", (c.session_id,),
                         where=lambda r: r["cache_write_tokens"] >= 2000)
    if ctx.check("run totals both calls' cache writes", bool(runs),
                 ctx.sql("SELECT cache_write_tokens, cache_write_1h_tokens FROM cc_runs WHERE session_id=%s",
                         (c.session_id,))):
        ctx.eq("run cache_write_1h_tokens", runs[0]["cache_write_1h_tokens"], 600)
        ctx.eq("run cache_read_tokens", runs[0]["cache_read_tokens"], 4000)
    ctx.expect_dash("dashboard cache-health answers", "/api/llm-usage/cache-health?hours=1")
    ctx.proxy_alive()
