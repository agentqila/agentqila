"""The cache families keyed by workspace (SO24): 0 cross-workspace hits."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres

from . import checks_caches, suite

pytestmark = requires_postgres


def test_every_cache_family_has_a_result(world):
    assert checks_caches.coverage(suite.area(world, "caches")) == [], "a cache family the suite skipped"


@pytest.mark.parametrize("family", checks_caches.expected())
def test_no_cross_workspace_cache_hit(world, family):
    res = suite.area(world, "caches").of("caches")
    assert res[family].foreign_count == 0, res[family].line()
