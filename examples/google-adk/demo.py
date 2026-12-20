"""Google Agent Development Kit (ADK) agent governed by AgentQila.

THE INTEGRATION: the first import (governs the provider client) and `govern(...)` (tool check and run structure).
ADK normally talks to Gemini; this demo gives it an OpenAI-compatible model (`OpenAILlm`) so the same script runs
against the scripted provider with no Google credentials. For Gemini on Vertex AI see ../google-agent-runtime.
"""
import context_compiler.autowire as cc_wire  # <- one line: provider clients and framework hooks

import asyncio
import os
import sys
from pathlib import Path

from google.adk.agents import LlmAgent
from google.adk.integrations.openai import OpenAILlm
from google.adk.runners import InMemoryRunner
from google.genai import types
from openai import AsyncOpenAI

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_common"))
from workload import drive, lookup_customers  # noqa: E402

# DEMO_OPENAI_BASE_URL is set only by examples/run_demo.py (the scripted provider). Unset, this is the real OpenAI API.
llm = OpenAILlm(model=os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
                client=AsyncOpenAI(base_url=os.environ.get("DEMO_OPENAI_BASE_URL")))
agent = LlmAgent(name="analyst", model=llm, instruction="You are a concise customer-support analyst.", tools=[lookup_customers])
agent = cc_wire.status().govern(agent)  # <- tool check + run structure (a no-op when AgentQila is not wired)

runner = InMemoryRunner(agent=agent, app_name="demo")
loop = asyncio.new_event_loop()  # one loop for every turn: the provider client is bound to the loop that first used it
_n = 0


async def _turn(prompt: str) -> str:
    global _n
    _n += 1
    session = await runner.session_service.create_session(app_name="demo", user_id="demo-user")
    text = ""
    async for event in runner.run_async(user_id="demo-user", session_id=session.id,
                                        new_message=types.Content(role="user", parts=[types.Part(text=prompt)])):
        if event.is_final_response() and event.content:
            text = "".join(p.text or "" for p in event.content.parts)
    return text


def ask(prompt: str) -> str:
    return loop.run_until_complete(_turn(prompt))


if __name__ == "__main__":
    sys.exit(drive(ask))
