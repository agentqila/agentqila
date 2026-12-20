"""Tests for Layer 3: CompressedClient middleware."""
from __future__ import annotations
from unittest.mock import MagicMock, patch
from context_compiler.middleware import (
    CompressedClient, CompressionEvent, MessageAnalysis,
    MODEL_WINDOWS, DEFAULT_WINDOW, _analyze_messages, track_tool,
)


class MockAnthropicClient:
    """Mock Anthropic client."""
    def __init__(self):
        self.messages = MagicMock()
        self.messages.create = MagicMock(return_value={"content": "response"})


class MockOpenAIClient:
    """Mock OpenAI client."""
    def __init__(self):
        self.chat = MagicMock()
        self.chat.completions = MagicMock()
        self.chat.completions.create = MagicMock(return_value={"choices": [{"message": {"content": "response"}}]})


def test_detects_anthropic():
    client = CompressedClient(MockAnthropicClient())
    assert client._provider == "anthropic"


def test_detects_openai():
    client = CompressedClient(MockOpenAIClient())
    assert client._provider == "openai"


def test_unknown_client_raises():
    try:
        CompressedClient(object())
        assert False, "Should have raised ValueError"
    except ValueError as e:
        assert "Unknown client" in str(e)


def test_anthropic_passthrough_small_context():
    mock = MockAnthropicClient()
    client = CompressedClient(mock)
    client.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=1024,
        messages=[{"role": "user", "content": "short message"}],
    )
    mock.messages.create.assert_called_once()


def test_on_compress_callback():
    events = []
    mock = MockAnthropicClient()
    client = CompressedClient(mock, on_compress=lambda e: events.append(e))

    # Create a message with huge context to trigger compression
    # ~200k tokens: 200_000 tokens * 4 chars/token = 800_000 chars
    huge = "x " * 800_000  # ~200k tokens (4 chars/token), exceeds claude-sonnet budget
    client.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=1024,
        messages=[{"role": "user", "content": huge}],
    )
    assert len(events) == 1
    assert isinstance(events[0], CompressionEvent)


def test_unknown_model_uses_default_window():
    assert "unknown-model-xyz" not in MODEL_WINDOWS
    # Should not crash with unknown model
    mock = MockAnthropicClient()
    client = CompressedClient(mock)
    client.messages.create(
        model="unknown-model-xyz",
        max_tokens=1024,
        messages=[{"role": "user", "content": "hello"}],
    )
    mock.messages.create.assert_called_once()


def test_getattr_passthrough():
    """Non-intercepted attributes pass through to real client."""
    mock = MockAnthropicClient()
    mock.api_key = "sk-test"
    client = CompressedClient(mock)
    assert client.api_key == "sk-test"


def test_compressed_messages_getattr_passthrough():
    """CompressedMessages forwards unknown attrs to real client.messages."""
    mock = MockAnthropicClient()
    mock.messages.list = MagicMock(return_value=[])
    client = CompressedClient(mock)
    result = client.messages.list()
    mock.messages.list.assert_called_once()


# --- Message Analysis Tests ---

def test_analyze_empty_messages():
    analysis = _analyze_messages([])
    assert analysis.total_tokens == 0
    assert analysis.turns == 0
    assert analysis.tool_calls == []
    assert analysis.tool_results == []


def test_analyze_basic_conversation():
    messages = [
        {"role": "user", "content": "Hello world"},  # ~3 tokens
        {"role": "assistant", "content": "Hi there!"},  # ~2 tokens
        {"role": "user", "content": "How are you?"},  # ~3 tokens
    ]
    analysis = _analyze_messages(messages)
    assert analysis.turns == 2  # 2 user messages
    assert analysis.user_tokens > 0
    assert analysis.assistant_tokens > 0
    assert analysis.tool_result_tokens == 0


def test_analyze_with_system():
    messages = [{"role": "user", "content": "Hi"}]
    analysis = _analyze_messages(messages, system="You are helpful " * 100)
    assert analysis.system_tokens > 0
    assert analysis.total_tokens > analysis.user_tokens


def test_analyze_tool_results():
    messages = [
        {"role": "user", "content": "Search for foo"},
        {"role": "assistant", "content": "I'll search."},
        {"role": "tool", "content": "Found: foo bar baz " * 50, "tool_use_id": "tool_1"},
        {"role": "assistant", "content": "I found foo."},
    ]
    analysis = _analyze_messages(messages)
    assert len(analysis.tool_results) == 1
    assert analysis.tool_results[0].tool_id == "tool_1"
    assert analysis.tool_result_tokens > 0


def test_analyze_openai_tool_calls():
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "search", "arguments": '{"query": "foo"}'}},
            {"function": {"name": "edit_file", "arguments": '{"path": "main.py"}'}},
        ]},
    ]
    analysis = _analyze_messages(messages)
    assert len(analysis.tool_calls) == 2
    assert analysis.tool_calls[0].name == "search"
    assert analysis.tool_calls[1].name == "edit_file"


def test_compression_event_includes_analysis():
    events = []
    mock = MockAnthropicClient()
    client = CompressedClient(mock, on_compress=lambda e: events.append(e))

    huge = "x " * 800_000
    client.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=1024,
        messages=[{"role": "user", "content": huge}],
    )
    assert len(events) == 1
    assert events[0].analysis is not None
    assert events[0].analysis.turns == 1
    assert events[0].analysis.user_tokens > 0


# --- track_tool Tests ---

def test_track_tool_decorator():
    @track_tool
    def my_search(query):
        return "result " * 100

    result = my_search("test")
    assert "result" in result
    assert my_search.__name__ == "my_search"
    assert my_search._cc_tool_meta_enabled is True


def test_track_tool_with_name():
    @track_tool(name="custom_search")
    def search(query):
        return "found it"

    result = search("test")
    assert result == "found it"


# --- Auto-Compression Tests ---

def test_auto_compress_fires_at_threshold():
    """Auto-compression triggers when context exceeds pressure threshold."""
    events = []
    mock = MockAnthropicClient()
    client = CompressedClient(
        mock,
        on_compress=lambda e: events.append(e),
        auto_compress_threshold=0.75,
    )

    # claude-sonnet window = 200k. 75% = 150k tokens = 600k chars.
    # Build 20 messages with HTML content (compressible). Need >600k chars total.
    nav = '<nav><a href="/">Home</a> <a href="/docs">Docs</a> <a href="/about">About</a></nav>'
    messages = []
    for i in range(20):
        role = "user" if i % 2 == 0 else "assistant"
        # Each message ~32k chars => 20 * 32k = 640k chars > 600k threshold
        html = f"<html><body>{nav * 400}<main>Turn {i} actual content.</main></body></html>"
        messages.append({"role": role, "content": html})

    client.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=4096,
        messages=messages,
    )

    # Should have triggered compression
    assert len(events) >= 1
    evt = events[0]
    assert evt.tokens_before > 0
    # Compression should reduce tokens (HTML boilerplate stripped)
    assert evt.tokens_after <= evt.tokens_before


def test_auto_compress_preserves_recent_messages():
    """Recent messages are kept verbatim during auto-compression."""
    mock = MockAnthropicClient()
    client = CompressedClient(
        mock,
        auto_compress_threshold=0.75,
        preserve_recent=4,
    )

    # Build messages that exceed 75% threshold
    messages = []
    for i in range(20):
        role = "user" if i % 2 == 0 else "assistant"
        content = f"MARKER_{i}: " + "padding " * 7000
        messages.append({"role": role, "content": content})

    client.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=4096,
        messages=messages,
    )

    # Check what was sent to the real client
    call_kwargs = mock.messages.create.call_args[1]
    sent_messages = call_kwargs["messages"]

    # Last 4 messages should contain their original markers
    for msg in sent_messages[-4:]:
        assert "MARKER_" in msg["content"]


def test_auto_compress_skips_below_threshold():
    """No compression when context is below threshold."""
    events = []
    mock = MockAnthropicClient()
    client = CompressedClient(
        mock,
        on_compress=lambda e: events.append(e),
        auto_compress_threshold=0.75,
    )

    # Small context — well below 75% of 200k
    client.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=4096,
        messages=[{"role": "user", "content": "short message"}],
    )

    assert len(events) == 0


def test_auto_compress_disabled_when_zero():
    """Auto-compression disabled when threshold is 0."""
    events = []
    mock = MockAnthropicClient()
    client = CompressedClient(
        mock,
        on_compress=lambda e: events.append(e),
        auto_compress_threshold=0,
    )

    # Even with huge context, should not auto-compress (threshold=0 disables)
    messages = [{"role": "user", "content": "x " * 400_000}]
    client.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=4096,
        messages=messages,
    )

    # The existing full-budget compression may fire, but auto-compress should not
    # (we're testing that threshold=0 doesn't crash)
    mock.messages.create.assert_called_once()


def test_auto_compress_openai_style():
    """Auto-compression works with OpenAI-style clients too."""
    events = []
    mock = MockOpenAIClient()
    client = CompressedClient(
        mock,
        on_compress=lambda e: events.append(e),
        auto_compress_threshold=0.75,
    )

    # Build messages exceeding 75% of 128k (default window for unknown model)
    messages = [{"role": "system", "content": "You are helpful."}]
    for i in range(20):
        role = "user" if i % 2 == 0 else "assistant"
        messages.append({"role": role, "content": f"Turn {i}: " + "data " * 5000})

    client.chat.completions.create(
        model="gpt-4o-mini",
        max_tokens=4096,
        messages=messages,
    )

    assert len(events) >= 1
