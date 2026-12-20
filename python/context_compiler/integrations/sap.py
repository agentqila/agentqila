"""SAP AI Core / Joule integration.

Usage::

    from context_compiler.integrations.sap import CCSAPAIClient

    cc = ContextInterceptor(guardrails=True)
    client = CCSAPAIClient(interceptor=cc, api_url="...", token="...")
    response = client.chat(messages=[{"role": "user", "content": "..."}])
"""
from __future__ import annotations
import json
import logging
from typing import Any, List
logger = logging.getLogger("context_compiler.integrations.sap")


class CCSAPAIClient:
    """Wraps SAP AI Core generative AI hub with AQ interception.

    SAP AI Core routes to Azure OpenAI or other foundation models.
    AQ intercepts the messages, context, and responses.
    """

    def __init__(self, interceptor: Any, api_url: str = "", token: str = "", client: Any = None):
        self._cc = interceptor
        self._api_url = api_url
        self._token = token
        self._client = client

    def chat(self, messages: List[dict], model: str = "gpt-4o", **kwargs: Any) -> dict:
        """Chat completion with AQ interception."""
        processed = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if isinstance(content, str) and len(content) > 200:
                source = "system_prompt" if role == "system" else (
                    "tool" if role == "tool" else "user_message"
                )
                compressed = self._cc.intercept_value(content, source=source, name=f"sap_{role}")
                processed.append({**msg, "content": str(compressed)})
            else:
                processed.append(msg)

        if self._client:
            # Use SAP generative AI hub SDK
            response = self._client.chat(messages=processed, model=model, **kwargs)
        else:
            response = self._call_api(processed, model, **kwargs)

        # Scan response
        if isinstance(response, dict):
            text = response.get("choices", [{}])[0].get("message", {}).get("content", "")
            if text:
                self._cc.intercept_value(text, source="llm_response", name="sap_response")

        return response

    def intercept_btp_result(self, service_name: str, result: Any) -> str:
        """Intercept a BTP service result before it enters agent context."""
        text = json.dumps(result) if isinstance(result, (dict, list)) else str(result)
        return str(self._cc.intercept_value(text, source="tool", name=f"sap_btp_{service_name}"))

    def _call_api(self, messages: list, model: str, **kwargs: Any) -> dict:
        import urllib.request
        url = f"{self._api_url}/v2/inference/deployments/{model}/chat/completions"
        payload = {"messages": messages, **kwargs}
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except Exception as e:
            return {"error": str(e)}
