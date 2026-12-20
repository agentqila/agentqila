"""cc_attachment_events: the DDL in schema.sql, the insert, the summary read and its dashboard route."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from context_compiler import attachments_store as store
from _scratch_pg import requires_postgres, scratch_dsn

RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
REQ = "11111111-2222-4333-8444-555555555555"
SCHEMA = Path(__file__).resolve().parents[1] / "context_compiler" / "metrics" / "schema.sql"


def test_schema_sql_carries_the_ddl_verbatim_and_idempotent():
    sql = SCHEMA.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert store.ATTACHMENTS_DDL.strip() in sql
    for line in store.ATTACHMENTS_DDL.strip().splitlines():
        if line.startswith("CREATE"):
            assert "IF NOT EXISTS" in line, line


def test_insert_params_bound_every_text_and_never_add_columns():
    p = store.insert_params({"request_id": REQ, "event": "inclusion", "model": "m" * 500, "repeat": 1,
                             "est_tokens": "12", "name_digest": None, "unknown": "x"})
    assert len(p["model"]) == 128 and p["repeat"] is True and p["est_tokens"] == 12
    assert p["name_digest"] is None and p["position"] == "" and p["est_status"] == "unavailable"
    assert "unknown" not in p


@requires_postgres
def test_rows_round_trip_and_summarise_on_postgres():
    import psycopg
    with scratch_dsn("cc_att") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(store.ATTACHMENTS_DDL)
            conn.execute(store.ATTACHMENTS_DDL)  # idempotent
            now = datetime.now(timezone.utc)
            assert store.summary(conn, now - timedelta(days=1))["inclusions"] == 0
            rows = [{"request_id": REQ, "run_id": RUN, "event": "upload", "block": "upload", "attachment_id": "att_1"}]
            rows += [{"request_id": REQ, "run_id": RUN, "event": "inclusion", "block": "image", "attachment_id": "att_1",
                      "inspection": "reference_only", "resolution": "mapped", "repeat": i > 0,
                      "est_status": "estimated", "est_tokens": 1296} for i in range(20)]
            with conn.cursor() as cur:
                cur.executemany(store.INSERT_SQL, [store.insert_params(r) for r in rows])
            conn.commit()
            s = store.summary(conn, now - timedelta(days=1), RUN)
            assert (s["uploads"], s["inclusions"], s["repeat_inclusions"], s["unique_attachments"]) == (1, 20, 19, 1)
            assert (s["mapped"], s["est_tokens"], s["by_block"]) == (20, 20 * 1296, [{"block": "image", "n": 20}])
            assert "not counted as zero" in s["note"]


def test_a_missing_table_reads_as_zero():
    class Conn:
        def execute(self, *a):
            raise type("UndefinedTable", (Exception,), {})()

        def rollback(self):
            pass

    s = store.summary(Conn(), datetime.now(timezone.utc))
    assert s["inclusions"] == 0 and s["by_block"] == []


def test_the_ledger_is_purged_with_the_other_tables():
    from context_compiler.metrics.postgres import RETENTION_TABLES
    assert ("cc_attachment_events", "created_at") in RETENTION_TABLES


def test_every_row_has_a_unique_event_id_and_a_retried_insert_adds_nothing():
    a = store.insert_params({"request_id": REQ})
    b = store.insert_params({"request_id": REQ})
    assert a["event_id"] != b["event_id"] and len(a["event_id"]) == 36
    assert store.insert_params({"request_id": REQ, "event_id": a["event_id"]})["event_id"] == a["event_id"]
    assert store.INSERT_SQL.rstrip().endswith("ON CONFLICT DO NOTHING")
    assert "CREATE UNIQUE INDEX IF NOT EXISTS idx_attachment_events_event" in store.ATTACHMENTS_DDL
    assert "ADD COLUMN IF NOT EXISTS event_id UUID" in store.ATTACHMENTS_DDL


def test_the_host_stamps_one_event_id_per_row(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from context_compiler.attachments import AttachmentHost
    monkeypatch.setenv("CC_ATTACH_KEY_PATH", str(tmp_path / "attach.key"))
    h = AttachmentHost.from_env()
    h.observer = SimpleNamespace(
        observe_request=lambda *a: json.dumps({"summary": {}, "rows": [{"event": "inclusion"}, {"event": "inclusion"}]}),
        account_scope=lambda *a: "")
    trace = SimpleNamespace(request_id="r1", run_id=None, usage_detail={}, attachment_rows=[])
    h.request(trace, "/v1/messages", b"{}", "m", {})
    ids = [r["event_id"] for r in trace.attachment_rows]
    assert len(ids) == 2 and len(set(ids)) == 2
