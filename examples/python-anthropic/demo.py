"""Plain Anthropic Python client, governed by AgentQila with one import.

THE INTEGRATION is the first import. Everything below is an ordinary Anthropic tool-use loop.
"""
import context_compiler.autowire  # noqa: F401  <- the integration: every Anthropic client created from here on is governed

import os
import sys
from pathlib import Path

import anthropic

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_common"))
from workload import drive, lookup_customers  # noqa: E402

# DEMO_ANTHROPIC_BASE_URL is set only by examples/run_demo.py (the scripted provider). Unset, this is the real API.
client = anthropic.Anthropic(base_url=os.environ.get("DEMO_ANTHROPIC_BASE_URL"))
MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-4-5")
TOOLS = [{"name": "lookup_customers", "description": "Look up customers. Returns a JSON list of customer records.",
          "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}]


def ask(prompt: str) -> str:
    messages = [{"role": "user", "content": prompt}]
    for _ in range(4):
        reply = client.messages.create(model=MODEL, max_tokens=256, messages=messages, tools=TOOLS)
        text = "".join(b.text for b in reply.content if b.type == "text")
        uses = [b for b in reply.content if b.type == "tool_use"]
        if not uses:
            return text
        messages.append({"role": "assistant", "content": [b.model_dump() for b in reply.content]})
        # run the tool, send its (large) result back: this request is what gets compressed
        messages.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": u.id,
                                                      "content": lookup_customers(**u.input)} for u in uses]})
    return ""


if __name__ == "__main__":
    sys.exit(drive(ask))
