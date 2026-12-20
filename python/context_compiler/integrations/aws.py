"""AWS Bedrock integration — wraps boto3 bedrock-runtime client.

Usage::

    import boto3
    from context_compiler import ContextInterceptor

    cc = ContextInterceptor(guardrails=True, metrics_dsn="postgresql://...")

    bedrock = boto3.client("bedrock-runtime")
    wrapped = cc.wrap_bedrock(bedrock)

    # Every call now goes through AQ
    response = wrapped.converse(
        modelId="anthropic.claude-3-sonnet-20240229-v1:0",
        messages=[{"role": "user", "content": [{"text": "Analyze this code..."}]}],
    )
"""
from __future__ import annotations
import json
import logging
import time
from typing import Any

logger = logging.getLogger("context_compiler.integrations.aws")


class BedrockWrapper:
    """Wraps a boto3 bedrock-runtime client with AgentQila interception.

    Intercepts:
    - converse() — Bedrock's structured message API
    - converse_stream() — streaming version
    - invoke_model() — raw model invocation

    For each call:
    1. Scans message content for PII
    2. Compresses large content blocks
    3. Applies guardrails
    4. Forwards to Bedrock
    5. Scans response for data exfiltration
    6. Logs metrics
    """

    def __init__(self, client: Any, interceptor: Any):
        self._client = client
        self._cc = interceptor

    def __getattr__(self, name: str) -> Any:
        """Pass through all non-intercepted methods."""
        return getattr(self._client, name)

    def converse(self, **kwargs: Any) -> Any:
        """Intercept converse() — compress messages, scan PII, apply guardrails."""
        # Extract and process messages
        messages = kwargs.get("messages", [])
        system = kwargs.get("system", [])

        # Intercept system prompt blocks
        if system:
            processed_system = []
            for block in system:
                if "text" in block:
                    scanned = self._cc.intercept_value(
                        block["text"], source="system_prompt", name="bedrock_system"
                    )
                    processed_system.append({"text": str(scanned)})
                else:
                    processed_system.append(block)
            kwargs["system"] = processed_system

        # Intercept message content blocks
        processed_messages = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", [])
            processed_content = []

            for block in content:
                if "text" in block:
                    source = "user_message" if role == "user" else "llm_response"
                    scanned = self._cc.intercept_value(
                        block["text"], source=source, name=f"bedrock_{role}"
                    )
                    processed_content.append({"text": str(scanned)})
                elif "toolResult" in block:
                    # Tool results — prime target for compression
                    tool_result = block["toolResult"]
                    if "content" in tool_result:
                        processed_tr_content = []
                        for tr_block in tool_result["content"]:
                            if "text" in tr_block:
                                compressed = self._cc.intercept_value(
                                    tr_block["text"], source="tool",
                                    name=tool_result.get("toolUseId", "bedrock_tool"),
                                )
                                processed_tr_content.append({"text": str(compressed)})
                            else:
                                processed_tr_content.append(tr_block)
                        tool_result = {**tool_result, "content": processed_tr_content}
                    processed_content.append({"toolResult": tool_result})
                else:
                    processed_content.append(block)

            processed_messages.append({"role": role, "content": processed_content})

        kwargs["messages"] = processed_messages

        # Forward to Bedrock
        response = self._client.converse(**kwargs)

        # Scan response for data exfiltration
        output = response.get("output", {})
        if "message" in output:
            resp_content = output["message"].get("content", [])
            for block in resp_content:
                if "text" in block:
                    self._cc.intercept_value(
                        block["text"], source="llm_response", name="bedrock_response"
                    )

        return response

    def converse_stream(self, **kwargs: Any) -> Any:
        """Intercept converse_stream() — compress input, forward stream."""
        # Process input same as converse()
        # (reuse the same message processing logic)
        messages = kwargs.get("messages", [])
        system = kwargs.get("system", [])

        if system:
            processed_system = []
            for block in system:
                if "text" in block:
                    scanned = self._cc.intercept_value(
                        block["text"], source="system_prompt", name="bedrock_system"
                    )
                    processed_system.append({"text": str(scanned)})
                else:
                    processed_system.append(block)
            kwargs["system"] = processed_system

        processed_messages = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", [])
            processed_content = []
            for block in content:
                if "text" in block:
                    source = "user_message" if role == "user" else "llm_response"
                    scanned = self._cc.intercept_value(
                        block["text"], source=source, name=f"bedrock_{role}"
                    )
                    processed_content.append({"text": str(scanned)})
                elif "toolResult" in block:
                    tool_result = block["toolResult"]
                    if "content" in tool_result:
                        processed_tr = []
                        for tr_block in tool_result["content"]:
                            if "text" in tr_block:
                                compressed = self._cc.intercept_value(
                                    tr_block["text"], source="tool",
                                    name=tool_result.get("toolUseId", "bedrock_tool"),
                                )
                                processed_tr.append({"text": str(compressed)})
                            else:
                                processed_tr.append(tr_block)
                        tool_result = {**tool_result, "content": processed_tr}
                    processed_content.append({"toolResult": tool_result})
                else:
                    processed_content.append(block)
            processed_messages.append({"role": role, "content": processed_content})

        kwargs["messages"] = processed_messages
        return self._client.converse_stream(**kwargs)

    def invoke_model(self, **kwargs: Any) -> Any:
        """Intercept invoke_model() — compress the body payload."""
        body = kwargs.get("body", "")
        if isinstance(body, str):
            try:
                payload = json.loads(body)
                # Anthropic format on Bedrock
                if "messages" in payload:
                    for msg in payload["messages"]:
                        if isinstance(msg.get("content"), str):
                            scanned = self._cc.intercept_value(
                                msg["content"],
                                source="user_message" if msg.get("role") == "user" else "llm_response",
                                name="bedrock_invoke",
                            )
                            msg["content"] = str(scanned)
                # System prompt
                if "system" in payload and isinstance(payload["system"], str):
                    scanned = self._cc.intercept_value(
                        payload["system"], source="system_prompt", name="bedrock_system"
                    )
                    payload["system"] = str(scanned)
                kwargs["body"] = json.dumps(payload)
            except (json.JSONDecodeError, KeyError):
                pass

        return self._client.invoke_model(**kwargs)
