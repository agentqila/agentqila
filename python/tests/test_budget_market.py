"""Tests for Budget Marketplace."""
from __future__ import annotations

import pytest
from context_compiler.budget_market import BudgetMarketplace, BudgetSlot
from context_compiler.interceptor import ContextInterceptor


class TestBudgetMarketplace:
    def test_default_slots(self):
        bm = BudgetMarketplace(context_window=100_000)
        allocs = bm.allocations
        assert "system" in allocs
        assert "tools" in allocs
        assert "rag" in allocs
        assert "history" in allocs
        assert "llm_call" in allocs
        # All start at 0
        for name, info in allocs.items():
            assert info["current_tokens"] == 0

    def test_allocate_returns_pass_when_under(self):
        bm = BudgetMarketplace(context_window=100_000)
        # tools max_pct=50 -> max_tokens=50_000
        result = bm.allocate("tools", 1000)
        assert result == "pass"

    def test_allocate_returns_compress_when_over(self):
        bm = BudgetMarketplace(context_window=100_000)
        # tools max_pct=50 -> max_tokens=50_000
        # Allocate more than max
        bm.allocate("tools", 50_000)
        result = bm.allocate("tools", 1)
        assert result == "compress"

    def test_recommend_level_adapts(self):
        bm = BudgetMarketplace(context_window=100_000)
        # tools max_pct=50 -> max_tokens=50_000
        assert bm.recommend_level("tools") == "O0"  # 0% usage

        bm.allocate("tools", 30_000)  # 60% usage
        assert bm.recommend_level("tools") == "O1"

        bm.allocate("tools", 15_000)  # 90% usage
        assert bm.recommend_level("tools") == "O2"

    def test_compression_order(self):
        bm = BudgetMarketplace(context_window=100_000)
        order = bm.get_compression_order()
        # Highest priority number (lowest protection) first
        # history=4, then tools=3/rag=3, then llm_call=2, then system=1
        assert order[0] == "history"
        assert order[-1] == "system"

    def test_custom_slots(self):
        custom = {
            "code": {"priority": 1, "min_pct": 30, "max_pct": 60},
            "docs": {"priority": 2, "min_pct": 10, "max_pct": 40},
        }
        bm = BudgetMarketplace(context_window=100_000, slots=custom)
        allocs = bm.allocations
        assert "code" in allocs
        assert "docs" in allocs
        assert "tools" not in allocs  # custom replaces defaults

        # code max_pct=60 -> max_tokens=60_000
        assert allocs["code"]["max_tokens"] == 60_000

    def test_reset(self):
        bm = BudgetMarketplace(context_window=100_000)
        bm.allocate("tools", 10_000)
        assert bm.allocations["tools"]["current_tokens"] == 10_000
        bm.reset()
        assert bm.allocations["tools"]["current_tokens"] == 0

    def test_unknown_source_falls_back_to_tools(self):
        bm = BudgetMarketplace(context_window=100_000)
        result = bm.allocate("unknown_source", 100)
        assert result == "pass"
        # Should have been charged to tools slot
        assert bm.allocations["tools"]["current_tokens"] == 100

    def test_allocations_usage_pct(self):
        bm = BudgetMarketplace(context_window=100_000)
        # tools max_pct=50 -> max_tokens=50_000
        bm.allocate("tools", 25_000)
        allocs = bm.allocations
        assert allocs["tools"]["usage_pct"] == 50.0


class TestInterceptorBudgetIntegration:
    def test_budget_allocation_creates_marketplace(self):
        cc = ContextInterceptor(level="O2", safety=True, budget_allocation={})
        assert cc._budget_market is not None

    def test_budget_allocation_none_skips(self):
        cc = ContextInterceptor(level="O2", safety=True)
        assert cc._budget_market is None

    def test_allocations_property(self):
        cc = ContextInterceptor(
            level="O2", safety=True,
            budget_allocation={
                "tools": {"priority": 1, "min_pct": 10, "max_pct": 50},
            },
        )
        allocs = cc.allocations
        assert "tools" in allocs

    def test_allocations_empty_when_disabled(self):
        cc = ContextInterceptor(level="O2", safety=True)
        assert cc.allocations == {}

    def test_features_includes_budget_allocation(self):
        cc = ContextInterceptor(level="O2", safety=True, budget_allocation={})
        assert cc.features["budget_allocation"] is True

        cc2 = ContextInterceptor(level="O2", safety=True)
        assert cc2.features["budget_allocation"] is False
