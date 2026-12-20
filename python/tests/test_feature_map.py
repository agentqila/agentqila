"""The Feature Map (cc-policy::features, Rust): the CLI, the endpoints, the generated docs page and the dashboard flags.
The decisions are tested in Rust; these tests prove Python only calls them and that nothing changed for current users."""
import json
import re
from io import StringIO
from pathlib import Path

import pytest

from context_compiler import _core, cli, features as F

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "fixtures" / "features" / "cli_list.golden.txt"
DOCS = ROOT / "docs-site" / "docs" / "reference" / "features.md"


@pytest.fixture
def clean_env(monkeypatch):
    from context_compiler import instance_settings as iset
    for n in iset.defs():
        monkeypatch.delenv(n, raising=False)
    iset.set_snapshot({})
    yield monkeypatch
    iset.set_snapshot({})


def _run(command, feature_id=None, shared=False, as_json=False):
    out = StringIO()
    code = cli.features_cli(command, feature_id, as_json, shared, out=out)
    return code, out.getvalue()


def test_cli_list_golden(clean_env):
    code, text = _run("list")
    assert code == 0
    if not GOLDEN.exists():  # record once with CC_RECORD_GOLDEN=1 semantics: a missing golden is a failure in CI
        pytest.fail("missing golden " + str(GOLDEN))
    assert text == GOLDEN.read_text(encoding="utf-8").replace("\r\n", "\n")


def test_cli_explain_and_unknown(clean_env, capsys):
    code, text = _run("explain", "judges_rules")
    assert code == 0 and "Judges, rules and metric collections (judges_rules)" in text
    assert "state: off (flag_off)" in text and "Kill switch: CC_JUDGES_KILL" in text and "Cost:" in text
    code, text = _run("explain", "workspace_token_enforcement", shared=True)
    assert code == 0
    code, text = _run("explain", "nope")
    assert code == 2 and "not a feature id" in capsys.readouterr().err
    code, text = _run("list", as_json=True)
    assert code == 0 and json.loads(text)["features"][0]["state"]["id"]


def test_capabilities_alias_still_works(clean_env):
    out = StringIO()
    assert cli.capabilities_cli("list", out=out) == 0 and "provider:" in out.getvalue()


def test_docs_page_is_not_stale():
    assert DOCS.read_text(encoding="utf-8").replace("\r\n", "\n") == _core.feature_docs_markdown(), \
        "docs-site/docs/reference/features.md is stale: run `agentqila features docs > docs-site/docs/reference/features.md`"


def test_nav_keys_match_the_dashboard():
    js = (ROOT / "dashboard" / "src" / "ds" / "navLayout.js").read_text(encoding="utf-8")
    body = js.split("export const NAV_PAGES = {", 1)[1].split("\n}\n", 1)[0]
    keys = re.findall(r"^\s{2}'?([a-z-]+)'?:\s*\{", body, re.M)
    assert sorted(keys) == sorted(F.feature_map()["nav_keys"])


def test_owned_route_prefixes_exist_in_the_access_table():
    from context_compiler.dashboard import access
    paths = [p for _, p in access.ROUTE_PERMISSIONS]
    for row in F.feature_map()["features"]:
        for prefix in row["routes"]:
            assert any(p == prefix or p.startswith(prefix + "/") for p in paths), f"{row['id']}: no route under {prefix}"


def test_flags_are_the_registry_values(clean_env):
    """Community equals today: the four dashboard flags equal what the registry says, in every combination."""
    from context_compiler import instance_settings as iset
    for name, row in (("CC_MODERN_UI", "modern_ui"), ("CC_WIDGET_DASHBOARDS", "widget_dashboards"),
                      ("CC_JUDGES_RULES", "judges_rules"), ("CC_ROLE_VIEWS", "role_views")):
        for val in (None, "on", "off", "1", "true", "yes", "0"):
            if val is None:
                clean_env.delenv(name, raising=False)
            else:
                clean_env.setenv(name, val)
            for shared in (False, True):
                want = iset.flag_on(name) and (shared or row != "role_views")
                assert F.flag_on(row, shared) == want, (name, val, shared)
        clean_env.delenv(name, raising=False)
    clean_env.setenv("CC_JUDGES_RULES", "on")
    clean_env.setenv("CC_JUDGES_KILL", "on")  # the kill switch never changes the flag value the UI shows
    assert F.flag_on("judges_rules") is True


def test_endpoints(clean_env):
    pytest.importorskip("fastapi")
    from test_instance_settings_api import _client
    c = _client(clean_env)
    m = c.get("/api/features/map")
    assert m.status_code == 200 and m.json()["editions"] == ["community", "enterprise"]
    ids = [r["id"] for r in m.json()["features"]]
    assert {x["id"] for x in _core.feature_catalog()} <= set(ids)
    s = c.get("/api/features/state").json()
    assert s["edition"] == "community" and s["enforce_edition"] is False and s["shared"] is False
    by = {x["id"]: x for x in s["states"]}
    assert by["judges_rules"]["reason"] == "flag_off" and by["runs_traces"]["allowed"]
    assert by["capmesh_registry"]["reason"] == "shared_only"
    # a viewer may read both (read permission) and lacks config on config-gated rows only when they are on
    v = _client(clean_env, role="viewer")
    assert v.get("/api/features/map").status_code == 200 and v.get("/api/features/state").status_code == 200


def test_catalog_context_flags_unchanged(clean_env):
    pytest.importorskip("fastapi")
    from test_instance_settings_api import _client
    clean_env.setenv("CC_MODERN_UI", "on")
    ctx = _client(clean_env).get("/api/catalog/context").json()
    assert ctx["modern_ui"] is True and ctx["widget_dashboards"] is False and ctx["judges_rules"] is False
    assert ctx["role_views"] is False
