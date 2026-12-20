"""OTel settings: precedence (standard env > cc.config.json > legacy CC_OTEL_*), endpoints, no header leaks; the
interceptor's close() also stops its legacy packet exporter."""
import json
import logging

from context_compiler.otel_config import (DEFAULT_ENDPOINT, api_payload, load_settings, proxy_otel_block,
                                          safe_endpoint, signal_endpoint, endpoint_origin)


def test_defaults_are_off_http_info():
    s = load_settings({}, {})
    assert (s.enabled, s.endpoint, s.protocol, s.level, s.service_name, s.environment, s.headers) == (
        False, DEFAULT_ENDPOINT, "http/protobuf", "info", "context-compiler", "", {})


def test_config_values_and_invalid_level(caplog):
    s = load_settings({"enabled": True, "endpoint": "https://otel.example:4318", "protocol": "grpc", "level": "debug",
                       "headers": {"x-api-key": "k1"}, "service_name": "cc-dev", "environment": "dev"}, {})
    assert (s.enabled, s.endpoint, s.protocol, s.level, s.service_name, s.environment) == (
        True, "https://otel.example:4318", "grpc", "debug", "cc-dev", "dev")
    with caplog.at_level(logging.WARNING):
        assert load_settings({"level": "verbose"}, {}).level == "info"
    assert "unknown otel.level" in caplog.text


def test_standard_env_overrides_config():
    env = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318", "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc",
           "OTEL_EXPORTER_OTLP_HEADERS": "authorization=Bearer%20t0k,x-team=a", "OTEL_SERVICE_NAME": "svc"}
    s = load_settings({"enabled": True, "endpoint": "http://ignored:4318", "headers": {"a": "b"}}, env)
    assert s.endpoint == "http://collector:4318" and s.protocol == "grpc" and s.service_name == "svc"
    assert s.headers == {"authorization": "Bearer t0k", "x-team": "a"}
    assert load_settings({"enabled": True}, {"OTEL_SDK_DISABLED": "true"}).enabled is False


def test_legacy_env_only_without_an_otel_section(caplog):
    env = {"CC_OTEL_ENABLED": "true", "CC_OTEL_ENDPOINT": "localhost:4317", "CC_OTEL_PROTOCOL": "grpc"}
    with caplog.at_level(logging.WARNING):
        s = load_settings(None, env)
    assert s.enabled and s.endpoint == "http://localhost:4317" and s.protocol == "grpc"
    assert set(s.deprecated) == {"CC_OTEL_ENABLED", "CC_OTEL_ENDPOINT", "CC_OTEL_PROTOCOL"} and "deprecated" in caplog.text
    assert load_settings({"enabled": False}, env).enabled is False and load_settings({}, env).deprecated == []


def test_signal_endpoints():
    s = load_settings({"endpoint": "http://c:4318/"}, {})
    assert signal_endpoint(s, "traces", {}) == "http://c:4318/v1/traces"
    assert signal_endpoint(s, "logs", {"OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "http://l/x"}) == "http://l/x"
    assert signal_endpoint(load_settings({"endpoint": "http://c:4317", "protocol": "grpc"}, {}), "metrics", {}) == \
        "http://c:4317"


def test_headers_never_show(caplog):
    s = load_settings({"enabled": True, "headers": {"authorization": "Bearer sekrit-123"}}, {})
    assert "sekrit" not in repr(s)
    assert safe_endpoint("https://u:pw@collector.example:4318/otlp?token=abc") == "https://collector.example:4318/otlp"
    # logs carry the origin only: some vendors put tokens in paths
    assert endpoint_origin("https://u:pw@collector.example:4318/v1/tok-abc123/otlp?x=1") == "https://collector.example:4318"
    assert endpoint_origin("not a url") == ""
    p = api_payload(cfg={"enabled": True, "headers": {"authorization": "Bearer sekrit-123"},
                         "endpoint": "https://u:pw@collector.example:4318"}, env={}, proxy={"reachable": False})
    text = json.dumps(p)
    assert p["headers_set"] is True and "sekrit" not in text and "pw@" not in text
    assert p["endpoint"] == "https://collector.example:4318" and p["proxy"] == {"reachable": False}
    assert {"enabled", "available", "level", "protocol"} <= set(p)
    assert api_payload(None, env={}, proxy=None)["proxy"] == {"reachable": False}


def test_proxy_block_is_whitelisted():
    st = {"otel": {"traces": {"exported": 1}, "level": "info", "headers": {"authorization": "x"}, "endpoint": "u:p@h"}}
    assert proxy_otel_block(st) == {"traces": {"exported": 1}, "level": "info"}
    assert proxy_otel_block({}) is None and proxy_otel_block(None) is None


def test_interceptor_close_shuts_down_the_legacy_exporter():
    from context_compiler import ContextInterceptor
    from context_compiler.metrics.memory import InMemorySink
    cc = ContextInterceptor(metrics_sink=InMemorySink())
    calls = []
    cc._otel = type("Legacy", (), {"shutdown": lambda self: calls.append(1)})()
    cc.close()
    cc.close()  # idempotent
    assert calls == [1] and cc._otel is None


def test_a_service_name_the_guard_would_drop_falls_back_with_a_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="context_compiler.otel"):
        s = load_settings({"service_name": "My Service"}, {})
    assert s.service_name == "context-compiler" and any("service_name" in w for w in s.warnings)
    assert "service_name" in caplog.text
    assert load_settings({}, {"OTEL_SERVICE_NAME": "Bad Name!"}).service_name == "context-compiler"
    assert load_settings({"service_name": "cc-dev.team_1"}, {}).service_name == "cc-dev.team_1"


def test_the_legacy_endpoint_alone_turns_export_on():
    s = load_settings(None, {"CC_OTEL_ENDPOINT": "localhost:4318"})
    assert s.enabled and s.endpoint == "http://localhost:4318" and s.deprecated == ["CC_OTEL_ENDPOINT"]
    assert not load_settings(None, {"CC_OTEL_ENDPOINT": "localhost:4318", "CC_OTEL_ENABLED": "false"}).enabled
    assert not load_settings(None, {"CC_OTEL_ENDPOINT": "localhost:4318", "OTEL_SDK_DISABLED": "true"}).enabled
    assert not load_settings({"enabled": False}, {"CC_OTEL_ENDPOINT": "localhost:4318"}).enabled  # section wins
