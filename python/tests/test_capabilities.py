"""Capabilities switchboard through the Python glue (the evaluation itself is Rust: cc-policy::capabilities)."""
import io
import json
import pytest

from context_compiler import capabilities, cli


@pytest.fixture(autouse=True)
def _reset():
    capabilities.reset()
    yield
    capabilities.reset()


def test_zero_config_changes_nothing():
    assert capabilities.check("provider:deepseek") is None
    assert capabilities.check_provider("https://api.deepseek.com") is None
    assert capabilities.check_framework("langchain") is None


def test_exclude_refuses_provider_and_names_level():
    a = capabilities.load('{"exclude": ["provider:deepseek"]}', "org")
    assert a["ok"]
    r = capabilities.check_provider("https://api.deepseek.com")
    assert r["code"] == "provider_excluded" and r["level"] == "org"
    assert "org level" in capabilities.message(r)
    with pytest.raises(Exception) as e:
        raise capabilities.refused(r)
    assert e.value.code == "provider_excluded"


def test_framework_attach_is_refused():
    capabilities.load('{"exclude": ["framework:langchain"]}')
    with pytest.raises(Exception) as e:
        capabilities.require_framework("langchain")
    assert e.value.code == "capability_excluded"


def test_control_cannot_be_named_and_previous_set_kept():
    capabilities.load('{"exclude": ["provider:groq"]}')
    bad = capabilities.load('{"exclude": ["control:scan"]}')
    assert not bad["ok"]
    assert capabilities.check("provider:groq") is not None


def test_plugin_discovery_and_exclusion():
    class EP:
        def __init__(self, name, manifest):
            self.name, self._m = name, manifest

        def load(self):
            return self._m

    ok = EP("acme", {"name": "acme", "capabilities": ["ui:acme-board"]})
    rows = capabilities.discover_plugins([ok])
    assert rows[0]["status"] == "registered"
    capabilities.load('{"exclude": ["plugin:acme"]}')
    assert capabilities.discover_plugins([ok])[0]["status"] == "excluded"


def test_cli_list_and_explain():
    out = io.StringIO()
    assert cli.capabilities_cli("list", kind="provider", out=out) == 0
    assert "provider:deepseek" in out.getvalue()
    out = io.StringIO()
    assert cli.capabilities_cli("explain", "provider:deepseek", as_json=True, out=out) == 0
    assert json.loads(out.getvalue())["enabled"] is True
    assert cli.capabilities_cli("explain", "control:scan", out=io.StringIO()) == 2
