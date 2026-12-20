"""The interceptor hands the tool name to the guardrail engine (Rust `check_named`), so a local read's injection match
warns while an external tool's blocks; the action itself is decided in Rust (cc_safety::guardrails)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from context_compiler import _core

from context_compiler.interceptor import ContextInterceptor


class FakeEngine:
    """check_named as the Rust engine answers it: a Read warns, anything else blocks."""
    def check_named(self, text, source, name, pii_count=0, secrets_count=0):
        warn = name == "Read"
        t = SimpleNamespace(rule_name="prompt_injection/x", action="warn" if warn else "block")
        return SimpleNamespace(passed=warn, action=t.action, triggered=[t])


def _ci():
    ci = object.__new__(ContextInterceptor)
    ci._guardrails = FakeEngine()
    return ci


# a core built before this change does not report an injection warning (needs a rebuilt core)
_NEEDS_CORE = pytest.mark.skipif(
    _core.secret_guard_decide([("prompt_injection/x", "warn")], True, 0, None)["action"] != "warn",
    reason="needs a core rebuilt with the injection-warning decision")


@_NEEDS_CORE
def test_local_read_warning_passes_and_is_reported():
    d = _ci()._guard_decision("t", "tool", 0, 0, None, "Read")
    assert d["passed"] and not d["blocked"]
    assert (d["action"], d["rule"]) == ("warn", "prompt_injection/x")


def test_external_tool_still_blocks():
    d = _ci()._guard_decision("t", "tool", 0, 0, None, "WebFetch")
    assert d["blocked"] and d["marker"].startswith("[BLOCKED")
