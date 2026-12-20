"""The instance settings registry as exposed by the Rust core."""
from context_compiler import _core


def test_defs_list_the_four_editable_settings():
    defs = {d["name"]: d for d in _core.instance_setting_defs()}
    assert {"CC_PROXY_DEBUG", "CC_ANOMALY", "CC_TOKEN_EXPIRY_HOURS", "CC_DASHBOARD_CORS_ORIGINS"} <= set(defs)
    assert defs["CC_PROXY_DEBUG"]["default"] == "off" and defs["CC_PROXY_DEBUG"]["applies"] == "live"
    assert defs["CC_ANOMALY"]["applies"] == "live" and defs["CC_ANOMALY"]["env_role"] == "ceiling"
    assert defs["CC_ANOMALY_WEBHOOK_URL"]["kind"] == "secret_url"
    t = defs["CC_TOKEN_EXPIRY_HOURS"]
    assert (t["kind"], t["min"], t["max"], t["default"]) == ("int", 1, 720, "24")
    assert defs["CC_PROXY_DEBUG"]["options"] == ["on", "off"]
    assert defs["CC_DASHBOARD_CORS_ORIGINS"]["max"] == 20


def test_validate():
    assert _core.instance_setting_validate("CC_ANOMALY", "on") == (True, "on")
    assert _core.instance_setting_validate("CC_TOKEN_EXPIRY_HOURS", "721")[0] is False
    assert _core.instance_setting_validate("CC_SECRET_KEY", "x") == (False, "not_editable")


def test_resolve_precedence():
    assert _core.instance_setting_resolve("CC_PROXY_DEBUG", None, "on")["source"] == "ui"
    r = _core.instance_setting_resolve("CC_PROXY_DEBUG", "off", "on")
    assert (r["value"], r["source"], r["locked"]) == ("off", "env var", True)
    assert _core.instance_setting_resolve("CC_TOKEN_EXPIRY_HOURS", None, None)["value"] == "24"


def test_validate_env_and_display():
    assert _core.instance_setting_validate_env("CC_ANOMALY", "on", "off")[0] is False
    assert _core.instance_setting_validate_env("CC_TOKEN_EXPIRY_HOURS", "5", "24") == (False, "locked")
    assert _core.instance_setting_display("CC_ANOMALY_WEBHOOK_URL", "https://h.example/abc?k=1") == "https://h.example/..."
