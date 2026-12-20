"""Rule statistics graphs (Guard rules page): the activity route is owned by the `rule_statistics` feature row (Rust), default on,
switchable by an admin; when it is off (an org or workspace narrowing, or CC_RULE_STATS=off) the route is refused before anything is
computed. The bucketing is the Rust core's (`_core.rules_activity`); no database needed here."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_feature_scope_enforcement import FakeDb  # noqa: E402

from context_compiler import feature_scope as fs  # noqa: E402
from context_compiler import features  # noqa: E402


def test_row_default_on_org_level_switch_owning_the_route():
    row = next(r for r in features.feature_map()["features"] if r["id"] == "rule_statistics")
    assert row["default_on"] is True and row["switchable"] is True and row["routes"] == ["/api/rules/activity"]
    assert row["flag"][0] == "CC_RULE_STATS"
    assert features.flag_on("rule_statistics", False, {}) is True
    assert features.flag_on("rule_statistics", True, {}) is True
    assert features.flag_on("rule_statistics", False, {"CC_RULE_STATS": "off"}) is False


def test_an_off_switch_refuses_the_route_and_leaves_the_rules_list_alone():
    from context_compiler.dashboard.capability_gate import scope_refusal
    fs.invalidate()
    off = FakeDb([("rule_statistics", "org", "active")])
    r = scope_refusal("/api/rules/activity", off, True, "ws1")
    assert r and r["status"] == 403 and r["feature_id"] == "rule_statistics" and r["code"] == "feature_disabled_for_scope"
    fs.invalidate()
    assert scope_refusal("/api/rules", off, True, "ws1") is None, "the rules list and its numbers stay"
    fs.invalidate()
    assert scope_refusal("/api/rules/activity", FakeDb([]), True, "ws1") is None, "default on: nothing narrows it"


def test_the_route_is_read_permission_and_workspace_scoped():
    from context_compiler.dashboard import access, scope
    assert access.ROUTE_PERMISSIONS[("GET", "/api/rules/activity")] == "read"
    assert scope.ROUTE_SCOPES[("GET", "/api/rules/activity")] == scope.WORKSPACE


def test_setting_is_registered_default_on():
    from context_compiler import config_overview
    src = Path(config_overview.__file__).read_text(encoding="utf8")
    assert '"CC_RULE_STATS"' in src
    out = config_overview.overview({}, None, False, "local")
    assert out is not None


def test_the_core_buckets_hourly_rows_into_dense_days_and_caps():
    from context_compiler import _core
    now = 1_700_000_000
    day = now // 86400 * 86400
    rows = [["a", day + 3600, "fired", 2], ["a", day + 7200, "blocked", 1], ["a", day - 86400, "would_fire", 3]]
    out = json.loads(_core.rules_activity(json.dumps(rows), json.dumps(["a", "quiet"]), "7d", now))
    assert out["buckets"] == 7 and len(out["rules"]["a"]["fired"]) == 7
    assert out["rules"]["a"]["fired"][-1] == 2 and out["rules"]["a"]["would_fire"][-2] == 3 and out["rules"]["a"]["total_blocked"] == 1
    assert out["rules"]["quiet"]["total_fired"] == 0 and out["rules"]["quiet"]["peak"] is None
    many = json.loads(_core.rules_activity("[]", json.dumps([f"r{i}" for i in range(40)]), "30d", now))
    assert len(many["rules"]) == 24 and many["capped"] is True
    try:
        _core.rules_activity("[]", "[]", "90d", now)
        raise AssertionError("a bad range must be refused")
    except ValueError:
        pass
