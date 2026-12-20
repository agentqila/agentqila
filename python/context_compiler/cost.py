"""LLM cost estimation based on model and token counts."""
from __future__ import annotations

# Pricing per 1M tokens (input, output) in USD — as of 2024
MODEL_PRICING = {
    # OpenAI
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1": (2.00, 8.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4-turbo": (10.00, 30.00),
    # Anthropic
    "claude-sonnet-4-20250514": (3.00, 15.00),
    "claude-opus-4-20250514": (15.00, 75.00),
    "claude-haiku-4-5-20241001": (0.80, 4.00),
    "claude-3-5-haiku-20241022": (0.80, 4.00),
    "claude-3-5-sonnet-20241022": (3.00, 15.00),
    # Google
    "gemini-2.0-flash": (0.10, 0.40),
    "gemini-1.5-pro": (1.25, 5.00),
    # Bedrock pricing (similar to direct)
    "anthropic.claude-3-sonnet": (3.00, 15.00),
    "anthropic.claude-3-haiku": (0.25, 1.25),
    # Default for unknown models
    "_default": (1.00, 3.00),
}


def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> dict:
    """Estimate cost for a single LLM call."""
    pricing = MODEL_PRICING.get(model)
    if not pricing:
        # Try partial match
        for key, val in MODEL_PRICING.items():
            if key in model or model in key:
                pricing = val
                break
    if not pricing:
        pricing = MODEL_PRICING["_default"]

    input_cost = (input_tokens / 1_000_000) * pricing[0]
    output_cost = (output_tokens / 1_000_000) * pricing[1]
    total = input_cost + output_cost

    return {
        "input_cost": round(input_cost, 6),
        "output_cost": round(output_cost, 6),
        "total_cost": round(total, 6),
        "model": model,
        "pricing": {"input_per_1m": pricing[0], "output_per_1m": pricing[1]},
    }


def estimate_savings(model: str, original_tokens: int, compressed_tokens: int) -> dict:
    """Estimate $ saved by compression."""
    without_cc = estimate_cost(model, original_tokens, 0)
    with_cc = estimate_cost(model, compressed_tokens, 0)
    saved = without_cc["total_cost"] - with_cc["total_cost"]
    return {
        "cost_without_cc": round(without_cc["total_cost"], 6),
        "cost_with_cc": round(with_cc["total_cost"], 6),
        "savings": round(saved, 6),
        "savings_pct": round((saved / max(without_cc["total_cost"], 0.000001)) * 100, 1),
    }
