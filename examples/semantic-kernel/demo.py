"""Microsoft Semantic Kernel governed by AgentQila.

THE INTEGRATION: the first import (governs the OpenAI client) and `govern(...)` (tool check and run structure).
"""
import context_compiler.autowire as cc_wire  # <- one line: provider clients and framework hooks

import asyncio
import os
import sys
from pathlib import Path

from openai import AsyncOpenAI
from semantic_kernel import Kernel
from semantic_kernel.connectors.ai.function_choice_behavior import FunctionChoiceBehavior
from semantic_kernel.connectors.ai.open_ai import OpenAIChatCompletion, OpenAIChatPromptExecutionSettings
from semantic_kernel.contents import ChatHistory
from semantic_kernel.functions import KernelArguments, kernel_function

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_common"))
from workload import drive, lookup_customers  # noqa: E402


class Customers:
    @kernel_function(name="lookup_customers", description="Look up customers. Returns a JSON list of customer records.")
    def lookup(self, query: str) -> str:
        return lookup_customers(query)


# DEMO_OPENAI_BASE_URL is set only by examples/run_demo.py (the scripted provider). Unset, this is the real OpenAI API.
service = OpenAIChatCompletion(ai_model_id=os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
                               async_client=AsyncOpenAI(base_url=os.environ.get("DEMO_OPENAI_BASE_URL")))
kernel = Kernel()
kernel.add_service(service)
kernel.add_plugin(Customers(), "customers")
kernel = cc_wire.status().govern(kernel)  # <- tool check + run structure (a no-op when AgentQila is not wired)
settings = OpenAIChatPromptExecutionSettings(function_choice_behavior=FunctionChoiceBehavior.Auto())
loop = asyncio.new_event_loop()  # one loop for every turn: the provider client is bound to the loop that first used it


async def _turn(prompt: str) -> str:
    history = ChatHistory()
    history.add_system_message("You are a concise customer-support analyst.")
    history.add_user_message(prompt)
    out = await service.get_chat_message_contents(chat_history=history, settings=settings, kernel=kernel, arguments=KernelArguments())
    return str(out[0])


def ask(prompt: str) -> str:
    return loop.run_until_complete(_turn(prompt))


if __name__ == "__main__":
    sys.exit(drive(ask))
