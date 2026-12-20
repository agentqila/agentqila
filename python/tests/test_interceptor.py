"""Tests for ContextInterceptor — universal context interception layer."""
from __future__ import annotations
import math
import threading
import pytest
from context_compiler.interceptor import ContextInterceptor
from context_compiler.metrics.base import TelemetryPacket, InterceptionMeta
from context_compiler.metrics.memory import InMemorySink


# ── Basic interception ───────────────────────────────────────────

def test_intercept_decorator_compresses_string_result():
    """@cc.intercept compresses the return value and attaches metadata."""
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", safety=True, metrics_sink=sink)

    @cc.intercept
    def my_tool(query: str) -> str:
        return "def hello():\n    return 'world'\n" * 20

    result = my_tool("test")
    assert isinstance(result, str)
    # Compiler reports compression via tokens; output_tokens <= input_tokens
    assert hasattr(result, "_cc_meta")
    assert result._cc_meta.source == "tool"
    assert result._cc_meta.name == "my_tool"
    assert result._cc_meta.input_tokens > 0
    assert result._cc_meta.output_tokens > 0
    assert result._cc_meta.guardrail_passed is True
    assert result._cc_meta.compression_ratio <= 1.0

    # Metrics emitted
    assert len(sink.packets) == 1
    pkt = sink.packets[0]
    assert pkt.source_type == "tool"
    assert pkt.source_name == "my_tool"
    assert pkt.input_tokens > 0


def test_intercept_with_custom_source_and_name():
    """Decorator accepts source and name overrides."""
    sink = InMemorySink()
    cc = ContextInterceptor(metrics_sink=sink)

    @cc.intercept(source="mcp", name="read_file")
    def handler(path: str) -> str:
        return "file content " * 50

    result = handler("/src/auth.py")
    assert result._cc_meta.source == "mcp"
    assert result._cc_meta.name == "read_file"
    assert sink.packets[0].source_type == "mcp"
    assert sink.packets[0].source_name == "read_file"


def test_intercept_value_inline():
    """intercept_value() compresses a raw string value."""
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", metrics_sink=sink)

    raw = "def foo():\n    return 1\n" * 30
    result = cc.intercept_value(raw, source="rag", name="chunk_1")

    assert isinstance(result, str)
    # Compiler reports compression in token-space (output_tokens < input estimate)
    assert result._cc_meta.output_tokens <= result._cc_meta.input_tokens
    assert result._cc_meta.source == "rag"
    assert len(sink.packets) == 1


# ── Edge cases ───────────────────────────────────────────────────

def test_intercept_empty_string():
    """Empty tool result passes through without error."""
    cc = ContextInterceptor()

    @cc.intercept
    def empty_tool() -> str:
        return ""

    result = empty_tool()
    assert result == ""


def test_intercept_none_result():
    """None result passes through without compression."""
    cc = ContextInterceptor()

    @cc.intercept
    def none_tool() -> None:
        return None

    result = none_tool()
    assert result is None


def test_intercept_non_string_result():
    """Non-string result (dict, list) is JSON-serialized then compressed."""
    sink = InMemorySink()
    cc = ContextInterceptor(metrics_sink=sink)

    @cc.intercept
    def dict_tool() -> dict:
        return {"users": [{"name": "Alice"} for _ in range(50)]}

    result = dict_tool()
    assert isinstance(result, str)
    assert len(sink.packets) == 1


def test_intercept_preserves_function_metadata():
    """Decorated function keeps __name__ and __doc__."""
    cc = ContextInterceptor()

    @cc.intercept
    def documented_tool():
        """This tool has docs."""
        return "result"

    assert documented_tool.__name__ == "documented_tool"
    assert documented_tool.__doc__ == "This tool has docs."


# ── Nesting protection ───────────────────────────────────────────

def test_nested_intercept_does_not_double_compress():
    """Calling an intercepted function from another intercepted function
    only compresses once (the outermost)."""
    sink = InMemorySink()
    cc = ContextInterceptor(metrics_sink=sink)

    @cc.intercept
    def inner_tool() -> str:
        return "inner data " * 50

    @cc.intercept
    def outer_tool() -> str:
        inner_result = inner_tool()
        return f"outer wrapping: {inner_result}"

    result = outer_tool()
    # Inner call should NOT compress (nesting detected)
    # Only outer call emits a packet and compresses
    # Inner call still runs but returns raw
    assert isinstance(result, str)
    # Two packets: inner (skipped compression) + outer (compressed)
    # Inner should have compression_ratio 1.0 (passthrough)
    inner_packets = [p for p in sink.packets if p.source_name == "inner_tool"]
    assert len(inner_packets) == 1
    assert inner_packets[0].compression_ratio == 1.0


def test_intercept_value_inside_decorated_does_not_double_compress():
    """intercept_value() called from inside @cc.intercept skips compression."""
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", metrics_sink=sink)

    @cc.intercept
    def outer_tool() -> str:
        raw = "def hello():\n    return 'world'\n" * 20
        inner = cc.intercept_value(raw, source="rag", name="inner_chunk")
        return f"Processed: {inner}"

    result = outer_tool()
    # inner intercept_value should passthrough (nesting)
    inner_packets = [p for p in sink.packets if p.source_name == "inner_chunk"]
    assert len(inner_packets) == 1
    assert inner_packets[0].compression_ratio == 1.0  # passthrough


# ── Thread safety ────────────────────────────────────────────────

def test_concurrent_intercept_calls():
    """Multiple threads calling intercepted functions simultaneously."""
    sink = InMemorySink()
    cc = ContextInterceptor(metrics_sink=sink)

    @cc.intercept
    def thread_tool(n: int) -> str:
        return f"data for thread {n} " * 20

    errors = []

    def worker(n: int) -> None:
        try:
            result = thread_tool(n)
            assert isinstance(result, str)
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"Thread errors: {errors}"
    assert len(sink.packets) == 10


# ── wrap() for LLM clients ──────────────────────────────────────

def test_wrap_creates_compressed_client():
    """cc.wrap(client) returns a CompressedClient."""
    cc = ContextInterceptor(level="O1", min_quality=0.95, redact_pii=True)

    class FakeMessages:
        def create(self, **kwargs):
            return {"content": "response"}

    class FakeClient:
        messages = FakeMessages()

    wrapped = cc.wrap(FakeClient())
    # Should be a CompressedClient with interceptor's settings
    from context_compiler.middleware import CompressedClient
    assert isinstance(wrapped, CompressedClient)
    assert wrapped.level == "O1"
    assert wrapped.min_quality == 0.95
    assert wrapped.redact_pii is True


# ── Sink failure resilience ──────────────────────────────────────

def test_sink_failure_does_not_crash_interception():
    """If the metrics sink raises, the function still returns its result."""

    class BrokenSink:
        def emit(self, packet):
            raise ConnectionError("DB down")
        def flush(self):
            pass
        def close(self):
            pass

    cc = ContextInterceptor(metrics_sink=BrokenSink())

    @cc.intercept
    def resilient_tool() -> str:
        return "important data " * 10

    # Should NOT raise, should return compressed result
    result = resilient_tool()
    assert isinstance(result, str)
    assert len(result) > 0


# ── Agent ID and environment ─────────────────────────────────────

def test_agent_id_and_environment_in_packets():
    """Packets carry the configured agent_id and environment."""
    sink = InMemorySink()
    cc = ContextInterceptor(
        metrics_sink=sink,
        agent_id="support-bot",
        environment="production",
    )

    @cc.intercept
    def tagged_tool() -> str:
        return "data " * 20

    tagged_tool()
    pkt = sink.packets[0]
    assert pkt.agent_id == "support-bot"
    assert pkt.environment == "production"


# ── PII detection in tool results ────────────────────────────────

def test_intercept_detects_pii():
    """Interceptor detects PII in tool output and records in metrics."""
    sink = InMemorySink()
    cc = ContextInterceptor(safety=True, redact_pii=True, metrics_sink=sink)

    @cc.intercept
    def leaky_tool() -> str:
        return "Contact admin@company.com about API key sk-abc123def456"

    result = leaky_tool()
    pkt = sink.packets[0]
    assert pkt.pii_count > 0
    assert pkt.pii_redacted is True


# ── Public API exports ───────────────────────────────────────────

def test_span_context_manager():
    """Span groups interceptions under a span_id."""
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", metrics_sink=sink)

    @cc.intercept
    def tool1() -> str:
        return "data " * 20

    @cc.intercept
    def tool2() -> str:
        return "more data " * 20

    with cc.span("test-task"):
        tool1()
        tool2()

    # Both packets should have the same span_id
    assert len(sink.packets) >= 2
    span_ids = [p.span_id for p in sink.packets if p.span_id]
    assert len(set(span_ids)) == 1  # all same span_id


def test_no_span_has_empty_span_id():
    """Without a span, packets have empty span_id."""
    sink = InMemorySink()
    cc = ContextInterceptor(metrics_sink=sink)

    @cc.intercept
    def tool() -> str:
        return "data " * 20

    tool()
    assert sink.packets[0].span_id == ""


def test_token_estimation_matches_rust_formula():
    """Python token estimation uses ceil(chars / 4), matching Rust cc-hir."""
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", safety=True, metrics_sink=sink)

    @cc.intercept
    def outer():
        @cc.intercept
        def inner():
            return "hello world foo bar baz"
        return inner()

    result = outer()
    # Inner is nested => uses _estimate_tokens, not compiler
    # "hello world foo bar baz" = 23 chars => ceil(23 / 4) = 6
    inner_packet = sink.packets[0]  # nested packet emitted first
    assert inner_packet.input_tokens == math.ceil(23 / 4)  # 6


def test_token_estimation_empty_string():
    """Empty text estimates to 0 tokens; non-empty whitespace still counts as at least 1."""
    from context_compiler.interceptor import _estimate_tokens
    assert _estimate_tokens("") == 0
    assert _estimate_tokens("   \n\t  ") >= 1


def test_estimation_method_field_on_compressed():
    """Compressed packets report 'rust_compiler' estimation method."""
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", metrics_sink=sink, context_window=0)

    @cc.intercept
    def tool():
        return "def hello():\n    return 'world'\n" * 20

    tool()
    assert sink.packets[0].token_estimation_method == "rust_compiler"


def test_estimation_method_field_on_nested():
    """Nested (passthrough) packets report the 'char_div_4' estimation method."""
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", metrics_sink=sink)

    @cc.intercept
    def outer():
        @cc.intercept
        def inner():
            return "some content here"
        return inner()

    outer()
    # Inner packet (nested passthrough) should use estimate
    inner_packet = sink.packets[0]
    assert inner_packet.token_estimation_method == "char_div_4"


def test_public_api_exports():
    """All new types are importable from the top-level package."""
    from context_compiler import (
        ContextInterceptor,
        GuardrailEngine,
        GuardrailResult,
        TelemetryPacket,
        InterceptionMeta,
        MetricsSink,
        InMemorySink,
    )
    assert ContextInterceptor is not None
    assert GuardrailEngine is not None
    assert TelemetryPacket is not None
    assert InMemorySink is not None


# ── Model tier configuration ───────────────────────────────────

def test_model_tier_defaults():
    """Default model tier is 'full' with empty model names (user sets them)."""
    cc = ContextInterceptor()
    assert cc.model_tier == "full"
    assert cc.slm_model == ""
    assert cc.llm_model == ""


def test_model_tier_compress_only():
    """compress_only tier returns None for all get_model calls."""
    cc = ContextInterceptor(model_tier="compress_only")
    assert cc.get_model("intermediate") is None
    assert cc.get_model("final") is None


def test_model_tier_slm():
    """slm tier returns SLM model for all steps."""
    cc = ContextInterceptor(model_tier="slm", slm_model="gpt-4o-mini")
    assert cc.get_model("intermediate") == "gpt-4o-mini"
    assert cc.get_model("final") == "gpt-4o-mini"


def test_model_tier_full():
    """full tier returns SLM for intermediate, LLM for final."""
    cc = ContextInterceptor(
        model_tier="full",
        slm_model="gpt-4o-mini",
        llm_model="gpt-4o",
    )
    assert cc.get_model("intermediate") == "gpt-4o-mini"
    assert cc.get_model("final") == "gpt-4o"


def test_model_tier_invalid_raises():
    """Invalid model tier raises ValueError."""
    with pytest.raises(ValueError, match="Invalid model_tier"):
        ContextInterceptor(model_tier="turbo")


def test_model_tier_any_provider():
    """Model names are provider-agnostic — any string works."""
    cc = ContextInterceptor(
        model_tier="full",
        slm_model="gemini-2.0-flash",
        llm_model="claude-sonnet-4-20250514",
    )
    assert cc.get_model("intermediate") == "gemini-2.0-flash"
    assert cc.get_model("final") == "claude-sonnet-4-20250514"

    cc2 = ContextInterceptor(
        model_tier="slm",
        slm_model="llama-3.1-8b",
    )
    assert cc2.get_model("intermediate") == "llama-3.1-8b"
    assert cc2.get_model("final") == "llama-3.1-8b"


# ── Adaptive pressure-aware compression ────────────────────────

def test_adaptive_O0_at_low_pressure():
    """At low pressure (<40%), effective_level is O0 — no compression."""
    sink = InMemorySink()
    cc = ContextInterceptor(
        level="O2", metrics_sink=sink,
        context_window=100_000,
    )

    # 0% pressure → O0
    assert cc.effective_level == "O0"
    result = cc.intercept_value("def hello():\n    return 'world'\n" * 20, source="tool", name="test")
    pkt = sink.packets[0]
    assert pkt.compression_ratio == 1.0 or pkt.input_tokens == pkt.output_tokens


def test_adaptive_O1_at_medium_pressure():
    """At medium pressure (40-70%), effective_level is O1."""
    cc = ContextInterceptor(level="O2", context_window=10_000)
    cc._cumulative_tokens = 5000  # 50%
    assert cc.effective_level == "O1"


def test_adaptive_O2_at_high_pressure():
    """At high pressure (>70%), effective_level is O2."""
    cc = ContextInterceptor(level="O2", context_window=10_000)
    cc._cumulative_tokens = 8000  # 80%
    assert cc.effective_level == "O2"


def test_adaptive_compresses_at_high_pressure():
    """Compression fires with O2 when pressure exceeds 70%."""
    sink = InMemorySink()
    cc = ContextInterceptor(
        level="O2", metrics_sink=sink,
        context_window=1000,
    )
    cc._cumulative_tokens = 800  # 80% → O2

    html = "<html><body>" + '<nav><a href="/">Home</a></nav>' * 50 + "<main>Real content.</main></body></html>"
    cc.intercept_value(html, source="tool", name="fetch_url")
    pkt = sink.packets[0]
    assert pkt.output_tokens <= pkt.input_tokens


def test_adaptive_disabled_without_window():
    """Without context_window=0, uses fixed level (no adaptation)."""
    cc = ContextInterceptor(level="O2", context_window=0)
    assert cc.effective_level == "O2"
    cc._cumulative_tokens = 99999
    assert cc.effective_level == "O2"


def test_pressure_property():
    """Pressure property reports cumulative usage as fraction of window."""
    cc = ContextInterceptor(context_window=10_000)
    assert cc.pressure == 0.0

    cc._cumulative_tokens = 5000
    assert cc.pressure == 0.5

    cc._cumulative_tokens = 10000
    assert cc.pressure == 1.0


def test_pressure_zero_when_no_window():
    """Pressure is 0 when context_window is explicitly disabled (0)."""
    cc = ContextInterceptor(context_window=0)
    assert cc.pressure == 0.0
    cc._cumulative_tokens = 99999
    assert cc.pressure == 0.0


def test_cumulative_tokens_reset_on_span():
    """Cumulative tokens reset at span start, restore at span end."""
    sink = InMemorySink()
    cc = ContextInterceptor(
        level="O2", metrics_sink=sink,
        context_window=100_000,
    )
    cc._cumulative_tokens = 5000

    with cc.span("test"):
        assert cc._cumulative_tokens == 0
        cc.intercept_value("hello world", source="tool", name="test")
        assert cc._cumulative_tokens > 0

    # Parent's count restored
    assert cc._cumulative_tokens == 5000


# ── Feature flags ────────────────────────────────────────────────

def test_features_property():
    """features property returns dict of all feature flags."""
    cc = ContextInterceptor(cache_alignment=True, dedup=True)
    f = cc.features
    assert f["cache_alignment"] is True
    assert f["dedup"] is True
    assert f["progressive"] is False
    assert f["rag_scoring"] is False
    assert f["time_travel"] is False
    assert f["budget_allocation"] is False


# ── Context window resolution ───────────────────────────────────

def test_context_window_max_default():
    """Default context_window='max' resolves to max(MODEL_WINDOWS.values())."""
    cc = ContextInterceptor()
    from context_compiler.middleware import MODEL_WINDOWS
    assert cc.context_window == max(MODEL_WINDOWS.values())


def test_context_window_auto_resolves():
    """context_window='auto' resolves from llm_model or slm_model."""
    cc = ContextInterceptor(context_window="auto", llm_model="gpt-4o")
    from context_compiler.middleware import MODEL_WINDOWS
    assert cc.context_window == MODEL_WINDOWS["gpt-4o"]


def test_context_window_explicit_int():
    """Explicit integer context_window is used as-is."""
    cc = ContextInterceptor(context_window=50_000)
    assert cc.context_window == 50_000


# ── Dedup integration ───────────────────────────────────────────

def test_dedup_flag_skips_duplicate_content():
    """With dedup=True, duplicate tool results are replaced with references."""
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", metrics_sink=sink, dedup=True, context_window=0)

    text = "def hello():\n    return 'world'\n" * 20

    with cc.span("dedup-test"):
        result1 = cc.intercept_value(text, source="tool", name="tool_a")
        result2 = cc.intercept_value(text, source="tool", name="tool_b")

    # First call should return compressed content (not a reference)
    assert "Duplicate" not in result1
    # Second call should return a short duplicate reference
    assert "Duplicate of earlier result" in result2
    assert len(result2) < len(result1)
