"""Workspace dashboards (dashboard_store) on a scratch Postgres: create / duplicate / save / version conflict / delete,
the curated ones are read-only, a bad spec or import stores nothing, dashboards never cross workspaces."""
from __future__ import annotations

import contextlib

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
pytest.importorskip("fastapi")

from context_compiler import catalog_store as store, dashboard_store as ds, widget_spec  # noqa: E402
from context_compiler import workspace_store as ws  # noqa: E402

STAT = {"id": "a", "kind": "stat", "metric": "runs"}


@pytest.fixture
def world():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_dash") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True)])
            a = ws.create_workspace(c, "Finance", "", [], None, [], [], False, "alice")
            b = ws.create_workspace(c, "Support", "", [], None, [], [], False, "alice")
            c.commit()
            yield c, a, b


def test_the_table_exists_and_is_row_level_classified(world):
    c, a, b = world
    assert c.execute("SELECT to_regclass('cc_dashboards') IS NOT NULL").fetchone()[0]
    from context_compiler import rls
    assert "cc_dashboards" in rls.DIRECT_TABLES and rls.TENANCY["cc_dashboards"] == "direct"


def test_create_duplicate_save_version_conflict_delete(world):
    c, a, b = world
    blank = ds.create(c, a, "overview", "Mine", actor="alice")
    assert blank["version"] == 1 and blank["spec"]["widgets"] == [] and not blank["read_only"]
    # a duplicate of the curated Overview remembers its source and is fully independent
    dup = ds.create(c, a, "overview", "Copy of Overview", from_id="curated:overview", actor="alice")
    assert dup["curated_key"] == "overview" and dup["curated_version"] == widget_spec.curated_by_key("overview")["version"]
    assert len(dup["spec"]["widgets"]) == len(widget_spec.curated_by_key("overview")["widgets"])
    assert dup["curated_changed"] is False
    # save with the stored version bumps it; the same expected_version again is a conflict
    spec = {"widgets": [STAT]}
    saved = ds.save(c, a, blank["id"], spec, 1, "alice")
    assert saved["version"] == 2 and saved["spec"]["widgets"][0]["id"] == "a" and saved["updated_by"] == "alice"
    with pytest.raises(ds.Conflict) as e:
        ds.save(c, a, blank["id"], {"widgets": []}, 1, "bob")
    assert e.value.code == "dashboard_version_conflict" and e.value.status == 409
    assert ds.get(c, a, blank["id"])["spec"]["widgets"][0]["id"] == "a", "the refused save changed nothing"
    # rename, name clash
    assert ds.save(c, a, blank["id"], spec, 2, "alice", name="Renamed")["name"] == "Renamed"
    with pytest.raises(ds.Conflict):
        ds.save(c, a, blank["id"], spec, 3, "alice", name="Copy of Overview")
    with pytest.raises(ds.Conflict):
        ds.create(c, a, "overview", "Renamed", actor="alice")
    # delete
    ds.delete(c, a, blank["id"], "alice")
    with pytest.raises(ds.NotFound):
        ds.get(c, a, blank["id"])


def test_curated_cannot_be_updated_or_deleted(world):
    c, a, b = world
    with pytest.raises(ds.DashboardError) as e:
        ds.save(c, a, "curated:overview", {"widgets": []}, 1, "alice")
    assert e.value.code == "curated_read_only" and e.value.status == 403
    with pytest.raises(ds.DashboardError) as e:
        ds.delete(c, a, "curated:cost", "alice")
    assert e.value.code == "curated_read_only"
    got = ds.get(c, a, "curated:control_tower")
    assert got["read_only"] is True and got["spec"]["fixed_panels"]
    with pytest.raises(ds.NotFound):
        ds.get(c, a, "curated:nope")
    assert c.execute("SELECT COUNT(*) FROM cc_dashboards").fetchone()[0] == 0


def test_listing_default_and_the_original_changed_notice(world):
    c, a, b = world
    first = ds.list_for_page(c, a, "cost")
    assert [d["id"] for d in first["dashboards"]] == ["curated:cost"] and first["default"] == "curated:cost"
    mine = ds.create(c, a, "cost", "Mine", from_id="curated:cost", actor="alice")
    other = ds.create(c, a, "cost", "Other", actor="alice")
    listing = ds.set_default(c, a, mine["id"], "alice")
    assert listing["default"] == mine["id"]
    assert [d["is_default"] for d in listing["dashboards"]] == [False, True, False]
    assert ds.set_default(c, a, other["id"], "alice")["default"] == other["id"], "one default per page"
    assert ds.set_default(c, a, "curated:cost", "alice")["default"] == "curated:cost"
    # the curated version moves later: the duplicate says so and is not touched
    c.execute("UPDATE cc_dashboards SET curated_version = 0 WHERE dashboard_id = %s", (mine["id"],))
    assert ds.get(c, a, mine["id"])["curated_changed"] is True
    assert ds.get(c, a, other["id"])["curated_changed"] is False
    with pytest.raises(ds.DashboardError):
        ds.list_for_page(c, a, "nope")


def test_dashboards_never_cross_workspaces(world):
    c, a, b = world
    mine = ds.create(c, a, "overview", "Private to Finance", actor="alice")
    with pytest.raises(ds.NotFound):
        ds.get(c, b, mine["id"])
    with pytest.raises(ds.NotFound):
        ds.save(c, b, mine["id"], {"widgets": []}, 1, "alice")
    with pytest.raises(ds.NotFound):
        ds.delete(c, b, mine["id"], "alice")
    assert [d["name"] for d in ds.list_for_page(c, b, "overview")["dashboards"]] == ["Overview"]
    # the same name is free in another workspace
    assert ds.create(c, b, "overview", "Private to Finance", actor="alice")["workspace_id"] == b
    with pytest.raises(ds.DashboardError):
        ds.create(c, a, "overview", "Copy", from_id=ds.get(c, b, "curated:cost")["id"], actor="alice")  # other page


def test_a_spec_rust_refuses_is_not_stored(world):
    c, a, b = world
    bad = {"widgets": [{"id": "a", "kind": "stat", "metric": "nope"}]}
    with pytest.raises(ds.DashboardError) as e:
        ds.create(c, a, "overview", "Bad", spec=bad, actor="alice")
    assert e.value.code == "invalid_dashboard" and "unknown metric" in e.value.message and e.value.errors
    good = ds.create(c, a, "overview", "Good", spec={"widgets": [STAT]}, actor="alice")
    with pytest.raises(ds.DashboardError):
        ds.save(c, a, good["id"], {"widgets": [STAT, STAT]}, 1, "alice")  # duplicate widget id
    assert ds.get(c, a, good["id"])["version"] == 1
    with pytest.raises(ds.DashboardError):
        ds.create(c, a, "overview", "  ", actor="alice")
    with pytest.raises(ds.DashboardError):
        ds.save(c, a, good["id"], {"widgets": []}, "1", "alice")


def test_every_write_is_audited_with_the_actor(world):
    c, a, b = world
    d = ds.create(c, a, "overview", "Audited", actor="alice")
    ds.save(c, a, d["id"], {"widgets": [STAT]}, 1, "bob")
    ds.delete(c, a, d["id"], "carol")
    rows = c.execute("SELECT action, actor FROM cc_audit_log WHERE action LIKE 'dashboard_%' ORDER BY id").fetchall()
    assert rows == [("dashboard_create", "alice"), ("dashboard_save", "bob"), ("dashboard_delete", "carol")]


def test_export_import_round_trip_and_hostile_imports(world):
    c, a, b = world
    src = ds.create(c, a, "overview", "Src", spec={"widgets": [STAT, {"id": "b", "kind": "stat", "metric": "spend"}]}, actor="alice")
    doc = ds.export(c, a, src["id"])
    assert doc["format"] == "cc-dashboard" and doc["page"] == "overview" and len(doc["spec"]["widgets"]) == 2
    new = ds.import_dashboard(c, b, doc, "alice", name="Imported")
    assert new["workspace_id"] == b and [w["id"] for w in new["spec"]["widgets"]] == ["a", "b"]
    before = c.execute("SELECT COUNT(*) FROM cc_dashboards").fetchone()[0]
    import copy
    for mutate, text in (
        (lambda d: d["spec"]["widgets"][0].update(metric="no_such_metric"), "unknown metric"),
        (lambda d: d["spec"]["widgets"][0].update(dimension="model"), "cannot be split by model"),
        (lambda d: d["spec"]["widgets"][0].update(extra=1), "unknown key `extra`"),
        (lambda d: d.update(extra=1), "unknown key `extra`"),
        (lambda d: d.update(format="other"), "not a version 1"),
        (lambda d: d.update(page="nowhere"), "no valid page"),
        (lambda d: d["spec"].update(surprise=[]), "unknown key `surprise`"),
        (lambda d: d.pop("spec"), "no dashboard spec"),
    ):
        broken = copy.deepcopy(doc)
        mutate(broken)
        with pytest.raises(ds.DashboardError) as e:
            ds.import_dashboard(c, a, broken, "alice", name="Hostile")
        assert text in e.value.message, (text, e.value.message)
    with pytest.raises(ds.DashboardError):
        ds.import_dashboard(c, a, ["not", "a", "dict"], "alice")
    assert c.execute("SELECT COUNT(*) FROM cc_dashboards").fetchone()[0] == before, "nothing stored by a refused import"


def _original_moved_on(c, did):
    """Pretend the curated original changed since the copy: the duplicate remembers an older version."""
    c.execute("UPDATE cc_dashboards SET curated_version = curated_version - 1 WHERE dashboard_id = %s", (did,))


def test_a_save_keeps_curated_version_and_acknowledge_original_clears_the_notice(world):
    c, a, b = world
    cur_v = widget_spec.curated_by_key("overview")["version"]
    dup = ds.create(c, a, "overview", "Mine", from_id="curated:overview", actor="alice")
    _original_moved_on(c, dup["id"])
    assert ds.get(c, a, dup["id"])["curated_changed"] is True
    spec = {"widgets": [STAT]}
    saved = ds.save(c, a, dup["id"], spec, 1, "alice")
    assert saved["curated_version"] == cur_v - 1 and saved["curated_changed"] is True, "a plain save never clears it"
    kept = ds.save(c, a, dup["id"], spec, 2, "alice", acknowledge_original=True)
    assert kept["curated_changed"] is False and kept["curated_version"] == cur_v and kept["version"] == 3
    assert [w["id"] for w in kept["spec"]["widgets"]] == ["a"], "keep my version: the spec is the owner's"
    with pytest.raises(ds.DashboardError) as e:
        ds.save(c, a, dup["id"], spec, 3, "alice", acknowledge_original="yes")
    assert e.value.code == "invalid_dashboard"
    blank = ds.create(c, a, "overview", "Blank", actor="alice")
    with pytest.raises(ds.DashboardError) as e:
        ds.save(c, a, blank["id"], spec, 1, "alice", acknowledge_original=True)
    assert e.value.code == "no_original" and ds.get(c, a, blank["id"])["version"] == 1


def test_adopt_original_replaces_the_spec_with_the_current_original(world):
    c, a, b = world
    cur = widget_spec.curated_by_key("cost")
    dup = ds.create(c, a, "cost", "Mine", from_id="curated:cost", actor="alice")
    ds.save(c, a, dup["id"], {"widgets": [STAT]}, 1, "alice")
    _original_moved_on(c, dup["id"])
    with pytest.raises(ds.Conflict):
        ds.adopt_original(c, a, dup["id"], 1, "alice")
    got = ds.adopt_original(c, a, dup["id"], 2, "bob")
    assert got["version"] == 3 and got["curated_version"] == cur["version"] and got["curated_changed"] is False
    assert len(got["spec"]["widgets"]) == len(cur["widgets"]) and got["updated_by"] == "bob"
    blank = ds.create(c, a, "cost", "Blank", actor="alice")
    for did, ver, code in (("curated:cost", 1, "curated_read_only"), (blank["id"], 1, "no_original"),
                           (dup["id"], "3", "expected_version_required")):
        with pytest.raises(ds.DashboardError) as e:
            ds.adopt_original(c, a, did, ver, "alice")
        assert e.value.code == code
    with pytest.raises(ds.NotFound):
        ds.adopt_original(c, b, dup["id"], 3, "alice")  # another workspace
    assert any(r[0] == "dashboard_adopt_original" for r in c.execute("SELECT action FROM cc_audit_log").fetchall())


def test_a_duplicate_without_a_name_gets_a_free_one(world):
    c, a, b = world
    names = [ds.create(c, a, "overview", None, from_id="curated:overview", actor="alice")["name"] for _ in range(3)]
    assert names == ["Overview, my copy", "Overview, my copy 2", "Overview, my copy 3"]
    with pytest.raises(ds.Conflict):  # an explicit name that is taken is still refused
        ds.create(c, a, "overview", names[0], from_id="curated:overview", actor="alice")
    again = ds.create(c, a, "overview", None, from_id=ds.list_for_page(c, a, "overview")["dashboards"][1]["id"], actor="alice")
    assert again["name"].endswith(", my copy 4") or ", my copy" in again["name"]
    with pytest.raises(ds.DashboardError):  # no source and no name is still a bad name
        ds.create(c, a, "overview", None, actor="alice")
