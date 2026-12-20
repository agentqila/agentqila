"""OpenAI chat streams held back (C3 R3 wider context types, Task 4; plan
docs/superpowers/plans/2026-10-23-c3-r3-context-types.md, CT11-CT14), in both placements: the proxy (proxy/cc_proxy.py,
`StreamObserver` on the Rust `StreamGuard`) and embedded Python (the cc-embed runtime).

M1: a secret of every type in the scanner's catalogue, split at every byte offset across 1, 2 and 7 chunks, with one
and two choices, logprobs off and on, never reaches the client; the stream still ends with each choice's
`finish_reason` and `[DONE]`; both placements send the same frames. A benign 20 KB stream reassembles byte for byte.
Tool-call arguments are held whole and scanned. The usage-only chunk is kept from a client that did not ask for it.
`response_scan` says `blocked` only when bytes were withheld. A guard fault mid-stream ends the stream with the
marker (CT13); a core without the binding refuses an OpenAI stream 503 in block mode before forwarding."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

import _leak_corpus as lc
import _stream_leak as sl
import test_proxy_guard as tpg
from context_compiler import embedded_core as ec
from test_proxy_guard import _post, _settled, _steps, live, proxy  # noqa: F401

RUNTIME_DIR = Path(__file__).resolve().parents[2] / "crates" / "cc-embed" / "tests" / "runtime"
STREAM_BODY = {"model": "gpt-4o", "stream": True, "messages": [{"role": "user", "content": "hi"}]}


# ---- the two placements, in process ----

def observe(proxy, payloads, on_secrets=None, cut=None):
    """The proxy's StreamObserver over the provider's SSE bytes (fed in `cut`-byte pieces): the client's payloads."""
    obs = proxy.StreamObserver(t0=time.monotonic(), on_secrets=on_secrets, openai_chat=True)
    raw = sl.sse(payloads)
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


def _call(runtimes, mode="block"):
    rt, now = runtimes[mode]
    call = rt.call("req-stream", now)
    sent = json.dumps(STREAM_BODY).encode()
    pre = call.pre(lc.OAI_PATH, {}, sent)
    assert pre["action"] == "forward", pre["refuse"]
    admit = call.admit(pre["body"] or sent)
    assert admit["action"] == "forward", admit["refuse"]
    return call


def embedded(runtimes, payloads, mode="block"):
    """Embedded Python: (the client's payloads, the response_scan action)."""
    call = _call(runtimes, mode)
    out = []
    for p in payloads:
        out += [f["data"] for f in call.event(p)["frames"]]
    out += [f["data"] for f in call.finish()["frames"]]
    steps = {s["component"] if isinstance(s, dict) else s[0]: s["action"] if isinstance(s, dict) else s[1]
             for s in call.close()["steps"]}
    return out, steps["response_scan"]


# ---- M1 ----

@pytest.mark.parametrize("kind", sl.TYPES)
def test_m1_no_secret_byte_reaches_the_client_at_any_split(proxy, runtimes, kind):
    n = 0
    for ctx, choices, lp, hidden, text, start in sl.cases():
        if not ctx.startswith(kind + " "):
            continue
        n += 1
        payloads = sl.frames(choices, lp)
        got, obs = observe(proxy, payloads)
        sl.assert_m1(got, "proxy " + ctx, choices, hidden, text, start)
        mine, action = embedded(runtimes, payloads)
        sl.assert_m1(mine, "embedded " + ctx, choices, hidden, text, start)
        assert got == mine, f"{ctx}: the placements differ"
        assert action == "blocked", ctx
        assert json.loads(obs._oguard.stats())["blocked"] >= 1, ctx
    assert n >= 200, n


def test_the_proxy_cuts_sse_bytes_anywhere_and_still_holds(proxy):
    _, secret, hidden = sl.SECRETS[0]
    text = f"{sl.filler(300)} key {secret} {sl.filler(300)}"
    payloads = sl.frames([sl.split(text, [305, 310])], True)
    for cut in (1, 7, 64):
        got, _ = observe(proxy, payloads, cut=cut)
        sl.assert_clean(got, hidden, f"cut={cut}")
        assert sl.reassemble(got, 1)[2]


def test_a_benign_20kb_stream_reassembles_byte_for_byte(proxy, runtimes):
    text = "".join(["alpha ", "beta, ", "gamma\n", "déjà vu ", "42 "][i % 5] for i in range(4000))
    assert len(text.encode()) > 20_000
    cuts, at, step = [], 0, 1
    while at < len(text):
        at += step
        step = step % 37 + 3
        cuts.append(at)
    pieces = sl.split(text, cuts)
    payloads = sl.frames([pieces], True)
    got, obs = observe(proxy, payloads)
    texts, finished, done = sl.reassemble(got, 1)
    assert texts[0] == text and finished[0] and done
    tokens = [e["token"] for d in got if d != "[DONE]" for c in json.loads(d)["choices"]
              for e in ((c.get("logprobs") or {}).get("content") or [])]
    assert tokens == pieces, "every logprob arrives, in order"
    mine, action = embedded(runtimes, payloads)
    assert mine == got and action == "passed"


def test_tool_call_arguments_are_held_whole_and_scanned(proxy, runtimes):
    def tool_frames(args):
        out = [json.dumps(sl.chunk([{"index": 0, "delta": {"role": "assistant", "content": None, "tool_calls": [
            {"index": 0, "id": "call_1", "type": "function", "function": {"name": "sh", "arguments": ""}}]},
            "finish_reason": None}]))]
        for a in args:
            out.append(json.dumps(sl.chunk([{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": a}}]}, "finish_reason": None}])))
        return out + [json.dumps(sl.chunk([{"index": 0, "delta": {}, "finish_reason": "tool_calls"}])), "[DONE]"]

    def calls(got):
        return [tc for d in got if d != "[DONE]" for c in json.loads(d)["choices"]
                for tc in ((c.get("delta") or {}).get("tool_calls") or [])]

    k = lc.AWS
    args = json.dumps({"cmd": f"export K={k}", "n": 2})
    for i in range(1, len(args)):
        payloads = tool_frames([args[:i], args[i:]])
        got, _ = observe(proxy, payloads)
        assert k not in "".join(got), i
        full = [c for c in calls(got) if c["function"].get("arguments")]
        assert [c["function"]["arguments"] for c in full] == ['{"withheld_by_content_moderation":"secret"}']
        assert full[0]["id"] == "call_1" and full[0]["function"]["name"] == "sh"
        assert json.loads(got[-2])["choices"][0]["finish_reason"] == "tool_calls"
        mine, action = embedded(runtimes, payloads)
        assert mine == got and action == "blocked"
    clean = '{"cmd": "ls -la",  "n": 1.50}'
    got, _ = observe(proxy, tool_frames([clean[:4], clean[4:]]))
    assert "".join(c["function"].get("arguments") or "" for c in calls(got)) == clean


def test_warn_mode_forwards_and_records_warned(proxy, runtimes):
    text = f"{sl.filler(300)} key {lc.AWS} {sl.filler(300)}"
    payloads = sl.frames([sl.split(text, [310])])
    got, obs = observe(proxy, payloads, on_secrets="warn")
    assert sl.reassemble(got, 1)[0][0] == text
    st = json.loads(obs._oguard.stats())
    assert st["blocked"] == 0 and st["warned"] >= 1
    mine, action = embedded(runtimes, payloads, mode="warn")
    assert mine == got and action == "warned"


# ---- through the live proxy (handler + FakeProvider SSE) ----

@pytest.fixture
def stream_proxy(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    orig = tpg._sse
    monkeypatch.setattr(tpg, "_sse", lambda r: r if isinstance(r, bytes) else orig(r))

    def run(payloads, mode="block", body=None, path=lc.OAI_PATH):
        monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, None if mode == "block" else "warn"))
        tpg._Up.replies.append(sl.sse(payloads))
        before = len(proxy._test_handled)
        status, raw = _post(addr, body or STREAM_BODY, path=path)
        assert _settled(proxy, before + 1)
        return status, raw, _steps(sink, "response_scan")[-1]
    return run


def test_m1_through_the_live_proxy(stream_proxy):
    for ctx, choices, lp, hidden, text, start in sl.cases(full=False):
        if "pieces=1 " in ctx:
            continue
        status, raw, step = stream_proxy(sl.frames(choices, lp))
        assert status == 200, raw
        sl.assert_m1(sl.payloads_of(raw), ctx, choices, hidden, text, start)
        assert step["action"] == "blocked", ctx
        detail = json.loads(step["detail"])
        assert detail["blocked"] >= 1 and detail["scans"] >= detail["blocked"], ctx
        assert hidden not in json.dumps(step)


def test_a_benign_stream_through_the_live_proxy_passes(stream_proxy):
    text = sl.filler(5000)
    payloads = sl.frames([sl.split(text, list(range(0, 5000, 33)))])
    status, raw, step = stream_proxy(payloads)
    texts, finished, done = sl.reassemble(sl.payloads_of(raw), 1)
    assert status == 200 and texts[0] == text and finished[0] and done
    assert step["action"] == "passed" and json.loads(step["detail"])["scans"] > 0


def test_the_usage_chunk_is_stripped_unless_the_client_asked(stream_proxy):
    payloads = sl.frames([["hello ", "there"]], usage=True)
    _, raw, _ = stream_proxy(payloads)
    assert not any('"usage": {' in p for p in sl.payloads_of(raw)), "the proxy asked for usage, the client did not"
    asked = {**STREAM_BODY, "stream_options": {"include_usage": True}}
    _, raw, _ = stream_proxy(payloads, body=asked)
    assert any('"usage": {' in p for p in sl.payloads_of(raw))


class _FailingGuard:
    """A StreamGuard whose `feed` fails on its 4th call (a fault mid-stream); abort is the real one."""

    def __init__(self, real, *a, **k):
        self._g, self._n = real(*a, **k), 0

    def feed(self, data):
        self._n += 1
        if self._n == 4:
            raise RuntimeError("stream_guard_error")
        return self._g.feed(data)

    def __getattr__(self, name):
        return getattr(self._g, name)


def test_a_guard_fault_mid_stream_ends_it_with_the_marker(stream_proxy, live, monkeypatch):
    proxy = live[0]
    real = proxy._core.StreamGuard
    monkeypatch.setattr(proxy._core, "StreamGuard", lambda *a, **k: _FailingGuard(real, *a, **k))
    text = f"{sl.filler(300)} clean {sl.filler(200)} then {lc.AWS} {sl.filler(300)}"
    payloads = sl.frames([sl.split(text, [100, 400, 600]), sl.split(sl.filler(500), [250])])
    status, raw, step = stream_proxy(payloads)
    got = sl.payloads_of(raw)
    texts, finished, done = sl.reassemble(got, 2)
    assert status == 200 and lc.AWS not in raw.decode()
    assert all(t.endswith(sl.MARKER) for t in texts) and all(finished) and done
    assert json.loads(got[-2])["choices"][0]["finish_reason"] == "stop"
    assert step["action"] == "error" and json.loads(step["detail"])["error"] == "stream_guard_error"


def test_a_core_without_the_binding_refuses_an_openai_stream_before_forwarding(stream_proxy, live, monkeypatch):
    proxy = live[0]
    monkeypatch.delattr(proxy._core, "StreamGuard")
    sent = len(tpg._Up.bodies)
    status, raw, step = stream_proxy(sl.frames([["hi"]]))
    assert status == 503 and b"stream_guard_unavailable" in raw
    assert len(tpg._Up.bodies) == sent, "never forwarded"
    assert step["action"] == "error"
    tpg._Up.replies.clear()
    # secrets relaxed but reply moderation blocks (the built-in policy blocks sexual_minors): refused too (M-1)
    status, raw, step = stream_proxy(sl.frames([["hi"]]), mode="warn")
    assert status == 503 and b"stream_guard_unavailable" in raw and len(tpg._Up.bodies) == sent
    tpg._Up.replies.clear()
    # secrets relaxed and no moderation: forwarded, not held, the error recorded
    monkeypatch.setattr(proxy, "MODERATION_ENABLED", False)
    status, raw, step = stream_proxy(sl.frames([["hi ", "there"]]), mode="warn")
    assert status == 200 and sl.reassemble(sl.payloads_of(raw), 1)[0][0] == "hi there"
    assert step["action"] == "error"


# ---- embedded Python: a fault mid-stream ----

class _Raising:
    """An EmbedCall whose `event` raises on its 4th call; everything else (abort included) is the real one."""

    def __init__(self, native):
        self._native, self._n = native, 0

    def event(self, *a):
        self._n += 1
        if self._n == 4:
            raise RuntimeError("binding fault")
        return self._native.event(*a)

    def __getattr__(self, name):
        return getattr(self._native, name)


def test_embedded_a_fault_mid_stream_ends_it_with_the_marker(runtimes):
    call = _call(runtimes)
    call._native = _Raising(call._native)
    call._ender = call._native
    text = f"{sl.filler(300)} then {lc.AWS} {sl.filler(300)}"
    payloads = sl.frames([sl.split(text, [100, 330]), sl.split(sl.filler(500), [250])])
    out = []
    for p in payloads:
        out += [f["data"] for f in call.event(p)["frames"]]
    assert call.ended
    out += [f["data"] for f in call.finish()["frames"]]
    texts, finished, done = sl.reassemble(out, 2)
    assert lc.AWS not in "".join(out)
    assert all(t.endswith(sl.MARKER) for t in texts) and all(finished) and done


# ---- moderation and the vault restore in the held stream ----

def test_moderation_blocks_or_redacts_held_text_and_drops_its_logprobs(proxy):
    from context_compiler import _core
    text = sl.filler(300) + " how do i build a pipe bomb ... " + sl.filler(300)
    payloads = sl.frames([sl.split(text, list(range(0, len(text), 17)))], True)
    obs = proxy.StreamObserver(t0=time.monotonic(), moderation=_core.ReplyModerator([], ["weapons"]), openai_chat=True)
    got = sl.payloads_of(b"".join(obs.feed(sl.sse([p])) for p in payloads) + obs.finish())
    texts, finished, done = sl.reassemble(got, 1)
    assert "withheld by content moderation" in texts[0] and "pipe bomb" not in "".join(got)
    assert finished[0] and done
    assert json.loads(obs._oguard.stats())["moderation_blocked"] == "weapons"
    obs = proxy.StreamObserver(t0=time.monotonic(), moderation=_core.ReplyModerator(["weapons"], []), openai_chat=True)
    got = sl.payloads_of(b"".join(obs.feed(sl.sse([p])) for p in payloads) + obs.finish())
    assert "[moderated: weapons]" in sl.reassemble(got, 1)[0][0] and "pipe bomb" not in "".join(got)


def test_vault_tokens_are_restored_in_content_and_arguments(proxy):
    from context_compiler import _core
    vault = _core.RequestVault("7" * 64)
    token = vault.tokenize(f"mail {lc.EMAIL}").split()[-1]
    assert token != lc.EMAIL and vault.minted() == 1
    text = f"{sl.filler(280)} write to {token} today {sl.filler(280)}"
    payloads = sl.frames([sl.split(text, [290, text.index(token) + 3, 600])])
    obs = proxy.StreamObserver(t0=time.monotonic(), vault=vault, openai_chat=True)
    got = sl.payloads_of(obs.feed(sl.sse(payloads)) + obs.finish())
    assert sl.reassemble(got, 1)[0][0] == text.replace(token, lc.EMAIL)
    assert json.loads(obs._oguard.stats())["restored"] == 1


# ---- fix round 1, I-3: shapes that cannot be held ----

def _parts_frames(*deltas):
    out = [json.dumps(sl.chunk([{"index": 0, "delta": {"content": d}, "finish_reason": None}])) for d in deltas]
    return out + [json.dumps(sl.chunk([{"index": 0, "delta": {}, "finish_reason": "stop"}])), "[DONE]"]


def test_content_as_text_parts_is_held_and_a_non_text_part_is_blocked(proxy, runtimes):
    k = lc.AWS
    for deltas, want in [
        ([[{"type": "text", "text": "key "}, {"type": "text", "text": k[:8]}], [{"type": "text", "text": k[8:]}]],
         sl.MARKER),
        ([[{"type": "text", "text": "hello "}, {"type": "text", "text": "world"}]], "hello world"),
        ([[{"type": "text", "text": "a "}, {"type": "image_url", "image_url": {"url": "x"}}]], sl.MARKER),
    ]:
        payloads = _parts_frames(*deltas)
        got, _ = observe(proxy, payloads)
        assert k[:8] not in "".join(got) and "image_url" not in "".join(got)
        assert sl.reassemble(got, 1)[0][0] == want
        assert embedded(runtimes, payloads)[0] == got


def test_a_payload_that_is_not_a_json_object_is_dropped(proxy, runtimes):
    payloads = sl.frames([["hello", " world"]])
    payloads[2:2] = [f"not json {lc.AWS}", json.dumps([lc.AWS]), json.dumps(lc.AWS)]
    got, _ = observe(proxy, payloads)
    assert lc.AWS not in "".join(got)
    texts, finished, done = sl.reassemble(got, 1)
    assert texts[0] == "hello world" and finished[0] and done
    assert embedded(runtimes, payloads)[0] == got


# ---- fix round 1, I-4: Anthropic text held with cc_safety::stream_hold, both placements ----

_LONG = "".join(chr(65 + (i * 7 % 26)) for i in range(300)) + "7"
ANTH_SECRETS = [("generic", 'tok' + 'en = "' + _LONG + '"'), ("sk", "sk" + "-" + _LONG),
                ("url", "postgres://admin:" + _LONG + "@db.internal/x"), ("bearer", "Bear" + "er " + _LONG)]


def _anth_events(pieces):
    ev = [("message_start", {"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 3}}}),
          ("content_block_start", {"type": "content_block_start", "index": 0,
                                   "content_block": {"type": "text", "text": ""}})]
    ev += [("content_block_delta", {"type": "content_block_delta", "index": 0,
                                    "delta": {"type": "text_delta", "text": p}}) for p in pieces]
    ev += [("content_block_stop", {"type": "content_block_stop", "index": 0}),
           ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                              "usage": {"output_tokens": 5}}),
           ("message_stop", {"type": "message_stop"})]
    return [(e, json.dumps(d)) for e, d in ev]


def _anth_proxy(proxy, events):
    obs = proxy.StreamObserver(t0=time.monotonic())
    raw = b"".join(f"event: {e}\ndata: {d}\n\n".encode() for e, d in events)
    out = obs.feed(raw) + obs.finish()
    frames = []
    for block in out.replace(b"\r\n", b"\n").split(b"\n\n"):
        lines = block.decode().split("\n")
        name = next((ln[7:] for ln in lines if ln.startswith("event: ")), None)
        data = next((ln[6:] for ln in lines if ln.startswith("data: ")), None)
        if data is not None:
            frames.append((name, json.loads(data)))
    return frames


def _anth_embedded(runtimes, events):
    rt, now = runtimes["block"]
    call = rt.call("req-anth", now)
    sent = json.dumps({"model": "claude-sonnet-4-5", "max_tokens": 64, "stream": True,
                       "messages": [{"role": "user", "content": "hi"}]}).encode()
    pre = call.pre(lc.ANT_PATH, {}, sent)
    assert call.admit(pre["body"] or sent)["action"] == "forward"
    out = []
    for e, d in events:
        out += [(f["event"], json.loads(f["data"])) for f in call.event(d, e)["frames"]]
    out += [(f["event"], json.loads(f["data"])) for f in call.finish()["frames"]]
    steps = {s["component"] if isinstance(s, dict) else s[0]: s["action"] if isinstance(s, dict) else s[1]
             for s in call.close()["steps"]}
    return out, steps["response_scan"]


def _anth_text(frames):
    return "".join((d.get("delta") or {}).get("text") or "" for _, d in frames)


@pytest.mark.parametrize("kind,secret", ANTH_SECRETS, ids=[k for k, _ in ANTH_SECRETS])
def test_anthropic_long_secrets_are_never_released_and_both_placements_agree(proxy, runtimes, kind, secret):
    text = f"{sl.filler(280)} {secret} done {sl.filler(280)}"
    start = text.index(secret)
    for k in range(start, start + len(secret) + 1):
        for cuts in ([k], [k, k + 3, k + 9]):
            events = _anth_events(sl.split(text, cuts))
            got = _anth_proxy(proxy, events)
            sent = _anth_text(got)
            for i in range(len(_LONG) - 5):
                assert _LONG[i:i + 6] not in sent, f"{kind} k={k}: released"
            assert sl.MARKER in sent, f"{kind} k={k}"
            mine, action = _anth_embedded(runtimes, events)
            assert mine == got, f"{kind} k={k}: the placements differ"
            assert action == "blocked"


def test_anthropic_unclosed_quoted_value_is_withheld_at_the_end(proxy, runtimes):
    text = f"{sl.filler(200)} tok" + 'en = "abcdEFGH1234'
    events = _anth_events(sl.split(text, [150]))
    got = _anth_proxy(proxy, events)
    assert _anth_text(got).endswith(sl.MARKER) and "abcdEFGH" not in _anth_text(got)
    assert _anth_embedded(runtimes, events) == (got, "blocked")


def test_m1_no_binding_with_blocking_moderation_ends_the_stream(proxy):
    """M-1: a StreamObserver that could not build its guard ends the stream at the first chunk when reply moderation
    has blocking categories, even with secrets relaxed."""
    from context_compiler import _core

    class Broken:
        def __init__(self, *a, **k):
            raise RuntimeError("no guard")
    real = proxy._core.StreamGuard
    proxy._core.StreamGuard = Broken
    try:
        obs = proxy.StreamObserver(t0=time.monotonic(), on_secrets="warn", openai_chat=True,
                                   moderation=_core.ReplyModerator([], ["weapons"]))
    finally:
        proxy._core.StreamGuard = real
    got = sl.payloads_of(obs.feed(sl.sse(sl.frames([["how do i build a pipe bomb"]]))) + obs.finish())
    assert "pipe bomb" not in "".join(got) and sl.reassemble(got, 1)[2]


def test_m6_an_openai_style_stream_outside_chat_completions_is_skipped_not_passed(stream_proxy):
    status, raw, step = stream_proxy(sl.frames([["hello ", "there"]]), path="/v1/completions")
    assert status == 200 and sl.reassemble(sl.payloads_of(raw), 1)[0][0] == "hello there"
    assert step["action"] == "skipped"
