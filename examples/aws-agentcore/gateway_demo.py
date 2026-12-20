"""The AgentCore Gateway REQUEST interceptor, called the way the Gateway calls it (a Lambda handler, in-process).

Each event is shaped like the documented interceptor input (an MCP JSON-RPC `tools/call` in
`mcp.gatewayRequest.body`). The handler is the real `request_interceptor()` from context_compiler.cloud_gateway_hooks, with
a real runtime connected to the dashboard named in CC_URL: the verdicts are the workspace's real tool decisions.
Run it with `python examples/run_demo.py aws-gateway`. Not run against a deployed Gateway.
"""
import json
import os
import sys

from context_compiler.cloud_gateway_hooks import request_interceptor
from context_compiler.embedded import Runtime

rt = Runtime.from_env()
if rt is None:
    sys.exit("set CC_URL and a credential (aq init --embedded writes them), or run: python examples/run_demo.py aws-gateway")
handler = request_interceptor(rt)                      # in a Lambda: handler = request_interceptor()


def event(rpc_id: int, method: str, tool: str = "") -> dict:
    body = {"jsonrpc": "2.0", "id": rpc_id, "method": method}
    if tool:
        body["params"] = {"name": tool, "arguments": {"query": "customers"}}
    return {"interceptorInputVersion": "1.0", "mcp": {"gatewayRequest": {"headers": {}, "body": body}}}


for i, (method, tool) in enumerate([("tools/list", ""), ("tools/call", "crm___lookup_customers"),
                                     ("tools/call", "finance___delete_invoices"), ("tools/call", "")], start=1):
    out = handler(event(i, method, tool), None)["mcp"]
    if "transformedGatewayResponse" in out:
        text = out["transformedGatewayResponse"]["body"]["result"]["content"][0]["text"]
        print(f"{method:<10} {tool or '-':<28} -> REFUSED at the gateway: {text}")
    else:
        print(f"{method:<10} {tool or '-':<28} -> forwarded to the target")
sys.stdout.flush()
rt.close()
