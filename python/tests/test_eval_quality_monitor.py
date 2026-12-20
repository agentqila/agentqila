"""Online quality in the roll-up (evaluation v2 E5): the evaluation signal is configured only when data exists, goes amber or
red with a one-sentence reason, the alert rule `quality_degraded` flows through the alert feed with one key per metric,
and the workspace roll-up reads the facts from eval_quality. The decisions are Rust's; nothing here is mocked in Rust."""
import time

import pytest

from context_compiler import alert_jobs, eval_quality as eq, monitoring



@pytest.fixture(autouse=True)
def _no_live_database(monkeypatch):
    """These tests use fakes only: never let the environment point them at the live database."""
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)

def ws_row(**kw):
    base = {"id": "ws_a", "name": "A", "department_id": None, "spent_micros": 0, "limit_micros": None, "forecast_micros": None, "runs": 5,
            "failed": 0, "denied": 0, "eval_runs": 0, "eval_failed": 0, "pending_reident": 0, "mode_changes": 0, "members": 2,
            "disabled": 0, "expiring_tokens": 0, "mode": "standard", "floor": None}
    base.update(kw)
    return base


def item(metric, cur, prior, agent="", floor=0.8, n=120):
    return {"metric": metric, "agent": agent, "workspace": "ws_a", "window": "7d", "floor": floor,
            "facts": {"current": {"value": cur, "n": n}}, "prior": {"current": {"value": prior, "n": n}}}


def verdict_of(*quality_rows):
    rows = [ws_row(quality=q) for q in quality_rows] or [ws_row()]
    facts, _ = monitoring.facts_for(rows, [], level="workspace")
    return monitoring.verdict("workspace", "workspace", "ws_a", facts, int(time.time()))


def test_no_data_keeps_the_card_not_set_up():
    v = verdict_of()
    e = v["signals"]["evaluation"]
    assert (e["configured"], e["status"], e["reason"]) == (False, "green", "evaluation_none")
    v = verdict_of({"measured": 0, "items": []})
    assert v["signals"]["evaluation"]["configured"] is False


def test_data_without_thresholds_is_configured_and_green():
    v = verdict_of({"measured": 3, "items": []})
    e = v["signals"]["evaluation"]
    assert (e["configured"], e["status"]) == (True, "green") and "3 quality metric(s) measured" in e["explanation"]


def test_a_confirmed_degradation_is_amber_with_the_sentence_and_one_alert():
    it = item("tool_success", 0.60, 0.61)
    it["floor"] = None
    it["facts"]["previous"] = {"value": 0.90, "n": 120}
    it["prior"]["previous"] = {"value": 0.90, "n": 120}
    v = verdict_of({"measured": 2, "items": [it]})
    e = v["signals"]["evaluation"]
    assert (e["status"], e["reason"], e["configured"]) == ("amber", "quality_degraded", True)
    assert e["explanation"].startswith("Tool success fell 0.30 to 0.60 over the last 7d (n=120) from 0.90 (n=120) in the previous 7d")
    a = [x for x in v["alerts"] if x["rule"] == "quality_degraded"]
    assert len(a) == 1 and a[0]["severity"] == "warning" and a[0]["subject"] == {"kind": "metric", "id": "ws_a:all:tool_success"}
    assert v["status"] == "amber" and v["reason"] == "quality_degraded"


def test_a_breach_is_red_and_two_metrics_make_two_alert_keys():
    rows = {"measured": 2, "items": [item("task_completion", 0.5, 0.5), item("tool_success", 0.4, 0.4, floor=0.9),
                                     item("tool_call_validity", 0.99, 0.99, floor=0.9)]}
    v = verdict_of(rows)
    assert v["signals"]["evaluation"]["status"] == "red" and v["signals"]["evaluation"]["reason"] == "quality_breach"
    assert "1 more quality metric(s) are also affected" in v["signals"]["evaluation"]["explanation"]
    alerts = [a for a in v["alerts"] if a["rule"] == "quality_degraded"]
    assert len(alerts) == 2 and {a["severity"] for a in alerts} == {"critical"}
    keys = {alert_jobs.alert_key("org_default", "workspace", "ws_a", a) for a in alerts}
    assert len(keys) == 2  # one tracked state (acknowledge/resolve) per metric
    feed = monitoring.alerts_from({"alerts": v["alerts"]})
    assert [a["rule"] for a in feed].count("quality_degraded") == 2


def test_an_unconfirmed_dip_and_a_tiny_sample_raise_nothing():
    v = verdict_of({"measured": 2, "items": [item("task_completion", 0.4, 0.95), item("tool_success", 0.1, 0.1, n=6)]})
    assert v["signals"]["evaluation"]["status"] == "green" and not [a for a in v["alerts"] if a["rule"] == "quality_degraded"]


def test_the_alert_rule_is_in_the_closed_list_of_rules_and_reasons():
    o = monitoring.options()
    assert "quality_degraded" in o["alert_rules"] and {"quality_breach", "quality_degraded"} <= set(o["reasons"])


def test_gather_reads_the_quality_facts_of_each_workspace(monkeypatch):
    eq.clear_cache()
    monkeypatch.setattr(eq, "evaluate", lambda conn, ws, s=None: {"measured": 4, "inputs": [item("tool_success", 0.5, 0.5, floor=0.9)]})
    rows = [ws_row(quality=eq.monitor_facts(object(), "ws_a")), ws_row(id="ws_b", quality=None)]
    facts, _ = monitoring.facts_for(rows, [], level="org")
    assert facts["evaluation"]["quality"]["measured"] == 4 and len(facts["evaluation"]["quality"]["items"]) == 1
    eq.clear_cache()
