"""The Context catalog pages honour the level they are looked at from (derived scope: workspace = bound catalogs, department = the union
of its workspaces' bindings, organization = all). The decision is Rust's (cc-catalog scope_view); catalog_api only narrows the tree. No
database: the connection is a fake that answers the two binding tables."""
from __future__ import annotations

import json
from types import SimpleNamespace

from context_compiler import catalog_api as api

NODES = [
    {"id": "org_default", "kind": "org", "name": "Organization", "parent": None},
    {"id": "cat_a", "kind": "catalog", "name": "A", "parent": "org_default"},
    {"id": "cat_b", "kind": "catalog", "name": "B", "parent": "org_default"},
    {"id": "cat_c", "kind": "catalog", "name": "C", "parent": "org_default"},
    {"id": "ns_a1", "kind": "namespace", "name": "a1", "parent": "cat_a"},
    {"id": "ns_b1", "kind": "namespace", "name": "b1", "parent": "cat_b"},
    {"id": "ns_c1", "kind": "namespace", "name": "c1", "parent": "cat_c"},
]
BINDS = [("ws_cc", "cat_a"), ("ws_cc", "cat_b"), ("ws_fin", "cat_b"), ("ws_fin", "cat_c")]
WS_DEPT = [("ws_cc", "dep_gen"), ("ws_fin", "dep_fin")]


class Conn:
    def execute(self, sql, *_a):
        if "cc_workspace_bindings" in sql:
            return SimpleNamespace(fetchall=lambda: BINDS)
        if "cc_workspace_departments" in sql:
            return SimpleNamespace(fetchall=lambda: WS_DEPT)
        raise AssertionError(sql)

    def rollback(self):
        pass


def _shown(scope: str) -> list:
    info = api.derive_scope(Conn(), scope, NODES)
    tok = api._ALLOWED.set(None if info["all"] else frozenset(info["catalogs"]))
    try:
        return [n["id"] for n in api._narrow(NODES)]
    finally:
        api._ALLOWED.reset(tok)


def test_organization_shows_everything():
    assert _shown("org") == [n["id"] for n in NODES]


def test_a_workspace_shows_only_its_bound_catalogs_and_their_namespaces():
    assert _shown("workspace:ws_cc") == ["org_default", "cat_a", "cat_b", "ns_a1", "ns_b1"]
    assert "cat_c" not in _shown("workspace:ws_cc") and "ns_c1" not in _shown("workspace:ws_cc")


def test_a_department_is_the_union_of_its_workspaces():
    assert _shown("department:dep_fin") == ["org_default", "cat_b", "cat_c", "ns_b1", "ns_c1"]
    assert _shown("department:dep_gen") == ["org_default", "cat_a", "cat_b", "ns_a1", "ns_b1"]


def test_a_level_with_no_binding_is_empty_not_everything():
    assert _shown("workspace:ws_new") == ["org_default"]
    assert _shown("department:dep_none") == ["org_default"]


def test_a_bad_scope_is_refused_by_the_core():
    import pytest
    with pytest.raises(ValueError):
        api.derive_scope(Conn(), "team:x", NODES)


def test_no_scope_means_no_narrowing_so_the_admin_pages_are_unchanged():
    assert api._ALLOWED.get() is None
    assert api._narrow(NODES) == NODES
    assert json.dumps(api.derive_scope(Conn(), "org", NODES)["all"]) == "true"
