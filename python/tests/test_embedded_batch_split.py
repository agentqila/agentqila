"""A batch the control plane refuses as too large (413 `batch_too_large` / `request_too_large`) is split and re-sent, never
dropped: the records inside it are good, only the batch is the wrong size."""
from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from context_compiler.embedded import Runtime  # noqa: E402
from test_embedded_faults import Clock, cp, clock, one_call  # noqa: E402,F401


def limited(cp, max_records, code="batch_too_large"):
    """A transport over the fake control plane that refuses a records batch of more than `max_records` with 413."""
    seen = {"posts": 0, "refused": 0}

    def transport(method, url, headers, body):
        if url.endswith("/api/runtime/records"):
            seen["posts"] += 1
            raw = gzip.decompress(body) if {k.lower(): v for k, v in headers.items()}.get("content-encoding") == "gzip" else body
            if len(json.loads(raw)) > max_records:
                seen["refused"] += 1
                return 413, {}, json.dumps({"error": code}).encode()
        return cp(method, url, headers, body)
    transport.url = cp.url
    return transport, seen


def make(cp, clock, transport):
    return Runtime(cp.url, cp.token(), 'ws_fin', transport=transport, clock=clock.m, wall=clock.w, background=False)


def test_an_oversize_batch_is_split_until_it_is_taken(cp, clock):
    transport, seen = limited(cp, max_records=2)
    rt = make(cp, clock, transport)
    for _ in range(9):
        one_call(rt)
    queued = len(rt._usage) + len(rt._telemetry)
    assert queued > 2
    clock.mono += 2.5
    rt.tick()
    rt.close()
    st = rt.status()
    assert seen["refused"] >= 1, "the fake limit was never hit: the test proves nothing"
    assert len(cp.records) >= queued, (len(cp.records), queued, st)  # (close adds the final outcomes row)
    assert st["records_dropped"] == 0 and st["batches_dropped"] == 0 and st["queues"]["retry_batches"] == 0, st
    assert st["records_uploaded"] == len(cp.records)  # every accepted record is counted, none lost in a split


def test_a_single_record_over_the_limit_is_dropped_counted_and_named(cp, clock):
    transport, seen = limited(cp, max_records=0, code="request_too_large")
    rt = make(cp, clock, transport)
    one_call(rt)
    clock.mono += 2.5
    rt.tick()
    rt.close()
    st = rt.status()
    assert st["records_refused"] >= 1 and st["batches_dropped"] >= 1
    assert st["errors"].get("request_too_large", 0) >= 1  # named, not silent
    assert st["queues"]["retry_batches"] == 0
