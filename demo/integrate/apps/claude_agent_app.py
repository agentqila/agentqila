"""Claude Agent SDK (plain query()), governed in-process (embedded).  Usage: python app.py MODEL PROMPT"""
import asyncio
import sys

# AGENTQILA_LINE
from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query


async def main() -> int:
    async for message in query(prompt=sys.argv[2], options=ClaudeAgentOptions(max_turns=1, model=sys.argv[1])):
        if isinstance(message, ResultMessage):
            print(message.result)
            return 1 if message.is_error else 0
    return 1


sys.exit(asyncio.run(main()))
