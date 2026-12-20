"""Admin feature switches without a database: Python only calls the Rust core (cc-policy::feature_control, decisions tested
there); these prove the wrappers, the CLI preview and dry run, and that every route is in both access tables."""
import json
from io import StringIO

import pytest

from context_compiler import cli, features as F


@pytest.fixture
def clean_env(monkeypatch):
    from context_compiler import instance_settings as iset
    for n in iset.defs():
        monkeypatch.delenv(n, raising=False)
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    iset.set_snapshot({})
    yield monkeypatch
    iset.set_snapshot({})


def _cli(command, feature_id, **kw):
    out = StringIO()
    code = cli.features_switch_cli(command, feature_id, out=out, **kw)
    return code, out.getvalue()


def test_plan_wrapper_is_the_rust_answer(clean_env):
    inp = F.state_input_with(False, {"CC_LOCAL_WORKSPACES": "off"})
    p = F.plan("workspace_token_enforcement", "on", "instance", inp, {})
    assert p["ok"] and [c["id"] for c in p["cascades"]] == ["local_workspaces"] and p["needs_approval"]
    assert F.controls(inp)["audit_viewer"]["scopes"] == []
    assert F.approval(True, True, "ana", "bob")["code"] == "approved"
    assert F.approval(True, True, "ana", "ana")["code"] == "self_approval"


def test_override_wrappers_are_the_rust_answer(clean_env):
    from context_compiler import feature_control as fc
    assert fc.resolve([("quality_monitor", "department", "active")], {}) == {}  # the organization has not allowed it
    assert fc.resolve([("quality_monitor", "department", "active")], {"quality_monitor": "department"}) == {"quality_monitor": "department"}
    assert fc.resolve([("quality_monitor", "workspace", "active"), ("override:quality_monitor", "org", "active")], {"quality_monitor": "department"}) == {}
    p = fc.override_plan("role_views", "department", True, {})
    assert p["ok"] and p["writes"] == [{"kind": "override", "feature_id": "role_views", "override_at": "department"}]
    assert fc.override_plan("judges_rules", "workspace", True, {})["needs_approval"] is True
    assert fc.override_plan("modern_ui", "department", True, {})["blocks"][0]["code"] == "locked_by_install"
    inp = F.state_input_with(True, {}, {}, override_at={"quality_monitor": "workspace"})
    c = F.controls(inp)
    assert c["quality_monitor"]["scopes"] == ["instance", "org", "department", "workspace"] and c["quality_monitor"]["override_at"] == "workspace"
    assert c["role_views"]["scopes"] == ["instance", "org"] and c["modern_ui"]["scopes"] == ["instance"]
    assert [o["value"] for o in F.feature_map()["override_options"]] == ["none", "department", "workspace"]


def test_cli_plan_prints_the_dependency_preview(clean_env):
    code, text = _cli("plan", "local_workspaces:off")
    assert code == 0 and "will stop" not in text and "writes: CC_LOCAL_WORKSPACES = off" in text
    clean_env.setenv("CC_LOCAL_TOKEN_ENFORCEMENT", "require_token")
    code, text = _cli("plan", "local_workspaces:off")
    assert code == 0 and "will stop: Workspace token enforcement" in text
    code, text = _cli("plan", "judges_rules")
    assert code == 0 and "RISKY: Judges, rules and metric collections" in text and "Cost:" in text


def test_cli_blocked_and_unknown_exit_codes(clean_env):
    code, text = _cli("disable", "audit_viewer")
    assert code == 1 and "BLOCKED [not_switchable]" in text
    code, text = _cli("enable", "nope")
    assert code == 1 and "unknown_feature" in text
    clean_env.setenv("CC_LOCAL_WORKSPACES", "on")  # an environment variable locks it
    code, text = _cli("disable", "local_workspaces")
    assert code == 1 and "BLOCKED [env_locked]" in text


def test_cli_enable_is_a_dry_run_without_yes_and_needs_the_database_with_it(clean_env, capsys):
    code, text = _cli("enable", "incident_detector")
    assert code == 0 and "Dry run, nothing changed" in text
    code, text = _cli("enable", "incident_detector", yes=True)
    assert code == 1 and "needs the database" in capsys.readouterr().err
    code, text = _cli("enable", "judges_rules", yes=True, shared=True)
    assert code == 1 and "second approver" in capsys.readouterr().err
    code, text = _cli("enable", "local_workspaces")
    assert code == 0 and "already in that state" in text


def test_cli_json_and_argparse_wiring(clean_env):
    code, text = _cli("plan", "judges_rules", as_json=True)
    assert code == 0 and json.loads(text)["needs_approval"] is True
    from context_compiler import cli as c
    assert c.main(["features", "plan", "local_workspaces:off", "--json"]) == 0


def test_routes_are_admin_only_in_both_access_tables():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES
    from context_compiler import feature_control_api as api
    for r in api.ROUTES:
        assert ROUTE_PERMISSIONS[r] == "config", r
        assert r in ROUTE_SCOPES, r
