"""The upstream allow-list wrapper (plan 2026-11-08 one proxy, many providers, slice S1): the table and the route are
Rust (cc-policy::upstreams); the wrapper resolves credential references and timeouts and never shows a key."""
import json

import pytest

from context_compiler import _core, client_profiles
from context_compiler import upstream_routes as ur
from context_compiler.upstream_deadline import Timeouts

PLAN = {"upstreams": [
    {"id": "anthropic", "base": "https://api.anthropic.com", "family": "anthropic", "default_for": ["anthropic"]},
    {"id": "openai", "base": "https://api.openai.com", "family": "openai_responses",
     "default_for": ["openai_responses", "openai_chat"], "key": {"env": "CC_TEST_OPENAI_KEY"},
     "timeouts": {"connect": 2, "idle": 30}, "refs": {"team_a": {"env": "CC_TEST_TEAM_A"}}},
    {"id": "chatgpt", "base": "https://chatgpt.com/backend-api/codex", "family": "openai_responses", "enabled": False},
]}
ENV = {"CC_TEST_OPENAI_KEY": "sk-openai-test-0001", "CC_TEST_TEAM_A": "sk-team-a-0002"}
DEFAULT_KEYS = {"anthropic": "sk-ant-install-0003", "openai": "sk-openai-install-0004"}


@pytest.fixture(autouse=True)
def _clean():
    client_profiles.reset()
    yield
    _core.upstreams_reset()
    client_profiles.reset()


def _table(doc=PLAN, sandbox=False):
    return ur.Table.from_text(json.dumps(doc), sandbox=sandbox, env=ENV, default_keys=DEFAULT_KEYS,
                              base_timeouts=Timeouts())


def test_no_file_means_the_legacy_single_upstream():
    assert ur.configured({}) is None
    assert ur.configured({"CC_UPSTREAM": "https://api.anthropic.com"}) is None
    assert ur.configured({"CC_UPSTREAMS_FILE": "  "}) is None
    assert ur.configured({"CC_UPSTREAMS_FILE": "C:/cfg/upstreams.json"}) == "C:/cfg/upstreams.json"


def test_authenticated_application_profile_overrides_user_agent():
    table = _table()
    loaded = client_profiles.load_text(json.dumps({'clients': {'restricted': {'upstream': 'chatgpt'}}}))
    assert loaded['ok']
    # Spoofing codex's User-Agent cannot select its enabled upstream.
    result = table.route('/v1/responses', 'codex', 'restricted')
    assert result.client == 'restricted'
    assert result.refusal == 'provider_disabled'
    assert table.route('/v1/responses', 'codex', 'missing').refusal == 'application_profile_unavailable'


def test_routes_each_family_to_its_row():
    t = _table()
    assert t.ok and t.audit["issues"] == []
    r = t.route("/v1/messages", "claude-cli/2.0.1 (external, cli)")
    assert (r.upstream.id, r.family, r.client, r.refusal) == ("anthropic", "anthropic", "claude_code", None)
    r = t.route("/v1/responses", "codex_cli_rs/0.50.0")
    assert (r.upstream.id, r.family, r.client, r.auth, r.refusal) == ("openai", "openai_responses", "codex",
                                                                     "passthrough", None)
    assert t.route("/v1/messages", "x").upstream.host == "api.anthropic.com"


def test_refusals_carry_no_upstream():
    t = _table({"upstreams": [PLAN["upstreams"][0]]})
    r = t.route("/v1/responses", "codex_cli_rs/0.50")
    assert r.upstream is None and r.refusal == "unsupported_provider" and r.family == "openai_responses"


def test_keys_come_from_references_or_the_family_install_key():
    t = _table()
    assert t.rows["openai"].key == "sk-openai-test-0001"
    assert t.rows["anthropic"].key == "sk-ant-install-0003"  # no reference: the family's install key
    assert t.rows["openai"].refs == {"team_a": "sk-team-a-0002"}
    assert t.rows["openai"].wire == "openai" and t.rows["anthropic"].wire == "anthropic"


def test_a_key_file_reference_is_read_and_stripped(tmp_path):
    f = tmp_path / "k.txt"
    f.write_text("sk-file-0005\n", encoding="utf-8")
    doc = {"upstreams": [{**PLAN["upstreams"][0], "key": {"file": str(f)}}]}
    assert _table(doc).rows["anthropic"].key == "sk-file-0005"
    missing = {"upstreams": [{**PLAN["upstreams"][0], "key": {"file": str(tmp_path / "none.txt")}}]}
    assert _table(missing).rows["anthropic"].key == ""


def test_timeouts_fall_back_per_field():
    t = _table()
    o = t.rows["openai"].timeouts
    assert (o.connect, o.header, o.idle, o.overall) == (2.0, 600.0, 30.0, 3600.0)
    a = t.rows["anthropic"].timeouts
    assert (a.connect, a.header, a.idle, a.overall) == (10.0, 600.0, 300.0, 3600.0)


def test_target_and_scheme():
    t = _table()
    c = t.rows["chatgpt"]
    assert (c.scheme, c.host, c.target("/v1/responses")) == ("https", "chatgpt.com", "/backend-api/codex/responses")
    assert t.rows["openai"].target("/v1/responses?x=1") == "/v1/responses?x=1"


def test_a_refused_file_fails_closed_and_the_audit_is_content_free():
    t = ur.Table.from_text('{"upstreams": [{"id": "a", "base": "https://api.anthropic.com", "family": "anthropic", '
                           '"api_key": "sk-ant-secretvalue"}]}', sandbox=False, env={}, default_keys={},
                           base_timeouts=Timeouts())
    assert not t.ok
    assert "secretvalue" not in json.dumps(t.audit)
    r = t.route("/v1/messages", "claude-cli/2")
    assert r.upstream is None and r.refusal == "upstreams_file_invalid"


def test_status_never_shows_a_key():
    t = _table()
    text = json.dumps(t.status())
    for secret in list(ENV.values()) + list(DEFAULT_KEYS.values()):
        assert secret not in text
    rows = {u["id"]: u for u in t.status()["upstreams"]}
    assert rows["openai"] == {"id": "openai", "host": "api.openai.com", "family": "openai_responses", "enabled": True,
                              "refusal": None, "key_configured": True, "account_backend": False}
    assert rows["chatgpt"]["enabled"] is False
    assert "sk-" not in repr(t.rows["openai"])


def test_sandbox_allows_loopback_http_only():
    doc = {"upstreams": [{"id": "a", "base": "http://127.0.0.1:8790", "family": "anthropic", "default_for": ["anthropic"]}]}
    assert not _table(doc).ok
    t = _table(doc, sandbox=True)
    assert t.ok and t.rows["a"].scheme == "http" and t.rows["a"].host == "127.0.0.1:8790"


def test_path_family_matches_the_core():
    for p, f in [("/v1/messages", "anthropic"), ("/v1/responses", "openai_responses"),
                 ("/v1/chat/completions", "openai_chat"), ("/v1/models", None)]:
        assert ur.path_family(p) == f


def test_credential_mismatch_is_the_core_rule():
    assert ur.credential_mismatch("openai_responses", "Bearer sk-ant-api03-x")
    assert ur.credential_mismatch("anthropic", "Bearer sk-proj-abc")
    assert not ur.credential_mismatch("anthropic", "sk-ant-api03-x")
    assert not ur.credential_mismatch("anthropic", "Bearer eyJhbGciOi.x.y")
