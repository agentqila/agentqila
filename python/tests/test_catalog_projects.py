"""C3 v3 projects through the Python binding (the conformance cases cover the decisions; this covers the wrapper)."""
import pytest

from context_compiler import catalog

NODES = [{"id": "org_default", "parent": None, "name": "Org"},
         {"id": "cat_finance", "parent": "org_default", "name": "Finance"},
         {"id": "ns_payroll", "parent": "cat_finance", "name": "Payroll"},
         {"id": "cat_legacy", "parent": "org_default", "name": "Legacy"},
         {"id": "ns_unassigned", "parent": "cat_legacy", "name": "Unassigned"}]
WS = [{"id": "ws_fin", "name": "Finance", "status": "active"}]
BIND = [{"workspace": "ws_fin", "catalog": "cat_finance", "access": "read_write"},
        {"workspace": "ws_fin", "catalog": "cat_legacy", "access": "read_only"}]
PROJECTS = [{"id": "prj_close", "workspace": "ws_fin", "name": "Month close", "kind": "team",
             "members": ["alice"], "catalogs": ["cat_finance"]}]
ALICE = catalog.principal2("alice", "operator", grants=[{"scope": "org_default", "privilege": "content"}],
                           memberships=[{"workspace": "ws_fin", "ws_role": "user"}])


def _snap(projects=PROJECTS):
    return catalog.snapshot("shared", NODES, 1, WS, BIND, projects=projects)


def test_the_core_speaks_contract_4():
    assert catalog.PRJ_CONTRACT == 4
    assert 4 in catalog._core.catalog_contracts()


def test_enter_decide_and_list():
    snap = _snap()
    assert catalog.prj_enter(snap, [ALICE], "prj_close")["reason"] == "project_member"
    assert catalog.prj_decide(snap, [ALICE], "prj_close", "ns_payroll", "read")["allowed"] is True
    assert catalog.prj_decide(snap, [ALICE], "prj_close", "ns_unassigned", "read")["reason"] == "not_bound_to_project"
    assert [p["id"] for p in catalog.projects_of(snap, ALICE)] == ["prj_close"]


def test_bad_projects_refuse_the_snapshot():
    with pytest.raises(catalog.CatalogError, match="invalid_projects"):
        _snap([{"id": "prj_x", "workspace": "ws_none", "name": "x", "kind": "team"}])


def test_a_snapshot_without_projects_denies_every_project():
    snap = catalog.snapshot("shared", NODES, 1, WS, BIND)
    assert catalog.prj_enter(snap, [ALICE], "prj_close")["reason"] == "unknown_project"
