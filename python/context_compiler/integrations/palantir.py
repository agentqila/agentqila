"""Palantir AIP (Artificial Intelligence Platform) integration.

Usage::

    from context_compiler.integrations.palantir import CCPalantirAIP

    cc = ContextInterceptor(guardrails=True)
    aip = CCPalantirAIP(interceptor=cc, foundry_url="...", token="...")
    response = aip.generate(prompt="Analyze threat data...", context=intel_data)
"""
from __future__ import annotations
import json
import logging
from typing import Any
logger = logging.getLogger("context_compiler.integrations.palantir")


class CCPalantirAIP:
    """Wraps Palantir AIP/Foundry AI with AQ interception.

    Palantir AIP agents work with Foundry ontology data — often large,
    sensitive datasets. AQ compresses context and enforces guardrails
    (critical for defense/government use cases).
    """

    def __init__(self, interceptor: Any, foundry_url: str = "", token: str = "", client: Any = None):
        self._cc = interceptor
        self._foundry_url = foundry_url
        self._token = token
        self._client = client

    def generate(self, prompt: str, context: str = "", **kwargs: Any) -> dict:
        """Generate with AQ interception — scans for classified/sensitive data."""
        safe_prompt = str(self._cc.intercept_value(prompt, source="user_message", name="palantir_prompt"))
        safe_context = context
        if context and len(context) > 200:
            safe_context = str(self._cc.intercept_value(context, source="rag", name="palantir_context"))

        if self._client:
            response = self._client.generate(prompt=safe_prompt, context=safe_context, **kwargs)
        else:
            response = self._call_api(safe_prompt, safe_context, **kwargs)

        if isinstance(response, dict) and "completion" in response:
            self._cc.intercept_value(response["completion"], source="llm_response", name="palantir_response")

        return response

    def intercept_ontology_data(self, object_type: str, data: Any) -> str:
        """Intercept Foundry ontology data before it enters agent context.

        Critical for defense/intel use cases — ensures classified data
        is compressed and PII is redacted before hitting the LLM.
        """
        text = json.dumps(data) if isinstance(data, (dict, list)) else str(data)
        return str(self._cc.intercept_value(text, source="rag", name=f"palantir_ontology_{object_type}"))

    def _call_api(self, prompt: str, context: str, **kwargs: Any) -> dict:
        import urllib.request
        url = f"{self._foundry_url}/api/v2/ai/generate"
        payload = {"prompt": prompt, "context": context, **kwargs}
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except Exception as e:
            return {"error": str(e)}
