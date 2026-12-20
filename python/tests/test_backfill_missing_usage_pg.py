"""scripts/backfill_missing_usage.py on a scratch database: finds applied usage_record steps with no usage row,
prices them, dry-runs without writing, and --apply inserts once (re-running adds nothing)."""
from __future__ import annotations

import importlib.util
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "backfill_missing_usage.py"


def _load():
    spec = importlib.util.spec_from_file_location("backfill_missing_usage", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_dry_run_writes_nothing_and_apply_inserts_each_missing_row_once():
    import psycopg
    from context_compiler.llm_usage import cost_of
    from context_compiler.metrics.postgres import SCHEMA_SQL
    m = _load()
    now = datetime.now(timezone.utc)
    t0 = now - timedelta(hours=2)
    run = str(uuid.uuid4())
    have, miss1, miss2, nomodel = (str(uuid.uuid4()) for _ in range(4))
    det = {"input_tokens": 100, "cache_read_tokens": 5000, "cache_write_tokens": 2000, "cache_write_1h_tokens": 500,
           "output_tokens": 300}
    with scratch_dsn("cc_bfu") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
            c.execute("INSERT INTO cc_runs (run_id, model, started_at, ended_at) VALUES (%s, 'claude-sonnet-5-5', %s, %s)",
                      (run, t0, now))

            def step(rid, comp, act, detail, at, rn=run):
                c.execute("INSERT INTO cc_trace_steps (created_at, request_id, seq, component, action, decision, detail,"
                          " run_id, agent_id, turn_seq) VALUES (%s, %s, 0, %s, %s, '', %s, %s, 'ag', 3)",
                          (at, rid, comp, act, json.dumps(detail), rn))
            for i, rid in enumerate((have, miss1, miss2)):
                step(rid, "usage_record", "applied", det, t0 + timedelta(minutes=i))
            step(miss1, "provider_policy", "passed", {"model": "claude-opus-5-5"}, t0 + timedelta(seconds=1))  # model from the request
            step(nomodel, "usage_record", "applied", det, t0 + timedelta(minutes=5), rn=None)  # no run, no model
            step(str(uuid.uuid4()), "usage_record", "skipped", {}, t0)  # not applied: ignored
            c.execute("INSERT INTO cc_llm_usage (agent_id, model, input_tokens, cache_read_tokens, cache_write_tokens,"
                      " output_tokens, run_id, request_id) VALUES ('ag', 'm', 1, 0, 0, 1, %s, %s)", (run, have))

            before = c.execute("SELECT COUNT(*) FROM cc_llm_usage").fetchone()[0]
            out = m.run(dsn, t0 - timedelta(hours=1), now, apply=False)
            assert out["mode"] == "dry-run" and out["missing_rows"] == 3 and out["no_model"] == 1
            assert out["by_model"] == {"claude-opus-5-5": 1, "claude-sonnet-5-5": 1}
            want = (cost_of("claude-opus-5-5", 100, 300, 5000, 2000, 500)["cost"]
                    + cost_of("claude-sonnet-5-5", 100, 300, 5000, 2000, 500)["cost"])
            assert out["estimated_usd"] == pytest.approx(round(want, 4))
            assert c.execute("SELECT COUNT(*) FROM cc_llm_usage").fetchone()[0] == before  # dry run wrote nothing

            out = m.run(dsn, t0 - timedelta(hours=1), now, apply=True)
            assert out["written"] == 3
            rows = c.execute("SELECT model, input_tokens, cache_write_1h_tokens, run_id::text, turn_seq, latency_ms FROM"
                             " cc_llm_usage WHERE request_id = %s", (miss1,)).fetchall()
            assert rows == [("claude-opus-5-5", 100, 500, run, 3, None)]
            assert m.run(dsn, t0 - timedelta(hours=1), now, apply=True)["written"] == 0  # idempotent
            assert c.execute("SELECT COUNT(*) FROM cc_llm_usage").fetchone()[0] == before + 3


def test_apply_without_since_is_refused(capsys, monkeypatch):
    m = _load()
    monkeypatch.setenv("CC_METRICS_DSN", "postgresql://x")
    assert m.main(["--apply"]) == 2
