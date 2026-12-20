"""db_down_decisions (plan D7, H10, Task 12b): a guard decision made while Postgres is down is not lost.

With the database stopped, a Claude Code run calls Bash three times with identical input; the runaway guard's
built-in loop rule warns on the next request (a cc_guard_events row, kind `loop`). The row goes to the outbox and,
once the database is back, lands exactly once. Every call relays 200 (a warning never blocks)."""
import time

from . import _hardening as H

NAME = "db_down_decisions"
DESCRIPTION = "pg down, a tool loop warns -> after pg up exactly one cc_guard_events 'loop' row for the run"
REQUIRES = "hardening Task 12b"
CAPABILITY = "recording"
TIMEOUT_S = 300

BASH = {"command": "pytest -x", "description": "Run the tests"}


def run(ctx):
    from ..harness import CLAUDE_TOOLS
    ctx.proxy_env(H.SHORT_LIMITS)
    c = ctx.claude()
    prompt = {"role": "user", "content": f"fix the failing build {ctx.nonce}"}
    for i in range(3):
        ctx.fake.enqueue("messages", {"blocks": [{"type": "tool_use", "id": f"toolu_sbx_loop_{i}", "name": "Bash",
                                                  "input": BASH}],
                                      "usage": {"input_tokens": 100, "output_tokens": 10}})
    ctx.fake.enqueue("messages", {"blocks": [{"type": "text", "text": "done"}],
                                  "usage": {"input_tokens": 100, "output_tokens": 2}})
    ctx.pg_down()
    statuses = []
    try:
        msgs = [prompt]
        for i in range(4):
            r = c.messages(list(msgs), tools=CLAUDE_TOOLS, stream=False)
            statuses.append(r.status)
            if i < 3:
                msgs += [{"role": "assistant", "content": [{"type": "tool_use", "id": f"toolu_sbx_loop_{i}",
                                                             "name": "Bash", "input": BASH}]},
                         {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"toolu_sbx_loop_{i}",
                                                       "content": "1 failed"}]}]
        ctx.eq("every call relays 200 with the database down (a warning never blocks)", statuses, [200] * 4)
        # The database stays down until the decision row itself is in the outbox (an `audit` record): the batch
        # writer gives up on the pool first (its 30 s wait), which today drops the whole batch, guard event included.
        deadline = time.time() + 75
        kept = 0
        while time.time() < deadline:
            rec = ctx.proxy_status().get("recording") or {}
            kept = (rec.get("backlog_by_kind") or {}).get("audit") or 0
            if kept > 0:
                break
            time.sleep(1.0)
        ctx.check("the decision row is kept in the outbox (an audit record) while the database is down", kept > 0,
                  f"audit records in the outbox: {kept}")
    finally:
        ctx.pg_up()
    q = "SELECT * FROM cc_guard_events WHERE kind = 'loop' AND run_id = %s"
    rows = ctx.wait_rows(q, (c.session_id,), timeout=30)
    ctx.eq("exactly one loop guard event for the run after the database returned", len(rows), 1)
    time.sleep(3)  # a duplicate replay would show here
    ctx.eq("still exactly one after the replay settled", len(ctx.sql(q, (c.session_id,))), 1)
    H.recovered(ctx)
