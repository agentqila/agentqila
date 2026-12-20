"""Salesforce Agentforce / Einstein AI integration.

Usage::

    from context_compiler.integrations.salesforce import CCSalesforceClient

    cc = ContextInterceptor(guardrails=True)
    client = CCSalesforceClient(
        interceptor=cc,
        instance_url="https://your-org.my.salesforce.com",
        access_token="...",
    )

    # Einstein completions go through AQ
    response = client.generate(prompt="Summarize this case...", context=case_data)
"""
from __future__ import annotations
import json
import logging
from typing import Any, Optional
logger = logging.getLogger("context_compiler.integrations.salesforce")


class CCSalesforceClient:
    """Wraps Salesforce Einstein/Agentforce API with AQ interception.

    Salesforce agents typically use:
    1. Einstein Trust Layer → routes to OpenAI/Anthropic
    2. Agentforce actions → custom Apex/Flow tools
    3. Data Cloud RAG → retrieval from Salesforce data

    AQ intercepts the prompt, context data, tool results, and responses.
    """

    def __init__(self, interceptor: Any, instance_url: str = "", access_token: str = "", client: Any = None):
        self._cc = interceptor
        self._instance_url = instance_url
        self._access_token = access_token
        self._client = client  # optional: pass an existing SF client

    def generate(self, prompt: str, context: str = "", model: str = "gpt-4o", **kwargs: Any) -> dict:
        """Generate a response with AQ interception.

        Intercepts prompt, context, and response.
        """
        # Intercept prompt
        safe_prompt = str(self._cc.intercept_value(prompt, source="user_message", name="sf_prompt"))

        # Intercept context (often large — case data, knowledge articles)
        safe_context = context
        if context and len(context) > 200:
            safe_context = str(self._cc.intercept_value(context, source="rag", name="sf_context"))

        # Call Salesforce API (or delegate to underlying client)
        if self._client:
            response = self._client.generate(prompt=safe_prompt, context=safe_context, model=model, **kwargs)
        else:
            response = self._call_einstein_api(safe_prompt, safe_context, model, **kwargs)

        # Intercept response
        if isinstance(response, dict) and "generation" in response:
            self._cc.intercept_value(response["generation"], source="llm_response", name="sf_response")
        elif isinstance(response, str):
            self._cc.intercept_value(response, source="llm_response", name="sf_response")

        return response

    def intercept_action_result(self, action_name: str, result: Any) -> str:
        """Intercept an Agentforce action result (tool output).

        Call this in your Apex/Flow action handler before returning to the agent.
        """
        text = json.dumps(result) if isinstance(result, (dict, list)) else str(result)
        compressed = self._cc.intercept_value(text, source="tool", name=f"sf_action_{action_name}")
        return str(compressed)

    def _call_einstein_api(self, prompt: str, context: str, model: str, **kwargs: Any) -> dict:
        """Call Einstein Trust Layer API."""
        import urllib.request

        url = f"{self._instance_url}/services/data/v61.0/einstein/llm/generations"
        payload = {"prompt": prompt, "context": context, "model": model, **kwargs}

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode(),
            headers={
                "Authorization": f"Bearer {self._access_token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except Exception as e:
            return {"error": str(e)}
