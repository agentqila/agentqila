"""A read narrowed to some runs is its own cache entry in local mode (it used to share the unscoped key)."""
from __future__ import annotations

from context_compiler.dashboard import read_cache as rc


def test_a_run_scoped_read_never_shares_the_unscoped_key_in_local_mode():
    q = {"range": "24h"}
    plain = rc.parts_for("local", "/api/compression-breakdown", q, None)
    scoped = rc.parts_for("local", "/api/compression-breakdown", q, {"run_ids": ["r1"]})
    other = rc.parts_for("local", "/api/compression-breakdown", q, {"run_ids": ["r2"]})
    assert plain != scoped and scoped != other
    assert rc.parts_for("local", "/api/compression-breakdown", q, {"run_ids": ["r1"]}) == scoped
    assert rc.parts_for("local", "/api/compression-breakdown", q, {}) == plain  # no run ids: the old key, unchanged
