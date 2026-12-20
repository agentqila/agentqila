"""Cache-miss guard through the proxy path (fake upstream): warn / block / confirm header / off / `ours` never
configurable / unpriced model / unpredicted miss. The prediction and the decision are Rust's (cc_rules::cache_guard,
table tests there); this checks the proxy maps the outcome: trace step, row, guard event, refusal, forwarded bytes."""
import json

import pytest

from context_compiler import cache_guard as cg
# the fake upstream, trace sink and proxy fixtures of the guard tests
from test_proxy_guard import (HDR, OPUS, REPLY, SONNET, FakePg, _Up, _post, _req, _settled, _steps, live,  # noqa: F401
                              proxy)

BIG = 400_000  # tokens the provider cached for the first request (reported by its usage)


def _reply(read=0, write=BIG, model=SONNET):
    return {**REPLY, "model": model, "usage": {"input_tokens": 12, "cache_read_input_tokens": read,
                                               "cache_creation_input_tokens": write, "output_tokens": 5}}


def _cached(system="You are Claude Code.", model=SONNET, tail="go on"):
    """A request with a prompt-cache breakpoint on the system prompt and on the last message."""
    return {"model": model, "max_tokens": 64, "stream": False,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "tools": [{"name": "Bash", "input_schema": {"type": "object"}}],
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "run the server tests", "cache_control": {"type": "ephemeral"}}]},
                {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
                {"role": "user", "content": tail}]}


@pytest.fixture
def rows(live):
    """Capture the rows the proxy writes to cc_cache_misses."""
    proxy, addr, sink, pg, push = live
    got = []
    pg.emit_cache_miss = got.append
    return got


def _detail(step):
    d = step["detail"]
    return json.loads(d) if isinstance(d, str) else d


def _use(proxy, monkeypatch, action):
    monkeypatch.setattr(proxy, "CACHE_GUARD", cg.CacheMissGuard(action, alert_usd=0.5))


def test_warn_records_cause_cost_row_and_alert_and_forwards(live, rows, monkeypatch):
    proxy, addr, sink, pg, push = live
    _use(proxy, monkeypatch, "warn")
    _Up.replies[:] = [_reply(), _reply()]
    s1, _ = _post(addr, _cached(), HDR)
    s2, _ = _post(addr, _cached(system="SYSTEM-MARKER-XYZ"), HDR)
    assert s1 == s2 == 200 and len(_Up.bodies) == 2
    assert _settled(proxy, 2)
    step = [r for r in _steps(sink, "cache_guard") if r][-1]
    assert step["action"] == "applied" and "system_changed" in step["decision"]
    d = _detail(step)
    assert d["cause"] == "system_changed" and d["action"] == "warned" and d["prefix_tokens"] > 100_000
    assert d["est_usd"] > 0.5 and d["priced"] is True
    # the first request is a recorded first_request (no extra cost), the second the miss
    assert [(r["cause"], r["action"]) for r in rows] == [("first_request", "allowed"), ("system_changed", "warned")]
    assert rows[1]["est_usd"] > 0.5 and rows[1]["prefix_tokens"] > 100_000
    # no content in any recorded row or step
    blob = json.dumps(rows) + json.dumps(list(sink.rows))
    assert "SYSTEM-MARKER-XYZ" not in blob and "You are Claude Code" not in blob
    alerts = [e for e in pg.guard_events if e["kind"] == "cache_miss"]
    assert len(alerts) == 1 and alerts[0]["action"] == "warn" and alerts[0]["usd"] > 0.5


def test_block_answers_409_without_content_then_confirm_header_proceeds(live, rows, monkeypatch):
    proxy, addr, sink, pg, push = live
    _use(proxy, monkeypatch, "block_above_usd=0.5")
    _Up.replies[:] = [_reply(), _reply()]
    assert _post(addr, _cached(), HDR)[0] == 200
    changed = _cached(system="SECRET-SYSTEM-TEXT changed")
    status, body = _post(addr, changed, HDR)
    assert status == 409 and len(_Up.bodies) == 1  # nothing reached the provider
    err = json.loads(body)["error"]
    assert err["code"] == "cache_miss_cost" and err["cause"] == "system_changed" and err["est_usd"] > 0.5
    assert "SECRET-SYSTEM-TEXT" not in body.decode() and "X-CC-Confirm-Cache-Miss: 1" in err["message"]
    # the retry with the header goes through; the next identical request is a hit again
    status, _ = _post(addr, changed, {**HDR, "X-CC-Confirm-Cache-Miss": "1"})
    assert status == 200 and len(_Up.bodies) == 2
    assert _post(addr, changed, HDR)[0] == 200
    assert _settled(proxy, 4)
    acts = [(r["cause"], r["action"]) for r in rows]
    assert ("system_changed", "blocked") in acts and ("system_changed", "confirmed") in acts
    blocked = [r for r in _steps(sink, "cache_guard") if r and r["action"] == "blocked"]
    assert blocked and _detail(blocked[0])["cause"] == "system_changed"
    assert any(e["kind"] == "cache_miss" and e["action"] == "block" for e in pg.guard_events)


def test_block_never_applies_below_the_limit_or_to_the_first_request(live, rows, monkeypatch):
    proxy, addr, sink, pg, push = live
    _use(proxy, monkeypatch, "block_above_usd=0")
    _Up.replies[:] = [_reply(write=1000), _reply(write=1000)]
    assert _post(addr, _cached(), HDR)[0] == 200  # first_request: never blocked, even at a limit of 0
    assert _post(addr, _cached(system="changed"), HDR)[0] == 409  # 1000 tokens cost more than $0: blocked
    _use(proxy, monkeypatch, "block_above_usd=5")
    _Up.replies[:] = [_reply(write=1000), _reply(write=1000)]
    assert _post(addr, _cached(system="other"), {"x-claude-code-session-id": "5d6e7a8b-1b7d-4e8a-9c0f-3f2a9c4e9c01"})[0] == 200
    assert _post(addr, _cached(system="other 2"), {"x-claude-code-session-id": "5d6e7a8b-1b7d-4e8a-9c0f-3f2a9c4e9c01"})[0] == 200
    assert _settled(proxy, 4)
    assert [r["action"] for r in rows if r["cause"] == "system_changed"] == ["blocked", "warned"]


def test_off_records_nothing_and_never_blocks(live, rows, monkeypatch):
    proxy, addr, sink, pg, push = live
    _use(proxy, monkeypatch, "off")
    _Up.replies[:] = [_reply(), _reply()]
    assert _post(addr, _cached(), HDR)[0] == 200
    assert _post(addr, _cached(system="changed"), HDR)[0] == 200 and len(_Up.bodies) == 2
    assert _settled(proxy, 2)
    assert not [r for r in rows if r["cause"] == "system_changed"]
    assert not [e for e in pg.guard_events if e["kind"] == "cache_miss"]


def test_unpriced_model_is_flagged_and_never_blocked(live, rows, monkeypatch):
    proxy, addr, sink, pg, push = live
    _use(proxy, monkeypatch, "block_above_usd=0.01")
    m = "mystery-model-9"
    _Up.replies[:] = [_reply(model=m), _reply(model=m)]
    assert _post(addr, _cached(model=m), HDR)[0] == 200
    assert _post(addr, _cached(model=m, system="changed"), HDR)[0] == 200
    assert _settled(proxy, 2)
    miss = [r for r in rows if r["cause"] == "system_changed"][0]
    assert miss["est_usd"] is None and miss["priced"] is False and miss["action"] == "warned"


def test_a_hit_records_nothing(live, rows, monkeypatch):
    proxy, addr, sink, pg, push = live
    _use(proxy, monkeypatch, "warn")
    _Up.replies[:] = [_reply(), _reply(read=BIG, write=200)]
    assert _post(addr, _cached(), HDR)[0] == 200
    assert _post(addr, _cached(), HDR)[0] == 200
    assert _settled(proxy, 2)
    assert [r["cause"] for r in rows] == ["first_request"]


def test_a_miss_the_usage_shows_but_was_not_predicted_is_recorded_unknown(live, rows, monkeypatch):
    proxy, addr, sink, pg, push = live
    _use(proxy, monkeypatch, "warn")
    _Up.replies[:] = [_reply(), _reply(read=0, write=BIG)]  # same request twice, yet the provider rewrote it
    assert _post(addr, _cached(), HDR)[0] == 200
    assert _post(addr, _cached(), HDR)[0] == 200
    assert _settled(proxy, 2)
    assert [(r["cause"], r["action"]) for r in rows] == [("first_request", "allowed"), ("unknown", "observed")]
    assert rows[1]["prefix_tokens"] == BIG


# -- `ours`: an AgentQila step rewrites a prefix the provider holds warm -------------------------------------


def _tool_request(output):
    return {"model": SONNET, "max_tokens": 64, "stream": False,
            "system": [{"type": "text", "text": "You are Claude Code.", "cache_control": {"type": "ephemeral"}}],
            "tools": [{"name": "Bash", "input_schema": {"type": "object"}}],
            "messages": [
                {"role": "user", "content": "run it"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": "Bash",
                                                    "input": {"command": "ls"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": output,
                                              "cache_control": {"type": "ephemeral"}}]},
            ]}


def _compress_from_second_request(proxy, monkeypatch, identity=True):
    """Our compression leaves the first request alone and squeezes the tool output from the second one on.
    `identity`: it changes nothing else (the real compressor, `identity=False`, returns the original bytes of a text
    it gains nothing on, so only the fake's squeeze differs)."""
    real = proxy.cc.intercept_value
    state = {"on": False}

    def fake(text, *a, **k):
        out = str(text) if identity else real(text, *a, **k)
        return (str(out) + " [squeezed]") if state["on"] and "TOOLOUT" in str(text) else out
    monkeypatch.setattr(proxy.cc, "intercept_value", fake)
    return state


@pytest.mark.parametrize("action", ["warn", "off", "block_above_usd=0"])
def test_ours_is_never_configurable_the_original_prefix_is_sent(live, rows, monkeypatch, action):
    proxy, addr, sink, pg, push = live
    _use(proxy, monkeypatch, action)
    monkeypatch.setattr(proxy, "_revert_safe", lambda *a: True)  # nothing in this request needed a privacy control
    state = _compress_from_second_request(proxy, monkeypatch)
    _Up.replies[:] = [_reply(), _reply(read=BIG, write=10)]
    first = _tool_request("TOOLOUT " * 50)
    assert _post(addr, first, HDR)[0] == 200
    state["on"] = True
    second = _tool_request("TOOLOUT " * 50)
    second["messages"].append({"role": "assistant", "content": [{"type": "text", "text": "done"}]})
    second["messages"].append({"role": "user", "content": "thanks"})
    original_bytes = json.dumps(second).encode()
    assert _post(addr, second, HDR)[0] == 200
    assert _settled(proxy, 2)
    sent = _Up.bodies[1]
    assert b"[squeezed]" not in sent  # the compressed prefix did not go out
    assert json.loads(sent)["messages"][2] == second["messages"][2]
    assert sent == original_bytes
    ours = [r for r in rows if r["cause"] == "ours"]
    assert [r["action"] for r in ours] == ["reverted"] and ours[0]["est_usd"] > 0.5
    step = [r for r in _steps(sink, "cache_guard") if r][-1]
    assert _detail(step)["cause"] == "ours" and _detail(step)["action"] == "reverted"


def test_ours_is_kept_not_reverted_when_a_privacy_control_acted(live, rows, monkeypatch):
    proxy, addr, sink, pg, push = live
    _use(proxy, monkeypatch, "block_above_usd=0")
    # the default fixture has PII redaction on, so the original bytes may not be sent: recorded, never blocked
    state = _compress_from_second_request(proxy, monkeypatch, identity=False)
    _Up.replies[:] = [_reply(), _reply(read=BIG, write=10)]
    assert _post(addr, _tool_request("TOOLOUT " * 50), HDR)[0] == 200
    state["on"] = True
    second = _tool_request("TOOLOUT " * 50)
    second["messages"] += [{"role": "assistant", "content": [{"type": "text", "text": "done"}]},
                           {"role": "user", "content": "thanks"}]
    assert _post(addr, second, HDR)[0] == 200  # not a 409 even with block_above_usd=0
    assert _settled(proxy, 2)
    assert b"[squeezed]" in _Up.bodies[1]
    assert [(r["cause"], r["action"]) for r in rows if r["cause"] == "ours"] == [("ours", "kept")]


def test_bad_action_setting_falls_back_to_warn():
    g = cg.CacheMissGuard("block_above_usd=banana")
    assert g.policy == "warn" and "banana" in g.config_error or "number" in g.config_error
    assert cg.CacheMissGuard("").policy == "warn"
    assert cg.CacheMissGuard("OFF").policy == "off"
    assert cg.CacheMissGuard("block_above_usd=2").policy == "block_above_usd=2"


def test_confirm_header_parsing():
    assert cg.confirmed([("x-cc-confirm-cache-miss", "1")]) and cg.confirmed({"X-CC-Confirm-Cache-Miss": "1"})
    assert not cg.confirmed([("X-CC-Confirm-Cache-Miss", "0")]) and not cg.confirmed([])


# -- steps that gain nothing send the client's exact bytes ---------------------------------------------------------


def test_a_conversation_of_no_op_steps_sends_the_clients_bytes_and_the_guard_predicts_a_hit(live, rows, monkeypatch):
    proxy, addr, sink, pg, push = live
    _use(proxy, monkeypatch, "block_above_usd=0")
    _Up.bodies.clear()
    _Up.replies[:] = [_reply(), _reply(read=BIG, write=200)]
    first = _cached()
    second = _cached()
    second["messages"] += [{"role": "assistant", "content": [{"type": "text", "text": "done"}]},
                           {"role": "user", "content": "thanks"}]
    sent_by_client = [json.dumps(first).encode(), json.dumps(second).encode()]  # spaced, as a non-compact client
    assert _post(addr, first, HDR)[0] == 200
    assert _post(addr, second, HDR)[0] == 200  # not a 409 even with block_above_usd=0: it is a hit
    assert _settled(proxy, 2)
    assert _Up.bodies[-2:] == sent_by_client  # byte for byte: no re-serialisation, no appended newline
    assert [r["cause"] for r in rows] == ["first_request"]  # the second turn was predicted warm


def test_the_proxy_records_the_requests_compression_scope_content_free(live, rows, monkeypatch):
    proxy, addr, sink, pg, push = live
    _use(proxy, monkeypatch, "warn")
    _Up.replies[:] = [_reply()]
    assert _post(addr, _cached(), HDR)[0] == 200
    assert _settled(proxy, 1)
    row = [r for r in sink.rows if r["component"] == "usage_record"][-1]
    rec = _detail(row)["compression_scope"]
    assert rec["total"]["bytes_before"] == rec["total"]["bytes_after"] > 0  # nothing changed: the same bytes
    assert rec["parts"]["tools"]["bytes_before"] > 0 and rec["parts"]["tools"]["compiler_scope"] is False
    assert "run the server tests" not in json.dumps(rec)
