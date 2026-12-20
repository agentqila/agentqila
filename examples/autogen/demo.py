"""AutoGen (AgentChat) agent governed by AgentQila.

THE INTEGRATION: the first import (governs the OpenAI client AutoGen creates) and `govern(...)` (tool check and run
structure for AutoGen agents and teams).
"""
import context_compiler.autowire as cc_wire  # <- one line: provider clients and framework hooks

import asyncio
import os
import sys
from pathlib import Path

from autogen_agentchat.agents import AssistantAgent
from autogen_ext.models.openai import OpenAIChatCompletionClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_common"))
from workload import drive, lookup_customers  # noqa: E402

# DEMO_OPENAI_BASE_URL is set only by examples/run_demo.py (the scripted provider). Unset, this is the real OpenAI API.
model_client = OpenAIChatCompletionClient(model=os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
                                          base_url=os.environ.get("DEMO_OPENAI_BASE_URL"))
agent = AssistantAgent("analyst", model_client=model_client, tools=[lookup_customers], reflect_on_tool_use=True,
                       system_message="You are a concise customer-support analyst.")
agent = cc_wire.status().govern(agent)  # <- tool check + run structure (a no-op when AgentQila is not wired)


loop = asyncio.new_event_loop()  # one loop for every turn: the OpenAI client is bound to the loop that first used it


def ask(prompt: str) -> str:
    result = loop.run_until_complete(agent.run(task=prompt))
    return str(result.messages[-1].to_text())


if __name__ == "__main__":
    sys.exit(drive(ask))
