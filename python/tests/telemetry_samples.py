"""A finished request (TraceRecorder with steps, timing marks and usage) for telemetry export tests."""
from context_compiler.trace import TraceRecorder

KEY = bytes(range(32))
SAMPLE_USAGE = {"model": "claude-opus-5-5", "input_tokens": 12, "cache_read_tokens": 3000, "cache_write_tokens": 100,
                "cache_write_1h_tokens": 0, "output_tokens": 5}
SAMPLE_DECISIONS = [
    {"tool": "Bash", "command_class": "git status", "outcome": "approved", "interrupted": False, "gap_ms": 4200,
     "client_version": "2.1.291"},
    {"tool": "Bash", "command_class": "rm", "outcome": "rejected_user", "interrupted": True, "gap_ms": 4200,
     "client_version": "2.1.291"},
]


def sample_trace(warn: bool = False, error: bool = False) -> TraceRecorder:
    t = TraceRecorder(agent_id="claude-code", model="claude-opus-5-5")
    t.policy = {"provider": "anthropic", "client": "claude_code"}
    t.link(conversation_id="c0ffee00c0ffee00", model="claude-opus-5-5")
    t.run_id = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
    t.started_at = 1_760_000_000.0
    t._marks = {"send": 3.5, "headers": 40.0, "first_byte": 41.0, "last_byte": 90.0, "done": 95.0}
    t.timing_flags["streamed"] = True
    t.step("provider_policy", "applied", "anthropic+claude_code")
    t.step("forward", "passed", "HTTP 200 (stream)")
    if warn:
        t.step("runaway_guard", "warned", "AgentQila guard: session spend in /home/alice/secret-project")
    if error:
        t.step("response_scan", "error", "RuntimeError: request continued unchanged", detail={"error": "RuntimeError"})
    t.usage_row = dict(SAMPLE_USAGE)
    return t
