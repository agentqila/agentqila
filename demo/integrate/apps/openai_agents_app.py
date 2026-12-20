"""OpenAI Agents SDK, governed in-process (embedded).  Usage: python app.py MODEL PROMPT"""
import sys

# AGENTQILA_LINE
from agents import Agent, Runner, set_tracing_disabled

set_tracing_disabled(True)  # demo only: no trace upload to the OpenAI platform (the provider here is scripted)
agent = Agent(name="assistant", instructions="answer briefly", model=sys.argv[1])
print(Runner.run_sync(agent, sys.argv[2]).final_output)
