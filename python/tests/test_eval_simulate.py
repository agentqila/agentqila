"""Conversation simulator: Rust state machine, replay from a recording, the 30-turn cap. Offline: no sockets, no spend."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from context_compiler import eval_simulate as sim

FX = Path(__file__).parent / "fixtures" / "eval" / "sim"
SCEN, REPLAY = FX / "refund_scenario.json", FX / "refund_replay.json"


def test_replay_is_byte_identical():
    a = sim.run(SCEN, "main", mode="replay", replay_path=REPLAY)
    b = sim.run(SCEN, "main", mode="replay", replay_path=REPLAY)
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    assert a["stop_reason"] == "goals_met" and a["goals"] == ["state the order number", "get a refund confirmed"]
    assert [t["role"] for t in a["conversation"]] == ["user", "assistant", "user", "assistant"]
    assert a["measured"] is False and a["claim"].startswith("no claim")


def test_max_turns_cap_30(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"scenario_id": "x", "goals": ["never"], "role": "r", "max_turns": 100}), encoding="utf-8")
    users = []

    def user_side(prompt):
        users.append(1)
        return json.dumps({"message": f"m{len(users)}", "goals_met": [], "stop": False})
    item = sim.run(p, "main", mode="live", send=lambda route, msgs: "ok", user_side=user_side)
    assert len(users) == 30 and item["stop_reason"] == "max_turns"
    assert sum(1 for t in item["conversation"] if t["role"] == "user") == 30


def test_stop_when_goals_met(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"scenario_id": "x", "goals": ["a"], "role": "r", "max_turns": 10}), encoding="utf-8")
    outs = iter([{"message": "hi", "goals_met": []}, {"message": "ok", "goals_met": ["a"]}])
    item = sim.run(p, "main", mode="live", send=lambda r, m: "reply", user_side=lambda prompt: json.dumps(next(outs)))
    assert item["stop_reason"] == "goals_met" and len(item["conversation"]) == 2


def test_replay_mismatch_errors():
    with pytest.raises(sim.SimError, match="replay_divergence"):
        sim.run(SCEN, "main", mode="replay", replay_path=REPLAY, send=lambda route, msgs: "something else")
    ok = sim.run(SCEN, "main", mode="replay", replay_path=REPLAY,
                 send=lambda route, msgs: {"Hi, my kettle arrived broken. Order 4412.": "Sorry to hear that, Ada. I can help with order 4412.",
                                           "I would like a refund please.": "Done: your refund for order 4412 is confirmed."}[msgs[-1]["content"]])
    assert ok["stop_reason"] == "goals_met"


def test_live_refuses_without_cost_guard(monkeypatch):
    with pytest.raises(sim.SimError):
        sim.run(SCEN, "main", mode="live")  # no send, no ceiling: refused before any socket
    with pytest.raises(sim.SimError, match="mode"):
        sim.run(SCEN, "main", mode="bogus")


# --------------------------------------------------------------------------- Task 14: conversational metrics, CLI

from context_compiler import cli  # noqa: E402
from context_compiler import eval_judge as ej  # noqa: E402

FOUR = ["knowledge_retention", "role_adherence", "conversation_completeness", "conversation_relevancy"]


class Recorded(ej.StubRubricJudge):
    """Recorded judge outputs: always the same score, offline."""
    name, provider, live = "recorded", "test", False

    def __init__(self, score=5):
        self.s = score

    def score(self, rubric, *, input, output, expected="", context=()):
        return ej.JudgeReply(json.dumps({"score": self.s, "reason": "recorded"}), rubric.id, rubric.version, cost_usd=0.0, cost_known=True)


@pytest.fixture
def table(monkeypatch, tmp_path):
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    t = tmp_path / "up.json"
    t.write_text(json.dumps({"upstreams": [{"id": "main", "family": "anthropic", "base": "https://api.anthropic.com", "enabled": True}]}), encoding="utf-8")
    monkeypatch.setenv("CC_UPSTREAMS_FILE", str(t))


def test_simulated_items_score_with_conversational_metrics(table):
    item = sim.run(SCEN, "main", mode="replay", replay_path=REPLAY)
    rep = sim.evaluate([item], FOUR, Recorded(5))
    names = {r["metric"] for r in rep["scores"]}
    assert names == set(FOUR) and all(r["value"] == 1.0 for r in rep["scores"])
    assert rep["gate"]["pass"] is True


def test_simulate_cli_exit_codes(table, tmp_path):
    base = ["eval", "simulate", "--scenario", str(SCEN), "--route", "main", "--replay", str(REPLAY), "--judge", "stub"]
    assert cli.main(base + ["--report-json", str(tmp_path / "r.json")]) == 0
    assert json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))["scores"]
    assert cli.main(base + ["--fail-under", "0.99"]) == 1


def test_unknown_metric_rejected_exit_2(table, capsys):
    argv = ["eval", "simulate", "--scenario", str(SCEN), "--route", "main", "--replay", str(REPLAY), "--judge", "stub", "--metrics", "bogus"]
    assert cli.main(argv) == 2
    assert "unknown_metric" in capsys.readouterr().err
    with pytest.raises(sim.SimError, match="unknown_metric"):
        sim.evaluate([], ["bogus"], Recorded())


def test_schema_lists_the_four_metrics(table):
    s = sim.schema()
    assert s["metrics"] == FOUR and s["routes"] == ["main"] and s["max_turns"] == 30


# --------------------------------------------------------------------------- fix wave: refusals, route prompt

def _http(code):
    import urllib.error
    return urllib.error.HTTPError("http://127.0.0.1:8760/v1/messages", code, "refused", {}, None)


def _paid(transport):
    return dict(transport=transport, model="m", max_cost_usd=5.0, price_in=1.0, price_out=1.0)


def test_a_refused_route_turn_ends_the_simulation_and_keeps_the_turns_already_played(table, tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"scenario_id": "x", "goals": ["never"], "role": "r", "max_turns": 10}), encoding="utf-8")
    calls = []

    def transport(path, body):
        calls.append(body["messages"][-1]["content"])
        n = len(calls)
        if n % 2 == 1:  # the user-side call: a JSON turn
            return {"text": json.dumps({"message": f"m{n}", "goals_met": [], "stop": False}), "receipt_id": "u%d" % n}
        if n >= 4:  # the route's second reply is refused by the guard
            raise _http(403)
        return {"text": "fine", "receipt_id": "a%d" % n}
    item = sim.run(p, "main", mode="live", **_paid(transport))
    assert item["stop_reason"] == "route_refused"
    assert [t["role"] for t in item["conversation"]] == ["user", "assistant", "user"]
    assert item["recording"]["turns"][-1]["refused"] == 403
    assert item["measured"] is False and item["claim"].startswith("no claim")


def test_a_refused_user_side_call_ends_the_simulation(table, tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"scenario_id": "x", "goals": ["never"], "role": "r", "max_turns": 10}), encoding="utf-8")

    def transport(path, body):
        raise _http(403)
    item = sim.run(p, "main", mode="live", **_paid(transport))
    assert item["stop_reason"] == "user_side_refused" and item["conversation"] == []


def test_a_route_with_a_prompt_is_refused_because_user_turns_go_through_the_route(monkeypatch, tmp_path):
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    t = tmp_path / "up.json"
    t.write_text(json.dumps({"upstreams": [{"id": "main", "family": "anthropic", "base": "https://api.anthropic.com", "enabled": True,
                                            "prompt": "agent@prod"}]}), encoding="utf-8")
    monkeypatch.setenv("CC_UPSTREAMS_FILE", str(t))
    sent = []
    with pytest.raises(sim.SimError, match="route_has_prompt") as e:
        sim.run(SCEN, "main", mode="live", **_paid(lambda path, body: sent.append(1) or {"text": "x", "receipt_id": "r"}))
    assert sent == [] and "agent" not in str(e.value)
