"""LangChain / LangGraph agent governed by AgentQila.

THE INTEGRATION: the first import (governs every OpenAI/Anthropic client the framework creates) and `govern(...)`
(adds the tool check and run structure for LangChain/LangGraph objects).
"""
import context_compiler.autowire as cc_wire  # <- one line: provider clients and framework hooks

import os
import sys
from pathlib import Path

from langchain.agents import create_agent
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_common"))
from workload import drive, lookup_customers  # noqa: E402


@tool
def lookup_customers_tool(query: str) -> str:
    """Look up customers. Returns a JSON list of customer records."""
    return lookup_customers(query)


# DEMO_OPENAI_BASE_URL is set only by examples/run_demo.py (the scripted provider). Unset, this is the real OpenAI API.
model = ChatOpenAI(model=os.environ.get("OPENAI_MODEL", "gpt-4o-mini"), base_url=os.environ.get("DEMO_OPENAI_BASE_URL"),
                   max_retries=0, use_responses_api=False)
cc = cc_wire.status()
model = cc.govern(model)  # <- governs the chat model (a no-op when AgentQila is not wired)
middleware = []
if cc.active:  # <- the run id per invocation and the tool check; keep it LAST in the middleware list
    from context_compiler.embedded_langchain import GovernedMiddleware
    middleware = [GovernedMiddleware(cc.rt)]
agent = create_agent(model, [lookup_customers_tool], system_prompt="You are a concise customer-support analyst.",
                     middleware=middleware)


def ask(prompt: str) -> str:
    out = agent.invoke({"messages": [{"role": "user", "content": prompt}]}, config={"recursion_limit": 12})
    return out["messages"][-1].content


if __name__ == "__main__":
    sys.exit(drive(ask))
