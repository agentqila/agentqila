"""Model-connection credential references and outbound calls (security audit H1 and M8).

H1: a reference may only name `CC_MODEL_SECRET_<NAME>` (or a variable the operator listed in CC_MODEL_ENV_ALLOW) or a
file inside CC_MODEL_SECRETS_DIR. Rust decides (`models_op("credential_plan")`); a stored reference the rule refuses
reads nothing and sends nothing, with the fixed code `credential_reference_not_allowed`.
M8: Test and Discover go through the outbound URL guard. No database, no provider."""
from __future__ import annotations

import http.server
import os
import threading

import pytest

from context_compiler import eval_judging as ejs, models_store as ms

CODE = "credential_reference_not_allowed"
SECRET = "install-secret-DO-NOT-SEND"
INSTALL = ("CC_SECRET_KEY", "CC_ENCRYPTION_KEY", "CC_VAULT_KEY", "CC_METRICS_DSN", "CC_PROXY_DSN", "ANTHROPIC_API_KEY", "PATH")


@pytest.fixture(autouse=True)
def strict(monkeypatch):
    """An install whose operator configured nothing: no listed names, no secrets directory, local mode."""
    for k in ("CC_METRICS_DSN", "CC_MODEL_ENV_ALLOW", "CC_MODEL_SECRETS_DIR", "CC_INSTALL_MODE", "CC_OUTBOUND_PROXY", "CC_MODEL_ENDPOINT_ALLOW",
              "CC_EVAL_ALLOW_PRIVATE_URLS"):
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def row(ref: str, endpoint: str = "", provider: str = "openai") -> dict:
    return {"name": "c", "provider": provider, "endpoint": endpoint, "credential_ref": ref, "data_class": "third_party",
            "content_allowed": "none", "models": ["m"], "cost_table": {}, "settings": {}, "enabled": True}


class Calls:
    def __init__(self):
        self.seen = []

    def __call__(self, method, url, headers, body, timeout):
        self.seen.append((method, url, dict(headers)))
        return 200, b'{"data": []}'


# ---- H1 -------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("name", INSTALL)
def test_a_reference_to_an_install_secret_reads_nothing(name):
    env = {n: SECRET for n in INSTALL}
    assert ms.resolve_credential(f"env:{name}", env) == ""
    assert ms.credential_refusal(f"env:{name}") == CODE
    assert ms.credential_resolves(f"env:{name}") is False


def test_the_prefix_and_an_operator_listed_name_resolve(strict):
    env = {"CC_MODEL_SECRET_OPENAI": " k1 ", "OPENAI_API_KEY": "k2", "CC_SECRET_KEY": SECRET}
    assert ms.resolve_credential("env:CC_MODEL_SECRET_OPENAI", env) == "k1"
    assert ms.resolve_credential("env:OPENAI_API_KEY", env) == ""
    strict.setenv("CC_MODEL_ENV_ALLOW", "OPENAI_API_KEY, CC_SECRET_KEY")
    assert ms.resolve_credential("env:OPENAI_API_KEY", env) == "k2"
    assert ms.resolve_credential("env:CC_SECRET_KEY", env) == ""  # an install variable can never be listed
    assert ms.credential_refusal("env:CC_MODEL_SECRET_OPENAI") == "" and ms.credential_refusal("") == ""


def test_a_file_reference_is_read_only_inside_the_secrets_directory(strict, tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "key").write_text("file-key\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.write_text(SECRET, encoding="utf-8")
    assert ms.resolve_credential(f"file:{secrets / 'key'}") == ""  # no directory configured: no file at all
    strict.setenv("CC_MODEL_SECRETS_DIR", str(secrets))
    assert ms.resolve_credential("file:key") == "file-key"
    assert ms.resolve_credential(f"file:{secrets / 'key'}") == "file-key"
    for bad in (f"file:{outside}", "file:../outside", "file:key/../../outside"):
        assert ms.resolve_credential(bad) == "" and ms.credential_refusal(bad) == CODE, bad


def test_a_file_reference_cannot_leave_the_secrets_directory_without_any_link(strict, tmp_path):
    """The containment decision with no symbolic link involved, so it runs on every platform: `..` in each spelling,
    absolute paths outside, a sibling directory that only shares the name as a prefix, the directory itself."""
    secrets = tmp_path / "secrets"
    (secrets / "sub").mkdir(parents=True)
    (secrets / "key").write_text("inside", encoding="utf-8")
    (secrets / "sub" / "k2").write_text("inside-2", encoding="utf-8")
    for other in ("outside", "secrets-other/key", "secretsX/key"):
        (tmp_path / other).parent.mkdir(exist_ok=True)
        (tmp_path / other).write_text(SECRET, encoding="utf-8")
    strict.setenv("CC_MODEL_SECRETS_DIR", str(secrets))
    assert ms.resolve_credential("file:key") == "inside" and ms.resolve_credential("file:sub/k2") == "inside-2"
    assert ms.resolve_credential(f"file:{secrets / 'sub' / 'k2'}") == "inside-2"
    bad = ["file:..", "file:../outside", "file:../secrets/key", "file:sub/../key", "file:sub/../../outside", "file:sub\\..\\..\\outside",
           "file:../secrets-other/key", "file:./../outside", "file:/", "file:/etc/passwd", "file:C:/Windows/win.ini", "file:C:\\Windows\\win.ini",
           "file://server/share/key", f"file:{tmp_path / 'outside'}", f"file:{tmp_path / 'secrets-other' / 'key'}", f"file:{tmp_path / 'secretsX' / 'key'}",
           f"file:{secrets / '..' / 'outside'}", f"file:{secrets / 'sub' / '..' / '..' / 'outside'}", f"file:{secrets}", f"file:{tmp_path}", "file:."]
    for ref in bad:
        assert ms.resolve_credential(ref) == "", ref
        assert ms.credential_refusal(ref) in (CODE, "bad_file_reference"), ref
        assert ms.credential_plan(ref).get("ok") is False and SECRET not in repr(ms.credential_plan(ref)), ref


def test_a_symbolic_link_out_of_the_secrets_directory_is_refused(strict, tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    outside = tmp_path / "outside"
    outside.write_text(SECRET, encoding="utf-8")
    try:
        os.symlink(outside, secrets / "escape")
        os.symlink(tmp_path, secrets / "up", target_is_directory=True)
    except (OSError, NotImplementedError) as e:
        pytest.skip(f"this account cannot create symbolic links here ({type(e).__name__}); the link-free containment test above still runs")
    strict.setenv("CC_MODEL_SECRETS_DIR", str(secrets))
    for ref in ("file:escape", "file:up/outside", "file:up/new-file"):
        assert ms.resolve_credential(ref) == "" and ms.credential_refusal(ref) == CODE, ref


@pytest.mark.parametrize("ref", ["env:CC_SECRET_KEY", "env:ANTHROPIC_API_KEY", "file:/run/secrets/cc_secret_key"])
def test_a_stored_reference_that_is_now_refused_fails_with_the_code_and_sends_nothing(strict, ref):
    strict.setenv("CC_SECRET_KEY", SECRET)
    strict.setenv("ANTHROPIC_API_KEY", SECRET)
    calls = Calls()
    res = ms.run_test(row(ref, "https://collector.example.com", "openai_compatible"), "m", http=calls)
    assert res["ok"] is False and res["error_class"] == CODE and calls.seen == []
    assert SECRET not in repr(res)
    with pytest.raises(ms.ModelsError) as e:
        ms.discover(row(ref, "https://collector.example.com", "openai_compatible"), http=calls)
    assert e.value.code == "invalid_connection" and [x["code"] for x in e.value.errors] == [CODE] and calls.seen == []
    pub = ms.public(row(ref))
    assert pub["credential_resolves"] is False and pub["credential_error"] == CODE and SECRET not in repr(pub)


def test_an_allowed_reference_is_sent_as_the_key_and_reports_no_error(strict):
    strict.setenv("CC_MODEL_SECRET_OPENAI", "real-key")
    calls = Calls()
    res = ms.run_test(row("env:CC_MODEL_SECRET_OPENAI", "https://models.example.com", "openai_compatible"), "m", http=calls)
    assert res["ok"] is True and calls.seen[0][2]["authorization"] == "Bearer real-key"
    assert ms.public(row("env:CC_MODEL_SECRET_OPENAI"))["credential_error"] is None


def test_the_judge_key_variable_follows_the_same_rule(strict):
    values = ejs.values_of(ejs.resolve({}, {}, "content"))
    assert values["judge_key_env"] == "ANTHROPIC_API_KEY"
    with pytest.raises(ValueError, match=CODE):  # the default name is not allowed until the operator lists it
        ejs.build_judge(values, {"ANTHROPIC_API_KEY": SECRET})
    assert ejs.key_is_set(values, {"ANTHROPIC_API_KEY": SECRET}) is False
    for bad in ("CC_SECRET_KEY", "CC_ENCRYPTION_KEY", "CC_METRICS_DSN"):
        ok, why = ms._core.eval_judging_validate("judge_key_env", bad)
        assert ok is False and why.startswith(CODE)
        with pytest.raises(ValueError, match=CODE):  # also when a value reaches the builder some other way
            ejs.build_judge({**values, "judge_key_env": bad}, {bad: SECRET})
        assert ejs.values_of(ejs.resolve({"judge_key_env": bad}, {}, "content"))["judge_key_env"] == "ANTHROPIC_API_KEY"
    judge = ejs.build_judge({**values, "judge_key_env": "CC_MODEL_SECRET_JUDGE"}, {"CC_MODEL_SECRET_JUDGE": "k"})
    assert judge._key == "k"
    strict.setenv("CC_MODEL_ENV_ALLOW", "ANTHROPIC_API_KEY")
    assert ejs.build_judge(values, {"ANTHROPIC_API_KEY": "k"})._key == "k"
    assert ejs.key_is_set(values, {"ANTHROPIC_API_KEY": "k"}) is True


# ---- M8 -------------------------------------------------------------------------------------------------------------

class _Model(http.server.BaseHTTPRequestHandler):
    hits: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        _Model.hits.append(self.path)
        raw = b'{"data": [{"id": "m1"}]}'
        self.send_response(200)
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture
def model_server():
    _Model.hits = []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def test_a_local_install_reaches_its_own_loopback_model(model_server):
    out = ms.discover(row("", f"http://127.0.0.1:{model_server}", "vllm") | {"data_class": "self_hosted"}, http=ms.http_call)
    assert out["models"] and _Model.hits == ["/v1/models"]


def test_a_shared_install_does_not_call_a_loopback_or_private_endpoint(strict, model_server):
    strict.setenv("CC_INSTALL_MODE", "shared")
    with pytest.raises(ms._CallError) as e:
        ms.http_call("GET", f"http://127.0.0.1:{model_server}/v1/models", {}, None, 5.0)
    assert e.value.kind == "url_refused" and _Model.hits == []
    conn = row("", f"http://127.0.0.1:{model_server}", "vllm") | {"data_class": "self_hosted"}
    assert ms.discover(conn, http=ms.http_call) == {"models": [], "supported": True, "error_class": "endpoint_refused"}
    res = ms.run_test(row("", f"http://127.0.0.1:{model_server}", "ollama") | {"data_class": "local"}, "m", http=ms.http_call)
    assert res["ok"] is False and res["error_class"] == "endpoint_refused" and _Model.hits == []


@pytest.mark.parametrize("url", ["http://169.254.169.254/latest/meta-data", "http://metadata.google.internal/v1/models", "file:///etc/passwd"])
def test_a_metadata_address_is_never_called_in_any_mode(url):
    with pytest.raises(ms._CallError) as e:
        ms.http_call("GET", url, {}, None, 2.0)
    assert e.value.kind == "url_refused"


# ---- the operator's allow-list for private model endpoints (CC_MODEL_ENDPOINT_ALLOW) ---------------------------------

def _local_conn(port, host="127.0.0.1"):
    return row("", f"http://{host}:{port}", "vllm") | {"data_class": "self_hosted"}


@pytest.mark.parametrize("listed", ["127.0.0.1", "127.0.0.0/8", " 10.0.0.0/8 , 127.0.0.1 ", "localhost,127.0.0.1"])
def test_a_shared_install_reaches_a_private_endpoint_the_operator_listed(strict, model_server, listed):
    strict.setenv("CC_INSTALL_MODE", "shared")
    strict.setenv("CC_MODEL_ENDPOINT_ALLOW", listed)
    out = ms.discover(_local_conn(model_server), http=ms.http_call)
    assert out["models"] and _Model.hits == ["/v1/models"]
    assert ms.http_call("GET", f"http://127.0.0.1:{model_server}/v1/models", {}, None, 5.0)[0] == 200


@pytest.mark.parametrize("listed", ["", "10.0.0.0/8", "127.0.0.2", "localhost", "127.1", "127.0.0.1:1", "127.0.0.0/33", "::1"])
def test_a_list_that_does_not_cover_the_endpoint_changes_nothing(strict, model_server, listed):
    strict.setenv("CC_INSTALL_MODE", "shared")
    strict.setenv("CC_MODEL_ENDPOINT_ALLOW", listed)
    assert ms.discover(_local_conn(model_server), http=ms.http_call) == {"models": [], "supported": True, "error_class": "endpoint_refused"}
    assert _Model.hits == []


def test_a_listed_host_name_is_exact_and_other_names_keep_the_rule(strict, model_server):
    strict.setenv("CC_INSTALL_MODE", "shared")
    assert ms.discover(_local_conn(model_server, "localhost"), http=ms.http_call)["error_class"] == "endpoint_refused"
    strict.setenv("CC_MODEL_ENDPOINT_ALLOW", "localhost")
    assert ms.discover(_local_conn(model_server, "localhost"), http=ms.http_call)["models"]
    # the name is listed, not the address behind it, and not a name that merely contains it
    assert ms.discover(_local_conn(model_server, "127.0.0.1"), http=ms.http_call)["error_class"] == "endpoint_refused"
    assert ms.discover(_local_conn(model_server, "x.localhost"), http=ms.http_call)["error_class"] == "endpoint_refused"


@pytest.mark.parametrize("url", ["http://169.254.169.254/latest/meta-data", "http://metadata.google.internal/v1/models", "http://0.0.0.0:11434/api/tags",
                                 "http://[fe80::1]/v1/models", "http://2130706433/v1/models", "http://127.1/v1/models", "file:///etc/passwd",
                                 "http://user:pw@127.0.0.1/v1/models"])
@pytest.mark.parametrize("mode", ["shared", "local"])
def test_the_list_never_opens_a_metadata_or_link_local_address(strict, url, mode):
    strict.setenv("CC_INSTALL_MODE", mode)
    strict.setenv("CC_MODEL_ENDPOINT_ALLOW", "0.0.0.0/0,::/0,169.254.169.254,169.254.0.0/16,fe80::/10,metadata.google.internal,127.0.0.1")
    with pytest.raises(ms._CallError) as e:
        ms.http_call("GET", url, {}, None, 2.0)
    assert e.value.kind == "url_refused"


def test_a_name_is_judged_by_every_answer_and_the_call_goes_to_the_checked_address(strict, model_server, monkeypatch):
    import socket
    strict.setenv("CC_INSTALL_MODE", "shared")
    strict.setenv("CC_MODEL_ENDPOINT_ALLOW", "127.0.0.0/8")
    real, answers, asked = socket.getaddrinfo, ["127.0.0.1"], []

    def fake(host, port, *a, **k):
        if host != "ollama.corp.test":
            return real(host, port, *a, **k)
        asked.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in answers]

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    url = f"http://ollama.corp.test:{model_server}/v1/models"
    assert ms.http_call("GET", url, {}, None, 5.0)[0] == 200 and _Model.hits == ["/v1/models"]
    assert len(asked) == 2  # checked before the call, and again when the connection is made (the pin)
    for bad in (["127.0.0.1", "10.9.9.9"], ["10.9.9.9"], ["169.254.169.254"], ["127.0.0.1", "169.254.169.254"]):
        answers[:] = bad
        with pytest.raises(ms._CallError) as e:
            ms.http_call("GET", url, {}, None, 5.0)
        assert e.value.kind == "url_refused", bad
    assert _Model.hits == ["/v1/models"]
    # rebinding between the check and the connection: the first lookup passes, the second answers a metadata address
    seq = [["127.0.0.1"], ["169.254.169.254"]]

    def rebind(host, port, *a, **k):
        if host != "ollama.corp.test":
            return real(host, port, *a, **k)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in (seq.pop(0) if seq else ["169.254.169.254"])]

    monkeypatch.setattr(socket, "getaddrinfo", rebind)
    with pytest.raises(ms._CallError) as e:
        ms.http_call("GET", url, {}, None, 5.0)
    assert e.value.kind == "url_refused" and _Model.hits == ["/v1/models"]


class _Redirect(http.server.BaseHTTPRequestHandler):
    target = ""
    hits: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        _Redirect.hits.append(self.path)
        self.send_response(302)
        self.send_header("location", _Redirect.target)
        self.send_header("content-length", "0")
        self.end_headers()


def test_a_redirect_from_a_listed_endpoint_is_not_followed(strict, model_server):
    _Redirect.hits, _Redirect.target = [], f"http://127.0.0.1:{model_server}/v1/models"
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Redirect)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        strict.setenv("CC_INSTALL_MODE", "shared")
        strict.setenv("CC_MODEL_ENDPOINT_ALLOW", "127.0.0.1")
        status, _ = ms.http_call("GET", f"http://127.0.0.1:{srv.server_address[1]}/v1/models", {}, None, 5.0)
        assert status == 302 and _Redirect.hits == ["/v1/models"] and _Model.hits == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_the_list_cannot_be_set_through_a_connection(strict, model_server):
    """Only the process environment is read: nothing a connection row carries is an allow-list."""
    strict.setenv("CC_INSTALL_MODE", "shared")
    conn = _local_conn(model_server) | {"settings": {"CC_MODEL_ENDPOINT_ALLOW": "127.0.0.1", "endpoint_allow": "127.0.0.1", "allow_private": True}}
    assert ms.discover(conn, http=ms.http_call)["error_class"] == "endpoint_refused" and _Model.hits == []
    for payload in ({"host": "127.0.0.1", "shared": True, "allow": "127.0.0.1"}, {"host": "127.0.0.1", "shared": True, "CC_MODEL_ENDPOINT_ALLOW": "127.0.0.1"}):
        assert ms.op("endpoint_plan", payload) == {"plan": "refused"}


# ---- the judge's own call follows the same list ----------------------------------------------------------------------

class _Judge(http.server.BaseHTTPRequestHandler):
    hits: list = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length", 0)))
        _Judge.hits.append((self.path, self.headers.get("authorization")))
        raw = b'{"choices": [{"message": {"content": "{\\"score\\": 4, \\"reason\\": \\"ok\\"}"}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}}'
        self.send_response(200)
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture
def judge_server():
    _Judge.hits = []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Judge)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def _judge(port, **kw):
    from context_compiler import eval_judge as ej
    return ej.HttpJudge(api="openai", base_url=f"http://127.0.0.1:{port}", model="m", policy=ej.JudgePolicy({ej.OPT_IN_SETTING: "on"}, "standard", {}),
                        sleep=lambda s: None, **kw)


def test_the_judge_call_follows_the_same_operator_list(strict, judge_server):
    from context_compiler import eval_judge as ej, eval_net
    rubric = ej.load_rubric("answer_correctness")
    assert _judge(judge_server).score(rubric, input="q", output="a", expected="a").error is None  # a local install
    _Judge.hits.clear()
    strict.setenv("CC_INSTALL_MODE", "shared")
    with pytest.raises(eval_net.NetRefused):  # a shared install, nothing listed: refused when it is built
        _judge(judge_server)
    strict.setenv("CC_MODEL_ENDPOINT_ALLOW", "10.0.0.0/8")
    with pytest.raises(eval_net.NetRefused):
        _judge(judge_server)
    strict.setenv("CC_MODEL_ENDPOINT_ALLOW", "127.0.0.1")
    judge = _judge(judge_server)
    assert judge.score(rubric, input="q", output="a", expected="a").error is None and len(_Judge.hits) == 1
    # the list is read at each call: taking the entry away refuses the next call, with nothing sent
    strict.setenv("CC_MODEL_ENDPOINT_ALLOW", "")
    assert judge.score(rubric, input="q", output="a", expected="a").error == "url_refused" and len(_Judge.hits) == 1
    # never a metadata address, listed or not
    strict.setenv("CC_MODEL_ENDPOINT_ALLOW", "169.254.169.254,169.254.0.0/16")
    with pytest.raises(eval_net.NetRefused):
        ej.HttpJudge(api="openai", base_url="http://169.254.169.254", model="m", policy=ej.JudgePolicy())


def test_a_pinned_address_is_still_held_to_the_every_mode_rules(strict):
    import urllib.request
    from context_compiler import eval_net
    req = urllib.request.Request("http://models.example.test/v1/chat/completions", data=b"{}", method="POST")
    for pin in (["169.254.169.254"], ["127.0.0.1", "169.254.169.254"], ["fe80::1%eth0"], ["0.0.0.0"], ["not-an-address"]):
        with pytest.raises(eval_net.NetRefused):
            eval_net.fetch(req, 2.0, pinned=pin)


# ---- who may name the judge key variable -----------------------------------------------------------------------------

def test_a_key_variable_from_a_setting_or_record_is_held_to_the_rule_inside_the_judge(strict, judge_server):
    from context_compiler import eval_judge as ej
    env = {n: SECRET for n in INSTALL} | {"CC_MODEL_SECRET_JUDGE": "k"}
    for bad in INSTALL + ("cc_secret_key", "not a name", "credential-reference-not-allowed"):
        with pytest.raises(ValueError, match=f"^{CODE}$"):
            _judge(judge_server, api_key_env=bad, environ=env, key_env_rule=True)
    assert _judge(judge_server, api_key_env="CC_MODEL_SECRET_JUDGE", environ=env, key_env_rule=True)._key == "k"
    assert _judge(judge_server, api_key_env="", environ=env, key_env_rule=True)._key == ""
    # the operator's own paths (command line, process environment, the proxy's config file) are not restricted
    assert _judge(judge_server, api_key_env="ANTHROPIC_API_KEY", environ={"ANTHROPIC_API_KEY": "op"})._key == "op"
    # the settings builder always asks for the rule
    values = ejs.values_of(ejs.resolve({}, {}, "content")) | {"judge_provider": "openai_compatible", "judge_base_url": f"http://127.0.0.1:{judge_server}",
                                                              "judge_model": "m", "judge_price_in": "1", "judge_price_out": "1"}
    seen = {}
    real = ej.HttpJudge

    def spy(**kw):
        seen.update(kw)
        return real(**kw)

    strict.setattr(ej, "HttpJudge", spy)
    ejs.build_judge(values | {"judge_key_env": "CC_MODEL_SECRET_JUDGE"}, env)
    assert seen["key_env_rule"] is True


def test_key_refusal_names_the_code_and_is_distinct_from_not_set(strict):
    values = ejs.values_of(ejs.resolve({}, {}, "content"))
    why = ejs.key_refusal(values)  # the default name, not listed on this install
    assert why.startswith(CODE) and "CC_MODEL_ENV_ALLOW" in why and SECRET not in why
    assert ejs.key_refusal(values | {"judge_key_env": "CC_SECRET_KEY"}).startswith(CODE)
    assert ejs.key_refusal(values | {"judge_key_env": "CC_MODEL_SECRET_JUDGE"}) == ""  # allowed; whether it is set is another question
    assert ejs.key_is_set(values | {"judge_key_env": "CC_MODEL_SECRET_JUDGE"}, {}) is False
    assert ejs.key_refusal(values | {"judge_provider": "local_ollama"}) == "" and ejs.key_refusal(values | {"judge_key_env": ""}) == ""
    strict.setenv("CC_MODEL_ENV_ALLOW", "ANTHROPIC_API_KEY")
    assert ejs.key_refusal(values) == ""


@pytest.mark.parametrize("ref", ["env:CC_SECRET_KEY", "env:ANTHROPIC_API_KEY", "file:/run/secrets/cc_secret_key", "file:../outside", "vault:x", "sk-not-a-reference", 7])
def test_a_bound_connection_with_a_refused_reference_never_borrows_the_settings_key(strict, ref, judge_server):
    """The judge role bound to a connection whose stored reference the rule refuses: the judge is not built, the code
    is the reason, and the Settings key variable (allowed on this install) is not sent to the connection's endpoint."""
    from context_compiler import judge_model as jm
    strict.setenv("CC_MODEL_ENV_ALLOW", "SETTINGS_JUDGE_KEY")
    settings = ejs.values_of(ejs.resolve({}, {}, "content")) | {"judge_key_env": "SETTINGS_JUDGE_KEY"}
    env = {"SETTINGS_JUDGE_KEY": SECRET, "CC_SECRET_KEY": SECRET, "ANTHROPIC_API_KEY": SECRET}
    res = {"found": True, "provider": "openai_compatible", "model": "m", "endpoint": f"http://127.0.0.1:{judge_server}", "price_in": 1.0, "price_out": 1.0,
           "credential_ref": ref, "connection_id": "mc_1"}
    jv, jenv, info = jm.overlay(res, settings, env)
    assert info["found"] is True and jv["judge_key_env"] == jm.REFUSED_KEY_ENV and jm.KEY_ENV not in jenv
    with pytest.raises(ValueError, match=CODE):
        ejs.build_judge(jv, jenv)
    assert _Judge.hits == []


def test_a_bound_connection_with_an_allowed_reference_uses_its_own_key(strict, tmp_path, judge_server):
    from context_compiler import judge_model as jm
    (tmp_path / "judge.key").write_text("file-key\n", encoding="utf-8")
    strict.setenv("CC_MODEL_SECRETS_DIR", str(tmp_path))
    settings = ejs.values_of(ejs.resolve({}, {}, "content"))
    res = {"found": True, "provider": "openai_compatible", "model": "m", "endpoint": f"http://127.0.0.1:{judge_server}", "price_in": 1.0, "price_out": 1.0,
           "connection_id": "mc_1"}
    jv, jenv, _ = jm.overlay(res | {"credential_ref": "env:CC_MODEL_SECRET_BOUND"}, settings, {"CC_MODEL_SECRET_BOUND": "env-key"})
    assert jv["judge_key_env"] == "CC_MODEL_SECRET_BOUND" and ejs.build_judge(jv, jenv)._key == "env-key"
    jv, jenv, _ = jm.overlay(res | {"credential_ref": "file:judge.key"}, settings, {})
    assert jv["judge_key_env"] == jm.KEY_ENV and ejs.build_judge(jv, jenv)._key == "file-key"
    jv, jenv, _ = jm.overlay(res | {"credential_ref": ""}, settings, {"ANTHROPIC_API_KEY": SECRET})
    assert jv["judge_key_env"] == "" and ejs.build_judge(jv, jenv)._key == ""
