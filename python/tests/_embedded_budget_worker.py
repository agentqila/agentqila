"""One embedded process for test_embedded_budget_pg.py: its own dashboard app on the shared scratch database (a replica)
and its own Runtime (a host), calling until the budget refuses it. Prints one JSON line: `{calls, codes, leases}`.

    python _embedded_budget_worker.py '{"dsn": ..., "token": ..., "ws": ..., "project": ..., "seconds": 60,
                                        "usage": {"input_tokens": n, "output_tokens": m}}'"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]

import _isolate  # noqa: E402

_isolate.ensure_throwaway()

import _embedded_pg as epg  # noqa: E402

from context_compiler.embedded import Refused  # noqa: E402


def main() -> None:
    cfg = json.loads(sys.argv[1])
    app = epg.app_for(cfg["dsn"])
    rt = epg.runtime_for(app, cfg["token"], cfg["ws"])
    calls, codes, leases = 0, {}, set()
    headers = {"content-type": "application/json", "X-CC-Project": cfg["project"]}
    deadline = time.monotonic() + float(cfg["seconds"])
    while time.monotonic() < deadline:
        rt.tick()  # the background work, in line: lease refresh, settlements, uploads
        try:
            call = rt.begin("/v1/messages", headers, epg.body())
        except Refused as r:
            codes[r.code] = codes.get(r.code, 0) + 1
            if r.code == "budget_exhausted":
                break
            time.sleep(0.05)  # budget_unavailable: the next lease is on its way
            continue
        held = rt._held.get("")
        if held is not None and held.lease is not None:
            leases.add(held.lease.lease_id)
        out = call.reply(200, epg.reply(**cfg["usage"]))
        assert out["ok"] and out["refuse"] is None, out
        call.close()
        calls += 1
        time.sleep(0.01)
    rt.close()  # flush every usage record, settle every lease
    st = rt.status()
    print(json.dumps({"calls": calls, "codes": codes, "leases": sorted(leases),
                      "queues": st["queues"], "errors": st["errors"]}))


if __name__ == "__main__":
    main()
