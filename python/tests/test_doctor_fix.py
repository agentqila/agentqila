"""`aq doctor --fix`: the checks are the core's (cc_safety::doctor); the host gathers facts, lists the fixes, and applies the
auto-fixable ones only with --yes. No stack, no network, no provider: facts and actions are fakes; the core is the real one."""
from __future__ import annotations

import argparse
import copy
import json

import pytest

from context_compiler import _core, doctor


def _clean():
    return {
        "client": {"wired": True, "wiring_present": True, "request_seen": True},
        "proxy": {"running": True, "running_version": "1.0", "installed_version": "1.0"},
        "ports": [{"name": "proxy", "port": 8760, "busy_by_other": False, "next_free": 0}],
        "provider": {"env_key": True},
        "admin": {"dashboard_up": True, "password_file": True, "db_accepts": True},
        "embedded_db": {"used": True, "pgserver_installed": True, "started": True, "lock_stale": False},
        "bundle_present": True,
    }


def _broken():
    f = _clean()
    f["client"]["wiring_present"] = False
    f["proxy"]["running_version"] = "0.9"
    f["ports"] = [{"name": "proxy", "port": 8760, "busy_by_other": True, "next_free": 8761}]
    f["admin"]["db_accepts"] = False
    return f


class World:
    """Facts that actions change, like the real machine: each action repairs its own failure."""

    def __init__(self, facts):
        self.facts = facts
        self.calls = []

    def gather(self, **_):
        return copy.deepcopy(self.facts)

    def actions(self):
        def free_port(ctx, out):
            self.calls.append("free_port")
            ctx["ports"] = {"proxy": 8761}
            self.facts["ports"][0].update(busy_by_other=False, port=8761)
            return "moved the proxy to port 8761"

        def restart_proxy(ctx, out):
            self.calls.append("restart_proxy")
            self.facts["proxy"]["running_version"] = self.facts["proxy"]["installed_version"]
            return "restarted the proxy"

        def rewire(ctx, out):
            self.calls.append("rewire")
            self.facts["client"]["wiring_present"] = True
            return "re-wired the client"

        def signin_link(ctx, out):
            self.calls.append("signin_link")
            self.facts["admin"]["db_accepts"] = True
            return "sign-in link: http://127.0.0.1:8741/auth/signin-link?t=ONE-TIME"

        return {"free_port": free_port, "restart_proxy": restart_proxy, "rewire": rewire, "signin_link": signin_link}


def _run(world, yes, **kw):
    lines = []
    rc = doctor.run_fix(yes=yes, out=lines.append, gather=world.gather, actions=world.actions(), **kw)
    return rc, "\n".join(lines)


def test_checks_come_from_the_core_in_the_core_order():
    checks = doctor.setup_checks(_clean())
    assert [c["id"] for c in checks] == list(_core.doctor_setup_ids())
    assert all(c["status"] == "pass" for c in checks)
    bad = {c["id"]: c for c in doctor.setup_checks(_broken())}
    assert bad["client_not_routed"]["status"] == "fail" and bad["client_not_routed"]["auto_fixable"] is True
    assert bad["port_busy"]["fix"] and bad["proxy_stale"]["why"]


def test_without_yes_nothing_changes_and_the_fixes_are_listed():
    w = World(_broken())
    rc, text = _run(w, yes=False)
    assert w.calls == []
    assert rc == 2
    assert "Nothing was changed" in text and "aq doctor --fix --yes" in text
    for cid in ("client_not_routed", "proxy_stale", "port_busy", "admin_password_mismatch"):
        assert cid in text
    assert "fix:" in text


def test_fix_yes_applies_the_auto_fixes_in_order_then_reruns_and_reports():
    w = World(_broken())
    rc, text = _run(w, yes=True)
    assert w.calls == ["free_port", "restart_proxy", "rewire", "signin_link"]
    assert rc == 0
    assert "moved the proxy to port 8761" in text and "re-wired the client" in text and "restarted the proxy" in text
    assert "ONE-TIME" in text  # the one-time link is the deliverable
    assert "all checks pass" in text.lower()


def test_a_manual_failure_is_not_attempted_and_is_reported_as_remaining():
    f = _broken()
    f["embedded_db"]["pgserver_installed"] = False
    w = World(f)
    rc, text = _run(w, yes=True)
    assert "embedded_db_failed" in text.split("Still needs you")[1]
    assert "agentqila[local]" in text
    assert rc == 2
    assert w.calls == ["free_port", "restart_proxy", "rewire", "signin_link"]


def test_a_healthy_install_changes_nothing_even_with_yes():
    w = World(_clean())
    rc, text = _run(w, yes=True)
    assert rc == 0 and w.calls == [] and "all checks pass" in text.lower()


def test_an_action_that_raises_is_reported_and_the_rest_still_run():
    w = World(_broken())
    acts = w.actions()

    def boom(ctx, out):
        raise RuntimeError("the proxy would not stop")

    acts["restart_proxy"] = boom
    lines = []
    rc = doctor.run_fix(yes=True, out=lines.append, gather=w.gather, actions=acts)
    text = "\n".join(lines)
    assert "could not restart_proxy: the proxy would not stop" in text
    assert w.calls == ["free_port", "rewire", "signin_link"] and rc != 0


def test_json_output_is_machine_readable_and_carries_no_values():
    w = World(_broken())
    lines = []
    rc = doctor.run_fix(yes=False, as_json=True, out=lines.append, gather=w.gather, actions=w.actions())
    body = json.loads("\n".join(lines))
    assert rc == 2 and body["changed"] is False
    assert {c["id"] for c in body["checks"]} == set(_core.doctor_setup_ids())


def test_gather_reads_the_stack_and_marks_a_foreign_listener_busy(tmp_path):
    (tmp_path / "logs").mkdir()
    facts = doctor.gather_setup_facts(home=tmp_path, project_dir=tmp_path, environ={}, http_json=lambda *a, **k: (0, None),
                                      listening=lambda port: port == 8760, installed_version="1.0", pid_alive=lambda pid: False)
    proxy_port = next(p for p in facts["ports"] if p["name"] == "proxy")
    assert proxy_port["busy_by_other"] is True and proxy_port["next_free"] == 8761
    dash = next(p for p in facts["ports"] if p["name"] == "dashboard")
    assert dash["busy_by_other"] is False
    assert facts["client"]["wired"] is False and facts["proxy"]["running"] is False


def test_gather_compares_the_running_proxy_version_with_the_installed_one(tmp_path):
    (tmp_path / "stack.json").write_text(json.dumps({"proxy": {"url": "http://127.0.0.1:8760", "pid": 1, "port": 8760},
                                                      "dashboard": {"url": "http://127.0.0.1:8741", "pid": 2, "port": 8741},
                                                      "pg": {"kind": "embedded", "data": str(tmp_path / "pg")}}), encoding="utf-8")

    def http(method, url, **k):
        if url.endswith("/__cc_status"):
            return 200, {"version": {"version": "0.9"}, "recent_clients": []}
        return 200, {}

    facts = doctor.gather_setup_facts(home=tmp_path, project_dir=tmp_path, environ={"ANTHROPIC_API_KEY": "sk-secret-value"}, http_json=http,
                                      listening=lambda port: False, installed_version="1.0", pid_alive=lambda pid: True)
    assert facts["proxy"] == {"running": True, "running_version": "0.9", "installed_version": "1.0"}
    assert facts["provider"]["env_key"] is True
    assert "sk-secret-value" not in json.dumps(facts)
    assert [c for c in doctor.setup_checks(facts) if c["id"] == "proxy_stale"][0]["status"] == "warn"


def test_cli_doctor_fix_routes_to_run_fix_and_yes_is_explicit(monkeypatch, capsys):
    from context_compiler import cli
    seen = {}
    monkeypatch.setattr(doctor, "run_fix", lambda **kw: (seen.update(kw), 0)[1])
    assert cli.main(["doctor", "--fix"]) == 0
    assert seen["yes"] is False
    assert cli.main(["doctor", "--fix", "--yes"]) == 0
    assert seen["yes"] is True
