"""Rubric judges (plan 2026-11-07, Task 5): the privacy and secret-guard gate runs before any socket is opened.
Uses a local fake HTTP server only; no network."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from context_compiler import eval_datasets as ed
from context_compiler import eval_judge as ej

KEY = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGH"
ON = {"eval.judge_content": "on"}


class Fake:
    """A local judge endpoint: records every request, answers from a script of (status, body) then a default."""

    def __init__(self, script=None, api="openai"):
        self.requests, self.script, self.api = [], list(script or []), api
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length", 0)))
                outer.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()},
                                       "body": json.loads(body)})
                status, payload = outer.script.pop(0) if outer.script else (200, outer.ok())
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def ok(self):
        text = 'Fine. {"score": 4, "reason": "close"}'
        if self.api == "openai":
            return {"choices": [{"message": {"content": text}}], "usage": {"prompt_tokens": 100, "completion_tokens": 10}}
        return {"content": [{"type": "text", "text": text}], "usage": {"input_tokens": 100, "output_tokens": 10}}

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def fake():
    f = Fake()
    yield f
    f.close()


def judge(fake, policy=None, api="openai", **kw):
    policy = policy or ej.JudgePolicy(ON, "standard", {"store_content": True})
    return ej.HttpJudge(api=api, base_url=fake.url, model="m-judge", policy=policy, sleep=lambda s: None, **kw)


RUBRIC = ej.load_rubric("answer_correctness")


def call(j, **kw):
    kw = {"input": "q?", "output": "a", "expected": "a", **kw}
    return j.score(RUBRIC, **kw)


@pytest.mark.parametrize("mode,settings,limits,code", [
    ("sealed", ON, {}, "judge_refused_sealed"),
    ("sealed", {}, {}, "judge_refused_sealed"),
    ("standard", {}, {}, "judge_content_off"),
    ("standard", {"eval.judge_content": "off"}, {}, "judge_content_off"),
    ("encrypted", {}, {}, "judge_content_off"),
    ("standard", ON, {"store_content": False}, "client_store_content_off"),
    ("weird", ON, {}, "judge_refused_mode"),
])
def test_gate_refuses_and_no_request_reaches_the_server(fake, mode, settings, limits, code):
    with pytest.raises(ej.JudgeRefused) as e:
        ej.judge_gate(settings, mode, limits)
    assert e.value.code == code
    j = judge(fake, ej.JudgePolicy(settings, mode, limits))
    with pytest.raises(ej.JudgeRefused) as e2:
        call(j)
    assert e2.value.code == code
    assert fake.requests == [], "the refusal must happen before a socket is opened"


def test_gate_allows_standard_and_encrypted_when_opted_in():
    ej.judge_gate(ON, "standard", {"store_content": True})
    ej.judge_gate(ON, "encrypted", {})
    ej.judge_gate({"eval.judge_content": " ON "}, "standard", {"store_content": None})


def test_planted_secret_never_reaches_the_server_as_itself(fake):
    r = call(judge(fake), output=f"the key is {KEY} ok", input=f"use {KEY}", expected="a", )
    sent = json.dumps(fake.requests[0]["body"])
    assert KEY not in sent and "sk-ant-api03" not in sent
    assert "[REDACTED_SECRET_" in sent
    assert r.secrets_redacted == 2


def test_context_and_reference_are_scrubbed_too(fake):
    call(judge(fake), expected=f"ref {KEY}", context=[f"chunk {KEY}"])
    assert KEY not in json.dumps(fake.requests[0]["body"])


def test_scrub_failure_sends_nothing(fake, monkeypatch):
    def boom(*a):
        raise RuntimeError("no core")
    monkeypatch.setattr(ej._core, "privacy_protect", boom)
    with pytest.raises(ej.JudgeRefused) as e:
        call(judge(fake))
    assert e.value.code == "secret_guard_unavailable" and fake.requests == []


def test_http_judge_through_a_proxy_base_url_sends_the_harness_header(fake):
    call(judge(fake))
    h = fake.requests[0]["headers"]
    assert h["x-cc-harness"] == "eval-judge"
    assert fake.requests[0]["path"] == "/v1/chat/completions"


def test_anthropic_api_shape_and_key_from_named_env():
    f = Fake(api="anthropic")
    try:
        r = ej.HttpJudge(api="anthropic", base_url=f.url + "/v1", model="m", policy=ej.JudgePolicy(ON, "standard", {}),
                         api_key_env="MY_JUDGE_KEY", environ={"MY_JUDGE_KEY": "secret-value"}, price_in=0.001, price_out=0.002
                         ).score(RUBRIC, input="q", output="a", expected="a")
        req = f.requests[0]
        assert req["path"] == "/v1/messages" and req["headers"]["x-api-key"] == "secret-value"
        assert req["headers"]["anthropic-version"] and req["headers"]["x-cc-harness"] == "eval-judge"
        assert (r.tokens_in, r.tokens_out) == (100, 10) and r.cost_known and abs(r.cost_usd - 0.12) < 1e-9
    finally:
        f.close()


def test_no_default_judge_and_missing_key_env_is_an_error(fake):
    pol = ej.JudgePolicy(ON, "standard", {})
    with pytest.raises(ValueError):
        ej.HttpJudge(api="openai", base_url="", model="m", policy=pol)
    with pytest.raises(ValueError):
        ej.HttpJudge(api="openai", base_url=fake.url, model="", policy=pol)
    with pytest.raises(ValueError):
        ej.HttpJudge(api="openai", base_url=fake.url, model="m", policy=pol, api_key_env="NOPE_NOT_SET", environ={})
    with pytest.raises(ValueError):
        ej.HttpJudge(api="gemini", base_url=fake.url, model="m", policy=pol)


def test_rubric_id_version_on_every_reply_and_cost_unknown_without_prices(fake):
    r = call(judge(fake))
    assert (r.rubric_id, r.rubric_version) == ("answer_correctness", 1) and r.cost_known is False and r.cost_usd == 0.0
    s = ej.StubRubricJudge().score(ej.load_rubric("answer_relevancy"), input="q", output="a")
    assert (s.rubric_id, s.rubric_version) == ("answer_relevancy", 1)
    bad = judge(Fake([(400, {"error": "x"})]))
    assert call(bad).rubric_id == "answer_correctness"


def test_reply_is_scored_by_rust_not_python(fake):
    r = call(judge(fake))
    parsed = ed.rust("parse_rubric", {"raw": r.raw})
    assert parsed["scored"] and parsed["score"] == 4 and parsed["value"] == 0.75


def test_500_is_retried_with_backoff_then_unscored():
    f = Fake([(500, {}), (500, {}), (500, {}), (500, {}), (500, {})])
    sleeps = []
    try:
        j = ej.HttpJudge(api="openai", base_url=f.url, model="m", policy=ej.JudgePolicy(ON, "standard", {}), sleep=sleeps.append)
        r = call(j)
        assert len(f.requests) == ej.MAX_ATTEMPTS and sleeps == [1.0, 2.0, 4.0, 8.0]
        assert r.error == "http_500" and r.raw == ""
        assert ed.rust("parse_rubric", {"raw": r.raw})["scored"] is False
    finally:
        f.close()


def test_a_transient_500_then_success_scores_and_a_400_is_not_retried():
    f = Fake([(500, {})])
    try:
        r = call(judge(f))
        assert len(f.requests) == 2 and r.error is None and "score" in r.raw
    finally:
        f.close()
    g = Fake([(400, {"error": "bad"})])
    try:
        r = call(judge(g))
        assert len(g.requests) == 1 and r.error == "http_400"
    finally:
        g.close()


def test_unreachable_server_is_unscored_not_an_exception():
    j = ej.HttpJudge(api="openai", base_url="http://127.0.0.1:9", model="m", policy=ej.JudgePolicy(ON, "standard", {}),
                     sleep=lambda s: None, timeout=0.5)
    r = call(j)
    assert r.error == "network" and r.raw == ""


def test_stub_is_deterministic_and_rubric_render_is_single_pass():
    st = ej.StubRubricJudge()
    sc = lambda o, e: json.loads(st.score(RUBRIC, input="q", output=o, expected=e).raw)["score"]
    assert (sc("Paris", "Paris"), sc("It is Paris.", "Paris"), sc("Rome", "Paris")) == (5, 3, 1)
    text = RUBRIC.render(input="{expected}", output="x", expected="ZZREF")
    assert "{expected}" in text and text.count("ZZREF") == 1, "a value is never re-expanded as a placeholder"


def test_unknown_rubric_and_path_tricks_are_refused():
    for bad in ("nope", "../eval_judge", "a/b"):
        with pytest.raises(ValueError):
            ej.load_rubric(bad)
    assert {ej.load_rubric(r).requires_expected for r in ("answer_correctness", "answer_relevancy")} == {True, False}
