"""The live stream: 0 foreign messages for every subscriber."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres

from . import checks_stream, suite

pytestmark = requires_postgres


def test_every_subscriber_has_a_result(world):
    assert checks_stream.coverage(suite.area(world, "stream")) == []


@pytest.mark.parametrize("who", checks_stream.expected())
def test_no_foreign_live_message(world, who):
    res = suite.area(world, "stream").of("stream")
    assert res[who].foreign_count == 0, res[who].line()


def test_the_stream_check_notices_an_admin_reaching_another_organization(world, monkeypatch):
    """Negative control: without the organization check the default organization's admin receives C's events."""
    if world.base_url:
        pytest.skip("patches the in-process dashboard")
    from context_compiler.dashboard import scope
    from .report import Results
    monkeypatch.setattr(scope, "other_org_workspaces", lambda conn, who2: frozenset())
    res = checks_stream.run(world, Results())
    assert res.of("stream")["root"].foreign_count > 0
