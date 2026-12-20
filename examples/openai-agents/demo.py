"""OpenAI Agents SDK agent governed by AgentQila.

THE INTEGRATION: the first import, then run the agent through `cc_runner` with the runtime's model provider. The embedded
runtime governs Chat Completions (not the SDK's default Responses API), so the process default is switched to it.
"""
import context_compiler.autowire as cc_wire  # <- one line: provider clients and framework hooks

import os
import sys
from pathlib import Path

import agents
from agents import Agent, OpenAIChatCompletionsModel, RunConfig, Runner, function_tool, set_tracing_disabled
from openai import AsyncOpenAI

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_common"))
from workload import drive, lookup_customers  # noqa: E402

set_tracing_disabled(True)  # the SDK's own trace export goes to platform.openai.com; not part of this demo
agents.set_default_openai_api("chat_completions")  # <- required: the Responses API is not governed

# DEMO_OPENAI_BASE_URL is set only by examples/run_demo.py (the scripted provider). Unset, this is the real OpenAI API.
client = AsyncOpenAI(base_url=os.environ.get("DEMO_OPENAI_BASE_URL"))
MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
cc = cc_wire.status()

if cc.active:  # governed: the runtime's model provider wraps the client, cc_runner binds the run
    from context_compiler.embedded_openai_agents import GovernedModelProvider, cc_runner, govern_agent
    agent = govern_agent(cc.rt, Agent(name="analyst", instructions="You are a concise customer-support analyst.",
                                      model=MODEL, tools=[function_tool(lookup_customers)]))
    config = RunConfig(tracing_disabled=True, model_provider=GovernedModelProvider(cc.rt, client=client))

    def ask(prompt: str) -> str:
        return str(cc_runner.run_sync(cc.rt, agent, prompt, run_config=config).final_output)
else:          # the same agent without AgentQila (the baseline run)
    agent = Agent(name="analyst", instructions="You are a concise customer-support analyst.",
                  model=OpenAIChatCompletionsModel(model=MODEL, openai_client=client), tools=[function_tool(lookup_customers)])

    def ask(prompt: str) -> str:
        return str(Runner.run_sync(agent, prompt, run_config=RunConfig(tracing_disabled=True)).final_output)


if __name__ == "__main__":
    sys.exit(drive(ask))
