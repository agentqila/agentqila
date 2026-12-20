"""LangChain, governed in-process (embedded).  Usage: python app.py MODEL PROMPT"""
import sys

# AGENTQILA_LINE
from langchain_openai import ChatOpenAI

llm = ChatOpenAI(model=sys.argv[1])
print(llm.invoke(sys.argv[2]).content)
