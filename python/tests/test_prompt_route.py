"""A route row's `prompt` (Confident AI parity Task 9b): an upstream row opts every request routed to it in to a registry
prompt, with the `X-AQ-Prompt` grammar. Rust validates the row; the proxy treats it exactly like the header (same
resolver, same refusals); a request carrying both is 400 `prompt_conflict` unless they are equal."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from context_compiler import client_profiles
from context_compiler import prompt_gateway as pg
from context_compiler import upstream_routes as ur
from context_compiler.upstream_deadline import Timeouts

BASE = Timeouts(connect=5, header=30, idle=30, overall=300)


@pytest.fixture(autouse=True)
def _clean():
    client_profiles.reset()
    yield
    client_profiles.reset()


def _table(prompt):
    row = {"id": "anthropic", "base": "https://api.anthropic.com", "family": "anthropic", "default_for": ["anthropic"]}
    if prompt is not None:
        row["prompt"] = prompt
    return ur.Table.from_text(json.dumps({"upstreams": [row]}), sandbox=False, env={}, default_keys={}, base_timeouts=BASE)


def test_the_route_row_carries_its_prompt_from_the_core():
    t = _table("greeter@production")
    assert t.ok and t.rows["anthropic"].prompt == "greeter@production"
    assert t.route("/v1/messages", "").upstream.prompt == "greeter@production"
    assert _table(None).rows["anthropic"].prompt is None


@pytest.mark.parametrize("bad", ["greeter", "Greeter@x", "greeter:v0", 5])
def test_a_bad_route_prompt_refuses_the_table_with_a_content_free_code(bad):
    t = _table(bad)
    assert not t.ok
    assert t.status()["issues"] == ["bad_prompt"]
    assert "greeter" not in json.dumps(t.status())


def test_effective_headers_adds_the_route_prompt_or_keeps_the_header():
    h = [("X-Other", "1")]
    assert pg.effective_headers(h, None) is h
    assert pg.effective_headers(h, "") is h
    out = pg.effective_headers(h, "greeter@production")
    assert pg.parse(out)[0:2] == ("greeter", "greeter@production") and h == [("X-Other", "1")]
    both = [("x-aq-prompt", "greeter@production")]
    assert pg.effective_headers(both, "greeter@production") == both  # equal: fine
    vars_only = [("X-AQ-Prompt-Vars", '{"a": "b"}')]
    assert pg.parse(pg.effective_headers(vars_only, "greeter:v2"))[4] == {"a": "b"}


@pytest.mark.parametrize("header", ["greeter@staging", "greeter:v1", "other@production"])
def test_a_different_header_and_route_prompt_is_400_prompt_conflict(header):
    with pytest.raises(pg.PromptRefusal) as e:
        pg.effective_headers([("X-AQ-Prompt", header)], "greeter@production")
    assert (e.value.status, e.value.code) == (400, "prompt_conflict")
    assert header not in e.value.message and "production" not in e.value.message


def test_a_route_prompt_with_the_used_header_is_the_header_conflict_refusal():
    with pytest.raises(pg.PromptRefusal) as e:
        pg.parse_used(pg.effective_headers([("X-AQ-Prompt-Used", "greeter:v1")], "greeter@production"))
    assert e.value.code == "prompt_header_conflict"


# ------------------------------------------------------------------------------------------------ the proxy handler

_DEMO = Path(__file__).resolve().parent.parent.parent / "proxy"


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_prompt_route_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


class _Trace:
    def __init__(self):
        self.steps = []

    def step(self, name, status, msg, detail=None):
        self.steps.append((name, status, detail))


class _Fake:
    """A resolver that records the headers it was asked with."""

    def __init__(self, text="Be brief."):
        self.seen, self.text = [], text

    def resolve(self, ident, headers):
        self.seen.append(list(headers))
        name, selector, label, version, variables = pg.parse(headers)
        return pg.Resolved("asset_a", 3, label, "hash1", self.text)


def _handler(headers, route_prompt):
    sent = []
    h = SimpleNamespace(headers=SimpleNamespace(items=lambda: list(headers)), _cc_up=SimpleNamespace(prompt=route_prompt))
    h._send_refusal = lambda family, status, code, message=None, **kw: sent.append((status, code))
    h.sent = sent
    return h


def _apply(proxy, h, monkeypatch, fake, route_prompt):
    monkeypatch.setattr(proxy, "PROMPTS", fake)
    data = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    body = json.dumps(data).encode()
    return proxy.CCProxyHandler._apply_prompt(h, _Trace(), data, None, "/v1/messages", {"workspace": "w"}, body, route_prompt), data


def test_a_route_prompt_injects_without_any_header(proxy, monkeypatch):
    fake = _Fake()
    h = _handler([("X-Other", "1")], "greeter@production")
    body, data = _apply(proxy, h, monkeypatch, fake, "greeter@production")
    assert body is not None and json.loads(body)["system"] == "Be brief."
    assert h.sent == [] and pg.parse(fake.seen[0])[1] == "greeter@production"


def test_an_equal_header_and_route_prompt_inject_once(proxy, monkeypatch):
    fake = _Fake()
    h = _handler([("X-AQ-Prompt", "greeter@production")], "greeter@production")
    body, _ = _apply(proxy, h, monkeypatch, fake, "greeter@production")
    assert json.loads(body)["system"] == "Be brief." and h.sent == []


def test_a_conflicting_header_is_refused_and_nothing_resolves(proxy, monkeypatch):
    fake = _Fake()
    h = _handler([("X-AQ-Prompt", "greeter@staging")], "greeter@production")
    body, _ = _apply(proxy, h, monkeypatch, fake, "greeter@production")
    assert body is None and h.sent == [(400, "prompt_conflict")] and fake.seen == []


def test_a_route_prompt_gets_the_same_refusals_as_the_header(proxy, monkeypatch):
    h = _handler([], "greeter@production")
    body, _ = _apply(proxy, h, monkeypatch, None, "greeter@production")  # no registry: fail closed
    assert body is None and h.sent == [(503, "prompt_registry_unavailable")]
    h = _handler([], "greeter@production")
    proxy_path = "/v1/models"
    monkeypatch.setattr(proxy, "PROMPTS", _Fake())
    proxy.CCProxyHandler._apply_prompt(h, _Trace(), {}, None, proxy_path, {"workspace": "w"}, b"{}", "greeter@production")
    assert h.sent == [(400, "prompt_unsupported_route")]
