"""cc_attachment_events: one row per Files API upload and per attachment occurrence in a model request. DDL,
insert and the summary read. Rows hold enums, counts and keyed digests only (cc-attach builds them); never content,
file names, URLs or file ids.

Kept identical to the block appended to metrics/schema.sql (a test checks it). The table is new, so its indexes
are created with it; indexes on existing large tables belong in runs.RUN_INDEX_STATEMENTS instead.
"""
from __future__ import annotations

import time
import uuid
from typing import Any

ATTACHMENTS_DDL = """
-- Attachment events (attachment-aware compilation, stage 1): uploads and occurrences, content-free.
CREATE TABLE IF NOT EXISTS cc_attachment_events (
    id                   BIGSERIAL PRIMARY KEY,
    event_id             UUID,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    request_id           UUID NOT NULL,
    run_id               UUID,
    event                VARCHAR(12) NOT NULL,
    api                  VARCHAR(16) NOT NULL DEFAULT '',
    model                VARCHAR(128) NOT NULL DEFAULT '',
    position             VARCHAR(64) NOT NULL DEFAULT '',
    block                VARCHAR(32) NOT NULL DEFAULT '',
    source               VARCHAR(16) NOT NULL DEFAULT '',
    inspection           VARCHAR(16) NOT NULL DEFAULT '',
    media_type           VARCHAR(100),
    sniffed_type         VARCHAR(64),
    extension            VARCHAR(8),
    bytes                BIGINT,
    width                INTEGER,
    height               INTEGER,
    attachment_id        VARCHAR(24),
    name_digest          VARCHAR(32),
    reference_digest     VARCHAR(32),
    resolution           VARCHAR(12) NOT NULL DEFAULT '',
    repeat               BOOLEAN NOT NULL DEFAULT FALSE,
    duplicate_in_request BOOLEAN NOT NULL DEFAULT FALSE,
    est_status           VARCHAR(12) NOT NULL DEFAULT 'unavailable',
    est_tokens           BIGINT,
    est_method           VARCHAR(48),
    est_reason           VARCHAR(32),
    registry_version     VARCHAR(24) NOT NULL DEFAULT '',
    limitation           VARCHAR(32)
);
ALTER TABLE cc_attachment_events ADD COLUMN IF NOT EXISTS event_id UUID;
CREATE UNIQUE INDEX IF NOT EXISTS idx_attachment_events_event ON cc_attachment_events(event_id);
CREATE INDEX IF NOT EXISTS idx_attachment_events_created ON cc_attachment_events(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_attachment_events_run ON cc_attachment_events(run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_attachment_events_attachment ON cc_attachment_events(attachment_id);
"""

_COLS = ("event_id", "request_id", "run_id", "event", "api", "model", "position", "block", "source", "inspection", "media_type",
         "sniffed_type", "extension", "bytes", "width", "height", "attachment_id", "name_digest", "reference_digest",
         "resolution", "repeat", "duplicate_in_request", "est_status", "est_tokens", "est_method", "est_reason",
         "registry_version", "limitation")
_CAST = {"event_id": "::uuid", "request_id": "::uuid", "run_id": "::uuid"}
INSERT_SQL = ("INSERT INTO cc_attachment_events (created_at, " + ", ".join(_COLS) + ") VALUES (to_timestamp(%(created_at)s), "
              + ", ".join(f"%({c})s{_CAST.get(c, '')}" for c in _COLS) + ")"
              " ON CONFLICT DO NOTHING")  # event_id is unique: a retried batch inserts nothing twice
_LIMITS = {"event": 12, "api": 16, "model": 128, "position": 64, "block": 32, "source": 16, "inspection": 16,
           "media_type": 100, "sniffed_type": 64, "extension": 8, "attachment_id": 24, "name_digest": 32,
           "reference_digest": 32, "resolution": 12, "est_status": 12, "est_method": 48, "est_reason": 32,
           "registry_version": 24, "limitation": 32}
_NOT_NULL = {"api", "model", "position", "block", "source", "inspection", "resolution", "registry_version"}


def insert_params(r: Any) -> dict:
    out: dict = {"created_at": float(r.get("created_at") or time.time())}
    for c in _COLS:
        v = r.get(c)
        if c in _LIMITS:
            v = None if v is None else str(v)[:_LIMITS[c]]
            if v is None and c in _NOT_NULL:
                v = ""
        elif c in ("repeat", "duplicate_in_request"):
            v = bool(v)
        elif c in ("bytes", "width", "height", "est_tokens"):
            v = int(v) if v is not None else None
        out[c] = v
    out["event_id"] = str(r.get("event_id") or uuid.uuid4())
    out["request_id"] = str(r["request_id"])
    out["run_id"] = r.get("run_id") or None
    out["est_status"] = out["est_status"] or "unavailable"
    return out


SUMMARY_SQL = """SELECT
    count(*) FILTER (WHERE event = 'upload'),
    count(*) FILTER (WHERE event = 'upload' AND repeat),
    count(*) FILTER (WHERE event = 'inclusion'),
    count(*) FILTER (WHERE event = 'inclusion' AND repeat),
    count(DISTINCT attachment_id),
    count(*) FILTER (WHERE event = 'inclusion' AND inspection = 'reference_only'),
    count(*) FILTER (WHERE event = 'inclusion' AND resolution = 'mapped'),
    count(*) FILTER (WHERE event = 'inclusion' AND est_status = 'estimated'),
    count(*) FILTER (WHERE event = 'inclusion' AND est_status = 'unavailable'),
    coalesce(sum(est_tokens) FILTER (WHERE event = 'inclusion'), 0)
FROM cc_attachment_events WHERE created_at >= %(since)s AND (%(run)s::uuid IS NULL OR run_id = %(run)s::uuid)
  AND (%(runs)s::uuid[] IS NULL OR run_id = ANY(%(runs)s::uuid[])){SET}"""
BY_BLOCK_SQL = """SELECT block, count(*) FROM cc_attachment_events
WHERE event = 'inclusion' AND created_at >= %(since)s AND (%(run)s::uuid IS NULL OR run_id = %(run)s::uuid)
  AND (%(runs)s::uuid[] IS NULL OR run_id = ANY(%(runs)s::uuid[])){SET}
GROUP BY block ORDER BY 2 DESC LIMIT 50"""
_KEYS = ("uploads", "repeat_uploads", "inclusions", "repeat_inclusions", "unique_attachments", "reference_only",
         "mapped", "estimated", "unavailable", "est_tokens")

#: Shown with every summary: what the estimate is, and is not.
ESTIMATE_NOTE = ("Estimated tokens are per-attachment estimates from the capability registry (labelled estimated; "
                 "providers report usage per request, not per file). Unavailable estimates are not counted as zero.")


def _soft(conn: Any, sql: str, p: dict) -> list:
    """Rows of `sql`, or [] when the table does not exist yet (proxy never ran with attachments on)."""
    try:
        return conn.execute(sql, p).fetchall()
    except Exception as e:
        if type(e).__name__ == "UndefinedTable":
            try:
                conn.rollback()
            except Exception:
                pass
            return []
        raise


def summary(conn: Any, since: Any, run_id: Any = None, run_ids: Any = None, run_set: Any = None) -> dict:
    """GET /api/attachments/summary: counts over the window (and run), by block, plus the estimate note. `run_set` (a
    view level's filter): only the events of the runs inside a department's or the organization's run set."""
    from context_compiler.catalog_store import run_set_clause
    clause, set_params = run_set_clause(run_set)
    p = {"since": since, "run": run_id, "runs": list(run_ids) if run_ids is not None else None, **set_params}
    got = _soft(conn, SUMMARY_SQL.replace("{SET}", clause), p)
    nums = dict(zip(_KEYS, (int(v or 0) for v in got[0]))) if got else {k: 0 for k in _KEYS}
    by_block = [{"block": b, "n": int(n)} for b, n in _soft(conn, BY_BLOCK_SQL.replace("{SET}", clause), p)]
    return {"since": since.isoformat(), "run_id": run_id, **nums, "by_block": by_block, "note": ESTIMATE_NOTE}
