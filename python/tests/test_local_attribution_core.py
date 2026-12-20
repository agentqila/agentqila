"""L4 core binding and the enforcement instance setting: Rust decides which workspace and whether to refuse."""
from __future__ import annotations

from context_compiler import instance_settings as iset
from context_compiler import local_attribution as la

ACTIVE = ["ws_default", "ws_a"]


def test_token_then_profile_then_default():
    assert la.decide("ws_a", "codex", [("codex", "ws_default")], ACTIVE, "attribute_only")["via"] == "token"
    d = la.decide(None, "codex", [("codex", "ws_a")], ACTIVE, "attribute_only")
    assert (d["allowed"], d["workspace"], d["via"]) == (True, "ws_a", "profile")
    d = la.decide(None, "other", [("codex", "ws_a")], ACTIVE, "attribute_only")
    assert (d["workspace"], d["via"]) == ("ws_default", "default")
    d = la.decide(None, None, [], ACTIVE, "attribute_only")
    assert d["workspace"] == "ws_default"


def test_a_mapping_to_a_gone_workspace_falls_to_default():
    assert la.decide(None, "codex", [("codex", "ws_gone")], ACTIVE, "attribute_only")["workspace"] == "ws_default"


def test_require_token_refuses_only_tokenless():
    d = la.decide(None, "codex", [("codex", "ws_a")], ACTIVE, "require_token")
    assert (d["allowed"], d["status"], d["reason"], d["workspace"]) == (False, 401, "credential_required", None)
    assert la.decide("ws_a", None, [], ACTIVE, "require_token")["allowed"] is True


def test_mapping_validation_is_rust():
    assert la.validate_mapping("codex", "ws_a", ["codex"], ACTIVE) == (True, "")
    assert la.validate_mapping("x", "ws_a", ["codex"], ACTIVE) == (False, "unknown_client")
    assert la.validate_mapping("codex", "ws_x", ["codex"], ACTIVE) == (False, "unknown_workspace")


def test_enforcement_setting_is_a_validated_dropdown_defaulting_to_attribute_only():
    d = iset.defs()[la.ENFORCEMENT_SETTING]
    assert d["kind"] == "choice" and d["options"] == ["attribute_only", "require_token"]
    assert d["default"] == "attribute_only" and d["applies"] == "live"
    assert iset._core.instance_setting_validate(la.ENFORCEMENT_SETTING, "require_token") == (True, "require_token")
    assert iset._core.instance_setting_validate(la.ENFORCEMENT_SETTING, "strict")[0] is False
    assert la.enforcement({}) == "attribute_only"
    assert la.enforcement({la.ENFORCEMENT_SETTING: "require_token"}) == "require_token"
