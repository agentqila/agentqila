"""subagent: a Task spawn creates a child run linked to the parent run."""
NAME = "subagent"
DESCRIPTION = "Task tool_use (subagent_type) then the subagent request: child run linked to the parent"

CHILD_PROMPT = "Find every TODO comment under src/ and list file:line for each."


def run(ctx):
    from ..harness import CLAUDE_TOOLS
    c = ctx.claude()
    task = {"type": "tool_use", "id": "toolu_sbx_task_0001", "name": "Task",
            "input": {"description": "Find TODOs", "prompt": CHILD_PROMPT, "subagent_type": "Explore"}}
    ctx.fake.enqueue("messages",
                     {"blocks": [{"type": "text", "text": "Delegating."}, task]},
                     {"blocks": [{"type": "text", "text": "src/a.rs:3 TODO"}],
                      "usage": {"input_tokens": 222, "output_tokens": 9}})
    r1 = c.messages([{"role": "user", "content": "find the TODOs for me"}], tools=CLAUDE_TOOLS)
    ctx.eq("parent turn relayed", r1.status, 200)
    # the subagent's own request: same session, first user message = the Task prompt
    r2 = c.messages([{"role": "user", "content": CHILD_PROMPT}], tools=CLAUDE_TOOLS)
    ctx.eq("subagent request relayed", r2.status, 200)

    rows = ctx.expect_rows("parent and child runs recorded",
                           "SELECT * FROM cc_runs WHERE session_id=%s", (c.session_id,), min_rows=2, timeout=25)
    parents = [r for r in rows if r["parent_run_id"] is None]
    children = [r for r in rows if r["parent_run_id"] is not None]
    if not (ctx.eq("one root run", len(parents), 1) and ctx.eq("one child run", len(children), 1)):
        return
    p, ch = parents[0], children[0]
    ctx.eq("child links to the parent run", ch["parent_run_id"], p["run_id"])
    ctx.eq("child carries the spawning tool_use_id", ch["tool_use_id"], task["id"])
    for col in ("subagent_type", "agent_type"):
        if col in ch:
            ctx.eq(f"child {col} recorded", ch[col], "Explore")
            break
    else:
        ctx.skip_check("child subagent_type column", "no subagent_type column on cc_runs in this worktree")
    ctx.expect_dash("dashboard shows the child run", f"/api/runs/{ch['run_id']}",
                    lambda b: str(p["run_id"]) in str(b))
    ctx.proxy_alive()
