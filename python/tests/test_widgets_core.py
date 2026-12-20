"""The compiled core's widget functions (cc_observe::widgets) through the thin Python wrapper."""
from __future__ import annotations

import json

from context_compiler import _core, widget_spec


def test_schema_carries_the_catalogue_and_the_panel_registry():
    s = widget_spec.schema()
    keys = {m["key"] for m in s["metrics"]}
    assert {"runs", "spend", "cache_hit_rate", "pipeline_errors", "latency_p95_ms"} <= keys
    assert {p["key"] for p in s["panels"]} >= {"platform_strip", "needs_attention", "pipeline_graph", "llm_spend"}
    assert s["bounds"]["columns"] == 12 and s["pinned_windows"] == ["month"]
    assert [d["key"] for d in s["dimensions"]][:3] == ["none", "day", "hour"]
    # windows are {id, label} objects the filter bar can draw; ids are the ones a spec and a query accept
    assert [w["id"] for w in s["windows"]] == ["24h", "7d", "30d", "90d", "period"]
    assert all(isinstance(w["label"], str) and w["label"] for w in s["windows"])


def test_validate_widget_accepts_and_normalises():
    r = widget_spec.validate_widget({"id": "a", "kind": "stat", "metric": "spend"}, "overview")
    assert r["ok"] and r["spec"]["chart_type"] == "number" and r["spec"]["size"] == {"w": 3, "h": 2}


def test_validate_widget_rejects_with_readable_errors():
    r = widget_spec.validate_widget({"id": "a", "kind": "stat", "metric": "nope", "extra": 1})
    assert not r["ok"] and r["spec"] is None
    text = " ".join(e["message"] for e in r["errors"])
    assert "unknown metric" in text and "unknown key `extra`" in text
    assert not widget_spec.validate_widget({"id": "a", "kind": "bar", "metric": "runs", "dimension": "model"})["ok"]


def test_validate_dashboard_for_a_page():
    ok = widget_spec.validate_dashboard({"widgets": [{"id": "a", "kind": "stat", "metric": "runs"}]}, "overview")
    assert ok["ok"] and ok["spec"]["default_window"] == "7d"
    assert not widget_spec.validate_dashboard({"widgets": [], "x": 1}, "overview")["ok"]
    assert not widget_spec.validate_dashboard([], "overview")["ok"]
    assert not widget_spec.validate_dashboard({"widgets": []}, "nope")["ok"]
    assert not _bool(_core.dashboard_validate("{bad", "overview"))


def _bool(raw):
    return json.loads(raw)["ok"]


def test_curated_dashboards_come_from_rust():
    keys = [d["key"] for d in widget_spec.curated()]
    assert keys == ["overview", "control_tower", "cost"]
    for d in widget_spec.curated():
        assert d["read_only"] is True and d["version"] >= 1 and d["widgets"]
        assert widget_spec.validate_dashboard({k: v for k, v in d.items() if k in ("widgets", "regions", "filter_bar", "footer", "default_window", "guide")}, d["page"])["ok"]
    assert widget_spec.curated_by_key("cost")["page"] == "cost" and widget_spec.curated_by_key("x") is None
    assert [d["key"] for d in widget_spec.curated("overview")] == ["overview"]
    # a caller cannot change the constants
    widget_spec.curated("overview")[0]["widgets"].clear()
    assert widget_spec.curated("overview")[0]["widgets"]
