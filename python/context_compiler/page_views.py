"""The content-free page-view counter (page-consolidation plan, section 9): how many times each dashboard page was opened
per day, so the next round of layout decisions rests on counts.

What is stored: `cc_page_views(org_id, page_id, day, count)`. page_id is a route pattern (`/runs/:runId`), never an id, query
or hash; there is no user, session, address, run id, content, timing or referrer column, and nothing here reads one. OFF by
default: the organization setting `cc_usage_settings.page_views` (Settings > Privacy, "counts of page opens per day, nothing
else"); with it off a report writes nothing.

The decisions are Rust's (`cc-analytics::pageviews` through `_core.page_views_*`): is this a route pattern, may it be counted,
which day is the 90-day cutoff, how a window sums up, the CSV. This module only runs SQL with their answers and keeps a
small in-process rate limit. A core without these functions (built before this feature) makes every call here raise
PageViewsUnavailable, never a wrong answer."""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Deque, Optional

ORG_DEFAULT = "org_default"  # catalog.ORG_DEFAULT (asserted equal by the tests; no import cycle here)
#: The columns of cc_page_views: counts only. A test pins this list (nothing may be added without a decision).
PAGE_VIEW_COLUMNS = ("org_id", "page_id", "day", "count")
#: Retention, days (cc-analytics `RETENTION_DAYS`; test_page_views asserts the two agree).
RETENTION_DAYS = 90
#: Reports a process accepts per minute (all clients together); more are answered 429 and not counted.
RATE_PER_MINUTE = 600

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS cc_page_views (
    org_id  VARCHAR(48) NOT NULL DEFAULT 'org_default',
    page_id VARCHAR(64) NOT NULL,
    day     DATE NOT NULL,
    count   INT NOT NULL DEFAULT 0,
    PRIMARY KEY (org_id, page_id, day)
)""",
    "CREATE INDEX IF NOT EXISTS idx_page_views_day ON cc_page_views(day)",
    """CREATE TABLE IF NOT EXISTS cc_usage_settings (
    org_id     VARCHAR(48) PRIMARY KEY,
    page_views BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by VARCHAR(255) NOT NULL DEFAULT 'system'
)""",
)

UPSERT_SQL = ("INSERT INTO cc_page_views (org_id, page_id, day, count) VALUES (%s, %s, %s, 1) "
              "ON CONFLICT (org_id, page_id, day) DO UPDATE SET count = cc_page_views.count + 1")


class PageViewsUnavailable(RuntimeError):
    """The loaded core has no page-view functions (it predates this feature): rebuild it."""


def _core() -> Any:
    from context_compiler import _core as core
    if not hasattr(core, "page_views_decide"):
        raise PageViewsUnavailable("the native core has no page_views_* functions: rebuild it (python dev_build_core.py)")
    return core


def today_utc() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def ensure_schema(conn: Any) -> None:
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    for stmt in SCHEMA:
        conn.execute(stmt)


def _table_exists(conn: Any, table: str) -> bool:
    return bool(conn.execute("SELECT to_regclass(%s) IS NOT NULL", (table,)).fetchone()[0])


# ---- the organization setting (default OFF) ----

def is_enabled(conn: Any, org_id: str = ORG_DEFAULT) -> bool:
    """True only when the org switched the counter on. No table, no row, or any failure to read: off."""
    try:
        if not _table_exists(conn, "cc_usage_settings"):
            return False
        row = conn.execute("SELECT page_views FROM cc_usage_settings WHERE org_id = %s", (org_id,)).fetchone()
    except Exception:  # noqa: BLE001 - a counter must never be on by accident
        return False
    return bool(row and row[0])


def set_enabled(conn: Any, enabled: bool, actor: str, org_id: str = ORG_DEFAULT) -> bool:
    """Switch the counter on or off for the org; True when the value changed. Turning it off keeps the stored counts
    (they expire in 90 days); nothing new is written."""
    ensure_schema(conn)
    before = is_enabled(conn, org_id)
    conn.execute(
        "INSERT INTO cc_usage_settings (org_id, page_views, updated_by) VALUES (%s, %s, %s) "
        "ON CONFLICT (org_id) DO UPDATE SET page_views = EXCLUDED.page_views, updated_at = NOW(), "
        "updated_by = EXCLUDED.updated_by", (org_id, bool(enabled), str(actor)[:255]))
    return before != bool(enabled)


# ---- writing ----

def record(conn: Any, raw_page_id: Any, org_id: str = ORG_DEFAULT, today: Optional[str] = None) -> dict:
    """Count one open of a page. `{"counted": True, "page_id"}` or `{"counted": False, "reason": "off"|"invalid"}`;
    with the setting off (or the table missing) nothing is written."""
    core = _core()
    enabled = is_enabled(conn, org_id)
    decision = json.loads(core.page_views_decide(enabled, raw_page_id if isinstance(raw_page_id, str) else ""))
    if decision.get("action") != "count":
        return {"counted": False, "reason": decision.get("reason", "invalid")}
    conn.execute(UPSERT_SQL, (org_id, decision["page_id"], today or today_utc()))
    return {"counted": True, "page_id": decision["page_id"]}


def purge_old(conn: Any, today: Optional[str] = None) -> int:
    """Delete every org's rows older than the retention (the cutoff day is Rust's); returns the rows deleted."""
    cutoff = _core().page_views_cutoff(today or today_utc(), RETENTION_DAYS)
    if cutoff is None or not _table_exists(conn, "cc_page_views"):
        return 0
    return conn.execute("DELETE FROM cc_page_views WHERE day < %s", (cutoff,)).rowcount


# ---- reading (admin) ----

def _rows(conn: Any, org_id: str, days: int, today: str) -> list:
    if not _table_exists(conn, "cc_page_views"):
        return []
    core = _core()
    since = core.page_views_cutoff(today, max(1, min(int(days), RETENTION_DAYS)))  # one day wider than the window; Rust clips
    rows = conn.execute("SELECT page_id, day, count FROM cc_page_views WHERE org_id = %s AND day >= %s",
                        (org_id, since)).fetchall()
    return [{"page_id": p, "day": d.isoformat() if hasattr(d, "isoformat") else str(d), "count": int(c)} for p, d, c in rows]


def report(conn: Any, days: int = 30, org_id: str = ORG_DEFAULT, today: Optional[str] = None) -> dict:
    """The window summed up per page and per day (Rust): `{from, to, days, total, pages, daily, enabled}`."""
    today = today or today_utc()
    out = _core().page_views_summarize(json.dumps(_rows(conn, org_id, days, today)), today, int(days))
    if out is None:
        raise ValueError("bad day")
    return {**json.loads(out), "enabled": is_enabled(conn, org_id)}


def report_csv(conn: Any, days: int = 30, org_id: str = ORG_DEFAULT, today: Optional[str] = None) -> str:
    today = today or today_utc()
    out = _core().page_views_csv(json.dumps(_rows(conn, org_id, days, today)), today, int(days))
    if out is None:
        raise ValueError("bad day")
    return out


# ---- rate limit ----

class RateLimit:
    """At most `per_minute` calls in any 60 s; in-process, keeps timestamps only (no client identity)."""

    def __init__(self, per_minute: int = RATE_PER_MINUTE, clock=time.monotonic) -> None:
        self._max, self._clock = per_minute, clock
        self._hits: Deque[float] = deque()
        self._lock = threading.Lock()

    def allow(self) -> bool:
        now = self._clock()
        with self._lock:
            while self._hits and now - self._hits[0] >= 60.0:
                self._hits.popleft()
            if len(self._hits) >= self._max:
                return False
            self._hits.append(now)
            return True
