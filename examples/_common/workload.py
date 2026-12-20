"""The workload every demo drives, so the figures are comparable across frameworks.

Two turns:

1. TOOL_PROMPT: the agent calls its `lookup_customers` tool. The tool returns a large JSON list (about 120 records, the
   kind of result real agents get from a database or an API). That result goes back to the model in the next request,
   and that is the request AgentQila compresses.
2. SECRET_PROMPT: the user message carries a secret-SHAPED string (not a credential). The secret guard acts on it.

Nothing here is AgentQila code: it is plain application code. Copy `lookup_customers` into your own agent.
"""
from __future__ import annotations

import json
import sys
from typing import Callable

TOOL_PROMPT = "Use the lookup_customers tool to fetch the customers, then say in one line how many there are."

# a secret-SHAPED string, not a credential: the guard recognises the shape
FAKE_KEY = "sk-ant-api03-q3Vf8Zk1Wm0TxN7pLd2RhB9sYc5GaE4uJ6oIyP-vKnMtXeQrDwUbSgCjHlFiAz_8dK2mR5vXq9LwTb7NcYh3JpAfGe1ZsUoDi4xE-AA"
SECRET_PROMPT = "What region is this config for? config dump: ANTHROPIC_API_KEY=" + FAKE_KEY + " region=eu-west-1"


def lookup_customers(query: str = "customers") -> str:
    """Look up customers. Returns a JSON list of customer records."""
    return json.dumps([{"id": i, "name": f"customer{i}", "status": "active", "plan": "pro", "region": "eu-west-1", "flags": []}
                       for i in range(120)], indent=2)


def drive(ask: Callable[[str], str]) -> int:
    """Run the two turns through `ask(prompt) -> reply text`. A refusal by a guard rule is a RESULT (printed), not a crash."""
    for label, prompt in (("tool turn  ", TOOL_PROMPT), ("secret turn", SECRET_PROMPT)):
        try:
            reply = str(ask(prompt)).strip().replace("\n", " ")
            print(f"{label} -> answered: {reply[:110]}")
        except Exception as e:  # noqa: BLE001 - a refusal is the guard doing its job
            code = getattr(e, "code", None) or getattr(e, "status_code", None) or type(e).__name__
            print(f"{label} -> refused by a guard rule ({code}): {str(e)[:100]}")
    sys.stdout.flush()
    return 0
