"""Audit probe (not collected): the same two-turn workload through the real proxy and the real embedded runtime on
scratch Postgres databases, then a dump of what each stored, for docs/embedded-parity-audit.md.
Run: pytest python/tests/_probe_parity.py -s -k proxy|embedded ; output goes to $PARITY_OUT (a directory)."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

import proxy_session as ps
from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler.trace import TraceWriter
from test_runtime_api_pg import w  # noqa: F401

pytestmark = requires_postgres
OUT = Path(os.environ.get("PARITY_OUT", "."))


_ROWS = [{"id": i, "name": f"item{i}", "status": "ok", "tags": ["a", "b"], "value": i * 3} for i in range(60)]
MSGS = [{"role": "user", "content": "summarise the parity audit"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": json.dumps(_ROWS)}]}]


def dump(dsn: str, name: str, dash_calls=None) -> None:
    import psycopg
    out = {"tables": {}, "runs": [], "api": {}}
    with psycopg.connect(dsn) as conn:
        tabs = [r[0] for r in conn.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='public'")]
        for t in sorted(tabs):
            n = conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
            if n:
                cur = conn.execute(f'SELECT * FROM "{t}" ORDER BY 1 LIMIT 40')
                cols = [d.name for d in cur.description]
                out["tables"][t] = {"count": n, "columns": cols,
                                    "rows": [[(str(v)[:200] if v is not None else None) for v in r] for r in cur.fetchall()]}
        out["runs"] = [str(r[0]) for r in conn.execute("SELECT run_id FROM cc_runs ORDER BY started_at")]
    if dash_calls:
        out["api"] = dash_calls(out["runs"])
    (OUT / f"{name}.json").write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")


def dash_api(app):
    def calls(runs):
        db = app.state.database()
        res = {}
        for rid in runs:
            for nm in ("query_run", "query_run_requests", "query_run_context", "query_run_timeline", "query_run_health",
                       "query_run_agents", "query_run_advisor", "query_run_warnings", "query_run_lineage",
                       "query_run_tool_graph", "query_run_plan", "query_run_delegation", "query_run_time_use"):
                try:
                    res[f"{rid[:8]}:{nm}"] = getattr(db, nm)(rid)
                except Exception as e:  # noqa: BLE001
                    res[f"{rid[:8]}:{nm}"] = {"EXC": f"{type(e).__name__}: {e}"[:300]}
        return res
    return calls


def test_proxy(monkeypatch):
    from context_compiler.metrics.postgres import PostgresSink, SCHEMA_SQL
    import psycopg
    import _embedded_pg as epg
    proxy = ps.load_proxy("cc_proxy_parity_probe")
    with scratch_dsn("cc_parity_px") as dsn:
        epg.schema(dsn)
        sink = PostgresSink(dsn)
        s = ps.start(proxy, monkeypatch, TraceWriter(sink), pg=sink)
        try:
            body = {"model": "claude-sonnet-4-5", "max_tokens": 50, "messages": MSGS}
            for _ in range(2):
                st, _b = s.post(body)
                assert st == 200
            assert s.settle(2)
            time.sleep(1.0)
            sink.flush() if hasattr(sink, "flush") else None
            time.sleep(1.0)
            app = epg.app_for(dsn)
            dump(dsn, "proxy", dash_api(app))
        finally:
            s.close()
            try:
                sink._pool.close()
            except Exception:
                pass


def test_embedded(w):
    import _embedded_pg as epg
    rt = epg.runtime_for(w.app, w.toks["sp"]["token"], w.a)
    with rt.acting_as(project=w.prj_a, run="parity_run_1"):
        for _ in range(2):
            c = rt.begin("/v1/messages", {"content-type": "application/json", "X-CC-Project": w.prj_a},
                         json.dumps({"model": epg.MODEL, "max_tokens": 50, "messages": MSGS}).encode())
            assert c.reply(200, epg.reply("hi", input_tokens=3000, output_tokens=50))["ok"]
            c.close()
    rt.close()
    dump(w.dsn, "embedded", dash_api(w.app))
