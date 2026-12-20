"""Live-check receipts must distinguish missing configuration and hide provider errors."""
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("enterprise_live_check", Path(__file__).parents[2] / "scripts/enterprise_live_check.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


def test_missing_configuration_is_not_a_pass():
    assert all(r["status"] == "not_configured" for r in check.check_keys({}, lambda *a: None).values())
    assert check.check_entra({})["status"] == "not_configured"


def test_provider_error_never_discloses_credentials():
    def broken(*args):
        raise RuntimeError("private-credential-canary")
    results = check.check_keys({"CC_ENTERPRISE_AWS_KEY_REF": "private-key-reference"}, broken)
    assert results["aws"]["status"] == "failed"
    assert "private" not in repr(results)


def test_live_wrap_check_requires_matching_bytes():
    class Provider:
        def describe(self): return {"state": "active"}
        def wrap(self, data, context): return "id", 1, data
        def unwrap(self, key, version, data, context): return b"incorrect"
    results = check.check_keys({"CC_ENTERPRISE_AWS_KEY_REF": "key"}, lambda *a: Provider())
    assert results["aws"] == {"status": "failed", "check": "wrap_unwrap"}
