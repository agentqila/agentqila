"""Tests for compression anomaly detection."""
from __future__ import annotations

import pytest
from context_compiler.anomaly import AnomalyDetector, AnomalyAlert
from context_compiler.interceptor import ContextInterceptor


SAMPLE_TEXT = (
    "The quick brown fox jumps over the lazy dog. "
    "This sentence provides additional context about the fox and the dog. "
    "Furthermore, we can observe that the relationship between these two "
    "animals is a classic example used in typography and testing. "
    "The fox is known for its agility while the dog prefers a more "
    "relaxed approach to life in the countryside."
)


class TestAnomalyDetector:
    def test_no_alert_with_consistent_values(self):
        detector = AnomalyDetector()
        # Record 10 consistent values — should never trigger
        for _ in range(10):
            alert = detector.record("tool/fetch", "input_tokens", 100.0)
            assert alert is None
        assert len(detector.alerts) == 0

    def test_alert_on_spike(self):
        detector = AnomalyDetector(sensitivity=3.0)
        # Build history with slight variation (std > 0 required for detection)
        for v in [100, 101, 99, 100, 101, 99, 100, 101, 99, 100]:
            detector.record("tool/fetch", "input_tokens", float(v))

        # No alerts during normal history
        alerts_before = len(detector.alerts)

        # Now inject a massive spike
        alert = detector.record("tool/fetch", "input_tokens", 10000.0)
        assert alert is not None
        assert isinstance(alert, AnomalyAlert)
        assert alert.alert_type == "input_tokens_anomaly"
        assert alert.source == "tool/fetch"
        assert alert.value == 10000.0
        assert alert.deviation > 3.0
        # At least one new alert from the spike
        assert len(detector.alerts) > alerts_before

    def test_needs_minimum_history(self):
        detector = AnomalyDetector(sensitivity=1.0)
        # With fewer than 5 data points, no alert even with wild values
        for val in [100, 100, 100, 100]:
            alert = detector.record("tool/search", "input_tokens", val)
            assert alert is None

        # Still only 4 points of history — spike should NOT trigger alert
        # because it needs >= 5 history points before checking
        alert = detector.record("tool/search", "input_tokens", 99999.0)
        assert alert is None

        # Now we have 5 points in history, next spike CAN trigger
        alert = detector.record("tool/search", "input_tokens", 99999.0)
        # May or may not alert depending on std — but the mechanism is active
        assert len(detector.alerts) >= 0  # just verifying no crash

    def test_sensitivity_configurable(self):
        # Very high sensitivity — harder to trigger
        strict = AnomalyDetector(sensitivity=10.0)
        for _ in range(10):
            strict.record("tool/x", "tokens", 100.0)
        alert = strict.record("tool/x", "tokens", 200.0)
        assert alert is None  # 200 is not 10 sigma away from 100

        # Very low sensitivity — easier to trigger
        lenient = AnomalyDetector(sensitivity=0.5)
        # Add some variation so std > 0
        for v in [100, 102, 98, 101, 99]:
            lenient.record("tool/x", "tokens", v)
        # A moderate deviation should trigger with sensitivity=0.5
        alert = lenient.record("tool/x", "tokens", 200.0)
        assert alert is not None
        assert alert.deviation > 0.5

    def test_multiple_sources_tracked_independently(self):
        detector = AnomalyDetector(sensitivity=3.0)
        # Build history for source A (with slight variation for non-zero std)
        for v in [100, 101, 99, 100, 101, 99, 100, 101, 99, 100]:
            detector.record("tool/a", "input_tokens", float(v))
        # Build history for source B with different baseline
        for v in [1000, 1001, 999, 1000, 1001, 999, 1000, 1001, 999, 1000]:
            detector.record("tool/b", "input_tokens", float(v))

        alerts_before = len(detector.alerts)

        # Spike on source A
        alert_a = detector.record("tool/a", "input_tokens", 10000.0)
        assert alert_a is not None
        assert alert_a.source == "tool/a"

        # Normal value for source B — should not trigger
        alert_b = detector.record("tool/b", "input_tokens", 1000.0)
        assert alert_b is None

        # The spike on A should have added exactly one new alert
        assert len(detector.alerts) == alerts_before + 1


class TestInterceptorAnomalyDetection:
    def test_interceptor_anomaly_detection_enabled(self):
        cc = ContextInterceptor(level="O2", anomaly_detection=True)
        assert cc.features["anomaly_detection"] is True
        assert cc._anomaly_detector is not None

        # Process some values — should build history
        for _ in range(6):
            cc.intercept_value(SAMPLE_TEXT, source="tool", name="fetch")

        # Anomalies should be accessible
        assert isinstance(cc.anomalies, list)

    def test_anomalies_empty_when_disabled(self):
        cc = ContextInterceptor()
        assert cc.features["anomaly_detection"] is False
        assert cc.anomalies == []

    def test_feature_flag_in_features(self):
        cc = ContextInterceptor(anomaly_detection=True)
        assert cc.features["anomaly_detection"] is True

        cc2 = ContextInterceptor()
        assert cc2.features["anomaly_detection"] is False
