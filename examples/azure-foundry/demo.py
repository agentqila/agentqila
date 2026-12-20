"""Foundry Agent Service "bring your own model" route: the request the managed service sends to YOUR gateway.

Foundry runs the agent loop inside Microsoft's service and calls the model through a connection whose base URL is your
gateway. Point that connection at the AgentQila proxy (`<proxy>/openai/v1`) with the static header
`X-CC-Token: <workspace token>`. This script sends the same kind of requests that connection sends (OpenAI Chat
Completions, the service's own tool loop) to the proxy, so you see exactly what the proxy records for a Foundry agent.

It is a CLIENT standing in for Foundry's inference plane. It is not Foundry, and nothing here calls Azure.
Run it with `python examples/run_demo.py azure-foundry`.
"""
import json
import os
import sys
from pathlib import Path

from openai import OpenAI

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_common"))
from workload import drive, lookup_customers  # noqa: E402

# the connection's base URL and static header (set by run_demo.py; in Foundry you type them into the connection)
client = OpenAI(base_url=os.environ["OPENAI_BASE_URL"], api_key=os.environ.get("OPENAI_API_KEY", "x"),
                default_headers={"User-Agent": "foundry-agent-service (scripted client)",
                                 **({"X-CC-Token": os.environ["CC_PROXY_TOKEN"]} if os.environ.get("CC_PROXY_TOKEN") else {})})
MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
TOOLS = [{"type": "function", "function": {
    "name": "lookup_customers", "description": "Look up customers. Returns a JSON list of customer records.",
    "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}}]


def ask(prompt: str) -> str:
    messages = [{"role": "user", "content": prompt}]
    for _ in range(4):  # the service's own loop: model call, run the tool, model call
        reply = client.chat.completions.create(model=MODEL, messages=messages, tools=TOOLS).choices[0].message
        if not reply.tool_calls:
            return reply.content or ""
        messages.append(reply.model_dump(exclude_none=True))
        for call in reply.tool_calls:
            messages.append({"role": "tool", "tool_call_id": call.id,
                             "content": lookup_customers(**json.loads(call.function.arguments or "{}"))})
    return ""


if __name__ == "__main__":
    sys.exit(drive(ask))
