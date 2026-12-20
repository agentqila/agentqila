"""The body of a refusal the proxy itself writes, as a value to compare a parsed response with `==`.

`{"error": {type, code, message, request_id}}`; the Anthropic shape keeps its top-level `type: "error"`, the OpenAI shape has
none. The error type follows the status (proxy/cc_proxy.py `_refusal_type`): 401 authentication_error, 403 permission_error,
429 rate_limit_error, other 4xx invalid_request_error, 5xx api_error (server_error for OpenAI; overloaded_error while the
replica is starting or the proxy is busy). `code` is the stable reason; `message` is a sentence (never `AgentQila: <code>`);
`request_id` is set.
"""
from __future__ import annotations

_OVERLOADED = frozenset({"replica_not_ready", "proxy_busy"})


def refusal_type(family: str, status: int, code: str) -> str:
    if status == 401:
        return "authentication_error"
    if status == 403:
        return "permission_error"
    if status == 429:
        return "rate_limit_error"
    if status >= 500:
        return "server_error" if family == "openai" else "overloaded_error" if code in _OVERLOADED else "api_error"
    return "invalid_request_error"


class Refusal:
    def __init__(self, family: str, code: str, status: int):
        # Chat Completions and Responses are both OpenAI wire shapes: the proxy refuses them with family "openai".
        self.family, self.code, self.status = ("openai" if family in ("chat", "responses") else family), code, status

    def __eq__(self, body):
        if not isinstance(body, dict):
            return False
        err = body.get("error") or {}
        shape_ok = body.get("type") == "error" if self.family != "openai" else "type" not in body
        return (shape_ok and err.get("type") == refusal_type(self.family, self.status, self.code)
                and err.get("code") == self.code and bool(err.get("request_id"))
                and isinstance(err.get("message"), str) and err["message"] != f"AgentQila: {self.code}")

    def __repr__(self):
        return f"<refusal {self.family} {self.code} {self.status}>"
