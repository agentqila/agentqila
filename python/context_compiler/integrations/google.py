"""Google Vertex AI / GenAI integration — wraps google-genai client.

Usage::

    from google import genai
    from context_compiler import ContextInterceptor

    cc = ContextInterceptor(guardrails=True)
    client = cc.wrap_google(genai.Client())

    response = client.models.generate_content(
        model="gemini-2.0-flash",
        contents="Analyze this code...",
    )
"""
from __future__ import annotations
import logging
from typing import Any

logger = logging.getLogger("context_compiler.integrations.google")


class GoogleModelsWrapper:
    """Wraps client.models to intercept generate_content()."""

    def __init__(self, models: Any, interceptor: Any):
        self._models = models
        self._cc = interceptor

    def __getattr__(self, name: str) -> Any:
        return getattr(self._models, name)

    def generate_content(self, **kwargs: Any) -> Any:
        """Intercept generate_content() — compress contents, scan PII."""
        contents = kwargs.get("contents", "")

        # String content
        if isinstance(contents, str):
            scanned = self._cc.intercept_value(
                contents, source="user_message", name="google_content"
            )
            kwargs["contents"] = str(scanned)

        # List of content parts
        elif isinstance(contents, list):
            processed = []
            for part in contents:
                if isinstance(part, str):
                    scanned = self._cc.intercept_value(
                        part, source="user_message", name="google_content"
                    )
                    processed.append(str(scanned))
                elif isinstance(part, dict) and "text" in part:
                    scanned = self._cc.intercept_value(
                        part["text"], source="user_message", name="google_content"
                    )
                    processed.append({**part, "text": str(scanned)})
                else:
                    processed.append(part)
            kwargs["contents"] = processed

        # System instruction
        config = kwargs.get("config", {})
        if isinstance(config, dict) and "system_instruction" in config:
            si = config["system_instruction"]
            if isinstance(si, str):
                scanned = self._cc.intercept_value(
                    si, source="system_prompt", name="google_system"
                )
                config["system_instruction"] = str(scanned)
                kwargs["config"] = config

        response = self._models.generate_content(**kwargs)

        # Scan response
        try:
            if hasattr(response, "text") and response.text:
                self._cc.intercept_value(
                    response.text, source="llm_response", name="google_response"
                )
        except Exception:
            pass

        return response


class GoogleWrapper:
    """Wraps a google-genai Client with AgentQila interception."""

    def __init__(self, client: Any, interceptor: Any):
        self._client = client
        self._cc = interceptor
        self._models_wrapper = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    @property
    def models(self) -> GoogleModelsWrapper:
        if self._models_wrapper is None:
            self._models_wrapper = GoogleModelsWrapper(self._client.models, self._cc)
        return self._models_wrapper
