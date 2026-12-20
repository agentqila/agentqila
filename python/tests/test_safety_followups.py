"""Follow-ups from the Fix B review: dedup never grows text, a failing guardrail
engine fails strict on secrets, and the response evaluator never stores a secret."""
from context_compiler.dedup import ContentDedup

FAKE_KEY = "sk-" "ant-api03-" + "Ab1" * 14


def test_dedup_keeps_short_duplicates_that_a_stub_would_grow():
    d = ContentDedup()
    assert d.check("ok") is None
    assert d.check("ok") is None  # stub would be longer than "ok"


def test_dedup_still_stubs_long_duplicates():
    d = ContentDedup()
    text = "line of build output\n" * 50
    assert d.check(text) is None
    stub = d.check(text)
    assert stub and stub.startswith("[Duplicate of earlier result:") and len(stub) < len(text)


class _ExplodingEngine:
    def check_with_safety(self, *a, **k):
        raise RuntimeError("engine broke")


def _cc():
    from context_compiler import ContextInterceptor
    cc = ContextInterceptor(level="O2", safety=True, guardrails=True)
    cc._guardrails = _ExplodingEngine()
    return cc


def test_crashing_guardrail_blocks_secrets_by_default():
    out = str(_cc().intercept_value(f"deploy with {FAKE_KEY} now", source="tool", name="Bash"))
    assert FAKE_KEY not in out and "BLOCKED" in out


def test_crashing_guardrail_respects_warn_override():
    out = str(_cc().intercept_value(f"deploy with {FAKE_KEY} now", source="tool", name="Bash", on_secrets="warn"))
    assert FAKE_KEY in out


def test_crashing_guardrail_passes_clean_text():
    out = str(_cc().intercept_value("just a normal tool result", source="tool", name="Bash"))
    assert "BLOCKED" not in out


def test_evaluate_for_storage_never_stores_a_secret():
    from context_compiler.cbe import evaluate_for_storage

    class Violation:
        rule_name, matched_text, severity = "leak", FAKE_KEY, "high"

    class Check:
        score, violations = 0.0, [Violation()]

    class Policy:
        def check(self, response):
            return Check()

    out = evaluate_for_storage("ctx", "task", f"here is {FAKE_KEY}", policy_engine=Policy())
    import json
    assert FAKE_KEY not in json.dumps(out)
    assert out["policy_violations"][0]["rule_name"] == "leak"
