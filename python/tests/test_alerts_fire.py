"""AlertManager.fire: one notice per call through the rules of a condition, no cooldown (the incident store makes it exactly-once)."""
import logging

from context_compiler.alerts import AlertManager


def test_fire_sends_through_matching_rules_without_cooldown(caplog):
    m = AlertManager()
    m.add_rule("incident", condition="incident", threshold=0, action="log", cooldown=3600)
    m.add_rule("other", condition="latency_high", threshold=1, action="log")
    with caplog.at_level(logging.WARNING, logger="context_compiler.alerts"):
        a = m.fire("incident", "warning", "Incident opened: INC-1 x")
        b = m.fire("incident", "critical", "Incident escalated: INC-1 x")
    assert len(a) == 1 and len(b) == 1 and a[0].rule_name == "incident"
    assert [r.getMessage() for r in caplog.records].count("[ALERT:WARNING] Incident opened: INC-1 x") == 1
    assert m.fire("nothing", "info", "x") == []
    assert [h["severity"] for h in m.history()] == ["critical", "warning"]
