"""The session-shaped golden set (session-v2) and the stale-truncation experiment, offline (stub model, no network).

SYNTHETIC: this proves the harness can see harm (a cut that removes the needed bytes is detected), that recent content is
never cut, and that the noise floor comes from repeats of the original arm. It says nothing about a real model."""
import gzip
import importlib.util
import json
from pathlib import Path

import pytest

from context_compiler import quality_ab as qa
from context_compiler import quality_session as qs

ROOT = Path(__file__).resolve().parents[2]


def _script():
    spec = importlib.util.spec_from_file_location("quality_session_experiment", ROOT / "scripts" / "quality_session_experiment.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def tasks():
    return qs.load()


def test_set_shape_labels_and_hash_verification(tasks):
    assert len(tasks) == 156
    for fam in qs.FAMILIES:
        assert sum(1 for g in tasks if g.kind == fam) >= 25
    doc = json.loads(gzip.decompress(qs.GOLDEN_FILE.read_bytes()))
    assert doc["synthetic"] is True and "SYNTHETIC" in doc["label"] and doc["name"] == "session-v2"
    for g in tasks:
        assert g.verify() and g.source == "synthetic" and g.check["type"] == "regex"
        msgs = g.messages
        assert 13 <= len(msgs) <= 29 and msgs[-1]["role"] == "user" and g.system
        results = [b for m in msgs if isinstance(m["content"], list) for b in m["content"] if b["type"] == "tool_result"]
        assert any(2000 <= len(b["content"]) <= 13000 for b in results)


def test_committed_file_equals_the_generator_and_is_deterministic():
    assert qs.GOLDEN_FILE.read_bytes() == qs.encode(qs.build_document())
    assert qs.generate() == qs.generate()


def test_tampered_file_is_refused(tmp_path):
    doc = json.loads(gzip.decompress(qs.GOLDEN_FILE.read_bytes()))
    doc["tasks"][0]["messages"][0]["content"] += " edited"
    p = tmp_path / "edited.json.gz"
    p.write_bytes(gzip.compress(json.dumps(doc).encode()))
    with pytest.raises(qs.SessionFileError):
        qs.load(p)


def test_messages_task_goes_out_as_a_real_messages_request(tasks, monkeypatch):
    sent = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"content": [{"type": "text", "text": "x"}], "usage": {"input_tokens": 5, "output_tokens": 1}}).encode()

    def fake(req, timeout=0):
        sent["payload"] = json.loads(req.data)
        return Resp()
    monkeypatch.setattr("urllib.request.urlopen", fake)
    qa.AnthropicProvider(api_key="k", model="m").complete(tasks[0].prompt)
    p = sent["payload"]
    assert p["messages"] == tasks[0].messages and p["system"] == tasks[0].system and p["max_tokens"] <= 2048  # room for a reasoning model to think before a one-value answer
    assert not any(isinstance(m["content"], str) and m["content"].startswith("{") for m in p["messages"])


def test_stub_solves_every_original_task(tasks):
    stub = qa.StubModel()
    for g in tasks:
        assert qa.rust("check", {"check": g.check, "answer": stub.complete(g.prompt).text})["score"] == 1.0, g.task_id


@pytest.fixture(scope="module")
def stub_run():
    store, rid = qs.run_stub(k=2)
    return store, rid, qa.run_report(store, rid)


def test_family_c_and_d_loss_is_detected_and_a_b_e_f_are_safe(stub_run):
    store, rid, rep = stub_run
    by = {g["kind"]: g for g in rep["summary"]["levels"][0]["by_kind"]}
    for fam in qs.SAFE_FAMILIES:
        assert by[fam]["mean_delta_points"] == 0.0 and by[fam]["verdict"] == "safe", fam
    for fam in qs.LOSS_FAMILIES:
        assert by[fam]["mean_delta_points"] == -100.0 and by[fam]["verdict"] == "loss", fam
    assert qa.gate(store, rid, [qs.ARM])["pass"] is False
    assert all(by[f]["tokens_saved_pct"] > 30 for f in by)   # the cut really shrinks the prompt


def test_latest_tool_result_is_never_cut_and_cuts_are_counted(tasks):
    for g in tasks:
        text, passes = qs.session_compress(g.prompt, qs.ARM)
        _, action, n, before, after = passes.split(":")
        assert action == "applied" and int(n) > 0 and int(after) < int(before)
        orig, new = g.messages, qa.parse_session(text)[1]
        last_results = [i for i, m in enumerate(orig) if isinstance(m["content"], list)
                        and any(b["type"] == "tool_result" for b in m["content"])]
        assert new[last_results[-1]] == orig[last_results[-1]], g.task_id    # the newest result is untouched
        assert new[-1] == orig[-1] and new[0] == orig[0]


def test_needed_bytes_survive_exactly_where_expected(tasks):
    for g in tasks:
        text, _ = qs.session_compress(g.prompt, qs.ARM)
        line = f"FACT "
        needed = [ln for ln in (m for m in qa.session_text(g.prompt).split("\n")) if ln.startswith(line) and ln.endswith(": " + g.reference)]
        assert len(needed) == (3 if g.kind == "session_dupes" else 1)   # dupes: the same file read three times
        survives = needed[0] in qa.session_text(text).split("\n")
        assert survives == (g.kind not in qs.LOSS_FAMILIES), g.task_id


def test_runs_are_deterministic():
    a = qa.run_report(*(lambda s: (s[0], s[1]))(qs.run_stub(per_family=3)))
    b = qa.run_report(*(lambda s: (s[0], s[1]))(qs.run_stub(per_family=3)))
    assert a["summary"] == b["summary"] and a["noise"] == b["noise"]


class Flaky(qa.StubModel):
    """Stub that sometimes gets an answer wrong (about 1 call in 8, by prompt and sample), like a real model's noise."""

    def complete(self, prompt, *, temperature=0.0, seed=0):
        r = super().complete(prompt, temperature=temperature, seed=seed)
        if (hash((len(prompt), prompt[-40:], seed)) % 8) == 0:
            r.text = "unknown"
        return r


def _run(model, k, per_family=8, families=qs.SAFE_FAMILIES):
    store = qa.MemoryStore()
    tasks = qs.load(families=families, per_family=per_family)
    for g in tasks:
        store.add_golden(g)
    cfg = qa.RunConfig(model=model, levels=(qs.ARM,), k=k, spend_cap_usd=1e9, compress=qs.session_compress, cbe=None)
    rid = qa.start_run(store, cfg)
    qa.run_harness(store, rid, tasks, cfg)
    return qa.run_report(store, rid)


def test_noise_not_measured_at_k1_and_measured_from_repeats_at_k3():
    one = _run(Flaky(), 1)
    lv = one["summary"]["levels"][0]
    assert lv["noise_points"] is None and lv["noise_label"] == "not measured (k=1)" and one["noise"]["measured"] is False
    three = _run(Flaky(), 3)
    lv3 = three["summary"]["levels"][0]
    assert three["noise"]["measured"] and three["noise"]["flip_rate"] > 0
    assert lv3["noise_measured"] and lv3["noise_points"] > 0 and "min_detectable_loss_points" in lv3 and lv3["power_note"]
    # a delta inside the measured noise is never reported as 'safe'
    assert not (lv3["mean_delta_points"] < 0 and -lv3["mean_delta_points"] <= lv3["noise_band_points"] and lv3["verdict"] == "safe")


def test_script_dry_run_prints_only_counts_and_writes_the_result(tmp_path, capsys):
    script = _script()
    out = tmp_path / "result.json"
    assert script.main(["--dry-run", "--k", "2", "--per-family", "4", "--out", str(out)], env={}) == 0
    printed = capsys.readouterr().out
    res = json.loads(out.read_text(encoding="utf-8"))
    for text in (printed, out.read_text(encoding="utf-8")):
        assert "FACT" not in text and "ASK" not in text and "sk-" not in text
    assert res["dry_run"] is True and res["k"] == 2 and res["tasks"] == 24 and res["run"]["status"] == "completed"
    fam = res["families"]
    assert fam["session_old_middle"]["verdict"] == "loss" and fam["session_recent"]["verdict"] == "safe"
    assert fam["ALL"]["noise_original"]["measured"] is True and fam["ALL"]["arms"]["ORIGINAL"]["pass_rate"] == 1.0
    assert fam["ALL"]["cuts"]["blocks_cut"] > 0 and fam["ALL"]["power_note"]
    assert set(fam["ALL"]["arms"]) == {"ORIGINAL", "STALE_TRUNCATE"}


def test_script_k1_reports_noise_not_measured(tmp_path):
    script = _script()
    out = tmp_path / "r.json"
    assert script.main(["--dry-run", "--k", "1", "--per-family", "3", "--out", str(out)], env={}) == 0
    assert json.loads(out.read_text())["families"]["ALL"]["noise_points"] == "not measured (k=1)"


class Priced(qa.StubModel):
    live = True
    _price = (1e-6, 5e-6)

    def complete(self, prompt, *, temperature=0.0, seed=0):
        r = super().complete(prompt, temperature=temperature, seed=seed)
        r.cost_usd = r.tokens_in * self._price[0] + r.tokens_out * self._price[1]
        return r


def test_script_refuses_when_the_estimate_exceeds_the_cap_and_makes_no_call(tmp_path, capsys):
    script = _script()
    model = Priced()
    rc = script.main(["--k", "3", "--cap-usd", "0.05", "--out", str(tmp_path / "x.json")], env={}, model=model)
    assert rc == 2 and model.calls == 0 and not (tmp_path / "x.json").exists()
    assert "refused" in capsys.readouterr().err


def test_script_enforces_the_cap_before_each_call(tmp_path):
    script = _script()
    model = Priced()
    store_cap = 0.5
    tasks = qs.load(per_family=2)
    est = script.estimate(tasks, 1, model._price[0], model._price[1])
    assert est["usd"] < store_cap   # the estimate passes, so the run starts; now squeeze the cap below the real need
    rc = script.main(["--k", "1", "--cap-usd", str(est["usd"] * 0.99), "--per-family", "2", "--out", str(tmp_path / "x.json")],
                     env={}, model=model)
    assert rc == 2    # the estimate itself is over the cap: refused up front
    # a run that was allowed but whose real spend would pass the cap stops before the call that would break it
    cfg = qa.RunConfig(model=model, levels=(qs.ARM,), k=1, spend_cap_usd=0.05, compress=qs.session_compress, cbe=None,
                       reserve=lambda text: script._tokens(text) * 1e-6)
    store = qa.MemoryStore()
    for g in tasks:
        store.add_golden(g)
    rid = qa.start_run(store, cfg)
    r = qa.run_harness(store, rid, tasks, cfg)
    assert r["status"] == "capped" and r["spend_usd"] <= 0.05
