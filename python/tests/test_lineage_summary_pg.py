"""GET /api/lineage: the summary covers the whole 24 h window, the node list is cut at 200 and says so."""
from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

pytestmark = requires_postgres


def test_summary_is_over_the_window_not_the_newest_200_packets(monkeypatch):
    import psycopg
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    from context_compiler.metrics.postgres import SCHEMA_SQL
    now = datetime.now(timezone.utc)
    with scratch_dsn("cc_lineage") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            # 250 packets in the window: the newest 200 are compressed 50%, the older 50 are untouched
            for i in range(250):
                inp, out = (1000, 500) if i < 200 else (1000, 1000)
                c.execute("INSERT INTO cc_telemetry (packet_id, agent_id, timestamp, source_type, source_name, input_tokens, output_tokens, compression_ratio, quality_score, latency_ms)"
                          " VALUES (%s, 'a', %s, 'tool', 't', %s, %s, 1, 1, 1)", (str(__import__('uuid').uuid4()), now - timedelta(minutes=i), inp, out))
            c.commit()

        class _Pool:
            @contextlib.contextmanager
            def connection(self):
                with psycopg.connect(dsn) as conn:
                    yield conn

        class _DB:
            read_only = False
            _pool = _Pool()

            def reap_stale_spans(self, *a, **k):
                return 0

        monkeypatch.setattr(server, "_get_db", lambda d: _DB())
        cl = TestClient(server.create_app("x"), raise_server_exceptions=False)
        cl.headers["Authorization"] = "Bearer " + create_token("test", "admin")
        d = cl.get("/api/lineage").json()
        assert len(d["nodes"]) == 200 and d["truncated"] is True and d["total"] == 250
        s = d["summary"]
        assert s["total_nodes"] == 250 and s["total_original_tokens"] == 250_000
        assert s["total_current_tokens"] == 150_000 and s["savings_pct"] == 40.0  # 200 newest alone would say 50
