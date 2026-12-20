"""Anthropic SDK, governed through the AgentQila proxy.  Usage: python app.py MODEL PROMPT"""
import os
import sys

import anthropic
from dotenv import load_dotenv; load_dotenv()  # [AgentQila] read the .env that `aq adopt apply` wrote

client = anthropic.Anthropic(api_key=os.environ["CC_PROXY_TOKEN"])  # [AgentQila] the proxy token is the API key
reply = client.messages.create(model=sys.argv[1], max_tokens=64, messages=[{"role": "user", "content": sys.argv[2]}])
print(reply.content[0].text)
