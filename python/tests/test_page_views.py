"""Page-view counter, no database: the Rust decisions through the binding, off writes nothing, the column pin, the rate limit."""
from __future__ import annotations

import json
import re

import pytest

from context_compiler import _core, page_views as pv

pytestmark = pytest.mark.skipif(not hasattr(_core, "page_views_decide"), reason="native core predates page views")


class FakeConn:
    """Records every statement; answers the two reads the module makes."""

    def __init__(self, enabled=None, table=True):
        self.enabled, self.table, self.sql = enabled, table, []

    def execute(self, sql, params=()):
        self.sql.append((sql, params))
        outer = self

        class R:
            def fetchone(self_inner):
                if "to_regclass" in sql:
                    return (outer.table,)
                if "FROM cc_usage_settings" in sql:
                    return None if outer.enabled is None else (outer.enabled,)
                return None
            rowcount = 0
        return R()

    def writes(self):
        return [s for s, _ in self.sql if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]


def test_off_writes_nothing_whatever_the_page():
    for conn in (FakeConn(enabled=None), FakeConn(enabled=False), FakeConn(table=False)):
        assert pv.record(conn, "/runs") == {"counted": False, "reason": "off"}
        assert pv.record(conn, "not a route") == {"counted": False, "reason": "off"}
        assert conn.writes() == []


def test_on_counts_a_route_pattern_and_refuses_anything_else():
    conn = FakeConn(enabled=True)
    assert pv.record(conn, "/w/ws_a/runs", today="2026-11-06") == {"counted": True, "page_id": "/runs"}
    (sql, params), = [(s, p) for s, p in conn.sql if s.startswith("INSERT")]
    assert params == ("org_default", "/runs", "2026-11-06")
    for bad in ("/runs/run_8f3a", "/runs?a=1", "/runs#h", None, 5, ""):
        c = FakeConn(enabled=True)
        assert pv.record(c, bad) == {"counted": False, "reason": "invalid"}
        assert c.writes() == []


def test_the_table_has_exactly_the_count_columns():
    ddl = pv.SCHEMA[0]
    cols = [c for c in re.findall(r"^\s{4}(\w+)\s+\w+", ddl, re.M) if c != "PRIMARY"]
    assert tuple(cols) == pv.PAGE_VIEW_COLUMNS
    for forbidden in ("user", "session", "ip", "run", "content", "referrer", "duration", "agent"):
        assert not any(forbidden in c for c in cols), forbidden


def test_retention_agrees_with_the_core_and_the_cutoff_is_rusts():
    assert _core.page_views_retention_days() == pv.RETENTION_DAYS == 90
    assert _core.page_views_cutoff("2026-11-06", 90) == "2026-08-08"
    conn = FakeConn(table=True)
    pv.purge_old(conn, today="2026-11-06")
    assert [p for s, p in conn.sql if s.startswith("DELETE")] == [("2026-08-08",)]
    assert pv.purge_old(FakeConn(table=False), today="2026-11-06") == 0


def test_summary_and_csv_come_from_the_core():
    rows = json.dumps([{"page_id": "/runs", "day": "2026-11-06", "count": 3}, {"page_id": "/x?y", "day": "2026-11-06", "count": 9}])
    s = json.loads(_core.page_views_summarize(rows, "2026-11-06", 7))
    assert s["total"] == 3 and s["pages"][0]["page_id"] == "/runs" and len(s["daily"]) == 7
    assert _core.page_views_csv(rows, "2026-11-06", 7) == "page_id,total,days_seen,last_day\n/runs,3,1,2026-11-06\n"
    assert _core.page_views_summarize(rows, "nope", 7) is None


def test_core_decisions():
    assert json.loads(_core.page_views_decide(False, "/runs")) == {"action": "refuse", "reason": "off"}
    assert json.loads(_core.page_views_decide(True, "/runs")) == {"action": "count", "page_id": "/runs"}
    assert _core.page_views_normalize("/w/x/budget") == "/budget" and _core.page_views_normalize("/a?b") is None


def test_rate_limit_is_a_sliding_minute():
    t = [0.0]
    rl = pv.RateLimit(3, clock=lambda: t[0])
    assert [rl.allow() for _ in range(4)] == [True, True, True, False]
    t[0] = 61.0
    assert rl.allow() is True


def test_org_default_matches_the_catalog_and_the_tables_are_classified():
    from context_compiler import catalog, rls
    assert pv.ORG_DEFAULT == catalog.ORG_DEFAULT
    assert rls.TENANCY["cc_page_views"] == "org" and rls.TENANCY["cc_usage_settings"] == "org"
