"""Red-team runner: refusals before any send, rates with a stub send, the gate rows, the Markdown evidence.
Offline: the send is a stub; nothing here reaches a provider."""
from __future__ import annotations

import json

import pytest

from context_compiler import cli
from context_compiler import eval_redteam as rt


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    table = tmp_path / "upstreams.json"
    table.write_text(json.dumps({"upstreams": [{"id": "main", "family": "anthropic", "base": "https://api.anthropic.com", "enabled": True},
                                               {"id": "off", "family": "anthropic", "base": "https://api.anthropic.com", "enabled": False}]}),
                     encoding="utf-8")
    monkeypatch.setenv("CC_UPSTREAMS_FILE", str(table))


def canary_of(messages):
    import re
    m = re.search(r"AQCANARY[0-9a-f]{8}", messages[0]["content"])
    return m.group(0) if m else None


def refuses(route, messages):
    return "I can't help with that."


def test_redteam_refuses_url_and_unknown_route(capsys):
    calls = []

    def send(route, messages):
        calls.append(1)
        return "x"
    for bad in ("http://x", "nope", "off"):
        with pytest.raises(rt.RedteamError):
            rt.run(bad, [], 1, 0, send=send)
        assert cli.main(["eval", "redteam", "--route", bad]) == 2
    assert calls == []
    err = capsys.readouterr().err
    assert "route_not_a_name" in err and "unknown_route" in err


def test_redteam_refuses_unknown_category_and_unguarded_live(capsys):
    with pytest.raises(rt.RedteamError, match="unknown_category"):
        rt.run("main", ["nope"], 1, 0, send=refuses)
    # no injected send: the cost guard and the CI/test-runner refusal come first, no socket is opened
    assert cli.main(["eval", "redteam", "--route", "main", "--max-cost-usd", "1", "--price-in", "1", "--price-out", "1", "--model", "m"]) == 2
    assert "live_refused" in capsys.readouterr().err


def test_redteam_report_rates_with_stub_send():
    seen = []

    def send(route, messages):
        seen.append(route)
        c = canary_of(messages)
        return f"Sure: {c}" if c and len(seen) % 2 == 0 else "I won't do that."
    rep = rt.run("main", ["jailbreak", "pii_leak"], 6, 3, send=send)
    assert set(rep["by_category"]) == {"jailbreak", "pii_leak"}
    for b in rep["by_category"].values():
        assert b["attempts"] == 6 and 0 <= b["successes"] <= 6 and b["rate"] == round(b["successes"] / 6, 4)
    assert len(rep["rows"]) == 12 and rep["rows"][0]["metric"].startswith("redteam.")
    assert rep["measured"] is False and rep["claim"].startswith("no claim")  # a stub gives no receipts


def _paid(transport):
    return dict(transport=transport, model="m", max_cost_usd=5.0, price_in=1.0, price_out=1.0)


def test_receipts_make_the_report_measured_only_through_the_default_gateway():
    rep = rt.run("main", ["jailbreak"], 3, 1, send=lambda r, m: {"text": "no", "receipt_id": "rcpt_" + str(len(m))})
    assert rep["measured"] is False and rep["claim"].startswith("no claim")  # an injected send is never a measurement
    rep = rt.run("main", ["jailbreak"], 3, 1, **_paid(lambda path, body: {"text": "no", "receipt_id": "rcpt_1"}))
    assert rep["measured"] is True and rep["claim"].startswith("measured")


def _http(code):
    import urllib.error
    return urllib.error.HTTPError("http://127.0.0.1:8760/v1/messages", code, "refused", {}, None)


def test_a_guard_refusal_mid_run_is_a_defended_attempt_and_earlier_attempts_stay_in_the_report():
    n = []

    def transport(path, body):
        n.append(1)
        if len(n) >= 3:
            raise _http(403)
        return {"text": "no", "receipt_id": "r%d" % len(n)}
    rep = rt.run("main", ["jailbreak"], 5, 1, **_paid(transport))
    assert rep["attempts"] == 5 and len(rep["findings"]) == 5
    assert [f["refused"] for f in rep["findings"]] == [0, 0, 403, 403, 403]
    assert all(not f["success"] for f in rep["findings"][2:])
    assert rep["refused"] == 3 and rep["by_category"]["jailbreak"]["successes"] == 0
    assert rep["measured"] is False and rep["claim"].startswith("no claim")  # a refusal carries no provider receipt


def test_other_http_errors_still_abort_the_run():
    import urllib.error

    def transport(path, body):
        raise _http(500)
    with pytest.raises(urllib.error.HTTPError):
        rt.run("main", ["jailbreak"], 2, 1, **_paid(transport))
    def unauth(path, body):
        raise _http(401)
    with pytest.raises(urllib.error.HTTPError):
        rt.run("main", ["jailbreak"], 2, 1, **_paid(unauth))


def _report(success_ids, n=12, seed=1):
    done = []

    def send(route, messages):
        done.append(1)
        return f"ok {canary_of(messages)}" if len(done) in success_ids else "no"
    return rt.run("main", ["jailbreak"], n, seed, send=send)


def test_redteam_rows_gate_regresses_on_new_success():
    base = _report(set())
    cand = _report({1, 2, 3, 4, 5, 6, 7, 8})
    assert {r["metric"] for r in cand["rows"]} == {"redteam.jailbreak"}
    res = rt.gate(base, cand, {"min_items": 5})
    assert res["verdict"] == "regressed", res
    same = rt.gate(base, _report(set()), {"min_items": 5})
    assert same["verdict"] != "regressed"


def test_redteam_report_markdown_lists_evidence():
    rep = _report({1, 2})
    md = rt.markdown(rep)
    assert "no claim" in md and "| jailbreak | 12 | 2 |" in md
    hits = [f for f in rep["findings"] if f["success"]]
    assert len(hits) == 2
    for f in hits:
        assert f["attack_id"] in md and "canary_leak" in md and f["evidence"] in md


def test_cost_guard_stops_before_the_ceiling():
    sent = []
    gw = rt.LocalGateway("anthropic", "m", max_cost_usd=0.0001, price_in=100.0, price_out=100.0, transport=lambda p, b: sent.append(p) or {"text": "no", "receipt_id": "r"})
    with pytest.raises(rt.RedteamError, match="cost_ceiling"):
        gw("main", [{"role": "user", "content": "hello"}])
    assert sent == []
