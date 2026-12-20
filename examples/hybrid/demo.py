"""The embedded half of the hybrid demo: two agents of ONE application, autowired.

The other half is Claude Code (or any client) pointed at the proxy with the same application's workspace token
(see ../claude-code). `aq init --hybrid` sets up both for one application.

In hybrid mode the SDK client keeps the provider's own URL: a client pointed at the proxy from inside an embedded
application is refused (`embedded_behind_proxy`), because the call would be governed twice.
"""
import context_compiler.autowire as cc_wire  # <- the integration; the proxy half needs no code

import os
import sys
from pathlib import Path

import anthropic

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_common"))
from workload import SECRET_PROMPT, TOOL_PROMPT, lookup_customers  # noqa: E402

# DEMO_ANTHROPIC_BASE_URL is set only by examples/run_demo.py (the scripted provider). Unset, this is the real API.
client = anthropic.Anthropic(base_url=os.environ.get("DEMO_ANTHROPIC_BASE_URL"))
MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-4-5")
TOOLS = [{"name": "lookup_customers", "description": "Look up customers. Returns a JSON list of customer records.",
          "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}]


def run_agent(name: str, prompt: str) -> str:
    rt = cc_wire.status().rt  # None when AgentQila is not wired
    import contextlib
    scope = rt.exec_scope("agent", name) if rt is not None else contextlib.nullcontext()
    with scope:  # names the agent in the dashboard registry
        messages = [{"role": "user", "content": prompt}]
        for _ in range(4):
            r = client.messages.create(model=MODEL, max_tokens=256, messages=messages, tools=TOOLS)
            uses = [b for b in r.content if b.type == "tool_use"]
            if not uses:
                return "".join(b.text for b in r.content if b.type == "text")
            messages.append({"role": "assistant", "content": [b.model_dump() for b in r.content]})
            messages.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": u.id,
                                                          "content": lookup_customers(**u.input)} for u in uses]})
    return ""


if __name__ == "__main__":
    for agent, prompt in (("planner", TOOL_PROMPT), ("summarizer", SECRET_PROMPT)):
        try:
            print(f"{agent:<10} -> answered: {run_agent(agent, prompt)[:100]}")
        except Exception as e:  # noqa: BLE001 - a guard refusal is a result
            print(f"{agent:<10} -> refused by a guard rule: {str(e)[:100]}")
    rt = cc_wire.status().rt
    if rt is not None:
        rt.close()
