"""Snowflake Cortex AI integration.

Usage::

    from context_compiler.integrations.snowflake import CCCortexAI

    cc = ContextInterceptor(guardrails=True)
    cortex = CCCortexAI(interceptor=cc, session=snowpark_session)
    response = cortex.complete(prompt="Analyze this dataset...", model="llama3.1-405b")
"""
from __future__ import annotations
import json
import logging
from typing import Any
logger = logging.getLogger("context_compiler.integrations.snowflake")


class CCCortexAI:
    """Wraps Snowflake Cortex AI with AQ interception.

    Cortex AI runs LLMs directly in Snowflake — data never leaves the platform.
    AQ adds compression, PII scanning, and guardrails on top.
    """

    def __init__(self, interceptor: Any, session: Any = None):
        self._cc = interceptor
        self._session = session

    def complete(self, prompt: str, model: str = "llama3.1-70b", **kwargs: Any) -> str:
        """Cortex Complete with AQ interception."""
        safe_prompt = str(self._cc.intercept_value(prompt, source="user_message", name="cortex_prompt"))

        if self._session:
            from snowflake.cortex import Complete
            result = Complete(model, safe_prompt, session=self._session, **kwargs)
        else:
            result = "[Snowflake session not configured]"

        if isinstance(result, str) and len(result) > 0:
            self._cc.intercept_value(result, source="llm_response", name="cortex_response")

        return result

    def summarize(self, text: str, **kwargs: Any) -> str:
        """Cortex Summarize with AQ interception."""
        safe_text = str(self._cc.intercept_value(text, source="user_message", name="cortex_summarize_input"))

        if self._session:
            from snowflake.cortex import Summarize
            result = Summarize(safe_text, session=self._session, **kwargs)
        else:
            result = "[Snowflake session not configured]"

        return result

    def intercept_query_result(self, query_name: str, result: Any) -> str:
        """Intercept a Snowflake query result before it enters agent context.

        Useful for large SQL query outputs that feed into Cortex agents.
        """
        if hasattr(result, 'to_pandas'):
            text = result.to_pandas().to_csv(index=False)
        elif isinstance(result, (dict, list)):
            text = json.dumps(result)
        else:
            text = str(result)
        return str(self._cc.intercept_value(text, source="tool", name=f"cortex_query_{query_name}"))
