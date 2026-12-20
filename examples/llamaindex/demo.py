"""LlamaIndex FunctionAgent governed by AgentQila.

THE INTEGRATION: the first import (governs the OpenAI client and registers the LlamaIndex span handler) and
`govern(...)` (wraps the agent's tools so each is checked when it runs).
"""
import context_compiler.autowire as cc_wire  # <- one line: provider clients and framework hooks

import asyncio
import os
import sys
from pathlib import Path

from llama_index.core.agent.workflow import FunctionAgent
from llama_index.core.tools import FunctionTool
from llama_index.llms.openai import OpenAI

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_common"))
from workload import drive, lookup_customers  # noqa: E402

# DEMO_OPENAI_BASE_URL is set only by examples/run_demo.py (the scripted provider). Unset, this is the real OpenAI API.
llm = OpenAI(model=os.environ.get("OPENAI_MODEL", "gpt-4o-mini"), api_base=os.environ.get("DEMO_OPENAI_BASE_URL"),
             api_key=os.environ.get("OPENAI_API_KEY"), max_tokens=256)
agent = FunctionAgent(name="analyst", llm=llm, tools=[FunctionTool.from_defaults(lookup_customers)],
                      system_prompt="You are a concise customer-support analyst.")
agent = cc_wire.status().govern(agent)  # <- tool check + run structure (a no-op when AgentQila is not wired)

loop = asyncio.new_event_loop()  # one loop for every turn: the provider client is bound to the loop that first used it


async def _turn(prompt: str) -> str:
    return str(await agent.run(user_msg=prompt))  # agent.run needs a running event loop


def ask(prompt: str) -> str:
    return loop.run_until_complete(_turn(prompt))


if __name__ == "__main__":
    sys.exit(drive(ask))
