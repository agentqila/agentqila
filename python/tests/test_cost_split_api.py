"""The thinking / acting / answering output split in the cost API blocks, on a scratch Postgres database (never ccdb)."""
from __future__ import annotations

import time
import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store, cost_api, cost_store as cs
from context_compiler.cost_tracker import get_pricing

pytestmark = requires_postgres

OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"


@pytest.fixture
def conn():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_splitapi") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True)])
            c.commit()
            yield c


def _row(conn, model, out, th=0, tx=0, tl=0, basis="", harness="", run_id=None):
    from context_compiler.llm_usage import usage_row
    r = {**usage_row(model, {"input_tokens": 10, "output_tokens": out}), "request_id": str(uuid.uuid4()),
         "thinking_tokens": th, "text_tokens": tx, "tool_tokens": tl, "output_split_basis": basis, "harness": harness, "run_id": run_id}
    cols = list(r)
    conn.execute(f"INSERT INTO cc_llm_usage ({', '.join(cols)}) VALUES ({', '.join('%s' for _ in cols)})",
                 [r[c] for c in cols])


def _block(conn):
    conn.commit()
    return cost_api.org_cost(conn, "30d", time.time())


def test_split_sums_to_output_cost(conn):
    _row(conn, OPUS, 100, 60, 30, 10, "reported", "claude-code")
    _row(conn, SONNET, 200, 50, 100, 50, "estimated", "codex")
    blk = _block(conn)["totals"]
    s = blk["output_split"]
    assert (s["thinking_tokens"], s["acting_tokens"], s["answering_tokens"]) == (110, 60, 130)
    want = 100 * get_pricing(OPUS)["output"] / 1e6 + 200 * get_pricing(SONNET)["output"] / 1e6
    got = s["thinking_usd"] + s["acting_usd"] + s["answering_usd"]
    assert abs(got - want) < 1e-9
    from datetime import datetime, timedelta, timezone
    sps = cs.workspace_spend(conn, datetime.now(timezone.utc) - timedelta(days=1))
    assert abs(got - sum(v["cost_output"] for v in sps.values())) < 1e-9
    assert {m["model"] for m in blk["by_model"]} == {OPUS, SONNET}
    assert sum(m["thinking_tokens"] for m in blk["by_model"]) == 110


def test_old_rows_are_unsplit(conn):
    _row(conn, OPUS, 500)                  # an old row: basis ''
    _row(conn, OPUS, 70, basis="none")     # nothing to split
    _row(conn, OPUS, 30, 10, 10, 10, "future-value")  # unknown basis: unsplit, never dropped
    _row(conn, OPUS, 100, 60, 30, 10, "reported")
    s = _block(conn)["totals"]["output_split"]
    assert s["unsplit_tokens"] == 600
    total = s["thinking_tokens"] + s["acting_tokens"] + s["answering_tokens"] + s["unsplit_tokens"]
    assert total == 500 + 70 + 30 + 100
    assert s["thinking_tokens"] == 60 and s["acting_tokens"] == 10 and s["answering_tokens"] == 30


def test_by_harness_groups(conn):
    _row(conn, OPUS, 100, 60, 30, 10, "reported", "claude-code")
    _row(conn, OPUS, 100, 10, 80, 10, "reported", "claude-code")
    _row(conn, OPUS, 100, 0, 100, 0, "reported", "codex")
    _row(conn, OPUS, 40)
    by = {h["harness"]: h for h in _block(conn)["totals"]["by_harness"]}
    assert set(by) == {"claude-code", "codex", ""}
    assert by["claude-code"]["thinking_tokens"] == 70 and by["claude-code"]["answering_tokens"] == 110
    assert by["codex"]["answering_tokens"] == 100 and by[""]["unsplit_tokens"] == 40


def test_estimated_share(conn):
    _row(conn, OPUS, 100, 60, 30, 10, "reported")
    _row(conn, OPUS, 300, 100, 100, 100, "estimated")
    _row(conn, OPUS, 900)
    assert _block(conn)["totals"]["output_split"]["estimated_share"] == pytest.approx(0.75)


def test_no_rows_is_zero_not_missing(conn):
    s = _block(conn)["totals"]["output_split"]
    assert s["estimated_share"] == 0.0 and s["unsplit_tokens"] == 0 and s["thinking_usd"] == 0.0


def test_workspace_cost_carries_split(conn):
    from datetime import datetime, timezone
    from context_compiler import workspace_store as wstore
    now = datetime.now(timezone.utc)
    for ws in ("ws_x", "ws_y"):
        conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES (%s, 'org_default', %s)", (ws, ws))
    runs = {}
    for ws in ("ws_x", "ws_y"):
        runs[ws] = str(uuid.uuid4())
        conn.execute("INSERT INTO cc_runs (run_id, title, model, started_at, ended_at, requests) "
                     "VALUES (%s, 't', %s, %s, %s, 1)", (runs[ws], OPUS, now, now))
        wstore.attribute_run(conn, {"run_id": runs[ws], "workspace": ws, "principal": "alice"})
    _row(conn, OPUS, 100, 60, 30, 10, "reported", "codex", run_id=runs["ws_x"])
    _row(conn, OPUS, 999, 500, 400, 99, "reported", "aider", run_id=runs["ws_y"])
    conn.commit()
    out = cost_api.workspace_cost(conn, "ws_x", "30d", time.time())
    s = out["output_split"]
    assert (s["thinking_tokens"], s["acting_tokens"], s["answering_tokens"]) == (60, 10, 30)
    assert [h["harness"] for h in out["by_harness"]] == ["codex"]
    assert [m["model"] for m in out["by_model"]] == [OPUS]
