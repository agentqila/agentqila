"""Debug mode through the PyO3 binding (`_core.DebugEngine`, `_core.debug_authorize`): the state machine, the
break conditions and the authorisation answer the same here as in the Rust unit tests, with JSON text in and out."""
from __future__ import annotations

import json

import pytest

from context_compiler import _core, debug_mode

pytestmark = pytest.mark.skipif(not debug_mode.available(), reason="core without debug mode")

NODES = [{"id": "org_default", "name": "Acme"}, {"id": "cat_finance", "parent": "org_default", "name": "Finance"},
         {"id": "ns_payroll", "parent": "cat_finance", "name": "Payroll"}]
WS = {"workspaces": [{"id": "ws_fin", "name": "Finance"}],
      "bindings": [{"workspace": "ws_fin", "catalog": "cat_finance"}]}
GRANT = json.dumps({"allowed": True, "reason": "grant"})
ALL = json.dumps([{"id": "all", "scope": "all", "on": "every_request"}])


def facts(turn=1, **kw):
    return json.dumps({"run_id": "r1", "session": "s1", "model": "claude-opus-5", "turn": turn,
                       "bytes_original": 100, "bytes_sent": 80, **kw})


def j(text):
    return json.loads(text)


def armed():
    e = _core.DebugEngine()
    assert j(e.configure(json.dumps({"enabled": True}), "ann", "grant", 0.0))["ok"]
    assert j(e.set_breakpoints(ALL, "[]", "ann", "grant", 0.0))["count"] == 1
    return e


def test_off_by_default_passes_and_keeps_nothing():
    e = _core.DebugEngine()
    assert j(e.admit(facts(), "{}", 1.0))["decision"] == "pass"
    assert j(e.list(1.0))["paused"] == []


def test_hold_step_then_hold_again_and_continue_runs_free():
    e = armed()
    held = j(e.admit(facts(1), json.dumps({"owner": "ann", "workspace": "ws_fin", "namespace": "ns_payroll"}), 1.0))
    assert held["decision"] == "hold" and held["reason"]["kind"] == "every_request"
    hid = held["id"]
    assert j(e.poll(hid, 2.0))["state"] == "waiting"
    assert j(e.resolve(hid, "step", "ann", GRANT, 3.0))["ok"]
    out = j(e.poll(hid, 3.0))
    step = out.pop("trace")
    assert out == {"ok": True, "state": "released", "action": "forward", "edited": False}
    assert (step["component"], step["action"], step["duration_ms"]) == ("debug_hold", "applied", 2000.0)
    assert step["decision"].startswith("held 2 s") and "continued one step" in step["decision"]
    j(e.set_breakpoints("[]", "[]", "ann", "grant", 3.5))
    second = j(e.admit(facts(2), "{}", 4.0))
    assert second["decision"] == "hold" and second["reason"]["kind"] == "step"
    assert j(e.resolve(second["id"], "continue", "ann", GRANT, 5.0))["ok"]
    assert j(e.poll(second["id"], 5.0))["action"] == "forward"
    assert j(e.admit(facts(3), "{}", 6.0))["decision"] == "pass"


def test_conditional_break_matches_only_its_facts():
    e = _core.DebugEngine()
    e.configure(json.dumps({"enabled": True}), "ann", "grant", 0.0)
    cond = [{"id": "big", "scope": "all", "on": "when",
             "when": {"all": [{"metric": "request.tools_count", "op": ">=", "value": 5},
                              {"metric": "tool.name", "op": "==", "value": "Bash"}]}}]
    assert j(e.set_breakpoints(json.dumps(cond), "[]", "ann", "grant", 0.0))["ok"]
    assert j(e.admit(facts(tools_count=5), "{}", 1.0))["decision"] == "pass"
    assert j(e.admit(facts(tools_count=2, tool_name="Bash", tool_results=1), "{}", 1.0))["decision"] == "pass"
    assert j(e.admit(facts(tools_count=5, tool_name="Bash", tool_results=1), "{}", 1.0))["decision"] == "hold"


def test_invalid_breakpoints_are_named():
    e = _core.DebugEngine()
    out = j(e.plan_breakpoints(json.dumps([{"id": "x", "scope": "all", "on": "when",
                                            "when": {"metric": "request.cache_loss_usd", "op": ">", "value": 1}}]), "[]"))
    assert out["ok"] is False and "not available" in out["errors"][0]


def test_timeout_rejects_by_default_and_the_limit_refuses():
    e = _core.DebugEngine()
    e.configure(json.dumps({"enabled": True, "timeout_s": 30, "max_paused": 1}), "ann", "grant", 0.0)
    e.set_breakpoints(ALL, "[]", "ann", "grant", 0.0)
    hid = j(e.admit(facts(1), "{}", 100.0))["id"]
    over = j(e.admit(facts(2), "{}", 100.0))
    assert (over["decision"], over["code"]) == ("reject", "debug_limit")
    out = j(e.poll(hid, 131.0))
    assert (out["action"], out["code"]) == ("reject", "debug_timeout")
    kinds = [x["kind"] for x in j(f'{{"e": {e.drain_events()}}}')["e"]]
    assert "timeout" in kinds and "limit" in kinds


def test_unauthorised_resolve_changes_nothing_and_every_change_is_an_event():
    e = armed()
    hid = j(e.admit(facts(1), "{}", 1.0))["id"]
    e.drain_events()
    denied = j(e.resolve(hid, "continue", "eve", json.dumps({"allowed": False, "reason": "no_grant"}), 2.0))
    assert (denied["error"], denied["reason"]) == ("unauthorised", "no_grant")
    assert j(e.poll(hid, 2.0))["state"] == "waiting"
    ev = j(f'{{"e": {e.drain_events()}}}')["e"]
    assert [(x["kind"], x["actor"], x["reason"]) for x in ev] == [("denied", "eve", "no_grant")]


def test_stop_refuses_the_session_until_cleared():
    e = armed()
    hid = j(e.admit(facts(1), "{}", 1.0))["id"]
    e.resolve(hid, "stop", "ann", GRANT, 2.0)
    assert j(e.poll(hid, 2.0))["code"] == "debug_stopped"
    assert j(e.admit(facts(2), "{}", 3.0))["code"] == "debug_stopped"
    e.set_breakpoints(ALL, json.dumps(["s1"]), "ann", "grant", 4.0)
    assert j(e.admit(facts(3), "{}", 5.0))["decision"] == "hold"


def test_engine_errors_are_errors_not_passes():
    e = _core.DebugEngine()
    assert j(e.admit("not json", "{}", 0.0))["ok"] is False
    assert j(e.resolve("dbg_1", "explode", "a", GRANT, 0.0))["ok"] is False


def test_held_view_is_content_free_unless_content_is_recorded_and_asked_for():
    e = armed()
    e.admit(facts(1, content="the prompt text"), "{}", 1.0)
    assert "the prompt text" not in e.list(2.0)
    assert "the prompt text" not in e.list(2.0, False)
    assert "the prompt text" in e.list(2.0, True)


# ---- authorisation: a cc-catalog decision made in Rust ---------------------------------------------------------------

def snap():
    return _core.CatalogSnapshot("shared", json.dumps(NODES), 1, json.dumps(WS))


def person(sub, role, grant=None):
    return {"sub": sub, "kind": "user", "role": role, "groups": [],
            "grants": [{"scope": s, "privilege": p, "via": None} for s, p in ([grant] if grant else [])],
            "memberships": [{"workspace": "ws_fin", "ws_role": "user", "via": None}]}


def can(chain, action="change", owner="ann", ns="ns_payroll"):
    out = j(_core.debug_authorize(snap(), json.dumps({"action": action, "workspace": "ws_fin", "namespace": ns,
                                                       "owner": owner, "chain": chain})))
    return out["allowed"], out["reason"]


def test_authorize_admin_owner_and_denials():
    assert can([person("adm", "admin")]) == (True, "org_admin")
    assert can([person("ann", "operator")]) == (True, "owner")
    assert can([person("bob", "operator", ("cat_finance", "content"))]) == (False, "insufficient")
    assert can([person("vic", "viewer")]) == (False, "no_grant")


def test_authorize_agent_for_a_read_only_person_is_denied():
    agent = {**person("asset_0123456789abcdef", "admin"), "kind": "agent"}
    assert can([person("ann", "viewer", ("ns_payroll", "read")), agent]) == (False, "capped") or \
        can([person("ann", "viewer", ("ns_payroll", "read")), agent])[0] is False


def test_authorize_garbage_is_a_denial():
    out = j(_core.debug_authorize(snap(), "garbage"))
    assert out["allowed"] is False


def test_stop_hands_the_host_a_content_free_checkpoint_draft_once():
    e = armed()
    hid = j(e.admit(facts(1), json.dumps({"owner": "ann", "workspace": "ws_fin", "namespace": "ns_payroll"}), 1.0))["id"]
    assert j(e.resolve(hid, "stop", "ann", GRANT, 3.0))["ok"]
    got = j(e.take_checkpoint(hid))
    assert got["ok"] and got["draft"]["items"][0]["source_name"] == "stop_checkpoint" and got["draft"]["recipients"] == ["ann"]
    assert j(e.take_checkpoint(hid))["error"] == "not_found"
    e.record_checkpoint(hid, got["session"], got["run_id"], "ann", got["draft"]["package_id"], "", 4.0)
    ev = [x for x in j(e.drain_events()) if x["kind"] == "checkpoint"]
    assert ev[0]["reason"] == "sealed" and ev[0]["detail"]["package_id"] == got["draft"]["package_id"]
    out = j(e.poll(hid, 4.0))
    assert out["action"] == "reject" and out["trace"]["action"] == "blocked" and out["trace"]["detail"]["outcome"] == "stop"
