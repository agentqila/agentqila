"""Tests for enterprise platform integrations."""
from __future__ import annotations
from unittest.mock import MagicMock
from context_compiler import ContextInterceptor
from context_compiler.metrics.memory import InMemorySink


def test_semantic_kernel_import():
    from context_compiler.integrations.semantic_kernel import CCSKChatService, cc_wrap_service
    assert CCSKChatService is not None

def test_salesforce_import():
    from context_compiler.integrations.salesforce import CCSalesforceClient
    assert CCSalesforceClient is not None

def test_sap_import():
    from context_compiler.integrations.sap import CCSAPAIClient
    assert CCSAPAIClient is not None

def test_oracle_import():
    from context_compiler.integrations.oracle import CCOracleGenAI
    assert CCOracleGenAI is not None

def test_palantir_import():
    from context_compiler.integrations.palantir import CCPalantirAIP
    assert CCPalantirAIP is not None

def test_snowflake_import():
    from context_compiler.integrations.snowflake import CCCortexAI
    assert CCCortexAI is not None

def test_salesforce_intercepts():
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", metrics_sink=sink)
    from context_compiler.integrations.salesforce import CCSalesforceClient

    mock_client = MagicMock()
    mock_client.generate.return_value = {"generation": "response text"}

    client = CCSalesforceClient(interceptor=cc, client=mock_client)
    client.generate(prompt="Summarize case", context="Large case data " * 100)

    assert any(p.source_name == "sf_prompt" for p in sink.packets)
    assert any(p.source_name == "sf_context" for p in sink.packets)

def test_salesforce_action_intercept():
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", metrics_sink=sink)
    from context_compiler.integrations.salesforce import CCSalesforceClient

    client = CCSalesforceClient(interceptor=cc)
    result = client.intercept_action_result("get_cases", {"cases": [{"id": i} for i in range(50)]})
    assert isinstance(result, str)
    assert any(p.source_name == "sf_action_get_cases" for p in sink.packets)

def test_sap_chat_intercepts():
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", metrics_sink=sink)
    from context_compiler.integrations.sap import CCSAPAIClient

    mock_client = MagicMock()
    mock_client.chat.return_value = {"choices": [{"message": {"content": "response"}}]}

    client = CCSAPAIClient(interceptor=cc, client=mock_client)
    client.chat(messages=[{"role": "user", "content": "Large query " * 100}])

    assert any(p.source_name == "sap_user" for p in sink.packets)

def test_palantir_ontology_intercept():
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", metrics_sink=sink)
    from context_compiler.integrations.palantir import CCPalantirAIP

    aip = CCPalantirAIP(interceptor=cc)
    data = {"entities": [{"id": i, "type": "threat", "details": "x" * 100} for i in range(20)]}
    result = aip.intercept_ontology_data("ThreatIntel", data)
    assert isinstance(result, str)
    assert any(p.source_name == "palantir_ontology_ThreatIntel" for p in sink.packets)

def test_snowflake_query_intercept():
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", metrics_sink=sink)
    from context_compiler.integrations.snowflake import CCCortexAI

    cortex = CCCortexAI(interceptor=cc)
    result = cortex.intercept_query_result("sales_data", {"rows": [{"a": i} for i in range(50)]})
    assert isinstance(result, str)
    assert any(p.source_name == "cortex_query_sales_data" for p in sink.packets)
