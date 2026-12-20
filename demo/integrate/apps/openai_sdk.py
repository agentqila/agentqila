"""OpenAI SDK, governed in-process (embedded).  Usage: python app.py MODEL PROMPT"""
import sys

# AGENTQILA_LINE
import openai

client = openai.OpenAI()
reply = client.chat.completions.create(model=sys.argv[1], messages=[{"role": "user", "content": sys.argv[2]}])
print(reply.choices[0].message.content)
