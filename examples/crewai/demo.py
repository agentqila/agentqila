"""CrewAI crew governed by AgentQila.

THE INTEGRATION: the first import (governs the provider client) and `govern(...)` (tool check and run structure
for the crew).
"""
import context_compiler.autowire as cc_wire  # <- one line: provider clients and framework hooks

import os
import sys
from pathlib import Path

from crewai import LLM, Agent, Crew, Task
from crewai.tools import tool

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_common"))
from workload import drive, lookup_customers  # noqa: E402


@tool("lookup_customers")
def lookup_customers_tool(query: str) -> str:
    """Look up customers. Returns a JSON list of customer records."""
    return lookup_customers(query)


# DEMO_OPENAI_BASE_URL is set only by examples/run_demo.py (the scripted provider). Unset, this is the real OpenAI API.
def ask(prompt: str) -> str:
    # one crew per request: a governed LLM belongs to exactly one govern(...) call
    llm = LLM(model="openai/" + os.environ.get("OPENAI_MODEL", "gpt-4o-mini"), base_url=os.environ.get("DEMO_OPENAI_BASE_URL"),
              api_key=os.environ.get("OPENAI_API_KEY"), is_litellm=False)
    analyst = Agent(role="Analyst", goal="Answer customer questions briefly", backstory="A concise customer-support analyst.",
                    llm=llm, tools=[lookup_customers_tool], allow_delegation=False, max_iter=5)
    task = Task(description=prompt, expected_output="One short line.", agent=analyst)
    crew = Crew(agents=[analyst], tasks=[task], memory=False, cache=False, verbose=False, tracing=False)
    crew = cc_wire.status().govern(crew)  # <- tool check + run structure (a no-op when AgentQila is not wired)
    return str(crew.kickoff().raw)


if __name__ == "__main__":
    sys.exit(drive(ask))
