"""Gateway prompt resolution (Confident AI parity Task 9): the `X-AQ-Prompt` opt-in header, resolved by label or version
through the core (contract 8, `prompt_render`: the one policy engine's `read` decision on the prompt asset, then the
closed substitution), injected as a system-text prefix per client API shape, stamped on the trace as ids only, and
recorded on eval runs.

Three layers: the header grammar, injection and the resolver's cache and fail-closed paths (no database); the resolver
against a scratch Postgres with the real core (RBAC, other namespaces, unknown labels, revocation); and the proxy end
to end against a fake provider (Anthropic, OpenAI chat and Responses, streamed and not)."""
from __future__ import annotations

import http.client
import importlib.util
import json
import logging
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from context_compiler import catalog
from context_compiler import prompt_gateway as pg
from context_compiler import prompt_registry as pr

TEXT = "ZZ-RESOLVED-PROMPT-TEXT-ZZ You are the billing assistant."


def _hdr(**kv):
    return [(k.replace("_", "-"), v) for k, v in kv.items()]


# ---------------------------------------------------------------- the header grammar

@pytest.mark.parametrize("value", [
    "", " ", "greeter", "Greeter@production", "greeter@Production", "greeter@", "@production", "greeter@prod@x",
    "greeter:v0", "greeter:v01", "greeter:vx", "greeter:v1234567890", "greeter#3", "greeter@prod ", " greeter@prod",
    "greeter@prod\r\nX-Evil: 1", "greeter@prod\n", "gre\x00eter@prod", "gréeter@prod", "greeter@prōd",
    "../greeter@prod", "greeter/x@prod", "g" * 65 + "@prod", "greeter@" + "l" * 33, "x" * 4096,
    "greeter@prod;drop table cc_assets", "greeter@prod,other@prod",
])
def test_a_hostile_or_malformed_header_is_refused_400(value):
    with pytest.raises(pg.PromptRefusal) as e:
        pg.parse([("X-AQ-Prompt", value)])
    assert (e.value.status, e.value.code) == (400, "prompt_header_invalid")
    assert value.strip() == "" or value[:20] not in e.value.message  # never echoed


def test_a_repeated_header_is_refused_even_when_equal():
    with pytest.raises(pg.PromptRefusal) as e:
        pg.parse([("X-AQ-Prompt", "greeter@production"), ("x-aq-prompt", "greeter@production")])
    assert e.value.code == "prompt_header_invalid"


@pytest.mark.parametrize("value, want", [
    ("greeter@production", ("greeter", "greeter@production", "production", None)),
    ("greeter@staging", ("greeter", "greeter@staging", "staging", None)),
    ("billing-bot_2@latest", ("billing-bot_2", "billing-bot_2@latest", "latest", None)),
    ("greeter:v12", ("greeter", "greeter#12", None, 12)),
])
def test_the_header_grammar(value, want):
    name, selector, label, version, variables = pg.parse([("X-AQ-Prompt", value)])
    assert (name, selector, label, version) == want
    assert variables == {}


@pytest.mark.parametrize("raw", [
    "[]", "1", '"x"', "{bad", '{"a": 1, "a": 2}', '{"a": {"b": 1}}', '{"a": [1]}', '{"a": null}',
    "{" + ",".join(f'"k{i}": "{"v" * 200}"' for i in range(100)) + "}",  # over 16 KiB
    '{"a": "x"}\x00', '{"a": NaN}', '{"a": Infinity}', '{"a": -Infinity}', '{"a": 1e400}',
])
def test_hostile_variables_are_refused_400(raw):
    with pytest.raises(pg.PromptRefusal) as e:
        pg.parse([("X-AQ-Prompt", "greeter@production"), ("X-AQ-Prompt-Vars", raw)])
    assert (e.value.status, e.value.code) == (400, "prompt_variables_invalid")


def test_variables_without_a_prompt_header_are_refused():
    assert pg.requested([("X-AQ-Prompt-Vars", '{"a": "b"}')])
    with pytest.raises(pg.PromptRefusal) as e:
        pg.parse([("X-AQ-Prompt-Vars", '{"a": "b"}')])
    assert e.value.code == "prompt_header_invalid"


def test_requested_only_with_an_aq_prompt_header():
    assert pg.requested([("x-aq-prompt", "a@b")]) and pg.requested([("X-AQ-PROMPT", "a@b")])
    assert not pg.requested([("x-cc-workspace", "w"), ("x-aq-other", "z")])


# ---------------------------------------------------------------- injection per client API shape

def test_injection_anthropic_system_string_list_and_absent():
    d = {"system": "Be brief.", "messages": [{"role": "user", "content": "hi"}]}
    pg.inject(d, "anthropic", TEXT)
    assert d["system"] == TEXT + "\n\nBe brief." and d["messages"] == [{"role": "user", "content": "hi"}]
    d = {"system": [{"type": "text", "text": "Be brief.", "cache_control": {"type": "ephemeral"}}], "messages": []}
    pg.inject(d, "anthropic", TEXT)
    assert d["system"][0] == {"type": "text", "text": TEXT} and d["system"][1]["text"] == "Be brief."
    d = {"messages": []}
    pg.inject(d, "anthropic", TEXT)
    assert d["system"] == TEXT


def test_injection_openai_chat_prepends_one_system_message():
    d = {"messages": [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "hi"}]}
    pg.inject(d, "openai_chat", TEXT)
    assert d["messages"][0] == {"role": "system", "content": TEXT}
    assert d["messages"][1:] == [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "hi"}]


def test_injection_responses_prefixes_instructions():
    d = {"input": "hi", "instructions": "Be brief."}
    pg.inject(d, "openai_responses", TEXT)
    assert d["instructions"] == TEXT + "\n\nBe brief." and d["input"] == "hi"
    d = {"input": "hi"}
    pg.inject(d, "openai_responses", TEXT)
    assert d["instructions"] == TEXT


@pytest.mark.parametrize("data, family", [
    ({"system": 5, "messages": []}, "anthropic"), ({"messages": "x"}, "openai_chat"),
    ({"instructions": ["x"]}, "openai_responses"), ({"messages": []}, "gemini"), ([], "anthropic"),
])
def test_injection_refuses_shapes_it_cannot_place_text_in(data, family):
    with pytest.raises(pg.PromptRefusal) as e:
        pg.inject(data, family, TEXT)
    assert e.value.status == 400 and e.value.code in ("prompt_unsupported_route", "prompt_body_invalid")


# ---------------------------------------------------------------- the strict core probe

def test_core_supports_prompts_raises_under_strict_like_the_other_probes(monkeypatch):
    monkeypatch.setattr(catalog._core, "catalog_contracts", lambda: [1, 2, 3, 4, 5, 6, 7])
    monkeypatch.setenv("CC_CORE_STRICT", "1")
    with pytest.raises(ImportError, match="CC_CORE_STRICT"):
        catalog._prompt_handshake()
    monkeypatch.setenv("CC_CORE_STRICT", "0")
    assert catalog._prompt_handshake() is False


# ---------------------------------------------------------------- the resolver: cache, revocation, fail closed

class _Pool:
    def __init__(self, rows, fail=False):
        self.rows, self.fail, self.queries = rows, fail, 0

    def connection(self, timeout=None):
        pool = self

        class _C:
            def __enter__(self):
                if pool.fail:
                    raise OSError("db down: postgresql://u:secret@h/db")
                return self

            def __exit__(self, *a):
                return False

            def execute(self, q, args=()):
                pool.queries += 1
                return SimpleNamespace(fetchall=lambda: list(pool.rows))

            def rollback(self):
                pass
        return _C()


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


IDENT = {"workspace": "ws_fin", "principal": "user_alice", "role": "viewer", "chain": ["user_alice"],
         "unattributed": False}


def _fake_core(monkeypatch, allowed, error=None):
    calls = []

    def ask(snap, op, chain, workspace, asset, state, **fields):
        calls.append((op, workspace, asset, fields.get("selector"), fields.get("vars")))
        if not allowed["v"]:
            return {"ok": True, "allowed": False, "reason": "no_grant"}
        if error:
            return {"ok": False, "error": error, "detail": "x"}
        return {"ok": True, "allowed": True, "version": {"number": 3, "id": "h" * 64}, "text": TEXT}
    monkeypatch.setattr(pg.pr, "ask", ask)
    return calls


def test_the_state_is_cached_the_decision_is_not(monkeypatch):
    allowed = {"v": True}
    calls = _fake_core(monkeypatch, allowed)
    pool, clock = _Pool([("asset_p1", {"kind": "prompt"})]), _Clock()
    gw = pg.PromptGateway(pool, lambda: "snap", lambda ident: ["chain"], clock=clock)
    h = [("X-AQ-Prompt", "greeter@production")]
    r = gw.resolve(IDENT, h)
    assert (r.prompt_id, r.version, r.label, r.hash, r.text) == ("asset_p1", 3, "production", "h" * 64, TEXT)
    assert r.stamp() == {"prompt_id": "asset_p1", "prompt_version": 3, "prompt_label": "production",
                         "prompt_hash": "h" * 64}
    gw.resolve(IDENT, h)
    assert pool.queries == 1, "a second request inside the freshness bound reads no row"
    assert len(calls) == 2, "the policy decision is made on every request"
    allowed["v"] = False  # a revoked reader: refused at once, the cached state does not keep the access
    with pytest.raises(pg.PromptRefusal) as e:
        gw.resolve(IDENT, h)
    assert (e.value.status, e.value.code) == (404, "prompt_not_found")
    allowed["v"] = True
    clock.t += pg.CACHE_TTL_S + 0.01  # a moved label is seen within the bound
    gw.resolve(IDENT, h)
    assert pool.queries == 2
    gw.invalidate()
    gw.resolve(IDENT, h)
    assert pool.queries == 3
    assert pg.CACHE_TTL_S <= 5.0


def test_the_cache_key_is_the_workspace_and_the_name(monkeypatch):
    _fake_core(monkeypatch, {"v": True})
    pool = _Pool([("asset_p1", {})])
    gw = pg.PromptGateway(pool, lambda: "snap", lambda ident: ["c"], clock=_Clock())
    gw.resolve(IDENT, [("X-AQ-Prompt", "greeter@production")])
    gw.resolve({**IDENT, "workspace": "ws_other"}, [("X-AQ-Prompt", "greeter@production")])
    assert pool.queries == 2


@pytest.mark.parametrize("what", ["core", "db", "snapshot", "chain", "engine"])
def test_an_unavailable_core_or_registry_fails_closed_503(monkeypatch, what, caplog):
    _fake_core(monkeypatch, {"v": True}, error="engine_error" if what == "engine" else None)
    if what == "core":
        monkeypatch.setattr(catalog, "core_supports_prompts", lambda: False)
    pool = _Pool([("asset_p1", {})], fail=what == "db")

    def snap():
        if what == "snapshot":
            raise RuntimeError("snapshot down")
        return "snap"

    def chain(ident):
        if what == "chain":
            raise RuntimeError("facts down")
        return ["c"]
    gw = pg.PromptGateway(pool, snap, chain, clock=_Clock())
    caplog.set_level(logging.DEBUG)
    with pytest.raises(pg.PromptRefusal) as e:
        gw.resolve(IDENT, [("X-AQ-Prompt", "greeter@production")])
    assert (e.value.status, e.value.code) == (503, "prompt_registry_unavailable")
    assert "secret" not in caplog.text and "secret" not in e.value.message


def test_an_identity_without_a_workspace_is_refused(monkeypatch):
    _fake_core(monkeypatch, {"v": True})
    gw = pg.PromptGateway(_Pool([]), lambda: "s", lambda i: ["c"], clock=_Clock())
    for ident in (None, {**IDENT, "workspace": ""}, {**IDENT, "unattributed": True}):
        with pytest.raises(pg.PromptRefusal) as e:
            gw.resolve(ident, [("X-AQ-Prompt", "greeter@production")])
        assert (e.value.status, e.value.code) == (401, "prompt_identity_required")


@pytest.mark.parametrize("code, status, out", [
    ("unknown_label", 400, "prompt_label_unknown"), ("unknown_version", 400, "prompt_version_unknown"),
    ("missing_var", 400, "prompt_variables_invalid"), ("unknown_var", 400, "prompt_variables_invalid"),
    ("render_too_large", 413, "prompt_too_large"), ("corrupt_state", 503, "prompt_registry_unavailable"),
])
def test_core_errors_map_to_stable_codes(monkeypatch, code, status, out):
    _fake_core(monkeypatch, {"v": True}, error=code)
    gw = pg.PromptGateway(_Pool([("asset_p1", {})]), lambda: "s", lambda i: ["c"], clock=_Clock())
    with pytest.raises(pg.PromptRefusal) as e:
        gw.resolve(IDENT, [("X-AQ-Prompt", "greeter@nope")])
    assert (e.value.status, e.value.code) == (status, out)
    if code == "unknown_label":
        assert "nope" in e.value.message


def test_two_readable_prompts_of_one_name_are_ambiguous_but_a_forbidden_one_does_not_count(monkeypatch):
    seen = []

    def ask(snap, op, chain, workspace, asset, state, **f):
        seen.append(asset)
        if asset == "asset_hidden":
            return {"ok": True, "allowed": False, "reason": "no_grant"}
        return {"ok": True, "allowed": True, "version": {"number": 1, "id": "h"}, "text": "t"}
    monkeypatch.setattr(pg.pr, "ask", ask)
    gw = pg.PromptGateway(_Pool([("asset_a", {}), ("asset_hidden", {})]), lambda: "s", lambda i: ["c"], clock=_Clock())
    assert gw.resolve(IDENT, [("X-AQ-Prompt", "greeter@production")]).prompt_id == "asset_a"
    gw = pg.PromptGateway(_Pool([("asset_a", {}), ("asset_b", {})]), lambda: "s", lambda i: ["c"], clock=_Clock())
    with pytest.raises(pg.PromptRefusal) as e:
        gw.resolve(IDENT, [("X-AQ-Prompt", "greeter@production")])
    assert (e.value.status, e.value.code) == (400, "prompt_ambiguous")


# ---------------------------------------------------------------- reference mode and X-AQ-Prompt-Used (Task 8b)

def test_the_used_header_grammar_is_strict_and_never_echoed():
    assert pg.requested([("x-aq-prompt-used", "ref:v1")]) and pg.record_only([("X-AQ-Prompt-Used", "ref:v1")])
    assert pg.parse_used([("X-AQ-Prompt-Used", "ref:v12")]) == ("ref", "ref#12", 12)
    for bad in ("ref@production", "ref:v0", "ref:v01", "Ref:v1", "ref:v1 ", "ref:v1\r\nX: y", "réf:v1", "ref:v" + "9" * 10,
                "ref:v1,ref:v2", ""):
        with pytest.raises(pg.PromptRefusal) as e:
            pg.parse_used([("X-AQ-Prompt-Used", bad)])
        assert e.value.code == "prompt_header_invalid" and (not bad or bad not in e.value.message)
    with pytest.raises(pg.PromptRefusal) as e:
        pg.parse_used([("X-AQ-Prompt-Used", "ref:v1"), ("x-aq-prompt-used", "ref:v2")])
    assert e.value.code == "prompt_header_invalid"
    for other in (("X-AQ-Prompt", "ref:v1"), ("X-AQ-Prompt-Vars", "{}")):
        with pytest.raises(pg.PromptRefusal) as e:
            pg.parse_used([("X-AQ-Prompt-Used", "ref:v1"), other])
        assert (e.value.status, e.value.code) == (400, "prompt_header_conflict")


def test_record_only_uses_the_read_decision_and_never_returns_text(monkeypatch):
    calls = []

    def ask(snap, op, chain, workspace, asset, state, **fields):
        calls.append((op, fields))
        return {"ok": True, "allowed": True, "version": {"number": 2, "id": "h" * 64, "template": TEXT}, "text": TEXT}
    monkeypatch.setattr(pg.pr, "ask", ask)
    gw = pg.PromptGateway(_Pool([("asset_p1", {"mode": "reference"})]), lambda: "s", lambda i: ["c"], clock=_Clock())
    r = gw.resolve(IDENT, [("X-AQ-Prompt-Used", "greeter:v2")])
    assert calls == [("prompt_resolve", {"selector": "greeter#2"})]
    assert r.text is None and TEXT not in repr(r) and TEXT not in json.dumps(r.stamp())
    assert r.stamp() == {"prompt_id": "asset_p1", "prompt_version": 2, "prompt_label": None, "prompt_hash": "h" * 64,
                         "prompt_mode": "reference", "prompt_recorded": True}


def test_injecting_a_reference_prompt_is_409(monkeypatch):
    _fake_core(monkeypatch, {"v": True}, error="reference_mode")
    gw = pg.PromptGateway(_Pool([("asset_p1", {})]), lambda: "s", lambda i: ["c"], clock=_Clock())
    with pytest.raises(pg.PromptRefusal) as e:
        gw.resolve(IDENT, [("X-AQ-Prompt", "greeter@production")])
    assert (e.value.status, e.value.code) == (409, "prompt_reference_mode")
    assert "X-AQ-Prompt-Used" in e.value.message


# ---------------------------------------------------------------- against the real core on a scratch database

try:
    from _scratch_pg import POSTGRES_DSN
except Exception:  # noqa: BLE001
    POSTGRES_DSN = ""
needs_pg = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")


@pytest.fixture
def real(request):
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    pytest.importorskip("fastapi")
    w = request.getfixturevalue("w")
    import psycopg
    from test_prompt_registry_pg import _call, _make, _version
    _make(w)
    assert _version(w, template="Billing for {{customer}}: " + TEXT).status_code == 200
    assert _call(w, "admin", "PUT", f"/api/prompts/greeter/labels/production?namespace={w.pay}",
                 {"version": 1, "base": 0}).status_code == 200

    class Pool:
        def connection(self, timeout=None):
            return psycopg.connect(w.dsn)

    from context_compiler import workspace_store
    from context_compiler.tool_access_api import _ToolSnapshotCache
    snaps = _ToolSnapshotCache("shared")

    def snapshot():
        with psycopg.connect(w.dsn) as c:
            return snaps.get(c)[0]

    def chain(ident):
        with psycopg.connect(w.dsn) as c:
            f = workspace_store.principal_facts(c, ident["principal"])
        return [catalog.principal2(ident["principal"], ident["role"], f["kind"], f["groups"], f["grants"],
                                   f["memberships"])]

    def ident(who, ws=None):
        return {"workspace": ws or w.ws, "principal": w.users[who].name, "role": "viewer",
                "chain": [w.users[who].name], "unattributed": False}
    return SimpleNamespace(w=w, gw=pg.PromptGateway(Pool(), snapshot, chain), ident=ident)


from test_prompt_registry_pg import w  # noqa: E402,F401 - the scratch-database fixture


@needs_pg
def test_a_reader_resolves_by_label_and_the_core_renders_the_variables(real):
    r = real.gw.resolve(real.ident("alice"), [("X-AQ-Prompt", "greeter@production"),
                                              ("X-AQ-Prompt-Vars", '{"customer": "ACME {{x}}"}')])
    assert r.text == "Billing for ACME {{x}}: " + TEXT  # closed substitution: a value is never re-scanned
    assert (r.version, r.label) == (1, "production") and len(r.hash) == 64
    r = real.gw.resolve(real.ident("alice"), [("X-AQ-Prompt", "greeter:v1"), ("X-AQ-Prompt-Vars", '{"customer": "B"}')])
    assert (r.version, r.label) == (1, None)


@needs_pg
def test_prompt_header_other_namespace_404_no_template(real):
    """The brief named 403; the dispatch ruling is 404 for missing and forbidden alike, so existence never leaks."""
    bodies = []
    for who, ws, value in (("eve", real.w.ws2, "greeter@production"), ("carol", None, "greeter@production"),
                           ("bob", None, "greeter@production"), ("alice", None, "no-such-prompt@production")):
        with pytest.raises(pg.PromptRefusal) as e:
            real.gw.resolve(real.ident(who, ws), [("X-AQ-Prompt", value), ("X-AQ-Prompt-Vars", '{"customer": "x"}')])
        assert (e.value.status, e.value.code) == (404, "prompt_not_found"), who
        assert TEXT not in e.value.message and "Billing" not in e.value.message
        bodies.append(e.value.message)
    assert len(set(bodies)) == 1, "a forbidden prompt and a missing one answer the same"


@needs_pg
def test_unknown_label_400_names_label(real):
    with pytest.raises(pg.PromptRefusal) as e:
        real.gw.resolve(real.ident("alice"), [("X-AQ-Prompt", "greeter@staging")])
    assert (e.value.status, e.value.code) == (400, "prompt_label_unknown")
    assert "staging" in e.value.message and TEXT not in e.value.message


@needs_pg
def test_a_revoked_reader_loses_access_at_the_next_request(real):
    import psycopg
    from context_compiler import catalog_store
    h = [("X-AQ-Prompt", "greeter@production"), ("X-AQ-Prompt-Vars", '{"customer": "x"}')]
    assert real.gw.resolve(real.ident("alice"), h).prompt_id
    with psycopg.connect(real.w.dsn) as c:
        catalog_store.set_grant(c, real.w.users["alice"].name, real.w.pay, "browse", "setup")
        c.commit()
    with pytest.raises(pg.PromptRefusal) as e:  # the state is still cached; the decision is not
        real.gw.resolve(real.ident("alice"), h)
    assert e.value.code == "prompt_not_found"


# ---------------------------------------------------------------- the proxy, end to end against a fake provider

_DEMO = Path(__file__).resolve().parent.parent.parent / "proxy"


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_prompt_gateway_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


def _sse(events):
    return "".join((f"event: {e}\n" if e else "") + f"data: {d if isinstance(d, str) else json.dumps(d)}\n\n"
                   for e, d in events).encode()


ANTHROPIC = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
             "content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn",
             "usage": {"input_tokens": 12, "output_tokens": 5}}
ANTHROPIC_SSE = _sse([
    ("message_start", {"type": "message_start", "message": {**ANTHROPIC, "content": [], "usage": {"input_tokens": 12, "output_tokens": 1}}}),
    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Done."}}),
    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}}),
    ("message_stop", {"type": "message_stop"})])
CHAT = {"id": "c1", "object": "chat.completion", "model": "gpt-5", "created": 1,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "Done."}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}}
CHAT_SSE = _sse([(None, {"id": "c1", "object": "chat.completion.chunk", "model": "gpt-5", "created": 1,
                         "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Done."}, "finish_reason": None}]}),
                 (None, {"id": "c1", "object": "chat.completion.chunk", "model": "gpt-5", "created": 1,
                         "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                         "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}}),
                 (None, "[DONE]")])
RESP = {"id": "resp_1", "object": "response", "status": "completed", "model": "gpt-5",
        "output": [{"type": "message", "id": "m1", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": "Done.", "annotations": []}]}],
        "usage": {"input_tokens": 12, "output_tokens": 5, "total_tokens": 17}}
RESP_SSE = _sse([("response.created", {"type": "response.created", "response": {**RESP, "status": "in_progress", "output": []}}),
                 ("response.output_text.delta", {"type": "response.output_text.delta", "item_id": "m1", "output_index": 0,
                                                 "content_index": 0, "delta": "Done."}),
                 ("response.completed", {"type": "response.completed", "response": RESP})])


class _Up(BaseHTTPRequestHandler):
    seen = []
    raw = []  # (method, path, header pairs in order, body bytes) of every request

    def _plain(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(n) if n else b""
        _Up.raw.append((self.command, self.path, list(self.headers.items()), body))
        out = b'{"object": "list", "data": []}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    do_GET = _plain
    do_DELETE = _plain

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        _Up.raw.append(("POST", self.path, list(self.headers.items()), raw))
        _Up.seen.append((self.path, dict(self.headers.items()), json.loads(raw)))
        stream = bool(json.loads(raw).get("stream"))
        if "/chat/completions" in self.path:
            out, sse = CHAT, CHAT_SSE
        elif "/responses" in self.path:
            out, sse = RESP, RESP_SSE
        else:
            out, sse = ANTHROPIC, ANTHROPIC_SSE
        body = sse if stream else json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class _Sink:
    def __init__(self):
        self.rows = []

    def emit_trace_steps(self, rows):
        self.rows.extend(rows)

    def emit_run(self, d):
        pass


class FakeGateway:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def resolve(self, ident, headers):
        self.calls.append((dict(ident or {}), list(headers)))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


RESOLVED = pg.Resolved("asset_p1", 3, "production", "a" * 64, TEXT)


@pytest.fixture
def live(proxy, monkeypatch):
    from context_compiler import ContextInterceptor
    from context_compiler.metrics.memory import InMemorySink
    from context_compiler.trace import TraceWriter
    up = ThreadingHTTPServer(("localhost", 0), _Up)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    cc = ContextInterceptor(level="O2", safety=True, compression_dict="english", dedup=True, guardrails=True,
                            redact_pii=True, on_secrets="block", agent_id="claude-code", metrics_sink=InMemorySink(),
                            context_window=0)
    sink = _Sink()
    ident = {"org": "o", "workspace": "ws_fin", "principal": "user_alice", "role": "viewer", "credential_id": "c",
             "chain": ["user_alice"], "unattributed": False, "project": None, "conversation": ""}
    monkeypatch.setattr(proxy, "cc", cc)
    monkeypatch.setattr(proxy, "tracker", proxy.RunTracker(cc))
    monkeypatch.setattr(proxy, "ANTHROPIC_API", "%s:%d" % up.server_address[:2])
    monkeypatch.setattr(proxy, "UPSTREAM_SCHEME", "http")
    monkeypatch.setattr(proxy, "trace_writer", TraceWriter(sink))
    monkeypatch.setattr(proxy, "pg_sink", None)
    monkeypatch.setattr(proxy, "cbe", None)
    monkeypatch.setattr(proxy, "VAULT_ENABLED", False)
    monkeypatch.setattr(proxy, "TRACE_ENABLED", True)
    monkeypatch.setattr(proxy, "PROVIDER_KEYS", {"anthropic": "sk-ant-test", "openai": "sk-test"})
    monkeypatch.setattr(proxy.CCProxyHandler, "_identify", lambda self, trace, path: (dict(ident), None))
    monkeypatch.setattr(proxy.CCProxyHandler, "_run_in_workspace", lambda self, *a, **k: True)
    srv = ThreadingHTTPServer(("localhost", 0), proxy.CCProxyHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _Up.seen.clear()
    _Up.raw.clear()
    yield SimpleNamespace(proxy=proxy, addr=srv.server_address[:2], sink=sink, mp=monkeypatch)
    srv.shutdown()
    up.shutdown()


SHAPES = {
    "anthropic": ("/v1/messages", {"model": "claude-opus-5-5", "max_tokens": 64, "system": "Be brief.",
                                   "messages": [{"role": "user", "content": "say pong please"}]}),
    "openai_chat": ("/v1/chat/completions", {"model": "gpt-5", "messages": [
        {"role": "system", "content": "Be brief."}, {"role": "user", "content": "say pong please"}]}),
    "openai_responses": ("/v1/responses", {"model": "gpt-5", "instructions": "Be brief.", "input": "say pong please"}),
}


def _post(addr, path, payload, headers=()):
    hdr = {"Content-Type": "application/json", "anthropic-version": "2023-06-01",
           "User-Agent": "claude-cli/2.1.291 (external, cli)", "Authorization": "Bearer sk-test"}
    c = http.client.HTTPConnection(*addr, timeout=30)
    try:
        c.putrequest("POST", path)
        body = json.dumps(payload).encode()
        for k, v in list(hdr.items()) + list(headers):
            c.putheader(k, v)
        c.putheader("Content-Length", str(len(body)))
        c.endheaders(body)
        r = c.getresponse()
        return r.status, r.read()
    finally:
        c.close()


def _system_text(shape, body):
    if shape == "anthropic":
        s = body.get("system")
        return s if isinstance(s, str) else "\n\n".join(b.get("text", "") for b in s or [])
    if shape == "openai_chat":
        return "\n\n".join(m["content"] for m in body["messages"] if m["role"] in ("system", "developer"))
    return body.get("instructions") or ""


def _wait(pred, timeout=8.0):
    end = time.monotonic() + timeout
    while not pred() and time.monotonic() < end:
        time.sleep(0.02)
    return pred()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("shape", list(SHAPES))
def test_prompt_header_injects_system_template_and_stamps_trace(live, shape, stream, caplog):
    fake = FakeGateway(RESOLVED)
    live.mp.setattr(live.proxy, "PROMPTS", fake)
    path, payload = SHAPES[shape]
    caplog.set_level(logging.DEBUG)
    status, out = _post(live.addr, path, {**payload, "stream": stream},
                        [("X-AQ-Prompt", "greeter@production"), ("X-AQ-Prompt-Vars", '{"customer": "ACME"}')])
    assert status == 200, out
    assert len(_Up.seen) == 1
    _, headers, body = _Up.seen[0]
    assert not [k for k in headers if k.lower().startswith("x-aq-")], "the opt-in headers are never forwarded"
    sysx = _system_text(shape, body)
    assert sysx.startswith(TEXT), sysx  # the fixed place: the system text's prefix
    assert "Be brief." in sysx, "the client's own system text is kept after it"
    assert fake.calls and fake.calls[0][0]["workspace"] == "ws_fin"  # the authenticated workspace, never a header
    assert _wait(lambda: any(r["component"] == "prompt" for r in live.sink.rows)), [r["component"] for r in live.sink.rows]
    step = next(r for r in live.sink.rows if r["component"] == "prompt")
    detail = json.loads(step["detail"]) if isinstance(step["detail"], str) else step["detail"]
    assert {k: detail[k] for k in ("prompt_id", "prompt_version", "prompt_label", "prompt_hash")} == RESOLVED.stamp()
    every = json.dumps(live.sink.rows, default=str)
    assert TEXT not in every, "prompt text is never in the trace"
    assert TEXT not in caplog.text, "prompt text is never logged"


@pytest.mark.parametrize("shape", list(SHAPES))
def test_without_the_header_nothing_changes(live, shape):
    fake = FakeGateway(RESOLVED)
    live.mp.setattr(live.proxy, "PROMPTS", fake)
    path, payload = SHAPES[shape]
    status, _ = _post(live.addr, path, payload)
    assert status == 200
    assert fake.calls == []
    assert TEXT not in json.dumps(_Up.seen[0][2])
    time.sleep(0.3)
    assert not any(r["component"] == "prompt" for r in live.sink.rows)


@pytest.mark.parametrize("refusal", [
    pg.PromptRefusal(404, "prompt_not_found", "no such prompt"),
    pg.PromptRefusal(400, "prompt_label_unknown", "unknown label 'staging'"),
    pg.PromptRefusal(503, "prompt_registry_unavailable", "prompt registry unavailable"),
    pg.PromptRefusal(400, "prompt_header_invalid", "X-AQ-Prompt must be name@label or name:vN"),
])
@pytest.mark.parametrize("shape", list(SHAPES))
def test_a_refused_prompt_is_answered_with_its_code_and_nothing_is_forwarded(live, shape, refusal):
    live.mp.setattr(live.proxy, "PROMPTS", FakeGateway(refusal))
    path, payload = SHAPES[shape]
    status, out = _post(live.addr, path, payload, [("X-AQ-Prompt", "greeter@production")])
    assert status == refusal.status, out
    err = json.loads(out)["error"]
    assert err["code"] == refusal.code
    assert TEXT not in out.decode()
    assert _Up.seen == [], "a request that opted in is never sent on without its prompt"


def test_an_opt_in_with_no_registry_fails_closed_503(live):
    live.mp.setattr(live.proxy, "PROMPTS", None)
    path, payload = SHAPES["anthropic"]
    status, out = _post(live.addr, path, payload, [("X-AQ-Prompt", "greeter@production")])
    assert status == 503 and json.loads(out)["error"]["code"] == "prompt_registry_unavailable"
    assert _Up.seen == []
    status, _ = _post(live.addr, path, payload)  # a request that does not opt in is unaffected
    assert status == 200 and len(_Up.seen) == 1


def test_the_prompt_counts_toward_the_request_and_is_compressed_as_system_text(live):
    """The resolved text is part of the body the size, budget and compression steps see (never a tool output)."""
    live.mp.setattr(live.proxy, "PROMPTS", FakeGateway(RESOLVED))
    path, payload = SHAPES["anthropic"]
    status, _ = _post(live.addr, path, payload, [("X-AQ-Prompt", "greeter@production")])
    assert status == 200
    assert _wait(lambda: any(r["component"] == "usage_record" for r in live.sink.rows) or len(live.sink.rows) > 3)
    assert TEXT in _system_text("anthropic", _Up.seen[0][2])


@pytest.mark.parametrize("shape", list(SHAPES))
def test_x_aq_prompt_used_records_without_changing_the_body(live, shape):
    """Task 8b: the app sends its own text and records the version; the forwarded body is the client's, unchanged."""
    recorded = pg.Resolved("asset_p1", 4, None, "h" * 64, None, "reference")
    fake = FakeGateway(recorded)
    live.mp.setattr(live.proxy, "PROMPTS", fake)
    path, payload = SHAPES[shape]
    status, out = _post(live.addr, path, payload, [("X-AQ-Prompt-Used", "greeter:v4")])
    assert status == 200, out
    _, headers, body = _Up.seen[0]
    assert body == json.loads(json.dumps(payload)), "nothing is injected"
    assert not [k for k in headers if k.lower().startswith("x-aq-")]
    assert _wait(lambda: any(r["component"] == "prompt" for r in live.sink.rows))
    step = next(r for r in live.sink.rows if r["component"] == "prompt")
    detail = json.loads(step["detail"]) if isinstance(step["detail"], str) else step["detail"]
    assert detail["prompt_recorded"] is True and detail["prompt_hash"] == "h" * 64 and detail["prompt_version"] == 4


def test_x_aq_prompt_used_for_an_unreadable_prompt_is_404_records_nothing_and_sends_nothing(live):
    live.mp.setattr(live.proxy, "PROMPTS", FakeGateway(pg.PromptRefusal(404, "prompt_not_found", "no such prompt")))
    path, payload = SHAPES["anthropic"]
    status, out = _post(live.addr, path, payload, [("X-AQ-Prompt-Used", "greeter:v4")])
    assert status == 404 and json.loads(out)["error"]["code"] == "prompt_not_found"
    assert _Up.seen == []
    time.sleep(0.3)
    steps = [r for r in live.sink.rows if r["component"] == "prompt"]
    assert all("prompt_recorded" not in json.dumps(r.get("detail"), default=str) for r in steps)


@pytest.mark.parametrize("headers", [[("X-AQ-Prompt-Used", "greeter@production")],
                                     [("X-AQ-Prompt-Used", "greeter:v1"), ("X-AQ-Prompt-Used", "greeter:v2")]])
def test_x_aq_prompt_used_with_a_label_or_twice_is_400_through_the_proxy(live, headers):
    live.mp.setattr(live.proxy, "PROMPTS", pg.PromptGateway(_Pool([]), lambda: "s", lambda i: ["c"], clock=_Clock()))
    path, payload = SHAPES["anthropic"]
    status, out = _post(live.addr, path, payload, headers)
    assert status == 400 and json.loads(out)["error"]["code"] == "prompt_header_invalid"
    assert _Up.seen == []


def test_x_aq_prompt_on_a_reference_prompt_is_409_and_not_sent(live):
    live.mp.setattr(live.proxy, "PROMPTS", FakeGateway(pg.PromptRefusal(409, "prompt_reference_mode", "reference mode")))
    path, payload = SHAPES["anthropic"]
    status, out = _post(live.addr, path, payload, [("X-AQ-Prompt", "greeter@production")])
    assert status == 409 and json.loads(out)["error"]["code"] == "prompt_reference_mode"
    assert _Up.seen == []


def test_the_aq_headers_are_stripped_by_the_upstream_header_builder(proxy):
    out = proxy._upstream_headers([("X-AQ-Prompt", "a@b"), ("x-aq-prompt-vars", "{}"), ("X-Other", "1")], 0, "h")
    assert "X-Other" in out and not [k for k in out if k.lower().startswith("x-aq-")]
    from context_compiler import identity
    assert not [k for k in identity.strip_cc_credentials([("X-AQ-Prompt", "a@b")])]


# ---------------------------------------------------------------- eval runs and the gate

def test_eval_run_records_prompt_version():
    from context_compiler import eval_gate, eval_runner as er
    meta = er.prompt_meta({"prompt_id": "asset_p1", "prompt_version": 3, "prompt_label": "production",
                           "prompt_hash": "a" * 64, "template": TEXT, "text": TEXT})
    assert meta == {"prompt_id": "asset_p1", "prompt_version": 3, "prompt_label": "production", "prompt_hash": "a" * 64}
    for bad in ({"prompt_version": "3"}, {"prompt_version": -1}, {"prompt_id": "x" * 300}, "x", None):
        assert er.prompt_meta(bad) in (None, {}) or "prompt_version" not in (er.prompt_meta(bad) or {})
    cfg = er.EvalConfig(dataset=None, target=None, prompt=meta)
    assert er.target_config_of(cfg)["prompt"] == meta
    rec = {"run_id": "r1", "target_config": {"prompt": meta}}
    info = eval_gate._run_info(rec)
    assert info["prompt_version"] == "asset_p1 v3 (production)"
    res = {"baseline": {**eval_gate._run_info({"run_id": "b"}), "prompt_version": "asset_p1 v2 (production)"},
           "candidate": info, "policy": {"min_items": 1, "effect_size": 0.1, "alpha": 0.05}, "verdict": "pass",
           "exit_code": 0, "metrics": [], "reasons": [],
           "method": {"test": "t", "interval": "i", "correction": "c", "seed": 1}}
    md = eval_gate.markdown(res)
    assert "asset_p1 v2 (production)" in md and "asset_p1 v3 (production)" in md and TEXT not in md


def test_the_trace_view_shows_the_prompt_ids_only():
    from context_compiler import eval_trace_view as tv
    e = {"kind": "request", "request_id": "r1", "name": "x", "time": "2026-12-14T00:00:00Z",
         "prompt": {"prompt_id": "asset_p1", "prompt_version": 3, "prompt_label": "production",
                    "prompt_hash": "a" * 64, "text": TEXT}}
    span = tv._span(e, {"turn_seq": 1}, None, "llm")
    assert span["prompt"] == {"prompt_id": "asset_p1", "prompt_version": 3, "prompt_label": "production",
                              "prompt_hash": "a" * 64}
    assert tv._span({**e, "prompt": None}, {"turn_seq": 1}, None, "llm")["prompt"] is None


# ---------------------------------------------------------------- fix round 1

def _req(addr, method, path, headers=(), body=None):
    c = http.client.HTTPConnection(*addr, timeout=30)
    try:
        c.putrequest(method, path)
        for k, v in [("User-Agent", "claude-cli/2.1.291 (external, cli)"), ("Authorization", "Bearer sk-test"),
                     *headers]:
            c.putheader(k, v)
        c.putheader("Content-Length", str(len(body or b"")))
        c.endheaders(body or b"")
        r = c.getresponse()
        return r.status, r.read()
    finally:
        c.close()


AQ = [("X-AQ-Prompt", "greeter@production"), ("x-aq-prompt-vars", '{"customer": "PERSONAL DATA"}'),
      ("X-Aq-Other", "1")]


@pytest.mark.parametrize("method, path", [("GET", "/v1/models"), ("GET", "/v1/files/file_1"),
                                          ("DELETE", "/v1/files/file_1"), ("GET", "/v1/responses/resp_1")])
def test_x_aq_headers_never_reach_the_upstream_on_get_and_delete(live, method, path):
    live.mp.setattr(live.proxy, "PROMPTS", FakeGateway(RESOLVED))
    status, out = _req(live.addr, method, path, AQ)
    sent = [r for r in _Up.raw if r[0] == method]
    assert sent, (status, out)
    names = [k.lower() for k, _ in sent[0][2]]
    assert not [n for n in names if n.startswith("x-aq-")], names
    assert b"PERSONAL DATA" not in repr(sent[0][2]).encode()


#: Functions of cc_proxy.py that copy the client's header pairs only to READ them (never to forward them).
READ_ONLY_HEADER_SITES = frozenset({"_handle_whoami"})
#: Calls that take the client's headers and filter them for forwarding themselves.
FORWARD_FILTERS = frozenset({"_forwardable", "_upstream_headers"})


def forwarding_violations(src: str) -> list:
    """(function, line) of every place that builds header pairs from `self.headers` (a dict or pair comprehension, or
    dict()/list()/tuple() of it) without going through `_forwardable` / `_upstream_headers`, outside the read-only
    allow-list. Plain `for` loops and single-header reads (`.get`, a values-only comprehension) are reads."""
    import ast
    tree = ast.parse(src)
    parent = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[child] = node

    def reads_headers(node):
        return any(isinstance(n, ast.Attribute) and n.attr == "headers" and isinstance(n.value, ast.Name)
                   and n.value.id == "self" for n in ast.walk(node))

    def callee(call):
        f = call.func
        return f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")

    def enclosing(node):
        fn, filtered = None, False
        while node in parent:
            node = parent[node]
            if isinstance(node, ast.Call) and callee(node) in FORWARD_FILTERS:
                filtered = True
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn is None:
                fn = node.name
        return fn, filtered

    def via_filter(expr):
        return isinstance(expr, ast.Call) and callee(expr) in FORWARD_FILTERS

    out = []
    for node in ast.walk(tree):
        builds = False
        if isinstance(node, ast.DictComp) and any(reads_headers(g.iter) and not via_filter(g.iter)
                                                  for g in node.generators):
            builds = True
        elif isinstance(node, (ast.ListComp, ast.GeneratorExp, ast.SetComp)) and isinstance(node.elt, ast.Tuple) \
                and any(reads_headers(g.iter) and not via_filter(g.iter) for g in node.generators):
            builds = True
        elif isinstance(node, ast.Call) and callee(node) in ("dict", "list", "tuple") and node.args \
                and reads_headers(node.args[0]) and not via_filter(node.args[0]):
            builds = True
        if builds:
            fn, filtered = enclosing(node)
            if not filtered and fn not in READ_ONLY_HEADER_SITES:
                out.append((fn, node.lineno))
    return out


def test_every_forwarding_header_builder_uses_the_one_filter():
    """A forwarding path that builds upstream headers from the client's must go through `_forwardable` (which drops
    X-AQ-*, the scope headers and Host): an AST scan of cc_proxy.py finds every site that copies `self.headers`."""
    src = (_DEMO / "cc_proxy.py").read_text(encoding="utf-8")
    assert "def _forwardable(" in src
    assert forwarding_violations(src) == []


def test_the_scan_catches_a_hand_written_header_copy():
    bad = """
class H:
    def do_PATCH(self):
        headers = {k: v for k, v in self.headers.items() if k.lower() != "host"}
        pairs = [(k, v) for k, v in self.headers.items()]
        again = dict(self.headers.items())
        conn.request("PATCH", "/", headers=headers)
"""
    assert [line for _, line in forwarding_violations(bad)] == [4, 5, 6]
    good = """
class H:
    def do_PATCH(self):
        headers = {k: v for k, v in _forwardable(self.headers.items())}
        origin = [v for k, v in self.headers.items() if k.lower() == "origin"]
        for k, v in self.headers.items():
            pass
"""
    assert forwarding_violations(good) == []


@pytest.mark.parametrize("name", ["X-AQ-Prompt", "X-AQ-Prompt-Used", "x_aq_prompt", "X_Aq-Prompt-Vars", " x-aq-prompt", "x-aq-prompt ",
                                  "\tX-AQ_other", "Host", "x-cc-project"])
def test_forwardable_drops_every_spelling_of_an_aq_header(proxy, name):
    assert proxy._forwardable([(name, "v"), ("X-Keep", "1")]) == [("X-Keep", "1")]


GOLDEN_SHAPES = [(s, st) for s in SHAPES for st in (False, True)]


class _Spy:
    def __init__(self):
        self.calls = 0

    def resolve(self, *a, **k):
        self.calls += 1
        raise AssertionError("resolve called without the header")

    def invalidate(self):
        self.calls += 1


@pytest.mark.parametrize("shape, stream", GOLDEN_SHAPES)
def test_without_the_header_the_forwarded_bytes_are_identical_with_or_without_the_feature(live, shape, stream,
                                                                                        monkeypatch):
    """Proves that the prompt feature does nothing without the header: the same request is sent with the registry
    absent (PROMPTS None) and present (a spy), through the same forwarding code, and the upstream receives identical
    bytes and headers, with no registry, cache or core call. It does not compare with bytes from before the feature
    existed (the shared forwarding code, e.g. the header filter, is the same on both sides)."""
    path, payload = SHAPES[shape]
    body = {**payload, "stream": stream}
    hdr = [("X-Client-Thing", "1")]
    live.mp.setattr(live.proxy, "PROMPTS", None)
    assert _post(live.addr, path, body, hdr)[0] == 200
    golden = _Up.raw[-1]
    spy, counted = _Spy(), {"core": 0, "ask": 0}
    live.mp.setattr(live.proxy, "PROMPTS", spy)
    monkeypatch.setattr(catalog, "core_supports_prompts",
                        lambda: counted.__setitem__("core", counted["core"] + 1) or True)
    monkeypatch.setattr(pg.pr, "ask", lambda *a, **k: counted.__setitem__("ask", counted["ask"] + 1) or {})
    assert _post(live.addr, path, body, hdr)[0] == 200
    again = _Up.raw[-1]
    assert again[3] == golden[3], "the forwarded body bytes are identical"
    assert again[1] == golden[1]
    strip = lambda hs: [(k, v) for k, v in hs if k.lower() not in ("x-request-id",)]  # noqa: E731
    assert strip(again[2]) == strip(golden[2]), "the forwarded headers are identical"
    assert spy.calls == 0 and counted == {"core": 0, "ask": 0}, "no registry, cache or core work without the header"


def test_an_unknown_or_foreign_candidate_is_not_a_candidate_and_never_503s(monkeypatch):
    def ask(snap, op, chain, workspace, asset, state, **f):
        if asset == "asset_new":
            return {"ok": False, "error": "unknown_scope"}
        return {"ok": True, "allowed": True, "version": {"number": 1, "id": "h"}, "text": "t"}
    monkeypatch.setattr(pg.pr, "ask", ask)
    gw = pg.PromptGateway(_Pool([("asset_a", {}), ("asset_new", {})]), lambda: "s", lambda i: ["c"], clock=_Clock())
    assert gw.resolve(IDENT, [("X-AQ-Prompt", "greeter@production")]).prompt_id == "asset_a"
    gw = pg.PromptGateway(_Pool([("asset_new", {})]), lambda: "s", lambda i: ["c"], clock=_Clock())
    with pytest.raises(pg.PromptRefusal) as e:
        gw.resolve(IDENT, [("X-AQ-Prompt", "greeter@production")])
    assert (e.value.status, e.value.code) == (404, "prompt_not_found")


def test_under_an_outage_a_missing_name_and_an_existing_one_answer_the_same(monkeypatch):
    _fake_core(monkeypatch, {"v": True})

    def down():
        raise RuntimeError("snapshot down")
    codes = []
    for rows in ([], [("asset_p1", {})]):
        gw = pg.PromptGateway(_Pool(rows), down, lambda i: ["c"], clock=_Clock())
        with pytest.raises(pg.PromptRefusal) as e:
            gw.resolve(IDENT, [("X-AQ-Prompt", "greeter@production")])
        codes.append((e.value.status, e.value.code, e.value.message))
    assert codes[0] == codes[1] == (503, "prompt_registry_unavailable", codes[0][2])


def test_the_candidate_query_is_scoped_to_the_workspace_bindings(monkeypatch):
    seen = []

    class P(_Pool):
        def connection(self, timeout=None):
            c = super().connection(timeout)
            real = c.execute

            def execute(q, args=()):
                seen.append((q, args))
                return real(q, args)
            c.execute = execute
            return c
    _fake_core(monkeypatch, {"v": True})
    gw = pg.PromptGateway(P([("asset_p1", {})]), lambda: "s", lambda i: ["c"], clock=_Clock())
    gw.resolve(IDENT, [("X-AQ-Prompt", "greeter@production")])
    import re
    q, args = seen[0]
    flat = " ".join(q.split())
    assert re.fullmatch(
        r"SELECT a\.asset_id, s\.state FROM cc_assets a JOIN cc_prompt_state s ON s\.asset_id = a\.asset_id "
        r"JOIN cc_namespaces n ON n\.namespace_id = a\.namespace_id "
        r"JOIN cc_workspace_bindings b ON b\.catalog_id = n\.catalog_id AND b\.workspace_id = %s "
        r"WHERE a\.kind = %s AND a\.name = %s ORDER BY a\.asset_id LIMIT %s", flat), flat
    assert args == ("ws_fin", "prompt", "greeter", pg.MAX_CANDIDATES)


@needs_pg
def test_another_workspaces_same_name_prompts_cannot_starve_the_callers(real, monkeypatch):
    """17 same-name prompts of another workspace whose asset ids sort BEFORE the caller's: the unscoped query
    (scoped=False, the old SQL) returns only them and the caller's prompt is starved (404); the scoped one finds it."""
    import psycopg
    from context_compiler import catalog_store
    from test_prompt_registry_pg import _make as make
    real_new_id, n = catalog_store.new_id, iter(range(1000))
    monkeypatch.setattr(catalog_store, "new_id",
                        lambda kind: f"asset_0000000000{next(n):06d}" if kind == "asset" else real_new_id(kind))
    for i in range(pg.MAX_CANDIDATES + 1):  # the other workspace's catalog, one namespace per copy of the name
        with psycopg.connect(real.w.dsn) as c:
            ns = catalog_store.create_namespace(c, _misc_catalog(c), f"Spam{i}", "setup")
            c.commit()
        make(real.w, name="greeter", ns=ns, workspace=real.w.ws2)
    mine = real.gw.resolve(real.ident("alice"), [("X-AQ-Prompt", "greeter@production"),
                                                 ("X-AQ-Prompt-Vars", '{"customer": "x"}')])
    assert mine.text.startswith("Billing for x")
    assert all(f"asset_0000000000{i:06d}" < mine.prompt_id for i in range(pg.MAX_CANDIDATES + 1))
    unscoped = pg.PromptGateway(real.gw._pool, real.gw._snapshot, real.gw._chain, scoped=False)
    with pytest.raises(pg.PromptRefusal) as e:
        unscoped.resolve(real.ident("alice"), [("X-AQ-Prompt", "greeter@production"),
                                               ("X-AQ-Prompt-Vars", '{"customer": "x"}')])
    assert e.value.code == "prompt_not_found", "the old, unscoped query is starved by the other workspace"


def _misc_catalog(c):
    return c.execute("SELECT catalog_id FROM cc_catalogs WHERE name = 'Other'").fetchone()[0]
