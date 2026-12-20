"""The two queues: one workspace's burst drops only its own rows."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres

from . import checks_queues, suite

pytestmark = requires_postgres


def test_both_queues_have_a_result(world):
    assert checks_queues.coverage(suite.area(world, "queues")) == [], "a queue the suite skipped"


@pytest.mark.parametrize("queue", checks_queues.expected())
def test_a_burst_drops_only_its_own_workspace(world, queue):
    res = suite.area(world, "queues").of("queues")
    assert res[queue].foreign_count == 0, res[queue].line()
