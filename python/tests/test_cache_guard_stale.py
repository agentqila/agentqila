"""One source of truth for "is the cache warm or cold": stale-result truncation acts on the cache-miss guard's own
prediction (cc-rules cache_guard), not on a tracker of its own. A conversation the guard predicts as ttl_expired lets
the step cut (cold); a warm one is left alone; and a cut that would change a warm prefix is the guard's `ours` miss."""
import json

from context_compiler import cache_guard as cg
from context_compiler import pipeline_steps
from test_stale_truncate_proxy import _convo


class _Trace:
    def step(self, *a, **k):
        pass


def _request(turns):
    body = _convo(turns)
    last = body["messages"][-1]["content"][-1]
    last["cache_control"] = {"type": "ephemeral"}
    return body


def _bytes(d):
    return json.dumps(d, separators=(",", ":")).encode()


def _run_step(guard, data, conv, now):
    settings = pipeline_steps.stale_settings({"CC_STALE_TRUNCATE": "on", "CC_STALE_TRUNCATE_ON_RISK": "warn", "CC_STALE_TRUNCATE_MAX_EXTRA_USD": "0"})
    truncator = _run_step.truncator
    signal = guard.stale_signal(conv, data, now=now)
    rep = pipeline_steps.stale_truncate_step(_Trace(), truncator, settings, signal, data, conv, "", now)
    return signal, rep


_run_step.truncator = None


def _fresh():
    _run_step.truncator = pipeline_steps.make_stale_truncator()
    g = cg.CacheMissGuard(action="warn", alert_usd=1.0)
    first = _request(8)
    assert g.check("c", _bytes(first), now=1000.0).predicted  # first request
    g.commit("c")
    g.observe_usage("c", "claude-sonnet-4-5", 0, 40000, 0)
    return g, first


def test_a_warm_conversation_is_not_cut():
    g, _ = _fresh()
    data = _request(9)
    before = _bytes(data)
    signal, rep = _run_step(g, data, "c", 1030.0)
    assert (signal["state"], signal["cause"]) == ("warm", "hit")
    assert rep["action"] != "applied" and _bytes(data) == before


def test_a_ttl_expired_conversation_is_cut_and_the_guard_does_not_call_it_ours():
    g, _ = _fresh()
    data = _request(9)
    signal, rep = _run_step(g, data, "c", 1000.0 + 400.0)  # past the 5 minute lifetime: cold
    assert (signal["state"], signal["cause"]) == ("cold", "ttl_expired")
    assert rep["action"] == "applied" and rep["cuts"], rep
    o = g.check("c", _bytes(data), now=1400.0)
    assert o.predicted and o["cause"] == "ttl_expired"  # the miss was coming anyway: not ours


def test_a_cut_of_a_warm_prefix_is_ours_and_reverted():
    g, _ = _fresh()
    orig = _request(9)
    cut = json.loads(json.dumps(orig))
    block = cut["messages"][2]["content"][0]  # an old tool result, inside the warm prefix
    block["content"] = block["content"][:200] + " [cc:truncated]"
    o = g.check("c", _bytes(cut), orig=_bytes(orig), can_revert=True, now=1030.0)
    assert o["cause"] == "ours" and o.revert
