"""Microsoft Agent Framework agent governed by AgentQila.

THE INTEGRATION: the first import (governs the OpenAI-family client) and `govern(...)` (tool check, run structure).
For Azure OpenAI and Foundry see ../azure-foundry.
"""
import context_compiler.autowire as cc_wire  # <- one line: provider clients and framework hooks

import asyncio
import os
import sys
from pathlib import Path

from agent_framework.openai import OpenAIChatCompletionClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_common"))
from workload import drive, lookup_customers  # noqa: E402

# DEMO_OPENAI_BASE_URL is set only by examples/run_demo.py (the scripted provider). Unset, this is the real OpenAI API.
client = OpenAIChatCompletionClient(model=os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
                                    base_url=os.environ.get("DEMO_OPENAI_BASE_URL"),
                                    api_key=os.environ.get("OPENAI_API_KEY"))
agent = client.as_agent(name="analyst", instructions="You are a concise customer-support analyst.", tools=[lookup_customers])
agent = cc_wire.status().govern(agent)  # <- tool check + run structure (a no-op when AgentQila is not wired)

loop = asyncio.new_event_loop()  # one loop for every turn: the provider client is bound to the loop that first used it


cc = cc_wire.status()


def ask(prompt: str) -> str:
    if cc.active:  # <- cc_runner binds the run (the agent middleware already checks each tool)
        from context_compiler.embedded_msaf import cc_runner
        return str(loop.run_until_complete(cc_runner.run(cc.rt, agent, prompt)))
    return str(loop.run_until_complete(agent.run(prompt)))


if __name__ == "__main__":
    sys.exit(drive(ask))
