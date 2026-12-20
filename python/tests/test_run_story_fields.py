"""GET /api/runs/{id} carries `status` and `total_tool_calls` (page-story plan, run headline). Additive fields only."""
from __future__ import annotations

from datetime import datetime, timezone

from context_compiler.dashboard import server


def _run(**kw):
    base = {"run_id": "r1", "started_at": "2026-11-09T09:00:00", "ended_at": "2026-11-09T09:01:00",
            "errors": 0, "blocked": 0}
    base.update(kw)
    return base


def test_status_from_the_run_fields():
    assert server._run_status(_run()) == "completed"
    # no end written: running while the proxy says the session is warm, else "no end recorded"; with the proxy
    # unreadable, running only within the staleness window after the start
    assert server._run_status(_run(ended_at=None), active=True) == "running"
    assert server._run_status(_run(ended_at=None), active=False) == "no end recorded"
    now = datetime(2026, 11, 9, 9, 30, tzinfo=timezone.utc)
    assert server._run_status(_run(ended_at=None, started_at="2026-11-09T09:00:00+00:00"), now=now) == "running"
    assert server._run_status(_run(ended_at=None, started_at="2026-11-09T05:00:00+00:00"), now=now) == "no end recorded"
    assert server._run_status(_run(blocked=1)) == "blocked"
    assert server._run_status(_run(errors=2)) == "completed with errors"
    assert server._run_status(_run(blocked=1, errors=2)) == "blocked"
    # active (warm proxy session) wins over a stored end time
    assert server._run_status(_run(), active=True) == "running"


class _Conn:
    def __init__(self, n=None, fail=False):
        self.n, self.fail, self.sql, self.params, self.calls = n, fail, None, None, []

    def execute(self, sql, params=None):
        self.calls.append(sql)
        if sql.startswith("SAVEPOINT") or sql.startswith("RELEASE") or sql.startswith("ROLLBACK TO") or sql.startswith("SET LOCAL"):
            return None
        if self.fail:
            raise RuntimeError("no cc_spans")
        self.sql, self.params = sql, params
        n = self.n

        class R:
            def fetchone(self):
                return (n,)
        return R()

    def rollback(self):
        pass


def test_tool_call_count_is_one_indexed_read_over_the_family():
    c = _Conn(7)
    assert server._family_tool_calls(c, ["a", "b"]) == 7
    assert "cc_spans" in c.sql and "kind = 'tool'" in c.sql
    # the index idx_spans_run(run_id, ...) is usable: no cast on the column
    assert "run_id::text" not in c.sql and "ANY(%(ids)s::uuid[])" in c.sql
    assert c.params == {"ids": ["a", "b"], "cap": server.TOOL_CALL_CAP}


def test_tool_call_count_unknown_when_unreadable():
    assert server._family_tool_calls(_Conn(fail=True), ["a"]) is None
    assert server._family_tool_calls(_Conn(None), ["a"]) == 0


def test_tool_call_count_is_capped_and_rolls_back_only_itself():
    c = _Conn(3)
    server._family_tool_calls(c, ["a"])
    assert c.calls[0].startswith("SAVEPOINT")
    assert "LIMIT %(cap)s" in c.sql and c.params["cap"] == server.TOOL_CALL_CAP
    assert c.calls[-1].startswith("RELEASE")
    f = _Conn(fail=True)
    assert server._family_tool_calls(f, ["a"]) is None
    assert any(x.startswith("ROLLBACK TO SAVEPOINT") for x in f.calls), "a failure undoes only the count, not the reads around it"
    assert not any(x == "ROLLBACK" for x in f.calls)


def test_run_detail_route_uses_proxy_liveness(monkeypatch):
    run = {"run_id": "r1", "started_at": "2026-11-09T09:00:00", "ended_at": None, "errors": 0, "blocked": 0}
    d = {"run": dict(run, status="running")}
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": True, "active": []})
    assert server._with_live_status(d)["run"]["status"] == "no end recorded"
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    assert server._with_live_status({"run": dict(run, started_at="2000-01-01T00:00:00")})["run"]["status"] == "no end recorded"
    assert server._with_live_status("not a dict") == "not a dict"
