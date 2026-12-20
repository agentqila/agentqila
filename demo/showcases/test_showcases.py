"""Smoke tests for showcases (mock mode only — no API keys needed)."""
from demo.showcases.web_research import run as run_web, format_summary
from demo.showcases.code_audit import run as run_audit
from demo.showcases.cost_analysis import run as run_cost


def test_web_research_mock():
    result = run_web(mock=True)
    assert "packets" in result
    assert len(result["packets"]) > 0
    summary = format_summary(result["packets"], result["task"])
    assert "Compression:" in summary
    assert "Avg quality:" in summary


def test_code_audit_mock():
    result = run_audit(mock=True)
    assert len(result["packets"]) > 0


def test_cost_analysis_mock():
    result = run_cost(mock=True)
    assert len(result["packets"]) > 0
