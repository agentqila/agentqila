"""AWS Strands Agents SDK agent governed by AgentQila.

THE INTEGRATION: the first import (governs the provider client) and `govern(...)` (tool check and run structure).
Strands' default model is Bedrock, which the embedded adapter refuses (it cannot be governed before AWS signs the
request). This demo uses Strands' OpenAI model so it runs keyless; for Bedrock see ../aws-agentcore.
"""
import context_compiler.autowire as cc_wire  # <- one line: provider clients and framework hooks

import os
import sys
from pathlib import Path

from strands import Agent, tool
from strands.models.openai import OpenAIModel

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_common"))
from workload import drive, lookup_customers  # noqa: E402


@tool
def lookup_customers_tool(query: str) -> str:
    """Look up customers. Returns a JSON list of customer records."""
    return lookup_customers(query)


# DEMO_OPENAI_BASE_URL is set only by examples/run_demo.py (the scripted provider). Unset, this is the real OpenAI API.
client_args = {"base_url": os.environ["DEMO_OPENAI_BASE_URL"]} if os.environ.get("DEMO_OPENAI_BASE_URL") else {}
model = OpenAIModel(client_args=client_args, model_id=os.environ.get("OPENAI_MODEL", "gpt-4o-mini"))
agent = Agent(name="analyst", model=model, tools=[lookup_customers_tool], callback_handler=None,
              system_prompt="You are a concise customer-support analyst.")
agent = cc_wire.status().govern(agent)  # <- tool check + run structure (a no-op when AgentQila is not wired)


def ask(prompt: str) -> str:
    return str(agent(prompt))


if __name__ == "__main__":
    sys.exit(drive(ask))
