"""Compression Anomaly Detection.

Alert when tool outputs or compression ratios deviate unexpectedly
from historical patterns.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field


@dataclass
class AnomalyAlert:
    alert_type: str      # "size_spike", "ratio_drop", "pii_spike", "latency_spike"
    source: str          # "tool/fetch_url"
    value: float         # observed value
    expected: float      # historical mean
    deviation: float     # number of standard deviations
    message: str


class AnomalyDetector:
    def __init__(self, sensitivity: float = 3.0):
        self._sensitivity = sensitivity  # std deviations for alert
        self._history: dict[str, list[float]] = {}  # source → [values]
        self._alerts: list[AnomalyAlert] = []

    def record(self, source: str, metric: str, value: float) -> AnomalyAlert | None:
        """Record a metric value. Returns alert if anomalous."""
        key = f"{source}:{metric}"
        if key not in self._history:
            self._history[key] = []
        history = self._history[key]

        alert = None
        if len(history) >= 5:  # need enough history
            mean = sum(history) / len(history)
            variance = sum((x - mean) ** 2 for x in history) / len(history)
            std = math.sqrt(variance) if variance > 0 else 0

            if std > 0:
                deviation = abs(value - mean) / std
                if deviation > self._sensitivity:
                    alert = AnomalyAlert(
                        alert_type=f"{metric}_anomaly",
                        source=source,
                        value=value,
                        expected=round(mean, 2),
                        deviation=round(deviation, 2),
                        message=f"{source} {metric}={value:.0f} deviates {deviation:.1f}\u03c3 from mean {mean:.0f}",
                    )
                    self._alerts.append(alert)

        history.append(value)
        # Keep last 100 values
        if len(history) > 100:
            self._history[key] = history[-100:]

        return alert

    @property
    def alerts(self) -> list[AnomalyAlert]:
        return list(self._alerts)

    def reset(self):
        self._alerts.clear()
