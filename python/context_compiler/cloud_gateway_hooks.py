"""AgentCore Gateway REQUEST interceptor: the tool check for MCP `tools/call` made at the platform's gateway.

    # lambda_function.py of the interceptor Lambda
    from context_compiler.cloud_gateway_hooks import request_interceptor
    lambda_handler = request_interceptor()          # Runtime.from_env() at cold start (CC_URL + a credential)

Gateway invokes the Lambda before it calls the target. For a JSON-RPC `tools/call` the handler asks the core
(`rt.tool_call`, Rust) whether the tool may run; a withheld tool is answered by the gateway itself with an MCP tool
error (`transformedGatewayResponse`) and never reaches the target. Everything else (`tools/list`, `initialize`, HTTP
targets) passes through unchanged. If no verdict can be had (control plane unreachable, no bundle) the call is refused:
a tool whose verdict cannot be computed must not run.

The interceptor payload and output shapes are quoted from
https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-interceptors-types.html (read 2026-11-21):
input `{"interceptorInputVersion": "1.0", "mcp": {"gatewayRequest": {"body": {...JSON-RPC...}}}}`, output
`{"interceptorOutputVersion": "1.0", "mcp": {"transformedGatewayRequest": {"body": ...}}}`, or
`transformedGatewayResponse` to answer without calling the target. NOT verified against a deployed Gateway.

Unverified assumption: the gateway names tools `<target>___<tool>` (three underscores). `server_separator` splits it into
the server and tool the core's tool key uses; set it to None to decide the name as given.

What this does not do: it sees the tool name only (never the arguments, by design of `rt.tool_call`); it does not map
the caller's JWT to an AgentQila person (the check runs as the runtime principal). The model call is not
visible here: Gateway interceptors cover MCP and HTTP/inference targets, see the spec.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

logger = logging.getLogger("context_compiler.cloud_gateway_hooks")

VERSION = "1.0"


def _tool_text(code: str) -> str:
    return f"AgentQila refused this tool call ({code})."


def _denied(rpc_id: Any, code: str) -> dict:
    return {"interceptorOutputVersion": VERSION,
            "mcp": {"transformedGatewayResponse": {
                "statusCode": 200,
                "body": {"jsonrpc": "2.0", "id": rpc_id,
                         "result": {"isError": True, "content": [{"type": "text", "text": _tool_text(code)}]}}}}}


def _pass(gateway_request: dict) -> dict:
    forward: dict = {"body": gateway_request.get("body")}
    if isinstance(gateway_request.get("headers"), dict):
        forward["headers"] = gateway_request["headers"]
    return {"interceptorOutputVersion": VERSION, "mcp": {"transformedGatewayRequest": forward}}


def scoped(rt: Any, label: str) -> Any:
    """A minimal execution scope for a verdict made outside any run (a Gateway hook, a webhook). The embedded runtime
    stores a `tool_decision` only under a run, so without this the verdict was returned but never became a dashboard
    row. The scope mints one content-free run (`label` is the developer's role name, never user data); an enclosing run
    is reused. A runtime without `exec_scope` (a test double) gets a no-op."""
    import contextlib
    make = getattr(rt, "exec_scope", None)
    if make is None:
        return contextlib.nullcontext()
    try:
        return make("workflow", label)
    except Exception:  # noqa: BLE001 - telemetry never changes the verdict
        return contextlib.nullcontext()


def split_tool(name: str, separator: Optional[str]) -> tuple:
    """`(server, tool)` of a gateway tool name; `(None, name)` when there is no separator or it is absent."""
    if separator and separator in name:
        server, tool = name.split(separator, 1)
        if server and tool:
            return server, tool
    return None, name


def decide(rt: Any, event: dict, *, server_separator: Optional[str] = "___", local_ok: bool = False) -> dict:
    """The interceptor output for one event (pure of Lambda plumbing: tests call this)."""
    mcp = event.get("mcp") if isinstance(event, dict) else None
    if not isinstance(mcp, dict):
        return {"interceptorOutputVersion": VERSION, "http": {}} if isinstance(event, dict) and "http" in event \
            else {"interceptorOutputVersion": VERSION, "mcp": {}}
    req = mcp.get("gatewayRequest") or {}
    body = req.get("body")
    if not isinstance(body, dict) or body.get("method") != "tools/call":
        return _pass(req)
    params = body.get("params")
    name = params.get("name") if isinstance(params, dict) else None
    if not isinstance(name, str) or not name:
        return _denied(body.get("id"), "invalid_tool")
    server, tool = split_tool(name, server_separator)
    if rt is None:  # no CC_URL / credential: a deployed interceptor must not silently allow everything
        return _pass(req) if local_ok else _denied(body.get("id"), "cc_not_configured")
    try:
        with scoped(rt, "agentcore_gateway"):
            verdict = rt.tool_call(tool, server=server)
    except Exception as exc:  # noqa: BLE001 - no verdict means the tool does not run
        code = str(getattr(exc, "code", "") or type(exc).__name__)
        logger.warning("tool check unavailable (%s)", code)
        return _denied(body.get("id"), code)
    if verdict.allowed:
        return _pass(req)
    return _denied(body.get("id"), verdict.code)


def request_interceptor(rt: Any = None, *, server_separator: Optional[str] = "___", local_ok: bool = False) -> Callable:
    """The Lambda handler `handler(event, context)`. `rt` defaults to `Runtime.from_env()` (read once, at the first call).
    Without CC_URL and a credential every `tools/call` is refused (`cc_not_configured`) unless `local_ok=True`."""
    holder: dict = {"rt": rt, "ready": rt is not None}

    def handler(event: dict, context: Any = None) -> dict:
        if not holder["ready"]:
            from context_compiler.embedded import Runtime
            holder["rt"] = Runtime.from_env()
            holder["ready"] = True
        return decide(holder["rt"], event, server_separator=server_separator, local_ok=local_ok)
    return handler
