"""Pydantic AI, governed in-process (embedded).  Usage: python app.py MODEL PROMPT"""
import sys

# AGENTQILA_LINE
from pydantic_ai import Agent

agent = Agent("openai:" + sys.argv[1], instructions="answer briefly")
print(agent.run_sync(sys.argv[2]).output)
