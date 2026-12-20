"""Metric parity harness (Confident AI parity, slice 3): offline, from recorded judge outputs. Statistics are Rust's."""
from __future__ import annotations

import datetime
import json
import time
from pathlib import Path

import pytest

from context_compiler import cli
from context_compiler import eval_parity as ep

FIXTURE = Path(__file__).parent / "fixtures" / "eval" / "parity" / "recorded.jsonl"


@pytest.fixture(autouse=True)
def _never_the_real_database(monkeypatch):
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)


def _write(tmp_path, rows):
    p = tmp_path / "r.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return p


def _row(i, de, raw, m="m"):
    return {"item_id": f"i{i}", "metric": m, "deepeval_score": de, "deepeval_threshold": 0.5,
            "aq_raw_judge_output": raw, "aq_threshold": 0.5}


def test_offline_parity_is_always_unmeasured():
    res = ep.run_offline(FIXTURE)
    assert res["mode"] == "offline"
    assert len(res["metrics"]) == 4
    assert all(m["status"] == "unmeasured" for m in res["metrics"])
    assert all(m["status_reason"] == "not_live" for m in res["metrics"])
    assert "NaN" not in json.dumps(res)


def test_a_fixture_claiming_live_with_n30_still_cannot_measure(tmp_path):
    rows = [{"run": {"live": True}}] + [_row(i, i / 40, '{"score": %d}' % (1 + i % 5)) for i in range(40)]
    res = ep.run_offline(_write(tmp_path, rows))
    assert res["metrics"][0]["n"] == 40
    assert res["metrics"][0]["status"] == "unmeasured"


def test_offline_recomputes_from_raw_judge_output(tmp_path):
    # the fixture's own aq numbers are ignored: only aq_raw_judge_output counts, parsed by Rust (1..5 -> 0..1)
    rows = [dict(_row(i, i / 10, '{"score": %d}' % (i + 1)), aq_score=0.0, aq_value=0.0) for i in range(5)]
    res = ep.run_offline(_write(tmp_path, rows))
    assert res["metrics"][0]["spearman"] == pytest.approx(1.0)
    assert ep.aq_score('x {"score": 4, "reason": "r"}') == 0.75
    assert ep.aq_score("no verdict") is None
    assert ep.aq_score(None) is None
    # reversed raw outputs flip the correlation: it really follows the raw text
    rev = [_row(i, i / 10, '{"score": %d}' % (5 - i)) for i in range(5)]
    assert ep.run_offline(_write(tmp_path, rev))["metrics"][0]["spearman"] == pytest.approx(-1.0)


def test_unparseable_judge_output_is_excluded_and_counted():
    res = ep.run_offline(FIXTURE)
    faith = next(m for m in res["metrics"] if m["metric"] == "faithfulness")
    assert (faith["n"], faith["excluded_unscored"], faith["n_rows"]) == (9, 1, 10)
    relevancy = next(m for m in res["metrics"] if m["metric"] == "answer_relevancy")
    assert (relevancy["n"], relevancy["excluded_unscored"]) == (9, 1)
    assert all(m["excluded_unscored"] == 0 for m in res["metrics"] if m["metric"] in ("context_precision", "task_completion"))


def test_bad_files_are_named_errors(tmp_path):
    with pytest.raises(ValueError, match="unreadable_file"):
        ep.run_offline(tmp_path / "nope.jsonl")
    bad = tmp_path / "bad.jsonl"
    bad.write_text("{not json\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid_json"):
        ep.run_offline(bad)
    with pytest.raises(ValueError, match="duplicate_item_id"):
        ep.run_offline(_write(tmp_path, [_row(1, 0.1, '{"score":3}'), _row(1, 0.2, '{"score":4}')]))


def test_cli_parity_runs_offline_and_prints_no_numbers(tmp_path, capsys):
    out = tmp_path / "o.json"
    assert cli.main(["eval", "parity", str(FIXTURE), "--out", str(out)]) == 0
    text = capsys.readouterr().out
    assert "unmeasured" in text and "spearman" not in text.lower()
    written = json.loads(out.read_text())
    assert written["mode"] == "offline" and written["no_claim"] is True and written["synthetic"] is True
    assert cli.main(["eval", "parity", str(tmp_path / "missing.jsonl")]) == 2


def _live_rows(n, metric="m", receipts=False):
    rows = [{"item_id": f"{metric}{i}", "metric": metric, "deepeval_score": i / 40, "deepeval_threshold": 0.5,
             "aq_score": i / 40, "aq_threshold": 0.5} for i in range(n)]
    if receipts:
        for r in rows:
            r.update({"judge_model": "judge-1", "configured_model": "judge-1", "receipt_id": f"resp-{metric}-{r['item_id']}", "receipt_at": "2026-12-14T00:00:00Z"})
    return rows


def test_fixture_file_states_it_is_synthetic():
    head = json.loads(FIXTURE.read_text(encoding="utf-8").splitlines()[0])
    assert head["run"]["synthetic"] is True
    assert "no parity" in head["run"]["note"].lower()


def test_offline_result_carries_markers_even_for_a_non_synthetic_file(tmp_path):
    res = ep.run_offline(_write(tmp_path, [_row(i, i / 10, '{"score": 3}') for i in range(3)]))
    assert res["no_claim"] is True and res["synthetic"] is False and res["mode"] == "offline"
    assert ep.run_offline(FIXTURE)["synthetic"] is True


def test_out_of_range_scores_and_thresholds_are_invalid_score_through_python():
    from context_compiler.eval_datasets import rust
    for field, bad in (("deepeval_score", 1.5), ("aq_score", -0.2), ("deepeval_threshold", 7), ("aq_threshold", -1)):
        rows = _live_rows(3)
        rows[0][field] = bad
        with pytest.raises(ValueError, match="invalid_score"):
            rust("parity", {"rows": rows, "live": False})


def test_nan_literal_is_refused_by_the_json_layer():
    from context_compiler.eval_datasets import rust
    rows = _live_rows(3)
    rows[0]["deepeval_score"] = float("nan")
    with pytest.raises(ValueError, match="invalid JSON"):
        rust("parity", {"rows": rows, "live": False})


def test_live_as_a_string_never_measures():
    from context_compiler.eval_datasets import rust
    for live in ("true", 1, "yes"):
        res = rust("parity", {"rows": _live_rows(40), "live": live})
        assert res["mode"] == "offline" and res["metrics"][0]["status"] == "unmeasured"


def test_the_gate_is_per_metric_through_python():
    from context_compiler.eval_datasets import rust
    res = rust("parity", {"rows": _live_rows(30, "a", True) + _live_rows(29, "b", True), "live": True})
    by = {m["metric"]: m for m in res["metrics"]}
    assert by["a"]["status"] == "measured" and by["b"]["status"] == "unmeasured" and by["b"]["status_reason"] == "n_below_30"
    assert res["no_claim"] is False


def test_measured_with_undefined_statistic_says_so_through_python():
    from context_compiler.eval_datasets import rust
    rows = _live_rows(30, receipts=True)
    for r in rows:
        r["deepeval_score"] = 0.7
    m = rust("parity", {"rows": rows, "live": True})["metrics"][0]
    assert m["status"] == "measured" and m["spearman"] is None and m["status_reason"] == "live_n_ok_stat_undefined"


# --------------------------------------------------------------------------- live mode (Task 6): fake transport only

from context_compiler import eval_datasets as ed  # noqa: E402
from context_compiler import eval_judge as ej  # noqa: E402
from context_compiler import eval_net  # noqa: E402

KEY_ENV = "AQ_FAKE_PARITY_KEY"
SECRET = "sk-never-print-this-value"


class FakeProvider:
    """An OpenAI-shaped chat-completions transport. No socket: every 'provider call' is a Python call counted here."""

    def __init__(self, *, model="gpt-fake-2026-01-15", with_id=True, completion_tokens=10, prompt_tokens=100, models=None, ids=None):
        self.calls, self.model, self.with_id, self.ct, self.models, self.ids = 0, model, with_id, completion_tokens, models, ids
        self.pt = prompt_tokens

    def __call__(self, req, timeout):
        self.calls += 1
        n = self.calls
        body = {"created": int(time.time()), "model": (self.models[n - 1] if self.models else self.model),
                "choices": [{"message": {"content": json.dumps({"score": 1 + n % 5, "reason": "fake"})}}],
                "usage": {"prompt_tokens": self.pt, "completion_tokens": self.ct}}
        if self.with_id:
            body["id"] = self.ids[n - 1] if self.ids else f"chatcmpl-fake-{n}"
        return json.dumps(body).encode()


def _judge(transport, *, price_in=1e-6, price_out=2e-6, key=SECRET):
    return ej.HttpJudge(api="openai", base_url="https://judge.invalid", model="gpt-fake",
                        policy=ej.JudgePolicy({ej.OPT_IN_SETTING: "on"}, "standard", {}), api_key_env=KEY_ENV,
                        price_in=price_in, price_out=price_out, environ={KEY_ENV: key}, transport=transport)


def _live_files(tmp_path, n=40, metric="Answer Relevancy"):
    items = [{"item_id": f"c{i:02d}", "input": f"question {i}", "metadata": {"actual_output": f"answer {i}"}} for i in range(n)]
    ds = ed.from_items("live-ds", items)
    ds_path = ed.save(ds, tmp_path / "ds.jsonl")
    cases = [{"name": f"c{i:02d}", "input": f"question {i}", "actualOutput": f"answer {i}",
              "metricsData": [{"name": metric, "threshold": 0.5, "success": i % 3 != 0, "score": round((i % 10) / 10, 2),
                               "reason": "owner run", "evaluationModel": "gpt-4o"}]} for i in range(n)]
    run_path = tmp_path / "deepeval.json"
    run_path.write_text(json.dumps({"testRunData": {"identifier": "owner-run", "testCases": cases}}), encoding="utf-8")
    return ds_path, run_path


def _live(tmp_path, transport=None, *, n=40, ceiling=5.0, **kw):
    ds_path, run_path = _live_files(tmp_path, n)
    transport = transport or FakeProvider()
    out = tmp_path / "bundle.jsonl"
    res = ep.run_live(ds_path, run_path, judge=_judge(transport, **kw.pop("judge_kw", {})), out_bundle=out, max_cost_usd=ceiling, **kw)
    return res, transport, out


def test_live_writes_replayable_bundle_with_receipts(tmp_path):
    res, transport, out = _live(tmp_path)
    assert transport.calls == 40
    m = res["metrics"][0]
    assert (res["mode"], m["metric"], m["n"], m["status"]) == ("live", "answer_relevancy", 40, "measured")
    assert res["no_claim"] is False
    lines = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines()]
    head, rows = lines[0]["run"], lines[1:]
    assert head["mode"] == "live" and head["max_cost_usd"] == 5.0 and head["calls"] == 40 and head["aborted"] is None
    assert len(rows) == 40
    for r in rows:
        assert r["receipt_id"].startswith("chatcmpl-fake-") and r["judge_model"] == "gpt-fake-2026-01-15" and r["receipt_at"]
        assert r["configured_model"] == "gpt-fake" and r["receipt_at_local"]
        assert r["aq_raw_judge_output"].startswith("{") and r["deepeval_value"] is not None and r["cost_usd"] > 0
    assert len({r["receipt_id"] for r in rows}) == 40
    # the record replays to the same statistics, with no call at all
    again = ep.replay_live_record(out)
    assert again["metrics"][0]["spearman"] == m["spearman"] and again["metrics"][0]["kappa"] == m["kappa"]
    assert again["metrics"][0]["status"] == "measured"
    assert transport.calls == 40
    assert SECRET not in out.read_text(encoding="utf-8") and SECRET not in json.dumps(res)


def test_the_offline_path_ignores_receipts_in_a_recorded_file(tmp_path):
    _, _, out = _live(tmp_path)
    res = ep.run_offline(out)  # same file, offline entry point: receipts are not evidence there
    assert res["mode"] == "offline" and res["metrics"][0]["status"] == "unmeasured" and res["metrics"][0]["status_reason"] == "not_live"


def test_a_forged_live_header_without_receipts_is_no_receipts(tmp_path):
    _, _, out = _live(tmp_path)
    lines = out.read_text(encoding="utf-8").splitlines()
    head = json.loads(lines[0])["run"]
    rows = [{k: v for k, v in json.loads(l).items() if k not in ("receipt_id", "receipt_at", "receipt_at_local", "judge_model", "configured_model")} for l in lines[1:]]
    forged = tmp_path / "forged.jsonl"
    ep.write_record(forged, head, rows)  # a record whose hash is right but whose rows carry no receipts
    res = ep.replay_live_record(forged)
    assert res["metrics"][0]["status"] == "unmeasured" and res["metrics"][0]["status_reason"] == "no_receipts"
    assert res["no_claim"] is True


def test_29_items_stay_unmeasured_and_30_measure(tmp_path):
    (tmp_path / "a").mkdir()
    res, _, _ = _live(tmp_path / "a", n=29)
    assert res["metrics"][0]["status_reason"] == "n_below_30" and res["no_claim"] is True
    (tmp_path / "b").mkdir()
    res, _, _ = _live(tmp_path / "b", n=30)
    assert res["metrics"][0]["status"] == "measured"


def test_a_provider_that_returns_no_response_id_cannot_be_live(tmp_path):
    res, _, _ = _live(tmp_path, FakeProvider(with_id=False))
    m = res["metrics"][0]
    assert (m["status"], m["status_reason"]) == ("unmeasured", "no_receipts") and res["mode"] == "offline"


def test_a_judge_that_changes_model_mid_run_is_not_pinned(tmp_path):
    res, _, _ = _live(tmp_path, FakeProvider(models=["gpt-fake-2026-01-01"] * 20 + ["gpt-fake-2026-01-02"] * 20))
    assert res["metrics"][0]["status_reason"] == "judge_not_pinned"


def test_repeated_response_ids_are_a_duplicate_receipt(tmp_path):
    res, _, _ = _live(tmp_path, FakeProvider(ids=["same"] * 40))
    assert res["metrics"][0]["status_reason"] == "duplicate_receipt"


def test_cost_estimate_above_ceiling_refuses_before_any_call(tmp_path):
    ds_path, run_path = _live_files(tmp_path)
    t = FakeProvider()
    out = tmp_path / "bundle.jsonl"
    with pytest.raises(ValueError, match="cost_estimate_exceeds_ceiling"):
        ep.run_live(ds_path, run_path, judge=_judge(t), out_bundle=out, max_cost_usd=0.01)
    assert t.calls == 0 and not out.exists()


def test_ceiling_is_required_and_must_be_a_positive_finite_number(tmp_path):
    ds_path, run_path = _live_files(tmp_path)
    for bad in (None, 0, -1, float("nan"), float("inf"), "5", True):
        t = FakeProvider()
        with pytest.raises(ValueError, match="invalid_ceiling"):
            ep.run_live(ds_path, run_path, judge=_judge(t), out_bundle=tmp_path / "b.jsonl", max_cost_usd=bad)
        assert t.calls == 0


def test_an_unpriced_judge_is_refused_because_its_spend_cannot_be_held(tmp_path):
    ds_path, run_path = _live_files(tmp_path)
    t = FakeProvider()
    with pytest.raises(ValueError, match="invalid_price"):
        ep.run_live(ds_path, run_path, judge=_judge(t, price_in=0.0, price_out=0.0), out_bundle=tmp_path / "b.jsonl", max_cost_usd=5.0)
    assert t.calls == 0


def test_ceiling_reached_mid_run_aborts_and_is_never_measured(tmp_path):
    # the estimate assumes 512 output tokens; this provider reports a million, so real spend outruns the estimate
    ds_path, run_path = _live_files(tmp_path)
    t = FakeProvider(completion_tokens=1_000_000)
    out = tmp_path / "bundle.jsonl"
    res = ep.run_live(ds_path, run_path, judge=_judge(t), out_bundle=out, max_cost_usd=0.2)
    assert 1 <= t.calls < 40
    assert res["aborted"] == "cost_ceiling" and res["mode"] == "live"
    assert all(m["status"] == "unmeasured" and m["status_reason"] == "run_incomplete" for m in res["metrics"])
    head = json.loads(out.read_text(encoding="utf-8").splitlines()[0])["run"]
    assert head["aborted"] == "cost_ceiling" and head["calls"] == t.calls
    assert ep.replay_live_record(out)["metrics"][0]["status_reason"] == "run_incomplete"


def test_failed_provider_calls_are_excluded_and_counted(tmp_path):
    class Flaky(FakeProvider):
        def __call__(self, req, timeout):
            if self.calls == 3:
                self.calls += 1
                raise eval_net.NetError("network")
            return super().__call__(req, timeout)
    res, t, out = _live(tmp_path, Flaky())
    assert res["failed_calls"] == 1 and res["metrics"][0]["n"] == 39
    lines = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1 + 40
    failed = [r for r in lines[1:] if r.get("error")]
    assert len(failed) == 1 and failed[0]["error"] == "network" and "receipt_id" not in failed[0] and "aq_raw_judge_output" not in failed[0]
    assert ep.replay_live_record(out)["failed_calls"] == 1


def test_items_missing_from_the_dataset_or_without_output_are_skipped_and_counted(tmp_path):
    ds_path, run_path = _live_files(tmp_path, 40)
    items = [{"item_id": f"c{i:02d}", "input": f"q {i}", "metadata": {"actual_output": f"a {i}"}} for i in range(30)]
    items.append({"item_id": "c30", "input": "q 30"})  # no recorded output
    ed.save(ed.from_items("short", items), ds_path)
    t = FakeProvider()
    res = ep.run_live(ds_path, run_path, judge=_judge(t), out_bundle=tmp_path / "b.jsonl", max_cost_usd=5.0)
    assert t.calls == 30 and res["skipped"]["not_in_dataset"] == 9 and res["skipped"]["no_output"] == 1
    assert res["metrics"][0]["status"] == "measured"


def test_unmapped_and_rubricless_deepeval_metrics_are_skipped_not_judged(tmp_path):
    ds_path, run_path = _live_files(tmp_path, 5, metric="Brand Voice Check")
    t = FakeProvider()
    with pytest.raises(ValueError, match="no_judgeable_rows"):
        ep.run_live(ds_path, run_path, judge=_judge(t), out_bundle=tmp_path / "b.jsonl", max_cost_usd=5.0)
    assert t.calls == 0


def _live_cli(tmp_path, *extra, key=True):
    ds_path, run_path = _live_files(tmp_path, 3)
    args = ["eval", "parity", "--live", "--dataset", str(ds_path), "--deepeval-run", str(run_path),
            "--out-bundle", str(tmp_path / "b.jsonl"), "--judge", "openai:gpt-fake", "--judge-base-url", "https://judge.invalid",
            "--judge-price-in", "1", "--judge-price-out", "2", "--judge-content", "on", *extra]
    return args


def _no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("a network call was attempted")
    monkeypatch.setattr(eval_net, "fetch", boom)
    monkeypatch.setattr(ej.HttpJudge, "_fetch", staticmethod(boom))


def test_live_requires_judge_keys_exit_2(tmp_path, monkeypatch, capsys):
    _no_network(monkeypatch)
    monkeypatch.delenv(KEY_ENV, raising=False)
    monkeypatch.delenv("CI", raising=False)
    base = _live_cli(tmp_path)
    assert cli.main([*base, "--max-cost-usd", "1", "--judge-key-env", KEY_ENV]) == 2  # named variable is not set
    err = capsys.readouterr().err
    assert KEY_ENV in err or "key" in err.lower()
    assert cli.main([*base, "--max-cost-usd", "1"]) == 2  # no key variable named at all
    assert cli.main([*base, "--judge-key-env", KEY_ENV]) == 2  # no ceiling
    assert not (tmp_path / "b.jsonl").exists()


def test_live_flag_and_ceiling_are_both_needed(tmp_path, monkeypatch):
    _no_network(monkeypatch)
    monkeypatch.setenv(KEY_ENV, SECRET)
    monkeypatch.delenv("CI", raising=False)
    base = _live_cli(tmp_path)
    base.remove("--live")
    assert cli.main([*base, "--max-cost-usd", "1", "--judge-key-env", KEY_ENV]) == 2  # no --live: it is the offline form and needs a file


def test_live_never_runs_in_ci_or_under_pytest_and_never_prints_the_key(tmp_path, monkeypatch, capsys):
    _no_network(monkeypatch)
    monkeypatch.setenv(KEY_ENV, SECRET)
    argv = [*_live_cli(tmp_path), "--max-cost-usd", "1", "--judge-key-env", KEY_ENV]
    assert cli.main(argv) == 2  # PYTEST_CURRENT_TEST is set: refused
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("CI", "true")
    assert cli.main(argv) == 2
    seen = capsys.readouterr()
    assert "live_refused" in seen.err and SECRET not in seen.out + seen.err
    assert not (tmp_path / "b.jsonl").exists()


def test_cli_replays_a_live_record_and_prints_no_numbers(tmp_path, capsys):
    _, _, bundle = _live(tmp_path)
    out = tmp_path / "res.json"
    assert cli.main(["eval", "parity", str(bundle), "--replay-live-record", "--out", str(out)]) == 0
    text = capsys.readouterr().out
    assert "measured" in text and "spearman" not in text.lower()
    assert json.loads(out.read_text())["mode"] == "live"
    # the same file through the plain offline form is not live
    assert cli.main(["eval", "parity", str(bundle)]) == 0
    assert "unmeasured" in capsys.readouterr().out


# --------------------------------------------------------------------------- fix round 1

class DuckJudge:
    """A judge object that is not an HttpJudge: run_live must check prices itself, not trust the class."""
    name = "duck"
    priced = True
    _transport = object()  # marks it as a test double, like an injected transport

    def __init__(self, price, est=0.001):
        self._price, self._est, self.calls = price, est, 0

    def estimate_cost(self, chars):
        return self._est

    def score(self, *a, **k):
        self.calls += 1
        raise AssertionError("a call was made")


BAD_PRICES = [(float("nan"), 1e-6), (1e-6, float("nan")), (-1e-6, 1e-6), (1e-6, -1e-6), (float("inf"), 1e-6),
              (1e-6, float("inf")), (0.0, 1e-6), (1e-6, 0.0), (0.0, 0.0), (True, 1e-6), (1e-6, True), ("1", 1e-6), (None, 1e-6)]


@pytest.mark.parametrize("price", BAD_PRICES)
def test_run_live_refuses_any_unusable_price_before_a_call(tmp_path, price):
    ds_path, run_path = _live_files(tmp_path)
    j = DuckJudge(price)
    with pytest.raises(ValueError, match="invalid_price"):
        ep.run_live(ds_path, run_path, judge=j, out_bundle=tmp_path / "b.jsonl", max_cost_usd=5.0)
    assert j.calls == 0 and not (tmp_path / "b.jsonl").exists()


@pytest.mark.parametrize("est", [float("nan"), 0.0, -1.0, float("inf")])
def test_run_live_refuses_an_unusable_estimate(tmp_path, est):
    ds_path, run_path = _live_files(tmp_path)
    j = DuckJudge((1e-6, 1e-6), est=est)
    with pytest.raises(ValueError, match="invalid_price"):
        ep.run_live(ds_path, run_path, judge=j, out_bundle=tmp_path / "b.jsonl", max_cost_usd=5.0)
    assert j.calls == 0


@pytest.mark.parametrize("price", [(float("nan"), 1e-6), (-1e-6, 1e-6), (1e-6, -1.0), (float("inf"), 1e-6), (True, 1e-6)])
def test_http_judge_refuses_unusable_prices_at_construction(price):
    with pytest.raises(ValueError, match="invalid_price"):
        _judge(FakeProvider(), price_in=price[0], price_out=price[1])


@pytest.mark.parametrize("price", ["nan", "-1", "inf", "0"])
def test_cli_refuses_unusable_prices_at_parse(tmp_path, monkeypatch, capsys, price):
    _no_network(monkeypatch)
    monkeypatch.setenv(KEY_ENV, SECRET)
    base = _live_cli(tmp_path)
    base[base.index("--judge-price-in") + 1] = price
    assert cli.main([*base, "--max-cost-usd", "1", "--judge-key-env", KEY_ENV]) == 2
    err = capsys.readouterr().err
    assert "invalid_price" in err and SECRET not in err
    base = _live_cli(tmp_path)
    base[base.index("--judge-price-out") + 1] = price
    assert cli.main([*base, "--max-cost-usd", "1", "--judge-key-env", KEY_ENV]) == 2
    assert not (tmp_path / "b.jsonl").exists()


def test_input_side_overshoot_stops_before_the_next_call_and_spend_stays_positive(tmp_path):
    ds_path, run_path = _live_files(tmp_path)
    t = FakeProvider(prompt_tokens=50_000_000)  # reported input far above the estimate
    res = ep.run_live(ds_path, run_path, judge=_judge(t), out_bundle=tmp_path / "b.jsonl", max_cost_usd=5.0)
    assert t.calls == 1 and res["aborted"] == "cost_ceiling" and res["spent_usd"] > 5.0  # exactly one call in flight can overshoot
    assert res["metrics"][0]["status_reason"] == "run_incomplete"


def test_negative_reported_usage_never_lowers_spend(tmp_path):
    ds_path, run_path = _live_files(tmp_path)
    t = FakeProvider(prompt_tokens=-10_000_000, completion_tokens=-10_000_000)
    res = ep.run_live(ds_path, run_path, judge=_judge(t), out_bundle=tmp_path / "b.jsonl", max_cost_usd=5.0)
    assert res["spent_usd"] > 0
    rows = [json.loads(l) for l in (tmp_path / "b.jsonl").read_text().splitlines()[1:]]
    assert all(r["cost_usd"] > 0 for r in rows)


@pytest.mark.parametrize("sample", ["漢字" * 200, "def f(x):\n    return {'a': [1, 2, 3], 'b': x}\n" * 40, json.dumps({"k": list(range(300))}), "emoji \U0001F600 " * 100, "a" * 1000])
def test_the_estimate_is_at_least_a_conservative_reference(sample):
    j = _judge(FakeProvider(), price_in=1e-6, price_out=2e-6)
    est = j.estimate_cost(len(sample))
    worst_tokens_in = len(sample.encode("utf-8"))  # one token per byte is above any tokenizer's real count
    reference = worst_tokens_in * 1e-6 + 512 * 2e-6
    assert est >= reference / 3 and est >= len(sample) / 2 * 1e-6 + 512 * 2e-6 - 1e-12
    assert est == pytest.approx(round(est, 6)) and est > 0  # rounded up to a micro-dollar, never down


def test_run_live_refuses_a_real_http_judge_under_pytest_and_makes_no_call(tmp_path, monkeypatch):
    import socket
    ds_path, run_path = _live_files(tmp_path)
    j = ej.HttpJudge(api="openai", base_url="https://judge.invalid", model="gpt-fake",
                     policy=ej.JudgePolicy({ej.OPT_IN_SETTING: "on"}, "standard", {}), api_key_env=KEY_ENV,
                     price_in=1e-6, price_out=2e-6, environ={KEY_ENV: SECRET})
    def boom(*a, **k):
        raise AssertionError("the socket layer was touched")
    for name in ("create_connection", "getaddrinfo", "socket"):
        monkeypatch.setattr(socket, name, boom)
    monkeypatch.setattr(eval_net, "fetch", boom)
    with pytest.raises(ValueError, match="live_refused") as e:
        ep.run_live(ds_path, run_path, judge=j, out_bundle=tmp_path / "b.jsonl", max_cost_usd=5.0)
    assert SECRET not in str(e.value) and not (tmp_path / "b.jsonl").exists()


@pytest.mark.parametrize("var", ["CI", "GITHUB_ACTIONS", "TF_BUILD", "GITLAB_CI", "BUILDKITE", "JENKINS_URL"])
def test_ci_variables_are_all_detected(monkeypatch, var):
    monkeypatch.setattr(ep.sys, "modules", {k: v for k, v in ep.sys.modules.items() if k != "pytest"})
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    for v in ("CI", "GITHUB_ACTIONS", "TF_BUILD", "GITLAB_CI", "BUILDKITE", "JENKINS_URL"):
        monkeypatch.delenv(v, raising=False)
    assert ep.live_refusal() is None
    monkeypatch.setenv(var, "true")
    assert "live_refused" in ep.live_refusal()


def test_pytest_in_sys_modules_alone_is_detected(monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    for v in ("CI", "GITHUB_ACTIONS", "TF_BUILD", "GITLAB_CI", "BUILDKITE", "JENKINS_URL"):
        monkeypatch.delenv(v, raising=False)
    assert "live_refused" in ep.live_refusal()  # pytest is imported in this very process


def test_the_record_hash_is_verified_on_replay(tmp_path):
    _, _, out = _live(tmp_path)
    head = json.loads(out.read_text(encoding="utf-8").splitlines()[0])["run"]
    assert len(head["record_sha256"]) == 64
    text = out.read_text(encoding="utf-8")
    edited = tmp_path / "edited.jsonl"
    edited.write_text(text.replace('"deepeval_value": 0.1', '"deepeval_value": 0.9', 1), encoding="utf-8")
    assert edited.read_text() != text
    res = ep.replay_live_record(edited)
    assert res["metrics"][0]["status"] == "unmeasured" and res["metrics"][0]["status_reason"] == "record_modified"
    # a record with no hash at all (hand written) is the same
    lines = text.splitlines()
    h = json.loads(lines[0]); del h["run"]["record_sha256"]
    nohash = tmp_path / "nohash.jsonl"
    nohash.write_text("\n".join([json.dumps(h), *lines[1:]]) + "\n", encoding="utf-8")
    assert ep.replay_live_record(nohash)["metrics"][0]["status_reason"] == "record_modified"


def test_receipt_times_outside_the_run_window_are_caught(tmp_path):
    _, _, out = _live(tmp_path)
    lines = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines()]
    head, rows = lines[0]["run"], lines[1:]
    rows[5]["receipt_at"] = "5"  # a provider time decades before the run
    rec = tmp_path / "late.jsonl"
    ep.write_record(rec, head, rows)
    assert ep.replay_live_record(rec)["metrics"][0]["status_reason"] == "receipt_out_of_window"
    rows[5]["receipt_at"] = str(int(time.time()))
    rows[6]["receipt_local_epoch"] = 1.0
    ep.write_record(rec, head, rows)
    assert ep.replay_live_record(rec)["metrics"][0]["status_reason"] == "receipt_out_of_window"


def test_a_missing_provider_time_is_marked_local_and_not_a_provider_time(tmp_path):
    class NoCreated(FakeProvider):
        def __call__(self, req, timeout):
            d = json.loads(super().__call__(req, timeout))
            d.pop("created")
            return json.dumps(d).encode()
    res, _, out = _live(tmp_path, NoCreated())
    rows = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines()[1:]]
    assert all(r["receipt_at"] == "" and r["receipt_at_local"] for r in rows)
    assert res["metrics"][0]["status"] == "measured"


def test_a_reported_model_that_differs_from_the_configured_one_is_model_mismatch(tmp_path):
    res, _, _ = _live(tmp_path, FakeProvider(model="some-other-model"))
    assert res["metrics"][0]["status_reason"] == "model_mismatch"
    res, _, out = _live(tmp_path / "ok" if (tmp_path / "ok").mkdir() is None else tmp_path, FakeProvider(model="gpt-fake-2026-01-01"))
    assert res["metrics"][0]["status"] == "measured"


def test_an_existing_record_is_never_overwritten(tmp_path):
    ds_path, run_path = _live_files(tmp_path)
    out = tmp_path / "bundle.jsonl"
    out.write_text("precious", encoding="utf-8")
    t = FakeProvider()
    with pytest.raises(ValueError, match="record_exists"):
        ep.run_live(ds_path, run_path, judge=_judge(t), out_bundle=out, max_cost_usd=5.0)
    assert t.calls == 0 and out.read_text() == "precious"


def test_the_record_is_private_on_posix(tmp_path):
    import os
    if os.name != "posix":
        pytest.skip("POSIX permissions")
    _, _, out = _live(tmp_path)
    assert (out.stat().st_mode & 0o777) == 0o600


def test_an_aborted_record_replays_as_incomplete_through_python_and_cli(tmp_path, capsys):
    ds_path, run_path = _live_files(tmp_path)
    out = tmp_path / "bundle.jsonl"
    ep.run_live(ds_path, run_path, judge=_judge(FakeProvider(completion_tokens=1_000_000)), out_bundle=out, max_cost_usd=0.2)
    assert ep.replay_live_record(out)["metrics"][0]["status_reason"] == "run_incomplete"
    assert cli.main(["eval", "parity", str(out), "--replay-live-record"]) == 0
    assert "run_incomplete" in capsys.readouterr().out


# --------------------------------------------------------------------------- fix round 2

def test_the_hash_covers_the_header_too(tmp_path):
    _, _, out = _live(tmp_path)
    lines = out.read_text(encoding="utf-8").splitlines()
    for field, value in (("aborted", "cost_ceiling"), ("mode", "offline"), ("started_epoch", 1.0), ("ended_epoch", 9e12), ("judge_configured", "other"),
                         ("max_cost_usd", 99.0), ("synthetic", True)):
        h = json.loads(lines[0])
        assert h["run"][field] != value
        h["run"][field] = value
        p = tmp_path / f"h_{field}.jsonl"
        p.write_text("\n".join([json.dumps(h, sort_keys=True), *lines[1:]]) + "\n", encoding="utf-8")
        res = ep.replay_live_record(p)
        assert res["metrics"][0]["status"] == "unmeasured" and res["metrics"][0]["status_reason"] == "record_modified", field
    assert ep.replay_live_record(out)["metrics"][0]["status"] == "measured"


def _rewrite(out, tmp_path, name, edit):
    lines = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines()]
    head, rows = lines[0]["run"], lines[1:]
    edit(rows)
    p = tmp_path / name
    ep.write_record(p, head, rows)
    return ep.replay_live_record(p)["metrics"][0]


def test_a_row_without_a_configured_model_fails_in_a_live_record(tmp_path):
    _, _, out = _live(tmp_path)
    m = _rewrite(out, tmp_path, "nocfg.jsonl", lambda rows: rows[4].pop("configured_model"))
    assert (m["status"], m["status_reason"]) == ("unmeasured", "model_mismatch")


def test_iso_and_garbage_receipt_times_through_python(tmp_path):
    _, _, out = _live(tmp_path)
    iso = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    assert _rewrite(out, tmp_path, "iso.jsonl", lambda rows: rows[2].update(receipt_at=iso))["status"] == "measured"
    assert _rewrite(out, tmp_path, "num.jsonl", lambda rows: rows[2].update(receipt_at=int(time.time())))["status"] == "measured"
    m = _rewrite(out, tmp_path, "junk.jsonl", lambda rows: rows[2].update(receipt_at="not a time"))
    assert m["status_reason"] == "receipt_out_of_window"
    m = _rewrite(out, tmp_path, "old.jsonl", lambda rows: rows[2].update(receipt_at="2001-01-01T00:00:00Z"))
    assert m["status_reason"] == "receipt_out_of_window"


def test_a_dated_snapshot_of_the_configured_model_passes_and_a_sibling_model_does_not(tmp_path):
    res, _, _ = _live(tmp_path, FakeProvider(model="gpt-fake-20260101"))
    assert res["metrics"][0]["status"] == "measured"
    (tmp_path / "s").mkdir()
    res, _, _ = _live(tmp_path / "s", FakeProvider(model="gpt-fake-mini"))
    assert res["metrics"][0]["status_reason"] == "model_mismatch"


class BoolCostJudge(DuckJudge):
    def __init__(self, cost):
        super().__init__((1e-6, 1e-6), est=0.01)
        self.cost = cost

    def score(self, rubric, **k):
        self.calls += 1
        return ej.JudgeReply('{"score": 3}', rubric.id, rubric.version, cost_usd=self.cost, response_id=f"r{self.calls}", response_model="duck",
                             response_at=str(int(time.time())))


@pytest.mark.parametrize("cost", [True, False, float("nan"), -1.0, 0.0, float("inf")])
def test_an_unusable_reported_cost_is_replaced_by_the_estimate(tmp_path, cost):
    ds_path, run_path = _live_files(tmp_path, 30)
    j = BoolCostJudge(cost)
    ep.run_live(ds_path, run_path, judge=j, out_bundle=tmp_path / "b.jsonl", max_cost_usd=100.0)
    rows = [json.loads(l) for l in (tmp_path / "b.jsonl").read_text().splitlines()[1:]]
    assert all(r["cost_usd"] == 0.01 and type(r["cost_usd"]) is float for r in rows)


def test_bad_prices_raise_the_named_invalid_price_error():
    assert issubclass(ej.InvalidPrice, ValueError)
    with pytest.raises(ej.InvalidPrice) as e:
        _judge(FakeProvider(), price_in=float("nan"))
    assert e.value.code == "invalid_price" and str(e.value).startswith("invalid_price")
    _judge(FakeProvider(), price_in=0.0, price_out=0.0)  # zero is allowed for a local judge; run_live and the CLI still require > 0
