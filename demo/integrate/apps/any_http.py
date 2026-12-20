"""Any HTTP client (no SDK, no AgentQila import): a bare POST to the proxy.  Usage: python app.py MODEL PROMPT"""
import os
import sys

import httpx
from dotenv import load_dotenv; load_dotenv()  # [AgentQila] read the .env that `aq adopt apply` wrote

r = httpx.post(os.environ["OPENAI_BASE_URL"] + "/chat/completions",  # [AgentQila] the proxy URL from .env
               headers={"Authorization": "Bearer " + os.environ["CC_PROXY_TOKEN"]},  # [AgentQila] the proxy token
               json={"model": sys.argv[1], "messages": [{"role": "user", "content": sys.argv[2]}]}, timeout=60)
if r.status_code != 200:
    sys.exit(f"HTTP {r.status_code}: {r.text[:200]}")
print(r.json()["choices"][0]["message"]["content"])
