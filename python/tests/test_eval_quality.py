"""Online quality (evaluation v2 E5): threshold storage and validation, the facts handed to Rust, the decisions for the edge
cases (zero data, small n, no baseline, gaps, judge off, threshold above 1, agent override, flapping) and UTC buckets.
No database: figures and rows are faked; the decisions come from the real Rust core."""
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from context_compiler import eval_quality as eq

H = 168  # 7d



@pytest.fixture(autouse=True)
def _no_live_database(monkeypatch):
    """These tests use fakes only: never let the environment point them at the live database."""
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    eq.clear_cache()

class Cur:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class Conn:
    def __init__(self):
        self.store = {}

    def execute(self, sql, params=()):
        head = " ".join(sql.split()).upper()
        if head.startswith("SELECT TO_REGCLASS('CC_EVAL_QUALITY_THRESHOLDS')"):
            return Cur([(False,)])
        if head.startswith("SELECT SETTINGS, UPDATED_AT"):
            r = self.store.get(params[0])
            return Cur([(r[0], datetime(2026, 11, 19, tzinfo=timezone.utc), r[1])] if r else [])
        if head.startswith("INSERT INTO CC_EVAL_QUALITY_THRESHOLDS"):
            self.store[params[0]] = (json.loads(params[1]), params[2])
            return Cur([])
        raise AssertionError(head)

    def rollback(self):
        pass


def fake_figures(monkeypatch, table):
    """table: {(agent, hours, offset): {metric: (value, n)}}; anything absent is an empty window."""
    def figures(conn, ws, hours, offset, agent="", hierarchy=None):
        return {m: {"value": v, "n": n} for m, (v, n) in table.get((agent, hours, offset), {}).items()}
    monkeypatch.setattr(eq, "figures", figures)
    monkeypatch.setattr(eq, "hierarchy_of", lambda c, ws: None)


def settings(defaults=None, agents=None, window="7d"):
    return {"defaults": defaults or {}, "agents": agents or {}, "window": window}


def decide(conn, s):
    r = eq.evaluate(conn, "ws_a", s)
    return {(x["agent"], x["metric"]): x for x in r["items"]}, r


# the three windows now and one step (24 h) earlier
CUR, PREV, BASE = (H, 0), (H, H), (eq.BASELINE_HOURS, H)
PCUR, PPREV, PBASE = (H, 24), (H, H + 24), (eq.BASELINE_HOURS, H + 24)


def win(now, prev=None, base=None, pnow=None, pprev=None, pbase=None, agent=""):
    t = {}
    for (h, off), v in ((CUR, now), (PREV, prev), (BASE, base), (PCUR, pnow if pnow is not None else now),
                        (PPREV, pprev if pprev is not None else prev), (PBASE, pbase if pbase is not None else base)):
        if v:
            t[(agent, h, off)] = v
    return t


# ---- storage and validation ------------------------------------------------------------------------------------

def test_save_validates_in_rust_and_round_trips():
    c = Conn()
    out = eq.save(c, "ws_a", {"defaults": {"task_completion": {"enabled": True, "floor": 0.8}}, "window": "30d"}, "alice")
    assert out["defaults"] == {"task_completion": {"enabled": True, "floor": 0.8}} and out["window"] == "30d"
    got = eq.load(c, "ws_a")
    assert got["defaults"]["task_completion"]["floor"] == 0.8 and got["updated_by"] == "alice"
    assert eq.load(c, "other")["defaults"] == {}


@pytest.mark.parametrize("body,needle", [
    ({"defaults": {"task_completion": {"floor": 1.2}}}, "floor_out_of_range"),
    ({"defaults": {"task_completion": {"floor": -0.1}}}, "floor_out_of_range"),
    ({"defaults": {"task_completion": {"margin": 0.9}}}, "margin_out_of_range"),
    ({"defaults": {"task_completion": {"min_n": 1}}}, "min_n_out_of_range"),
    ({"defaults": {"nonsense": {"floor": 0.5}}}, "unknown_metric"),
    ({"agents": {"bot": {"tool_success": {"floor": 3}}}}, "bot: tool_success"),
    ({"window": "2y"}, "window"),
])
def test_threshold_above_one_and_other_nonsense_is_refused_with_a_reason(body, needle):
    c = Conn()
    with pytest.raises(eq.QualityError) as e:
        eq.save(c, "ws_a", body, "a")
    assert needle in " ".join(e.value.errors) and c.store == {}


def test_view_shows_the_agent_override_beating_the_workspace_default():
    c = Conn()
    eq.save(c, "ws_a", {"defaults": {"tool_success": {"enabled": True, "floor": 0.9}}, "agents": {"billing": {"tool_success": {"floor": 0.7}}}}, "a")
    v = eq.view(c, "ws_a", True)
    ws_row = next(r for r in v["effective"] if r["metric"] == "tool_success")
    ag_row = next(r for r in v["effective_by_agent"]["billing"] if r["metric"] == "tool_success")
    assert (ws_row["floor"], ws_row["source"]) == (0.9, "workspace") and (ag_row["floor"], ag_row["source"], ag_row["enabled"]) == (0.7, "agent", True)
    assert v["can_edit"] is True and v["default_min_n"] == 30


# ---- decisions: the edge cases ---------------------------------------------------------------------------------

def test_zero_data_is_not_measured_and_nothing_alerts(monkeypatch):
    fake_figures(monkeypatch, {})
    out, r = decide(Conn(), settings({"task_completion": {"enabled": True, "floor": 0.8}}))
    d = out[("", "task_completion")]
    assert (d["decision"], d["reason"], d["alert"]) == ("not_measured", "no_observations", False) and r["measured"] == 0


def test_n_below_the_minimum_says_not_enough_data(monkeypatch):
    fake_figures(monkeypatch, win({"task_completion": (0.1, 12)}))
    d = decide(Conn(), settings({"task_completion": {"enabled": True, "floor": 0.8}}))[0][("", "task_completion")]
    assert (d["decision"], d["alert"], d["n"]) == ("not_enough_data", False, 12) and "at least 30" in d["explanation"]


def test_newly_enabled_metric_without_a_baseline_is_checked_against_its_floor_only(monkeypatch):
    fake_figures(monkeypatch, win({"tool_success": (0.95, 200)}))
    d = decide(Conn(), settings({"tool_success": {"enabled": True}}))[0][("", "tool_success")]
    assert (d["decision"], d["reason"]) == ("ok", "no_baseline") and d["reference"] is None


def test_baseline_with_gaps_uses_the_trailing_window_when_the_previous_one_is_empty(monkeypatch):
    fake_figures(monkeypatch, win({"tool_success": (0.60, 150)}, prev=None, base={"tool_success": (0.90, 1800)}))
    d = decide(Conn(), settings({"tool_success": {"enabled": True}}))[0][("", "tool_success")]
    assert (d["decision"], d["reason"], d["alert"]) == ("degraded", "dropped_vs_baseline", True)
    assert d["reference"] == {"baseline": "trailing_28d", "value": 0.9, "n": 1800} and d["drop"] == 0.3
    assert "from 0.90 (n=1800) in the trailing 28 days" in d["explanation"]


def test_judge_off_only_the_mechanical_metrics_have_figures(monkeypatch):
    # judging is off: no judged row exists, the mechanical ones do
    fake_figures(monkeypatch, win({"tool_success": (0.97, 400), "step_efficiency": (0.9, 80)}))
    s = settings({"task_completion": {"enabled": True, "floor": 0.8}, "tool_success": {"enabled": True, "floor": 0.9}})
    out, r = decide(Conn(), s)
    assert out[("", "task_completion")]["decision"] == "not_measured" and out[("", "tool_success")]["decision"] == "ok"
    assert r["measured"] == 2  # the signal is configured by the data that exists


def test_per_agent_override_decides_for_that_agent_only(monkeypatch):
    t = win({"tool_success": (0.80, 300)})
    t.update(win({"tool_success": (0.80, 300)}, agent="billing"))
    fake_figures(monkeypatch, t)
    s = settings({"tool_success": {"enabled": True, "floor": 0.7}}, {"billing": {"tool_success": {"floor": 0.95}}})
    out, _ = decide(Conn(), s)
    assert out[("", "tool_success")]["decision"] == "ok"
    b = out[("billing", "tool_success")]
    assert (b["decision"], b["alert"], b["floor"]) == ("breach", True, 0.95) and b["subject_id"] == "ws_a:billing:tool_success"


def test_flapping_a_one_evaluation_dip_does_not_alert_and_a_hover_at_the_floor_is_held(monkeypatch):
    s = settings({"tool_success": {"enabled": True, "floor": 0.8}})
    # dips for one evaluation only
    fake_figures(monkeypatch, win({"tool_success": (0.60, 400)}, pnow={"tool_success": (0.9, 400)}))
    d = decide(Conn(), s)[0][("", "tool_success")]
    assert (d["decision"], d["alert"]) == ("breach", False) and "confirm" in d["explanation"]
    # second evaluation in a row: alert
    fake_figures(monkeypatch, win({"tool_success": (0.60, 400)}, pnow={"tool_success": (0.62, 400)}))
    assert decide(Conn(), s)[0][("", "tool_success")]["alert"] is True
    # it comes back to 0.81 (inside the 0.02 recovery margin): still held, so it does not flap
    fake_figures(monkeypatch, win({"tool_success": (0.81, 400)}, pnow={"tool_success": (0.62, 400)}))
    d = decide(Conn(), s)[0][("", "tool_success")]
    assert (d["decision"], d["reason"], d["alert"]) == ("breach", "below_floor_recovering", True)
    fake_figures(monkeypatch, win({"tool_success": (0.86, 400)}, pnow={"tool_success": (0.62, 400)}))
    assert decide(Conn(), s)[0][("", "tool_success")]["decision"] == "ok"


def test_disabled_metrics_are_not_decided(monkeypatch):
    fake_figures(monkeypatch, win({"tool_success": (0.1, 400)}))
    out, _ = decide(Conn(), settings({"tool_success": {"enabled": False, "floor": 0.9}}))
    assert out == {}


def test_monitor_facts_are_cached_and_survive_a_read_failure(monkeypatch):
    eq.clear_cache()
    calls = []
    monkeypatch.setattr(eq, "evaluate", lambda conn, ws, s=None: (calls.append(ws), {"measured": 2, "inputs": []})[1])
    assert eq.monitor_facts(Conn(), "w1") == {"measured": 2, "items": []}
    eq.monitor_facts(Conn(), "w1")
    assert calls == ["w1"]

    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(eq, "evaluate", boom)
    assert eq.monitor_facts(Conn(), "w2") is None
    eq.clear_cache()


# ---- UTC buckets and honest gaps -------------------------------------------------------------------------------

def test_daily_buckets_are_aligned_to_utc_midnight_whatever_the_server_zone():
    now = datetime(2026, 11, 19, 1, 30, tzinfo=timezone.utc)
    starts = eq.bucket_starts(now, 72, "day")
    assert [s.isoformat() for s in starts] == ["2026-11-16T00:00:00+00:00", "2026-11-17T00:00:00+00:00", "2026-11-18T00:00:00+00:00", "2026-11-19T00:00:00+00:00"]
    # an aware instant in another zone is bucketed by its UTC day: 2026-11-19 05:30 +05:30 is 2026-11-19 00:00 UTC
    ist = timezone(timedelta(hours=5, minutes=30))
    assert eq.bucket_starts(datetime(2026, 11, 19, 5, 30, tzinfo=ist), 24, "day")[-1].isoformat() == "2026-11-19T00:00:00+00:00"
    assert len(eq.bucket_starts(now, 6, "hour")) == 7


def test_trend_points_keep_gaps_flag_the_partial_bucket_and_carry_the_threshold(monkeypatch):
    now = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
    rows = {datetime(2026, 11, 17): (0.9, 50), datetime(2026, 11, 19): (0.5, 10)}  # naive = UTC, as date_trunc(... AT TIME ZONE 'UTC') returns
    monkeypatch.setattr(eq, "_bucket_rows", lambda *a, **k: (rows, "mechanical", None))
    monkeypatch.setattr(eq, "hierarchy_of", lambda c, ws: None)
    monkeypatch.setattr(eq, "evaluate", lambda *a, **k: {"items": [{"metric": "tool_success", "agent": "", "decision": "ok"}]})
    s = settings({"tool_success": {"enabled": True, "floor": 0.8}})
    t = eq.trend(Conn(), "ws_a", "tool_success", "", 72, "day", now=now, settings=s)
    pts = {p["t"]: p for p in t["points"]}
    assert list(pts) == ["2026-11-16T00:00:00Z", "2026-11-17T00:00:00Z", "2026-11-18T00:00:00Z", "2026-11-19T00:00:00Z"]
    assert pts["2026-11-16T00:00:00Z"]["value"] is None and pts["2026-11-16T00:00:00Z"]["n"] == 0  # a gap, not 0 and not interpolated
    assert pts["2026-11-18T00:00:00Z"]["value"] is None
    assert pts["2026-11-17T00:00:00Z"]["value"] == 0.9 and pts["2026-11-19T00:00:00Z"]["partial"] is True
    assert pts["2026-11-19T00:00:00Z"]["low_n"] is True and pts["2026-11-17T00:00:00Z"]["low_n"] is False
    assert t["threshold"]["floor"] == 0.8 and t["bucket_basis"] == "UTC" and t["decision"]["decision"] == "ok"


def test_trend_with_no_observations_says_why(monkeypatch):
    monkeypatch.setattr(eq, "_bucket_rows", lambda *a, **k: ({}, "judged", None))
    monkeypatch.setattr(eq, "hierarchy_of", lambda c, ws: None)
    t = eq.trend(Conn(), "ws_a", "task_completion", "bot", 48, "day", settings=settings())
    assert all(p["value"] is None for p in t["points"]) and "no observation" in t["reason"] and t["threshold"]["enabled"] is False and t["decision"] is None
    with pytest.raises(eq.QualityError):
        eq.trend(Conn(), "ws_a", "bogus", "", 48, "day", settings=settings())


def test_trend_shares_one_decision_per_workspace_and_says_when_it_cannot_read_it(monkeypatch):
    calls = []
    monkeypatch.setattr(eq, "_bucket_rows", lambda *a, **k: ({}, "mechanical", "the read timed out"))
    monkeypatch.setattr(eq, "hierarchy_of", lambda c, ws: None)
    monkeypatch.setattr(eq, "evaluate", lambda c, ws, s=None: (calls.append(ws), {"items": []})[1])
    s = settings({"tool_success": {"enabled": True, "floor": 0.8}, "no_rework": {"enabled": True, "floor": 0.8}})
    a = eq.trend(Conn(), "ws_a", "tool_success", "", 72, "day", settings=s)
    eq.trend(Conn(), "ws_a", "no_rework", "", 72, "day", settings=s)
    assert calls == ["ws_a"] and a["reason"] == "the read timed out"
    eq.clear_cache()

    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(eq, "evaluate", boom)
    monkeypatch.setattr(eq, "_bucket_rows", lambda *a, **k: ({}, "mechanical", None))
    t = eq.trend(Conn(), "ws_a", "tool_success", "", 72, "day", settings=s)
    assert t["decision"] is None and "decision" in t["reason"]


def test_bucket_rows_walk_the_hierarchy_once_per_run_not_once_per_row(monkeypatch):
    from context_compiler import eval_agentic as ea
    seen = []
    monkeypatch.setattr(ea, "_query", lambda conn, sql, args: (seen.append(sql), ([], None))[1])
    h = {"namespaces": ["ns_a"], "workspace": "ws_a"}
    for metric, agent in (("tool_success", ""), ("tool_call_validity", ""), ("no_rework", "")):
        eq._bucket_rows(None, "ws_a", metric, agent, datetime(2026, 11, 1, tzinfo=timezone.utc), "day", h)
    # the walk up the run hierarchy is set-based (recursive CTEs joined once per run), never a
    # correlated sub-select per row
    assert len(seen) == 3 and all("RECURSIVE up" in q and "FROM up" in q and "hier_r" not in q for q in seen)


def test_concurrent_monitor_facts_for_one_workspace_evaluate_once(monkeypatch):
    import threading
    calls = []

    def slow(conn, ws, s=None):
        calls.append(ws)
        time.sleep(0.3)
        return {"measured": 1, "inputs": []}
    monkeypatch.setattr(eq, "evaluate", slow)
    out = []
    ts = [threading.Thread(target=lambda: out.append(eq.monitor_facts(Conn(), "w9"))) for _ in range(4)]
    [t.start() for t in ts]
    [t.join(10) for t in ts]
    assert calls == ["w9"] and out == [{"measured": 1, "items": []}] * 4
