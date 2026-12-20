"""CrewAI, governed in-process (embedded).  Usage: python app.py MODEL PROMPT"""
import sys

# AGENTQILA_LINE
from crewai import LLM, Agent, Crew, Task

writer = Agent(role="writer", goal="answer briefly", backstory="a terse assistant", llm=LLM(model="openai/" + sys.argv[1]))
task = Task(description=sys.argv[2], expected_output="one short sentence", agent=writer)
print(Crew(agents=[writer], tasks=[task]).kickoff())
