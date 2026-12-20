"""The two queues (SO24): PostgresSink (telemetry and guard rows) and DashboardPusher (live events) hold a sub-queue per
workspace. A 10x burst from A must drop only A's own rows: every row of B and C arrives, tagged with its own workspace,
and the drops are counted against A alone. `foreign_count` = rows of B or C lost + rows delivered under another
workspace's tag + drops counted against anyone but A."""
from __future__ import annotations

import threading
import time

from . import seed
from .report import Results, missing

AREA = "queues"
QUEUES = ("postgres_sink", "dashboard_pusher")
QUIET = 100


def _postgres_sink(world) -> tuple:
    from context_compiler.metrics.base import TelemetryPacket
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.metrics.workspace_queue import workspace_scope
    from test_workspace_keyed_caches import GatedPool
    pool = GatedPool()
    sink = PostgresSink("postgresql://x@h/db", pool=pool, max_queue=2048, batch_size=1, flush_interval=0.0)
    names = {t: world.ws(t) for t in seed.TAGS}
    try:
        cap = sink._q.per_workspace
        with workspace_scope(names["a"]):
            for i in range(10 * cap):
                sink.emit(TelemetryPacket(agent_id="t", source_type="tool", source_name=f"a{i}", input_tokens=1,
                                          output_tokens=1))
        for t in ("b", "c"):
            with workspace_scope(names[t]):
                for i in range(QUIET):
                    sink.emit(TelemetryPacket(agent_id="t", source_type="tool", source_name=f"{t}{i}", input_tokens=1,
                                              output_tokens=1))
    finally:
        pool.gate.set()
    assert sink.flush(20.0)
    got = [r["source_name"] for r in pool.rows]
    arrived = set(got)
    lost = sum(1 for t in ("b", "c") for i in range(QUIET) if f"{t}{i}" not in arrived)
    dropped = sink.dropped_by_workspace()
    sink.close()
    assert dropped.get(names["a"], 0) > 0, "A's burst dropped nothing: the check proves nothing"
    other_drops = sum(n for ws, n in dropped.items() if ws != names["a"])
    return lost + other_drops, f"B/C rows lost {lost}, drops counted against others {other_drops}, A dropped {dropped}"


def _pusher(world) -> tuple:
    from context_compiler.metrics.broadcast import DashboardPusher
    from context_compiler.metrics.workspace_queue import workspace_scope
    gate, sent = threading.Event(), []
    pusher = DashboardPusher("http://127.0.0.1:1", flush_interval=0.0, max_queue=2048, max_batch=1)

    def send(batch):
        gate.wait(10)
        sent.extend(batch)

    pusher._send = send
    names = {t: world.ws(t) for t in seed.TAGS}
    try:
        cap = pusher._queue.per_workspace
        with workspace_scope(names["a"]):
            for i in range(10 * cap):
                pusher.push_span({"span_id": f"a{i}"})
        for t in ("b", "c"):
            with workspace_scope(names[t]):
                for i in range(QUIET):
                    pusher.push_span({"span_id": f"{t}{i}"})
    finally:
        gate.set()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and len([e for e in sent if str(e.get("span_id", ""))[:1] in "bc"]) < 2 * QUIET:
        time.sleep(0.01)
    pusher.close()
    lost = mistagged = 0
    for t in ("b", "c"):
        mine = [e for e in sent if str(e.get("span_id", "")).startswith(t)]
        lost += QUIET - len(mine)
        mistagged += sum(1 for e in mine if e.get("workspace_id") != names[t])
    dropped = pusher.dropped_by_workspace()
    assert dropped.get(names["a"], 0) > 0, "A's burst dropped nothing: the check proves nothing"
    other_drops = sum(n for ws, n in dropped.items() if ws != names["a"])
    return lost + mistagged + other_drops, (f"B/C events lost {lost}, mistagged {mistagged}, drops counted against "
                                            f"others {other_drops}, A dropped {dropped}")


def run(world, results: Results) -> Results:
    for name, fn in (("postgres_sink", _postgres_sink), ("dashboard_pusher", _pusher)):
        n, detail = fn(world)
        results.add(AREA, name, n, detail)
    return results


def expected() -> list:
    return list(QUEUES)


def coverage(results: Results) -> list:
    return missing(expected(), results.of(AREA))
