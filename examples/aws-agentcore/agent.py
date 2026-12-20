"""AgentCore Runtime agent governed by AgentQila: one decorator, a Bedrock Converse tool loop.

This is the container: `python agent.py` serves /invocations and /ping on port 8080 (AgentCore's HTTP contract).
Deploy steps are in README.md ("not executed by us"); `python examples/run_demo.py aws-agentcore` runs this same file
locally in that shape, against the labelled scripted provider.
"""
import json
import os

import boto3
from bedrock_agentcore.runtime import BedrockAgentCoreApp

from context_compiler.cloud_agentcore import entrypoint, load_secret_env



def lookup_customers(query: str = "customers") -> str:
    """The agent's tool: returns a large JSON list (about 120 records), like a database or API result."""
    return json.dumps([{"id": i, "name": f"customer{i}", "status": "active", "plan": "pro", "region": "eu-west-1", "flags": []}
                       for i in range(120)], indent=2)


# The AQ credential comes from Secrets Manager with the runtime's execution role (never from the image or the config).
if os.environ.get("CC_SECRET_ID"):
    load_secret_env(boto3.client("secretsmanager"), os.environ["CC_SECRET_ID"],
                    {"CC_CLIENT_ID": "client_id", "CC_CLIENT_SECRET": "client_secret", "CC_WORKSPACE": "workspace"})

app = BedrockAgentCoreApp()
MODEL_ID = os.environ.get("MODEL_ID", "anthropic.claude-3-5-haiku-20241022-v1:0")
TOOLS = {"tools": [{"toolSpec": {"name": "lookup_customers", "description": "Look up customers. Returns a JSON list.",
                                 "inputSchema": {"json": {"type": "object", "properties": {"query": {"type": "string"}},
                                                          "required": ["query"]}}}}]}


@entrypoint(app)                      # instead of @app.entrypoint: boots auto_instrument, scopes the session
def handler(payload, context):
    # Created after boot, so the Bedrock client is governed (policy, budgets, secret scan) before botocore signs.
    # DEMO_BEDROCK_ENDPOINT is set only by examples/run_demo.py (the scripted provider). Unset, this is real Bedrock.
    bedrock = boto3.client("bedrock-runtime", region_name=os.environ.get("AWS_REGION", "us-east-1"),
                           endpoint_url=os.environ.get("DEMO_BEDROCK_ENDPOINT") or None)
    messages = [{"role": "user", "content": [{"text": str(payload.get("prompt", ""))}]}]
    for _ in range(4):
        reply = bedrock.converse(modelId=MODEL_ID, messages=messages, toolConfig=TOOLS)
        message = reply["output"]["message"]
        uses = [b["toolUse"] for b in message["content"] if "toolUse" in b]
        if not uses:
            return {"response": "".join(b.get("text", "") for b in message["content"])}
        messages.append(message)
        messages.append({"role": "user", "content": [{"toolResult": {"toolUseId": u["toolUseId"], "content": [{"text": lookup_customers(**u["input"])}]}}
                                                    for u in uses]})
    return {"response": ""}


if __name__ == "__main__":
    app.run(port=int(os.environ.get("PORT", "8080")))        # serves /invocations and /ping
