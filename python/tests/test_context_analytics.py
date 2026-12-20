"""Tests for Context Analytics engine."""
from context_compiler.context_analytics import ContextComposer, ContentPiece


def _piece(id, text, source="tool", name="test", tokens=100, age=0):
    return ContentPiece(id=id, text=text, source_type=source, source_name=name, tokens=tokens, age_turns=age)


def test_attention_curve_u_shape():
    c = ContextComposer()
    weights = c.attention_curve(10)
    assert len(weights) == 10
    # Edges should be higher than middle
    assert weights[0] > weights[4]
    assert weights[9] > weights[5]
    # Middle should be lowest
    assert weights[4] <= weights[0]
    assert weights[5] <= weights[9]


def test_attention_curve_small():
    c = ContextComposer()
    assert c.attention_curve(0) == []
    assert c.attention_curve(1) == [1.0]
    assert c.attention_curve(2) == [1.0, 1.0]


def test_score_relevance():
    c = ContextComposer()
    p = _piece("1", "quantum computing is the future of technology and science")
    score = c.score_relevance(p, "quantum computing")
    assert score > 0.3


def test_score_relevance_no_match():
    c = ContextComposer()
    p = _piece("1", "the weather today is sunny and warm")
    score = c.score_relevance(p, "quantum computing")
    assert score < 0.2


def test_info_density():
    c = ContextComposer()
    # High density: numbers, proper nouns, technical terms
    high = c.info_density("LangChain has 75000 stars on GitHub with Python TypeScript support")
    # Low density: common words
    low = c.info_density("the and is a to of in for on at by with from")
    assert high > low


def test_detect_redundancy():
    c = ContextComposer()
    p1 = _piece("1", "quantum computing uses qubits for computation")
    p2 = _piece("2", "quantum computing uses qubits for parallel computation")
    p3 = _piece("3", "the weather today is sunny and warm outside")

    # p1 and p2 overlap heavily
    high_redundancy = c.detect_redundancy([p1, p2])
    low_redundancy = c.detect_redundancy([p1, p3])
    assert high_redundancy > low_redundancy


def test_coverage_analysis():
    c = ContextComposer()
    pieces = [_piece("1", "quantum computing uses qubits and superposition")]
    cov, gaps = c.analyze_coverage(pieces, "quantum computing applications pricing")
    assert cov > 0
    assert len(gaps) > 0  # "pricing" should be a gap


def test_sandwich_placement():
    c = ContextComposer()
    pieces = [
        _piece("sys", "You are helpful", source="system", tokens=50),
        _piece("high", "quantum computing qubits superposition", tokens=100),
        _piece("med", "some related information about physics", tokens=100),
        _piece("low", "the weather is nice today", tokens=100),
        _piece("high2", "quantum entanglement breakthrough 2026", tokens=100),
    ]

    result = c.optimal_layout(pieces, "quantum computing")
    ids = [p.id for p in result]

    # System should be first
    assert ids[0] == "sys"
    # High relevance should be near start or end, not middle
    assert "high" in ids[:3] or "high" in ids[-2:]


def test_dead_token_detection():
    c = ContextComposer()
    pieces = [
        _piece("1", "quantum computing breakthrough", tokens=500),
        _piece("2", "weather forecast for tuesday", tokens=500),
        _piece("3", "random unrelated noise text", tokens=500),
        _piece("4", "more quantum physics research", tokens=500),
    ]
    dead = c.detect_dead_tokens(pieces, "quantum computing")
    assert dead > 0  # some pieces should be predicted as dead


def test_temporal_decay():
    c = ContextComposer()
    assert c.temporal_decay(0) == 1.0
    assert c.temporal_decay(4) < 0.6
    assert c.temporal_decay(10) < 0.3


def test_full_analysis():
    c = ContextComposer(window_size=10000)
    pieces = [
        _piece("sys", "You are a research assistant", source="system", tokens=200),
        _piece("tool1", "LangChain has 75000 stars and supports chains agents RAG", source="tool", tokens=300),
        _piece("tool2", "LlamaIndex focuses on RAG with 35000 stars", source="tool", tokens=200),
        _piece("hist1", "user asked about weather yesterday", source="history", tokens=150, age=5),
        _piece("rag1", "quantum computing uses qubits for parallel computation", source="rag", tokens=250),
    ]

    analysis = c.analyze(pieces, "Python LLM frameworks comparison")

    assert analysis.total_tokens == 1100
    assert analysis.efficiency_score > 0
    assert analysis.efficiency_score <= 100
    assert len(analysis.by_source) > 0
    assert len(analysis.recommendations) > 0
    assert len(analysis.optimal_order) == 5


def test_compose_with_budget():
    c = ContextComposer()
    pieces = [
        _piece("sys", "system prompt", source="system", tokens=100),
        _piece("a", "highly relevant content about quantum", tokens=500),
        _piece("b", "somewhat relevant physics content", tokens=500),
        _piece("c", "completely irrelevant weather data", tokens=500),
    ]

    result = c.compose(pieces, query="quantum computing", budget=800)
    total = sum(p.tokens for p in result)
    assert total <= 800
    # System should always be included
    assert any(p.id == "sys" for p in result)


def test_empty_input():
    c = ContextComposer()
    assert c.analyze([], "test").total_tokens == 0
    assert c.compose([], "test") == []
    assert c.optimal_layout([], "test") == []
