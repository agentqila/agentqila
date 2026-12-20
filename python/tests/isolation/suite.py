"""All areas of the suite, run once per world and shared by the test files and by demo/c3/workspace_isolation.py."""
from __future__ import annotations

from .report import Results

AREAS = ("routes", "rls_role", "stream", "caches", "queues")


def _runner(area: str):
    import importlib
    module = {"routes": "checks_rows", "rls_role": "checks_rls", "stream": "checks_stream", "caches": "checks_caches",
              "queues": "checks_queues"}[area]
    return importlib.import_module(f"{__package__}.{module}").run


def area(world, name: str) -> Results:
    """The results of one area on `world`, computed on first use."""
    if name not in world.cache:
        world.cache[name] = _runner(name)(world, Results())
    return world.cache[name]


def run_all(world, out=print) -> Results:
    """Every area; one line per result and a summary. The caller decides the exit code from `.failures()`."""
    total = Results()
    for name in AREAS:
        res = area(world, name)
        total.items.extend(res.items)
    for r in total.items:
        out(("  [FAIL] " if r.foreign_count else "  [ OK ] ") + r.line())
    return total
