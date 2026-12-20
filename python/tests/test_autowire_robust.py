"""autowire robustness that needs no server: the outage policy default, reload and double import, clients that exist before
the import line, a missing optional framework. (Streaming, async, threads, processes and a real outage are in
test_autowire_robust_pg.py.)"""
import importlib
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from context_compiler import autowire as aw

PYDIR = str(Path(__file__).resolve().parents[1])


class _Rt:
    """The least a runtime has to be for `wrap` and `patch_constructors`: it answers proxy_urls() and can be weakly referenced."""

    def __init__(self, proxies=None):
        self._proxies = proxies

    def proxy_urls(self):
        return self._proxies


@pytest.fixture(autouse=True)
def _clean():
    aw.reset()
    yield
    aw.reset()


@pytest.mark.parametrize("url,env,want", [
    ("http://127.0.0.1:8741", {}, "allow"), ("http://localhost:8741", {}, "allow"), ("http://[::1]:8741", {}, "allow"),
    ("https://cc.example.com", {}, "block"), ("http://10.0.0.5:8741", {}, "block"), ("http://127.evil.com", {}, "block"),
    ("http://127.0.0.1:8741", {"CC_AUTOWIRE_ON_OUTAGE": "block"}, "block"),
    ("https://cc.example.com", {"CC_AUTOWIRE_ON_OUTAGE": "ALLOW"}, "allow"),
    ("http://127.0.0.1:8741", {"CC_AUTOWIRE_ON_OUTAGE": "auto"}, "allow"),
])
def test_the_outage_default_is_allow_for_a_loopback_control_plane_and_block_for_any_other(url, env, want):
    mode, warning = aw.outage_policy(env, url)
    assert mode == want and warning is None


def test_a_typo_in_the_outage_switch_uses_the_default_and_says_so():
    mode, warning = aw.outage_policy({"CC_AUTOWIRE_ON_OUTAGE": "alow"}, "https://cc.example.com")
    assert mode == "block" and "alow" in warning and "allow or block" in warning  # never silently opens the guarantee
    assert aw.outage_policy({"CC_AUTOWIRE_ON_OUTAGE": "alow"}, "http://127.0.0.1:1")[0] == "allow"


def test_reloading_the_module_keeps_the_first_result_instead_of_wiring_twice(tmp_path):
    first = aw.autowire(environ={}, env_file=str(tmp_path / "none.env"))
    reloaded = importlib.reload(sys.modules["context_compiler.autowire"])
    assert reloaded.status() is first  # a notebook cell or a dev server reload does not make a second runtime
    assert reloaded.autowire(environ={}) is first


def test_importing_twice_and_calling_the_package_attribute_is_one_wiring(tmp_path):
    code = ("import context_compiler.autowire as a; import context_compiler.autowire as b; import context_compiler as c;"
            "r1 = a.status(); r2 = c.autowire(); r3 = b.autowire(); print(r1 is r2 is r3, a is b)")
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": PYDIR, "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
           "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=tmp_path, env=env, timeout=120)
    assert p.returncode == 0, p.stderr
    assert p.stdout.split() == ["True", "True"] and p.stderr.count("[context-compiler]") == 1  # one warning, one wiring


def test_a_missing_optional_framework_is_not_an_error_and_a_named_one_says_what_to_install():
    from context_compiler import embedded_auto
    found = embedded_auto.installed()
    assert set(found) >= {"langchain", "crewai", "autogen", "llamaindex", "claude-agent"}  # every framework is asked, none imported
    missing = next(n for n, v in found.items() if not v["installed"]) if any(not v["installed"] for v in found.values()) else None
    if missing:
        with pytest.raises(ModuleNotFoundError, match="pip install"):
            embedded_auto.auto_instrument(missing, rt=SimpleNamespace())


def test_clients_built_before_the_import_line_are_governed_in_place():
    anthropic = pytest.importorskip("anthropic")
    openai = pytest.importorskip("openai")
    from context_compiler import embedded_clients as ec
    early_a = anthropic.Anthropic(api_key="sk-ant-x", base_url="http://127.0.0.1:9")
    early_o = openai.OpenAI(api_key="sk-x", base_url="http://127.0.0.1:9/v1")
    early_async = anthropic.AsyncAnthropic(api_key="sk-ant-x", base_url="http://127.0.0.1:9")
    rt = _Rt()
    assert ec.governed_by(early_a) is None
    ec.patch_constructors(rt)
    try:
        assert ec.adopt_existing(rt) >= 3
        for c in (early_a, early_o, early_async):
            assert ec.governed_by(c) is rt
        assert ec.adopt_existing(rt) == 0  # nothing left to adopt: idempotent
        late = anthropic.Anthropic(api_key="sk-ant-x", base_url="http://127.0.0.1:9")
        assert ec.governed_by(late) is rt  # and the constructor patch still covers new ones
    finally:
        ec.unpatch_constructors()


def test_adoption_leaves_a_client_it_cannot_govern_alone_and_never_raises():
    anthropic = pytest.importorskip("anthropic")
    from context_compiler import embedded_clients as ec
    client = anthropic.Anthropic(api_key="sk-ant-x", base_url="http://127.0.0.1:9")
    rt = _Rt(["http://127.0.0.1:9"])  # the client points at the install's proxy
    ec.patch_constructors(rt)
    try:
        ec.adopt_existing(rt)
        assert ec.governed_by(client) is None  # embedded_behind_proxy: it is the proxy's, not embedded's
    finally:
        ec.unpatch_constructors()


# ---- F3: an unsupported framework must never leave the application half-patched --------------------------------

class _Err(Exception):
    def __init__(self, status):
        self.status = status


class _FakeRt(_Rt):
    def application_config(self):
        raise _Err(404)

    def propose_application(self, name):
        return {"name": name, "state": "pending"}


def _pretend_old_langchain(monkeypatch):
    from context_compiler import embedded_auto, embedded_frameworks as fw, embedded_langchain
    real = embedded_auto.installed
    monkeypatch.setattr(embedded_auto, "installed", lambda framework=None: {
        **real(framework), "langchain": {"installed": True, "pip": "pip install langchain"}})
    # a fake old langchain: the structural assumption the middleware needs is not there
    monkeypatch.setattr(embedded_langchain, "MIDDLEWARE_REQUIRES", ["no_such_old_langchain_mod:AgentMiddleware.before_agent"])
    monkeypatch.setitem(fw._VERSIONS, "langchain", "0.3.23")
    return embedded_auto


def test_an_unsupported_framework_is_skipped_by_name_and_the_provider_clients_stay_governed(monkeypatch):
    anthropic = pytest.importorskip("anthropic")
    from context_compiler import embedded_clients as ec
    ea = _pretend_old_langchain(monkeypatch)
    rt = _FakeRt()
    try:
        auto = ea.auto_instrument(rt=rt, environ={"CC_APPLICATION_DISCOVERY": "off"})
        assert "langchain.instrument_exec" not in auto.hooks and "clients.patch_constructors" in auto.hooks
        text = auto.skipped["langchain"]
        assert "langchain" in text and "0.3.23" in text and ">=1.4.4" in text  # framework, installed, needed
        assert ec.governed_by(anthropic.Anthropic(api_key="sk-ant-x", base_url="http://127.0.0.1:9")) is rt
    finally:
        ea.reset()


def test_a_failure_part_way_undoes_every_patch_so_a_plain_client_is_neither_governed_nor_refused(monkeypatch):
    anthropic = pytest.importorskip("anthropic")
    from context_compiler import embedded_clients as ec, embedded_egress
    ea = _pretend_old_langchain(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("tripwire exploded")
    monkeypatch.setattr(embedded_egress, "install", boom)  # fails AFTER the constructors were patched
    rt = _FakeRt()
    with pytest.raises(RuntimeError, match="tripwire exploded"):
        ea.auto_instrument(rt=rt, environ={"CC_APPLICATION_DISCOVERY": "off"})
    client = anthropic.Anthropic(api_key="sk-ant-x", base_url="http://127.0.0.1:9")
    assert ec.governed_by(client) is None  # constructors restored


def test_autowire_that_fails_leaves_the_application_unchanged(monkeypatch, tmp_path, capsys):
    anthropic = pytest.importorskip("anthropic")
    from context_compiler import embedded_clients as ec, embedded_auto
    called = []
    monkeypatch.setattr(embedded_auto, "auto_instrument", lambda *a, **k: (ec.patch_constructors(_FakeRt()), 1 / 0)[1])
    monkeypatch.setattr("context_compiler.embedded.Runtime.from_env", classmethod(lambda cls, env: _FakeRt()))
    monkeypatch.setattr(_FakeRt, "set_outage_policy", lambda self, m: called.append(m), raising=False)
    monkeypatch.setattr(_FakeRt, "close", lambda self: None, raising=False)
    res = aw.autowire(environ={"CC_URL": "http://127.0.0.1:9", "CC_TOKEN": "t"}, env_file=str(tmp_path / "none.env"))
    assert not res.active and res.reason == "setup_failed"
    assert ec.governed_by(anthropic.Anthropic(api_key="sk-ant-x", base_url="http://127.0.0.1:9")) is None


def test_a_wrong_workspace_shows_the_servers_reason_and_what_to_do():
    from context_compiler.embedded_control import ControlError
    code, text = aw._status_reason(ControlError("workspace_not_found", 400))
    assert code == "control_plane_error" and "400" in text and "workspace_not_found" in text and "cc init" in text
    assert "http_" not in aw._status_reason(ControlError("http_418", 418))[1]
