"""Shared fixtures of the async evaluation pipeline tests (phase E8): a scratch Postgres (never ccdb), a fake judge HTTP
server (never a real provider), seeded finished runs and a `PipelineWorkers` with a fake clock."""
from __future__ import annotations

import contextlib
import json
import threading
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from _scratch_pg import scratch_dsn

WS = "ws_a"
KEY_ENV = "CC_MODEL_SECRET_E8_JUDGE"
T0 = datetime(2026, 11, 19, 12, 0, 0, tzinfo=timezone.utc)
CLIENT = "agent-demo"


class FakeJudge:
    """An OpenAI-compatible endpoint on loopback. `mode`: ok | down (503) | slow. Counts calls and keeps the prompts it saw."""

    def __init__(self):
        self.mode, self.calls, self.prompts, self.lock = "ok", 0, [], threading.Lock()
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length", 0)))
                with outer.lock:
                    outer.calls += 1
                    outer.prompts.append(body.decode("utf8", "replace"))
                    mode = outer.mode
                if mode == "down":
                    self.send_response(503)
                    self.end_headers()
                    return
                reply = {"choices": [{"message": {"content": '{"score": 4, "reason": "fine"}'}}],
                         "usage": {"prompt_tokens": 100, "completion_tokens": 10}}
                raw = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class _Pool:
    def __init__(self, dsn):
        self.dsn = dsn

    @contextlib.contextmanager
    def connection(self):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as c:
            yield c


class Db:
    def __init__(self, dsn):
        self._pool = _Pool(dsn)


def judging_settings(url, **extra):
    base = {"evaluation_judging": "content", "judge_provider": "openai_compatible", "judge_model": "fake-judge", "judge_base_url": url,
            "judge_price_in": "100", "judge_price_out": "100", "judge_key_env": KEY_ENV}
    base.update(extra)
    return base


@contextlib.contextmanager
def world(coverage=None, judging=None, store=True, privacy="standard", client_store=True):
    """(dsn, workers, judge, clock) with a workspace row holding the judging and coverage settings."""
    import psycopg
    from context_compiler import catalog_store, runs
    from context_compiler import eval_judging as ejs
    from context_compiler.eval_pipeline_workers import PipelineWorkers
    from context_compiler.metrics.postgres import SCHEMA_SQL
    judge = FakeJudge()
    clock = [T0]
    try:
        with scratch_dsn("cc_e8") as dsn:
            with psycopg.connect(dsn, autocommit=True) as c:
                c.execute(SCHEMA_SQL)
                c.execute(runs.RUN_TABLES_SQL)
                catalog_store.ensure_schema(c)
                c.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_t', 'T') ON CONFLICT DO NOTHING")
                c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_a', 'org_t', 'A') ON CONFLICT DO NOTHING")
                settings = {**judging_settings(judge.url, **(judging or {})), "coverage_mode": "all", "budget_daily_usd": "50",
                            "coverage_metrics": "answer_relevancy", "worker_concurrency": "4", "rate_limit_per_min": "600", **(coverage or {})}
                c.execute("INSERT INTO cc_eval_judging_settings (workspace_id, settings) VALUES (%s, %s::jsonb)", (WS, json.dumps(settings)))

            def factory(values, environ, privacy_mode="standard"):
                j = ejs.build_judge(values, environ, privacy_mode=privacy_mode)
                j._sleep = lambda s: None  # the judge's own retries do not sleep in tests
                return j

            workers = PipelineWorkers(lambda: Db(dsn), lambda ws: (privacy, store), lambda: "content", environ={KEY_ENV: "test-key"},
                                      judge_factory=factory, client_limits=lambda: {CLIENT: {"store_content": client_store}},
                                      clock=lambda: clock[0])
            yield dsn, workers, judge, clock
    finally:
        judge.close()


def seed_run(dsn, *, ended=None, answer="The deploy finished.", question="Did the deploy finish?", context=(), protection="redacted",
             privacy="standard", client=CLIENT, agent="triage", failed=False, ws=WS, tools=(), plan=None):
    """One finished run with stored content. Returns its run id."""
    import psycopg
    rid = str(uuid.uuid4())
    ended = ended or (T0 - timedelta(minutes=2))
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("INSERT INTO cc_runs (run_id, client, agent_name, privacy_mode, errors, started_at, ended_at) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                  (rid, client, agent, privacy, 1 if failed else 0, ended - timedelta(minutes=1), ended))
        c.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id) VALUES (%s,%s) ON CONFLICT DO NOTHING", (rid, ws))
        parts = [("user_message", "user_message", question)] + [("rag", "tool_result", t) for t in context] + [("assistant_response", "assistant_response", answer)]
        for source_type, source_name, text in parts:
            pid = str(uuid.uuid4())
            c.execute("INSERT INTO cc_telemetry(packet_id,agent_id,input_tokens,output_tokens,compression_ratio,quality_score,latency_ms,run_id,source_name,source_type) "
                      "VALUES (%s,'a',1,1,1,1,1,%s,%s,%s)", (pid, rid, source_name, source_type))
            c.execute("INSERT INTO cc_content(packet_id, original_text, compressed_text, original_tokens, compressed_tokens, source_type, source_name, protection) "
                      "VALUES (%s,%s,%s,1,1,%s,%s,%s)", (pid, text, text, source_type[:20], source_name, protection))
        if plan:  # opt-in plan text: a cc_content row whose packet id is the plan tool span
            sid = str(uuid.uuid4())
            c.execute("INSERT INTO cc_spans (span_id, agent_id, start_time, run_id) VALUES (%s,'a',%s,%s)", (sid, ended, rid))
            c.execute("INSERT INTO cc_content(packet_id, original_text, compressed_text, original_tokens, compressed_tokens, source_type, source_name, protection) "
                      "VALUES (%s,%s,%s,1,1,'plan_text','TodoWrite','redacted')", (sid, plan, plan))
        for t in tools:
            c.execute("INSERT INTO cc_tool_decisions (request_id, run_id, tool, outcome) VALUES (%s,%s,%s,'allowed')", (str(uuid.uuid4()), rid, t))
    return rid


def q(dsn, sql, args=()):
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as c:
        cur = c.execute(sql, args or None)
        return cur.fetchall() if cur.description else []


def jobs(dsn, rid=None):
    sql = "SELECT run_id, metric, state, reason, attempts, charge_usd FROM cc_eval_jobs" + (" WHERE run_id = %s" if rid else "") + " ORDER BY job_id"
    return q(dsn, sql, (rid,) if rid else ())
