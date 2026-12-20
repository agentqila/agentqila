"""Lambda helper for Amazon Bedrock Agents: ask AgentQila "may this tool run?" from an action-group Lambda, and forward
the `InvokeAgent` step traces so the run shows up in the dashboard.

Standard library only (a Lambda ships this one file). The decision is made by the server (the same tool governance engine as the
proxy and the embedded SDK); this module only carries the Lambda event there and hands back the answer.

    from context_compiler.bedrock_agents import governed

    @governed
    def handler(event, context): ...          # runs only when the tool check allows the call

Environment: `CC_URL` (the dashboard / runtime base URL), `CC_TOKEN` (an application `ccwt_` token), `CC_AGENT` (optional agent
name), `CC_BEDROCK_FAIL_OPEN=1` (run the tool when no verdict could be had; the default is to deny).

A denial is a normal Bedrock action-group response with `responseState: "FAILURE"` and the refusal text, never an exception.
Only action groups declared with functions are governable; an API-path (`/orders/{id}`) action group is always denied by the
server (`invalid_tool`). The token is never logged.
"""
from __future__ import annotations

import functools
import json
import logging
import os
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

logger = logging.getLogger("context_compiler.bedrock_agents")

CHECK_PATH = "/api/runtime/managed/bedrock/tool-check"
TRACES_PATH = "/api/runtime/managed/bedrock/traces"
#: A forwarded batch stays under the route's 1 MiB body limit with room for the envelope.
MAX_BATCH_BYTES = 900 * 1024
UNAVAILABLE_TEXT = "AgentQila could not check this tool call, so it was not run."


def _fail_open() -> bool:
    return os.environ.get("CC_BEDROCK_FAIL_OPEN", "").strip() == "1"


def _post(path: str, body: dict, timeout_s: float) -> dict:
    """POST `body` as JSON to `CC_URL` + `path` with the bearer token; the parsed JSON object, or raises (callers catch)."""
    base, token = os.environ.get("CC_URL", "").rstrip("/"), os.environ.get("CC_TOKEN", "")
    if not base or not token:
        raise RuntimeError("CC_URL and CC_TOKEN are required")
    req = urllib.request.Request(base + path, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 - the operator's own CC_URL
        out = json.loads(resp.read().decode("utf-8"))
    if not isinstance(out, dict):
        raise ValueError("unexpected answer")
    return out


def _text(event: dict, key: str) -> Optional[str]:
    v = event.get(key)
    return v if isinstance(v, str) and v else None


def _failure_response(event: dict, text: str) -> Optional[dict]:
    """The Bedrock action-group answer for a refused call when the server could not build it (it names the event's action group
    and API path or function only; nothing else of the event is echoed). None when the event is not an action-group event."""
    group = _text(event, "actionGroup")
    if group is None:
        return None
    if _text(event, "apiPath"):
        return {"messageVersion": "1.0", "response": {
            "actionGroup": group, "apiPath": event["apiPath"], "httpMethod": _text(event, "httpMethod") or "GET",
            "httpStatusCode": 403, "responseState": "FAILURE", "responseBody": {"application/json": {"body": text}}}}
    if _text(event, "function"):
        return {"messageVersion": "1.0", "response": {
            "actionGroup": group, "function": event["function"],
            "functionResponse": {"responseState": "FAILURE", "responseBody": {"TEXT": {"body": text}}}}}
    return None


def check(event: dict, *, agent: Optional[str] = None, timeout_s: float = 2.0) -> dict:
    """Ask the server whether the action-group call in `event` may run. Returns `{"allowed", "code", "text", "response"}`;
    `response` is the Bedrock answer to return when the call is denied (None when allowed). Never raises: when no verdict can
    be had the call is denied (`code` "check_unavailable"), or allowed (`code` "unchecked") with `CC_BEDROCK_FAIL_OPEN=1`."""
    body: dict = {"event": event}
    name = agent or os.environ.get("CC_AGENT") or None
    if name:
        body["agent"] = name
    try:
        out = _post(CHECK_PATH, body, timeout_s)
        if not isinstance(out.get("allowed"), bool):
            raise ValueError("no verdict")
        allowed = out["allowed"]
        text = out.get("text") if isinstance(out.get("text"), str) else None
        response = out.get("response") if isinstance(out.get("response"), dict) else None
        if not allowed and response is None:
            response = _failure_response(event, text or UNAVAILABLE_TEXT)
        return {"allowed": allowed, "code": str(out.get("code") or ""), "text": text, "response": None if allowed else response}
    except Exception as e:  # noqa: BLE001 - any failure to get a verdict is handled below, by type only (never the token)
        logger.warning("tool check unavailable: %s", type(e).__name__)
    if _fail_open():
        return {"allowed": True, "code": "unchecked", "text": None, "response": None}
    return {"allowed": False, "code": "check_unavailable", "text": UNAVAILABLE_TEXT,
            "response": _failure_response(event, UNAVAILABLE_TEXT)}


def governed(fn: Callable[[dict, Any], dict]) -> Callable[[dict, Any], dict]:
    """Decorator for an action-group Lambda handler: the handler runs only when the tool check allows the call; otherwise the
    Bedrock refusal response is returned and the handler is not called."""
    @functools.wraps(fn)
    def handler(event: dict, context: Any = None) -> dict:
        verdict = check(event if isinstance(event, dict) else {})
        if verdict["allowed"]:
            return fn(event, context)
        return verdict["response"] or {"messageVersion": "1.0", "response": {}}
    return handler


def forward_trace(session_id: str, agent_id: str, agent_alias_id: str, trace_events: list, *, timeout_s: float = 10.0) -> dict:
    """Send the `trace` events an `InvokeAgent` caller received (with `enableTrace=true`) for import as an observed run. The
    events go in batches under 1 MiB; re-sending is harmless (the server counts duplicates). Returns the summed answer
    `{"accepted", "refused", "duplicates", "batches", "skipped"}`; an event that alone exceeds the limit is skipped and counted.
    Raises on a transport or server error (a trace forward is not on the tool path)."""
    total = {"accepted": 0, "refused": 0, "duplicates": 0, "batches": 0, "skipped": 0}
    head = {"session_id": session_id, "agent_id": agent_id, "agent_alias_id": agent_alias_id}
    room = MAX_BATCH_BYTES - len(json.dumps({**head, "trace": []}))
    batch: list = []
    size = 0

    def flush() -> None:
        nonlocal batch, size
        if not batch:
            return
        out = _post(TRACES_PATH, {**head, "trace": batch}, timeout_s)
        for k in ("accepted", "refused", "duplicates"):
            total[k] += int(out.get(k) or 0)
        total["batches"] += 1
        batch, size = [], 0

    for ev in trace_events:
        n = len(json.dumps(ev)) + 1
        if n > room:
            total["skipped"] += 1
            continue
        if size + n > room:
            flush()
        batch.append(ev)
        size += n
    flush()
    return total
