"""Shared fixtures of the judges tests: a scratch Postgres (never ccdb), seeded finished runs (from the E8 world) and a
`JudgeEngine` that can only ever talk to a `StubJudgeClient` (no provider, no key, no socket)."""
from __future__ import annotations

import contextlib
import json
from datetime import datetime, timedelta, timezone

import os

os.environ.setdefault("CC_JUDGES_ALLOW_STUB", "1")  # the stub provider is test-only (judge_store.stub_allowed)

from _e8_world import CLIENT, T0, WS, Db, q, seed_run  # noqa: F401  (re-exported for the tests)
from _scratch_pg import scratch_dsn

#: A judge version that costs real-looking money in the estimate: 512 output tokens at $100 per million is about $0.05.
BODY = {"prompt": "Rate the answer {output} to the question {input}. Reply {\"score\": <1-5>}", "scale": "ordinal_1_5",
        "evidence": ["input", "response"], "provider": "stub", "model": "stub-model", "price_in_per_mtok": 100.0,
        "price_out_per_mtok": 100.0, "labels": []}


class NoDb:
    """A database handle that fails the test if anything opens a connection (the flag-off proof)."""
    @property
    def _pool(self):
        raise AssertionError("the database was touched")


@contextlib.contextmanager
def jworld(env=None, mode="content", store_content=True, privacy="standard", client_store=True, stub=None):
    """(dsn, engine, stub, clock). `env` is the engine's environment (flags and caps); `mode` the judging mode of the workspace."""
    import psycopg
    from context_compiler import catalog_store, runs
    from context_compiler.judge_engine import JudgeEngine, StubJudgeClient
    from context_compiler.metrics.postgres import SCHEMA_SQL
    stub = stub or StubJudgeClient()
    clock = [T0]
    with scratch_dsn("cc_jdg") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
            c.execute(runs.RUN_TABLES_SQL)
            catalog_store.ensure_schema(c)
            c.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_t', 'T') ON CONFLICT DO NOTHING")
            c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_a', 'org_t', 'A') ON CONFLICT DO NOTHING")
            settings = {"evaluation_judging": mode, "judge_provider": "openai_compatible", "judge_model": "fake-judge",
                        "judge_base_url": "http://127.0.0.1:9", "judge_price_in": "100", "judge_price_out": "100", "judge_key_env": "CC_MODEL_SECRET_JUDGES_STUB"}
            c.execute("INSERT INTO cc_eval_judging_settings (workspace_id, settings) VALUES (%s, %s::jsonb)", (WS, json.dumps(settings)))
        environ = {"CC_JUDGES_RULES": "on", "CC_MODEL_SECRET_JUDGES_STUB": "not-a-key", **(env or {})}
        engine = JudgeEngine(lambda: Db(dsn), lambda ws: (privacy, store_content), lambda: "content", environ=environ,
                             client_factory=lambda body, ctx: stub, client_limits=lambda: {CLIENT: {"store_content": client_store}},
                             clock=lambda: clock[0])
        yield dsn, engine, stub, clock


def make_judge(dsn, slug="helpful", body=None, publish=True, scope="workspace"):
    """A published judge version 1 at workspace scope; returns judge_id."""
    import psycopg
    from context_compiler import judge_store as js
    with psycopg.connect(dsn, autocommit=True) as c:
        j = js.create_judge(c, name=slug.title(), slug=slug, description="", scope_kind=scope, scope_id=WS, org_id="org_t", workspace_id=WS,
                            owner="t", body=body or BODY, actor="t")
        if publish:
            js.publish(c, j["judge_id"], 1, "t")
        return j["judge_id"]


def make_rule(dsn, judge_id, *, pct=100.0, cap=2.0, name="r", enabled=True, version=1, priority=0, filters=None, target_kind="judge"):
    import psycopg
    from context_compiler import judge_store as js
    with psycopg.connect(dsn, autocommit=True) as c:
        r = js.create_rule(c, {"name": name, "scope_kind": "workspace", "scope_id": WS, "org_id": "org_t", "workspace_id": WS, "trigger": "run_completed",
                               "sample_pct": pct, "daily_cap_usd": cap, "target_kind": target_kind, "target_id": judge_id, "target_version": version,
                               "priority": priority, "filters": filters or {}}, "t", preview_cost_per_day=0.5)
        if enabled:
            js.set_enabled(c, r["rule_id"], True, "t")
        return r["rule_id"]


def execs(dsn, where="TRUE"):
    return q(dsn, f"SELECT run_id, judge_id, state, skip_code, error_code, cost_usd, rule_id FROM cc_judge_executions WHERE {where} ORDER BY execution_id")


def seed_runs(dsn, n, **kw):
    return [seed_run(dsn, agent=f"a{i}", **kw) for i in range(n)]
