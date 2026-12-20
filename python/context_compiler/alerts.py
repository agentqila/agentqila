"""Alert system -- webhook notifications for quality drops, PII detection, budget exceeded.

Supports Slack, generic webhooks, and email (via SMTP).
Non-blocking -- sends alerts in background threads.
"""
from __future__ import annotations
import json
import logging
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("context_compiler.alerts")


@dataclass
class AlertRule:
    """A rule that triggers an alert."""
    name: str
    condition: str        # "quality_below", "pii_detected", "budget_exceeded", "compression_low", "latency_high"
    threshold: float      # e.g. 0.8 for quality, 0 for pii (any detection triggers)
    action: str           # "webhook", "slack", "log"
    target: str           # URL for webhook/slack, "" for log
    cooldown_seconds: int = 300  # Don't re-alert within this window
    severity: str = "warning"    # "info", "warning", "critical"
    enabled: bool = True
    _last_triggered: float = 0.0


@dataclass
class Alert:
    """A triggered alert."""
    rule_name: str
    severity: str
    message: str
    value: float
    threshold: float
    timestamp: float = field(default_factory=time.time)
    span_id: str = ""
    agent_id: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)


class AlertManager:
    """Manages alert rules and sends notifications.

    Usage:
        alerts = AlertManager()
        alerts.add_rule("quality_drop", condition="quality_below", threshold=0.8,
                       action="slack", target="https://hooks.slack.com/services/...")
        alerts.add_rule("pii_found", condition="pii_detected", threshold=0,
                       action="webhook", target="https://my-api.com/alerts")

        # Check after each interception
        alerts.check(quality_score=0.7, pii_count=0, ...)
    """

    def __init__(self):
        self._rules: List[AlertRule] = []
        self._history: List[Alert] = []
        self._lock = threading.Lock()

    def add_rule(self, name: str, condition: str, threshold: float,
                 action: str = "log", target: str = "",
                 cooldown: int = 300, severity: str = "warning") -> None:
        self._rules.append(AlertRule(
            name=name, condition=condition, threshold=threshold,
            action=action, target=target, cooldown_seconds=cooldown,
            severity=severity,
        ))

    def check(self, quality_score: float = 1.0, pii_count: int = 0,
              compression_ratio: float = 1.0, latency_ms: float = 0.0,
              budget_used_pct: float = 0.0, tokens_saved: int = 0,
              span_id: str = "", agent_id: str = "", **kwargs) -> List[Alert]:
        """Check all rules against current metrics. Returns triggered alerts."""
        now = time.time()
        triggered = []

        for rule in self._rules:
            if not rule.enabled:
                continue
            if now - rule._last_triggered < rule.cooldown_seconds:
                continue

            should_fire = False
            value = 0.0
            message = ""

            if rule.condition == "quality_below" and quality_score < rule.threshold:
                should_fire = True
                value = quality_score
                message = f"Quality score {quality_score:.3f} below threshold {rule.threshold}"
            elif rule.condition == "pii_detected" and pii_count > rule.threshold:
                should_fire = True
                value = float(pii_count)
                message = f"{pii_count} PII entities detected"
            elif rule.condition == "compression_low" and compression_ratio > rule.threshold:
                should_fire = True
                value = compression_ratio
                message = f"Compression ratio {compression_ratio:.3f} above threshold {rule.threshold} (low savings)"
            elif rule.condition == "latency_high" and latency_ms > rule.threshold:
                should_fire = True
                value = latency_ms
                message = f"Latency {latency_ms:.0f}ms exceeds threshold {rule.threshold}ms"
            elif rule.condition == "budget_exceeded" and budget_used_pct > rule.threshold:
                should_fire = True
                value = budget_used_pct
                message = f"Context budget at {budget_used_pct:.1f}% (threshold: {rule.threshold}%)"

            if should_fire:
                alert = Alert(
                    rule_name=rule.name, severity=rule.severity,
                    message=message, value=value, threshold=rule.threshold,
                    span_id=span_id, agent_id=agent_id,
                )
                rule._last_triggered = now
                triggered.append(alert)
                with self._lock:
                    self._history.append(alert)
                self._send(rule, alert)

        return triggered

    def fire(self, condition: str, severity: str, message: str, value: float = 0.0, threshold: float = 0.0,
             agent_id: str = "", span_id: str = "") -> List[Alert]:
        """Send one notification through every enabled rule of `condition` (e.g. "incident"), with no cooldown: the
        caller guarantees it fires once per event (the incident store's lock and unique keys). Returns the alerts."""
        sent: List[Alert] = []
        for rule in self._rules:
            if not rule.enabled or rule.condition != condition:
                continue
            alert = Alert(rule_name=rule.name, severity=severity, message=message, value=value,
                          threshold=threshold, span_id=span_id, agent_id=agent_id)
            with self._lock:
                self._history.append(alert)
            sent.append(alert)
            self._send(rule, alert)
        return sent

    def _send(self, rule: AlertRule, alert: Alert) -> None:
        """Send alert via configured action. Non-blocking."""
        if rule.action == "log":
            logger.warning("[ALERT:%s] %s", alert.severity.upper(), alert.message)
        elif rule.action in ("webhook", "slack"):
            thread = threading.Thread(target=self._send_webhook, args=(rule, alert), daemon=True)
            thread.start()

    def _send_webhook(self, rule: AlertRule, alert: Alert) -> None:
        """Send webhook/Slack notification."""
        try:
            payload = {
                "rule": alert.rule_name,
                "severity": alert.severity,
                "message": alert.message,
                "value": alert.value,
                "threshold": alert.threshold,
                "timestamp": alert.timestamp,
                "span_id": alert.span_id,
                "agent_id": alert.agent_id,
            }

            if rule.action == "slack":
                # Slack formatting
                color = {"info": "#36a64f", "warning": "#ff9900", "critical": "#ff0000"}.get(alert.severity, "#666666")
                payload = {
                    "attachments": [{
                        "color": color,
                        "title": f"AQ Alert: {alert.rule_name}",
                        "text": alert.message,
                        "fields": [
                            {"title": "Severity", "value": alert.severity, "short": True},
                            {"title": "Agent", "value": alert.agent_id or "unknown", "short": True},
                            {"title": "Value", "value": str(round(alert.value, 4)), "short": True},
                            {"title": "Threshold", "value": str(alert.threshold), "short": True},
                        ],
                        "ts": int(alert.timestamp),
                    }]
                }

            from context_compiler.outbound_url import outbound_allowed, pinned_opener
            if not outbound_allowed(rule.target):  # F-01: http(s) only, never link-local / metadata
                logger.warning("Alert webhook refused: target is not an allowed URL")
                return
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                rule.target, data=data,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            pinned_opener().open(req, timeout=5)  # F-08: connects to the address validated just now
        except Exception as e:
            logger.warning("Alert webhook failed: %s", e)

    def history(self, limit: int = 50) -> List[dict]:
        """Get recent alert history."""
        with self._lock:
            recent = self._history[-limit:]
        return [
            {"rule": a.rule_name, "severity": a.severity, "message": a.message,
             "value": a.value, "timestamp": a.timestamp, "span_id": a.span_id}
            for a in reversed(recent)
        ]

    def summary(self) -> dict:
        return {
            "rules": len(self._rules),
            "total_alerts": len(self._history),
            "by_severity": {
                s: sum(1 for a in self._history if a.severity == s)
                for s in ("info", "warning", "critical")
            },
        }
