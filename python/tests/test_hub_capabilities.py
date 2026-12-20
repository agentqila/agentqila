"""Merged dashboard pages (Incidents, Debug, Quality): the server decides per tab, with the old per-page `ui:` ids, and agrees
with the SPA (dashboard/src/ds/hubTabs.js) and with the in-app redirect of each old URL."""
import re
from pathlib import Path

import pytest

from context_compiler import capabilities as cap

ROOT = Path(__file__).resolve().parents[2]
JS = (ROOT / "dashboard" / "src" / "ds" / "hubTabs.js").read_text(encoding="utf-8")
ALIASES = (ROOT / "dashboard" / "src" / "ds" / "routeAliases.js").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _reset():
    cap.reset()
    yield
    cap.reset()


def _exclude(*ids):
    a = cap.load('{"exclude": %s}' % str(list(ids)).replace("'", '"'), "org")
    assert a["ok"], a


def _js_tabs():
    block = JS[JS.index("export const HUB_TABS"):JS.index("export const HUB_OLD_SEGMENTS")]
    out = {}
    for hub in re.finditer(r"^  '?([\w/#-]+)'?: \{\n(.*?)^  \},", block, re.S | re.M):
        out[hub.group(1)] = {t.group(1): tuple(re.findall(r"'([^']+)'", t.group(2)))
                             for t in re.finditer(r"^    (\w+): \[(.*?)\],", hub.group(2), re.M)}
    return out


def test_python_table_equals_the_spa_table():
    assert _js_tabs() == cap.HUB_TABS
    old = dict(re.findall(r"'?([\w-]+)'?: \['([\w/#-]+)', '\w+'\]", JS[JS.index("export const HUB_OLD_SEGMENTS"):]))
    assert set(old) == set(cap.HUB_OLD_SEGMENTS)


def test_every_id_is_a_known_capability():
    known = {r["id"] for r in cap.list_all()}
    for tabs in cap.HUB_TABS.values():
        for ids in tabs.values():
            for i in ids:
                assert i in known, i


def test_zero_config_refuses_nothing():
    for p in (["incidents"], ["incidents", "feed"], ["debug", "setup"], ["quality", "runs"], ["anomalies"], ["runs"]):
        assert cap.ui_path_refusal(p) is None


@pytest.mark.parametrize("hub,tab,ids", [(h, t, ids) for h, tabs in cap.HUB_TABS.items() for t, ids in tabs.items()])
def test_each_tab_path_follows_its_own_ids(hub, tab, ids):
    hp = hub.split("/")  # a hub key may be `settings/audit`
    for one in ids:
        cap.reset()
        _exclude(one)
        assert cap.ui_path_refusal(hp + [tab]) is not None, f"{hub}/{tab} with {one}"
        for other, oids in cap.HUB_TABS[hub].items():
            if other != tab and one not in oids:
                assert cap.ui_path_refusal(hp + [other]) is None, f"{hub}/{other} must stay open when {one} is excluded"


def test_hub_root_opens_unless_every_tab_is_excluded():
    _exclude("ui:incidents")
    assert cap.ui_path_refusal(["incidents"]) is None  # Feed and Flagged agent are still open
    assert cap.ui_path_refusal(["incidents", "inc_1"]) is not None  # a detail route belongs to Open
    cap.reset()
    _exclude("ui:incidents", "feature:anomaly-detector")
    assert cap.ui_path_refusal(["incidents"]) is not None


def test_debug_setup_is_not_hidden_by_the_debug_page_id():
    _exclude("ui:debug")
    assert cap.ui_path_refusal(["debug"]) is None  # the root opens Setup or Step through
    assert cap.ui_path_refusal(["debug", "setup"]) is None
    assert cap.ui_path_refusal(["debug", "step"]) is None
    assert cap.ui_path_refusal(["debug", "held"]) is not None


def test_an_old_url_and_its_redirect_target_agree_on_every_single_exclusion():
    ids = sorted({i for tabs in cap.HUB_TABS.values() for t in tabs.values() for i in t})
    targets = dict(re.findall(r"\['(/[\w-]+)', '(/[\w/-]+)', ''\]", ALIASES))
    for seg, (hub, tab) in cap.HUB_OLD_SEGMENTS.items():
        if seg == "insights":  # lands on `/#suggestions`; the server cannot see the hash, so the old URL answers as the tab
            cap.reset()
            assert cap.ui_path_refusal([seg]) is None
            _exclude("ui:insights")
            assert cap.ui_path_refusal([seg]) is not None
            cap.reset()
            continue
        to = targets["/" + seg].strip("/").split("/")
        assert "/".join(to) == f"{hub}/{tab}", (seg, to)
        for one in ids:
            cap.reset()
            _exclude(one)
            assert (cap.ui_path_refusal([seg]) is None) == (cap.ui_path_refusal(to) is None), f"{seg} vs {to} with {one}"


def test_other_pages_keep_the_first_segment_rule():
    _exclude("ui:approvals", "ui:security")
    assert cap.ui_path_refusal(["approvals"]) is not None
    assert cap.ui_path_refusal(["security"]) is not None
    assert cap.ui_path_refusal(["runs"]) is None


# ---- the real app: reload and deep link answer per tab, with and without a /w/<workspace> prefix ----
from _dash import auth, local_client, make_user  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from test_capability_features import app  # noqa: E402,F401  (fixture)


def test_spa_fallback_404s_only_the_excluded_tab(app):
    c = local_client(app)
    h = auth(make_user(app, Role.ADMIN).token)
    status = lambda p: c.get(p, headers=h).status_code  # noqa: E731
    _exclude("ui:anomalies")
    for prefix in ("", "/w/ws_default"):
        assert status(prefix + "/incidents/feed") == 404
        assert status(prefix + "/anomalies") == 404  # the old URL answers as the tab it redirects to
        assert status(prefix + "/incidents/agent") != 404
        assert status(prefix + "/incidents") != 404
    cap.reset()
    _exclude("ui:quality")
    assert status("/quality/checks") == 404
    assert status("/quality/results") != 404 and status("/quality") != 404
    cap.reset()
    _exclude("ui:debug")
    assert status("/debug/setup") != 404 and status("/debug") != 404  # the root opens a tab that is open
    assert status("/debug/held") == 404


def test_hub_roots_with_every_tab_excluded_are_refused_and_admin_audit_never_is():
    _exclude(*[i for ids in cap.HUB_TABS["guard"].values() for i in ids])
    assert cap.ui_path_refusal(["guard"]) is not None
    assert cap.ui_path_refusal(["guard", "alerts"]) is not None
    cap.reset()
    _exclude("ui:changes", "ui:compliance")
    assert cap.ui_path_refusal(["settings", "audit", "changes"]) is not None
    assert cap.ui_path_refusal(["settings", "audit", "compliance"]) is not None
    # Admin audit has no capability id (admin role only, decided by the SPA and the API), so the Audit root and tab stay open
    assert cap.ui_path_refusal(["settings", "audit", "admin"]) is None
    assert cap.ui_path_refusal(["settings", "audit"]) is None
    assert cap.ui_path_refusal(["settings", "privacy"]) is None  # other Settings pages are not touched
    cap.reset()
    _exclude(*sorted({i for ids in cap.HUB_TABS["cost"].values() for i in ids}))  # By agent and By model share ui:analytics
    assert cap.ui_path_refusal(["cost"]) is not None
    assert cap.ui_path_refusal(["budget"]) is not None  # the old URL answers as its tab


def test_runs_hub_run_detail_and_old_topology_urls_keep_their_gates():
    _exclude("ui:runs")
    assert cap.ui_path_refusal(["runs", "0f7e9a3c-1111-4222-8333-444455556666"]) is not None  # a run page belongs to the first tab
    assert cap.ui_path_refusal(["runs", "x", "replay"]) is not None
    assert cap.ui_path_refusal(["runs", "topology"]) is None  # Topology and Lineage have their own ids
    assert cap.ui_path_refusal(["runs"]) is None  # the root opens the first open tab
    cap.reset()
    _exclude("ui:topology")
    assert cap.ui_path_refusal(["topology"]) is not None and cap.ui_path_refusal(["runs", "topology"]) is not None
    assert cap.ui_path_refusal(["runs", "heatmap"]) is None


def test_runs_hub_traces_and_explore_tabs_keep_the_old_gates():
    """Explore replaced "Other views" (same id ui:runs); Traces is the Traces page (ui:traces) mounted as a tab; /runs/other still answers."""
    assert cap.HUB_TABS["runs"]["explore"] == ("ui:runs",) and cap.HUB_TABS["runs"]["traces"] == ("ui:runs", "ui:traces")
    assert "other" not in cap.HUB_TABS["runs"]
    _exclude("ui:runs")
    for sub in ("explore", "traces", "other"):
        assert cap.ui_path_refusal(["runs", sub]) is not None, sub
    assert cap.ui_path_refusal(["runs", "lineage"]) is None
    cap.reset()
    _exclude("ui:traces")
    assert cap.ui_path_refusal(["runs", "traces"]) is not None  # the page's own id excludes the tab on its new URL too
    assert cap.ui_path_refusal(["traces"]) is not None
    assert cap.ui_path_refusal(["runs", "explore"]) is None and cap.ui_path_refusal(["runs"]) is None


def test_connect_sources_and_connect_are_independent_and_settings_pages_are_untouched():
    _exclude("ui:connect")
    assert cap.ui_path_refusal(["connect"]) is None  # Sources and Playground are still open
    assert cap.ui_path_refusal(["connect", "sources"]) is None
    assert cap.ui_path_refusal(["connect", "playground"]) is None
    assert cap.ui_path_refusal(["connect", "anything"]) is not None  # an unknown sub-path belongs to the first tab
    assert cap.ui_path_refusal(["connect", "routing"]) is not None  # Routing shares ui:connect (its API is gated by it too)
    cap.reset()
    _exclude("ui:sources")
    assert cap.ui_path_refusal(["connect", "sources"]) is not None and cap.ui_path_refusal(["connect"]) is None
    cap.reset()
    _exclude("ui:connect", "ui:sources", "ui:playground")
    assert cap.ui_path_refusal(["connect"]) is not None and cap.ui_path_refusal(["playground"]) is not None
    cap.reset()
    _exclude("ui:dictionary")
    assert cap.ui_path_refusal(["settings", "dictionary"]) is not None and cap.ui_path_refusal(["dictionary"]) is not None
    for p in (["settings"], ["settings", "privacy"], ["settings", "configuration"], ["settings", "telemetry"], ["settings", "members"], ["settings", "audit"]):
        assert cap.ui_path_refusal(p) is None, p
