"""Warm scope checks through the Python binding (the dashboard's per-request cost, without the database reads):
221 nodes (1 organization, 20 catalogs of 10 namespaces), a principal with 5 grants. Programme target: warm local
authorization p95 <= 250 us; the Rust snapshot alone is measured in crates/cc-catalog/tests/bench.rs."""
from __future__ import annotations

import time

import pytest

from context_compiler import catalog

pytestmark = pytest.mark.perf


def _p95_us(fn, n=5000):
    for _ in range(200):
        fn()
    t = []
    for _ in range(n):
        s = time.perf_counter()
        fn()
        t.append((time.perf_counter() - s) * 1e6)
    t.sort()
    return t[int(n * 0.95)]


def test_warm_decide_and_visible_through_the_binding_p95_under_250_microseconds():
    nodes = [{"id": "org_default", "parent": None, "name": "Acme"}]
    for c in range(20):
        nodes.append({"id": f"cat_c{c}", "parent": "org_default", "name": f"Catalog {c}"})
        nodes += [{"id": f"ns_c{c}n{n}", "parent": f"cat_c{c}", "name": f"NS {n}"} for n in range(10)]
    snap = catalog.snapshot("shared", nodes, 1)
    who = catalog.principal("u", "operator", [{"scope": f"cat_c{i * 3}", "privilege": "read"} for i in range(5)])
    assert catalog.decide(snap, who, "ns_c9n4", "read")["allowed"] is True
    d = _p95_us(lambda: catalog.decide(snap, who, "ns_c9n4", "read"))
    v = _p95_us(lambda: catalog.visible(snap, who, "org_default", "read"))
    print(f"binding, 221 nodes: decide p95 {d:.1f} us, visible p95 {v:.1f} us")
    assert d < 250 and v < 250, (d, v)
