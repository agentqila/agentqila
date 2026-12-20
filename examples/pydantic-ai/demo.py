"""Pydantic AI agent governed by AgentQila.

THE INTEGRATION: the first import (governs the OpenAI client) and `govern(...)` (tool check and run structure).
"""
import context_compiler.autowire as cc_wire  # <- one line: provider clients and framework hooks

import os
import sys
from pathlib import Path

from pydantic_ai import Agent
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_common"))
from workload import drive, lookup_customers  # noqa: E402

# DEMO_OPENAI_BASE_URL is set only by examples/run_demo.py (the scripted provider). Unset, this is the real OpenAI API.
model = OpenAIChatModel(os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
                        provider=OpenAIProvider(base_url=os.environ.get("DEMO_OPENAI_BASE_URL")))
agent = Agent(model, system_prompt="You are a concise customer-support analyst.", tools=[lookup_customers])
cc = cc_wire.status()
agent = cc.govern(agent)  # <- validates the agent (a no-op when AgentQila is not wired)


def ask(prompt: str) -> str:
    if cc.active:  # <- cc_runner adds the capability that checks each tool and structures the run
        from context_compiler.embedded_pydantic_ai import cc_runner
        return str(cc_runner.run_sync(cc.rt, agent, prompt).output)
    return str(agent.run_sync(prompt).output)


if __name__ == "__main__":
    sys.exit(drive(ask))
