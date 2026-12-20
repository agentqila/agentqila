"""Action Center phase 1: the adapters (pure shaping of what the producers computed), the routes (fake DB, stub core) and
the reconciliation of every action's figures with the page its evidence links to. The ranker, roll-ups and state machine
are Rust (`cc_analytics::actions`, tested there); tests marked `needs_core` run them through `_core.actions_op` and need a
core rebuilt with it."""
from __future__ import annotations

import json
import re

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import actions as act  # noqa: E402
from context_compiler import advisor  # noqa: E402
from context_compiler.dashboard import access, actions_api, scope  # noqa: E402

try:
    from context_compiler import _core
    HAS_CORE = hasattr(_core, "actions_op")
except Exception:  # pragma: no cover
    _core, HAS_CORE = None, False
needs_core = pytest.mark.skipif(not HAS_CORE, reason="rebuild the core: _core.actions_op is not in this build")

RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
RUN2 = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def _utc_ms(*ymdh) -> int:
    import datetime as dt
    return int(dt.datetime(*ymdh, tzinfo=dt.timezone.utc).timestamp() * 1000)


def finding(rule="cache_loss", disc="cache", usd=3.5, **kw):
    ev = [advisor.evidence("turn", RUN, "turn 4 re-wrote the cache", turn_seq=4),
          advisor.evidence("span", RUN, "42s", turn_seq=2, span_id="s-1")]
    return advisor.finding(rule, disc, "Cache keeps expiring", occurrences=2, evidence_items=ev, fix="Keep the prefix stable.",
                           usd=usd, **kw)


# -- adapters: advisor -------------------------------------------------------------------------------------------------
def test_advisor_finding_keeps_the_advisor_tabs_figure_and_links_its_evidence():
    f = finding(usd=3.5)
    a = act.from_advisor_finding(f, RUN)
    assert a["impact"]["usd_per_week"] == f["usd_saved_est"] == 3.5      # the Advisor tab's number, never rescaled
    assert a["impact"]["basis"] == "run" and a["kind"] == "cache_miss" and a["severity"] == f["severity"] == "medium"
    assert a["id"] == "advisor:cache_loss:cache" and a["owner_scope"] == "user" and a["escalates_to"] == "workspace"
    assert all(w["link"].startswith(f"/runs/{RUN}?tab=") for w in a["why"])
    assert a["why"][0]["link"] == f"/runs/{RUN}?tab=turns&turn=4"
    assert a["why"][-1]["value"] == f["evidence_total"] == 2          # "N evidence items on the Advisor tab"
    assert a["detected_at"] == f"run:{RUN}" and a["verify"]["scope"] == f"run:{RUN}"


def test_advisor_kinds_split_cache_tool_failure_quality_and_cost():
    assert act.advisor_kind("cache_loss") == "cache_miss"
    assert act.advisor_kind("slow_tools", "errors:Bash") == "tool_failure"       # task_completed false on tool spans
    assert act.advisor_kind("slow_tools", "slow:Bash") == "latency"
    assert act.advisor_kind("retried_turns") == "quality"
    assert act.advisor_kind("strong_subagents") == "cost"


def test_time_only_findings_have_no_dollars_but_show_the_time():
    f = advisor.finding("slow_tools", "errors:Bash", "Bash calls often fail", occurrences=3,
                        evidence_items=[advisor.evidence("run", RUN, "3 of 10 failed")], fix="x", time_lost_s=700.0)
    a = act.from_advisor_finding(f, RUN)
    assert a["impact"]["usd_per_week"] == 0.0 and a["impact"]["time_lost_s"] == 700.0 and a["severity"] == "high"


def test_ids_are_url_safe_stable_and_never_collide():
    a, b = act.action_id("advisor", "repeated_reads:src/a b.py"), act.action_id("advisor", "repeated_reads:src/a_b.py")
    assert re.fullmatch(r"[A-Za-z0-9._:@~-]+", a) and a != b
    assert act.action_id("advisor", "cache_loss:cache") == "advisor:cache_loss:cache"      # a clean key is left alone
    assert act.action_id("advisor", "x" * 400) == act.action_id("advisor", "x" * 400) and len(act.action_id("advisor", "x" * 400)) < 256


def test_group_dollars_are_the_overview_sum_and_instances_add_up_when_all_runs_are_listed():
    now = __import__("datetime").datetime(2026, 11, 29, 12, tzinfo=__import__("datetime").timezone.utc)
    scanned = [{"run_id": RUN, "title": "run one", "started_at": "2026-11-28T10:00:00+00:00", "findings": [finding(usd=3.0)]},
               {"run_id": RUN2, "title": "run two", "started_at": "2026-11-27T10:00:00+00:00", "findings": [finding(usd=2.0)]}]
    g = advisor.aggregate(scanned, {}, now)["fixes"][0]
    a = act.from_advisor_group(g)
    assert a["impact"]["usd_per_week"] == g["usd_saved_est"] == 5.0 and a["impact"]["basis"] == "week"
    assert g["runs_total"] == len(a["instances"]) == 2
    assert sum(i["usd_per_week"] for i in a["instances"]) == pytest.approx(a["impact"]["usd_per_week"])
    assert a["why"][0]["link"] == f"/runs/{RUN}?tab=advisor" and a["why"][0]["value"] == g["occurrences"] == 4   # occurrences, as the Overview


def test_a_group_without_runs_has_no_evidence_for_rust_to_admit():
    g = {"key": "k:x", "rule": "cache_loss", "discriminator": "x", "title": "t", "usd_saved_est": 4.0, "runs": [], "severity": "medium"}
    assert act.from_advisor_group(g)["why"] == []


def test_an_applied_advisor_fix_seeds_a_done_state_unless_one_is_stored():
    a = act.from_advisor_finding({**finding(), "applied": {"applied_at": "2026-11-20T10:00:00+00:00"}}, RUN)
    s = act.seed_applied([a], {})
    assert s[a["id"]]["status"] == "done" and s[a["id"]]["done_at_ms"] == _utc_ms(2026, 11, 20, 10)
    assert act.seed_applied([a], {a["id"]: {"status": "open"}})[a["id"]] == {"status": "open"}
    assert "_applied_at" not in act.clean([a])[0]


# -- adapters: run signals ---------------------------------------------------------------------------------------------
def sig_out(**tones):
    def s(tone, value, detail="d"):
        return {"value": value, "tone": tone, "has_data": value is not None, "detail": detail, "unit": "count", "parts": {}}
    agent = {"id": "agent", "signals": {k: s(t, v) for k, (t, v) in tones.items()}}
    t1 = {"id": "turn:1", "turn": 1, "signals": {k: s("bad", 2) for k in tones}}
    t2 = {"id": "turn:2", "turn": 2, "signals": {k: s("good", 0) for k in tones}}
    return {"nodes": [agent, t1, t2]}


def test_only_watch_and_bad_signals_become_actions_with_the_chips_value_as_evidence():
    out = act.from_run_signals(sig_out(safety=("bad", 5), cost=("good", 4.0), coverage=("watch", 2), quality=("watch", None)), RUN)
    assert {a["kind"] for a in out} == {"safety", "coverage"}      # good is not an action; no data is not an action
    safety = next(a for a in out if a["kind"] == "safety")
    assert safety["severity"] == "critical" and safety["why"][0]["value"] == 5.0           # = the chip = the Warnings tab figure
    assert safety["why"][0]["link"] == f"/runs/{RUN}?tab=warnings"
    assert [i["label"] for i in safety["instances"]] == ["Turn 1"] and safety["instances"][0]["link"].endswith("tab=warnings&turn=1")
    assert (safety["owner_scope"], safety["escalates_to"]) == ("workspace", "department")
    assert next(a for a in out if a["kind"] == "coverage")["why"][0]["link"] == "/governance/coverage"


def test_no_signals_no_actions():
    assert act.from_run_signals({}, RUN) == [] and act.from_run_signals({"nodes": []}, RUN) == []


# -- adapters: stuck, shadow tools, guard limits -----------------------------------------------------------------------
def test_stuck_alert_becomes_a_blocking_action_with_its_age_and_first_seen():
    row = {"key": "agent:abc/1", "detector": "tool", "root_run_id": RUN, "run_id": RUN2, "tool": "Bash", "age_s": 1800,
           "quiet_s": 1500, "threshold_min": 10, "severity": "warning", "raised_at": "2026-11-29T10:00:00+00:00"}
    a = act.from_stuck_alert(row)
    assert a["kind"] == "stuck" and a["detected_at"] == f"run:{RUN2}" and "25 min" in a["why"][0]["label"]
    assert a["why"][0]["value"] == 25 and a["why"][0]["link"] == f"/runs/{RUN2}?tab=trace"
    assert a["first_seen_ms"] == _utc_ms(2026, 11, 29, 10) and 0 < a["urgency"] <= 1.0 and re.fullmatch(r"[A-Za-z0-9._:@~-]+", a["id"])


def test_shadow_tools_one_action_per_unregistered_tool_with_the_counts_of_the_tool_access_page():
    rows = [{"tool": "mcp__x__run", "count": 12, "workspaces": 2, "last_seen": "z"}, {"tool": "ignored", "count": 0}]
    out = act.from_shadow_tools(rows)
    assert len(out) == 1 and out[0]["why"][0]["value"] == 12 and out[0]["kind"] == "shadow_tool" and "2 workspace" in out[0]["why"][0]["label"]


def test_guard_limit_firings_become_actions_only_when_they_fired():
    out = act.from_guard_limits([{"rule": "session_usd", "warned": 2, "blocked": 1}, {"rule": "x", "warned": 0, "blocked": 0}], RUN)
    assert len(out) == 1 and out[0]["severity"] == "high" and out[0]["why"][0]["value"] == 3
    assert out[0]["why"][0]["link"] == f"/runs/{RUN}?tab=warnings" and out[0]["owner_scope"] == "workspace"


# -- the core (needs the rebuilt core) ---------------------------------------------------------------------------------
@needs_core
def test_ranked_through_the_real_core_no_evidence_means_no_action_and_safety_first():
    g = {"key": "k:x", "rule": "cache_loss", "discriminator": "x", "title": "t", "usd_saved_est": 4.0, "runs": [], "severity": "medium"}
    acts = [act.from_advisor_group(g), act.from_advisor_finding(finding(usd=900.0), RUN)] + act.from_run_signals(sig_out(safety=("watch", 1)), RUN)
    out = act.rank(acts, level="local", now_ms=1_800_000_000_000)
    assert [d["reason"] for d in out["dropped"]] == ["no_evidence"]
    assert [a["kind"] for a in out["actions"]] == ["safety", "cache_miss"]        # a leak outranks the $900 saving
    assert out["yours"]["usd_per_week"] == 900.0


@pytest.mark.skipif(not (_core and hasattr(_core, "run_signals")), reason="needs _core.run_signals")
def test_run_actions_reconcile_with_the_signals_page():
    from test_run_signals import build, node
    from context_compiler import run_signals as rs
    out = rs.compute(build())
    acts = act.from_run_signals(out, "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e")
    agent = node(out, "agent")
    for a in acts:
        name = a["id"].split(":")[1]
        assert a["why"][0]["value"] == agent["signals"][name]["value"]            # the figure on the page the evidence links to
        turn_nodes = [n["turn"] for n in out["nodes"] if str(n["id"]).startswith("turn:")
                      and n["signals"][name]["tone"] in ("watch", "bad") and n["signals"][name]["has_data"]]
        assert [int(i["label"].split()[1]) for i in a["instances"]] == turn_nodes


# -- routes (fake DB, stub core) ---------------------------------------------------------------------------------------
class Cur:
    def __init__(self, rows=(), rowcount=1):
        self.rows, self.rowcount = list(rows), rowcount

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class Conn:
    def __init__(self, db):
        self.db = db

    def execute(self, sql, params=()):
        self.db.sql.append((sql, params))
        if sql.startswith("SELECT") and "cc_action_state" in sql:
            rows = self.db.state_rows
            return Cur(rows if "ORDER BY" in sql else rows[:1])
        if sql.startswith(("INSERT", "UPDATE")):
            return Cur(rowcount=self.db.write_rowcount)
        return Cur()

    def rollback(self):
        pass

    def transaction(self):
        import contextlib
        return contextlib.nullcontext()


class Pool:
    def __init__(self, db):
        self.db = db

    def connection(self):
        import contextlib
        return contextlib.nullcontext(Conn(self.db))


class FakeDB:
    read_only = False

    def __init__(self, state_rows=(), write_rowcount=1):
        self.sql, self.state_rows, self.write_rowcount = [], list(state_rows), write_rowcount
        self._pool = Pool(self)
        self.stuck = {"alerts": [{"key": "agent:1", "detector": "agent", "root_run_id": RUN, "run_id": RUN, "age_s": 900,
                                  "quiet_s": 900, "threshold_min": 10, "severity": "high", "raised_at": "2026-11-29T10:00:00+00:00"}]}

    def reap_stale_spans(self, *a, **k):
        return 0

    def query_run_advisor(self, run_id):
        return None if run_id.startswith("0000") else {"run_id": run_id, "findings": [finding(usd=3.5)]}

    def query_run_signals(self, run_id):
        return sig_out(safety=("bad", 5))

    def query_stuck_alerts(self, state, days, f):
        return self.stuck

    def advisor_actions(self):
        return {}


class StubCore:
    """Echoes the ranker's input and decides a transition like Rust would for the cases the routes test."""

    def __init__(self):
        self.calls = []

    def actions_op(self, raw):
        p = json.loads(raw)
        self.calls.append(p)
        if p["op"] == "rank":
            return json.dumps({"ok": True, "result": {"actions": p["actions"], "push": [], "yours": {}, "below": {}, "total": {},
                                                      "counts": {}, "dropped": []}})
        cur = p["current"]
        if p["action"] == "dismiss" and not p.get("reason", "").strip():
            return json.dumps({"ok": False, "refusal": {"code": "reason_required"}})
        status = {"accept": "accepted", "snooze": "snoozed", "dismiss": "dismissed", "done": "done", "reopen": "open", "escalate": "open"}[p["action"]]
        return json.dumps({"ok": True, "from": cur.get("status", "open"), "state": {
            "status": status, "owner": p.get("actor", ""), "reason": p.get("reason", ""), "snooze_until_ms": None,
            "escalated_to": p.get("to", ""), "accepted_at_ms": None, "done_at_ms": None, "verified_at_ms": None,
            "realised_usd": None, "version": cur.get("version", 0) + 1}})


def _client(monkeypatch, db, core=None):
    """The routes on a bare app (the permission and scope tables are asserted separately): a recording audit writer, the
    stub core, and the server's advisor payload passed through (its transcript read is not what is under test)."""
    from context_compiler.dashboard import server
    core = core or StubCore()
    monkeypatch.setattr(server, "_advisor_payload", lambda d, _db: d)
    audits = []

    async def audit(actor, action, resource, request, detail=""):
        audits.append((action, resource, detail))
    app = fastapi.FastAPI()
    actions_api.register_routes(app, lambda: db, audit, advisor_scan=lambda: {"runs": []}, get_core=lambda: core)
    c = TestClient(app, raise_server_exceptions=False)
    c.audits = audits
    return c, core


def test_routes_are_registered_with_the_right_permission_and_scope():
    assert access.ROUTE_PERMISSIONS[("GET", "/api/actions")] == "read"
    assert access.ROUTE_PERMISSIONS[("GET", "/api/runs/{run_id}/actions")] == "read"
    assert access.ROUTE_PERMISSIONS[("POST", "/api/actions/{key}/state")] == "write"
    assert scope.ROUTE_SCOPES[("GET", "/api/runs/{run_id}/actions")] == scope.RUN
    assert scope.ROUTE_SCOPES[("GET", "/api/actions")] == scope.WORKSPACE == scope.ROUTE_SCOPES[("POST", "/api/actions/{key}/state")]


def test_run_route_gathers_advisor_signals_and_stuck_and_ranks_as_one_place(monkeypatch):
    c, core = _client(monkeypatch, FakeDB())
    r = c.get(f"/api/runs/{RUN}/actions")
    assert r.status_code == 200, r.text
    rank = core.calls[-1]
    assert rank["viewer"] == {"level": "local"}                               # a run is one place: no federation inside it
    kinds = sorted(a["kind"] for a in r.json()["actions"])
    assert kinds == ["cache_miss", "safety", "stuck"] and r.json()["partial"] == []
    assert c.get("/api/runs/not-a-uuid/actions").status_code == 400
    assert c.get("/api/runs/00000000-0000-4000-8000-000000000000/actions").status_code == 404


def test_a_producer_that_fails_is_named_partial_not_an_error(monkeypatch):
    db = FakeDB()
    db.query_run_signals = lambda rid: (_ for _ in ()).throw(RuntimeError("down"))
    c, _ = _client(monkeypatch, db)
    r = c.get(f"/api/runs/{RUN}/actions")
    assert r.status_code == 200 and r.json()["partial"] == ["signals"]


def test_stored_states_and_dismissal_counts_reach_the_ranker(monkeypatch):
    from datetime import datetime, timezone
    row = ("advisor:cache_loss:cache", "cache_miss", "dismissed", "", "known", None, "", None, None, None, None, 2)
    row2 = ("advisor:other", "cache_miss", "dismissed", "", "known", None, "", None, None, None, None, 1)
    c, core = _client(monkeypatch, FakeDB(state_rows=[row, row2]))
    assert c.get(f"/api/runs/{RUN}/actions").status_code == 200
    rank = core.calls[-1]
    assert rank["states"]["advisor:cache_loss:cache"]["status"] == "dismissed" and rank["states"]["advisor:cache_loss:cache"]["version"] == 2
    assert rank["dismissals"] == {"cache_miss": 2}                            # dismissals feed the ranker's confidence
    assert datetime.now(timezone.utc)


def test_list_route_local_mode_is_one_level_and_filters_by_scope(monkeypatch):
    from context_compiler import usage_registry
    monkeypatch.setattr(usage_registry, "registry_actions", lambda conn, now=None: [])
    c, core = _client(monkeypatch, FakeDB())
    r = c.get("/api/actions?level=org")
    assert r.status_code == 200 and core.calls[-1]["viewer"] == {"level": "local"}     # a local install ignores the level
    assert r.json()["partial"] == []                                                   # every producer was readable
    r = c.get(f"/api/actions?scope=run:{RUN}")
    assert {a["kind"] for a in r.json()["actions"]} <= {"stuck"} and all(a["detected_at"].startswith("run:") for a in r.json()["actions"])


def test_level_rules_in_shared_scope():
    assert actions_api.viewer_level(None, "org") == ("local", None)
    f_ws = {"workspace": "ws_a", "namespaces": ["n"], "org_wide": False}
    assert actions_api.viewer_level(f_ws, "") == ("workspace", None)
    assert actions_api.viewer_level(f_ws, "user") == ("user", None)
    assert actions_api.viewer_level(f_ws, "org") == (None, "level_not_allowed")
    f_dep = {"workspaces": ["a", "b"], "level": "department", "org_wide": False}
    assert actions_api.viewer_level(f_dep, "") == ("department", None)
    assert actions_api.viewer_level(f_dep, "workspace") == ("workspace", None)
    assert actions_api.viewer_level(f_dep, "galaxy") == (None, "bad_level")


def test_narrow_scope_does_not_read_install_wide_producers():
    db = FakeDB()
    out, partial = actions_api.gather_list(db, {"workspace": "ws_a", "namespaces": ["n"], "org_wide": False}, lambda: {"runs": []})
    assert partial == ["advisor", "shadow_tools", "registry"] and [a["kind"] for a in out] == ["stuck"]


def test_state_route_accept_writes_one_row_after_the_audit(monkeypatch):
    db = FakeDB()
    c, core = _client(monkeypatch, db)
    r = c.post("/api/actions/advisor:cache_loss:cache/state", json={"action": "accept", "kind": "cache_miss"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "accepted" and r.json()["version"] == 1 and r.json()["from"] == "open"
    inserts = [s for s in db.sql if s[0].startswith("INSERT INTO cc_action_state")]
    assert len(inserts) == 1 and inserts[0][1][:3] == ("ws_default", "advisor:cache_loss:cache", "cache_miss")
    assert core.calls[-1]["action"] == "accept" and core.calls[-1]["now_ms"] > 0
    assert c.audits == [("action_accept", "ws_default/advisor:cache_loss:cache", "from=open; to=accepted; version=1")]


def test_state_route_refusals_and_stale(monkeypatch):
    row = ("advisor:cache_loss:cache", "cache_miss", "accepted", "me", "", None, "", None, None, None, None, 4)
    db = FakeDB(state_rows=[row], write_rowcount=0)
    c, _ = _client(monkeypatch, db)
    url = "/api/actions/advisor:cache_loss:cache/state"
    assert c.post(url, json={"action": "dismiss", "reason": " "}).json() == {"error": "reason_required"}
    assert c.post(url, json={"action": "nope"}).status_code == 400
    assert c.post(url, json={"action": "done", "expected_version": 3}).status_code == 409           # the row moved on
    assert c.post(url, json={"action": "done", "expected_version": 4}).status_code == 409           # lost the race at write time
    assert c.post(url, json={"action": "done", "kind": "Bad Kind"}).status_code == 400
    assert c.post("/api/actions/ab/state", json={"action": "done"}).status_code == 400


def test_escalation_target_comes_from_the_adapter_not_the_body(monkeypatch):
    db = FakeDB()
    c, core = _client(monkeypatch, db)
    r = c.post(f"/api/actions/signal:safety:{RUN}/state", json={"action": "escalate", "run_id": RUN, "to": "org"})
    assert r.status_code == 200 and core.calls[-1]["to"] == "department"          # the signal adapter's escalates_to
    assert c.post("/api/actions/signal:nothing:x/state", json={"action": "escalate", "run_id": RUN}).status_code == 404


def test_routes_answer_503_without_the_rust_op():
    app = fastapi.FastAPI()
    actions_api.register_routes(app, lambda: FakeDB(), None, get_core=lambda: None)
    c = TestClient(app, raise_server_exceptions=False)
    assert c.get(f"/api/runs/{RUN}/actions").json() == {"error": "actions_unavailable", "available": False}
    assert c.get("/api/actions").status_code == 503 and c.post("/api/actions/abc/state", json={"action": "done"}).status_code == 503


def test_a_refused_audit_changes_nothing(monkeypatch):
    db = FakeDB()
    c, _ = _client(monkeypatch, db)
    app = fastapi.FastAPI()

    async def broken(*a, **k):
        raise RuntimeError("no audit")
    actions_api.register_routes(app, lambda: db, broken, get_core=lambda: StubCore())
    r = TestClient(app, raise_server_exceptions=False).post("/api/actions/advisor:cache_loss:cache/state", json={"action": "accept"})
    assert r.status_code == 503 and r.json()["error"] == "audit_unavailable"
    assert not [s for s in db.sql if s[0].startswith(("INSERT", "UPDATE"))]


# -- registry producers and the 7-day verification pass -------------------------------------------------------------------
REG = {"id": "registry:shadow_tool", "kind": "shadow_tool", "title": "2 tools were called and are not registered",
       "why": [{"label": "2 names in the last 30 days", "link": "/context-catalog?tab=agents-use&filter=shadow", "value": 2}],
       "impact": {"risk": "medium"}, "severity": "medium", "fix": {"type": "link", "target": "/context-catalog"},
       "verify": {"metric": "m", "scope": "workspace", "expected": "down", "measure": "evidence_count"},
       "owner_scope": "org", "escalates_to": "", "detected_at": "workspace"}


def test_registry_findings_reach_the_list_through_the_python_wrapper(monkeypatch):
    from context_compiler import usage_registry
    monkeypatch.setattr(usage_registry, "registry_actions", lambda conn, now=None: [REG])
    c, core = _client(monkeypatch, FakeDB())
    r = c.get("/api/actions")
    assert r.status_code == 200 and r.json()["partial"] == []
    assert "registry:shadow_tool" in [a["id"] for a in core.calls[-1]["actions"]]


def test_registry_producer_failure_is_partial(monkeypatch):
    from context_compiler import usage_registry

    def boom(conn, now=None):
        raise RuntimeError("core_too_old")
    monkeypatch.setattr(usage_registry, "registry_actions", boom)
    c, _ = _client(monkeypatch, FakeDB())
    assert c.get("/api/actions").json()["partial"] == ["registry"]


class PassCore:
    def __init__(self):
        self.calls = []

    def actions_op(self, raw):
        p = json.loads(raw)
        self.calls.append(p)
        if p["op"] == "verification_pass":
            return json.dumps({"ok": True, "verdicts": [{"id": i["id"], "outcome": "verified" if i["current"] < i["state"]["baseline"] else "did_not_help",
                                                         "before": i["state"]["baseline"], "after": i["current"], "change": 0} for i in p["items"]]})
        return json.dumps({"ok": True, "from": "done", "state": {**p["current"], "status": "verified" if p["outcome"] == "verified" else "open",
                                                                  "version": p["current"]["version"] + 1}})


def test_verification_pass_closes_or_reopens_done_actions_and_writes_with_the_version_guard():
    db = FakeDB()
    st = {"status": "done", "done_at_ms": 1, "baseline": 4.0, "version": 3, "owner": "", "reason": "", "escalated_to": ""}
    states = {"registry:shadow_tool": dict(st), "registry:unowned_asset": dict(st), "advisor:x": dict(st)}
    core = PassCore()
    n = actions_api.run_verification(db, "ws", [dict(REG)], states, [], 10 * 86_400_000, core)
    assert n == 2                                                   # advisor:x is not measured by the registry count
    pass_call = [c for c in core.calls if c["op"] == "verification_pass"][0]
    cur = {i["id"]: i["current"] for i in pass_call["items"]}
    assert cur == {"registry:shadow_tool": 2, "registry:unowned_asset": 0.0}   # present: its count; gone: 0
    assert states["registry:shadow_tool"]["status"] == "verified"   # 4 -> 2 (stub: lower is verified)
    assert states["registry:unowned_asset"]["status"] == "verified"
    updates = [s for s in db.sql if s[0].startswith("UPDATE cc_action_state")]
    assert len(updates) == 2 and updates[0][1][-1] == 3             # guarded by the stored version
    # a producer that was not read is never read as "gone"
    states2 = {"registry:unowned_asset": dict(st)}
    assert actions_api.run_verification(db, "ws", [], states2, ["registry"], 10 * 86_400_000, PassCore()) == 0
