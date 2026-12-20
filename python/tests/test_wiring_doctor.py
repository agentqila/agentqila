"""Wiring checks of `cc doctor`: facts gathered with fakes, verdicts decided by the Rust core."""
import json
from pathlib import Path
from types import SimpleNamespace

from context_compiler import embedded_control as ctl
from context_compiler import wiring_doctor as wd

SECRET = "s3cr3t-value-xyz"
TOKEN = "ccwt_supersecrettoken"
PROXY = "http://127.0.0.1:8760"
DASH = "http://127.0.0.1:8741"


class FakeRt:
    def __init__(self, config=None, connect=None, closed=None):
        self.config, self.conn, self.closed = config, connect, closed if closed is not None else []

    def application_config(self, agent=None):
        if isinstance(self.config, Exception):
            raise self.config
        return {"version": 1}

    def connect(self, agent=None):
        if isinstance(self.conn, Exception):
            raise self.conn
        return {}

    def close(self):
        self.closed.append(True)


def http_ok(url, timeout=3.0):
    return 200


def http_down(url, timeout=3.0):
    raise OSError("refused")


def env_vars():
    return {"CC_URL": DASH, "CC_CLIENT_ID": "id1", "CC_CLIENT_SECRET": SECRET, "CC_WORKSPACE": "w1"}


def run_doctor(tmp_path, mode="embedded", environ=None, http=http_ok, rt=None, bundle=lambda r: True, as_json=False,
               claude=None, codex=None):
    lines = []
    args = SimpleNamespace(project_dir=str(tmp_path), mode=mode, json=as_json,
                           claude_settings=str(claude or tmp_path / "no-claude.json"),
                           codex_config=str(codex or tmp_path / "no-codex.toml"))
    code = wd.run(args, environ=environ if environ is not None else env_vars(), http=http,
                  runtime_factory=lambda e: rt, bundle_probe=bundle, out=lines.append)
    return code, "\n".join(lines)


def rows(text):
    return {r["id"]: r for r in json.loads(text)["rows"]}


def test_embedded_all_good(tmp_path):
    closed = []
    code, text = run_doctor(tmp_path, rt=FakeRt(closed=closed), as_json=True)
    assert code == 0
    r = rows(text)
    assert set(r) == {"env_present", "dashboard_reachable", "credential_valid", "application_bound", "bundle_fetched",
                      "event_accepted"}
    assert all(v["status"] == "ok" for v in r.values())
    assert closed == [True]


def test_no_env_fails_and_names_cc_init(tmp_path):
    code, text = run_doctor(tmp_path, environ={}, rt=FakeRt(), as_json=True)
    assert code == 2
    r = rows(text)
    assert r["env_present"]["status"] == "fail" and "cc init" in r["env_present"]["fix"]
    assert r["dashboard_reachable"]["status"] == "skip"


def test_dashboard_down_fix_names_dashboard(tmp_path):
    code, text = run_doctor(tmp_path, http=http_down, rt=FakeRt(), as_json=True)
    assert code == 2
    r = rows(text)
    assert r["dashboard_reachable"]["status"] == "fail" and "dashboard" in r["dashboard_reachable"]["fix"]
    assert r["credential_valid"]["status"] == "skip"


def test_credential_refused(tmp_path):
    rt = FakeRt(config=ctl.ControlError("unauthorized", 401))
    code, text = run_doctor(tmp_path, rt=rt, as_json=True)
    assert code == 2
    r = rows(text)
    assert r["credential_valid"]["status"] == "fail" and "credential" in r["credential_valid"]["fix"]
    assert r["bundle_fetched"]["status"] == "skip"


def test_no_application_is_a_warning(tmp_path):
    code, text = run_doctor(tmp_path, rt=FakeRt(config=ctl.ControlError("application_not_registered", 404)), as_json=True)
    assert code == 1
    r = rows(text)
    assert r["credential_valid"]["status"] == "ok" and r["application_bound"]["status"] == "warn"
    assert r["bundle_fetched"]["status"] == "ok"
    assert r["event_accepted"]["status"] == "skip"  # no heartbeat without an application


def test_bundle_failure_and_event_failure(tmp_path):
    def bad(rt):
        raise RuntimeError("policy_unavailable")
    code, text = run_doctor(tmp_path, rt=FakeRt(), bundle=bad, as_json=True)
    r = rows(text)
    assert code == 2 and r["bundle_fetched"]["status"] == "fail" and r["event_accepted"]["status"] == "skip"
    code, text = run_doctor(tmp_path, rt=FakeRt(connect=ctl.ControlError("forbidden", 403)), as_json=True)
    r = rows(text)
    assert code == 2 and r["event_accepted"]["status"] == "fail"


def test_env_from_dotenv_file(tmp_path):
    (tmp_path / ".env").write_text(
        f"CC_URL={DASH}\nCC_CLIENT_ID=id1\nCC_CLIENT_SECRET={SECRET}\nCC_WORKSPACE=w1\nOTHER=x\n", encoding="utf-8")
    code, text = run_doctor(tmp_path, environ={}, rt=FakeRt(), as_json=True)
    assert code == 0 and rows(text)["env_present"]["status"] == "ok"


def write_claude(path, base=PROXY, headers="X-CC-Token: " + TOKEN):
    path.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": base, "ANTHROPIC_CUSTOM_HEADERS": headers}}))
    return path


def test_proxy_mode_check_set_and_configured(tmp_path):
    claude = write_claude(tmp_path / "settings.json")
    codex = tmp_path / "config.toml"
    codex.write_text(f'model_provider = "agentqila"\n[x]\na = 1\n[model_providers.agentqila]\nbase_url = "{PROXY}/v1"\n'
                     f'wire_api = "responses"\nhttp_headers = {{ "X-CC-Token" = "{TOKEN}" }}\n')
    code, text = run_doctor(tmp_path, mode="proxy", environ={}, claude=claude, codex=codex, as_json=True)
    r = rows(text)
    assert set(r) == {"proxy_reachable", "claude_code_configured", "codex_configured", "proxy_token_valid",
                      "dashboard_reachable"}
    assert r["proxy_reachable"]["status"] == "ok"
    assert r["claude_code_configured"]["status"] == "ok" and r["codex_configured"]["status"] == "ok"
    assert r["proxy_token_valid"]["status"] == "skip"  # no token probe is injected here: skipped, not failed
    assert code == 0
    assert "env_present" not in r and "credential_valid" not in r


def test_proxy_down_and_misconfigured_clients(tmp_path):
    claude = write_claude(tmp_path / "settings.json", base="http://elsewhere:1")
    code, text = run_doctor(tmp_path, mode="proxy", http=http_down, claude=claude, as_json=True)
    r = rows(text)
    assert code == 2
    assert r["proxy_reachable"]["status"] == "fail" and "proxy" in r["proxy_reachable"]["fix"]
    assert r["claude_code_configured"]["status"] == "fail"
    assert r["codex_configured"]["status"] == "skip"  # no codex config: not installed, not a failure


def test_claude_requires_token_header(tmp_path):
    p = write_claude(tmp_path / "s.json", headers="")
    assert wd.claude_code_fact(p, PROXY) is False
    assert wd.claude_code_fact(write_claude(tmp_path / "t.json"), PROXY + "/") is True
    assert wd.claude_code_fact(tmp_path / "missing.json", PROXY) is None


def test_hybrid_has_both_sets(tmp_path):
    code, text = run_doctor(tmp_path, mode="hybrid", rt=FakeRt(), as_json=True)
    r = rows(text)
    assert {"env_present", "event_accepted", "proxy_reachable", "claude_code_configured"} <= set(r)


def test_mode_from_init_json_and_override(tmp_path):
    (tmp_path / ".cc").mkdir()
    (tmp_path / ".cc" / "init.json").write_text(json.dumps(
        {"mode": "proxy", "dashboard": DASH, "application": "a", "workspace": "w1", "proxy_url": PROXY}))
    lines = []
    args = {"project_dir": str(tmp_path), "json": True, "claude_settings": str(tmp_path / "c.json"),
            "codex_config": str(tmp_path / "x.toml")}
    wd.run(args, environ={}, http=http_ok, runtime_factory=lambda e: None, out=lines.append)
    assert json.loads(lines[0])["mode"] == "proxy"
    lines.clear()
    args["mode"] = "embedded"
    wd.run(args, environ={}, http=http_ok, runtime_factory=lambda e: None, out=lines.append)
    assert json.loads(lines[0])["mode"] == "embedded"


def test_secrets_never_in_output(tmp_path):
    claude = write_claude(tmp_path / "settings.json")
    for as_json in (False, True):
        for env, h in ((env_vars(), http_ok), ({}, http_down)):
            _, text = run_doctor(tmp_path, mode="hybrid", environ=env, http=h, rt=FakeRt(), claude=claude, as_json=as_json)
            assert SECRET not in text and TOKEN not in text
    _, text = run_doctor(tmp_path, mode="hybrid", rt=FakeRt(), claude=claude)
    assert "verdict:" in text and "OK" in text


def test_json_shape_and_bad_mode(tmp_path):
    _, text = run_doctor(tmp_path, rt=FakeRt(), as_json=True)
    d = json.loads(text)
    assert set(d) == {"mode", "verdict", "rows"} and set(d["rows"][0]) == {"id", "status", "fix"}
    code, _ = run_doctor(tmp_path, mode="bogus", rt=FakeRt())
    assert code == 2


# ---- proxy_token_valid: one GET to the proxy's /__cc_whoami with the token on record ----

def probe_of(status, body, seen=None):
    def probe(url, token):
        if seen is not None:
            seen.append((url, token))
        return status, body
    return probe


def run_with_probe(tmp_path, probe, **kw):
    claude = kw.pop("claude", None) or write_claude(tmp_path / "settings.json")
    lines = []
    args = SimpleNamespace(project_dir=str(tmp_path), mode="proxy", json=True, claude_settings=str(claude),
                           codex_config=str(tmp_path / "none.toml"))
    code = wd.run(args, environ={}, http=http_ok, runtime_factory=lambda e: None, bundle_probe=lambda r: True,
                  out=lines.append, token_probe=probe)
    return code, rows("\n".join(lines)), "\n".join(lines)


def test_a_token_the_proxy_accepts_is_ok_and_goes_only_to_the_proxy_whoami_route(tmp_path):
    seen = []
    code, r, text = run_with_probe(tmp_path, probe_of(200, {"valid": True, "workspace": "ws1"}, seen))
    assert r["proxy_token_valid"]["status"] == "ok" and code == 0
    assert seen == [(PROXY + "/__cc_whoami", TOKEN)]
    assert TOKEN not in text  # the token is probed, never printed


def test_a_token_the_proxy_refuses_fails_with_the_fix(tmp_path):
    code, r, _ = run_with_probe(tmp_path, probe_of(401, {"valid": False, "reason": "token_revoked"}))
    assert r["proxy_token_valid"]["status"] == "fail" and "cc init" in r["proxy_token_valid"]["fix"] and code == 2


def test_a_proxy_that_does_not_check_tokens_or_answers_oddly_is_skipped_not_failed(tmp_path):
    for status, body in ((200, {"valid": None, "mode": "local"}), (503, {"valid": None}), (404, {}), (200, {})):
        code, r, _ = run_with_probe(tmp_path, probe_of(status, body))
        assert r["proxy_token_valid"]["status"] == "skip" and code == 0

    def boom(url, token):
        raise OSError("refused")

    assert run_with_probe(tmp_path, boom)[1]["proxy_token_valid"]["status"] == "skip"


def test_no_token_on_record_is_not_probed(tmp_path):
    seen = []
    claude = tmp_path / "bare.json"
    claude.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": PROXY}}))
    _, r, _ = run_with_probe(tmp_path, probe_of(200, {"valid": True}, seen), claude=claude)
    assert seen == [] and r["proxy_token_valid"]["status"] == "skip"


def test_the_token_is_found_in_the_project_env_too(tmp_path):
    assert wd.proxy_token_of(tmp_path / "missing.json", {"CC_PROXY_TOKEN": "ccwt_fromenv"}) == "ccwt_fromenv"
    claude = write_claude(tmp_path / "s.json", headers="X-Team: a\nx-cc-token: ccwt_second")
    assert wd.proxy_token_of(claude, {}) == "ccwt_second"
