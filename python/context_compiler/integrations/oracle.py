"""Oracle OCI Generative AI integration.

Usage::

    from context_compiler.integrations.oracle import CCOracleGenAI

    cc = ContextInterceptor(guardrails=True)
    client = CCOracleGenAI(interceptor=cc, compartment_id="ocid1.compartment...")
    response = client.generate(prompt="Analyze this data...", model="cohere.command-r-plus")
"""
from __future__ import annotations
import logging
from typing import Any
logger = logging.getLogger("context_compiler.integrations.oracle")


class CCOracleGenAI:
    """Wraps OCI Generative AI service with AQ interception."""

    def __init__(self, interceptor: Any, compartment_id: str = "", client: Any = None):
        self._cc = interceptor
        self._compartment_id = compartment_id
        self._client = client

    def __getattr__(self, name: str) -> Any:
        if self._client:
            return getattr(self._client, name)
        raise AttributeError(name)

    def generate(self, prompt: str, model: str = "cohere.command-r-plus", **kwargs: Any) -> Any:
        """Generate text with AQ interception."""
        safe_prompt = str(self._cc.intercept_value(prompt, source="user_message", name="oci_prompt"))

        if self._client:
            # Use OCI SDK
            response = self._client.generate_text(
                compartment_id=self._compartment_id,
                prompt=safe_prompt,
                model_id=model,
                **kwargs,
            )
        else:
            response = {"text": "[OCI client not configured]"}

        # Scan response
        if hasattr(response, "text"):
            self._cc.intercept_value(response.text, source="llm_response", name="oci_response")

        return response

    def chat(self, messages: list[dict], model: str = "cohere.command-r-plus", **kwargs: Any) -> Any:
        """Chat with AQ interception."""
        processed = []
        for msg in messages:
            content = msg.get("content", "")
            if isinstance(content, str) and len(content) > 200:
                role = msg.get("role", "user")
                source = "system_prompt" if role == "system" else "user_message"
                compressed = self._cc.intercept_value(content, source=source, name=f"oci_{role}")
                processed.append({**msg, "content": str(compressed)})
            else:
                processed.append(msg)

        if self._client:
            response = self._client.chat(messages=processed, model_id=model, **kwargs)
        else:
            response = {"message": {"content": "[OCI client not configured]"}}

        return response
