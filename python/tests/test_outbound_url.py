"""F-01 (ent-security-review): an administrator-configured URL that the server later calls must not reach the
link-local / cloud metadata range in any mode, nor loopback or private addresses in shared mode."""
import pytest

from context_compiler import alerts, breakpoints, idp_store, rule_actions
from context_compiler.outbound_url import (OutboundUrlError, check_outbound_url, never_reachable_host,
                                           outbound_allowed)

METADATA = [
    "http://169.254.169.254/latest/meta-data/",
    "https://169.254.169.254/",
    "http://[::ffff:169.254.169.254]/",
    "http://2852039166/",           # decimal spelling of 169.254.169.254
    "http://0xa9.254.169.254/",     # hex octet
    "http://0.0.0.0:8080/",
    "http://metadata.google.internal/computeMetadata/v1/",
    "http://[fe80::1]/",
    "file:///etc/passwd",
    "ftp://example.com/x",
    "http://user:pw@example.com/",
    "",
]


@pytest.fixture(autouse=True)
def _local_mode(monkeypatch):
    monkeypatch.delenv("CC_INSTALL_MODE", raising=False)


@pytest.mark.parametrize("url", METADATA)
def test_never_allowed_in_any_mode(url, monkeypatch):
    for mode in (None, "shared"):
        if mode:
            monkeypatch.setenv("CC_INSTALL_MODE", mode)
        assert not outbound_allowed(url, resolve=False), url
        with pytest.raises(OutboundUrlError):
            check_outbound_url(url, resolve=False)


def test_error_message_never_contains_the_url():
    with pytest.raises(OutboundUrlError) as e:
        check_outbound_url("http://169.254.169.254/secret-path", resolve=False)
    assert "169.254" not in str(e.value) and "secret-path" not in str(e.value)


def test_loopback_and_private_allowed_locally_refused_when_shared(monkeypatch):
    for url in ("http://127.0.0.1:9000/hook", "http://localhost/hook", "http://10.1.2.3/hook",
                "http://192.168.0.5/hook"):
        monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
        assert outbound_allowed(url, resolve=False), url
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        assert not outbound_allowed(url, resolve=False), url
    assert outbound_allowed("https://hooks.example.com/x", resolve=False)
    assert not outbound_allowed("http://hooks.example.com/x", https_only=True, resolve=False)


def test_a_name_resolving_to_metadata_is_refused(monkeypatch):
    import socket
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0))])
    assert not outbound_allowed("https://innocent.example.com/x")
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))])
    assert outbound_allowed("https://innocent.example.com/x")


def test_never_reachable_host():
    assert never_reachable_host("169.254.169.254") and never_reachable_host("metadata.google.internal")
    assert not never_reachable_host("127.0.0.1") and not never_reachable_host("idp.example.com")


def test_rule_webhook_channel_refuses_metadata_and_send_refuses_too():
    assert rule_actions.sanitize_channel("a", "webhook", {"url": "http://169.254.169.254/x"}) is None
    assert rule_actions.sanitize_channel("a", "webhook", {"url": "https://h.example/x"}) is not None
    assert rule_actions.send_webhook({"url": "http://169.254.169.254/x"}, {}, backoff=()) == "failed: refused"


def test_alert_and_breakpoint_webhooks_do_not_call_out(monkeypatch):
    import urllib.request
    calls = []
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", lambda *a, **k: calls.append(a))  # F-08: pinned opener
    rule = alerts.AlertRule(name="r", condition="pii_detected", threshold=0, action="webhook",
                            target="http://169.254.169.254/x")
    alerts.AlertManager()._send_webhook(rule, alerts.Alert(rule_name="r", severity="info", message="m",
                                                            value=1, threshold=0))
    hit = breakpoints.BreakpointHit(condition=breakpoints.BreakpointCondition(
        name="b", trigger="always", mode="prod", action="alert", alert_url="file:///etc/passwd"))
    breakpoints.BreakpointManager()._send_webhook(hit)
    assert calls == []
    ok = alerts.AlertRule(name="r", condition="pii_detected", threshold=0, action="webhook",
                          target="https://hooks.example.com/x")
    monkeypatch.setattr("socket.getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 0))])
    alerts.AlertManager()._send_webhook(ok, alerts.Alert(rule_name="r", severity="info", message="m",
                                                          value=1, threshold=0))
    assert len(calls) == 1  # the guard does not block a normal public target


def test_issuer_never_link_local_but_loopback_http_still_ok():
    assert not idp_store.issuer_allowed("https://169.254.169.254/")
    assert not idp_store.issuer_allowed("http://169.254.169.254/")
    assert idp_store.issuer_allowed("http://127.0.0.1:9000")
    assert idp_store.issuer_allowed("https://idp.example.com")
    assert idp_store.issuer_allowed("")
