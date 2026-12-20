"""Embedded pipeline facts reach the stores the dashboard reads (parity with the proxy's trace rows), on real PostgreSQL:
step durations, tokens and numeric facts; the run's own times, provider and compression savings; and nothing but
numbers in a step's facts (a canary string is refused and never stored)."""
import time

import pytest

from _scratch_pg import requires_postgres
from test_runtime_api_pg import w, _sql, _upload  # noqa: F401 - `w` is the fixture
from context_compiler import runtime_api

pytestmark = requires_postgres
OPUS = "claude-opus-5-5"


def _now():
    return int(time.time() * 1000)


def _uuid(w, run="runP"):
    return runtime_api.run_uuid(w.a, run)


def _step(rid, comp, action, ts, **kw):
    return {"kind": "step", "request_id": rid, "ts": ts, "component": comp, "action": action, "run_id": "runP", **kw}


def _batch(ts, **step_kw):
    return [
        {"kind": "usage", "request_id": "q1", "ts": ts, "model": OPUS, "input_tokens": 1000, "output_tokens": 100,
         "run_id": "runP", "family": "anthropic"},
        _step("q1", "json_toon", "applied", ts, duration_us=1500, tokens_before=500, tokens_after=200,
              facts={"items": 2, "applied": 1}),
        _step("q1", "forward", "passed", ts, duration_us=2_500_000),
        _step("q1", "usage_record", "applied", ts, facts={"input_tokens": 1000, "compression_tokens_before": 900,
                                                          "compression_tokens_after": 600}),
    ]


def test_step_rows_keep_duration_tokens_and_numeric_facts(w):
    r = _upload(w, _batch(_now()))
    assert r.status_code == 200 and r.json()["accepted"] == 4, r.text
    rows = _sql(w, "SELECT component, duration_ms, tokens_before, tokens_after, detail FROM cc_trace_steps "
                   "WHERE component = 'json_toon'")
    assert len(rows) == 1
    comp, ms, before, after, detail = rows[0]
    assert (ms, before, after) == (1.5, 500, 200)
    assert detail == {"source": "embedded", "facts": {"items": 2, "applied": 1}}


def test_run_row_has_the_calls_own_times_provider_and_compression_savings(w):
    ts = _now() - 3 * 3600 * 1000  # three hours ago: the upload time is not the run's time
    assert _upload(w, _batch(ts)).status_code == 200
    started, ended, provider, saved, added, usd = _sql(
        w, "SELECT extract(epoch FROM started_at), extract(epoch FROM ended_at), provider, compression_tokens_saved, "
           "compression_tokens_added, compression_usd_saved FROM cc_runs WHERE run_id = %s::uuid", (_uuid(w),))[0]
    assert abs(float(started) - ts / 1000) < 1
    assert abs(float(ended) - (ts / 1000 + 2.5)) < 1, "the run ends when the measured reply time says"
    assert provider == "anthropic"
    assert (saved, added) == (300, 0)
    # the saved dollars are the saved tokens at the request's own blended input price
    assert float(usd) == pytest.approx(300 * 4.0 / 1_000_000, rel=0.05), usd


def test_a_clock_far_from_the_servers_is_replaced_by_the_upload_time(w):
    assert _upload(w, _batch(_now() - 40 * 86400 * 1000)).status_code == 200
    started = _sql(w, "SELECT extract(epoch FROM started_at) FROM cc_runs WHERE run_id = %s::uuid", (_uuid(w),))[0][0]
    assert abs(float(started) - time.time()) < 120


@pytest.mark.parametrize("facts", [{"items": "CANARY-secret-text"}, {"CANARY secret text": 1}, {"a": {"b": 1}},
                                   {"a": -1}, {"a": 1.5}, "CANARY"])
def test_facts_with_text_are_refused_and_nothing_is_stored(w, facts):
    r = _upload(w, [_step("q9", "compiler", "applied", _now(), facts=facts)])
    assert r.status_code == 200
    assert r.json()["accepted"] == 0 and r.json()["refused"] == 1, r.text
    assert _sql(w, "SELECT 1 FROM cc_trace_steps WHERE request_id IS NOT NULL AND detail::text LIKE '%%CANARY%%'") == []


def test_a_real_embedded_call_records_compression_stages_and_savings(w):
    """Python host -> Rust compress_body stats -> Call.note_compression -> upload -> run row (needs the rebuilt core)."""
    import json
    import _embedded_pg as epg
    from context_compiler import _core
    if "stages" not in json.loads(_core.compress_body("anthropic", json.dumps({"messages": []}), "{}")):
        pytest.skip("the loaded core predates per-stage compression facts")
    rt = epg.runtime_for(w.app, w.toks["sp"]["token"], w.a)
    rows = [{"id": i, "name": f"canary-{i}", "ok": True} for i in range(300)]
    body = json.dumps({"model": "claude-sonnet-4-5", "max_tokens": 10, "messages": [
        {"role": "user", "content": "summarise"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": json.dumps({"rows": rows})}]},
    ]}).encode()
    with rt.acting_as(project=w.prj_a, run="parity_run_c"):
        c = rt.begin("/v1/messages", {"content-type": "application/json", "X-CC-Project": w.prj_a}, body)
        out = c.reply(200, epg.reply("ok", input_tokens=3000, output_tokens=20))
        assert out["ok"], out
        c.close()
    rt.close()
    run = runtime_api.run_uuid(w.a, "parity_run_c")
    comps = {r[0]: r for r in _sql(w, "SELECT component, action, tokens_before, tokens_after, duration_ms FROM cc_trace_steps "
                                      "WHERE run_id = %s::uuid", (run,))}
    assert set(comps) >= {"compiler"}, comps
    assert comps["json_toon"][1] == "applied" and comps["json_toon"][2] > comps["json_toon"][3] > 0, comps
    assert "compiler" in comps and "dictionary" in comps
    assert comps["forward"][4] is not None
    saved, provider = _sql(w, "SELECT compression_tokens_saved, provider FROM cc_runs WHERE run_id = %s::uuid", (run,))[0]
    assert saved > 0 and provider == "anthropic"
    assert _sql(w, "SELECT 1 FROM cc_trace_steps WHERE detail::text LIKE '%%canary%%'") == []
