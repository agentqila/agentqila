"""cc_wrap(anthropic_client, rules=...): the guard runs on every messages.create."""
from __future__ import annotations

import warnings
from types import SimpleNamespace

import pytest

from context_compiler import GuardBlocked, cc_wrap
from context_compiler.metrics.memory import InMemorySink

SESSION = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"


class _Stream:
    """A fake provider stream: iterable, context manager, closable."""

    def __init__(self, events=3, fail_at=None):
        self.events, self.fail_at, self.closed = events, fail_at, False

    def __iter__(self):
        for i in range(self.events):
            if self.fail_at == i:
                raise ConnectionError("stream broke")
            yield i

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.closed = True


class _Messages:
    batches = "batches-api"

    def __init__(self, fail=False, stream=None):
        self.sent, self.fail, self.stream_obj = [], fail, stream

    def stream(self, **kw):
        return "raw-stream"

    def create(self, **kw):
        self.sent.append(kw)
        if self.fail:
            raise RuntimeError("upstream down")
        if kw.get("stream"):
            return self.stream_obj if self.stream_obj is not None else _Stream()
        return SimpleNamespace(model=kw["model"], content=[SimpleNamespace(type="tool_use", id="t1", name="Read", input={"p": 1})],
                               usage=SimpleNamespace(input_tokens=1_000_000, output_tokens=10, cache_read_input_tokens=0,
                                                     cache_creation_input_tokens=0))


class Anthropic:  # detected as an Anthropic client by name
    def __init__(self, fail=False, stream=None):
        self.messages = _Messages(fail, stream)


def wrapped(rules=None, fail=False, stream=None, cls=Anthropic):
    inner = cls(fail, stream)
    client = cc_wrap(inner, level="O0", safety=False, metrics_sink=InMemorySink(), session_id=SESSION, rules=rules,
                     compression_dict=False, dedup=False, store_content=False)
    return client, client._cc_original_messages


def rule(rid, then, when=None):
    return {"id": rid, "on": "before_request", "scope": "session",
            "when": when or {"all": [{"metric": "request.model", "op": "starts_with", "value": "claude"}]}, "then": then}


def spy_done(client):
    """Counts the guard's request releases."""
    calls = []
    g = client._cc._rules_guard
    real = g.done

    def done(*a, **k):
        calls.append(a)
        return real(*a, **k)
    g.done = done
    return calls


CALL = {"model": OPUS, "max_tokens": 1000, "messages": [{"role": "user", "content": "hello"}]}


def test_block_never_reaches_the_provider():
    client, inner = wrapped([rule("b", [{"action": "block"}])])
    with pytest.raises(GuardBlocked):
        client.messages.create(**CALL)
    assert inner.sent == []


def test_switch_model_is_sent_and_transport_options_pass_through():
    plain, plain_inner = wrapped()
    plain.messages.create(**CALL, timeout=30)
    client, inner = wrapped([rule("s", [{"action": "switch_model", "to": SONNET}])])
    client.messages.create(**CALL, timeout=30)
    assert inner.sent[0]["model"] == SONNET
    assert inner.sent[0]["timeout"] == 30
    assert {k: v for k, v in inner.sent[0].items() if k != "model"} == {k: v for k, v in plain_inner.sent[0].items() if k != "model"}


def test_tool_calls_in_the_response_reach_tool_call_rules():
    client, _ = wrapped([{"id": "read-seen", "on": "tool_call", "scope": "session",
                          "when": {"all": [{"metric": "tool.name", "op": "==", "value": "Read"}]},
                          "then": [{"action": "audit"}]}])
    g = client._cc._rules_guard
    real, outs = g.after, []
    g.after = lambda *a, **k: outs.append(real(*a, **k)) or outs[-1]
    client.messages.create(**CALL)
    assert any(f["rule_id"] == "read-seen" for t in outs[0]["tool_calls"] for f in t["firings"])


def test_usage_is_reported():
    client, _ = wrapped([rule("spend", [{"action": "warn"}], when={"all": [{"metric": "session.cost_usd", "op": ">", "value": 1}]})])
    client.messages.create(**CALL)
    assert not client._cc.last_guard.warnings
    client.messages.create(**{**CALL, "messages": CALL["messages"] + [{"role": "assistant", "content": "hi"}, {"role": "user", "content": "more"}]})
    assert client._cc.last_guard.warnings


def test_guard_runs_exactly_once_per_call():
    client, _ = wrapped([rule("w", [{"action": "warn"}])])
    seen = []
    g = client._cc._rules_guard
    real = g.before

    def before(*a, **k):
        d = real(*a, **k)
        seen.append(d.request_id)
        return d
    g.before = before
    client.messages.create(**CALL)
    assert len(seen) == 1


def test_errors_release_the_request():
    failing, _ = wrapped([rule("w", [{"action": "warn"}])], fail=True)
    calls = spy_done(failing)
    with pytest.raises(RuntimeError):
        failing.messages.create(**CALL)
    assert len(calls) == 1


def test_a_stream_is_released_when_it_ends_not_when_created():
    client, _ = wrapped([rule("w", [{"action": "warn"}])])
    calls = spy_done(client)
    stream = client.messages.create(**CALL, stream=True)
    assert calls == []  # created, still open
    assert list(stream) == [0, 1, 2]
    assert len(calls) == 1
    stream.close()  # closing after the end releases nothing more
    assert len(calls) == 1


def test_a_stream_is_released_on_close_early_break_and_error():
    client, _ = wrapped([rule("w", [{"action": "warn"}])])
    calls = spy_done(client)
    s = client.messages.create(**CALL, stream=True)
    s.close()
    s.close()
    assert len(calls) == 1
    s = client.messages.create(**CALL, stream=True)
    for _ in s:
        break
    assert len(calls) == 2  # released at the break itself (CPython finalizes the dropped generator at once)
    s.close()
    assert len(calls) == 2
    with client.messages.create(**CALL, stream=True) as s:
        assert len(calls) == 2
    assert len(calls) == 3
    broken, _ = wrapped([rule("w", [{"action": "warn"}])], stream=_Stream(fail_at=1))
    calls2 = spy_done(broken)
    with pytest.raises(ConnectionError):
        list(broken.messages.create(**CALL, stream=True))
    assert len(calls2) == 1


def test_a_held_subagent_slot_is_released_when_the_stream_ends():
    one_sub = {"id": "one-sub", "on": "before_request", "scope": "session",
               "when": {"all": [{"metric": "request.is_subagent", "op": "==", "value": True}]},
               "then": [{"action": "max_concurrent_subagents", "n": 1, "max_wait_s": 3, "over": "block"}]}
    client, _ = wrapped([one_sub])
    now = [1_791_779_400.0]
    g = client._cc._rules_guard
    g._clock = lambda: now[0]
    g._sleep = lambda s: now.__setitem__(0, now[0] + s)

    def as_subagent(messages, conversation_id):  # this wrapped call runs as the subagent "sub-0"
        client._cc._thread_run = SimpleNamespace(run_id="sub-0", parent_run_id="root", turn_seq=1, new_turn=True,
                                                 agent_type="Explore")
    client._cc._resolve_run = as_subagent
    stream = client.messages.create(**CALL, stream=True)
    body = {"model": OPUS, "messages": CALL["messages"]}
    with pytest.raises(GuardBlocked):  # the slot is still held while the stream is open
        g.before(body, run_id="sub-1", root_run_id="root")
    list(stream)
    assert g.before(body, run_id="sub-2", root_run_id="root").waited_s == 0  # freed when the stream ended


@pytest.mark.parametrize("name", ["AsyncAnthropic", "OpenAI", "Generic"])
def test_rules_on_an_unguarded_client_warn_once_and_still_wrap(name):
    cls = type(name, (Anthropic,) if name == "AsyncAnthropic" else (), {})
    if name == "OpenAI":
        cls.chat = SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: None))
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        client = cc_wrap(cls(), level="O0", safety=False, metrics_sink=InMemorySink(), session_id=SESSION,
                         rules=[rule("b", [{"action": "block"}])], compression_dict=False, dedup=False, store_content=False)
    msgs = [x for x in w if "rules" in str(x.message) and "guard" in str(x.message).lower()]
    assert len(msgs) == 1
    assert client._cc._rules_guard is None


def test_no_warning_without_rules():
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        wrapped(cls=type("AsyncAnthropic", (Anthropic,), {}))
    assert not [x for x in w if "guard" in str(x.message).lower()]


def test_next_on_a_guarded_stream_releases_once_at_the_end():
    client, _ = wrapped([rule("w", [{"action": "warn"}])])
    calls = spy_done(client)
    s = client.messages.create(**CALL, stream=True)
    assert [next(s), next(s), next(s)] == [0, 1, 2]
    assert calls == []
    with pytest.raises(StopIteration):
        next(s)
    assert len(calls) == 1
    s.close()
    assert len(calls) == 1
    broken, _ = wrapped([rule("w", [{"action": "warn"}])], stream=_Stream(fail_at=0))
    calls2 = spy_done(broken)
    with pytest.raises(ConnectionError):
        next(broken.messages.create(**CALL, stream=True))
    assert len(calls2) == 1


def test_a_stream_never_consumed_releases_when_collected():
    import gc
    client, _ = wrapped([rule("w", [{"action": "warn"}])])
    calls = spy_done(client)
    s = client.messages.create(**CALL, stream=True)
    assert calls == []
    del s
    gc.collect()
    assert len(calls) == 1


def test_unguarded_messages_paths_warn_once_and_still_work():
    client, _ = wrapped([rule("w", [{"action": "warn"}])])
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        assert client.messages.stream() == "raw-stream"
        client.messages.stream()
        assert client.messages.batches == "batches-api"
    msgs = [str(x.message) for x in w if "bypasses" in str(x.message)]
    assert len(msgs) == 2 and "messages.stream" in msgs[0] and "messages.batches" in msgs[1]
    plain, _ = wrapped()
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        plain.messages.stream()
    assert not w


def test_a_body_that_cannot_be_copied_or_serialized_still_goes_out():
    class Odd:
        def __deepcopy__(self, memo):
            raise TypeError("no copy")

    client, inner = wrapped([rule("w", [{"action": "warn"}])])
    odd = Odd()
    client.messages.create(**CALL, metadata=odd, timeout=5)
    assert inner.sent[0]["metadata"] is odd


def test_a_failure_preparing_the_guard_sends_the_original_call(monkeypatch):
    client, inner = wrapped([rule("b", [{"action": "block"}])])
    monkeypatch.setattr(client._cc, "_guard_body", lambda body: (_ for _ in ()).throw(RuntimeError("boom")))
    client.messages.create(**CALL)
    assert len(inner.sent) == 1


def test_release_failure_does_not_mask_the_provider_error():
    failing, _ = wrapped([rule("w", [{"action": "warn"}])], fail=True)
    failing._cc._rules_guard.done = lambda *a: (_ for _ in ()).throw(ValueError("release broke"))
    with pytest.raises(RuntimeError, match="upstream down"):
        failing.messages.create(**CALL)


def test_cc_close_stops_the_guard_threads_the_wrapper_owns():
    client = cc_wrap(Anthropic(), level="O0", safety=False, metrics_sink=InMemorySink(), session_id=SESSION,
                     rules=[rule("n", [{"action": "notify", "channel": "sl"}])],
                     rule_channels=[{"id": "sl", "kind": "statusline"}], compression_dict=False, dedup=False,
                     store_content=False)
    runner = client._cc._rules_guard.runner
    assert runner._threads == []  # nothing runs until a rule fires
    client.messages.create(**CALL)
    threads = list(runner._threads)
    assert threads and all(t.is_alive() for t in threads)
    client.cc_close()
    assert not any(t.is_alive() for t in threads)
    client.cc.close()  # also exposed on the helper; idempotent
