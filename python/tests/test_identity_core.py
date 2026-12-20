"""The C3 R3 identity decisions through the Python binding: the shared conformance cases and the wrapper's
fail-closed answers."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from context_compiler import _core, idp

CASES = sorted((Path(__file__).resolve().parents[2] / "crates" / "cc-identity" / "tests" / "conformance").glob("*.json"))


def _contains(got, want) -> bool:
    if isinstance(want, dict):
        return isinstance(got, dict) and all(k in got and _contains(got[k], v) for k, v in want.items())
    return got == want


def test_the_conformance_cases_exist():
    assert len(CASES) >= 30


@pytest.mark.parametrize("path", CASES, ids=lambda p: p.stem)
def test_conformance_case_through_the_binding(path):
    case = json.loads(path.read_text(encoding="utf-8"))
    for pair in [case] + list(case.get("also") or ()):
        got = json.loads(_core.identity_handle(json.dumps(pair["request"])))
        assert _contains(got, pair["expect"]), (case["name"], got)


def test_the_core_answers_contracts_one_to_five():
    assert list(_core.identity_contracts()) == [1, 2, 3, 4, 5, 6, 7]
    assert idp.IDENTITY_CONTRACT == 1 and idp.MIRROR_CONTRACT == 2
    assert idp.core_supports_contract() and idp._SUPPORTED_MIRROR


def test_secret_check_is_false_on_malformed_input():
    assert idp.secret_check("s", "not-hex") is False
    assert idp.secret_check("s", "") is False
    h = idp.secret_hash("s3cret")
    assert idp.secret_check("s3cret", h) is True
    assert idp.secret_check("other", h) is False


def test_org_role_defaults_to_viewer():
    assert idp.org_role("not a list", []) == "viewer"
    assert idp.org_role([], []) == "viewer"


def test_errors_are_failures_never_exceptions():
    assert idp.handle("no_such_op")["ok"] is False
    assert idp.scim_filter("((")["error"] == "invalid_filter"
    assert idp.subject_key({}) is None
    assert idp.jwt_validate("x.y.z", {"keys": []}, "iss", "aud")["valid"] is False
    assert idp.mapped_memberships("bad", "bad") == []


def test_caller_fields_cannot_override_the_contract_version_or_op(monkeypatch):
    seen = []

    class Fake:
        @staticmethod
        def identity_handle(raw):
            seen.append(json.loads(raw))
            return json.dumps({"ok": True})
    monkeypatch.setattr(idp, "_core", Fake)
    monkeypatch.setattr(idp, "_SUPPORTED", True)
    idp.handle("scim_filter", v=999, filter="x")
    assert seen[-1]["v"] == idp.IDENTITY_CONTRACT and seen[-1]["op"] == "scim_filter"


def test_mirror_wrappers_answer_through_the_core():
    out = idp.uc_translate_grants(
        [{"full_name": "main.s", "type": "schema", "owner": "a@x.io", "grants": [], "tags": [{"key": "PII"}]}],
        {"a@x.io": "usr_a"})
    assert out == {"grants": [{"principal": "usr_a", "full_name": "main.s", "privilege": "browse"}],
                   "labels": [{"full_name": "main.s", "label": "pii"}], "unmatched": []}
    empty = {"nodes": [], "grants": [], "labels": []}
    gone = {"nodes": [], "grants": [{"principal": "usr_a", "full_name": "main", "privilege": "read"}], "labels": []}
    out = idp.mirror_diff(gone, empty)
    assert out["withdraw"] is True and out["remove"]["grants"] == gone["grants"]
    assert idp.mirror_diff(empty, empty) == {"add": empty, "change": empty, "remove": empty, "withdraw": False}


def test_mirror_wrappers_fail_closed():
    assert idp.uc_translate_grants("bad", {}) is None
    assert idp.uc_translate_grants([], {"a": 5}) is None
    assert idp.uc_translate_grants([{"full_name": "m", "type": "catalog"}] * 2, {}) is None
    assert idp.mirror_diff({}, {}) is None
    assert idp.mirror_diff({"nodes": [{}], "grants": [], "labels": []},
                           {"nodes": [], "grants": [], "labels": []}) is None
    # Contract 1 still refuses the mirror ops.
    assert idp.handle("mirror_diff", current={}, desired={})["error"] == "unknown_op"


def test_mirror_wrappers_refuse_an_odd_answer_or_an_old_core(monkeypatch):
    class Fake:
        @staticmethod
        def identity_handle(raw):
            return json.dumps({"ok": True, "grants": "all", "labels": [], "unmatched": []})
    monkeypatch.setattr(idp, "_core", Fake)
    monkeypatch.setattr(idp, "_SUPPORTED_MIRROR", True)
    assert idp.uc_translate_grants([], {}) is None
    monkeypatch.setattr(idp, "_SUPPORTED_MIRROR", False)
    assert idp.handle_mirror("mirror_diff")["error"] == idp.UNSUPPORTED_CORE
    assert idp.mirror_diff({}, {}) is None


def test_mirror_requests_carry_contract_two(monkeypatch):
    seen = []

    class Fake:
        @staticmethod
        def identity_handle(raw):
            seen.append(json.loads(raw))
            return json.dumps({"ok": True})
    monkeypatch.setattr(idp, "_core", Fake)
    monkeypatch.setattr(idp, "_SUPPORTED_MIRROR", True)
    idp.handle_mirror("mirror_diff", v=1, current={}, desired={})
    assert seen[-1]["v"] == idp.MIRROR_CONTRACT and seen[-1]["op"] == "mirror_diff"
