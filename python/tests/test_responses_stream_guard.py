"""OpenAI Responses streams held back (C3 R4 Task 7, RA22-RA27, RM1), in both placements: the proxy
(proxy/cc_proxy.py, `StreamObserver` on the Rust `StreamGuard("openai_responses")`) and embedded Python (cc-embed).

RM1: a secret of every type, split across 1, 2 and 7 events, in output text, refusal, reasoning summary, function
arguments, custom tool input and code interpreter code, logprobs on and off, 1 and 2 output items: 0 secret bytes in
any client frame (terminal snapshot included); the SDK's `output_text` equals the streamed deltas. Tiers (time):
the default run takes 5 byte offsets spread across each secret; `CC_RM1_FULL=1` every offset (the Rust observer unit
test `stream_rm1_every_secret_every_offset_every_place_never_reaches_the_client` always runs every offset)."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

import _leak_corpus as lc
import _stream_leak as sl
import test_proxy_guard as tpg
from context_compiler import embedded_core as ec
from test_proxy_guard import _post, _settled, _steps, live, proxy  # noqa: F401

RUNTIME_DIR = Path(__file__).resolve().parents[2] / "crates" / "cc-embed" / "tests" / "runtime"
BODY = {"model": "gpt-4o", "stream": True, "input": "hi"}
FULL = os.environ.get("CC_RM1_FULL") == "1"


def observe(proxy, payloads, on_secrets=None, cut=None):
    obs = proxy.StreamObserver(t0=time.monotonic(), on_secrets=on_secrets, responses=True)
    raw = sl.responses_sse(payloads)
    step = cut or len(raw)
    out = b"".join(obs.feed(raw[i:i + step]) for i in range(0, len(raw), step)) + obs.finish()
    return sl.payloads_of(out), obs


def _runtime(mode):
    world = json.loads((RUNTIME_DIR / "world.json").read_text(encoding="utf-8"))
    bundle = world["bundle"]
    bundle["body"]["provider"]["on_secrets"] = mode
    rt, answer = ec.runtime_from_payload(json.dumps(bundle), {"vault_key": world["config"]["vault_key"]})
    assert rt is not None, answer
    return rt, world["config"]["now"]


@pytest.fixture(scope="module")
def runtimes():
    return {m: _runtime(m) for m in ("block", "warn")}


def _call(runtimes, mode="block", path=lc.RESP_PATH, body=BODY):
    rt, now = runtimes[mode]
    call = rt.call("req-rstream", now)
    sent = json.dumps(body).encode() if body is not None else b""
    pre = call.pre(path, {}, sent)
    assert pre["action"] == "forward", pre["refuse"]
    admit = call.admit(pre["body"] or sent)
    assert admit["action"] == "forward", admit["refuse"]
    return call


def embedded(runtimes, payloads, mode="block"):
    call = _call(runtimes, mode)
    out = []
    for p in payloads:
        out += [f["data"] for f in call.event(p, json.loads(p)["type"])["frames"]]
    out += [f["data"] for f in call.finish()["frames"]]
    steps = {s["component"]: s for s in call.close()["steps"]}
    return out, steps


def _ended_by_marker(got, items):
    r = sl.responses_reassemble(got)
    place = items[0][0]
    stem = sl.PLACES[place][0]
    streamed = r["deltas"].get((0, stem + ".delta"), "")
    if sl.PLACES[place][1]:
        return streamed.endswith(sl.MARKER)
    return "withheld_by_content_moderation" in streamed


# ---- RM1 ----

@pytest.mark.parametrize("kind", sl.TYPES)
def test_rm1_no_secret_byte_reaches_the_client(proxy, runtimes, kind):
    n = 0
    for ctx, items, lp, hidden, text, start in sl.responses_cases(full=FULL, offsets=5):
        if not ctx.startswith(kind + " "):
            continue
        n += 1
        payloads = sl.responses_events(items, lp)
        got, _ = observe(proxy, payloads)
        sl.assert_rm1(got, "proxy " + ctx, items, hidden)
        assert _ended_by_marker(got, items), ctx
        mine, steps = embedded(runtimes, payloads)
        sl.assert_rm1(mine, "embedded " + ctx, items, hidden)
        assert got == mine, f"{ctx}: the placements differ"
        assert steps["response_scan"]["action"] == "blocked", ctx
    assert n >= 200, n


def test_the_proxy_cuts_sse_bytes_anywhere_and_still_holds(proxy):
    _, secret, hidden = sl.SECRETS[0]
    text = f"{sl.filler(300)} key {secret} {sl.filler(300)}"
    payloads = sl.responses_events([("output_text", sl.split(text, [305, 310]))], True)
    for cut in (1, 7, 64):
        got, _ = observe(proxy, payloads, cut=cut)
        sl.assert_rm1(got, f"cut={cut}", [("output_text", [])], hidden)


def test_a_benign_20kb_stream_reassembles_byte_for_byte(proxy, runtimes):
    text = "".join(["alpha ", "beta, ", "gamma\n", "déjà vu ", "42 "][i % 5] for i in range(4000))
    assert len(text.encode()) > 20_000
    cuts, at, step = [], 0, 1
    while at < len(text):
        at += step
        step = step % 37 + 3
        cuts.append(at)
    payloads = sl.responses_events([("output_text", sl.split(text, cuts))], True)
    got, obs = observe(proxy, payloads)
    r = sl.responses_reassemble(got)
    assert r["deltas"][(0, "response.output_text.delta")] == text
    assert sl.sdk_accumulate(got) == (text, text)
    assert json.loads(obs._oguard.stats())["stream_text_mismatch"] == 0
    mine, steps = embedded(runtimes, payloads)
    assert mine == got and steps["response_scan"]["action"] == "passed"


def test_warn_mode_forwards_and_records_warned(proxy, runtimes):
    text = f"{sl.filler(300)} key {lc.AWS} {sl.filler(300)}"
    payloads = sl.responses_events([("output_text", sl.split(text, [310]))])
    got, obs = observe(proxy, payloads, on_secrets="warn")
    assert sl.responses_reassemble(got)["deltas"][(0, "response.output_text.delta")] == text
    st = json.loads(obs._oguard.stats())
    assert st["blocked"] == 0 and st["warned"] >= 1
    mine, steps = embedded(runtimes, payloads, mode="warn")
    assert mine == got and steps["response_scan"]["action"] == "warned"


def test_a_snapshot_that_differs_from_its_deltas_is_scanned_and_counted(proxy):
    payloads = sl.responses_events([("output_text", ["hello"])])
    last = json.loads(payloads[-1])
    last["response"]["output"][0]["content"][0]["text"] = f"hello {lc.AWS}"
    payloads[-1] = json.dumps(last)
    got, obs = observe(proxy, payloads)
    assert lc.AWS not in "".join(got)
    assert sl.sdk_accumulate(got) == ("hello", "hello")
    assert json.loads(obs._oguard.stats())["stream_text_mismatch"] >= 1


def test_an_unknown_event_is_dropped_and_its_item_replaced(proxy):
    payloads = sl.responses_events([("output_text", ["hi"])])
    payloads.insert(3, json.dumps({"type": "response.brand_new.delta", "output_index": 0, "delta": lc.AWS}))
    got, obs = observe(proxy, payloads)
    assert lc.AWS not in "".join(got) and "brand_new.delta" not in "".join(got)
    assert json.loads(obs._oguard.stats())["stream_unknown_event"] == 1
    assert "withheld: not governed" in json.dumps(sl.responses_reassemble(got)["terminal"])


def test_a_payload_that_is_not_a_json_object_is_dropped(proxy, runtimes):
    payloads = sl.responses_events([("output_text", ["hi"])])
    payloads.insert(2, json.dumps([lc.AWS]))
    raw = sl.responses_sse(payloads[:2]) + f"data: {payloads[2]}\n\n".encode() + sl.responses_sse(payloads[3:])
    obs = proxy.StreamObserver(t0=time.monotonic(), responses=True)
    out = obs.feed(raw) + obs.finish()
    assert lc.AWS.encode() not in out


# ---- through the live proxy (handler + FakeProvider SSE) ----

@pytest.fixture
def stream_proxy(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    orig = tpg._sse
    monkeypatch.setattr(tpg, "_sse", lambda r: r if isinstance(r, bytes) else orig(r))

    def run(payloads, mode="block", body=None, path=lc.RESP_PATH):
        monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, None if mode == "block" else "warn"))
        tpg._Up.replies.append(sl.responses_sse(payloads))
        before = len(proxy._test_handled)
        status, raw = _post(addr, body or BODY, path=path)
        assert _settled(proxy, before + 1)
        return status, raw, _steps(sink, "response_scan")[-1]
    return run


def test_rm1_through_the_live_proxy(stream_proxy):
    n = 0
    for ctx, items, lp, hidden, text, start in sl.responses_cases(full=False, offsets=1):
        if "pieces=1 " in ctx:
            continue
        n += 1
        status, raw, step = stream_proxy(sl.responses_events(items, lp))
        assert status == 200, raw
        sl.assert_rm1(sl.payloads_of(raw), ctx, items, hidden)
        assert step["action"] == "blocked", ctx
        assert hidden not in json.dumps(step)
    assert n >= 100, n


def test_a_guard_fault_mid_stream_ends_it_with_the_marker_and_incomplete(stream_proxy, live, monkeypatch):
    proxy = live[0]
    real = proxy._core.StreamGuard

    class Failing:
        def __init__(self, *a, **k):
            self._g, self._n = real(*a, **k), 0

        def feed(self, data):
            self._n += 1
            if self._n == 6:
                raise RuntimeError("stream_guard_error")
            return self._g.feed(data)

        def __getattr__(self, name):
            return getattr(self._g, name)

    monkeypatch.setattr(proxy._core, "StreamGuard", Failing)
    text = f"{sl.filler(400)} then {lc.AWS} {sl.filler(300)}"
    status, raw, step = stream_proxy(sl.responses_events([("output_text", sl.split(text, [100, 350, 600]))]))
    got = sl.payloads_of(raw)
    assert status == 200 and lc.AWS not in raw.decode()
    last = json.loads(got[-1])
    assert last["type"] == "response.incomplete"
    assert last["response"]["incomplete_details"]["reason"] == "content_filter"
    assert sl.responses_reassemble(got)["deltas"][(0, "response.output_text.delta")].endswith(sl.MARKER)
    assert step["action"] == "error" and json.loads(step["detail"])["error"] == "stream_guard_error"


def test_a_stale_core_refuses_a_responses_stream_before_forwarding(stream_proxy, live, monkeypatch):
    proxy = live[0]
    real = proxy._core.StreamGuard

    def chat_only(family, *a, **k):
        if family != "openai_chat":
            raise ValueError("bad_family")
        return real(family, *a, **k)

    monkeypatch.setattr(proxy._core, "StreamGuard", chat_only)
    sent = len(tpg._Up.bodies)
    status, raw, _ = stream_proxy(sl.responses_events([("output_text", ["hi"])]))
    assert status == 503 and b"stream_guard_unavailable" in raw
    assert len(tpg._Up.bodies) == sent, "never forwarded"
    tpg._Up.replies.clear()


def test_a_streamed_create_is_charged_once_from_the_terminal_usage(stream_proxy, live):
    sink = live[2]
    payloads = sl.responses_events([("output_text", ["hello ", "there"])])
    payloads.append(payloads[-1])  # a malformed second terminal: charged once
    status, raw, _ = stream_proxy(payloads)
    assert status == 200
    usage = [s for s in _steps(sink, "usage_record")][-1]
    assert usage["action"] in ("applied", "skipped") and "estimated" not in json.dumps(usage)


def test_a_stream_without_usage_is_charged_on_the_estimate_embedded(runtimes):
    call = _call(runtimes)
    for p in sl.responses_events([("output_text", ["hello " * 50])], usage=False):
        call.event(p, json.loads(p)["type"])
    call.finish()
    steps = {s["component"]: s for s in call.close()["steps"]}
    assert steps["usage_record"]["action"] == "applied"


# ---- embedded: a fault mid-stream ----

def test_embedded_a_fault_mid_stream_ends_it_with_the_marker(runtimes):
    class Raising:
        def __init__(self, native):
            self._native, self._n = native, 0

        def event(self, *a):
            self._n += 1
            if self._n == 6:
                raise RuntimeError("binding fault")
            return self._native.event(*a)

        def __getattr__(self, name):
            return getattr(self._native, name)

    call = _call(runtimes)
    call._native = Raising(call._native)
    call._ender = call._native
    text = f"{sl.filler(400)} then {lc.AWS} {sl.filler(300)}"
    out = []
    for p in sl.responses_events([("output_text", sl.split(text, [100, 350, 600]))]):
        out += [f["data"] for f in call.event(p, json.loads(p)["type"])["frames"]]
    assert call.ended
    assert lc.AWS not in "".join(out)
    assert json.loads(out[-1])["type"] == "response.incomplete"


# ---- fix round 1, I1: the real OpenAI Python SDK accumulates the client frames ----

def _sdk_accumulate(payloads):
    """The client frames served to the real `openai` SDK (`client.responses.stream`) from a local server: (the
    concatenated output_text deltas the SDK reported, `get_final_response().output_text`)."""
    import http.server
    import threading

    import openai

    body = sl.responses_sse(payloads)

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        client = openai.OpenAI(base_url=f"http://127.0.0.1:{srv.server_address[1]}/v1", api_key="sk-test",
                               max_retries=0)
        deltas = []
        with client.responses.stream(model="gpt-4o", input="hi") as s:
            for ev in s:
                if ev.type == "response.output_text.delta":
                    deltas.append(ev.delta)
            final = s.get_final_response()
        return "".join(deltas), final.output_text
    finally:
        srv.shutdown()


def _sdk_cases():
    text = "".join(["alpha ", "beta, ", "gamma\n", "déjà vu ", "42 "][i % 5] for i in range(4000))
    cuts, at, step = [], 0, 1
    while at < len(text):
        at += step
        step = step % 37 + 3
        cuts.append(at)
    benign = sl.responses_events([("output_text", sl.split(text, cuts))], True)
    secret = f"{sl.filler(300)} key {lc.AWS} {sl.filler(300)}"
    withheld = sl.responses_events([("output_text", sl.split(secret, [10, 305, 320])),
                                    ("output_text", sl.split(sl.filler(700), [100, 350]))])
    return [("benign_20kb", benign, text), ("secret", withheld, None)]


@pytest.mark.parametrize("case", ["benign_20kb", "secret"])
def test_rm1_the_real_openai_python_sdk_accumulates_the_streamed_deltas(proxy, runtimes, case):
    name, payloads, text = next(c for c in _sdk_cases() if c[0] == case)
    got, _ = observe(proxy, payloads)
    mine, _ = embedded(runtimes, payloads)
    for where, frames in (("proxy", got), ("embedded", mine)):
        streamed, final = _sdk_accumulate(frames)
        assert final == streamed, f"{where}: the SDK's output_text differs from the deltas"
        assert lc.AWS not in final
        if text is not None:
            assert final == text, where
        else:
            assert sl.MARKER in final, where
