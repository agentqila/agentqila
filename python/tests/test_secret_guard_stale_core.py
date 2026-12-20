"""A _core without cc_safety::secret_guard (a stale build) or whose secret guard raises never forwards a secret the
policy blocks: the interceptor, the reply scan and the trace fall back to a Python fail-strict, and a shared-mode
proxy refuses to start (Task 4b fix round 1). Fake credentials are built from pieces."""
import os

import pytest

from context_compiler import ContextInterceptor, _core
from context_compiler.metrics.memory import InMemorySink
from context_compiler.trace_content import item_outcomes

ANT_KEY = "sk-" "ant-" "api03-" + "Q" * 30 + "-" + "r_" * 8
MARKER = "[BLOCKED by guardrail 'secrets/detected']"
GUARD_FUNCS = ("secret_guard_decide", "secret_guard_fail_strict", "secret_guard_outcome", "secret_guard_pii_outcome",
               "secret_guard_reply_blocked", "secret_guard_reply_finding")


def _cc():
    return ContextInterceptor(level="O2", safety=True, compression_dict="english", dedup=False, guardrails=True,
                              redact_pii=True, on_secrets="block", agent_id="t", context_window=0,
                              metrics_sink=InMemorySink())


@pytest.fixture
def stale(monkeypatch):
    for f in GUARD_FUNCS:
        monkeypatch.delattr(_core, f)


class PanicException(BaseException):
    """Stands in for pyo3's PanicException (a BaseException)."""


def test_a_stale_core_blocks_request_secrets_and_keeps_the_relaxation(stale):
    steps = []
    out = str(_cc().intercept_value(f"key {ANT_KEY}", source="tool", name="Read", steps=steps))
    assert out == MARKER
    assert item_outcomes(steps[0])["secret_guard"][0] == "blocked"  # the trace falls back too
    assert str(_cc().intercept_value(f"key {ANT_KEY}", source="tool", name="Read", on_secrets="warn")).endswith(ANT_KEY)
    assert str(_cc().intercept_value("all good here", source="tool", name="Read")) == "all good here"


def test_a_raising_rust_decision_fails_strict(monkeypatch):
    def boom(*a, **k):
        raise PanicException("decide")
    monkeypatch.setattr(_core, "secret_guard_decide", boom)
    assert str(_cc().intercept_value(f"key {ANT_KEY}", source="tool", name="Read")) == MARKER
    monkeypatch.setattr(_core, "secret_guard_fail_strict", boom)
    assert str(_cc().intercept_value(f"key {ANT_KEY}", source="tool", name="Read")) == MARKER


@pytest.fixture
def proxy():
    os.environ.setdefault("CC_PROXY_NO_DB", "1")
    from proxy_session import load_proxy
    return load_proxy("cc_proxy_stale_core_test")


def test_a_stale_core_still_blocks_reply_secrets(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "cc", _cc())
    for f in GUARD_FUNCS:
        monkeypatch.delattr(proxy._core, f)
    blocked, text = proxy._check_response_text(f"your key is {ANT_KEY}")
    assert blocked and ANT_KEY not in text
    findings = []
    blocked, text = proxy._check_response_text(f"your key is {ANT_KEY}", "warn", findings)
    assert not blocked and findings and findings[0][0] == 1 and ANT_KEY not in repr(findings)


def test_a_shared_proxy_refuses_to_start_on_a_stale_core(proxy, monkeypatch):
    assert proxy._secret_guard_missing() == []
    for f in GUARD_FUNCS:
        monkeypatch.delattr(proxy._core, f)
    assert proxy._secret_guard_missing() == list(GUARD_FUNCS)
    monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
    monkeypatch.setattr(proxy, "_bind_address", lambda: "127.0.0.1")
    with pytest.raises(SystemExit, match="secret guard"):
        proxy.main()
