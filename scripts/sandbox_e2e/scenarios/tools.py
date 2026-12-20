"""tools: a Bash tool_use and its tool_result produce a tool span with timing (and a command head if supported)."""
import time

NAME = "tools"
DESCRIPTION = "Bash + TodoWrite tool_use, then tool_result: tool span with timing (command_head if the column exists)"

TODOS = [{"content": "read the code", "status": "completed", "activeForm": "Reading"},
         {"content": "write the fix", "status": "in_progress", "activeForm": "Writing"},
         {"content": "run the tests", "status": "pending", "activeForm": "Running"}]
#: Seconds the client "runs" the tools between the tool_use reply and the tool_result request. The tool span opens
#: when the tool_use is seen (before this sleep starts) and closes when the result arrives, so it lasts >= TOOL_GAP_S.
TOOL_GAP_S = 0.6


def run(ctx):
    from ..harness import CLAUDE_TOOLS
    c = ctx.claude()
    bash = {"type": "tool_use", "id": "toolu_sbx_bash_0001", "name": "Bash",
            "input": {"command": "git status --short", "description": "Show status"}}
    todo = {"type": "tool_use", "id": "toolu_sbx_todo_0001", "name": "TodoWrite", "input": {"todos": TODOS}}
    ctx.fake.enqueue("messages",
                     {"blocks": [{"type": "text", "text": "Checking."}, bash, todo],
                      "usage": {"input_tokens": 400, "output_tokens": 50}},
                     {"blocks": [{"type": "text", "text": "Clean tree."}],
                      "usage": {"input_tokens": 480, "output_tokens": 12}})
    prompt = {"role": "user", "content": f"check the repo status {ctx.nonce}"}
    r1 = c.messages([prompt], tools=CLAUDE_TOOLS)
    ctx.eq("turn 1 relayed", r1.status, 200)
    time.sleep(TOOL_GAP_S)  # the "tool execution" time between the tool_use and its result
    assistant = {"role": "assistant", "content": [
        {"type": "text", "text": "Checking."},
        {"type": "tool_use", "id": bash["id"], "name": "Bash", "input": bash["input"]},
        {"type": "tool_use", "id": todo["id"], "name": "TodoWrite", "input": todo["input"]}]}
    results = {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": bash["id"], "content": " M src/lib.rs\n"},
        {"type": "tool_result", "tool_use_id": todo["id"], "content": "Todos have been modified successfully."}]}
    r2 = c.messages([prompt, assistant, results], tools=CLAUDE_TOOLS)
    ctx.eq("turn 2 (tool results) relayed", r2.status, 200)
    up = ctx.fake.requests_for("messages")
    ctx.check("tool_result echoed upstream", len(up) == 2 and "toolu_sbx_bash_0001" in str(up[-1]["body"]),
              f"{len(up)} upstream requests")

    runs = ctx.expect_rows("run recorded", "SELECT run_id FROM cc_runs WHERE run_id=%s", (c.session_id,))
    if not runs:
        return
    rid = runs[0]["run_id"]
    spans = ctx.expect_rows("Bash tool span recorded",
                            "SELECT * FROM cc_spans WHERE run_id=%s AND kind='tool'", (rid,),
                            where=lambda s: s.get("name") == "Bash", timeout=25)
    if spans:
        s = spans[0]
        dur = (s["end_time"] - s["start_time"]).total_seconds() if s.get("end_time") else None
        ctx.check("tool span has start and end time", dur is not None and dur >= 0, s)
        ctx.ge(f"tool span duration covers the tool gap (>= {TOOL_GAP_S}s)", dur, TOOL_GAP_S)
        if ctx.has_column("cc_spans", "command_head"):
            ctx.check("command_head is the command's head (git ...)",
                      (s.get("command_head") or "").startswith("git"), s.get("command_head"))
        else:
            ctx.skip_check("command_head", "cc_spans.command_head does not exist in this worktree "
                                           "(command-head feature absent)")
    ctx.expect_rows("TodoWrite tool span recorded", "SELECT name FROM cc_spans WHERE run_id=%s AND kind='tool'",
                    (rid,), where=lambda s: s.get("name") == "TodoWrite")
    ctx.expect_dash("dashboard timeline answers for the run", f"/api/runs/{rid}/timeline")
    ctx.proxy_alive()
