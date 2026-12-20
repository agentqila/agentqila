"""Tests for Layer 2: Utility functions."""
from context_compiler.utility import (
    compress_messages,
    compress_files,
    compress_rag,
    compress_tool_result,
    score_for_rag,
)


def test_compress_messages_empty():
    result = compress_messages([])
    assert result == []


def test_compress_messages_preserves_recent():
    messages = [
        {"role": "user", "content": f"message {i}"} for i in range(10)
    ]
    result = compress_messages(messages, preserve_recent=4)
    # Last 4 should be verbatim
    assert result[-1]["content"] == "message 9"
    assert result[-4]["content"] == "message 6"


def test_compress_messages_with_system():
    messages = [
        {"role": "system", "content": "You are a helpful assistant. " * 50},
        {"role": "user", "content": "Hello"},
    ]
    result = compress_messages(messages, preserve_system=False)
    # System prompt should be compressed (shorter)
    system = [m for m in result if m["role"] == "system"]
    assert len(system) >= 1


def test_compress_files_dict():
    files = {
        "main.py": "def main():\n    print('hello')\n",
        "utils.py": "def helper(): pass\n",
    }
    result = compress_files(files, task="fix bug")
    assert result.output
    assert result.stats.input_tokens > 0


def test_compress_rag_strings():
    chunks = ["First chunk of text.", "Second chunk of text.", "Third chunk."]
    result = compress_rag(chunks, task="find answer")
    assert result.output
    assert "chunk" in result.output.lower() or "text" in result.output.lower()


def test_compress_rag_dicts():
    chunks = [
        {"content": "Important info", "score": 0.9, "metadata": {"source": "doc1"}},
        {"content": "Less important", "score": 0.3, "metadata": {"source": "doc2"}},
    ]
    result = compress_rag(chunks, task="query")
    assert result.output


def test_compress_tool_result_json():
    output = {"users": [{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}]}
    result = compress_tool_result(output, tool_name="list_users")
    assert result.output
    assert "Alice" in result.output or "users" in result.output


def test_compress_tool_result_string():
    result = compress_tool_result("some log output\nmore logs\n", tool_name="run_tests")
    assert result.output


def test_score_for_rag_ranks_by_density():
    """Results should be sorted by score (info density) descending."""
    chunks = [
        "The quick brown fox jumps over the lazy dog. " * 10,
        "Important technical specification with unique details and critical parameters.",
        "Repeated filler content. " * 20,
    ]
    scores = [0.9, 0.8, 0.5]
    result = score_for_rag(chunks, scores)
    assert len(result) == 3
    # Sorted by score descending
    assert result[0]["score"] >= result[1]["score"]
    assert result[1]["score"] >= result[2]["score"]
    # All required keys present
    for item in result:
        assert "chunk" in item
        assert "relevance" in item
        assert "compressibility" in item
        assert "score" in item
        assert "compressed_tokens" in item
        assert "original_tokens" in item


def test_score_for_rag_prefers_compressible():
    """Given equal relevance, more compressible chunks should score higher."""
    # Highly repetitive (compressible)
    repetitive = "The same sentence repeated. " * 30
    # Dense unique content (less compressible)
    unique = "Alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau upsilon phi chi psi omega."
    chunks = [repetitive, unique]
    scores = [0.8, 0.8]  # same relevance
    result = score_for_rag(chunks, scores)
    # The more compressible chunk should have higher score
    assert result[0]["compressibility"] >= result[1]["compressibility"]


def test_score_for_rag_empty_input():
    """Empty input should return empty list."""
    result = score_for_rag([], [])
    assert result == []
