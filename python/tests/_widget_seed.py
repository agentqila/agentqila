"""One seeded scratch database for the widget tests: the shared-definitions seed of test_metric_parity_pg (roots with a
sub-agent run, an unattributed run, usage of every run, usage with no run, an out-of-window run) plus what the new
catalogue metrics read: usage latency, trace steps (compression facts, a warned step, a failed stage, a guard block,
a request with no run) and an application. Window of every widget test: the last 30 days."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from test_metric_parity_pg import _seed

pytest.importorskip("fastapi")
from context_compiler import catalog_store as store  # noqa: E402

__all__ = ["requires_postgres", "seeded", "step"]


def step(c, rid, request, component, action, when, detail=None, agent="agent"):
    c.execute("""INSERT INTO cc_trace_steps (created_at, request_id, conversation_id, agent_id, seq, component, action,
                 decision, tokens_before, tokens_after, duration_ms, detail, run_id)
                 VALUES (%s, %s, '', %s, 1, %s, %s, '', 0, 0, 1, %s::jsonb, %s)""",
              (when, request, agent, component, action, json.dumps(detail or {}), rid))


def seeded():
    """A context manager yielding (dsn, ids) with ids = workspace, application, since, now, run ids by name."""
    import contextlib
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL

    @contextlib.contextmanager
    def _cm():
        with scratch_dsn("cc_widget") as dsn:
            with psycopg.connect(dsn) as c:
                c.execute(SCHEMA_SQL)
                store.ensure_schema(c)
                store.apply_r2_migration(c, [("alice", "admin", True)])
                c.commit()
                w, app, since, now = _seed(c)
                runs = {f"r{i}": str(r) for i, (r,) in enumerate(c.execute(
                    "SELECT run_id FROM cc_runs ORDER BY started_at").fetchall())}
                old, a, a1, b, d = (runs[k] for k in ("r0", "r1", "r2", "r3", "r4"))  # oldest start first
                # usage latency: 100 ms per row id (so a P95 exists), never for the unattributed rows
                c.execute("UPDATE cc_llm_usage SET latency_ms = 100 * id WHERE run_id IS NOT NULL")
                # trace steps (in the window): compression facts per request, one warned, one failed stage, one guard block
                t = now - timedelta(hours=5)
                step(c, a, str(uuid.uuid4()), "compress", "applied", t,
                     {"compression_tokens_saved": 100, "compression_usd_saved": 0.5})
                r2 = str(uuid.uuid4())
                step(c, a1, r2, "compress", "applied", t, {"compression_tokens_saved": 50, "compression_usd_saved": 0.25})
                step(c, a1, r2, "compress", "error", t)
                r3 = str(uuid.uuid4())
                step(c, b, r3, "compress", "applied", t, {"compression_tokens_saved": 10, "compression_usd_saved": 0.1})
                step(c, b, r3, "safety_check", "warned", t)
                r4 = str(uuid.uuid4())
                step(c, d, r4, "compress", "applied", t, {"compression_tokens_saved": 7, "compression_usd_saved": 0.07})
                step(c, d, r4, "runaway_guard", "blocked", t)  # never sent: saved nothing
                step(c, None, str(uuid.uuid4()), "compress", "error", t)  # a failed stage, no run
                step(c, old, str(uuid.uuid4()), "compress", "applied", now - timedelta(days=40),
                     {"compression_tokens_saved": 999, "compression_usd_saved": 9.0})
                c.commit()
            yield dsn, {"workspace": w, "application": app, "since": since, "now": now, "a": a, "a1": a1, "b": b,
                        "d": d, "old": old}
    return _cm()
