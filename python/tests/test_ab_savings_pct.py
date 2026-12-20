"""The A/B summary's savings figure: no passthrough (B) tokens means no comparison, not a huge negative percentage."""
from context_compiler.dashboard.server import ab_savings_pct


def test_no_b_tokens_is_none_not_a_huge_negative_number():
    assert ab_savings_pct(12_415_700, 0) is None


def test_compressed_variant_that_used_fewer_tokens_saves_a_share():
    assert ab_savings_pct(600, 1000) == 40.0


def test_equal_use_saves_nothing_and_heavier_compressed_variant_is_negative():
    assert ab_savings_pct(1000, 1000) == 0.0
    assert ab_savings_pct(1500, 1000) == -50.0
