"""Plain OpenAI Python client, governed by AgentQila with one import.

THE INTEGRATION is the first import. Everything below is an ordinary OpenAI tool-calling loop.
"""
import context_compiler.autowire  # noqa: F401  <- the integration: every OpenAI client created from here on is governed

import json
import os
import sys
from pathlib import Path

from openai import OpenAI

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_common"))
from workload import drive, lookup_customers  # noqa: E402

# DEMO_OPENAI_BASE_URL is set only by examples/run_demo.py (the scripted provider). Unset, this is the real OpenAI API.
client = OpenAI(base_url=os.environ.get("DEMO_OPENAI_BASE_URL"))
MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
TOOLS = [{"type": "function", "function": {
    "name": "lookup_customers", "description": "Look up customers. Returns a JSON list of customer records.",
    "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}}]


def ask(prompt: str) -> str:
    messages = [{"role": "user", "content": prompt}]
    for _ in range(4):
        reply = client.chat.completions.create(model=MODEL, messages=messages, tools=TOOLS).choices[0].message
        if not reply.tool_calls:
            return reply.content or ""
        messages.append(reply.model_dump(exclude_none=True))
        for call in reply.tool_calls:  # run the tool, send its (large) result back: this request is what gets compressed
            args = json.loads(call.function.arguments or "{}")
            messages.append({"role": "tool", "tool_call_id": call.id, "content": lookup_customers(**args)})
    return ""


if __name__ == "__main__":
    sys.exit(drive(ask))
