"""C3 R4 Task 2: OpenAI Responses usage is recorded and charged right (F1, F2; RA32-RA34, rulings R2-2 and R2-4).

- F1: a Responses usage's `input_tokens_details.cached_tokens` is a cache read (it was priced as uncached input).
- F2: a streamed create is recorded and charged once, from the first of response.completed / .incomplete / .failed;
  a stream without a terminal usage event (or one that breaks) is charged on the proxy's estimate and its row is
  marked `estimated` (R2-2).
- RA34: `input_tokens`, `GET` retrieve / input_items, cancel, delete and the Conversations API are never charged.

The proxy runs over the fake provider (fake_gateways.FakeProvider, Responses routes); no real provider. The Postgres
test runs on a scratch database (skipped without CC_TEST_POSTGRES_DSN).
"""
from __future__ import annotations

import http.client
import json
import time

import pytest

import fake_gateways as fg
import proxy_session as ps
from _scratch_pg import POSTGRES_DSN, scratch_dsn
from context_compiler import budgets
from context_compiler.trace import TraceWriter

MODEL = "gpt-4o"
# 500 uncached + 1500 cached input, 120 output of which 64 reasoning
USAGE = {"input": 500, "cache_read": 1500, "output": 120, "reasoning": 64}
WIRE = fg.responses_usage(USAGE)
ROW = {"input_tokens": 500, "cache_read_tokens": 1500, "cache_write_tokens": 0, "cache_write_1h_tokens": 0,
       "output_tokens": 120}
# gpt-4o: $2.50/M input, $1.25/M cached, $10/M output -> 1250 + 1875 + 1200 micro-dollars
MICROS = 4325
AUTH = {"Authorization": "Bearer sk-test-openai-0001"}


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_responses_cost_test")


class _Env:
    def __init__(self, s, sink, fake, charges):
        self.s, self.sink, self.fake, self.charges = s, sink, fake, charges

    @property
    def rows(self):
        return self.s.proxy.pg_sink.usage

    def post(self, payload, path="/v1/responses"):
        return self.s.post(payload, path=path, headers=AUTH)

    def request(self, method, path, body=None):
        host, port = self.s.addr
        c = http.client.HTTPConnection(host, port, timeout=10)
        try:
            data = None if body is None else json.dumps(body).encode()
            c.request(method, path, body=data, headers={**AUTH, **({"Content-Type": "application/json"} if data else {})})
            r = c.getresponse()
            return r.status, r.read()
        finally:
            c.close()

    def steps(self, component="usage_record"):
        out = []
        for r in self.sink.rows:
            if r["component"] == component:
                d = r.get("detail")
                out.append({**r, "detail": (json.loads(d) if isinstance(d, str) else d) or {}})
        return out


@pytest.fixture
def env(proxy, monkeypatch):
    sink = ps.Sink()
    s = ps.start(proxy, monkeypatch, TraceWriter(sink))
    fake = fg.FakeProvider(corpus=[], default_usage=USAGE)
    served = fg.serve(fake)
    monkeypatch.setattr(proxy, "ANTHROPIC_API", served.url.split("//", 1)[1])
    charges = []
    real = proxy._budget_charge

    def charge(meta, usage):  # every charge the proxy makes (the real one needs a shared-mode book)
        charges.append((dict(meta or {}), json.loads(json.dumps(usage))))
        return real(meta, usage)

    monkeypatch.setattr(proxy, "_budget_charge", charge)
    try:
        yield _Env(s, sink, fake, charges)
    finally:
        s.close()
        served.close()


def _priced(meta, usage):
    """The micro-dollars the budget book charges for one recorded charge (the family the proxy passed)."""
    book = budgets.Book()
    assert book.set_prices(budgets.prices_json()) == {"ok": True}
    r = book.charge("ws_t", meta.get("model") or "", usage, time.time(), family=meta.get("family") or "")
    assert r["ok"], r
    return r["micros"]


def _create(stream=False, text="what is the capital of France?"):
    return {"model": MODEL, "input": text, "stream": stream}


def _wait(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def _row(r):
    return {k: r[k] for k in ROW}


# ── F1 / R2-4: a whole create ────────────────────────────────────────────────────────────────────────────────────

def test_a_whole_create_prices_its_cached_tokens_as_cached(env):
    status, body = env.post(_create())
    assert status == 200 and json.loads(body)["usage"] == WIRE
    assert env.s.settle(1)
    assert _wait(lambda: len(env.rows) == 1)
    row = env.rows[0]
    assert _row(row) == ROW and row["cache_read_tokens"] > 0  # R2-4: the cached share is a cache read
    assert not row.get("estimated")
    assert len(env.charges) == 1
    meta, usage = env.charges[0]
    assert meta["family"] == "openai_responses" and meta["route"] == "create"
    assert _priced(meta, usage) == MICROS
    (step,) = env.steps()
    assert step["action"] == "applied" and step["detail"]["cache_read_tokens"] == 1500


# ── F2 / RA33: a streamed create ─────────────────────────────────────────────────────────────────────────────────

def test_a_streamed_create_is_recorded_and_charged_once_with_the_whole_rows_figures(env):
    status, body = env.post(_create(stream=True))
    assert status == 200 and b"event: response.completed" in body
    frames = [json.loads(line[5:]) for line in body.decode().splitlines() if line.startswith("data:")]
    assert [f["sequence_number"] for f in frames] == list(range(len(frames)))
    assert not any("obfuscation" in f for f in frames)  # RA22: synthesised deltas never copy it (Task 7)
    assert env.s.settle(1)
    assert _wait(lambda: len(env.rows) == 1)
    assert _row(env.rows[0]) == ROW  # the same row a whole create gives (RM4)
    assert len(env.charges) == 1 and _priced(*env.charges[0]) == MICROS
    (step,) = env.steps()
    assert step["action"] == "applied" and not step["detail"].get("estimated")


@pytest.mark.parametrize("terminal", [["response.incomplete"], ["response.failed"],
                                      ["response.failed", "response.incomplete"],
                                      ["response.completed", "response.completed"]])
def test_the_first_terminal_event_is_charged_once_even_in_a_malformed_stream(env, terminal):
    env.fake.responses_terminal = terminal
    status, body = env.post(_create(stream=True))
    assert status == 200 and body.count(b"event: response.") >= len(terminal)
    assert env.s.settle(1)
    assert _wait(lambda: len(env.rows) >= 1)
    time.sleep(0.05)
    assert len(env.rows) == 1 and _row(env.rows[0]) == ROW
    assert len(env.charges) == 1 and _priced(*env.charges[0]) == MICROS
    assert len(env.steps()) == 1


def _estimated(env, payload, body):
    # the estimate is of the bytes the provider received (what is billed): the body the fake recorded, which the
    # compressor may have re-serialised (compact separators), never the client's spaced JSON
    posts = [r for r in env.fake.requests if r["method"] == "POST" and r["path"] == "/v1/responses"]
    sent = len(posts[-1]["body"])
    text = fg.RESPONSES_TEXT.encode() if b"response.output_text.delta" in body else b""
    return {"input_tokens": sent // 4, "cache_read_tokens": 0, "cache_write_tokens": 0, "cache_write_1h_tokens": 0,
            "output_tokens": len(text) // 4}


@pytest.mark.parametrize("case", ["no_terminal", "terminal_without_usage", "cut_mid_stream"])
def test_a_stream_without_terminal_usage_is_charged_on_the_estimate_and_marked(env, case):
    if case == "no_terminal":
        env.fake.responses_terminal = []
    elif case == "terminal_without_usage":
        env.fake.responses_terminal = ["response.failed"]
        env.fake.responses_terminal_usage = False
    else:
        env.fake.responses_cut = 1500
    payload = _create(stream=True)
    status, body = env.post(payload)
    assert status == 200
    assert env.s.settle(1)
    assert _wait(lambda: len(env.rows) == 1)
    row = env.rows[0]
    assert row["estimated"] is True
    want = _estimated(env, payload, body)
    assert _row(row) == want and row["input_tokens"] > 0
    assert len(env.charges) == 1
    meta, usage = env.charges[0]
    assert usage["input_tokens_details"] == {"cached_tokens": 0}
    assert _priced(meta, usage) == round(want["input_tokens"] * 2.5 + want["output_tokens"] * 10)
    (step,) = env.steps()
    assert step["action"] == "applied" and step["detail"]["estimated"] is True
    assert step["decision"].startswith("estimated")


def test_a_broken_stream_is_charged_once_on_the_estimate(proxy, monkeypatch):
    """The upstream broke (StreamObserver.interrupted): recorded and charged on the estimate, once."""
    got = []
    monkeypatch.setattr(proxy, "_record_llm_usage", lambda meta, usage, trace=None, estimated=False:
                        got.append((usage, estimated)))
    meta = {"family": "openai_responses", "route": "create", "model": MODEL, "request_bytes_sent": 400}
    o = proxy.StreamObserver(t0=time.monotonic(), usage_meta=meta)
    delta = {"type": "response.output_text.delta", "sequence_number": 3, "delta": "x" * 40, "obfuscation": "ab"}
    o.feed(("event: response.output_text.delta\ndata: %s\n\n" % json.dumps(delta)).encode())
    o.interrupted()
    o.interrupted()
    o.finish()
    assert got == [({"input_tokens": 100, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 10,
                     "output_tokens_details": {"reasoning_tokens": 0}}, True)]


def test_a_terminal_event_after_the_report_is_never_charged_again(proxy, monkeypatch):
    got = []
    monkeypatch.setattr(proxy, "_record_llm_usage", lambda meta, usage, trace=None, estimated=False:
                        got.append((dict(usage), estimated)))
    o = proxy.StreamObserver(t0=time.monotonic(), usage_meta={"family": "openai_responses", "route": "create"})
    for name in ("response.failed", "response.incomplete", "response.completed"):
        ev = {"type": name, "sequence_number": 1, "response": {"id": "resp_1", "status": name.split(".")[1],
                                                              "usage": WIRE}}
        o.feed(("event: %s\ndata: %s\n\n" % (name, json.dumps(ev))).encode())
    o.finish()
    o.interrupted()
    assert got == [(WIRE, False)]


# ── RA34: never charged ──────────────────────────────────────────────────────────────────────────────────────────

def test_count_retrieve_input_items_cancel_delete_and_conversations_are_never_charged(env):
    status, body = env.post(_create())
    assert status == 200
    rid = json.loads(body)["id"]
    assert env.s.settle(1) and _wait(lambda: len(env.rows) == 1)
    env.charges.clear()
    env.rows.clear()
    calls = [("POST", "/v1/responses/input_tokens", {"model": MODEL, "input": "hello"}),
             ("GET", f"/v1/responses/{rid}", None),
             ("GET", f"/v1/responses/{rid}/input_items", None),
             ("POST", f"/v1/responses/{rid}/cancel", {}),
             ("DELETE", f"/v1/responses/{rid}", None)]
    replies = [env.request(m, p, b) for m, p, b in calls]
    assert [r[0] for r in replies] == [200] * len(calls)
    assert json.loads(replies[1][1])["usage"] == WIRE  # a retrieved response carries the usage charged at create
    assert json.loads(replies[3][1])["usage"] == WIRE
    time.sleep(0.2)
    assert env.s.settle(3)  # the three POSTs (create, input_tokens, cancel) went through the POST handler
    assert env.charges == [] and env.rows == []
    # the Conversations API (Task 12): governed, the allowed calls answer 200, none is ever charged
    for m, p, b in (("POST", "/v1/conversations", {}), ("POST", "/v1/conversations", {"items": [{
            "type": "message", "role": "user", "content": "hi"}]}), ("GET", "/v1/conversations/conv_1/items", None)):
        status = env.request(m, p, b)[0]
        assert status == (404 if m == "GET" else 200), (m, p, status)  # the fake provider's answer, never a 400 refusal
    time.sleep(0.2)
    assert env.charges == [] and env.rows == []
    skipped = [s for s in env.steps() if s["action"] == "skipped"]
    assert {s["decision"] for s in skipped} >= {"responses cancel: never charged"}
    for path in ("/v1/responses/input_tokens", f"/v1/responses/{rid}/cancel", "/v1/conversations",
                 "/v1/conversations/conv_1/items"):
        assert not env.s.proxy._budget_counted(path), path
    assert env.s.proxy._budget_counted("/v1/responses")
    assert env.s.proxy._budget_counted("/v1/messages") and env.s.proxy._budget_counted("/v1/chat/completions")
    assert not env.s.proxy._budget_counted("/v1/messages/count_tokens")


def test_usage_meta_names_the_family_of_every_path(proxy):
    assert proxy._usage_family("/v1/messages") == "anthropic"
    assert proxy._usage_family("/v1/chat/completions") == "openai_chat"
    assert proxy._usage_family("/v1/responses") == "openai_responses"
    assert proxy._usage_family("/openai/v1/responses") == "openai_responses"
    assert proxy._usage_family("/v1/embeddings") == ""


# ── the estimated column ─────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
def test_the_estimated_column_is_written_and_defaults_to_false(proxy, monkeypatch):
    import psycopg
    with scratch_dsn("cc_rcost") as dsn:
        sink = ps.Sink()
        s = ps.start(proxy, monkeypatch, TraceWriter(sink), dsn=dsn)
        fake = fg.FakeProvider(corpus=[], default_usage=USAGE)
        served = fg.serve(fake)
        monkeypatch.setattr(proxy, "ANTHROPIC_API", served.url.split("//", 1)[1])
        try:
            assert s.post(_create(stream=True), path="/v1/responses", headers=AUTH)[0] == 200
            fake.responses_terminal = []
            assert s.post(_create(stream=True), path="/v1/responses", headers=AUTH)[0] == 200
            assert s.settle(2)

            def rows():
                with psycopg.connect(dsn) as c:
                    return c.execute("SELECT input_tokens, cache_read_tokens, output_tokens, estimated "
                                     "FROM cc_llm_usage ORDER BY id").fetchall()
            assert _wait(lambda: len(rows()) == 2)
            got = rows()
            assert got[0] == (500, 1500, 120, False)
            assert got[1][3] is True and got[1][1] == 0
        finally:
            s.proxy.pg_sink._pool.close()
            s.close()
            served.close()
